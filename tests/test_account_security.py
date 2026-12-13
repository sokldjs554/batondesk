"""계정 보안: 2단계 인증(TOTP), 이메일, 비밀번호 찾기.

- TOTP 계산은 RFC 4226·6238 의 공개 시험값으로 맞춘다.
- HTTP 흐름은 `client` 로 돌린다(SQLite, `BATONDESK_TEST_DATABASE_URL` 이 있으면 Postgres 도).
- 재설정 메일은 이 파일이 127.0.0.1 에 띄운 가짜 SMTP 서버로 받는다. 서버 쪽 코드는 진짜 `smtplib` 로 보낸다.
  실제 메일 제공사로는 보내지 않았다(자격 증명이 없다).
"""

from __future__ import annotations

import base64
import itertools
import json
import re
import socket
import socketserver
import sqlite3
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from batondesk import accounts, mailer
from batondesk.api import auth
from batondesk.service import SupportService
from batondesk.settings import Settings
from batondesk.store.db import Database, schema_version
from batondesk.store.schema import MIGRATIONS, SCHEMA_VERSION

from .test_accounts import ADMIN_PASSWORD, GOOD, _admin, _make, _service, browser

NEW = "a brand new password"
RFC_SECRET = base64.b32encode(b"12345678901234567890").decode().rstrip("=")  # RFC 4226·6238 부록의 SHA-1 시험 비밀


# ---- 가짜 SMTP 서버 ------------------------------------------------------------------


@dataclass
class FakeSmtp:
    """받은 메일을 모아 두는 최소한의 SMTP 수신기(EHLO·AUTH PLAIN·MAIL·RCPT·DATA·QUIT)."""

    port: int = 0
    messages: list[EmailMessage] = field(default_factory=list)
    envelopes: list[tuple[str, list[str]]] = field(default_factory=list)
    auth_lines: list[str] = field(default_factory=list)
    refuse: bool = False  # True 면 접속을 421 로 거절한다
    _server: socketserver.ThreadingTCPServer | None = None

    def start(self) -> None:
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def reply(self, *lines: str) -> None:
                self.wfile.write(("\r\n".join(lines) + "\r\n").encode())
                self.wfile.flush()

            def handle(self) -> None:
                if outer.refuse:
                    self.reply("421 closing")
                    return
                self.reply("220 fake.example.com ESMTP")
                sender: str = ""
                rcpts: list[str] = []
                while line := self.rfile.readline():
                    text = line.decode(errors="replace").strip()
                    verb = text.split(" ", 1)[0].upper()
                    if verb == "EHLO":
                        self.reply("250-fake.example.com", "250 AUTH PLAIN")
                    elif verb == "AUTH":
                        outer.auth_lines.append(text)
                        self.reply("235 ok")
                    elif verb == "MAIL":
                        sender, rcpts = text.split(":", 1)[1].strip(), []
                        self.reply("250 ok")
                    elif verb == "RCPT":
                        rcpts.append(text.split(":", 1)[1].strip())
                        self.reply("250 ok")
                    elif verb == "DATA":
                        self.reply("354 go")
                        raw = b""
                        while (chunk := self.rfile.readline()) not in (b".\r\n", b""):
                            raw += chunk[1:] if chunk.startswith(b"..") else chunk
                        outer.messages.append(message_from_bytes(raw, policy=policy.default))  # type: ignore[arg-type]
                        outer.envelopes.append((sender, rcpts))
                        self.reply("250 queued")
                    elif verb == "QUIT":
                        self.reply("221 bye")
                        return
                    else:
                        self.reply("250 ok")

        socketserver.ThreadingTCPServer.allow_reuse_address = True
        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    def bodies(self) -> list[str]:
        return [str(m.get_body(("plain",)).get_content()) for m in self.messages]  # type: ignore[union-attr]

    def tokens(self) -> list[str]:
        found = [re.search(r"/reset#token=([A-Za-z0-9_-]+)", body) for body in self.bodies()]
        return [m.group(1) for m in found if m]


@pytest.fixture
def smtp() -> Iterator[FakeSmtp]:
    server = FakeSmtp()
    server.start()
    try:
        yield server
    finally:
        server.stop()


@dataclass
class Clock:
    now: float = 1_800_000_000.0  # 30초 구간의 처음


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(accounts, "time_now", lambda: fake.now)
    return fake


def configure(client: TestClient, **changes: Any) -> SupportService:
    service = _service(client)
    service.settings = service.settings.model_copy(update=changes)
    return service


def configure_mail(client: TestClient, smtp: FakeSmtp, **changes: Any) -> SupportService:
    mail: dict[str, Any] = {
        "smtp_host": "127.0.0.1",
        "smtp_port": smtp.port,
        "smtp_from": "BatonDesk <noreply@example.com>",
        "smtp_starttls": False,
        "public_url": "https://desk.example.com/",
    }
    return configure(client, **(mail | changes))


_ips = itertools.count(1)


def fresh_ip() -> dict[str, str]:
    """요청마다 다른 접속 주소로 보이게 한다(주소별 시도 한도에 걸리지 않으려고)."""
    return {"x-forwarded-for": f"198.51.100.{next(_ips)}"}


def login(client: TestClient, username: str, password: str, code: str | None = None) -> Any:
    body: dict[str, Any] = {"username": username, "password": password}
    if code is not None:
        body["totp_code"] = code
    return client.post("/v1/auth/login", json=body, headers=fresh_ip())


def error_code(response: Any) -> str:
    return str(response.json()["error"]["code"])


def wrong_code(secret: str, at: float) -> str:
    valid = {accounts.totp_code(secret, at + offset) for offset in (-30, 0, 30)}
    return next(f"{n:06d}" for n in range(1, 10**6) if f"{n:06d}" not in valid)


def enrol(client: TestClient, clock: Clock, password: str = GOOD) -> tuple[str, list[str]]:
    """로그인한 계정으로 2단계 인증을 켜고 (비밀, 복구 코드)를 돌려준다. 확인에 쓴 구간은 그 뒤로 못 쓴다."""
    started = client.post("/v1/auth/totp/setup", json={"password": password})
    assert started.status_code == 200, started.text
    secret = started.json()["secret"]
    done = client.post("/v1/auth/totp/enable", json={"code": accounts.totp_code(secret, clock.now)})
    assert done.status_code == 200, done.text
    return secret, list(done.json()["recovery_codes"])


