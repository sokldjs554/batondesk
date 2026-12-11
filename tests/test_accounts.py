"""사용자 계정: 가입·로그인·세션, 역할별 권한, 계정 관리, 감사 기록."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient
from pydantic import SecretStr

from batondesk import accounts
from batondesk.api import auth
from batondesk.api.app import create_app
from batondesk.llm.scripted import QueueLLM
from batondesk.service import SupportService
from batondesk.settings import Settings

from .conftest import as_customer, start_conversation

ADMIN_PASSWORD = "admin password for tests"
GOOD = "long enough password"


def _service(client: TestClient) -> SupportService:
    service = client.app.state.service  # type: ignore[attr-defined]
    assert isinstance(service, SupportService)
    return service


@contextmanager
def browser(client: TestClient) -> Iterator[None]:
    """쿠키를 비운 다른 브라우저. 끝나면 원래 쿠키로 돌아간다."""
    mine = dict(client.cookies)
    client.cookies.clear()
    try:
        yield
    finally:
        client.cookies.clear()
        client.cookies.update(mine)


def _enable_admin(client: TestClient) -> None:
    service = _service(client)
    service.settings = service.settings.model_copy(update={"admin_password": SecretStr(ADMIN_PASSWORD)})
    service.sync_admin_account()


def _login(client: TestClient, username: str, password: str) -> dict[str, Any]:
    response = client.post("/v1/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _admin(client: TestClient) -> dict[str, Any]:
    _enable_admin(client)
    return _login(client, "admin", ADMIN_PASSWORD)


def _make(client: TestClient, username: str, role: str, name: str = "") -> dict[str, Any]:
    """관리자로 로그인한 상태에서 계정을 만든다."""
    response = client.post("/v1/accounts", json={"username": username, "password": GOOD, "role": role, "display_name": name})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


# ---- 비밀번호·토큰 규칙 ---------------------------------------------------------------


def test_passwords_are_stored_as_salted_scrypt_hashes() -> None:
    first, second = accounts.hash_password(GOOD), accounts.hash_password(GOOD)
    assert first.startswith("scrypt$16384$8$1$") and GOOD not in first
    assert first != second, "같은 비밀번호도 계정마다 소금이 달라 해시가 다르다"
    assert accounts.verify_password(GOOD, first) and accounts.verify_password(GOOD, second)
    assert not accounts.verify_password(GOOD + "x", first)
    for broken in ["", "plain", "md5$1$2$3$4$5", "scrypt$x$8$1$AAAA$AAAA", first.rsplit("$", 1)[0]]:
        assert not accounts.verify_password(GOOD, broken)


def test_username_and_password_rules() -> None:
    assert accounts.normalize_username("  Haneul_01 ") == "haneul_01"
    for good in ["abc", "haneul_01", "a.b-c", "9lives"]:
        assert accounts.username_problem(good) is None, good
    for bad in ["ab", "_abc", "한글아이디", "with space", "a" * 33, "UPPER"]:
        assert accounts.username_problem(bad), bad
    assert accounts.password_problem("short") and accounts.password_problem("x" * 129)
    assert accounts.password_problem("haneul_01", username="haneul_01"), "아이디와 같은 비밀번호"
    assert accounts.password_problem(GOOD, username="haneul_01") is None
    assert accounts.token_hash("t") == accounts.token_hash("t") != accounts.token_hash("u") and accounts.token_hash("t") != "t"
    username, password = accounts.trial_credentials()
    assert accounts.username_problem(username) is None and accounts.password_problem(password, username=username) is None


def test_every_permission_lists_known_roles_and_the_admin_has_all() -> None:
    for permission, roles in accounts.PERMISSIONS.items():
        assert set(roles) <= set(accounts.ROLES) and accounts.can("admin", permission), permission
        assert not accounts.can("visitor", permission), permission
    assert accounts.can("customer", "start_conversation") and not accounts.can("customer", "work_handoffs")
    assert accounts.can("agent", "work_handoffs") and not accounts.can("agent", "manage_accounts")


# ---- 가입·로그인·세션 ----------------------------------------------------------------


def test_signup_creates_a_customer_account_and_logs_in(client: TestClient) -> None:
    joined = client.post("/v1/auth/signup", json={"username": " Haneul01 ", "password": GOOD, "customer_id": "C-1002"})
    assert joined.status_code == 200, joined.text
    me = joined.json()
    assert me["role"] == "customer" and me["role_label"] == "고객" and "token" not in me
    assert me["account"] | {"id": "x"} == {
        "id": "x",
        "username": "haneul01",
        "display_name": "이도윤",
        "customer_id": "C-1002",
        "trial": False,
    }
    assert me["can"]["start_conversation"] and not me["can"]["work_handoffs"] and not me["can"]["manage_accounts"]
    cookie = joined.headers["set-cookie"]
    assert cookie.startswith(f"{auth.SESSION_COOKIE}=") and "HttpOnly" in cookie and "SameSite=lax" in cookie and "Max-Age=604800" in cookie
    assert client.get("/v1/auth/me").json()["account"]["username"] == "haneul01"

    service = _service(client)
    stored = service.repo.password_hash(me["account"]["id"])
    assert stored and stored.startswith("scrypt$") and GOOD not in stored, "비밀번호는 해시로만 둔다"
    token = client.cookies[auth.SESSION_COOKIE]
    rows = service.db.all("SELECT token_hash FROM sessions")
    assert [r["token_hash"] for r in rows] == [accounts.token_hash(token)] and token not in rows[0]["token_hash"], (
        "세션은 토큰의 해시로만 둔다"
    )
    assert "password_hash" not in service.repo.account_by_username("haneul01"), "계정을 읽을 때 해시는 달라고 할 때만 준다"

    conv = client.post("/v1/conversations", json={}).json()
    assert conv["customer_id"] == "C-1002" and conv["customer_name"] == "이도윤", "계정에 연결된 고객으로 시작한다"


def test_signup_rejects_bad_input_and_taken_usernames(client: TestClient) -> None:
    def code(body: dict[str, Any]) -> tuple[int, str]:
        response = client.post("/v1/auth/signup", json=body)
        return response.status_code, response.json()["error"]["code"]

    assert code({"username": "ab", "password": GOOD}) == (422, "invalid_credentials_format")
    assert code({"username": "haneul01", "password": "short"}) == (422, "invalid_credentials_format")
    assert code({"username": "haneul01", "password": "haneul01"}) == (422, "invalid_credentials_format")
    assert code({"username": "guest-1234", "password": GOOD}) == (422, "invalid_credentials_format")
    assert code({"username": "haneul01", "password": GOOD, "customer_id": "C-0000"}) == (404, "customer_not_found")
    assert client.get("/v1/auth/me").json()["role"] == "visitor"
    assert client.post("/v1/auth/signup", json={"username": "haneul01", "password": GOOD}).status_code == 200
    with browser(client):
        assert code({"username": "HANEUL01", "password": GOOD + "2"}) == (409, "username_taken"), "대소문자만 다른 아이디도 같은 아이디다"


def test_trial_account_shows_its_credentials_once_and_they_work_elsewhere(client: TestClient) -> None:
    trial = client.post("/v1/auth/trial", json={"customer_id": "C-1003"}).json()
    credentials = trial["credentials"]
    assert trial["account"]["trial"] is True and trial["account"]["customer_id"] == "C-1003"
    assert credentials["username"] == trial["account"]["username"] and credentials["username"].startswith("guest-")
    assert "credentials" not in client.get("/v1/auth/me").json(), "아이디·비밀번호는 만든 응답에서만 보여 준다"
    cid = start_conversation(client, "C-1003")
    with browser(client):
        again = _login(client, credentials["username"], credentials["password"])
        assert again["account"]["id"] == trial["account"]["id"]
        assert [c["id"] for c in client.get("/v1/conversations").json()["conversations"]] == [cid], "다른 브라우저에서도 내 대화가 보인다"
        assert client.get(f"/v1/conversations/{cid}").status_code == 200


def test_wrong_password_unknown_user_and_disabled_account_get_the_same_answer(client: TestClient) -> None:
    client.post("/v1/auth/signup", json={"username": "haneul01", "password": GOOD})
    client.post("/v1/auth/logout")
    wrong = client.post("/v1/auth/login", json={"username": "haneul01", "password": GOOD + "!"})
    unknown = client.post("/v1/auth/login", json={"username": "nobody", "password": GOOD})
    assert wrong.status_code == unknown.status_code == 401 and wrong.json() == unknown.json()
    assert wrong.json()["error"]["code"] == "wrong_credentials"

    service = _service(client)
    account = service.repo.account_by_username("haneul01")
    assert account is not None
    service.repo.update_account(account["id"], disabled=1)
    disabled = client.post("/v1/auth/login", json={"username": "haneul01", "password": GOOD})
    assert disabled.status_code == 401 and disabled.json() == wrong.json()
    failed = service.repo.audit_log(action="auth.login_failed")
    assert [e["actor"] for e in failed] == ["haneul01", "nobody", "haneul01"] and all(e["role"] == "-" for e in failed)


def test_logout_ends_the_session_on_the_server(client: TestClient) -> None:
    client.post("/v1/auth/signup", json={"username": "haneul01", "password": GOOD})
    token = client.cookies[auth.SESSION_COOKIE]
    assert client.post("/v1/auth/logout").json()["role"] == "visitor"
    assert auth.SESSION_COOKIE not in client.cookies
    client.cookies.set(auth.SESSION_COOKIE, token)
    assert client.get("/v1/auth/me").json()["role"] == "visitor", "로그아웃한 쿠키 값을 다시 보내도 들어오지 못한다"
    client.cookies.set(auth.SESSION_COOKIE, "made-up-token-value")
    assert client.get("/v1/auth/me").json()["role"] == "visitor"


def test_sessions_expire(client: TestClient) -> None:
    me = client.post("/v1/auth/signup", json={"username": "haneul01", "password": GOOD}).json()
    expires = datetime.fromisoformat(me["session_expires_at"])
    assert timedelta(days=6, hours=23) < expires - datetime.now(tz=UTC) <= timedelta(days=7)
    service = _service(client)
    past = (datetime.now(tz=UTC) - timedelta(seconds=1)).isoformat(timespec="milliseconds")
    service.db.execute("UPDATE sessions SET expires_at = ?", (past,))
    assert client.get("/v1/auth/me").json()["role"] == "visitor"
    assert client.post("/v1/conversations", json={}).status_code == 401
    assert service.repo.prune_accounts(before="")["sessions"] == 1, "끝난 세션은 정리할 때 지운다"

    _enable_admin(client)
    staff = _login(client, "admin", ADMIN_PASSWORD)
    assert datetime.fromisoformat(staff["session_expires_at"]) - datetime.now(tz=UTC) <= timedelta(hours=12), "상담원·관리자 세션은 더 짧다"


def test_token_login_works_without_cookies(client: TestClient) -> None:
    """다른 사이트에 넣은 위젯과 API 클라이언트는 쿠키 대신 Authorization 헤더로 토큰을 보낸다."""
    joined = client.post("/v1/auth/trial", json={"token": True})
    assert "set-cookie" not in joined.headers and not client.cookies
    token = joined.json()["token"]
    bearer = {"Authorization": f"Bearer {token}"}
    assert client.get("/v1/auth/me").json()["role"] == "visitor"
    assert client.get("/v1/auth/me", headers=bearer).json()["role"] == "customer"
    conv = client.post("/v1/conversations", json={"channel": "widget"}, headers=bearer)
    assert conv.status_code == 200 and conv.json()["channel"] == "widget"
    cid = conv.json()["id"]
    assert client.get(f"/v1/conversations/{cid}").status_code == 404
    assert client.get(f"/v1/conversations/{cid}", headers=bearer).status_code == 200
    with client.stream("POST", f"/v1/conversations/{cid}/messages/stream", json={"text": "   "}, headers=bearer) as stream:
        assert "empty_message" in "".join(stream.iter_text()), "스트림도 토큰으로 연다"
    assert client.post("/v1/auth/logout", headers=bearer).json()["role"] == "visitor"
    assert client.get("/v1/auth/me", headers=bearer).json()["role"] == "visitor", "로그아웃하면 토큰도 끝난다"
    assert client.get("/v1/auth/me", headers={"Authorization": "Bearer "}).json()["role"] == "visitor"


def test_signup_can_be_turned_off_and_is_limited_per_hour(settings: Settings, llm: QueueLLM) -> None:
    limited = settings.model_copy(update={"signups_per_hour": 2})
    with TestClient(create_app(limited, llm=llm)) as client:
        for _ in range(2):
            assert client.post("/v1/auth/trial", json={"token": True}).status_code == 200
        blocked = client.post("/v1/auth/trial", json={"token": True})
        assert blocked.status_code == 429 and blocked.json()["error"]["code"] == "too_many_signups"
        assert client.post("/v1/auth/signup", json={"username": "haneul01", "password": GOOD}).status_code == 429
        elsewhere = client.post("/v1/auth/trial", json={"token": True}, headers={"x-forwarded-for": "203.0.113.9"})
        assert elsewhere.status_code == 200, "한도는 요청이 온 주소마다 센다"

    closed = settings.model_copy(update={"signup_enabled": False, "admin_password": SecretStr(ADMIN_PASSWORD)})
    with TestClient(create_app(closed, llm=llm)) as client:
        assert client.get("/v1/auth/me").json()["signup_available"] is False
        for path, body in [("/v1/auth/trial", {}), ("/v1/auth/signup", {"username": "haneul02", "password": GOOD})]:
            refused = client.post(path, json=body)
            assert refused.status_code == 403 and refused.json()["error"]["code"] == "signup_disabled"
        _login(client, "admin", ADMIN_PASSWORD)
        assert client.post("/v1/accounts", json={"username": "haneul02", "password": GOOD, "role": "customer"}).status_code == 200


def test_changing_my_password_ends_my_other_sessions(client: TestClient) -> None:
    client.post("/v1/auth/signup", json={"username": "haneul01", "password": GOOD})
    with browser(client):
        _login(client, "haneul01", GOOD)
        other = dict(client.cookies)
    new = "a brand new password"
    wrong = client.put("/v1/auth/password", json={"current_password": "not this", "new_password": new})
    assert wrong.status_code == 401 and wrong.json()["error"]["code"] == "wrong_credentials"
    weak = client.put("/v1/auth/password", json={"current_password": GOOD, "new_password": "short"})
    assert weak.status_code == 422
    assert client.put("/v1/auth/password", json={"current_password": GOOD, "new_password": new}).json() == {
        "changed": True,
        "sessions_ended": 1,
    }
    assert client.get("/v1/auth/me").json()["role"] == "customer", "바꾼 브라우저의 세션은 남는다"
    with browser(client):
        client.cookies.update(other)
        assert client.get("/v1/auth/me").json()["role"] == "visitor", "다른 브라우저의 세션은 끊긴다"
        assert client.post("/v1/auth/login", json={"username": "haneul01", "password": GOOD}).status_code == 401
        assert _login(client, "haneul01", new)["role"] == "customer"
        assert client.put("/v1/auth/password", json={"current_password": new, "new_password": GOOD}).status_code == 200
    with browser(client):
        assert client.put("/v1/auth/password", json={"current_password": GOOD, "new_password": new}).status_code == 401, "로그인해야 바꾼다"


# ---- 역할별 권한 ---------------------------------------------------------------------


def test_a_customer_account_starts_conversations_only_as_its_own_customer(client: TestClient) -> None:
    as_customer(client, "C-1001")
    refused = client.post("/v1/conversations", json={"customer_id": "C-1002"})
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "not_your_customer"
    assert client.post("/v1/conversations", json={"customer_id": "C-1001"}).json()["customer_id"] == "C-1001"

    linked = client.put("/v1/auth/customer", json={"customer_id": "C-1002"}).json()
    assert linked["account"]["customer_id"] == "C-1002" and linked["account"]["display_name"] == "이도윤"
    assert client.post("/v1/conversations", json={}).json()["customer_id"] == "C-1002"
    assert client.post("/v1/conversations", json={"customer_id": "C-1001"}).status_code == 403
    assert client.put("/v1/auth/customer", json={"customer_id": "C-0000"}).status_code == 404
    assert len(client.get("/v1/conversations").json()["conversations"]) == 2, "고객을 바꾸기 전의 대화도 내 계정의 대화다"
    assert [e["data"] for e in _service(client).repo.audit_log(action="account.customer_linked")] == [{"customer_id": "C-1002"}]

    with browser(client):
        assert client.put("/v1/auth/customer", json={"customer_id": "C-1002"}).status_code == 401
        _admin(client)
        assert client.put("/v1/auth/customer", json={"customer_id": "C-1002"}).json()["error"]["code"] == "customer_only"


def test_staff_choose_the_customer_and_see_every_conversation(client: TestClient) -> None:
    mine = start_conversation(client, "C-1001")
    with browser(client):
        _admin(client)
        _make(client, "minji", "agent", "민지")
        client.post("/v1/auth/logout")
        agent = _login(client, "minji", GOOD)
        assert agent["role"] == "agent" and agent["sees"] == "모든 대화와 인계 건" and agent["account"]["customer_id"] is None
        assert agent["can"] == {
            "start_conversation": True, "see_all_conversations": True, "work_handoffs": True,
            "mark_review": False, "manage_accounts": False, "read_audit_log": False,
        }  # fmt: skip
        missing = client.post("/v1/conversations", json={})
        assert missing.status_code == 422 and missing.json()["error"]["code"] == "customer_required"
        assert client.post("/v1/conversations", json={"customer_id": "C-0000"}).status_code == 404
        opened = client.post("/v1/conversations", json={"customer_id": "C-1003", "channel": "api"}).json()
        assert opened["customer_id"] == "C-1003"
        assert {c["id"] for c in client.get("/v1/conversations").json()["conversations"]} == {mine, opened["id"]}
        assert client.get(f"/v1/conversations/{mine}").status_code == 200
        assert client.get("/v1/metrics/summary").json()["conversations"]["total"] == 2
        for path in ["/v1/accounts", "/v1/audit"]:
            refused = client.get(path)
            assert refused.status_code == 403 and refused.json()["error"]["code"] == "admin_only", path
        assert client.put(f"/v1/review/{mine}/1", json={"status": "checked"}).status_code == 403
    assert client.get(f"/v1/conversations/{opened['id']}").status_code == 404, "상담원이 만든 대화를 고객 계정이 열지 못한다"


def test_staff_actions_carry_the_account_name_and_land_in_the_audit_log(client: TestClient) -> None:
    cid = start_conversation(client)
    hid = client.post(f"/v1/conversations/{cid}/handoff").json()["handoff"]["id"]
    with browser(client):
        _admin(client)
        _make(client, "minji", "agent", "민지")
        client.post("/v1/auth/logout")
        _login(client, "minji", GOOD)
        assert [h["id"] for h in client.get("/v1/handoffs").json()["handoffs"]] == [hid]
        claimed = client.post(f"/v1/handoffs/{hid}/claim", json={"agent_name": "다른 이름"}).json()
        assert claimed["assigned_to"] == "민지", "요청에 적은 이름이 아니라 계정의 이름이 남는다"
        replied = client.post(f"/v1/handoffs/{hid}/reply", json={"agent_name": "다른 이름", "text": "확인했습니다."}).json()
        assert replied["conversation"]["messages"][-1]["payload"]["agent"] == "민지"
        resolved = client.post(f"/v1/handoffs/{hid}/resolve", json={"note": "안내 끝", "return_to_ai": True}).json()
        assert resolved["status"] == "resolved"
        client.post("/v1/auth/logout")
        _login(client, "admin", ADMIN_PASSWORD)
        entries = client.get("/v1/audit?actor=minji").json()["entries"]
        assert [(e["action"], e["target"], e["role"]) for e in reversed(entries)] == [
            ("auth.login", None, "agent"),
            ("conversation.viewed", cid, "agent"),
            ("handoff.claimed", hid, "agent"),
            ("handoff.replied", hid, "agent"),
            ("handoff.resolved", hid, "agent"),
            ("auth.logout", None, "agent"),
        ]
        assert entries[1]["data"] == {"as": "민지", "return_to_ai": True}
        assert all(e["actor_id"] for e in entries)


def test_desk_preview_lets_a_customer_work_only_their_own_handoff_and_can_be_turned_off(client: TestClient) -> None:
    cid = start_conversation(client)
    hid = client.post(f"/v1/conversations/{cid}/handoff").json()["handoff"]["id"]
    assert client.get("/v1/auth/me").json()["desk_preview"] is True
    assert client.post(f"/v1/handoffs/{hid}/claim", json={"agent_name": "  "}).json()["assigned_to"] == "데모 상담원"
    preview = _service(client).repo.audit_log(action="handoff.claimed")[0]
    assert preview["role"] == "customer" and preview["actor"].startswith("guest-"), "체험으로 처리한 것도 누가 했는지 남는다"

    service = _service(client)
    service.settings = service.settings.model_copy(update={"customer_desk_preview": False})
    assert client.get(f"/v1/handoffs/{hid}").status_code == 200, "자기 대화의 인계 건을 보는 것은 된다"
    for path, body in [("reply", {"text": "제가 답할게요"}), ("resolve", {"note": "", "return_to_ai": False}), ("claim", {})]:
        refused = client.post(f"/v1/handoffs/{hid}/{path}", json=body)
        assert refused.status_code == 403 and refused.json()["error"]["code"] == "staff_only", path
    assert client.get(f"/v1/handoffs/{hid}").json()["status"] == "assigned"


async def test_a_visitor_can_read_a_recorded_handoff_but_not_act_on_it(client: TestClient) -> None:
    service = _service(client)
    conv = service.create_conversation("C-1001")
    await service.request_handoff(conv["id"])
    export = json.loads(json.dumps(service.export_conversation(conv["id"]), default=str))
    rid = service.import_recording(export, recording_id="demo-02", title="예시", provenance={"model": "m", "run": "r"})
    recorded = [h for h in client.get("/v1/handoffs").json()["handoffs"] if h["conversation_id"] == rid]
    assert len(recorded) == 1 and client.get(f"/v1/handoffs/{recorded[0]['id']}").status_code == 200
    refused = client.post(f"/v1/handoffs/{recorded[0]['id']}/claim", json={})
    assert refused.status_code == 401 and refused.json()["error"]["code"] == "login_required"
    as_customer(client)
    assert client.post(f"/v1/handoffs/{recorded[0]['id']}/claim", json={}).status_code == 403, "저장된 기록은 자기 대화가 아니다"


# ---- 계정 관리·감사 기록(관리자) --------------------------------------------------------


def test_only_the_admin_manages_accounts(client: TestClient) -> None:
    for method, path in [("GET", "/v1/accounts"), ("POST", "/v1/accounts"), ("PATCH", "/v1/accounts/x"), ("GET", "/v1/audit")]:
        body = {"username": "minji", "password": GOOD, "role": "agent"} if method != "GET" else None
        assert client.request(method, path, json=body).status_code == 401, path
    as_customer(client)
    for method, path in [("GET", "/v1/accounts"), ("POST", "/v1/accounts"), ("PATCH", "/v1/accounts/x"), ("GET", "/v1/audit")]:
        body = {"username": "minji", "password": GOOD, "role": "agent"} if method != "GET" else None
        refused = client.request(method, path, json=body)
        assert refused.status_code == 403 and refused.json()["error"]["code"] == "admin_only", path
    assert _service(client).repo.account_by_username("minji") is None

    with browser(client):
        me = _admin(client)
        created = _make(client, " Minji ", "agent", "민지")
        assert created["username"] == "minji" and created["role_label"] == "상담원" and created["disabled"] is False
        assert "password_hash" not in created
        assert client.post("/v1/accounts", json={"username": "minji", "password": GOOD, "role": "admin"}).status_code == 409
        assert client.post("/v1/accounts", json={"username": "x", "password": GOOD, "role": "agent"}).status_code == 422
        assert client.post("/v1/accounts", json={"username": "boss", "password": GOOD, "role": "owner"}).status_code == 422
        buyer = _make(client, "buyer", "customer")
        assert buyer["customer_id"] == "C-1001" and buyer["display_name"] == "김하늘"

        listed = client.get("/v1/accounts").json()
        assert [a["username"] for a in listed["accounts"]] == ["buyer", "minji", "admin"], "체험 계정은 목록에 싣지 않는다"
        assert listed["counts"] == {"customer": 1, "agent": 1, "admin": 1, "trial": 1}
        assert len(client.get("/v1/accounts?include_trial=true").json()["accounts"]) == 4
        assert all("password_hash" not in a for a in listed["accounts"])

        assert client.patch("/v1/accounts/nope", json={"disabled": True}).status_code == 404
        own = client.patch(f"/v1/accounts/{me['account']['id']}", json={"disabled": True})
        assert own.status_code == 409 and own.json()["error"]["code"] == "own_account"
        assert client.patch(f"/v1/accounts/{me['account']['id']}", json={"role": "agent"}).status_code == 409
        renamed = client.patch(f"/v1/accounts/{me['account']['id']}", json={"display_name": "운영 담당"}).json()
        assert renamed["display_name"] == "운영 담당" and client.get("/v1/auth/me").json()["role"] == "admin"


def test_disabling_or_resetting_an_account_ends_its_sessions_at_once(client: TestClient) -> None:
    _admin(client)
    agent = _make(client, "minji", "agent", "민지")
    with browser(client):
        _login(client, "minji", GOOD)
        agent_cookies = dict(client.cookies)

    def agent_role() -> str:
        with browser(client):
            client.cookies.update(agent_cookies)
            return str(client.get("/v1/auth/me").json()["role"])

    assert agent_role() == "agent"
    assert client.patch(f"/v1/accounts/{agent['id']}", json={"disabled": True}).json()["disabled"] is True
    assert agent_role() == "visitor", "끄면 열려 있던 로그인도 바로 끊긴다"
    with browser(client):
        assert client.post("/v1/auth/login", json={"username": "minji", "password": GOOD}).status_code == 401
    assert client.patch(f"/v1/accounts/{agent['id']}", json={"disabled": False}).json()["disabled"] is False

    with browser(client):
        _login(client, "minji", GOOD)
        agent_cookies = dict(client.cookies)
    reset = client.patch(f"/v1/accounts/{agent['id']}", json={"password": "reset by the admin"})
    assert reset.status_code == 200 and agent_role() == "visitor", "비밀번호를 바꿔 주면 전의 로그인이 끊긴다"
    assert client.patch(f"/v1/accounts/{agent['id']}", json={"password": "short"}).status_code == 422
    with browser(client):
        assert client.post("/v1/auth/login", json={"username": "minji", "password": GOOD}).status_code == 401
        assert _login(client, "minji", "reset by the admin")["role"] == "agent"
        agent_cookies = dict(client.cookies)
    promoted = client.patch(f"/v1/accounts/{agent['id']}", json={"role": "admin"}).json()
    assert promoted["role"] == "admin" and agent_role() == "visitor", "역할이 바뀌면 다시 로그인해야 한다"

    updates = client.get("/v1/audit?action=account.updated").json()["entries"]
    assert [(e["target"], e["data"]["changed"]) for e in reversed(updates)] == [
        ("minji", ["disabled"]), ("minji", ["disabled"]), ("minji", ["password"]), ("minji", ["role"]),
    ]  # fmt: skip
    assert [e["data"]["sessions_ended"] for e in reversed(updates)] == [1, 0, 1, 1]
    assert GOOD not in str(client.get("/v1/audit?limit=500").json()), "감사 기록에 비밀번호는 남지 않는다"


def test_audit_log_is_read_only_and_filters_by_action(client: TestClient) -> None:
    as_customer(client)
    client.put("/v1/demo/fault", json={"mode": "error"})
    client.post("/v1/demo/reset")
    with browser(client):
        _admin(client)
        everything = client.get("/v1/audit").json()["entries"]
        assert [e["action"] for e in reversed(everything)] == ["account.created", "demo.fault_set", "demo.reset", "auth.login"]
        assert everything[2]["data"] == {"mode": "error"} and everything[2]["target"].startswith("a-")
        assert [e["action"] for e in client.get("/v1/audit?action=demo.reset").json()["entries"]] == ["demo.reset"]
        assert len(client.get("/v1/audit?limit=2").json()["entries"]) == 2
        for method in ["POST", "PUT", "PATCH", "DELETE"]:
            assert client.request(method, "/v1/audit", json={}).status_code == 405, "고치거나 지우는 길이 없다"


# ---- 관리자 계정을 설정에 맞추기, 정리 --------------------------------------------------


async def test_admin_account_follows_the_settings(service: SupportService) -> None:
    assert service.repo.account_by_username("admin") is None, "비밀번호를 넣지 않으면 관리자 계정을 만들지 않는다"
    service.settings = service.settings.model_copy(update={"admin_password": SecretStr(ADMIN_PASSWORD), "admin_username": "Boss"})
    service.sync_admin_account()
    service.sync_admin_account()
    boss = service.repo.account_by_username("boss", with_hash=True)
    assert boss is not None and boss["role"] == "admin" and accounts.verify_password(ADMIN_PASSWORD, boss["password_hash"])
    assert service.repo.count_accounts()["admin"] == 1, "두 번 맞춰도 계정은 하나다"

    service.repo.create_session("h1", boss["id"], "2999-01-01T00:00:00.000+00:00")
    service.sync_admin_account()
    assert service.repo.session_account("h1") is not None, "비밀번호가 그대로면 세션을 건드리지 않는다"
    service.settings = service.settings.model_copy(update={"admin_password": None})
    service.sync_admin_account()
    assert service.repo.session_account("h1") is None and service.repo.account_by_username("boss")["disabled"] == 1  # type: ignore[index]

    # 누군가 같은 아이디로 고객 계정을 먼저 만들어 두었어도, 설정의 관리자 아이디는 관리자 계정이 된다.
    squatter = service.repo.create_account(
        account_id=accounts.new_account_id(), username="root", password_hash=accounts.hash_password(GOOD), role="customer", display_name="x"
    )
    assert squatter is not None
    service.settings = service.settings.model_copy(update={"admin_password": SecretStr(ADMIN_PASSWORD), "admin_username": "root"})
    service.sync_admin_account()
    root = service.repo.account_by_username("root", with_hash=True)
    assert root is not None and root["role"] == "admin" and not accounts.verify_password(GOOD, root["password_hash"])


async def test_old_trial_accounts_without_conversations_are_pruned(service: SupportService) -> None:
    old = (datetime.now(tz=UTC) - timedelta(days=40)).isoformat(timespec="milliseconds")

    def make(username: str, *, trial: bool) -> str:
        account = service.repo.create_account(
            account_id=accounts.new_account_id(), username=username, password_hash="scrypt$x", role="customer",
            display_name="n", customer_id="C-1001", trial=trial,
        )  # fmt: skip
        assert account is not None
        service.repo.update_account(account["id"], created_at=old)
        return str(account["id"])

    idle, busy, member, returning = (
        make("guest-idle", trial=True),
        make("guest-busy", trial=True),
        make("member", trial=False),
        make("guest-back", trial=True),
    )
    service.repo.create_conversation(
        customer_id="C-1001", customer_name="n", channel="web", sandbox_id=f"a-{busy}", source="scripted", owner_key=f"a-{busy}"
    )
    service.repo.create_session("h-back", returning, "2999-01-01T00:00:00.000+00:00")  # 방금 다시 로그인한 체험 계정
    service.repo.create_session("h-idle", idle, "2999-01-01T00:00:00.000+00:00")
    service.repo.update_account(idle, last_login_at=old)

    assert service.prune_old()["trial_accounts"] == 1
    assert service.repo.get_account(idle) is None and service.repo.session_account("h-idle") is None
    assert service.repo.get_account(busy) and service.repo.get_account(member) and service.repo.get_account(returning)
    assert service.repo.session_account("h-back") is not None


def test_staff_opening_a_customers_conversation_is_audited_once_an_hour(client: TestClient) -> None:
    cid = start_conversation(client)
    assert client.get(f"/v1/conversations/{cid}").status_code == 200
    with browser(client):
        _admin(client)
        for _ in range(3):
            assert client.get(f"/v1/conversations/{cid}").status_code == 200
        viewed = client.get("/v1/audit?action=conversation.viewed").json()["entries"]
        assert [(e["actor"], e["target"]) for e in viewed] == [("admin", cid)], (
            "고객 자신이 연 것은 적지 않고, 관리자가 연 것은 한 번만 적는다"
        )

        service = _service(client)
        service.db.execute("UPDATE audit_log SET ts = ? WHERE action = 'conversation.viewed'", ("2026-01-01T00:00:00.000+00:00",))
        client.get(f"/v1/conversations/{cid}")
        assert len(client.get("/v1/audit?action=conversation.viewed").json()["entries"]) == 2


async def test_audit_entries_older_than_the_retention_are_pruned(service: SupportService) -> None:
    service.audit(actor_id="a1", actor="old", role="admin", action="auth.login")
    service.audit(actor_id="a1", actor="new", role="admin", action="auth.login")
    service.db.execute("UPDATE audit_log SET ts = ? WHERE actor = 'old'", ("2020-01-01T00:00:00.000+00:00",))
    assert service.prune_old()["audit_entries"] == 1
    assert [e["actor"] for e in service.repo.audit_log()] == ["new"]
    service.settings.audit_retention_days = 0
    service.db.execute("UPDATE audit_log SET ts = ?", ("2020-01-01T00:00:00.000+00:00",))
    assert "audit_entries" not in service.prune_old() and len(service.repo.audit_log()) == 1
