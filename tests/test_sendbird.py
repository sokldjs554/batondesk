"""Sendbird Chat 봇 연동: 요청 검증, 메시지 꺼내기, 콜백 → 에이전트 → 봇 답장.

Sendbird 서버에는 닿지 않는다. 답장을 보내는 함수를 가짜로 바꿔 무엇을 보냈는지 본다.
실제 앱에서의 확인은 scripts/sendbird_setup.py --check 가 한다.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from batondesk.api.app import create_app
from batondesk.channels import sendbird
from batondesk.llm.scripted import QueueLLM, agent_payload, fake_final, fake_respond
from batondesk.settings import Settings

from .conftest import FIXED_NOW
from .test_service_api import RESOLVED, SUPPORTED

API_TOKEN = "master-token-for-test"
BOT_TOKEN = "bot-token-for-test"


def callback(text: str, *, message_id: int = 1, sender: str = "customer-1", token: str = BOT_TOKEN) -> dict[str, Any]:
    return {
        "category": "bot_message_notification",
        "ts": 1764640000000,
        "sender": {"user_id": sender, "nickname": "고객"},
        "bot": {"bot_userid": "batondesk", "bot_token": token},
        "members": [],
        "mentioned": [],
        "message": {"message_id": message_id, "type": "MESG", "text": text},
        "channel": {"channel_url": "sendbird_group_channel_1", "channel_type": "group"},
        "app_id": "APP-TEST",
    }


def test_signature_uses_the_raw_body_and_master_token() -> None:
    body = json.dumps(callback("반품 기한?"), ensure_ascii=False).encode()
    good = hmac.new(API_TOKEN.encode(), body, hashlib.sha256).hexdigest()
    payload = json.loads(body)
    assert sendbird.verify(body, payload, signature=good, api_token=API_TOKEN, bot_token=None)
    assert not sendbird.verify(body + b" ", payload, signature=good, api_token=API_TOKEN, bot_token=None)
    assert not sendbird.verify(body, payload, signature=good, api_token="other", bot_token=None)


def test_without_a_signature_the_bot_token_must_match() -> None:
    body = b"{}"
    assert sendbird.verify(body, callback("x"), signature=None, api_token=API_TOKEN, bot_token=BOT_TOKEN)
    assert not sendbird.verify(body, callback("x", token="guess"), signature=None, api_token=API_TOKEN, bot_token=BOT_TOKEN)
    assert not sendbird.verify(body, callback("x", token=""), signature=None, api_token=API_TOKEN, bot_token=None)


def test_only_customer_text_messages_are_answered() -> None:
    assert sendbird.parse(callback("반품 기한?")) is not None
    assert sendbird.parse(callback("   ")) is None
    assert sendbird.parse(callback("내가 보낸 답", sender="batondesk")) is None
    assert sendbird.parse({**callback("x"), "category": "group_channel:message_send"}) is None
    seen = sendbird.SeenMessages(size=2)
    assert seen.first_time("1") and not seen.first_time("1")


@pytest.fixture
def sb(tmp_path: Path, llm: QueueLLM, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, list[dict[str, Any]]]]:
    sent: list[dict[str, Any]] = []

    async def fake_send(
        self: sendbird.SendbirdClient, bot_userid: str, channel_url: str, text: str, *, data: str | None = None
    ) -> dict[str, Any]:
        sent.append(
            {"base": self.base, "bot": bot_userid, "channel": channel_url, "text": text, "data": json.loads(data) if data else None}
        )
        return {}

    monkeypatch.setattr(sendbird.SendbirdClient, "send_bot_message", fake_send)
    monkeypatch.setattr("batondesk.api.routers.ops._seen", sendbird.SeenMessages())
    settings = Settings(
        db_path=tmp_path / "sb.sqlite3",
        llm_mode="scripted",
        load_recordings=False,
        sendbird_app_id="APP-TEST",
        sendbird_api_token=API_TOKEN,
        sendbird_bot_token=BOT_TOKEN,
        _env_file=None,  # type: ignore[call-arg]
    )
    app = create_app(settings, llm=llm)
    with TestClient(app) as client:
        app.state.service.resolution_inline = True
        app.state.service.commerce_store.reset("demo", fixed_now=FIXED_NOW)
        yield client, sent


def _wait(sent: list[dict[str, Any]], n: int) -> None:
    deadline = time.time() + 5
    while len(sent) < n and time.time() < deadline:
        time.sleep(0.02)


def test_callback_is_answered_once_in_the_same_conversation(sb: tuple[TestClient, list[dict[str, Any]]], llm: QueueLLM) -> None:
    client, sent = sb
    llm.push(fake_respond(agent_payload("7일 이내입니다.", citations=["K1"])), fake_final(SUPPORTED), fake_final(RESOLVED))
    first = client.post("/v1/channels/sendbird/bot", json=callback("반품 기한이 어떻게 돼요?", message_id=10))
    assert first.status_code == 200 and first.json()["queued"] is True
    _wait(sent, 1)
    assert sent[0]["text"] == "7일 이내입니다." and sent[0]["bot"] == "batondesk"
    assert sent[0]["base"] == "https://api-APP-TEST.sendbird.com/v3" and sent[0]["data"]["action"] == "answer"
    # Sendbird 가 같은 메시지를 다시 보내도 답하지 않는다
    again = client.post("/v1/channels/sendbird/bot", json=callback("반품 기한이 어떻게 돼요?", message_id=10))
    assert again.json()["queued"] is False
    llm.push(fake_respond(agent_payload("주문번호를 알려 주세요.", action="ask")), fake_final(RESOLVED))
    client.post("/v1/channels/sendbird/bot", json=callback("접수해 주세요", message_id=11))
    _wait(sent, 2)
    assert len(sent) == 2 and sent[1]["data"]["conversation_id"] == sent[0]["data"]["conversation_id"]


def test_unverified_callback_is_rejected(sb: tuple[TestClient, list[dict[str, Any]]]) -> None:
    client, sent = sb
    forged = client.post("/v1/channels/sendbird/bot", json=callback("x", token="guess"))
    assert forged.status_code == 401 and forged.json()["error"]["code"] == "bad_signature"
    signed = client.post("/v1/channels/sendbird/bot", content=b'{"category":"x"}', headers={"x-sendbird-signature": "00"})
    assert signed.status_code == 401
    assert not sent


def test_not_configured_server_says_so(client: TestClient) -> None:
    response = client.post("/v1/channels/sendbird/bot", json=callback("x"))
    assert response.status_code == 503 and response.json()["error"]["code"] == "sendbird_not_configured"


def test_without_signature_or_bot_token_the_message_is_read_back_before_answering(
    tmp_path: Path, llm: QueueLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    asked: list[str] = []

    async def fake_send(
        self: sendbird.SendbirdClient, bot_userid: str, channel_url: str, text: str, *, data: str | None = None
    ) -> dict[str, Any]:
        sent.append(text)
        return {}

    async def fake_confirm(self: sendbird.SendbirdClient, message: sendbird.BotMessage) -> bool:
        asked.append(message.message_id)
        return message.message_id == "21"  # 21 은 Sendbird 에 있고, 20 은 없는(꾸민) 메시지

    monkeypatch.setattr(sendbird.SendbirdClient, "send_bot_message", fake_send)
    monkeypatch.setattr(sendbird.SendbirdClient, "confirm_message", fake_confirm)
    monkeypatch.setattr("batondesk.api.routers.ops._seen", sendbird.SeenMessages())
    settings = Settings(
        db_path=tmp_path / "sb2.sqlite3",
        llm_mode="scripted",
        load_recordings=False,
        sendbird_app_id="APP-TEST",
        sendbird_api_token=API_TOKEN,
        _env_file=None,  # type: ignore[call-arg]
    )
    app = create_app(settings, llm=llm)
    with TestClient(app) as client:
        app.state.service.resolution_inline = True
        app.state.service.commerce_store.reset("demo", fixed_now=FIXED_NOW)
        forged = client.post("/v1/channels/sendbird/bot", json=callback("x", message_id=20, token=""))
        assert forged.status_code == 200, "Sendbird 가 다시 보내지 않게 200 은 돌려준다"
        llm.push(fake_respond(agent_payload("7일 이내입니다.", citations=["K1"])), fake_final(SUPPORTED), fake_final(RESOLVED))
        client.post("/v1/channels/sendbird/bot", json=callback("반품 기한이 어떻게 돼요?", message_id=21, token=""))
        _wait(sent, 1)
    assert asked == ["20", "21"] and sent == ["7일 이내입니다."], "확인되지 않은 메시지에는 모델을 부르지도, 답하지도 않는다"


async def test_confirm_message_compares_channel_sender_and_text() -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Api-Token"] == API_TOKEN
        assert request.url.path == "/v3/group_channels/sendbird_group_channel_1/messages/7"
        return httpx.Response(200, json={"message": "반품 기한?", "user": {"user_id": "customer-1"}})

    client = sendbird.SendbirdClient("APP-TEST", API_TOKEN, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    real = sendbird.parse(callback("반품 기한?", message_id=7))
    other = sendbird.parse(callback("다른 글", message_id=7))
    assert real is not None and other is not None
    assert await client.confirm_message(real)
    assert not await client.confirm_message(other)