def signup(client: TestClient, username: str = "haneul01", **extra: Any) -> dict[str, Any]:
    response = client.post("/v1/auth/signup", json={"username": username, "password": GOOD, **extra}, headers=fresh_ip())
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def audit_actions(client: TestClient) -> list[dict[str, Any]]:
    """감사 기록 전체(오래된 것부터). API 와 같은 저장소 함수로 읽는다."""
    return list(reversed(_service(client).repo.audit_log(limit=500)))


# ---- TOTP 계산(RFC) ------------------------------------------------------------------


def test_hotp_matches_the_rfc_4226_test_values() -> None:
    expected = ["755224", "287082", "359152", "969429", "338314", "254676", "287922", "162583", "399871", "520489"]
    assert [accounts.hotp(RFC_SECRET, counter) for counter in range(10)] == expected


def test_totp_matches_the_rfc_6238_sha1_test_values() -> None:
    vectors = {
        59: "94287082",
        1111111109: "07081804",
        1111111111: "14050471",
        1234567890: "89005924",
        2000000000: "69279037",
        20000000000: "65353130",
    }
    for at, code in vectors.items():
        assert accounts.totp_code(RFC_SECRET, at, digits=8) == code, at
    assert accounts.totp_code(RFC_SECRET, 59) == "287082", "6자리는 같은 값의 끝 6자리가 아니라 같은 절단값의 나머지다"


def test_totp_window_accepts_one_step_each_way_and_reports_the_step() -> None:
    secret, at = accounts.new_totp_secret(), 1_800_000_015.0
    step = accounts.totp_step(at)
    for offset in (-1, 0, 1):
        code = accounts.totp_code(secret, at + offset * accounts.TOTP_PERIOD)
        assert accounts.totp_match(secret, code, at) == step + offset
    for offset in (-3, 3):
        assert accounts.totp_match(secret, accounts.totp_code(secret, at + offset * accounts.TOTP_PERIOD), at) is None
    assert accounts.totp_match(secret, wrong_code(secret, at), at) is None


def test_totp_secret_uri_and_code_cleaning() -> None:
    secret = accounts.new_totp_secret()
    assert re.fullmatch(r"[A-Z2-7]{32}", secret) and secret != accounts.new_totp_secret(), "160비트, base32, 패딩 없음"
    parsed = urlparse(accounts.otpauth_uri(secret, "haneul 01"))
    query = parse_qs(parsed.query)
    assert parsed.scheme == "otpauth" and parsed.netloc == "totp" and parsed.path == "/BatonDesk%3Ahaneul%2001"
    assert query == {"secret": [secret], "issuer": ["BatonDesk"], "algorithm": ["SHA1"], "digits": ["6"], "period": ["30"]}
    assert accounts.clean_totp_code(" 123 456 ") == "123456" and accounts.clean_totp_code("123-456") == "123456"
    for bad in ["12345", "1234567", "abcdef", "", "12345a"]:
        assert accounts.clean_totp_code(bad) is None, bad


def test_recovery_codes_are_random_formatted_and_hashed_per_account() -> None:
    codes = accounts.new_recovery_codes()
    assert len(codes) == 8 and len(set(codes)) == 8
    assert all(re.fullmatch(r"[a-z2-9]{5}-[a-z2-9]{5}", code) for code in codes)
    cleaned = accounts.clean_recovery_code(codes[0].upper().replace("-", " "))
    assert cleaned == codes[0].replace("-", "")
    assert accounts.clean_recovery_code("short") is None and accounts.clean_recovery_code("abcde-fghi0") is None
    assert accounts.recovery_hash("a1", cleaned or "") != accounts.recovery_hash("a2", cleaned or "")
    assert cleaned and cleaned not in accounts.recovery_hash("a1", cleaned)


def test_email_rules() -> None:
    assert accounts.normalize_email("  Haneul@Example.COM ") == "haneul@example.com"
    for good in ["a@example.com", "first.last+tag@sub.example.co.kr"]:
        assert accounts.email_problem(good) is None, good
    for bad in [
        "",
        "plain",
        "a@b",
        "a@@example.com",
        "a b@example.com",
        "a@example.com\r\nBcc: x@example.com",
        "a@example.com\n",
        "x" * 250 + "@example.com",
    ]:
        assert accounts.email_problem(bad), bad
    assert accounts.mask_email("haneul@example.com") == "h***@example.com"
    assert "haneul" not in accounts.email_key("haneul@example.com")


# ---- 2단계 인증: 켜기 ------------------------------------------------------------------


def test_enrolment_needs_the_password_and_stays_off_until_a_valid_code(client: TestClient, clock: Clock) -> None:
    signup(client)
    me = client.get("/v1/auth/me").json()
    assert me["security"] == {"totp_enabled": False, "totp_setup_needed": False, "email_hint": None}

    wrong = client.post("/v1/auth/totp/setup", json={"password": "not this one"})
    assert wrong.status_code == 401 and error_code(wrong) == "wrong_credentials"
    with browser(client):
        assert client.post("/v1/auth/totp/setup", json={"password": GOOD}).status_code == 401, "로그인해야 한다"

    started = client.post("/v1/auth/totp/setup", json={"password": GOOD}).json()
    secret = started["secret"]
    assert started["otpauth_uri"].startswith("otpauth://totp/BatonDesk%3Ahaneul01?secret=" + secret)
    assert started["digits"] == 6 and started["period"] == 30

    assert login(client, "haneul01", GOOD).status_code == 200, "확인하기 전에는 로그인에 코드를 요구하지 않는다"
    assert client.get("/v1/auth/me").json()["security"]["totp_enabled"] is False
    no_setup = client.post("/v1/auth/totp/enable", json={"code": "123456"})
    assert no_setup.status_code == 401 and error_code(no_setup) == "invalid_totp"
    bad = client.post("/v1/auth/totp/enable", json={"code": wrong_code(secret, clock.now)})
    assert bad.status_code == 401 and error_code(bad) == "invalid_totp"
    assert client.post("/v1/auth/totp/enable", json={"code": "abc"}).status_code == 401

    again = client.post("/v1/auth/totp/setup", json={"password": GOOD}).json()["secret"]
    assert again != secret, "다시 시작하면 앞선 비밀은 버려진다"
    stale = client.post("/v1/auth/totp/enable", json={"code": accounts.totp_code(secret, clock.now)})
    assert stale.status_code == 401, "버려진 비밀의 코드는 받지 않는다"

    done = client.post("/v1/auth/totp/enable", json={"code": accounts.totp_code(again, clock.now)})
    assert done.status_code == 200 and done.json()["enabled"] is True and len(done.json()["recovery_codes"]) == 8
    assert client.get("/v1/auth/me").json()["security"]["totp_enabled"] is True
    taken = client.post("/v1/auth/totp/setup", json={"password": GOOD})
    assert taken.status_code == 409 and error_code(taken) == "totp_already_enabled"
    repeat = client.post("/v1/auth/totp/enable", json={"code": accounts.totp_code(again, clock.now + 30)})
    assert repeat.status_code == 409 and error_code(repeat) == "totp_setup_missing"


