"""누가 무엇을 보는가: 방문자는 자기 대화와 저장된 예시 기록만, 관리자는 전부."""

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
    service = _service(client)
    service.settings = service.settings.model_copy(update={"admin_password": SecretStr(password) if password else None})


def _conversation_with_handoff(client: TestClient) -> tuple[str, str]:
    cid = str(client.post("/v1/conversations", json={"customer_id": "C-1001"}).json()["id"])
    handoff = client.post(f"/v1/conversations/{cid}/handoff").json()["handoff"]
    return cid, str(handoff["id"])


def test_a_visitor_gets_a_cookie_that_scripts_cannot_read(client: TestClient) -> None:
    first = client.get("/v1/auth/me")
    cookie = first.headers["set-cookie"]
    assert cookie.startswith("bd_visitor=") and "HttpOnly" in cookie and "SameSite=lax" in cookie and "Secure" not in cookie
    assert first.json() == {
        "role": "visitor",
        "admin_login_available": False,
        "sees": "이 브라우저에서 만든 대화와 저장된 예시 기록",
        "retention_days": 30,
    }
    assert "set-cookie" not in client.get("/v1/auth/me").headers, "쿠키가 있으면 다시 내주지 않는다"
    with another_browser(client):
        behind_https = client.get("/v1/auth/me", headers={"x-forwarded-proto": "https"})
        assert "Secure" in behind_https.headers["set-cookie"]


def test_visitors_see_their_own_conversations_and_handoffs_only(client: TestClient, llm: QueueLLM) -> None:
    cid, hid = _conversation_with_handoff(client)
    assert [c["id"] for c in client.get("/v1/conversations").json()["conversations"]] == [cid]
    assert [h["id"] for h in client.get("/v1/handoffs").json()["handoffs"]] == [hid]

    with another_browser(client):
        assert client.get("/v1/conversations").json()["conversations"] == []
        assert client.get("/v1/handoffs").json()["handoffs"] == []
        # 남의 인계 건은 번호를 알아도 없는 것과 같은 답을 받는다.
        for method, path, body in [
            ("GET", f"/v1/handoffs/{hid}", None),
            ("POST", f"/v1/handoffs/{hid}/claim", {"agent_name": "남"}),
            ("POST", f"/v1/handoffs/{hid}/reply", {"agent_name": "남", "text": "제가 답할게요"}),
            ("POST", f"/v1/handoffs/{hid}/resolve", {"agent_name": "남", "note": "", "return_to_ai": False}),
        ]:
            refused = client.request(method, path, json=body)
            assert refused.status_code == 404 and refused.json()["error"]["code"] == "handoff_not_found", path
        assert client.get("/v1/handoffs/nope").json() == refused.json() | {"error": refused.json()["error"]}, "없는 번호와 같은 답"
        # 대화 번호(48비트 무작위)를 아는 쪽은 대화를 열 수 있다. 위젯과 채널 웹훅이 쿠키 없이 이 길을 쓴다.
        assert client.get(f"/v1/conversations/{cid}").status_code == 200

    assert client.get(f"/v1/handoffs/{hid}").json()["status"] == "waiting", "남이 건드리지 못했다"
    assert client.post(f"/v1/handoffs/{hid}/claim", json={"agent_name": "나"}).json()["assigned_to"] == "나"


def test_metrics_and_events_are_computed_from_what_the_visitor_can_see(client: TestClient, llm: QueueLLM) -> None:
    cid = str(client.post("/v1/conversations", json={"customer_id": "C-1001"}).json()["id"])
    llm.push(fake_respond(agent_payload("7일 이내입니다.", citations=["K1"])), fake_final(SUPPORTED), fake_final(RESOLVED))
    assert client.post(f"/v1/conversations/{cid}/messages", json={"text": "반품 기한?"}).status_code == 200

    mine = client.get("/v1/metrics/summary").json()
    assert mine["viewer"] == "visitor" and mine["conversations"]["total"] == 1 and mine["responses"]["total"] == 1
    assert {e["conversation_id"] for e in client.get("/v1/events").json()["events"]} == {cid}

    with another_browser(client):
        theirs = client.get("/v1/metrics/summary").json()
        assert theirs["conversations"]["total"] == 0 and theirs["responses"]["total"] == 0
        assert client.get("/v1/events").json()["events"] == []


