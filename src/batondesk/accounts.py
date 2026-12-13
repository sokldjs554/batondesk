"""사용자 계정: 아이디·비밀번호 규칙, 비밀번호 해시, 세션 토큰, 역할별 권한.

- 비밀번호는 scrypt(표준 라이브러리 `hashlib.scrypt`)로 해시해 둔다. 계정마다 소금이 다르다.
- 세션 토큰은 무작위 값이고, 저장소에는 그 SHA-256 만 둔다.
- 2단계 인증은 TOTP(RFC 6238: HMAC-SHA1, 6자리, 30초, 앞뒤 한 구간 허용)를 표준 라이브러리만으로 계산한다.
  복구 코드와 비밀번호 재설정 토큰은 무작위 값이고 저장소에는 SHA-256 만 둔다.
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
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Literal
from urllib.parse import quote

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


# ---- 이메일 --------------------------------------------------------------------------

EMAIL_MAX = 254
EMAIL_RE = re.compile(r"^[a-z0-9._%+-]{1,64}@[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?\.[a-z]{2,24}$")


def normalize_email(raw: str) -> str:
    """공백을 떼고 소문자로 맞춘다. 같은 주소를 대소문자만 달리 적어도 같은 값이 된다."""
    return raw.strip().lower()


def email_problem(email: str) -> str | None:
    """`normalize_email` 을 거친 값을 검사한다. 줄바꿈·공백이 든 값(메일 머리글 주입)은 모양 검사에서 걸러진다."""
    if len(email) > EMAIL_MAX or not EMAIL_RE.fullmatch(email):
        return "이메일 주소 모양이 맞지 않습니다."
    return None


def mask_email(email: str) -> str:
    """화면에 보일 때 쓰는 가린 모양: `h***@example.com`."""
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"


def email_key(email: str) -> str:
    """주소별 한도를 세는 키. 주소 자체를 한도 표에 두지 않는다."""
    return hashlib.sha256(f"batondesk-email:{email}".encode()).hexdigest()[:24]


# ---- 2단계 인증(TOTP, RFC 6238) ---------------------------------------------------------

TOTP_DIGITS = 6
TOTP_PERIOD = 30
TOTP_WINDOW = 1  # 지금 구간 앞뒤로 이만큼의 구간까지 받는다(시계 어긋남)
TOTP_ISSUER = "BatonDesk"
RECOVERY_CODE_COUNT = 8
RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # 헷갈리는 글자(i l o 0 1)를 뺐다


def time_now() -> float:
    """지금 시각(초). 시험에서 시계를 움직이려고 한 곳으로 모았다."""
    return time.time()


def new_totp_secret() -> str:
    """160비트 무작위 비밀을 base32(패딩 없음)로. 인증 앱에 그대로 넣는다."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _b32decode(secret: str) -> bytes:
    cleaned = secret.replace(" ", "").upper()
    return base64.b32decode(cleaned + "=" * (-len(cleaned) % 8))


def hotp(secret: str, counter: int, digits: int = TOTP_DIGITS) -> str:
    """RFC 4226: HMAC-SHA1 로 구한 값에서 동적 절단으로 `digits` 자리를 뽑는다."""
    digest = hmac.new(_b32decode(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10**digits).zfill(digits)


def totp_step(at: float) -> int:
    return int(at // TOTP_PERIOD)


def totp_code(secret: str, at: float, digits: int = TOTP_DIGITS) -> str:
    return hotp(secret, totp_step(at), digits)


def clean_totp_code(raw: str) -> str | None:
    """공백·가운데 줄을 뗀 6자리 숫자. 그런 모양이 아니면 None."""
    cleaned = re.sub(r"[\s-]", "", raw)
    return cleaned if re.fullmatch(rf"\d{{{TOTP_DIGITS}}}", cleaned) else None


def totp_match(secret: str, code: str, at: float, *, window: int = TOTP_WINDOW) -> int | None:
    """코드가 맞는 30초 구간 번호. 맞는 구간이 없으면 None. 모든 구간을 같은 방식으로 견준다."""
    step, found = totp_step(at), None
    for candidate in range(step - window, step + window + 1):
        if hmac.compare_digest(hotp(secret, candidate), code) and found is None:
            found = candidate
    return found


def otpauth_uri(secret: str, account_name: str, issuer: str = TOTP_ISSUER) -> str:
    label = quote(f"{issuer}:{account_name}", safe="")
    return (
        f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer, safe='')}&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_PERIOD}"
    )


def new_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    """`abcde-fghjk` 모양의 일회용 복구 코드(50비트). 만든 사람에게 한 번만 보여 준다."""
    codes = []
    for _ in range(count):
        raw = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(10))
        codes.append(f"{raw[:5]}-{raw[5:]}")
    return codes


def clean_recovery_code(raw: str) -> str | None:
    cleaned = re.sub(r"[\s-]", "", raw).lower()
    return cleaned if len(cleaned) == 10 and all(ch in RECOVERY_ALPHABET for ch in cleaned) else None


def recovery_hash(account_id: str, cleaned_code: str) -> str:
    return hashlib.sha256(f"batondesk-recovery:{account_id}:{cleaned_code}".encode()).hexdigest()


# ---- 비밀번호 재설정 토큰 ----------------------------------------------------------------

RESET_TOKEN_MINUTES = 30


def new_reset_token() -> str:
    return secrets.token_urlsafe(32)


def reset_token_hash(token: str) -> str:
    return hashlib.sha256(f"batondesk-reset:{token}".encode()).hexdigest()
