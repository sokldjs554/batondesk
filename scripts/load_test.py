#!/usr/bin/env python3
"""동시 접속 측정: 고객 여러 명이 한꺼번에 대화를 열고 메시지를 주고받을 때의 응답 시간과 서버 메모리.

규칙 엔진으로 띄운 서버에 쓴다(모델 호출이 없으므로 재는 것은 서버 자신의 몫이다: 검색, 저장소, 잠금, 검사 규칙).
실제 모델의 응답 시간은 여기에 더해진다.

  BATONDESK_LLM_MODE=scripted BATONDESK_SIGNUPS_PER_HOUR=100000 batondesk serve --port 8830 &
  python scripts/load_test.py http://localhost:8830 --users 50 --turns 4 --pid $!
"""

from __future__ import annotations

import argparse
import json
import statistics
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

MESSAGES = [
    "반품 배송비는 얼마인가요?",
    "교환은 며칠 안에 신청해야 하나요?",
    "배송은 보통 얼마나 걸려요?",
    "환불은 언제 들어오나요?",
    "주문 취소는 어떻게 하나요?",
    "영수증은 어디서 받나요?",
]
CUSTOMERS = ["C-1001", "C-1002", "C-1003"]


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
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, {}


def memory_mb(pid: int | None) -> dict[str, float]:
    if pid is None:
        return {}
    fields = dict(line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines() if ":" in line)
    return {
        name: round(int(fields[key].split()[0]) / 1024, 1) for name, key in (("rss_mb", "VmRSS"), ("peak_rss_mb", "VmHWM")) if key in fields
    }


def percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(share * (len(ordered) - 1)))]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("base")
    parser.add_argument("--users", type=int, default=50)
    parser.add_argument("--turns", type=int, default=4)
    parser.add_argument("--pid", type=int, default=None, help="서버 프로세스 번호(메모리를 /proc 에서 읽는다)")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    base = args.base.rstrip("/")

    before = memory_mb(args.pid)
    latencies: list[float] = []
    failures: list[str] = []
    lock = threading.Lock()
    start_line = threading.Barrier(args.users)

    def user(index: int) -> None:
        status, account = call(base, "POST", "/v1/auth/trial", {"customer_id": CUSTOMERS[index % len(CUSTOMERS)], "token": True})
        token = str(account.get("token", ""))
        start_line.wait()
        status, conversation = call(base, "POST", "/v1/conversations", {}, token)
        if status != 200:
            with lock:
                failures.append(f"대화 시작 {status}")
            return
        for turn in range(args.turns):
            started = time.perf_counter()
            status, _ = call(
                base, "POST", f"/v1/conversations/{conversation['id']}/messages", {"text": MESSAGES[(index + turn) % len(MESSAGES)]}, token
            )
            elapsed = (time.perf_counter() - started) * 1000
            with lock:
                if status == 200:
                    latencies.append(elapsed)
                else:
                    failures.append(f"메시지 {status}")

    threads = [threading.Thread(target=user, args=(i,)) for i in range(args.users)]
    wall = time.perf_counter()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    wall = time.perf_counter() - wall

    result = {
        "users": args.users,
        "turns_per_user": args.turns,
        "answered": len(latencies),
        "failed": len(failures),
        "failures": sorted(set(failures)),
        "wall_seconds": round(wall, 1),
        "turns_per_second": round(len(latencies) / wall, 1) if wall else None,
        "latency_ms": {
            "p50": round(statistics.median(latencies), 1),
            "p95": round(percentile(latencies, 0.95), 1),
            "max": round(max(latencies), 1),
        }
        if latencies
        else None,
        "memory_before": before,
        "memory_after": memory_mb(args.pid),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.out:
        args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if latencies and not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