async def test_recorded_examples_are_visible_to_every_visitor(client: TestClient, llm: QueueLLM) -> None:
    service = _service(client)
    conv = service.create_conversation("C-1001")
    export = json.loads(json.dumps(service.export_conversation(conv["id"]), default=str))
    rid = service.import_recording(export, recording_id="demo-01", title="예시", provenance={"model": "m", "run": "r"})

    with another_browser(client):
        listed = client.get("/v1/conversations").json()["conversations"]
        assert [c["id"] for c in listed] == [rid], "저장된 예시 기록은 보이고, 주인 없는 실시간 대화는 보이지 않는다"
        assert client.get("/v1/metrics/summary?source=recorded").json()["conversations"]["total"] == 1


def test_conversations_from_a_channel_have_no_owner_and_only_the_admin_sees_them(client: TestClient, llm: QueueLLM) -> None:
    llm.push(fake_respond(agent_payload("7일 이내입니다.", citations=["K1"])), fake_final(SUPPORTED), fake_final(RESOLVED))
    sent = client.post(
        "/v1/channels/webhook", json={"channel": "kakao", "external_user_key": "u-1", "customer_id": "C-1001", "text": "반품 기한?"}
    ).json()
    assert client.get("/v1/conversations").json()["conversations"] == []

    _set_password(client)
    assert client.post("/v1/auth/login", json={"password": PASSWORD}).json()["role"] == "admin"
    assert [c["id"] for c in client.get("/v1/conversations").json()["conversations"]] == [sent["conversation_id"]]


def test_only_the_admin_can_mark_a_review_item_and_everyone_sees_the_mark(client: TestClient, llm: QueueLLM) -> None:
    cid = str(client.post("/v1/conversations", json={"customer_id": "C-1001"}).json()["id"])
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

    _set_password(client)
    assert client.post("/v1/auth/login", json={"password": PASSWORD}).status_code == 200
    assert client.put(f"/v1/review/{cid}/9", json={"status": "checked"}).status_code == 404
    assert client.put(path, json={"status": "done"}).status_code == 422, "정해진 상태만 받는다"
    marked = client.put(path, json={"status": "fixed", "note": "  FAQ 문장을 고침  "}).json()["review"]
    assert marked["status"] == "fixed" and marked["note"] == "FAQ 문장을 고침"
    assert client.get("/v1/metrics/summary").json()["flagged"][0]["review"]["status"] == "fixed"
    assert any(e["type"] == "review.marked" for e in client.get("/v1/events").json()["events"])

    client.post("/v1/auth/logout")
    seen = client.get("/v1/metrics/summary").json()["flagged"][0]["review"]
    assert seen["status"] == "fixed" and seen["note"] == "FAQ 문장을 고침", "표시는 보는 사람 모두에게 보인다"

    client.post("/v1/auth/login", json={"password": PASSWORD})
    assert client.put(path, json={"status": None}).json()["review"] is None
    assert client.get("/v1/metrics/summary").json()["flagged"][0]["review"] is None