def test_enabling_before_starting_or_after_the_setup_expired_is_refused(client: TestClient, clock: Clock) -> None:
    me = signup(client)
    service = _service(client)
    unstarted = client.post("/v1/auth/totp/enable", json={"code": "123456"})
    assert unstarted.status_code == 409 and error_code(unstarted) == "totp_setup_missing"
    secret = client.post("/v1/auth/totp/setup", json={"password": GOOD}).json()["secret"]
    service.repo.db.execute("UPDATE accounts SET totp_pending_at = ? WHERE id = ?", ("2000-01-01T00:00:00.000+00:00", me["account"]["id"]))
    expired = client.post("/v1/auth/totp/enable", json={"code": accounts.totp_code(secret, clock.now)})
    assert expired.status_code == 409 and error_code(expired) == "totp_setup_missing"


def test_only_hashes_of_recovery_codes_are_stored_and_nothing_secret_is_audited(client: TestClient, clock: Clock) -> None:
    me = signup(client)
    secret, codes = enrol(client, clock)
    service = _service(client)
    stored = service.repo.db.all("SELECT * FROM recovery_codes WHERE account_id = ?", (me["account"]["id"],))
    assert len(stored) == 8 and all(row["used_at"] is None for row in stored)
    flat = json.dumps(stored)
    assert all(code not in flat and code.replace("-", "") not in flat for code in codes)
    assert {row["code_hash"] for row in stored} == {accounts.recovery_hash(me["account"]["id"], c.replace("-", "")) for c in codes}

    log = json.dumps(audit_actions(client))
    assert "auth.totp_enabled" in log
    assert secret not in log and not any(code in log for code in codes) and accounts.totp_code(secret, clock.now) not in log


# ---- 2단계 인증: 로그인 ------------------------------------------------------------------


def test_login_asks_for_the_code_only_after_the_password_is_right(client: TestClient, clock: Clock) -> None:
    signup(client)
    signup_other = client.post("/v1/auth/signup", json={"username": "plain01", "password": GOOD}, headers=fresh_ip())
    assert signup_other.status_code == 200
    with browser(client):
        login(client, "haneul01", GOOD)
        secret, _ = enrol(client, clock)
    with browser(client):
        need = login(client, "haneul01", GOOD)
        assert need.status_code == 401 and error_code(need) == "totp_required"
        assert "bd_session" not in need.cookies and client.get("/v1/auth/me").json()["role"] == "visitor"

        # 비밀번호가 틀리면 2단계 인증을 켰는지 알 수 없다: 켠 계정과 안 켠 계정의 틀린 비밀번호 응답이 같다.
        with_2fa = login(client, "haneul01", "wrong password")
        without = login(client, "plain01", "wrong password")
        missing = login(client, "nobody99", "wrong password")
        assert {r.status_code for r in (with_2fa, without, missing)} == {401}
        assert with_2fa.json() == without.json() == missing.json() and error_code(with_2fa) == "wrong_credentials"
        coded_wrong_password = login(client, "haneul01", "wrong password", accounts.totp_code(secret, clock.now + 30))
        assert error_code(coded_wrong_password) == "wrong_credentials"

        clock.now += 30
        bad = login(client, "haneul01", GOOD, wrong_code(secret, clock.now))
        assert bad.status_code == 401 and error_code(bad) == "invalid_totp"
        assert (
            login(client, "haneul01", GOOD, "").status_code == 401 and error_code(login(client, "haneul01", GOOD, "  ")) == "totp_required"
        )

        ok = login(client, "haneul01", GOOD, accounts.totp_code(secret, clock.now))
        assert ok.status_code == 200 and ok.json()["role"] == "customer" and ok.json()["security"]["totp_enabled"] is True
        assert client.get("/v1/auth/me").json()["role"] == "customer"
        token_login = client.post(
            "/v1/auth/login",
            json={"username": "haneul01", "password": GOOD, "token": True, "totp_code": accounts.totp_code(secret, clock.now + 30)},
            headers=fresh_ip(),
        )
        assert token_login.status_code == 200 and token_login.json()["token"], "토큰 로그인도 같은 규칙이다"


def test_a_used_code_cannot_be_used_again_and_older_steps_are_refused(client: TestClient, clock: Clock) -> None:
    signup(client)
    secret, _ = enrol(client, clock)  # 확인에 쓴 구간 = 지금 구간
    with browser(client):
        same = login(client, "haneul01", GOOD, accounts.totp_code(secret, clock.now))
        assert same.status_code == 401 and error_code(same) == "invalid_totp", "켤 때 쓴 코드를 곧바로 로그인에 다시 쓸 수 없다"
        older = login(client, "haneul01", GOOD, accounts.totp_code(secret, clock.now - 30))
        assert error_code(older) == "invalid_totp", "이미 쓴 구간보다 앞 구간도 받지 않는다"

        ahead = accounts.totp_code(secret, clock.now + 30)  # 다음 구간의 코드는 허용 범위 안이다
        first = login(client, "haneul01", GOOD, ahead)
        assert first.status_code == 200
    with browser(client):
        replay = login(client, "haneul01", GOOD, ahead)
        assert replay.status_code == 401 and error_code(replay) == "invalid_totp", "같은 코드를 두 번 받지 않는다"
        assert error_code(login(client, "haneul01", GOOD, accounts.totp_code(secret, clock.now))) == "invalid_totp"
        clock.now += 60
        assert login(client, "haneul01", GOOD, accounts.totp_code(secret, clock.now)).status_code == 200

    service = _service(client)
    row = service.repo.totp_state(service.repo.account_by_username("haneul01")["id"])  # type: ignore[index]
    assert row is not None and row["totp_last_step"] == accounts.totp_step(clock.now)


