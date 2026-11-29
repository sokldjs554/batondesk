"""새 개발 문항의 실행 범위와 원본 파일을 대조한다. 모델 품질 판정과는 별개다."""

from __future__ import annotations

import gzip
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

from batondesk.settings import Settings

CUSTOMER_CASE_IDS = tuple(f"A-D-CU-{n:02d}" for n in range(1, 6))
RAW_FILES = ("request.json", "manifest.json", "summary.json", "results.jsonl", "errors.jsonl", "trajectories.jsonl.gz")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_snapshot(root: Path) -> dict[str, str]:
    """실행에 영향을 주는 코드·정책·프롬프트·예시 주문·문항의 내용 해시."""
    files = {root / "pyproject.toml", root / "data/evals/agent/dev.jsonl"}
    runner = root / "scripts/run_customer_cases.py"
    if runner.is_file():
        files.add(runner)
    for dirname in ("src/batondesk", "prompts", "kb", "data/commerce"):
        files.update(
            path for path in (root / dirname).rglob("*") if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
        )
    return {path.relative_to(root).as_posix(): sha256(path) for path in sorted(files)}


def validate_runtime_inputs(root: Path, settings: Settings) -> None:
    """이 다섯 문항은 저장소의 예시 정책·주문으로만 실행한다."""
    for name, relative in (("kb_dir", "kb"), ("prompts_dir", "prompts"), ("data_dir", "data")):
        if Path(getattr(settings, name)).resolve() != (root / relative).resolve():
            raise ValueError(f"새 문항 평가는 저장소의 기본 {relative} 폴더를 사용해야 합니다. BATONDESK_{name.upper()} 설정을 확인하세요.")
    if settings.commerce_url is not None:
        raise ValueError("새 문항 평가는 예시 주문을 사용합니다. 외부 BATONDESK_COMMERCE_URL 설정을 해제하세요.")


def _json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"JSON 객체가 아닙니다: {path.name}")
    return value


def _rows(path: Path) -> list[dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") if path.suffix == ".gz" else path.open(encoding="utf-8") as handle:
        rows = [json.loads(line) for line in handle if line.strip()]
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"결과 행의 형식이 잘못되었습니다: {path.name}")
    return rows


def _keys(rows: list[dict[str, Any]]) -> list[tuple[str, int]]:
    keys = []
    for row in rows:
        cid, rep = row.get("case_id"), row.get("rep")
        if cid not in CUSTOMER_CASE_IDS or type(rep) is not int or rep not in (1, 2, 3):
            raise ValueError("요청하지 않은 문항 또는 반복 번호가 있습니다.")
        keys.append((cid, rep))
    return keys


def inspect_run(out: Path) -> dict[str, Any]:
    """15개 시도의 원본·오류·상세 기록과 요약을 직접 재집계한다."""
    missing = [name for name in RAW_FILES if not (out / name).is_file()]
    if missing:
        raise ValueError(f"원본 파일이 없습니다: {', '.join(missing)}")
    request, manifest, summary = (_json(out / name) for name in RAW_FILES[:3])
    if request.get("case_ids") != list(CUSTOMER_CASE_IDS) or request.get("reps") != 3:
        raise ValueError("요청 범위는 새 문항 5개 × 3회여야 합니다.")
    if manifest.get("engine") != "live" or manifest.get("quality_numbers") is not True or summary.get("engine") != "live":
        raise ValueError("실제 모델 실행 결과가 아닙니다.")
    if (manifest.get("suite"), manifest.get("split"), manifest.get("reps"), manifest.get("cases_run")) != ("agent", "dev", 3, 5):
        raise ValueError("실행 manifest의 문항 범위가 요청과 다릅니다.")
    if manifest.get("dataset", {}).get("sha256") != request.get("dataset_sha256"):
        raise ValueError("실행한 문항 파일의 해시가 요청과 다릅니다.")
    rows, errors, traces = (_rows(out / name) for name in RAW_FILES[3:])
    expected = {(cid, rep) for cid in CUSTOMER_CASE_IDS for rep in (1, 2, 3)}
    attempts = Counter(_keys(rows) + _keys(errors))
    if set(attempts) != expected or any(count != 1 for count in attempts.values()):
        raise ValueError("문항·반복의 누락 또는 중복이 있습니다.")
    if Counter(_keys(traces)) != Counter(_keys(rows)):
        raise ValueError("채점된 시도와 상세 기록의 문항·반복이 일치하지 않습니다.")
    if any("passed" not in row or (row["passed"] is not None and type(row["passed"]) is not bool) for row in rows):
        raise ValueError("결과의 passed는 true, false, null 중 하나여야 합니다.")
    scored = [row for row in rows if row["passed"] is not None]
    passed = sum(row["passed"] is True for row in scored)
    counts = {"cases": 5, "reps": 3, "rows_scored": len(scored), "rows_skipped": len(rows) - len(scored), "rows_errored": len(errors)}
    if any(summary.get(key) != value for key, value in counts.items()):
        raise ValueError("요약의 채점·건너뜀·오류 건수가 원본과 다릅니다.")
    # agent_runner.summarize의 점추정과 동일하게 채점된 행을 분모로 쓴다.
    summary_rate = round(passed / len(scored), 4) if scored else None
    if summary.get("pass", {}).get("mean") != summary_rate:
        raise ValueError("요약 통과율이 원본 결과의 재집계와 다릅니다.")
    return {
        "planned": 15,
        "scored": len(scored),
        "passed": passed,
        "failed": len(scored) - passed,
        "skipped": len(rows) - len(scored),
        "errors": len(errors),
        "pass_rate": passed / len(scored) if scored else None,
        "complete": len(scored) == 15 and not errors,
    }


def seal_run(out: Path) -> dict[str, Any]:
    report = inspect_run(out)
    evidence = {"report": report, "files": {name: sha256(out / name) for name in RAW_FILES}}
    with (out / "evidence.json").open("x", encoding="utf-8") as handle:
        handle.write(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")
    return report


def verify_run(out: Path, *, root: Path | None = None) -> dict[str, Any]:
    if not (out / "evidence.json").is_file():
        raise ValueError("evidence.json이 없습니다. 저장을 마친 실행 폴더인지 확인하세요.")
    evidence = _json(out / "evidence.json")
    for name in RAW_FILES:
        if not (out / name).is_file() or evidence.get("files", {}).get(name) != sha256(out / name):
            raise ValueError(f"저장 당시와 원본 파일 해시가 다릅니다: {name}")
    report = inspect_run(out)
    if evidence.get("report") != report:
        raise ValueError("증빙 요약과 원본의 재집계가 다릅니다.")
    if root is not None and _json(out / "request.json").get("source_sha256") != source_snapshot(root):
        raise ValueError("현재 코드·정책·프롬프트·문항이 실행 당시와 다릅니다. 해당 실행의 소스로 확인하세요.")
    return report
