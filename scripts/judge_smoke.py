"""판정 API(Vercel 배포용, api/index.py)가 뜨고 규칙 검사로 답하는지 확인한다. 모델은 부르지 않는다.

# CI: api/requirements.txt 만 설치한 환경에서 실행 — 배포 묶음에 빠진 의존성이 없는지 본다
BATONDESK_LLM_MODE=off python scripts/judge_smoke.py

# 배포본: 공개 주소에 같은 요청을 보낸다(토큰을 건 배포는 BATONDESK_JUDGE_API_TOKEN 환경 변수에 토큰을 두면 그 값으로 해결 판정도 확인한다)
python scripts/judge_smoke.py --url https://<프로젝트>.vercel.app [--commit <기대 커밋>]
"""

from __future__ import annotations

import argparse
import os
import runpy
import site
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
# Vercel 함수 묶음 한도는 225MB(압축 해제 기준)이다. 실행기(vercel-runtime)가 들어갈 여유를 남긴다.
MAX_SITE_PACKAGES_MB = 200

BODY = {
    "answer": "반품은 14일 이내에 가능하고 배송비는 5,000원입니다.",
    "evidence": [{"id": "K1", "text": "받은 날부터 7일 이내에 반품을 신청할 수 있습니다. 반품 배송비는 3,000원입니다."}],
    "use_llm": False,
}


def _client(url: str | None) -> Any:
    if url:
        import httpx

        return httpx.Client(base_url=url.rstrip("/"), timeout=60)
    from fastapi.testclient import TestClient

    return TestClient(runpy.run_path(str(ROOT / "api" / "index.py"))["app"])


def _site_packages_mb() -> float:
    total = 0
    for base in {Path(p) for p in site.getsitepackages()}:
        total += sum(f.stat().st_size for f in base.rglob("*") if f.is_file())
    return total / 1024 / 1024


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url")
    parser.add_argument("--commit")
    args = parser.parse_args()
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"{'PASS' if ok else 'FAIL'}  {name}{'  — ' + detail if detail else ''}")
        if not ok:
            failures.append(name)

    if not args.url:
        size = _site_packages_mb()
        check("설치된 의존성 크기", size < MAX_SITE_PACKAGES_MB, f"{size:.0f}MB / 한도 {MAX_SITE_PACKAGES_MB}MB")

    client = _client(args.url)
    health = client.get("/healthz")
    check("GET /healthz", health.status_code == 200 and health.json().get("ok") is True, health.text[:120])
    release = client.get("/v1/release").json()
    check("GET /v1/release 프롬프트 버전", set(release.get("prompts", {})) == {"grounding", "resolution"}, str(release))
    if args.commit:
        check(
            "배포된 커밋", str(release.get("commit", "")).startswith(args.commit[:7]), f"{release.get('commit')} / 기대 {args.commit[:7]}"
        )

    rules = client.post("/v1/checks/grounding", json=BODY).json()
    surfaces = {f.get("surface") for f in rules.get("fact_flags", [])}
    check(
        "POST /v1/checks/grounding (규칙 검사)",
        rules.get("mode") == "rules_only" and rules.get("verdict") == "ungrounded" and surfaces == {"14일", "5,000원"},
        f"mode={rules.get('mode')} verdict={rules.get('verdict')} flags={sorted(s for s in surfaces if s)}",
    )
    # 해결 판정은 토큰을 설정한 배포에서는 인계된 대화여도 토큰을 요구한다(모델을 부르는 길과 같은 문을 지난다).
    token = os.environ.get("BATONDESK_JUDGE_API_TOKEN", "")
    gated = bool(client.get("/").json().get("token_required_for_model"))
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    handed = client.post("/v1/checks/resolution", json={"messages": [], "handed_off": True}, headers=headers)
    if gated and not token:
        check(
            "POST /v1/checks/resolution (토큰 없이는 거부)",
            handed.status_code == 401 and handed.json().get("error", {}).get("code") == "token_required",
            handed.text[:120],
        )
    else:
        check(
            "POST /v1/checks/resolution (인계된 대화)",
            handed.status_code == 200 and handed.json().get("status") == "handed_off",
            handed.text[:120],
        )

    if not args.url:
        heavy = [m for m in ("kiwipiepy", "numpy", "sqlite3", "batondesk.service") if m in sys.modules]
        check("무거운 모듈을 불러오지 않음", not heavy, ", ".join(heavy))

    print(f"\n{'실패 ' + str(len(failures)) + '건' if failures else '모두 통과'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