def test_replay_is_refused_atomically_in_the_store(client: TestClient, clock: Clock) -> None:
    me = signup(client)
    enrol(client, clock)
    repo = _service(client).repo
    step = accounts.totp_step(clock.now) + 5
    assert repo.claim_totp_step(me["account"]["id"], step) is True
    assert repo.claim_totp_step(me["account"]["id"], step) is False
    assert repo.claim_totp_step(me["account"]["id"], step - 1) is False
    assert repo.claim_totp_step(me["account"]["id"], step + 1) is True


def test_a_recovery_code_logs_in_once_and_is_audited(client: TestClient, clock: Clock) -> None:
    signup(client)
    _, codes = enrol(client, clock)
    with browser(client):
        first = login(client, "haneul01", GOOD, codes[0].upper())  # 대소문자는 가리지 않는다
        assert first.status_code == 200
    with browser(client):
        again = login(client, "haneul01", GOOD, codes[0])
        assert again.status_code == 401 and error_code(again) == "invalid_totp", "복구 코드는 한 번만 쓴다"
        assert login(client, "haneul01", GOOD, codes[1].replace("-", " ")).status_code == 200
        assert error_code(login(client, "haneul01", GOOD, "abcde-fghjk")) == "invalid_totp"
    entries = [e for e in audit_actions(client) if e["actor"] == "haneul01"]
    used = [e for e in entries if e["action"] == "auth.recovery_code_used"]
    assert [e["data"] for e in used] == [{"remaining": 7}, {"remaining": 6}]
    assert not any(c in json.dumps(entries) for c in codes)
    failed = [e for e in entries if e["action"] == "auth.login_failed"]
    assert failed and all(e["data"] == {"reason": "totp"} for e in failed)


def test_guessing_codes_is_limited_per_account_whatever_the_address(client: TestClient, clock: Clock) -> None:
    signup(client)
    secret, _ = enrol(client, clock)
    clock.now += 30
    with browser(client):
        bad = wrong_code(secret, clock.now)
        # 켤 때 확인한 시도 한 번도 같은 계정의 횟수에 들어 있다.
        statuses = [login(client, "haneul01", GOOD, bad).status_code for _ in range(auth.TOTP_ATTEMPTS_PER_HOUR)]
        assert statuses == [401] * (auth.TOTP_ATTEMPTS_PER_HOUR - 1) + [429]
        blocked = login(client, "haneul01", GOOD, accounts.totp_code(secret, clock.now))
        assert blocked.status_code == 429 and error_code(blocked) == "too_many_attempts", "맞는 코드도 한도를 넘으면 받지 않는다"
        assert login(client, "haneul01", GOOD).status_code == 401, "코드를 묻는 요청은 한도에 들어가지 않는다"
        assert login(client, "plain99", GOOD).status_code == 401


# ---- 2단계 인증: 끄기 ------------------------------------------------------------------


def test_disabling_needs_the_password_and_a_valid_code(client: TestClient, clock: Clock) -> None:
    me = signup(client)
    nothing = client.post("/v1/auth/totp/disable", json={"password": GOOD, "code": "123456"})
    assert nothing.status_code == 409 and error_code(nothing) == "totp_not_enabled"
    secret, codes = enrol(client, clock)

    no_pw = client.post("/v1/auth/totp/disable", json={"password": "nope nope", "code": accounts.totp_code(secret, clock.now + 30)})
    assert no_pw.status_code == 401 and error_code(no_pw) == "wrong_credentials"
    no_code = client.post("/v1/auth/totp/disable", json={"password": GOOD, "code": wrong_code(secret, clock.now + 30)})
    assert no_code.status_code == 401 and error_code(no_code) == "invalid_totp"
    used_step = client.post("/v1/auth/totp/disable", json={"password": GOOD, "code": accounts.totp_code(secret, clock.now)})
    assert error_code(used_step) == "invalid_totp", "켤 때 쓴 구간의 코드는 못 쓴다"
    assert client.get("/v1/auth/me").json()["security"]["totp_enabled"] is True

    done = client.post("/v1/auth/totp/disable", json={"password": GOOD, "code": accounts.totp_code(secret, clock.now + 30)})
    assert done.status_code == 200 and done.json() == {"enabled": False}
    assert client.get("/v1/auth/me").json()["security"]["totp_enabled"] is False
    service = _service(client)
    assert service.repo.db.all("SELECT 1 FROM recovery_codes WHERE account_id = ?", (me["account"]["id"],)) == []
    state = service.repo.totp_state(me["account"]["id"])
    assert state is not None and state["totp_secret"] is None and state["totp_last_step"] is None
    with browser(client):
        assert login(client, "haneul01", GOOD).status_code == 200
        assert login(client, "haneul01", GOOD, codes[0]).status_code == 200, "끈 뒤에는 코드를 넣어도 무시한다"
    actions = [e["action"] for e in audit_actions(client) if e["actor"] == "haneul01"]
    assert "auth.totp_enabled" in actions and "auth.totp_disabled" in actions


def test_a_recovery_code_can_disable_and_is_spent(client: TestClient, clock: Clock) -> None:
    signup(client)
    _, codes = enrol(client, clock)
    done = client.post("/v1/auth/totp/disable", json={"password": GOOD, "code": codes[3]})
    assert done.status_code == 200
    actions = [e["action"] for e in audit_actions(client) if e["actor"] == "haneul01"]
    assert "auth.recovery_code_used" in actions and "auth.totp_disabled" in actions


# ---- 상담원·관리자 -----------------------------------------------------------------------


