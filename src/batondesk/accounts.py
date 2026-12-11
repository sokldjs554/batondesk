"""사용자 계정: 아이디·비밀번호 규칙, 비밀번호 해시, 세션 토큰, 역할별 권한.

- 비밀번호는 scrypt(표준 라이브러리 `hashlib.scrypt`)로 해시해 둔다. 계정마다 소금이 다르다.
- 세션 토큰은 무작위 값이고, 저장소에는 그 SHA-256 만 둔다.
- 역할은 셋이다. 고객(customer)은 자기 대화만, 상담원(agent)은 모든 대화와 인계 건을,
  관리자(admin)는 거기에 더해 계정 관리·감사 기록·검토 표시를 다룬다.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import hmac
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from typing import Literal

Role = Literal["customer", "agent", "admin"]
ROLES: tuple[Role, ...] = ("customer", "agent", "admin")
STAFF: tuple[Role, ...] = ("agent", "admin")
ROLE_LABEL: dict[str, str] = {"customer": "고객", "agent": "상담원", "admin": "관리자", "visitor": "방문자"}

# 역할이 할 수 있는 일. 화면과 문서(`GET /v1/auth/me` 의 `can`)가 이 표를 그대로 쓴다.
PERMISSIONS: dict[str, tuple[str, ...]] = {
    "start_conversation": ("customer", "agent", "admin"),
    "see_all_conversations": ("agent", "admin"),
    "work_handoffs": ("agent", "admin"),
    "mark_review": ("admin",),
    "manage_accounts": ("admin",),
    "read_audit_log": ("admin",),
}

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,31}$")
PASSWORD_MIN = 8
PASSWORD_MAX = 128

# scrypt 비용. N=2^14, r=8 이면 한 번에 메모리 16MB, 수십 밀리초가 든다.
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
KEY_LEN = 32


def can(role: str, permission: str) -> bool:
    return role in PERMISSIONS[permission]


def normalize_username(raw: str) -> str:
    return raw.strip().lower()


def username_problem(username: str) -> str | None:
    if not USERNAME_RE.match(username):
        return "아이디는 영문 소문자·숫자로 시작하는 3~32자여야 합니다(영문 소문자, 숫자, ._- 만)."
    return None


def password_problem(password: str, *, username: str = "") -> str | None:
    if len(password) < PASSWORD_MIN:
        return f"비밀번호는 {PASSWORD_MIN}자 이상이어야 합니다."
    if len(password) > PASSWORD_MAX:
        return f"비밀번호는 {PASSWORD_MAX}자 이하여야 합니다."
    if username and password.lower() == username.lower():
        return "아이디와 같은 비밀번호는 쓸 수 없습니다."
    return None


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def hash_password(password: str, *, n: int = SCRYPT_N) -> str:
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=n, r=SCRYPT_R, p=SCRYPT_P, dklen=KEY_LEN)
    return f"scrypt${n}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(key)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, key = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(key)
        given = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=len(expected))
    except ValueError:
        return False
    return hmac.compare_digest(given, expected)


# scrypt 한 번이 메모리 16MB 쯤을 쓴다. 요청마다 다른 스레드에서 돌리면 스레드마다 그만큼을 쥐고 놓지 않아
# (동시 가입 20건에 상주 메모리 +110MB) 작은 인스턴스의 한도를 넘긴다. 해시는 전용 스레드 하나에서 차례로 돌린다.
_HASHER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scrypt")


async def hash_password_async(password: str) -> str:
    return await asyncio.get_running_loop().run_in_executor(_HASHER, hash_password, password)


async def verify_password_async(password: str, stored: str) -> bool:
    return await asyncio.get_running_loop().run_in_executor(_HASHER, verify_password, password, stored)


@functools.cache
def dummy_hash() -> str:
    """없는 아이디로 로그인해도 있는 아이디와 같은 시간이 걸리게 견줄 해시. 처음 쓸 때 한 번 만든다."""
    return hash_password(secrets.token_hex(16))


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(f"batondesk-session:{token}".encode()).hexdigest()


def new_account_id() -> str:
    return secrets.token_hex(8)


def trial_credentials() -> tuple[str, str]:
    """체험 계정의 아이디와 비밀번호. 비밀번호는 만든 사람에게 한 번만 보여 준다."""
    return f"guest-{secrets.token_hex(4)}", secrets.token_urlsafe(12)