def test_admin_login_shows_everything_and_logout_takes_it_back(client: TestClient) -> None:
    with another_browser(client):
        cid, hid = _conversation_with_handoff(client)

    unavailable = client.post("/v1/auth/login", json={"password": "x"})
    assert unavailable.status_code == 503 and unavailable.json()["error"]["code"] == "admin_login_unavailable"

    _set_password(client)
    assert client.get("/v1/auth/me").json()["admin_login_available"] is True
    wrong = client.post("/v1/auth/login", json={"password": PASSWORD + "!"})
    assert wrong.status_code == 401 and wrong.json()["error"]["code"] == "wrong_password"
    assert "bd_admin" not in client.cookies and client.get("/v1/handoffs").json()["handoffs"] == []

    logged_in = client.post("/v1/auth/login", json={"password": PASSWORD})
    cookie = next(h for h in logged_in.headers.get_list("set-cookie") if h.startswith("bd_admin="))
    assert logged_in.json()["role"] == "admin" and logged_in.json()["sees"] == "모든 대화" and "HttpOnly" in cookie
    assert PASSWORD not in cookie
    assert client.get("/v1/auth/me").json()["role"] == "admin"
    assert [h["id"] for h in client.get("/v1/handoffs").json()["handoffs"]] == [hid]
    assert client.get(f"/v1/handoffs/{hid}").json()["conversation"]["id"] == cid
    assert client.get("/v1/metrics/summary").json()["viewer"] == "admin"
    assert any(e["type"] == "auth.login" for e in client.get("/v1/events").json()["events"]), "대화에 묶이지 않은 이벤트도 본다"

    assert client.post("/v1/auth/logout").json()["role"] == "visitor"
    assert client.get("/v1/auth/me").json()["role"] == "visitor"
    assert client.get("/v1/handoffs").json()["handoffs"] == []
    assert client.get(f"/v1/handoffs/{hid}").status_code == 404


def test_changing_the_password_ends_earlier_admin_sessions(client: TestClient) -> None:
    _set_password(client)
    client.post("/v1/auth/login", json={"password": PASSWORD})
    assert client.get("/v1/auth/me").json()["role"] == "admin"
    _set_password(client, "another password")
    assert client.get("/v1/auth/me").json()["role"] == "visitor"
    _set_password(client, None)
    assert client.get("/v1/auth/me").json()["role"] == "visitor", "비밀번호를 지워도 옛 쿠키로는 못 들어온다"


def test_login_attempts_are_limited_per_hour(client: TestClient) -> None:
    _set_password(client)
    for _ in range(auth.LOGIN_ATTEMPTS_PER_HOUR):
        assert client.post("/v1/auth/login", json={"password": "guess"}).status_code == 401
    blocked = client.post("/v1/auth/login", json={"password": PASSWORD})
    assert blocked.status_code == 429 and blocked.json()["error"]["code"] == "too_many_attempts", "맞는 비밀번호도 한도를 넘으면 막힌다"
    assert client.get("/v1/auth/me").json()["role"] == "visitor"


def test_admin_token_rejects_tampering_expiry_and_other_keys() -> None:
    token = auth.issue_admin_token(PASSWORD, now=1_000.0, ttl_s=60)
    assert auth.admin_token_valid(token, PASSWORD, now=1_059.0)
    assert not auth.admin_token_valid(token, PASSWORD, now=1_060.0), "기한이 지났다"
    assert not auth.admin_token_valid(token, "other", now=1_000.0), "다른 비밀번호로 만든 서명"
    version, expires, nonce, signature = token.split(".")
    longer = f"{version}.{int(expires) + 3600}.{nonce}.{signature}"
    assert not auth.admin_token_valid(longer, PASSWORD, now=1_000.0), "기한만 늘려 고친 토큰"
    for bad in ["", "v1.x.y.z", "v2." + token[3:], token + ".extra", None]:
        assert not auth.admin_token_valid(bad, PASSWORD, now=1_000.0)
    assert not auth.admin_token_valid(token, None, now=1_000.0)


def test_each_visitor_has_their_own_example_orders(client: TestClient) -> None:
    service = _service(client)
    cid = str(client.post("/v1/conversations", json={"customer_id": "C-1001"}).json()["id"])
    mine = service.repo.get_conversation(cid)
    assert mine is not None and mine["sandbox_id"].startswith("v-") and mine["owner_key"]
    assert client.put("/v1/demo/fault", json={"mode": "timeout"}).json() == {"fault": "timeout"}
    assert client.get("/v1/demo/sandbox").json()["fault"] == "timeout"

    with another_browser(client):
        assert client.get("/v1/demo/sandbox").json()["fault"] != "timeout", "남이 켠 장애가 넘어오지 않는다"
        other_id = str(client.post("/v1/conversations", json={"customer_id": "C-1001"}).json()["id"])
        other = service.repo.get_conversation(other_id)
        assert other is not None and other["sandbox_id"] != mine["sandbox_id"] and other["owner_key"] != mine["owner_key"]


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