def test_staff_without_2fa_are_told_to_enrol_not_locked_out(client: TestClient, clock: Clock) -> None:
    _admin(client)
    _make(client, "minji", "agent")
    signup_customer = client.post("/v1/auth/signup", json={"username": "haneul01", "password": GOOD}, headers=fresh_ip())
    assert signup_customer.status_code == 200
    with browser(client):
        assert login(client, "minji", GOOD).json()["security"]["totp_setup_needed"] is False, "설정을 켜기 전에는 알리지 않는다"

    configure(client, require_totp_for_staff=True)
    with browser(client):
        agent = login(client, "minji", GOOD)
        assert agent.status_code == 200 and agent.json()["security"] == {
            "totp_enabled": False,
            "totp_setup_needed": True,
            "email_hint": None,
        }
        assert client.get("/v1/handoffs").status_code == 200, "로그인과 업무는 막지 않는다"
        enrol(client, clock)
        assert client.get("/v1/auth/me").json()["security"]["totp_setup_needed"] is False
    with browser(client):
        customer = login(client, "haneul01", GOOD)
        assert customer.json()["security"]["totp_setup_needed"] is False, "고객은 대상이 아니다"
    with browser(client):
        assert login(client, "admin", ADMIN_PASSWORD).json()["security"]["totp_setup_needed"] is True


def test_the_settings_admin_can_enrol_and_keeps_2fa_across_restarts(client: TestClient, clock: Clock) -> None:
    _admin(client)
    secret, codes = enrol(client, clock, ADMIN_PASSWORD)
    service = _service(client)
    service.sync_admin_account()  # 서버가 다시 뜰 때 하는 일
    with browser(client):
        need = login(client, "admin", ADMIN_PASSWORD)
        assert error_code(need) == "totp_required"
        clock.now += 30
        assert login(client, "admin", ADMIN_PASSWORD, accounts.totp_code(secret, clock.now)).status_code == 200
    # 설정의 비밀번호를 바꿔도 2단계 인증은 그대로다.
    service.settings = service.settings.model_copy(update={"admin_password": SecretStr(ADMIN_PASSWORD + " rotated")})
    service.sync_admin_account()
    with browser(client):
        assert error_code(login(client, "admin", ADMIN_PASSWORD + " rotated")) == "totp_required"
        assert login(client, "admin", ADMIN_PASSWORD + " rotated", codes[0]).status_code == 200


def test_an_admin_can_clear_another_accounts_2fa_but_not_their_own(client: TestClient, clock: Clock) -> None:
    _admin(client)
    agent = _make(client, "minji", "agent")
    assert agent["totp_enabled"] is False and "email" not in agent
    with browser(client):
        login(client, "minji", GOOD)
        enrol(client, clock)
        minji_cookies = dict(client.cookies)
    listed = {a["username"]: a for a in client.get("/v1/accounts").json()["accounts"]}
    assert listed["minji"]["totp_enabled"] is True and listed["admin"]["totp_enabled"] is False

    own = client.patch(f"/v1/accounts/{listed['admin']['id']}", json={"reset_totp": True})
    assert own.status_code == 200, "켜 두지 않은 계정은 바꿀 것이 없다"
    enrol(client, clock, ADMIN_PASSWORD)
    own = client.patch(f"/v1/accounts/{listed['admin']['id']}", json={"reset_totp": True})
    assert own.status_code == 409 and error_code(own) == "own_account"

    cleared = client.patch(f"/v1/accounts/{agent['id']}", json={"reset_totp": True})
    assert cleared.status_code == 200 and cleared.json()["totp_enabled"] is False
    with browser(client):
        assert login(client, "minji", GOOD).status_code == 200
        client.cookies.clear()
        client.cookies.update(minji_cookies)
        assert client.get("/v1/auth/me").json()["role"] == "visitor", "끊긴 세션은 다시 쓸 수 없다"
    updated = [e for e in audit_actions(client) if e["action"] == "account.updated"]
    assert updated[-1]["data"]["changed"] == ["totp_reset"] and updated[-1]["target"] == "minji"


# ---- 이메일 ------------------------------------------------------------------------------


def test_email_is_normalised_masked_and_never_reveals_other_accounts(client: TestClient) -> None:
    first = signup(client, "haneul01", email="  Haneul@Example.COM ")
    assert first["security"]["email_hint"] == "h***@example.com"
    assert "haneul@example.com" not in json.dumps(first).lower().replace("h***@example.com", "")
    service = _service(client)
    assert service.repo.account_by_username("haneul01")["email"] == "haneul@example.com"  # type: ignore[index]

    with browser(client):
        second = client.post(
            "/v1/auth/signup", json={"username": "other01", "password": GOOD, "email": "HANEUL@example.com"}, headers=fresh_ip()
        )
        assert second.status_code == 200, "같은 주소로 가입해도 그 주소가 이미 있다고 알려 주지 않는다"
        assert second.json()["security"]["email_hint"] == "h***@example.com"

    for bad in ["nope", "a@b", "x@example.com\r\nBcc: y@example.com"]:
        refused = client.post("/v1/auth/signup", json={"username": "bad001", "password": GOOD, "email": bad}, headers=fresh_ip())
        assert refused.status_code == 422 and error_code(refused) == "invalid_email", bad
    assert service.repo.account_by_username("bad001") is None
    blank = client.post("/v1/auth/signup", json={"username": "blank01", "password": GOOD, "email": "  "}, headers=fresh_ip())
    assert blank.status_code == 200 and blank.json()["security"]["email_hint"] is None


def test_changing_the_email_needs_the_password_and_can_clear_it(client: TestClient) -> None:
    signup(client)
    wrong = client.put("/v1/auth/email", json={"email": "a@example.com", "current_password": "nope nope"})
    assert wrong.status_code == 401 and error_code(wrong) == "wrong_credentials"
    set_it = client.put("/v1/auth/email", json={"email": " New.Name@Example.com", "current_password": GOOD})
    assert set_it.status_code == 200 and set_it.json()["security"]["email_hint"] == "n***@example.com"
    bad = client.put("/v1/auth/email", json={"email": "nope", "current_password": GOOD})
    assert bad.status_code == 422 and error_code(bad) == "invalid_email"
    assert client.get("/v1/auth/me").json()["security"]["email_hint"] == "n***@example.com"
    cleared = client.put("/v1/auth/email", json={"email": None, "current_password": GOOD})
    assert cleared.status_code == 200 and cleared.json()["security"]["email_hint"] is None
    with browser(client):
        assert client.put("/v1/auth/email", json={"email": "a@example.com", "current_password": GOOD}).status_code == 401

    entries = [e for e in audit_actions(client) if e["action"] == "account.email_changed"]
    assert [e["data"] for e in entries] == [{"set": True}, {"set": False}], "감사 기록에 주소를 적지 않는다"
    assert "example.com" not in json.dumps(audit_actions(client))


