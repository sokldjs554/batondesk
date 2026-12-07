"""누가 보고 있는가 — 방문자와 관리자.

공개 데모는 로그인 없이 쓴다. 그래서 두 단계만 둔다.

- 방문자: 브라우저마다 쿠키 하나를 받고, 상담원·운영 화면에서는 **자기가 만든 대화와 저장된 예시 기록**만 본다.
  주문 데이터(예시 주문 시스템)도 방문자마다 따로 쓴다.
- 관리자: 비밀번호(`BATONDESK_ADMIN_PASSWORD`)로 들어오면 모든 대화를 본다.

대화 하나를 번호로 직접 여는 API(조회·메시지·피드백)는 번호를 아는 쪽이 쓸 수 있게 그대로 둔다 —
다른 사이트에 넣는 위젯과 채널 웹훅은 쿠키를 쓸 수 없기 때문이다. 번호는 48비트 무작위 값이다.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel

from batondesk.api.deps import client_key, get_service
from batondesk.service import ServiceError, SupportService

VISITOR_COOKIE = "bd_visitor"
ADMIN_COOKIE = "bd_admin"
VISITOR_MAX_AGE_S = 30 * 24 * 3600
ADMIN_MAX_AGE_S = 12 * 3600
LOGIN_ATTEMPTS_PER_HOUR = 10


@dataclass(frozen=True)
class Viewer:
    role: Literal["admin", "visitor"]
    owner_key: str  # 방문자 쿠키의 해시. 대화의 owner_key 열에 들어가는 값이다.
    fresh: bool = False  # 이번 요청에서 쿠키를 처음 받았다(쿠키를 안 쓰는 호출이면 매번 그렇다).

    @property
    def scope(self) -> str | None:
        """목록·지표를 거를 값. 관리자는 거르지 않는다(None)."""
        return None if self.role == "admin" else self.owner_key

    @property
    def sandbox_id(self) -> str:
        """이 방문자의 예시 주문 데이터. 한 사람이 취소한 주문이 다른 사람에게 취소된 것으로 보이지 않게 한다."""
        return f"v-{self.owner_key[:20]}"

    @property
    def read_sandbox_id(self) -> str:
        """읽기만 하는 요청이 볼 주문 데이터. 쿠키 없이 온 요청마다 샌드박스를 새로 만들지 않도록 공용 것을 보여 준다."""
        return "demo" if self.fresh else self.sandbox_id


def owner_key_for(token: str) -> str:
    return hashlib.sha256(f"batondesk-visitor:{token}".encode()).hexdigest()[:32]


def _signing_key(password: str) -> bytes:
    # 비밀번호를 바꾸면 전에 내준 관리자 세션이 모두 무효가 된다.
    return hashlib.sha256(f"batondesk-admin-session:{password}".encode()).digest()


def issue_admin_token(password: str, *, now: float | None = None, ttl_s: int = ADMIN_MAX_AGE_S) -> str:
    expires = int((now if now is not None else time.time()) + ttl_s)
    body = f"v1.{expires}.{secrets.token_hex(8)}"
    signature = hmac.new(_signing_key(password), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{signature}"


def admin_token_valid(token: str | None, password: str | None, *, now: float | None = None) -> bool:
    if not token or not password:
        return False
    parts = token.split(".")
    if len(parts) != 4 or parts[0] != "v1" or not parts[1].isdigit():
        return False
    body = ".".join(parts[:3])
    expected = hmac.new(_signing_key(password), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, parts[3]):
        return False
    return int(parts[1]) > (now if now is not None else time.time())


def _secure(request: Request) -> bool:
    # 호스팅의 중계 서버 뒤에서는 원래 요청이 https 였는지를 x-forwarded-proto 로 안다.
    return request.headers.get("x-forwarded-proto", request.url.scheme) == "https"


def _admin_password(service: SupportService) -> str | None:
    secret = service.settings.admin_password
    return secret.get_secret_value() if secret is not None else None


def get_viewer(request: Request, response: Response, service: SupportService = Depends(get_service)) -> Viewer:
    """요청을 보낸 쪽을 가린다. 방문자 쿠키가 없으면 새로 내준다."""
    token = request.cookies.get(VISITOR_COOKIE) or ""
    fresh = len(token) < 32
    if fresh:
        token = secrets.token_urlsafe(32)
        response.set_cookie(
            VISITOR_COOKIE, token, max_age=VISITOR_MAX_AGE_S, httponly=True, samesite="lax", secure=_secure(request), path="/"
        )
    is_admin = admin_token_valid(request.cookies.get(ADMIN_COOKIE), _admin_password(service))
    return Viewer(role="admin" if is_admin else "visitor", owner_key=owner_key_for(token), fresh=fresh)


def ensure_visible(service: SupportService, viewer: Viewer, conversation_id: str, *, not_found: ServiceError) -> None:
    """방문자가 남의 대화에 딸린 것(인계 건)을 번호로 열려 하면, 없는 것과 같은 오류를 준다."""
    if viewer.role == "admin":
        return
    conv = service.repo.get_conversation(conversation_id)
    if conv is None or not (conv["source"] == "recorded" or conv.get("owner_key") == viewer.owner_key):
        raise not_found


class LoginBody(BaseModel):
    password: str


router = APIRouter(prefix="/v1/auth", tags=["접근"])


def _describe(viewer: Viewer, service: SupportService) -> dict[str, Any]:
    return {
        "role": viewer.role,
        "admin_login_available": _admin_password(service) is not None,
        "sees": "모든 대화" if viewer.role == "admin" else "이 브라우저에서 만든 대화와 저장된 예시 기록",
        "retention_days": service.settings.retention_days or None,
    }


@router.get("/me", summary="지금 누구로 보고 있는지")
async def me(viewer: Viewer = Depends(get_viewer), service: SupportService = Depends(get_service)) -> dict[str, Any]:
    return _describe(viewer, service)


@router.post("/login", summary="관리자 로그인")
async def login(
    body: LoginBody,
    request: Request,
    response: Response,
    viewer: Viewer = Depends(get_viewer),
    service: SupportService = Depends(get_service),
) -> dict[str, Any]:
    password = _admin_password(service)
    if password is None:
        raise ServiceError(503, "admin_login_unavailable", "이 서버에는 관리자 비밀번호가 설정되어 있지 않습니다.")
    if service.repo.hit_rate(f"login:{client_key(request)}") > LOGIN_ATTEMPTS_PER_HOUR:
        raise ServiceError(429, "too_many_attempts", "로그인 시도가 많습니다. 한 시간 뒤에 다시 해 주세요.")
    # 글자 수가 달라도 걸리는 시간이 같도록 해시끼리 견준다.
    given = hashlib.sha256(body.password.encode()).digest()
    if not hmac.compare_digest(given, hashlib.sha256(password.encode()).digest()):
        service.repo.add_event("auth.login_failed", None, {})
        raise ServiceError(401, "wrong_password", "비밀번호가 맞지 않습니다.")
    response.set_cookie(
        ADMIN_COOKIE, issue_admin_token(password), max_age=ADMIN_MAX_AGE_S, httponly=True, samesite="lax", secure=_secure(request), path="/"
    )
    service.repo.add_event("auth.login", None, {})
    return _describe(Viewer(role="admin", owner_key=viewer.owner_key), service)


@router.post("/logout", summary="관리자 로그아웃")
async def logout(
    response: Response, viewer: Viewer = Depends(get_viewer), service: SupportService = Depends(get_service)
) -> dict[str, Any]:
    response.delete_cookie(ADMIN_COOKIE, path="/")
    return _describe(Viewer(role="visitor", owner_key=viewer.owner_key), service)
