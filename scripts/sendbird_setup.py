"""Sendbird 앱에 BatonDesk 봇을 만들고, 실제로 메시지를 보내 봇이 답하는지 확인한다.

    SENDBIRD_API_TOKEN=... python scripts/sendbird_setup.py --app-id <Application ID>          # 봇·테스트 채널 준비
    SENDBIRD_API_TOKEN=... python scripts/sendbird_setup.py --app-id <Application ID> --check  # 고객으로 한 마디 보내고 봇 답 기다림

여러 번 돌려도 된다(있으면 콜백 주소만 고친다). 봇 토큰은 출력하지 않는다. 서버는 서명이나 메시지 재확인으로
요청을 확인하므로 봇 토큰을 옮겨 적을 필요가 없다(src/batondesk/channels/sendbird.py).

만드는 것
- 봇 `batondesk` (콜백: <서버>/v1/channels/sendbird/bot)
- 테스트 고객 `batondesk-demo-customer`
- 그룹 채널 `batondesk-demo` (테스트 고객 + 봇)

Platform API 문서: https://sendbird.com/docs/chat/platform-api/v3/bot/bot-overview
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Any

import httpx

BOT_ID = "batondesk"
CUSTOMER_ID = "batondesk-demo-customer"
CHANNEL_URL = "batondesk-demo"
DEFAULT_SERVER = "https://batondesk.onrender.com"
CHECK_TEXT = "반품하려면 배송비가 얼마예요?"


class Sendbird:
    def __init__(self, app_id: str, token: str) -> None:
        self.http = httpx.Client(
            base_url=f"https://api-{app_id}.sendbird.com/v3",
            headers={"Api-Token": token, "Content-Type": "application/json; charset=utf8"},
            timeout=20,
        )

    def call(self, method: str, path: str, *, ok_codes: tuple[int, ...] = (), **kwargs: Any) -> dict[str, Any]:
        response = self.http.request(method, path, **kwargs)
        if response.status_code >= 400:
            body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
            if body.get("code") in ok_codes:
                return {"_exists": True, **body}
            raise SystemExit(f"{method} {path} → {response.status_code} {response.text[:300]}")
        result: dict[str, Any] = response.json()
        return result


def setup(sb: Sendbird, server: str) -> None:
    callback = f"{server.rstrip('/')}/v1/channels/sendbird/bot"
    bot = {
        "bot_nickname": "BatonDesk 상담",
        "bot_profile_url": "",
        "bot_type": "support",
        "bot_callback_url": callback,
        "is_privacy_mode": False,  # 채널의 모든 메시지를 받는다(1:1 상담 채널이라 멘션 없이 답한다)
        "enable_mark_as_read": True,
        "show_member": True,
    }
    found = sb.http.get(f"/bots/{BOT_ID}")
    if found.status_code == 200:
        sb.call("PUT", f"/bots/{BOT_ID}", json=bot)
        print(f"봇 {BOT_ID}: 있음 → 콜백 주소 갱신 ({callback})")
    else:
        sb.call("POST", "/bots", json={"bot_userid": BOT_ID, **bot})
        print(f"봇 {BOT_ID}: 만듦 (콜백 {callback})")

    made = sb.call("POST", "/users", ok_codes=(400202,), json={"user_id": CUSTOMER_ID, "nickname": "테스트 고객", "profile_url": ""})
    print(f"고객 {CUSTOMER_ID}: {'있음' if made.get('_exists') else '만듦'}")

    made = sb.call(
        "POST",
        "/group_channels",
        ok_codes=(400202,),
        json={"channel_url": CHANNEL_URL, "name": "BatonDesk 상담 (테스트)", "user_ids": [CUSTOMER_ID], "is_distinct": False},
    )
    print(f"채널 {CHANNEL_URL}: {'있음' if made.get('_exists') else '만듦'}")
    sb.call("POST", f"/bots/{BOT_ID}/channels", json={"channel_urls": [CHANNEL_URL]})
    print(f"봇을 {CHANNEL_URL} 에 넣음")


def check(sb: Sendbird, timeout_s: int) -> bool:
    sent = sb.call(
        "POST",
        f"/group_channels/{CHANNEL_URL}/messages",
        json={"message_type": "MESG", "user_id": CUSTOMER_ID, "message": CHECK_TEXT},
    )
    ts = int(sent["created_at"])
    print(f"고객 → {CHECK_TEXT}")
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(3)
        page = sb.call(
            "GET",
            f"/group_channels/{CHANNEL_URL}/messages",
            params={"message_ts": ts, "prev_limit": 0, "next_limit": 20, "include": "false"},
        )
        for message in page.get("messages", []):
            if (message.get("user") or {}).get("user_id") == BOT_ID and int(message.get("created_at", 0)) > ts:
                waited = (int(message["created_at"]) - ts) / 1000
                print(f"봇 ← {message.get('message')}")
                print(f"답까지 {waited:.1f}초 (data: {message.get('data') or '-'})")
                return True
    print(f"{timeout_s}초 안에 봇 답이 없습니다. 서버의 Sendbird 설정(BATONDESK_SENDBIRD_*)과 로그를 확인하세요.")
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--app-id", default=os.environ.get("SENDBIRD_APP_ID"), help="Sendbird Application ID")
    parser.add_argument("--server", default=DEFAULT_SERVER, help=f"BatonDesk 서버 주소 (기본 {DEFAULT_SERVER})")
    parser.add_argument("--check", action="store_true", help="준비한 뒤 고객으로 메시지를 보내 봇 답을 기다린다")
    parser.add_argument("--timeout", type=int, default=120, help="봇 답을 기다릴 초 (무료 서버가 깨어나는 시간 포함)")
    args = parser.parse_args()
    token = os.environ.get("SENDBIRD_API_TOKEN")
    if not args.app_id or not token:
        parser.error("--app-id 와 환경 변수 SENDBIRD_API_TOKEN(마스터 API 토큰)이 필요합니다")
    sb = Sendbird(args.app_id, token)
    setup(sb, args.server)
    if args.check:
        return 0 if check(sb, args.timeout) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