def test_the_admin_list_never_shows_email_addresses(client: TestClient) -> None:
    signup(client, "haneul01", email="haneul@example.com")
    _admin(client)
    listing = client.get("/v1/accounts").json()
    assert "example.com" not in json.dumps(listing) and all("email" not in a for a in listing["accounts"])


# ---- 비밀번호 찾기 ---------------------------------------------------------------------


def test_reset_is_off_without_smtp_settings(client: TestClient, smtp: FakeSmtp) -> None:
    assert client.get("/v1/auth/me").json()["password_reset_available"] is False
    refused = client.post("/v1/auth/password-reset/request", json={"email": "haneul@example.com"})
    assert refused.status_code == 501 and error_code(refused) == "email_not_configured"
    # 세 가지가 모두 있어야 켜진다: 서버 주소, 보내는 사람, 링크의 앞부분.
    for missing in ("smtp_host", "smtp_from", "public_url"):
        configure_mail(client, smtp, **{missing: None})
        assert client.get("/v1/auth/me").json()["password_reset_available"] is False, missing
        assert client.post("/v1/auth/password-reset/request", json={"email": "haneul@example.com"}).status_code == 501, missing
    configure_mail(client, smtp)
    assert client.get("/v1/auth/me").json()["password_reset_available"] is True
    assert smtp.messages == []


def test_request_answers_the_same_for_known_and_unknown_addresses(client: TestClient, smtp: FakeSmtp) -> None:
    signup(client, "haneul01", email="haneul@example.com")
    configure_mail(client, smtp)
    with browser(client):
        known = client.post("/v1/auth/password-reset/request", json={"email": " Haneul@EXAMPLE.com "}, headers=fresh_ip())
        unknown = client.post("/v1/auth/password-reset/request", json={"email": "nobody@example.com"}, headers=fresh_ip())
        assert known.status_code == unknown.status_code == 202
        assert known.json() == unknown.json() and known.json()["accepted"] is True
        malformed = client.post("/v1/auth/password-reset/request", json={"email": "nope"}, headers=fresh_ip())
        assert malformed.status_code == 422 and error_code(malformed) == "invalid_email"
    assert len(smtp.messages) == 1, "있는 주소에만 메일이 간다"
    message = smtp.messages[0]
    assert message["To"] == "haneul@example.com" and "noreply@example.com" in message["From"]
    assert smtp.envelopes[0][1] == ["<haneul@example.com>"]
    assert "비밀번호 재설정" in message["Subject"] and "haneul01" in smtp.bodies()[0]
    assert re.search(r"https://desk\.example\.com/reset#token=[A-Za-z0-9_-]{40,}", smtp.bodies()[0]), (
        "토큰은 # 뒤에 둔다(접속 기록에 안 남는다)"
    )


def test_the_token_is_stored_hashed_and_the_reset_flow_ends_every_session(client: TestClient, smtp: FakeSmtp, clock: Clock) -> None:
    me = signup(client, "haneul01", email="haneul@example.com")
    configure_mail(client, smtp)
    with browser(client):
        login(client, "haneul01", GOOD)
        other = dict(client.cookies)
    with browser(client):
        client.post("/v1/auth/password-reset/request", json={"email": "haneul@example.com"}, headers=fresh_ip())
        (token,) = smtp.tokens()
        service = _service(client)
        rows = service.repo.db.all("SELECT * FROM password_resets")
        assert len(rows) == 1 and token not in json.dumps(rows) and rows[0]["token_hash"] == accounts.reset_token_hash(token)
        assert rows[0]["account_id"] == me["account"]["id"] and rows[0]["used_at"] is None
        assert rows[0]["expires_at"] > rows[0]["created_at"]

        weak = client.post("/v1/auth/password-reset/confirm", json={"token": token, "new_password": "short"}, headers=fresh_ip())
        assert weak.status_code == 422 and error_code(weak) == "invalid_credentials_format"
        same_as_name = client.post("/v1/auth/password-reset/confirm", json={"token": token, "new_password": "haneul01"}, headers=fresh_ip())
        assert same_as_name.status_code == 422, "가입할 때와 같은 비밀번호 규칙"

        done = client.post("/v1/auth/password-reset/confirm", json={"token": token, "new_password": NEW}, headers=fresh_ip())
        assert done.status_code == 200 and done.json() == {"changed": True, "sessions_ended": 2}, (
            "약한 비밀번호로 시도해도 토큰은 남아 있었다"
        )
        reuse = client.post("/v1/auth/password-reset/confirm", json={"token": token, "new_password": NEW + "x"}, headers=fresh_ip())
        assert reuse.status_code == 400 and error_code(reuse) == "invalid_reset_token", "토큰은 한 번만 쓴다"

    with browser(client):
        client.cookies.update(other)
        assert client.get("/v1/auth/me").json()["role"] == "visitor", "다른 브라우저의 세션도 끊긴다"
    with browser(client):
        assert error_code(login(client, "haneul01", GOOD)) == "wrong_credentials"
        assert login(client, "haneul01", NEW).status_code == 200
    mine = [e for e in audit_actions(client) if e["actor"] == "haneul01"]
    assert [e["action"] for e in mine if e["action"].startswith("account.password")] == [
        "account.password_reset_requested",
        "account.password_reset",
    ]
    assert token not in json.dumps(mine) and "haneul@example.com" not in json.dumps(mine)


