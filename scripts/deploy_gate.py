"""배포해도 되는지 정한다. deploy 워크플로가 부르고, tests/test_gates.py 가 일부러 망가뜨린 입력으로 시험한다.

입력은 이 커밋의 워크플로 실행 목록(한 줄에 "이름 상태 결론")과, 이 커밋·main 머리 커밋이다.
판단 순서:
  1. ci 실행이 없으면 기다린다(아직 시작 전).
  2. 하나라도 끝나지 않았으면 기다린다.
  3. 하나라도 success 가 아니면 막는다(failure, cancelled, skipped, timed_out 모두).
  4. main 에 더 새 커밋이 있으면 건너뛴다(새 커밋이 자기 검사를 거친 뒤 배포된다).
  5. 그 밖에는 배포한다.

    python scripts/deploy_gate.py --runs runs.txt --sha <커밋> --head <main 머리>
출력: 첫 줄에 판단("deploy", "wait: ...", "block: ...", "skip: ..."). 막을 때 종료 코드 1.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

GATED = ("ci", "eval-live")


def decide(lines: list[str], sha: str, head: str) -> str:
    runs: list[tuple[str, str, str]] = []
    for line in lines:
        parts = line.split()
        if len(parts) < 2 or parts[0] not in GATED:
            continue
        name, status = parts[0], parts[1]
        conclusion = parts[2] if len(parts) > 2 else ""
        runs.append((name, status, conclusion))
    if not any(name == "ci" for name, _, _ in runs):
        return "wait: ci 실행이 없음"
    for name, status, _ in runs:
        if status != "completed":
            return f"wait: {name} 진행 중"
    for name, _, conclusion in runs:
        if conclusion != "success":
            return f"block: {name} {conclusion or 'unknown'}"
    if head and head != sha:
        return f"skip: main 에 더 새 커밋({head[:8]})"
    return "deploy"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs", required=True, help='"이름 상태 결론" 줄이 담긴 파일')
    parser.add_argument("--sha", required=True)
    parser.add_argument("--head", required=True)
    args = parser.parse_args()
    decision = decide(Path(args.runs).read_text(encoding="utf-8").splitlines(), args.sha, args.head)
    print(decision)
    return 1 if decision.startswith("block") else 0


if __name__ == "__main__":
    sys.exit(main())
