"""누가 무엇을 보는가: 로그인 전에는 저장된 예시 기록만, 고객 계정은 자기 대화만, 상담원·관리자는 전부."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from pydantic import SecretStr

from batondesk.api import auth
from batondesk.llm.scripted import QueueLLM, agent_payload, fake_final, fake_respond
from batondesk.service import PRUNE_EVERY_S, SupportService

from .conftest import as_customer, start_conversation

SUPPORTED = {"claims": [{"claim": "c", "label": "supported", "evidence_ids": ["K1"], "reason": "일치"}]}
RESOLVED = {
    "status": "resolved_assumed",
    "customer_signal": "none",
    "reason": "답변 후 종료",
    "confirmation_quote": "",
    "confidence": "high",
}
PASSWORD = "correct horse battery staple"


def _service(client: TestClient) -> SupportService:
    service = client.app.state.service  # type: ignore[attr-defined]
    assert isinstance(service, SupportService)
    return service


@contextmanager
def another_browser(client: TestClient) -> Iterator[None]:
    """쿠키를 비워 다른 브라우저에서 온 요청처럼 만든다. 끝나면 원래 쿠키로 돌아간다."""
    mine = dict(client.cookies)
    client.cookies.clear()
    try:
        yield
    finally:
        client.cookies.clear()
        client.cookies.update(mine)


def _set_password(client: TestClient, password: str | None = PASSWORD) -> None:
    """설정의 관리자 비밀번호를 바꾸고, 서버가 뜰 때 하는 것처럼 관리자 계정을 거기에 맞춘다."""
    service = _service(client)
    service.settings = service.settings.model_copy(update={"admin_password": SecretStr(password) if password else None})
    service.sync_admin_account()


@contextmanager
def as_admin(client: TestClient) -> Iterator[None]:
    """다른 브라우저에서 관리자로 로그인한 요청을 보낸다."""
    _set_password(client)
    with another_browser(client):
        assert client.post("/v1/auth/login", json={"password": PASSWORD}).json()["role"] == "admin"
        yield


def _conversation_with_handoff(client: TestClient) -> tuple[str, str]:
    cid = start_conversation(client)
    handoff = client.post(f"/v1/conversations/{cid}/handoff").json()["handoff"]
    return cid, str(handoff["id"])


def test_before_login_a_visitor_gets_no_cookie_and_cannot_start_a_conversation(client: TestClient) -> None:
    first = client.get("/v1/auth/me")
    assert "set-cookie" not in first.headers, "로그인 전에는 쿠키를 두지 않는다"
    me = first.json()
    assert me["role"] == "visitor" and me["account"] is None and me["sees"] == "저장된 예시 기록만"
    assert me["can"] == dict.fromkeys(me["can"], False) and "start_conversation" in me["can"]
    refused = client.post("/v1/conversations", json={"customer_id": "C-1001"})
    assert refused.status_code == 401 and refused.json()["error"]["code"] == "login_required"
    for method, path in [("PUT", "/v1/demo/fault"), ("POST", "/v1/demo/reset")]:
        assert client.request(method, path, json={"mode": "error"}).status_code == 401, "로그인 전에 보는 공용 주문 데이터는 바꿀 수 없다"


def test_customers_see_their_own_conversations_and_handoffs_only(client: TestClient, llm: QueueLLM) -> None:
    cid, hid = _conversation_with_handoff(client)
    assert [c["id"] for c in client.get("/v1/conversations").json()["conversations"]] == [cid]
    assert [h["id"] for h in client.get("/v1/handoffs").json()["handoffs"]] == [hid]

    before = len(client.get(f"/v1/conversations/{cid}").json()["messages"])

    def refused_everything(who: str) -> None:
        assert client.get("/v1/conversations").json()["conversations"] == [], who
        assert client.get("/v1/handoffs").json()["handoffs"] == [], who
        # 남의 인계 건과 대화는 번호를 알아도 없는 것과 같은 답을 받는다.
        for method, path, body in [
            ("GET", f"/v1/handoffs/{hid}", None),
            ("POST", f"/v1/handoffs/{hid}/claim", {"agent_name": "남"}),
            ("POST", f"/v1/handoffs/{hid}/reply", {"agent_name": "남", "text": "제가 답할게요"}),
            ("POST", f"/v1/handoffs/{hid}/resolve", {"agent_name": "남", "note": "", "return_to_ai": False}),
        ]:
            refused = client.request(method, path, json=body)
            assert refused.status_code == 404 and refused.json()["error"]["code"] == "handoff_not_found", (who, path)
        assert client.get("/v1/handoffs/nope").json() == refused.json(), "없는 번호와 같은 답"
        for method, path, body in [
            ("GET", f"/v1/conversations/{cid}", None),
            ("GET", f"/v1/conversations/{cid}?trace=true", None),
            ("POST", f"/v1/conversations/{cid}/messages", {"text": "남의 대화에 끼어들기"}),
            ("POST", f"/v1/conversations/{cid}/handoff", None),
            ("POST", f"/v1/conversations/{cid}/feedback", {"resolved": True}),
        ]:
            refused = client.request(method, path, json=body)
            assert refused.status_code == 404 and refused.json()["error"]["code"] == "conversation_not_found", (who, path)
        assert client.get("/v1/conversations/nope").json() == refused.json(), "없는 번호와 같은 답"
        with client.stream("POST", f"/v1/conversations/{cid}/messages/stream", json={"text": "x"}) as stream:
            assert "conversation_not_found" in "".join(stream.iter_text()), who

    with another_browser(client):
        refused_everything("로그인 전")
        as_customer(client)
        refused_everything("다른 고객 계정")

    assert len(client.get(f"/v1/conversations/{cid}").json()["messages"]) == before, "남이 메시지를 넣지 못했다"
    assert client.get(f"/v1/handoffs/{hid}").json()["status"] == "waiting", "남이 건드리지 못했다"
    # 체험 설정이 켜져 있으면 고객 계정이 자기 대화의 인계 건을 상담원 입장에서 처리해 볼 수 있다.
    assert client.post(f"/v1/handoffs/{hid}/claim", json={"agent_name": "나"}).json()["assigned_to"] == "나"


def test_metrics_and_events_are_computed_from_what_the_account_can_see(client: TestClient, llm: QueueLLM) -> None:
    cid = start_conversation(client)
    llm.push(fake_respond(agent_payload("7일 이내입니다.", citations=["K1"])), fake_final(SUPPORTED), fake_final(RESOLVED))
    assert client.post(f"/v1/conversations/{cid}/messages", json={"text": "반품 기한?"}).status_code == 200

    mine = client.get("/v1/metrics/summary").json()
    assert mine["viewer"] == "customer" and mine["conversations"]["total"] == 1 and mine["responses"]["total"] == 1
    assert {e["conversation_id"] for e in client.get("/v1/events").json()["events"]} == {cid}

    with another_browser(client):
        theirs = client.get("/v1/metrics/summary").json()
        assert theirs["viewer"] == "visitor" and theirs["conversations"]["total"] == 0 and theirs["responses"]["total"] == 0
        assert client.get("/v1/events").json()["events"] == []


async def test_recorded_examples_are_visible_to_every_visitor(client: TestClient, llm: QueueLLM) -> None:
    service = _service(client)
    conv = service.create_conversation("C-1001")
    export = json.loads(json.dumps(service.export_conversation(conv["id"]), default=str))
    rid = service.import_recording(export, recording_id="demo-01", title="예시", provenance={"model": "m", "run": "r"})

    with another_browser(client):
        listed = client.get("/v1/conversations").json()["conversations"]
        assert [c["id"] for c in listed] == [rid], "저장된 예시 기록은 보이고, 주인 없는 실시간 대화는 보이지 않는다"
        assert client.get(f"/v1/conversations/{rid}?trace=true").status_code == 200, "저장된 예시 기록은 로그인 없이 연다"
        assert client.get(f"/v1/conversations/{conv['id']}").status_code == 404
        assert client.get("/v1/metrics/summary?source=recorded").json()["conversations"]["total"] == 1


def test_conversations_from_a_channel_have_no_owner_and_only_staff_see_them(client: TestClient, llm: QueueLLM) -> None:
    llm.push(fake_respond(agent_payload("7일 이내입니다.", citations=["K1"])), fake_final(SUPPORTED), fake_final(RESOLVED))
    sent = client.post(
        "/v1/channels/webhook", json={"channel": "kakao", "external_user_key": "u-1", "customer_id": "C-1001", "text": "반품 기한?"}
    ).json()
    as_customer(client)
    assert client.get("/v1/conversations").json()["conversations"] == []
    assert client.get(f"/v1/conversations/{sent['conversation_id']}").status_code == 404, (
        "채널로 온 대화는 번호를 알아도 고객 계정이 열지 못한다"
    )

    with as_admin(client):
        assert [c["id"] for c in client.get("/v1/conversations").json()["conversations"]] == [sent["conversation_id"]]
        assert client.get(f"/v1/conversations/{sent['conversation_id']}").status_code == 200


def test_only_the_admin_can_mark_a_review_item_and_everyone_sees_the_mark(client: TestClient, llm: QueueLLM) -> None:
    cid = start_conversation(client)
    llm.push(
        fake_respond(agent_payload("반품은 14일 이내입니다.", citations=["K1"])),
        fake_final({"claims": [{"claim": "14일", "label": "contradicted", "evidence_ids": ["K1"], "reason": "7일"}]}),
        fake_respond(agent_payload("7일 이내입니다.", citations=["K1"])),
        fake_final(SUPPORTED),
        fake_final(RESOLVED),
    )
    assert client.post(f"/v1/conversations/{cid}/messages", json={"text": "반품 기한?"}).status_code == 200
    path = f"/v1/review/{cid}/1"
    assert client.get("/v1/metrics/summary").json()["flagged"][0]["review"] is None

    refused = client.put(path, json={"status": "checked", "note": ""})
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "admin_only"
    with another_browser(client):
        assert client.put(path, json={"status": "checked", "note": ""}).json()["error"]["code"] == "login_required"

    with as_admin(client):
        assert client.put(f"/v1/review/{cid}/9", json={"status": "checked"}).status_code == 404
        assert client.put(path, json={"status": "done"}).status_code == 422, "정해진 상태만 받는다"
        marked = client.put(path, json={"status": "fixed", "note": "  FAQ 문장을 고침  "}).json()["review"]
        assert marked["status"] == "fixed" and marked["note"] == "FAQ 문장을 고침"
        assert client.get("/v1/metrics/summary").json()["flagged"][0]["review"]["status"] == "fixed"
        assert any(e["type"] == "review.marked" for e in client.get("/v1/events").json()["events"])
        entry = client.get("/v1/audit?action=review.marked").json()["entries"][0]
        assert entry["actor"] == "admin" and entry["target"] == f"{cid}#1" and entry["data"] == {"status": "fixed"}

    seen = client.get("/v1/metrics/summary").json()["flagged"][0]["review"]
    assert seen["status"] == "fixed" and seen["note"] == "FAQ 문장을 고침", "표시는 그 대화를 보는 사람 모두에게 보인다"

    with as_admin(client):
        assert client.put(path, json={"status": None}).json()["review"] is None
    assert client.get("/v1/metrics/summary").json()["flagged"][0]["review"] is None


def test_admin_login_shows_everything_and_logout_takes_it_back(client: TestClient) -> None:
    with another_browser(client):
        cid, hid = _conversation_with_handoff(client)

    assert client.get("/v1/auth/me").json()["admin_login_available"] is False
    unavailable = client.post("/v1/auth/login", json={"password": "x"})
    assert unavailable.status_code == 401 and unavailable.json()["error"]["code"] == "wrong_credentials", (
        "비밀번호를 넣지 않은 서버에는 관리자 계정이 없다"
    )

    _set_password(client)
    assert client.get("/v1/auth/me").json()["admin_login_available"] is True
    wrong = client.post("/v1/auth/login", json={"password": PASSWORD + "!"})
    assert wrong.status_code == 401 and wrong.json()["error"]["code"] == "wrong_credentials"
    assert auth.SESSION_COOKIE not in client.cookies and client.get("/v1/handoffs").json()["handoffs"] == []

    logged_in = client.post("/v1/auth/login", json={"username": "Admin ", "password": PASSWORD})
    cookie = next(h for h in logged_in.headers.get_list("set-cookie") if h.startswith(f"{auth.SESSION_COOKIE}="))
    assert logged_in.json()["role"] == "admin" and "HttpOnly" in cookie and "SameSite=lax" in cookie and "Secure" not in cookie
    assert logged_in.json()["sees"] == "모든 대화와 인계 건, 계정, 감사 기록" and all(logged_in.json()["can"].values())
    assert PASSWORD not in cookie and "token" not in logged_in.json()
    assert client.get("/v1/auth/me").json()["role"] == "admin"
    assert [h["id"] for h in client.get("/v1/handoffs").json()["handoffs"]] == [hid]
    assert client.get(f"/v1/handoffs/{hid}").json()["conversation"]["id"] == cid
    assert client.get("/v1/metrics/summary").json()["viewer"] == "admin"
    actions = [e["action"] for e in client.get("/v1/audit").json()["entries"]]
    assert actions.count("auth.login") == 1 and actions.count("auth.login_failed") == 2

    assert client.post("/v1/auth/logout").json()["role"] == "visitor"
    assert client.get("/v1/auth/me").json()["role"] == "visitor"
    assert client.get("/v1/handoffs").json()["handoffs"] == []
    assert client.get(f"/v1/handoffs/{hid}").status_code == 404
    assert client.get("/v1/audit").status_code == 401

    behind_https = client.post("/v1/auth/login", json={"password": PASSWORD}, headers={"x-forwarded-proto": "https"})
    assert "Secure" in behind_https.headers["set-cookie"]


def test_changing_the_password_ends_earlier_admin_sessions(client: TestClient) -> None:
    _set_password(client)
    client.post("/v1/auth/login", json={"password": PASSWORD})
    assert client.get("/v1/auth/me").json()["role"] == "admin"
    _set_password(client, "another password")
    assert client.get("/v1/auth/me").json()["role"] == "visitor"
    assert client.post("/v1/auth/login", json={"password": PASSWORD}).status_code == 401
    assert client.post("/v1/auth/login", json={"password": "another password"}).json()["role"] == "admin"
    _set_password(client, None)
    assert client.get("/v1/auth/me").json()["role"] == "visitor", "비밀번호를 지우면 관리자 계정이 꺼지고 세션도 끊긴다"
    assert client.post("/v1/auth/login", json={"password": "another password"}).status_code == 401
    _set_password(client, "another password")
    assert client.post("/v1/auth/login", json={"password": "another password"}).json()["role"] == "admin", "다시 넣으면 켜진다"


def test_login_attempts_are_limited_per_hour(client: TestClient) -> None:
    _set_password(client)
    for _ in range(auth.LOGIN_ATTEMPTS_PER_HOUR):
        assert client.post("/v1/auth/login", json={"password": "guess"}).status_code == 401
    blocked = client.post("/v1/auth/login", json={"password": PASSWORD})
    assert blocked.status_code == 429 and blocked.json()["error"]["code"] == "too_many_attempts", "맞는 비밀번호도 한도를 넘으면 막힌다"
    assert client.get("/v1/auth/me").json()["role"] == "visitor"


def test_each_account_has_its_own_example_orders(client: TestClient) -> None:
    service = _service(client)
    cid = start_conversation(client)
    mine = service.repo.get_conversation(cid)
    assert mine is not None and mine["sandbox_id"].startswith("a-") and mine["owner_key"] == mine["sandbox_id"]
    assert client.put("/v1/demo/fault", json={"mode": "timeout"}).json() == {"fault": "timeout"}
    assert client.get("/v1/demo/sandbox").json()["fault"] == "timeout"

    with another_browser(client):
        assert client.get("/v1/demo/sandbox").json()["fault"] != "timeout", "남이 켠 장애가 넘어오지 않는다"
        other_id = start_conversation(client)
        other = service.repo.get_conversation(other_id)
        assert other is not None and other["sandbox_id"] != mine["sandbox_id"] and other["owner_key"] != mine["owner_key"]
        assert client.get("/v1/demo/sandbox").json()["fault"] != "timeout"


def test_requests_without_cookies_do_not_pile_up_order_sandboxes(client: TestClient) -> None:
    store = _service(client).commerce_store
    before = len(store._sandboxes)
    for path in ["/v1/demo/customers", "/v1/demo/sandbox"] * 3:
        with another_browser(client):  # 쿠키를 돌려보내지 않는 호출(검사 스크립트, 수집기)
            assert client.get(path).status_code == 200
    assert len(store._sandboxes) == before


async def test_old_conversations_are_removed_while_the_server_keeps_running(service: SupportService) -> None:
    """화면에 "30일이 지나면 지워집니다"라고 적는다. 서버가 다시 뜨지 않아도 그렇게 되어야 한다."""
    stamp = (datetime.now(tz=UTC) - timedelta(days=40)).isoformat(timespec="milliseconds")
    old = service.repo.create_conversation(
        customer_id="C-1001", customer_name="n", channel="web", sandbox_id="demo", source="scripted", created_at=stamp
    )["id"]
    service.create_conversation("C-1001")
    assert service.repo.get_conversation(old) is not None, "방금 정리했으면 대화를 만들 때마다 다시 하지는 않는다"
    service._pruned_at -= PRUNE_EVERY_S + 1
    recent = service.create_conversation("C-1001")["id"]
    assert service.repo.get_conversation(old) is None and service.repo.get_conversation(recent) is not None