def test_every_bad_token_gets_the_same_answer(client: TestClient, smtp: FakeSmtp) -> None:
    signup(client, "haneul01", email="haneul@example.com")
    configure_mail(client, smtp)
    client.post("/v1/auth/password-reset/request", json={"email": "haneul@example.com"}, headers=fresh_ip())
    (token,) = smtp.tokens()
    service = _service(client)
    answers = []
    for attempt in ["garbage", "", token[:-1], token.upper(), " "]:
        response = client.post("/v1/auth/password-reset/confirm", json={"token": attempt, "new_password": NEW}, headers=fresh_ip())
        answers.append((response.status_code, response.json()))
    service.repo.db.execute("UPDATE password_resets SET expires_at = ?", ("2000-01-01T00:00:00.000+00:00",))
    expired = client.post("/v1/auth/password-reset/confirm", json={"token": token, "new_password": NEW}, headers=fresh_ip())
    answers.append((expired.status_code, expired.json()))
    assert {status for status, _ in answers} == {400} and all(body == answers[0][1] for _, body in answers)
    assert answers[0][1]["error"]["code"] == "invalid_reset_token"
    assert login(client, "haneul01", GOOD).status_code == 200, "비밀번호는 그대로다"


def test_a_new_request_replaces_the_earlier_link(client: TestClient, smtp: FakeSmtp) -> None:
    signup(client, "haneul01", email="haneul@example.com")
    configure_mail(client, smtp)
    for _ in range(2):
        client.post("/v1/auth/password-reset/request", json={"email": "haneul@example.com"}, headers=fresh_ip())
    first, second = smtp.tokens()
    old = client.post("/v1/auth/password-reset/confirm", json={"token": first, "new_password": NEW}, headers=fresh_ip())
    assert old.status_code == 400
    assert (
        client.post("/v1/auth/password-reset/confirm", json={"token": second, "new_password": NEW}, headers=fresh_ip()).status_code == 200
    )


def test_disabled_accounts_get_no_mail_and_cannot_reset(client: TestClient, smtp: FakeSmtp) -> None:
    joined = signup(client, "haneul01", email="haneul@example.com")
    configure_mail(client, smtp)
    client.post("/v1/auth/password-reset/request", json={"email": "haneul@example.com"}, headers=fresh_ip())
    (token,) = smtp.tokens()
    _service(client).repo.update_account(joined["account"]["id"], disabled=1)
    gone = client.post("/v1/auth/password-reset/confirm", json={"token": token, "new_password": NEW}, headers=fresh_ip())
    assert gone.status_code == 400
    client.post("/v1/auth/password-reset/request", json={"email": "haneul@example.com"}, headers=fresh_ip())
    assert len(smtp.messages) == 1


def test_accounts_sharing_an_address_each_get_their_own_link(client: TestClient, smtp: FakeSmtp) -> None:
    signup(client, "haneul01", email="shared@example.com")
    with browser(client):
        signup(client, "haneul02", email="Shared@example.com")
    configure_mail(client, smtp)
    client.post("/v1/auth/password-reset/request", json={"email": "shared@example.com"}, headers=fresh_ip())
    assert len(smtp.messages) == 2 and len(set(smtp.tokens())) == 2
    assert {"haneul01" in body for body in smtp.bodies()} == {True, False}


def test_2fa_survives_a_password_reset(client: TestClient, smtp: FakeSmtp, clock: Clock) -> None:
    signup(client, "haneul01", email="haneul@example.com")
    secret, _ = enrol(client, clock)
    configure_mail(client, smtp)
    with browser(client):
        client.post("/v1/auth/password-reset/request", json={"email": "haneul@example.com"}, headers=fresh_ip())
        (token,) = smtp.tokens()
        assert (
            client.post("/v1/auth/password-reset/confirm", json={"token": token, "new_password": NEW}, headers=fresh_ip()).status_code
            == 200
        )
        assert error_code(login(client, "haneul01", NEW)) == "totp_required", "메일만으로는 2단계 인증을 건너뛸 수 없다"
        clock.now += 30
        assert login(client, "haneul01", NEW, accounts.totp_code(secret, clock.now)).status_code == 200


def test_request_limits_per_address_and_per_visitor(client: TestClient, smtp: FakeSmtp) -> None:
    signup(client, "haneul01", email="haneul@example.com")
    configure_mail(client, smtp)
    # 같은 이메일 주소: 넘으면 말없이 보내지 않는다(응답은 그대로 202).
    statuses = [
        client.post("/v1/auth/password-reset/request", json={"email": "haneul@example.com"}, headers=fresh_ip()).status_code
        for _ in range(5)
    ]
    assert statuses == [202] * 5 and len(smtp.messages) == auth.RESET_MAILS_PER_ADDRESS_PER_HOUR
    # 같은 접속 주소: 넘으면 429.
    same = {"x-forwarded-for": "203.0.113.50"}
    codes = [
        client.post("/v1/auth/password-reset/request", json={"email": f"user{n}@example.com"}, headers=same).status_code for n in range(7)
    ]
    assert codes == [202] * auth.RESET_REQUESTS_PER_HOUR + [429] * 2
    limited = client.post("/v1/auth/password-reset/request", json={"email": "x@example.com"}, headers=same)
    assert error_code(limited) == "too_many_attempts"
    # 확인 쪽에도 접속 주소별 한도가 있다.
    for _ in range(auth.RESET_CONFIRMS_PER_HOUR):
        assert client.post("/v1/auth/password-reset/confirm", json={"token": "x", "new_password": NEW}, headers=same).status_code == 400
    assert client.post("/v1/auth/password-reset/confirm", json={"token": "x", "new_password": NEW}, headers=same).status_code == 429


