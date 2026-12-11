"""평가 명령(`python -m batondesk.evals …`)을 규칙 엔진으로 끝까지 돌려 본다. 모델은 부르지 않는다.

규칙 엔진의 수치는 품질 값이 아니다. 여기서 보는 것은 명령이 결과 파일을 쓰고, 게이트·비교·재채점·색인이
그 파일을 읽어 맞는 종료 코드를 내는지다.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from batondesk.evals import __main__ as cli
from batondesk.settings import REPO_ROOT

GATE = str(REPO_ROOT / "eval_results" / "gate.json")


def run(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["batondesk.evals", *argv])
    return cli.main()


@pytest.fixture(scope="module")
def agent_run(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("agent") / "run"
    with pytest.MonkeyPatch.context() as patch:
        assert run(patch, "agent", "--split", "dev", "--engine", "rule", "--limit", "4", "--label", "t", "--out", str(out)) == 0
    return out


def test_agent_run_writes_the_files_later_commands_read(agent_run: Path) -> None:
    manifest = json.loads((agent_run / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["suite"] == "agent" and manifest["split"] == "dev" and manifest["cases_run"] == 4
    assert manifest["engine"] == "rule-engine" and manifest["quality_numbers"] is False, "규칙 엔진 결과는 품질 수치로 표시하지 않는다"
    rows = [json.loads(line) for line in (agent_run / "results.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 4 and all({"case_id", "passed", "grades", "transcript", "tools"} <= set(row) for row in rows)
    summary = json.loads((agent_run / "summary.json").read_text(encoding="utf-8"))
    assert summary["pass"]["rows"] == 4
    assert (agent_run / "trajectories.jsonl.gz").exists()


def test_agent_case_filter_runs_only_the_named_case(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert run(monkeypatch, "agent", "--split", "dev", "--engine", "rule", "--case", "A-D-KB-01", "--out", str(tmp_path / "one")) == 0
    rows = (tmp_path / "one" / "results.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(row)["case_id"] for row in rows] == ["A-D-KB-01"]


def test_gate_fails_a_run_below_the_bar_and_names_the_metric(
    agent_run: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    summary = json.loads((agent_run / "summary.json").read_text(encoding="utf-8"))
    minimum = json.loads(Path(GATE).read_text(encoding="utf-8"))["agent"]["dev"]["min_pass_rate"]
    assert summary["pass"]["mean"] < minimum, "규칙 엔진 네 문항은 기준에 못 미친다(넘으면 이 시험의 전제가 바뀐 것)"
    assert run(monkeypatch, "gate", str(agent_run), "--gate", GATE) == 1
    captured = capsys.readouterr()
    assert "게이트 실패(에이전트)" in captured.err and "통과율" in captured.err
    lenient = agent_run.parent / "lenient.json"
    lenient.write_text(json.dumps({"agent": {"dev": {"min_pass_rate": 0.0, "max_errored_rows": 0}}}), encoding="utf-8")
    assert run(monkeypatch, "gate", str(agent_run), "--gate", str(lenient)) == 0
    assert "에이전트 평가 게이트 통과" in capsys.readouterr().out


def test_failures_compare_and_regrade_read_a_stored_run(
    agent_run: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(monkeypatch, "failures", str(agent_run), "--all-reps") == 0
    assert "실패 문항" in capsys.readouterr().out
    out = agent_run.parent / "compare.json"
    assert run(monkeypatch, "compare", str(agent_run), str(agent_run), "--out", str(out)) == 0
    same = json.loads(out.read_text(encoding="utf-8"))
    assert same["improved"] == [] and same["regressed"] == [], "같은 실행끼리는 달라진 문항이 없다"
    capsys.readouterr()
    assert run(monkeypatch, "regrade", str(agent_run)) == 0
    text = capsys.readouterr().out
    assert "당시 채점" in text and "→ 통과" not in text and "→ 실패" not in text, "문항을 고치지 않았으면 재채점이 같다"


def test_judge_runs_and_their_gates(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    grounding, rules, resolution = tmp_path / "g", tmp_path / "g-rules", tmp_path / "r"
    assert run(monkeypatch, "grounding", "--split", "dev", "--engine", "rule", "--out", str(grounding)) == 0
    assert run(monkeypatch, "grounding", "--split", "dev", "--engine", "rule", "--rules-only", "--out", str(rules)) == 0
    assert run(monkeypatch, "resolution", "--split", "dev", "--engine", "rule", "--out", str(resolution)) == 0
    for folder, suite in ((grounding, "grounding"), (rules, "grounding"), (resolution, "resolution")):
        assert json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["suite"] == suite
        assert (folder / "results.jsonl").read_text(encoding="utf-8").strip()
    capsys.readouterr()
    # 규칙 엔진은 판정기 기준에 못 미친다. 게이트가 실패로 답하고 무엇이 모자란지 말해야 한다.
    assert run(monkeypatch, "gate", str(grounding), "--gate", GATE) == 1
    assert "게이트 실패(근거 판정)" in capsys.readouterr().err
    assert run(monkeypatch, "gate", str(resolution), "--gate", GATE) == 1
    assert "게이트 실패(해결 판정)" in capsys.readouterr().err


def test_retrieval_gate_and_baselines(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "retrieval.json"
    assert run(monkeypatch, "retrieval", "--split", "dev", "--gate", GATE, "--out", str(out)) == 0
    assert "검색 품질 게이트 통과" in capsys.readouterr().out
    assert "hybrid" in json.loads(out.read_text(encoding="utf-8"))["modes"]
    strict = tmp_path / "strict.json"
    strict.write_text(json.dumps({"retrieval": {"dev": {"chunk_hit@5": 1.01}}}), encoding="utf-8")
    assert run(monkeypatch, "retrieval", "--split", "dev", "--gate", str(strict)) == 1
    assert "검색 품질 게이트 실패" in capsys.readouterr().err
    assert run(monkeypatch, "baselines", "--split", "dev", "--out", str(tmp_path / "base.json")) == 0
    capsys.readouterr()
    assert run(monkeypatch, "baselines", "--split", "dev", "--max-pass", "0") == 1
    assert "너무 느슨" in capsys.readouterr().err


def test_index_leaves_out_rule_engine_runs(agent_run: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    out = tmp_path / "index.json"
    assert run(monkeypatch, "index", "--runs", str(agent_run.parent), "--out", str(out)) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["available"] is False


def test_check_frozen_and_human_agreement(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(monkeypatch, "check-frozen") == 0
    capsys.readouterr()
    labels = REPO_ROOT / "data" / "human_review" / "labels" / "R3-2026-12-10.json"
    out = tmp_path / "human.json"
    assert run(monkeypatch, "human", str(labels), "--out", str(out)) == 0
    assert out.exists() and "일치" in capsys.readouterr().out


def test_locked_split_is_refused_once_measured(tmp_path: Path) -> None:
    record = tmp_path / "measured.json"
    assert cli.holdout_refusal("holdout2", "live", record) is None, "잰 기록이 없으면 막지 않는다"
    record.write_text("{}", encoding="utf-8")
    assert "다시 재지 않습니다" in (cli.holdout_refusal("holdout2", "live", record) or "")
    assert cli.holdout_refusal("holdout2", "rule", record) is None, "규칙 엔진은 정보를 얻지 못하므로 허용한다"
    assert cli.holdout_refusal("dev", "live", record) is None


def test_simulate_with_the_rule_engine_ends_instead_of_sending_an_empty_message(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """규칙 엔진은 고객 말을 만들지 않는다. 첫 말만 보내고 끝나야 한다(빈 메시지를 보내 죽던 것을 고침)."""
    out = tmp_path / "sim"
    assert run(monkeypatch, "simulate", "--engine", "rule", "--out", str(out)) == 0
    rows = [json.loads(line) for line in (out / "results.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows and all(row["customer_turns"] == 1 for row in rows)
