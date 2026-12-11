"""Lambda 묶음(deploy/lambda/build)이 Function URL 이벤트에 답하는지 확인한다. AWS 계정과 모델은 쓰지 않는다.

bash deploy/lambda/build.sh <커밋> && BATONDESK_LLM_MODE=off python scripts/lambda_smoke.py --commit <커밋>
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

BUILD = Path(__file__).resolve().parents[1] / "deploy" / "lambda" / "build"
BODY = {
    "answer": "반품은 14일 이내에 가능합니다.",
    "evidence": [{"id": "K1", "text": "받은 날부터 7일 이내에 반품을 신청할 수 있습니다."}],
    "use_llm": False,
}


def event(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Lambda Function URL 이 함수에 넘기는 이벤트(payload 2.0) 모양."""
    return {
        "version": "2.0",
        "routeKey": "$default",
        "rawPath": path,
        "rawQueryString": "",
        "headers": {"content-type": "application/json", "host": "example.lambda-url.on.aws"},
        "requestContext": {"http": {"method": method, "path": path, "sourceIp": "203.0.113.1", "protocol": "HTTP/1.1"}},
        "body": json.dumps(body) if body is not None else None,
        "isBase64Encoded": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--commit")
    args = parser.parse_args()
    if not (BUILD / "handler.py").is_file():
        print("FAIL  deploy/lambda/build 가 없습니다. 먼저 bash deploy/lambda/build.sh 를 돌리세요.")
        return 1
    # 묶음만으로 떠야 한다: 저장소의 src/ 가 아니라 묶음 안의 것을 쓰는지 본다.
    sys.path.insert(0, str(BUILD))
    import handler  # type: ignore[import-not-found]

    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"{'PASS' if ok else 'FAIL'}  {name}{'  — ' + detail if detail else ''}")
        if not ok:
            failures.append(name)

    def call(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        response = handler.handler(event(method, path, body), None)
        return response["statusCode"], json.loads(response["body"])

    import batondesk

    check("묶음 안의 코드를 씀", Path(batondesk.__file__).resolve().is_relative_to(BUILD), batondesk.__file__)
    status, health = call("GET", "/healthz")
    check("GET /healthz", status == 200 and health.get("ok") is True, str(health))
    status, release = call("GET", "/v1/release")
    check("GET /v1/release 프롬프트 버전", status == 200 and set(release.get("prompts", {})) == {"grounding", "resolution"}, str(release))
    if args.commit:
        check("묶음에 적힌 커밋", release.get("commit") == args.commit, f"{release.get('commit')} / 기대 {args.commit}")
    status, rules = call("POST", "/v1/checks/grounding", BODY)
    surfaces = {flag.get("surface") for flag in rules.get("fact_flags", [])}
    check(
        "POST /v1/checks/grounding (규칙 검사)",
        status == 200 and rules.get("verdict") == "ungrounded" and surfaces == {"14일"},
        f"verdict={rules.get('verdict')} flags={sorted(s for s in surfaces if s)}",
    )
    print(f"\n{'실패 ' + str(len(failures)) + '건' if failures else '모두 통과'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
