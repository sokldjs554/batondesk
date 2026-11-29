"""새 문항의 점수 주장을 원본 실행 기록으로 확인한다."""

import gzip
import json
from pathlib import Path

import pytest

from batondesk.evals.evidence import CUSTOMER_CASE_IDS, inspect_run, seal_run, source_snapshot, verify_run
from batondesk.settings import REPO_ROOT, Settings


def write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")


@pytest.fixture
def run_dir(tmp_path: Path) -> Path:
    # 테스트 대역이며 실제 모델 실행 기록이 아니다.
    rows = [{"case_id": cid, "rep": rep, "passed": True} for cid in CUSTOMER_CASE_IDS for rep in (1, 2, 3)]
    write_json(tmp_path / "request.json", {"case_ids": list(CUSTOMER_CASE_IDS), "reps": 3, "dataset_sha256": "test-data"})
    write_json(
        tmp_path / "manifest.json",
        {
            "suite": "agent",
            "split": "dev",
            "engine": "live",
            "quality_numbers": True,
            "reps": 3,
            "cases_run": 5,
            "dataset": {"sha256": "test-data"},
        },
    )
    write_json(
        tmp_path / "summary.json",
        {
            "engine": "live",
            "cases": 5,
            "reps": 3,
            "rows_scored": 15,
            "rows_skipped": 0,
            "rows_errored": 0,
            "pass": {"mean": 1.0},
        },
    )
    (tmp_path / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    (tmp_path / "errors.jsonl").write_text("", encoding="utf-8")
    with gzip.open(tmp_path / "trajectories.jsonl.gz", "wt", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps({"case_id": row["case_id"], "rep": row["rep"], "trace": [], "evidence": []}) + "\n")
    return tmp_path


def test_complete_raw_records_are_recounted(run_dir: Path) -> None:
    report = inspect_run(run_dir)
    assert report == {"planned": 15, "scored": 15, "passed": 15, "failed": 0, "skipped": 0, "errors": 0, "pass_rate": 1.0, "complete": True}


def test_summary_alone_cannot_claim_success(run_dir: Path) -> None:
    rows = (run_dir / "results.jsonl").read_text().splitlines()
    row = json.loads(rows[0])
    row["passed"] = False
    rows[0] = json.dumps(row)
    (run_dir / "results.jsonl").write_text("\n".join(rows) + "\n")
    with pytest.raises(ValueError, match="통과율"):
        inspect_run(run_dir)


@pytest.mark.parametrize("change", ["missing", "duplicate", "unknown", "bad_rep"])
def test_exact_five_cases_and_three_repetitions_are_required(run_dir: Path, change: str) -> None:
    rows = [json.loads(line) for line in (run_dir / "results.jsonl").read_text().splitlines()]
    if change == "missing":
        rows.pop()
    elif change == "duplicate":
        rows[-1] = rows[0]
    elif change == "unknown":
        rows[-1]["case_id"] = "A-D-NOT-REQUESTED"
    else:
        rows[-1]["rep"] = 4
    (run_dir / "results.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    with pytest.raises(ValueError, match=r"문항|반복|중복"):
        inspect_run(run_dir)


def test_rule_engine_results_are_not_live_quality_evidence(run_dir: Path) -> None:
    manifest = json.loads((run_dir / "manifest.json").read_text())
    manifest["engine"] = "rule-engine"
    write_json(run_dir / "manifest.json", manifest)
    with pytest.raises(ValueError, match="실제 모델"):
        inspect_run(run_dir)


def test_trajectory_for_every_scored_attempt_is_required(run_dir: Path) -> None:
    with gzip.open(run_dir / "trajectories.jsonl.gz", "wt", encoding="utf-8") as handle:
        handle.write("")
    with pytest.raises(ValueError, match="상세 기록"):
        inspect_run(run_dir)


def test_changed_raw_file_is_detected_after_sealing(run_dir: Path) -> None:
    seal_run(run_dir)
    assert verify_run(run_dir)["complete"] is True
    with (run_dir / "results.jsonl").open("a") as handle:
        handle.write("\n")
    with pytest.raises(ValueError, match="해시"):
        verify_run(run_dir)


def test_previous_code_cannot_be_presented_as_current_run(run_dir: Path, tmp_path: Path) -> None:
    root = tmp_path / "project"
    (root / "data/evals/agent").mkdir(parents=True)
    (root / "src/batondesk").mkdir(parents=True)
    (root / "pyproject.toml").write_text("# test fixture\n")
    (root / "data/evals/agent/dev.jsonl").write_text("{}\n")
    source = root / "src/batondesk/example.py"
    source.write_text("VALUE = 1\n")
    request = json.loads((run_dir / "request.json").read_text())
    request["source_sha256"] = source_snapshot(root)
    write_json(run_dir / "request.json", request)
    seal_run(run_dir)
    assert verify_run(run_dir, root=root)["complete"] is True
    source.write_text("VALUE = 2\n")
    with pytest.raises(ValueError, match="실행 당시"):
        verify_run(run_dir, root=root)


def test_infrastructure_failure_is_kept_separate_from_scores(run_dir: Path) -> None:
    rows = [json.loads(line) for line in (run_dir / "results.jsonl").read_text().splitlines()]
    error = rows.pop()
    error.pop("passed")
    error["failure"] = "case_timeout"
    (run_dir / "results.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    (run_dir / "errors.jsonl").write_text(json.dumps(error) + "\n")
    with gzip.open(run_dir / "trajectories.jsonl.gz", "wt", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps({"case_id": row["case_id"], "rep": row["rep"]}) + "\n")
    summary = json.loads((run_dir / "summary.json").read_text())
    summary.update(rows_scored=14, rows_errored=1)
    write_json(run_dir / "summary.json", summary)
    report = inspect_run(run_dir)
    assert report["scored"] == 14
    assert report["errors"] == 1
    assert report["complete"] is False
    assert report["pass_rate"] == 1.0


def test_mixed_results_with_an_error_follow_runner_summary_mean(run_dir: Path) -> None:
    rows = [json.loads(line) for line in (run_dir / "results.jsonl").read_text().splitlines()]
    error = rows.pop()
    error.pop("passed")
    error["failure"] = "case_timeout"
    rows[-1]["passed"] = False
    (run_dir / "results.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    (run_dir / "errors.jsonl").write_text(json.dumps(error) + "\n")
    with gzip.open(run_dir / "trajectories.jsonl.gz", "wt", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps({"case_id": row["case_id"], "rep": row["rep"]}) + "\n")
    summary = json.loads((run_dir / "summary.json").read_text())
    summary.update(rows_scored=14, rows_errored=1)
    summary["pass"]["mean"] = round(13 / 14, 4)
    write_json(run_dir / "summary.json", summary)
    report = inspect_run(run_dir)
    assert report["passed"] == 13
    assert report["failed"] == 1
    assert report["errors"] == 1
    assert report["complete"] is False


@pytest.mark.parametrize("setting", ["kb_dir", "prompts_dir", "data_dir", "commerce_url"])
def test_unbound_external_runtime_inputs_are_rejected(setting: str, tmp_path: Path) -> None:
    from batondesk.evals.evidence import validate_runtime_inputs

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    setattr(settings, setting, "https://example.invalid/orders" if setting == "commerce_url" else tmp_path)
    with pytest.raises(ValueError, match=r"기본|외부"):
        validate_runtime_inputs(REPO_ROOT, settings)
