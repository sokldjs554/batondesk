"""Sendbird Chat 봇 연동.

Sendbird 에 봇을 만들고(scripts/sendbird_setup.py) 콜백 주소를 이 서버의
`POST /v1/channels/sendbird/bot` 으로 두면, 고객이 봇이 있는 그룹 채널에 메시지를 보낼 때마다
Sendbird 가 그 메시지를 보낸다. 서버는 곧바로 200 을 돌려주고(Sendbird 는 200 을 받을 때까지 다시
보낸다), 답변은 뒤에서 만들어 Platform API `POST /v3/bots/{bot_userid}/send` 로 채널에 올린다.

요청이 Sendbird 에서 왔는지는 두 가지로 확인한다.
- `x-sendbird-signature` 헤더가 있으면: 원문 본문의 HMAC-SHA256(키는 마스터 API 토큰)과 같아야 한다.
- 헤더가 없으면: 본문의 `bot.bot_token` 이 봇을 만들 때 받은 토큰과 같아야 한다.
둘 다 설정되어 있지 않으면 받지 않는다.

문서: https://sendbird.com/docs/chat/platform-api/v3/bot/bot-overview
      https://sendbird.com/docs/chat/platform-api/v3/webhook/webhook-overview (서명)
"""

from __future__ import annotations

import hashlib
import hmac
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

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
    )


class SeenMessages:
    """Sendbird 가 같은 콜백을 다시 보내도 한 번만 답하도록 최근 message_id 를 기억한다."""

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
