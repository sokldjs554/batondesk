"""새 개발 문항 5개를 실제 모델로 3회 실행하고 원본과 해시를 함께 저장한다.

python scripts/run_customer_cases.py
python scripts/run_customer_cases.py --verify eval_results/runs/<실행 폴더>
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from batondesk.evals.data import check_frozen, load_agent_cases
from batondesk.evals.evidence import CUSTOMER_CASE_IDS, seal_run, sha256, source_snapshot, validate_runtime_inputs, verify_run
from batondesk.settings import REPO_ROOT, Settings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--out", type=Path, help="새 결과 폴더. 이미 존재하는 폴더는 사용하지 않습니다.")
    options.add_argument("--verify", type=Path, help="모델 호출 없이 현재 소스와 실행 원본을 대조합니다.")
    args = parser.parse_args()
    project_root = Path(__file__).resolve().parents[1]
    if REPO_ROOT.resolve() != project_root:
        raise ValueError("다른 batondesk 체크아웃이 설치되어 있습니다. 이 저장소에서 python -m pip install -e '.[dev]' 후 다시 실행하세요.")
    # .env를 읽는 위치를 실제 평가 하위 프로세스와 일치시킨다. 키 자체는 기록하지 않는다.
    if args.out:
        args.out = args.out.resolve()
    if args.verify:
        args.verify = args.verify.resolve()
    os.chdir(project_root)
    validate_runtime_inputs(project_root, Settings())
    if args.verify:
        result = verify_run(args.verify, root=REPO_ROOT)
    else:
        if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
            raise ValueError("ANTHROPIC_API_KEY가 설정되지 않아 실행하지 않았습니다. 키가 설정된 터미널에서 다시 실행하세요.")
        cases = load_agent_cases(REPO_ROOT / "data/evals", "dev")
        ids = [case.id for case in cases]
        if any(ids.count(cid) != 1 for cid in CUSTOMER_CASE_IDS):
            raise ValueError("새 문항 5개의 ID가 누락되거나 중복되었습니다. 형식 검사를 먼저 실행하세요.")
        problems = check_frozen(REPO_ROOT / "data/evals")
        if problems:
            raise ValueError(f"동결 자료가 달라졌습니다: {problems}")
        stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S-%f")
        out = args.out or REPO_ROOT / "eval_results/runs" / f"{stamp}-agent-dev-customer-cases"
        out.mkdir(parents=True, exist_ok=False)
        request = {
            "started_at": datetime.now(tz=UTC).isoformat(),
            "case_ids": list(CUSTOMER_CASE_IDS),
            "reps": 3,
            "dataset_sha256": sha256(REPO_ROOT / "data/evals/agent/dev.jsonl"),
            "source_sha256": source_snapshot(REPO_ROOT),
        }
        (out / "request.json").write_text(json.dumps(request, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        command = [
            sys.executable,
            "-m",
            "batondesk.evals",
            "agent",
            "--split",
            "dev",
            "--engine",
            "live",
            "--reps",
            "3",
            "--concurrency",
            "2",
            "--label",
            "customer-cases",
            "--out",
            str(out.resolve()),
        ]
        for cid in CUSTOMER_CASE_IDS:
            command.extend(("--case", cid))
        print(f"새 문항 5개 × 3회 실제 모델 평가: {out}", flush=True)
        child_env = {**os.environ, "PYTHONPATH": str(project_root / "src"), "PYTHONUNBUFFERED": "1"}
        with (
            (out / "console.log").open("w", encoding="utf-8") as log,
            subprocess.Popen(command, cwd=REPO_ROOT, env=child_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as process,
        ):
            assert process.stdout is not None
            for line in process.stdout:
                print(line, end="", flush=True)
                log.write(line)
            code = process.wait()
        if code:
            raise ValueError(f"평가 명령이 종료 코드 {code}로 끝났습니다. 원본과 console.log는 {out}에 보존했습니다.")
        if request["source_sha256"] != source_snapshot(REPO_ROOT):
            raise ValueError(f"평가 도중 코드나 문항이 바뀌었습니다. 결과는 보존했지만 완료로 기록하지 않습니다: {out}")
        result = seal_run(out)
        print(f"원본 보관 폴더: {out}")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result["complete"]:
        print("15회 전체 채점이 끝나지 않았습니다. errors.jsonl을 확인하세요.", file=sys.stderr)
        return 1
    return 0 if result["failed"] == 0 else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
