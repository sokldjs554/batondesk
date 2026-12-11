"""누가 보고 있는가 — 계정, 로그인 세션, 역할별 권한.

- 방문자(로그인 전): 저장된 예시 기록과 문서만 본다. 대화를 시작하려면 로그인해야 한다. 쿠키를 받지 않는다.
- 고객(customer): 자기 계정에 연결된 예시 고객으로만 대화를 시작하고, 자기 대화만 연다.
- 상담원(agent): 모든 대화와 인계 건을 보고 처리한다. 처리 기록에는 계정의 이름이 남는다.
- 관리자(admin): 상담원이 하는 일에 더해 계정 관리, 감사 기록 열람, 검토 표시를 한다.

세션은 무작위 토큰이고 저장소에는 그 해시만 둔다(`sessions` 표). 그래서 서버가 여러 대여도 같은 로그인을 보고,
로그아웃·비밀번호 변경·계정 끄기가 곧바로 세션을 끊는다. 브라우저는 토큰을 HttpOnly 쿠키로 받는다.
쿠키를 쓸 수 없는 곳(다른 사이트에 넣은 위젯, API 클라이언트)은 로그인할 때 `token: true` 를 보내 토큰을 본문으로
받고 `Authorization: Bearer` 헤더로 보낸다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field

from batondesk import accounts
from batondesk.api.deps import client_key, get_service
from batondesk.service import ServiceError, SupportService

SESSION_COOKIE = "bd_session"
LOGIN_ATTEMPTS_PER_HOUR = 10
VISITOR_KEY = "visitor"  # 로그인하지 않은 요청의 owner_key. 어떤 대화의 owner_key 와도 같지 않다.


@dataclass(frozen=True)
class Viewer:
    role: Literal["admin", "agent", "customer", "visitor"] = "visitor"
    account_id: str | None = None
    username: str | None = None
    display_name: str | None = None
    customer_id: str | None = None  # 고객 계정이 연결된 예시 고객
    trial: bool = False
    session: str | None = None  # 지금 세션 토큰의 해시

    @property
    def is_staff(self) -> bool:
        return self.role in accounts.STAFF

    @property
    def owner_key(self) -> str:
        """대화의 owner_key 열에 들어가는 값. 계정마다 하나다."""
        return f"a-{self.account_id}" if self.account_id else VISITOR_KEY

    @property
    def scope(self) -> str | None:
        """목록·지표를 거를 값. 상담원·관리자는 거르지 않는다(None)."""
        return None if self.is_staff else self.owner_key

    @property
    def sandbox_id(self) -> str:
        """이 계정의 예시 주문 데이터. 한 사람이 취소한 주문이 다른 사람에게 취소된 것으로 보이지 않게 한다."""
        return f"a-{self.account_id}" if self.account_id else "demo"

    @property
    def actor(self) -> str:
        return self.username or "방문자"

    def can(self, permission: str) -> bool:
        return accounts.can(self.role, permission)


def _secure(request: Request) -> bool:
    # 호스팅의 중계 서버 뒤에서는 원래 요청이 https 였는지를 x-forwarded-proto 로 안다.
    return request.headers.get("x-forwarded-proto", request.url.scheme) == "https"


def _token_from(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer ") and len(header) > 7:
        return header[7:].strip()
    return request.cookies.get(SESSION_COOKIE)


def viewer_for(account: dict[str, Any], session: str | None = None) -> Viewer:
    return Viewer(
        role=account["role"],
        account_id=account["id"],
        username=account["username"],
        display_name=account["display_name"],
        customer_id=account["customer_id"],
        trial=bool(account["trial"]),
        session=session,
    )


def get_viewer(request: Request, service: SupportService = Depends(get_service)) -> Viewer:
    """요청을 보낸 쪽을 가린다. 살아 있는 세션이 없으면 방문자다."""
    token = _token_from(request)
    if not token:
        return Viewer()
    hashed = accounts.token_hash(token)
    account = service.repo.session_account(hashed)
    return viewer_for(account, hashed) if account is not None else Viewer()


def require_login(viewer: Viewer = Depends(get_viewer)) -> Viewer:
    if viewer.role == "visitor":
        raise ServiceError(401, "login_required", "로그인이 필요합니다.")
    return viewer


def require_admin(viewer: Viewer = Depends(require_login)) -> Viewer:
    if viewer.role != "admin":
        raise ServiceError(403, "admin_only", "관리자만 할 수 있습니다.")
    return viewer


def can_open(viewer: Viewer, conv: dict[str, Any]) -> bool:
    """이 대화를 열 수 있는가. 저장된 예시 기록은 누구나, 그 밖의 대화는 만든 계정과 상담원·관리자만."""
    if conv["source"] == "recorded" or viewer.is_staff:
        return True
    return viewer.account_id is not None and conv.get("owner_key") == viewer.owner_key


def ensure_visible(service: SupportService, viewer: Viewer, conversation_id: str, *, not_found: ServiceError) -> dict[str, Any]:
    """남의 대화(와 거기 딸린 인계 건)를 번호로 열려 하면, 없는 것과 같은 오류를 준다."""
    conv = service.repo.get_conversation(conversation_id)
    if conv is None or not can_open(viewer, conv):
        raise not_found
    # 상담원·관리자가 남이 만든 대화를 열면 감사 기록에 남긴다. 화면이 몇 초마다 다시 읽으므로 한 시간에 한 번만 적는다.
    if viewer.is_staff and conv["source"] != "recorded" and conv.get("owner_key") != viewer.owner_key:
        since = (datetime.now(tz=UTC) - timedelta(hours=1)).isoformat(timespec="milliseconds")
        if not service.repo.audited_since(actor_id=viewer.account_id, action="conversation.viewed", target=conversation_id, since=since):
            audit(service, viewer, "conversation.viewed", conversation_id)
    return conv


def open_conversation(conversation_id: str, viewer: Viewer = Depends(get_viewer), service: SupportService = Depends(get_service)) -> str:
    """대화 번호로 여는 API 에 거는 확인. 볼 수 있는 대화면 번호를 돌려준다."""
    ensure_visible(service, viewer, conversation_id, not_found=ServiceError(404, "conversation_not_found", "대화를 찾을 수 없습니다."))
    return conversation_id


def audit(service: SupportService, viewer: Viewer, action: str, target: str | None = None, data: dict[str, Any] | None = None) -> None:
    service.audit(actor_id=viewer.account_id, actor=viewer.actor, role=viewer.role, action=action, target=target, data=data)


# ---- 요청 본문 ------------------------------------------------------------------


class TokenOption(BaseModel):
    token: bool = Field(default=False, description="true 면 쿠키 대신 세션 토큰을 본문으로 준다(Authorization: Bearer 로 보낸다)")


class LoginBody(TokenOption):
    username: str | None = Field(default=None, max_length=64, description="비우면 설정의 관리자 아이디")
    password: str = Field(max_length=256)


class SignupBody(TokenOption):
    username: str = Field(max_length=64, examples=["haneul01"])
    password: str = Field(max_length=256)
    customer_id: str | None = Field(default=None, description="이 계정이 쓸 예시 고객. 비우면 첫 번째 예시 고객")


class TrialBody(TokenOption):
    customer_id: str | None = None


class PasswordChange(BaseModel):
    current_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


class CustomerLink(BaseModel):
    customer_id: str


class AccountCreate(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)
    role: accounts.Role
    display_name: str = Field(default="", max_length=40)
    customer_id: str | None = None


class AccountUpdate(BaseModel):
    disabled: bool | None = None
    role: accounts.Role | None = None
    display_name: str | None = Field(default=None, max_length=40)
    password: str | None = Field(default=None, max_length=256, description="새 비밀번호. 넣으면 그 계정의 세션이 모두 끊긴다")


# ---- 로그인·가입 -----------------------------------------------------------------

router = APIRouter(prefix="/v1/auth", tags=["접근"])

SEES = {
    "visitor": "저장된 예시 기록만",
    "customer": "내 계정으로 만든 대화와 저장된 예시 기록",
    "agent": "모든 대화와 인계 건",
    "admin": "모든 대화와 인계 건, 계정, 감사 기록",
}


def _describe(viewer: Viewer, service: SupportService) -> dict[str, Any]:
    settings = service.settings
    account = None
    if viewer.account_id:
        account = {
            "id": viewer.account_id,
            "username": viewer.username,
            "display_name": viewer.display_name,
            "customer_id": viewer.customer_id,
            "trial": viewer.trial,
        }
    return {
        "role": viewer.role,
        "role_label": accounts.ROLE_LABEL[viewer.role],
        "account": account,
        "can": {permission: viewer.can(permission) for permission in accounts.PERMISSIONS},
        "sees": SEES[viewer.role],
        "signup_available": settings.signup_enabled,
        "admin_login_available": settings.admin_password is not None,
        "desk_preview": settings.customer_desk_preview,
        "retention_days": settings.retention_days or None,
    }


def _start_session(
    service: SupportService, account: dict[str, Any], request: Request, response: Response, *, as_token: bool
) -> dict[str, Any]:
    """세션을 만들고 쿠키(또는 본문의 토큰)로 내준다. 돌려주는 값은 `/v1/auth/me` 와 같은 모양이다."""
    settings = service.settings
    hours = settings.session_hours_staff if account["role"] in accounts.STAFF else settings.session_hours_customer
    token = accounts.new_session_token()
    hashed = accounts.token_hash(token)
    expires = datetime.now(tz=UTC) + timedelta(hours=hours)
    service.repo.create_session(hashed, account["id"], expires.isoformat(timespec="milliseconds"))
    out = _describe(viewer_for(account, hashed), service)
    out["session_expires_at"] = expires.isoformat(timespec="seconds")
    if as_token:
        out["token"] = token
    else:
        response.set_cookie(SESSION_COOKIE, token, max_age=hours * 3600, httponly=True, samesite="lax", secure=_secure(request), path="/")
    return out


def _example_customer(service: SupportService, customer_id: str | None) -> dict[str, Any]:
    customers = service.customers()
    if customer_id is None:
        return customers[0]
    found = next((c for c in customers if c["customer_id"] == customer_id), None)
    if found is None:
        raise ServiceError(404, "customer_not_found", "예시 고객을 찾을 수 없습니다.")
    return found


def _guard_signup(service: SupportService, request: Request) -> None:
    if not service.settings.signup_enabled:
        raise ServiceError(403, "signup_disabled", "이 서버는 가입을 받지 않습니다. 관리자가 만든 계정으로 로그인해 주세요.")
    if service.repo.hit_rate(f"signup:{client_key(request)}") > service.settings.signups_per_hour:
        raise ServiceError(429, "too_many_signups", "계정을 많이 만들었습니다. 한 시간 뒤에 다시 해 주세요.")


async def _create_customer_account(
    service: SupportService, *, username: str, password: str, customer_id: str | None, trial: bool
) -> dict[str, Any]:
    customer = _example_customer(service, customer_id)
    account = service.repo.create_account(
        account_id=accounts.new_account_id(),
        username=username,
        password_hash=await accounts.hash_password_async(password),
        role="customer",
        display_name=customer["name"],
        customer_id=customer["customer_id"],
        trial=trial,
    )
    if account is None:
        raise ServiceError(409, "username_taken", "이미 쓰고 있는 아이디입니다.")
    service.audit(
        actor_id=account["id"], actor=username, role="customer", action="account.created",
        target=username, data={"role": "customer", "trial": trial, "customer_id": customer["customer_id"]},
    )  # fmt: skip
    return account


@router.get("/me", summary="지금 누구로 보고 있는지와 할 수 있는 일")
async def me(viewer: Viewer = Depends(get_viewer), service: SupportService = Depends(get_service)) -> dict[str, Any]:
    return _describe(viewer, service)


@router.post(
    "/signup",
    summary="고객 계정 만들기",
    description="아이디·비밀번호로 고객 계정을 만들고 바로 로그인한다. 계정은 예시 고객 한 명에 연결되고, 주문 데이터는 계정마다 따로 쓴다.",
)
async def signup(body: SignupBody, request: Request, response: Response, service: SupportService = Depends(get_service)) -> dict[str, Any]:
    _guard_signup(service, request)
    username = accounts.normalize_username(body.username)
    problem = accounts.username_problem(username) or accounts.password_problem(body.password, username=username)
    if problem:
        raise ServiceError(422, "invalid_credentials_format", problem)
    if username.startswith("guest-"):
        raise ServiceError(422, "invalid_credentials_format", "guest- 로 시작하는 아이디는 체험 계정에만 씁니다.")
    account = await _create_customer_account(service, username=username, password=body.password, customer_id=body.customer_id, trial=False)
    return _start_session(service, account, request, response, as_token=body.token)


@router.post(
    "/trial",
    summary="체험 계정 만들기",
    description="아이디·비밀번호를 서버가 정해 고객 계정을 만들고 바로 로그인한다. 정한 아이디·비밀번호는 이 응답에서만 보여 준다.",
)
async def trial(body: TrialBody, request: Request, response: Response, service: SupportService = Depends(get_service)) -> dict[str, Any]:
    _guard_signup(service, request)
    username, password = accounts.trial_credentials()
    account = await _create_customer_account(service, username=username, password=password, customer_id=body.customer_id, trial=True)
    out = _start_session(service, account, request, response, as_token=body.token)
    out["credentials"] = {"username": username, "password": password}
    return out


@router.post("/login", summary="로그인")
async def login(body: LoginBody, request: Request, response: Response, service: SupportService = Depends(get_service)) -> dict[str, Any]:
    if service.repo.hit_rate(f"login:{client_key(request)}") > LOGIN_ATTEMPTS_PER_HOUR:
        raise ServiceError(429, "too_many_attempts", "로그인 시도가 많습니다. 한 시간 뒤에 다시 해 주세요.")
    username = accounts.normalize_username(body.username or service.settings.admin_username)
    account = service.repo.account_by_username(username, with_hash=True)
    # 없는 아이디여도 해시 계산을 한 번 해서, 걸리는 시간으로 아이디가 있는지 알 수 없게 한다.
    stored = account["password_hash"] if account is not None else accounts.dummy_hash()
    matches = await accounts.verify_password_async(body.password, stored)
    if account is None or not matches or account["disabled"]:
        service.audit(actor_id=account["id"] if account else None, actor=username[:32], role="-", action="auth.login_failed")
        raise ServiceError(401, "wrong_credentials", "아이디 또는 비밀번호가 맞지 않습니다.")
    service.audit(actor_id=account["id"], actor=account["username"], role=account["role"], action="auth.login")
    return _start_session(service, account, request, response, as_token=body.token)


@router.post("/logout", summary="로그아웃")
async def logout(
    response: Response, viewer: Viewer = Depends(get_viewer), service: SupportService = Depends(get_service)
) -> dict[str, Any]:
    if viewer.session:
        service.repo.delete_session(viewer.session)
        audit(service, viewer, "auth.logout")
    response.delete_cookie(SESSION_COOKIE, path="/")
    return _describe(Viewer(), service)


@router.put("/password", summary="내 비밀번호 바꾸기", description="바꾸면 이 계정의 다른 세션(다른 브라우저)이 모두 끊긴다.")
async def change_password(
    body: PasswordChange, request: Request, viewer: Viewer = Depends(require_login), service: SupportService = Depends(get_service)
) -> dict[str, Any]:
    assert viewer.account_id and viewer.username
    if service.repo.hit_rate(f"login:{client_key(request)}") > LOGIN_ATTEMPTS_PER_HOUR:
        raise ServiceError(429, "too_many_attempts", "시도가 많습니다. 한 시간 뒤에 다시 해 주세요.")
    stored = service.repo.password_hash(viewer.account_id) or accounts.dummy_hash()
    if not await accounts.verify_password_async(body.current_password, stored):
        raise ServiceError(401, "wrong_credentials", "지금 비밀번호가 맞지 않습니다.")
    problem = accounts.password_problem(body.new_password, username=viewer.username)
    if problem:
        raise ServiceError(422, "invalid_credentials_format", problem)
    service.repo.update_account(viewer.account_id, password_hash=await accounts.hash_password_async(body.new_password))
    ended = service.repo.delete_sessions_for(viewer.account_id, keep=viewer.session)
    audit(service, viewer, "account.password_changed", viewer.username, {"sessions_ended": ended})
    return {"changed": True, "sessions_ended": ended}


@router.put(
    "/customer",
    summary="내 계정이 쓰는 예시 고객 바꾸기",
    description="고객 계정은 예시 고객 한 명에 연결된다. 데모에서 여러 고객의 문의 예시를 해 볼 수 있게 계정 주인이 바꿀 수 있다. "
    "바꾼 뒤에 시작하는 대화부터 적용된다.",
)
async def link_customer(
    body: CustomerLink, viewer: Viewer = Depends(require_login), service: SupportService = Depends(get_service)
) -> dict[str, Any]:
    assert viewer.account_id
    if viewer.role != "customer":
        raise ServiceError(403, "customer_only", "고객 계정만 바꿀 수 있습니다.")
    customer = _example_customer(service, body.customer_id)
    if customer["customer_id"] != viewer.customer_id:
        service.repo.update_account(viewer.account_id, customer_id=customer["customer_id"], display_name=customer["name"])
        audit(service, viewer, "account.customer_linked", viewer.username, {"customer_id": customer["customer_id"]})
    account = service.repo.get_account(viewer.account_id)
    assert account is not None
    return _describe(viewer_for(account, viewer.session), service)


# ---- 계정 관리·감사 기록(관리자) ----------------------------------------------------

admin = APIRouter(prefix="/v1", tags=["계정·감사 기록"])


def _public(account: dict[str, Any]) -> dict[str, Any]:
    return {
        **account,
        "trial": bool(account["trial"]),
        "disabled": bool(account["disabled"]),
        "role_label": accounts.ROLE_LABEL[account["role"]],
    }


@admin.get("/accounts", summary="계정 목록(관리자 전용)")
async def list_accounts(
    include_trial: bool = Query(default=False, description="true 면 체험 계정도 함께 준다"),
    _: Viewer = Depends(require_admin),
    service: SupportService = Depends(get_service),
) -> dict[str, Any]:
    rows = service.repo.list_accounts(include_trial=include_trial)
    return {"accounts": [_public(a) for a in rows], "counts": service.repo.count_accounts()}


@admin.post("/accounts", summary="계정 만들기(관리자 전용)", description="상담원·관리자 계정은 여기서만 만든다.")
async def create_account(
    body: AccountCreate, viewer: Viewer = Depends(require_admin), service: SupportService = Depends(get_service)
) -> dict[str, Any]:
    username = accounts.normalize_username(body.username)
    problem = accounts.username_problem(username) or accounts.password_problem(body.password, username=username)
    if problem:
        raise ServiceError(422, "invalid_credentials_format", problem)
    customer = _example_customer(service, body.customer_id) if body.role == "customer" else None
    account = service.repo.create_account(
        account_id=accounts.new_account_id(),
        username=username,
        password_hash=await accounts.hash_password_async(body.password),
        role=body.role,
        display_name=body.display_name.strip() or (customer["name"] if customer else username),
        customer_id=customer["customer_id"] if customer else None,
    )
    if account is None:
        raise ServiceError(409, "username_taken", "이미 쓰고 있는 아이디입니다.")
    audit(service, viewer, "account.created", username, {"role": body.role})
    return _public(account)


@admin.patch(
    "/accounts/{account_id}",
    summary="계정 고치기(관리자 전용)",
    description="끄기·켜기, 역할, 이름, 비밀번호. 끄거나 역할·비밀번호를 바꾸면 그 계정의 세션이 모두 끊긴다. 자기 계정은 끄거나 역할을 바꿀 수 없다.",
)
async def update_account(
    account_id: str, body: AccountUpdate, viewer: Viewer = Depends(require_admin), service: SupportService = Depends(get_service)
) -> dict[str, Any]:
    account = service.repo.get_account(account_id)
    if account is None:
        raise ServiceError(404, "account_not_found", "계정을 찾을 수 없습니다.")
    fields: dict[str, Any] = {}
    if body.disabled is not None and bool(account["disabled"]) != body.disabled:
        fields["disabled"] = 1 if body.disabled else 0
    if body.role is not None and body.role != account["role"]:
        fields["role"] = body.role
        if body.role == "customer" and not account["customer_id"]:
            fields["customer_id"] = _example_customer(service, None)["customer_id"]
    if account_id == viewer.account_id and ("disabled" in fields or "role" in fields):
        raise ServiceError(409, "own_account", "자기 계정은 끄거나 역할을 바꿀 수 없습니다.")
    if body.display_name is not None and body.display_name.strip() and body.display_name.strip() != account["display_name"]:
        fields["display_name"] = body.display_name.strip()
    if body.password is not None:
        problem = accounts.password_problem(body.password, username=account["username"])
        if problem:
            raise ServiceError(422, "invalid_credentials_format", problem)
        fields["password_hash"] = await accounts.hash_password_async(body.password)
    if fields:
        service.repo.update_account(account_id, **fields)
        ended = 0
        if {"disabled", "role", "password_hash"} & fields.keys():
            ended = service.repo.delete_sessions_for(account_id, keep=viewer.session if account_id == viewer.account_id else None)
        changed = sorted("password" if key == "password_hash" else key for key in fields)
        audit(service, viewer, "account.updated", account["username"], {"changed": changed, "sessions_ended": ended})
    updated = service.repo.get_account(account_id)
    assert updated is not None
    return _public(updated)


@admin.get(
    "/audit",
    summary="감사 기록(관리자 전용)",
    description="누가 무엇을 했는지: 로그인·로그인 실패·로그아웃, 계정 만들기·고치기, 인계 건 맡기·답하기·종료, 검토 표시, 장애 재현 설정. "
    "고치거나 지우는 API 는 없다.",
)
async def audit_log(
    action: str | None = Query(default=None, description="auth.login | account.created | handoff.claimed | review.marked …"),
    actor: str | None = Query(default=None, description="아이디"),
    limit: int = Query(default=100, ge=1, le=500),
    _: Viewer = Depends(require_admin),
    service: SupportService = Depends(get_service),
) -> dict[str, Any]:
    return {"entries": service.repo.audit_log(action=action, actor=actor, limit=limit)}
