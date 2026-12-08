"""Sendbird Chat 봇 연동.

Sendbird 에 봇을 만들고(scripts/sendbird_setup.py) 콜백 주소를 이 서버의
`POST /v1/channels/sendbird/bot` 으로 두면, 고객이 봇이 있는 그룹 채널에 메시지를 보낼 때마다
Sendbird 가 그 메시지를 보낸다. 서버는 곧바로 200 을 돌려주고(Sendbird 는 200 을 받을 때까지 다시
보낸다), 답변은 뒤에서 만들어 Platform API `POST /v3/bots/{bot_userid}/send` 로 채널에 올린다.

같은 메시지가 다시 와도(Sendbird 는 200 을 받을 때까지 다시 보낸다) 한 번만 답한다. 받은 message_id 는
저장소의 `channel_receipts` 표에 남겨, 서버가 다시 떠도 여러 대가 떠도 같은 메시지에 두 번 답하지 않는다.
답을 만드는 동안 채널에 봇의 "입력 중" 표시를 띄운다(그룹 채널만).

답을 스트리밍(`send_stream`)으로 보낼 수도 있다(설정 `sendbird_stream`, 기본 꺼짐). 다만 BatonDesk 는 근거 검사를
지난 답만 보내므로, 모델이 글을 만드는 동안 흘려보내지 않고 검사를 마친 글을 나눠 보낸다. 첫 글자가 뜨는 시각은
빨라지지 않는다. 스트리밍 전송에는 `data`(근거 문서 제목, 인계 여부)를 실을 수 없어 기본은 한 번에 보내기다.

요청이 Sendbird 에서 왔는지는 다음 순서로 확인한다.
- `x-sendbird-signature` 헤더가 있으면: 원문 본문의 HMAC-SHA256(키는 마스터 API 토큰)과 같아야 한다.
- 헤더가 없고 봇 토큰을 설정했으면: 본문의 `bot.bot_token` 이 그 토큰과 같아야 한다.
- 둘 다 아니면: 답을 만들기 전에 그 메시지를 Sendbird 에서 다시 읽어, 같은 채널에 같은 사람이 같은 글을
  보낸 것이 맞는지 확인한다(`confirm_message`). 봇 토큰을 따로 옮겨 적지 않아도 된다.

문서: https://sendbird.com/docs/chat/platform-api/v3/bot/bot-overview
      https://sendbird.com/docs/chat/platform-api/v3/webhook/webhook-overview (서명)
      https://sendbird.com/docs/chat/platform-api/v3/bot/sending-a-bot-message/send-streaming-message
      https://sendbird.com/docs/chat/platform-api/v3/channel/managing-typing-indicators/start-typing-indicators
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

import httpx

CALLBACK_CATEGORY = "bot_message_notification"


@dataclass(frozen=True)
class BotMessage:
    message_id: str
    channel_url: str
    sender_id: str
    text: str
    bot_userid: str
    app_id: str
    channel_type: str = "group"


VerifiedBy = Literal["signature", "bot_token", "refetch"]


def verification_path(*, signature: str | None, bot_token: str | None) -> VerifiedBy:
    """이 요청을 어떤 방법으로 믿을지. 서명 헤더가 먼저, 다음이 봇 토큰, 둘 다 없으면 메시지를 다시 읽어 본다."""
    if signature:
        return "signature"
    if bot_token:
        return "bot_token"
    return "refetch"


def verify(raw_body: bytes, payload: dict[str, Any], *, signature: str | None, api_token: str | None, bot_token: str | None) -> bool:
    if signature:
        if not api_token:
            return False
        expected = hmac.new(api_token.encode(), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature.strip())
    given = str((payload.get("bot") or {}).get("bot_token") or "")
    return bool(bot_token) and hmac.compare_digest(given.encode(), str(bot_token).encode())


def parse(payload: dict[str, Any]) -> BotMessage | None:
    """사람이 보낸 텍스트 메시지만 꺼낸다. 봇 자신의 메시지, 파일, 빈 글은 None."""
    if payload.get("category") != CALLBACK_CATEGORY:
        return None
    message = payload.get("message") or {}
    sender = payload.get("sender") or {}
    bot = payload.get("bot") or {}
    text = str(message.get("text") or "").strip()
    if not text or sender.get("user_id") in (None, "", bot.get("bot_userid")):
        return None
    if message.get("type") not in (None, "MESG"):
        return None
    return BotMessage(
        message_id=str(message.get("message_id")),
        channel_url=str((payload.get("channel") or {}).get("channel_url") or ""),
        sender_id=str(sender["user_id"]),
        text=text,
        bot_userid=str(bot.get("bot_userid") or ""),
        app_id=str(payload.get("app_id") or ""),
        channel_type=_channel_kind((payload.get("channel") or {}).get("channel_type")),
    )


def _channel_kind(raw: Any) -> str:
    """봇 콜백의 channel_type 은 "group_messaging"·"open_messaging" 꼴이다(Platform API 의 다른 응답은 "group").
    이 모듈은 "group"/"open" 둘로만 다룬다. 2026-12-08 실제 앱에 보내 보고서야 알았다(입력 중 표시가 꺼져 있었다)."""
    return "open" if str(raw or "").startswith("open") else "group"


def stream_chunks(text: str, size: int = 40) -> list[str]:
    """검사를 마친 답을 스트리밍용 조각으로 나눈다. 띄어쓰기 자리에서 끊고, 이어 붙이면 원문과 같다."""
    chunks: list[str] = []
    current = ""
    for piece in re.findall(r"\S+\s*", text) or [text]:
        if current and len(current) + len(piece) > size:
            chunks.append(current)
            current = ""
        current += piece
    if current:
        chunks.append(current)
    return chunks


class SeenMessages:
    """프로세스 안에서만 최근 message_id 를 기억한다. 서버는 저장소의 `channel_receipts` 를 쓴다(다시 떠도 남는다).
    이 클래스는 저장소 없이 이 모듈만 쓰는 경우를 위해 남겼다."""

    def __init__(self, size: int = 500) -> None:
        self._ids: OrderedDict[str, None] = OrderedDict()
        self._size = size

    def first_time(self, message_id: str) -> bool:
        if message_id in self._ids:
            return False
        self._ids[message_id] = None
        while len(self._ids) > self._size:
            self._ids.popitem(last=False)
        return True


class SendbirdClient:
    def __init__(self, app_id: str, api_token: str, *, http: httpx.AsyncClient | None = None) -> None:
        self.base = f"https://api-{app_id}.sendbird.com/v3"
        self.headers = {"Api-Token": api_token, "Content-Type": "application/json; charset=utf8"}
        self.http = http or httpx.AsyncClient(timeout=15)

    async def send_bot_message(self, bot_userid: str, channel_url: str, text: str, *, data: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"message": text, "channel_url": channel_url, "message_type": "MESG"}
        if data:
            body["data"] = data
        response = await self.http.post(f"{self.base}/bots/{bot_userid}/send", json=body, headers=self.headers)
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    async def send_bot_stream(
        self, bot_userid: str, channel_url: str, text: str, *, target_message_id: str | None = None
    ) -> dict[str, Any]:
        """`send_stream`: 한 요청의 본문에 JSON 조각을 이어 보낸다. 첫 조각은 message·channel_url, 나머지는 message_delta."""
        chunks = stream_chunks(text)

        async def body() -> AsyncIterator[bytes]:
            first: dict[str, Any] = {"message": chunks[0], "channel_url": channel_url}
            if target_message_id:
                first["target_message_id"] = target_message_id
            yield json.dumps(first, ensure_ascii=False).encode()
            for chunk in chunks[1:]:
                yield json.dumps({"message_delta": chunk}, ensure_ascii=False).encode()

        response = await self.http.post(f"{self.base}/bots/{bot_userid}/send_stream", content=body(), headers=self.headers)
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    async def typing(self, channel_url: str, user_id: str, *, on: bool) -> bool:
        """그룹 채널에 그 사용자의 "입력 중" 표시를 켜거나 끈다. 실패해도 답은 보내야 하므로 예외를 내지 않는다."""
        url = f"{self.base}/group_channels/{quote(channel_url, safe='')}/typing"
        try:
            response = await self.http.request("POST" if on else "DELETE", url, json={"user_ids": [user_id]}, headers=self.headers)
        except httpx.HTTPError:
            return False
        return response.status_code == 200

    async def confirm_message(self, message: BotMessage) -> bool:
        """콜백이 말한 메시지가 Sendbird 에 실제로 있는지(같은 채널, 같은 보낸 사람, 같은 글) 확인한다."""
        kind = "open_channels" if message.channel_type == "open" else "group_channels"
        url = f"{self.base}/{kind}/{quote(message.channel_url, safe='')}/messages/{quote(message.message_id, safe='')}"
        response = await self.http.get(url, headers=self.headers)
        if response.status_code != 200:
            return False
        found = response.json()
        sender = str((found.get("user") or {}).get("user_id") or "")
        return sender == message.sender_id and str(found.get("message") or "").strip() == message.text