def test_a_failing_mail_server_does_not_change_the_answer_or_leak_into_logs(
    client: TestClient, smtp: FakeSmtp, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    signup(client, "haneul01", email="haneul@example.com")
    configure_mail(client, smtp, smtp_password=SecretStr("smtp-secret-for-tests"), smtp_user="mailer")
    logged: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(auth, "log_event", lambda event, **fields: logged.append((event, fields)))
    smtp.refuse = True
    response = client.post("/v1/auth/password-reset/request", json={"email": "haneul@example.com"}, headers=fresh_ip())
    assert response.status_code == 202 and smtp.messages == []
    assert [event for event, _ in logged] == ["password_reset.mail_failed"]
    flat = json.dumps(logged) + json.dumps(audit_actions(client)) + capsys.readouterr().out
    assert "haneul@example.com" not in flat and "smtp-secret-for-tests" not in flat
    assert "account.password_reset_mail_failed" in flat


def test_nothing_secret_reaches_the_event_log_or_responses(client: TestClient, smtp: FakeSmtp, capsys: pytest.CaptureFixture[str]) -> None:
    signup(client, "haneul01", email="haneul@example.com")
    service = configure_mail(client, smtp, smtp_password=SecretStr("smtp-secret-for-tests"), smtp_user="mailer")
    seen = [client.post("/v1/auth/password-reset/request", json={"email": "haneul@example.com"}, headers=fresh_ip()).text]
    (token,) = smtp.tokens()
    seen.append(client.get("/v1/auth/me").text)
    seen.append(client.get("/v1/release").text)
    seen.append(json.dumps(service.repo.events(limit=500)))
    seen.append(repr(service.settings) + str(service.settings.model_dump()))
    flat = "\n".join(seen) + capsys.readouterr().out
    assert token not in flat and "smtp-secret-for-tests" not in flat


# ---- 메일 보내기(smtplib) -----------------------------------------------------------------


def test_mailer_sends_through_smtplib_and_logs_in_only_over_a_safe_connection(smtp: FakeSmtp) -> None:
    config = mailer.SmtpConfig(
        host="127.0.0.1", port=smtp.port, sender="BatonDesk <noreply@example.com>", user="mailer", password="pw-for-tests", starttls=False
    )
    assert "pw-for-tests" not in repr(config)
    mailer.send(config, "haneul@example.com", "제목", "본문 한 줄\n둘째 줄")
    assert (
        smtp.messages[0]["Subject"] == "제목"
        and smtp.bodies()[0].startswith("본문 한 줄")
        and smtp.envelopes[0][1] == ["<haneul@example.com>"]
    )
    assert base64.b64decode(smtp.auth_lines[0].split()[-1]) == b"\x00mailer\x00pw-for-tests", (
        "같은 컴퓨터의 서버로는 암호화 없이 로그인할 수 있다"
    )

    remote = mailer.SmtpConfig(
        host="smtp.example.invalid", port=25, sender="a@example.com", user="mailer", password="pw-for-tests", starttls=False
    )
    with pytest.raises(mailer.MailError, match="암호화하지 않은 연결"):
        mailer.send(remote, "haneul@example.com", "s", "b")

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    dead = mailer.SmtpConfig(host="127.0.0.1", port=closed_port, sender="a@example.com")
    with pytest.raises(mailer.MailError) as failure:
        mailer.send(dead, "haneul@example.com", "s", "b")
    assert "haneul@example.com" not in str(failure.value) and failure.value.__cause__ is None


def test_mailer_config_comes_from_settings_and_hides_the_password(tmp_path: Path) -> None:
    empty = Settings(db_path=tmp_path / "x.sqlite3", _env_file=None)  # type: ignore[call-arg]
    assert mailer.config_from(empty) is None and empty.password_reset_available is False
    full = Settings(  # type: ignore[call-arg]
        db_path=tmp_path / "x.sqlite3", smtp_host="smtp.example.com", smtp_port=2525, smtp_user="mailer",
        smtp_password="pw-for-tests", smtp_from="noreply@example.com", public_url="https://desk.example.com", _env_file=None,
    )  # fmt: skip
    config = mailer.config_from(full)
    assert config is not None and (config.host, config.port, config.user, config.password, config.starttls) == (
        "smtp.example.com",
        2525,
        "mailer",
        "pw-for-tests",
        True,
    )
    assert full.password_reset_available is True and "pw-for-tests" not in repr(full) + str(full.model_dump())
    assert Settings(_env_file=None).require_totp_for_staff is False  # type: ignore[call-arg]


# ---- 저장소 ------------------------------------------------------------------------------


def test_the_migration_adds_the_security_columns_to_an_existing_database(tmp_path: Path) -> None:
    assert SCHEMA_VERSION == 8 and MIGRATIONS[-1].name == "account_security"
    path = tmp_path / "v7.sqlite3"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)")
    for migration in MIGRATIONS[:7]:
        for statement in migration.statements("sqlite"):
            raw.execute(statement)
        raw.execute("INSERT INTO schema_migrations VALUES (?, ?, 't')", (migration.version, migration.name))
    raw.execute(
        "INSERT INTO accounts (id, username, password_hash, role, display_name, created_at) VALUES ('a1', 'old', 'h', 'customer', 'n', 't')"
    )
    raw.commit()
    raw.close()
    db = Database(path)
    try:
        assert schema_version(db) == 8
        row = db.one("SELECT username, email, totp_secret, totp_enabled_at FROM accounts WHERE id = 'a1'")
        assert row == {"username": "old", "email": None, "totp_secret": None, "totp_enabled_at": None}
        assert db.all("SELECT * FROM recovery_codes") == [] and db.all("SELECT * FROM password_resets") == []
    finally:
        db.close()


async def test_old_reset_rows_and_deleted_accounts_leave_nothing_behind(service: SupportService, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = service.repo
    for name in ("one", "two"):
        repo.create_account(
            account_id=f"id-{name}",
            username=f"user-{name}",
            password_hash="h",
            role="customer",
            display_name=name,
            trial=True,
            email=f"{name}@example.com",
        )
        repo.create_password_reset(
            f"id-{name}", f"hash-{name}", "2000-01-01T00:00:00.000+00:00" if name == "one" else "2999-01-01T00:00:00.000+00:00"
        )
    assert repo.live_password_reset("hash-one") is None and repo.live_password_reset("hash-two") == "id-two"
    repo.prune_accounts(before="")
    assert [r["token_hash"] for r in repo.db.all("SELECT token_hash FROM password_resets")] == ["hash-two"], "기한이 지난 토큰은 정리한다"
    repo.db.execute("UPDATE accounts SET created_at = '2000-01-01T00:00:00.000+00:00'")
    repo.prune_accounts(before="2001-01-01T00:00:00.000+00:00")
    assert repo.db.all("SELECT * FROM password_resets") == [] and repo.db.all("SELECT * FROM recovery_codes") == []
    assert repo.accounts_by_email("two@example.com") == []


async def test_reset_tokens_are_claimed_once_even_when_two_requests_race(service: SupportService) -> None:
    repo = service.repo
    repo.create_password_reset("acct", "h1", "2999-01-01T00:00:00.000+00:00")
    claims: list[Callable[[], bool]] = [lambda: repo.claim_password_reset("h1") for _ in range(3)]
    assert [claim() for claim in claims] == [True, False, False]
    assert repo.live_password_reset("h1") is None
