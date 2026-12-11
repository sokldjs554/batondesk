#!/usr/bin/env python3
"""서버 두 대가 저장소 하나를 쓰는지 밖에서 확인한다(규칙 엔진으로 띄운 서버 두 대의 주소를 받는다).

  python scripts/two_instance_check.py http://localhost:8001 http://localhost:8002

CI 의 image 작업이 배포 이미지로 컨테이너 두 대와 Postgres 를 띄우고 이 스크립트를 돌린다.
"""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request

RESULTS: list[bool] = []


def call(
    base: str, method: str, path: str, body: dict[str, object] | None = None, token: str | None = None
) -> tuple[int, dict[str, object]]:
    headers = {"content-type": "application/json"}
    if token:
        headers["authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        base + path, method=method, headers=headers, data=json.dumps(body).encode() if body is not None else None
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, {}


def check(name: str, ok: bool, detail: object = "") -> None:
    RESULTS.append(ok)
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail if not ok or detail != '' else ''}".rstrip())


def main() -> int:
    a, b = (arg.rstrip("/") for arg in sys.argv[1:3])
    releases = [call(base, "GET", "/v1/release")[1] for base in (a, b)]
    stores = [release.get("store") for release in releases]
    check("두 서버가 같은 종류의 저장소를 쓴다", stores[0] == stores[1], stores)

    status, joined = call(a, "POST", "/v1/auth/trial", {"customer_id": "C-1002", "token": True})
    token = str(joined.get("token", ""))
    check("A 에서 체험 계정 만들기", status == 200 and bool(token), status)
    status, me = call(b, "GET", "/v1/auth/me", token=token)
    check("A 에서 한 로그인을 B 가 알아본다", status == 200 and me.get("role") == "customer", me.get("role"))

    status, conversation = call(a, "POST", "/v1/conversations", {}, token)
    cid = str(conversation.get("id", ""))
    check("A 에서 대화 시작", status == 200 and bool(cid), status)
    status, _ = call(b, "POST", f"/v1/conversations/{cid}/messages", {"text": "반품 배송비 얼마예요?"}, token)
    check("B 가 그 대화의 메시지에 답한다", status == 200, status)
    status, seen = call(a, "GET", f"/v1/conversations/{cid}", token=token)
    roles = [m["role"] for m in seen.get("messages", [])]  # type: ignore[union-attr]
    check("A 가 B 의 답을 본다", roles == ["customer", "ai"], roles)

    # 같은 대화에 메시지 두 개를 두 서버로 한꺼번에 보낸다. 턴은 하나씩 돌고 둘 다 답을 받는다.
    statuses: dict[str, int] = {}

    def send(base: str, text: str) -> None:
        statuses[base] = call(base, "POST", f"/v1/conversations/{cid}/messages", {"text": text}, token)[0]

    threads = [
        threading.Thread(target=send, args=(a, "교환은 며칠 안에 신청해야 하나요?")),
        threading.Thread(target=send, args=(b, "배송은 얼마나 걸려요?")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    status, seen = call(b, "GET", f"/v1/conversations/{cid}", token=token)
    roles = [m["role"] for m in seen.get("messages", [])]  # type: ignore[union-attr]
    check(
        "동시에 온 두 메시지가 차례로 처리된다",
        sorted(statuses.values()) == [200, 200] and roles == ["customer", "ai"] * 3,
        (statuses, roles),
    )
    check("턴 수가 서버를 합쳐 맞는다", seen.get("turn_count") == 3, seen.get("turn_count"))

    status, _ = call(a, "PUT", "/v1/demo/fault", {"mode": "error"}, token)
    status, sandbox = call(b, "GET", "/v1/demo/sandbox", token=token)
    check("A 에서 켠 장애 설정을 B 가 본다", sandbox.get("fault") == "error", sandbox.get("fault"))

    call(b, "POST", "/v1/auth/logout", token=token)
    status, _ = call(a, "POST", "/v1/conversations", {}, token)
    check("B 에서 로그아웃하면 A 에서도 끝난다", status == 401, status)

    print(f"\n합계 {len(RESULTS)}건 중 통과 {sum(RESULTS)}건")
    return 0 if all(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
