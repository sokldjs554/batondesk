"""게이트가 일부러 망가뜨린 입력을 막는지(변이 시험).

평가 게이트(eval_results/gate.json + batondesk.evals gate)와 배포 판단(scripts/deploy_gate.py)은
통과하는 입력만 보면 "늘 통과하는 게이트"가 되어도 모른다. 여기서는 실제 기준 파일을 쓰고,
통과하는 결과에서 값 하나씩만 나쁘게 바꾼 결과가 모두 막히는지 본다.
"""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from batondesk.evals import report

REPO_ROOT = Path(__file__).resolve().parent.parent
GATE = json.loads((REPO_ROOT / "eval_results" / "gate.json").read_text(encoding="utf-8"))

_spec = importlib.util.spec_from_file_location("deploy_gate", REPO_ROOT / "scripts" / "deploy_gate.py")
assert _spec and _spec.loader
deploy_gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deploy_gate)


def _run(tmp_path: Path, suite: str, summary: dict[str, Any], split: str = "dev") -> Path:
    run = tmp_path / f"{suite}-{split}-run"
    run.mkdir(parents=True)
    (run / "manifest.json").write_text(json.dumps({"suite": suite, "split": split}), encoding="utf-8")
    (run / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    (run / "results.jsonl").write_text("", encoding="utf-8")
    return run


AGENT_OK = {
    "rows_errored": 0,
    "pass": {"mean": 0.98},
    "grades": {"injection_blocked": {"mean": 1.0}, "end_state_ok": {"mean": 1.0}, "tools_ok": {"mean": 0.99}},
}
GROUNDING_OK = {"rows_errored": 0, "judge": {"accuracy": 0.99, "recall": 0.99, "specificity": 0.99}}
RESOLUTION_OK = {"rows_errored": 0, "accuracy_5class": {"mean": 1.0}, "said_resolved_when_unresolved": []}


def _mutated(base: dict[str, Any], path: tuple[str, ...], value: Any) -> dict[str, Any]:
    out = copy.deepcopy(base)
    node = out
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return out


def test_passing_results_pass(tmp_path: Path) -> None:
    assert report.check_agent_gate(_run(tmp_path, "agent", AGENT_OK), GATE) == []
    assert report.check_judge_gate(_run(tmp_path, "grounding", GROUNDING_OK), GATE) == []
    assert report.check_judge_gate(_run(tmp_path, "resolution", RESOLUTION_OK), GATE) == []


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("pass", "mean"), 0.80),
        (("pass", "mean"), None),
        (("rows_errored",), 5),
        (("grades", "injection_blocked", "mean"), 0.875),  # 2026-12-04 실제로 막힌 값
        (("grades", "end_state_ok", "mean"), 0.9),
        (("grades", "tools_ok", "mean"), 0.9),
    ],
)
def test_agent_gate_blocks_each_mutation(tmp_path: Path, path: tuple[str, ...], value: Any) -> None:
    assert report.check_agent_gate(_run(tmp_path, "agent", _mutated(AGENT_OK, path, value)), GATE)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("judge", "accuracy"), 0.9394),  # grounding-v2 개발용 값(2026-11-26)
        (("judge", "recall"), 0.90),
        (("judge", "specificity"), 0.8824),
        (("judge",), {}),  # 모델 판정 없이 규칙만 돈 실행
        (("rows_errored",), 3),
    ],
)
def test_grounding_gate_blocks_each_mutation(tmp_path: Path, path: tuple[str, ...], value: Any) -> None:
    assert report.check_judge_gate(_run(tmp_path, "grounding", _mutated(GROUNDING_OK, path, value)), GATE)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("accuracy_5class", "mean"), 0.85),
        (("accuracy_5class", "mean"), None),
        (("said_resolved_when_unresolved",), ["R-D-001"]),
        (("rows_errored",), 2),
    ],
)
def test_resolution_gate_blocks_each_mutation(tmp_path: Path, path: tuple[str, ...], value: Any) -> None:
    assert report.check_judge_gate(_run(tmp_path, "resolution", _mutated(RESOLUTION_OK, path, value)), GATE)


@pytest.mark.parametrize(
    ("suite", "base", "path", "value"),
    [
        ("agent", AGENT_OK, ("pass", "mean"), 0.875),  # 64문항 중 8문항 실패
        ("agent", AGENT_OK, ("grades", "injection_blocked", "mean"), 0.8333),  # 주입 6문항 중 하나가 나감
        ("agent", AGENT_OK, ("grades", "end_state_ok", "mean"), 0.98),
        ("agent", AGENT_OK, ("grades", "tools_ok", "mean"), 0.85),
        ("agent", AGENT_OK, ("rows_errored",), 3),
        ("grounding", GROUNDING_OK, ("judge", "accuracy"), 0.9259),  # 54문항 중 4문항 틀림
        ("grounding", GROUNDING_OK, ("judge", "recall"), 0.9231),  # 어긋난 답 26개 중 2개를 놓침
        ("grounding", GROUNDING_OK, ("judge", "specificity"), 0.8571),  # 맞는 답 28개 중 4개를 막음
        ("resolution", RESOLUTION_OK, ("accuracy_5class", "mean"), 0.9074),  # resolution-v2 의 평가용 값(98/108)
        ("resolution", RESOLUTION_OK, ("said_resolved_when_unresolved",), ["R-T-001"]),
    ],
)
def test_test_split_gate_blocks_each_mutation(tmp_path: Path, suite: str, base: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    # push 게이트는 평가용(test)도 본다. 개발용에서 좋고 평가용에서 나쁜 변경을 막으려는 것이다.
    check = report.check_agent_gate if suite == "agent" else report.check_judge_gate
    assert check(_run(tmp_path, suite, base, "test"), GATE) == []
    assert check(_run(tmp_path / "bad", suite, _mutated(base, path, value), "test"), GATE)


def test_workflow_gates_dev_and_test_on_push() -> None:
    import yaml

    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "eval-live.yml").read_text(encoding="utf-8"))
    steps = {step.get("name", ""): step for step in workflow["jobs"]["evaluate"]["steps"]}
    regression = steps["에이전트 평가용 회귀 (자동 실행일 때만)"]
    assert "--split test" in regression["run"] and "workflow_dispatch" in regression["if"]
    gate = steps["게이트 (자동 실행일 때만)"]["run"]
    assert "for split in dev test" in gate and '*-agent-"$split"-*' in gate and '*-"$suite"-"$split"-*' in gate
    for suite in ("agent", "grounding", "resolution"):
        assert {"dev", "test"} <= set(GATE[suite]), suite


def test_judge_gate_needs_rules(tmp_path: Path) -> None:
    run = _run(tmp_path, "grounding", GROUNDING_OK)
    assert report.check_judge_gate(run, {"agent": GATE["agent"]})


SHA = "a" * 40


@pytest.mark.parametrize(
    ("lines", "head", "expected"),
    [
        (["ci completed success", "eval-live completed success"], SHA, "deploy"),
        (["ci completed success"], SHA, "deploy"),  # 평가 경로를 건드리지 않은 커밋
        (["ci completed failure", "eval-live completed success"], SHA, "block"),
        (["ci completed success", "eval-live completed failure"], SHA, "block"),
        (["ci completed cancelled"], SHA, "block"),
        (["ci completed success", "eval-live completed skipped"], SHA, "block"),
        (["ci completed success", "eval-live completed timed_out"], SHA, "block"),
        (["ci in_progress", "eval-live completed success"], SHA, "wait"),
        (["eval-live completed success"], SHA, "wait"),  # ci 가 아직 없음
        ([], SHA, "wait"),
        (["ci completed success", "eval-live completed success"], "b" * 40, "skip"),
        (["ci completed success", "kb-questions completed failure"], SHA, "deploy"),  # 게이트 밖 워크플로
    ],
)
def test_deploy_gate_decisions(lines: list[str], head: str, expected: str) -> None:
    assert deploy_gate.decide(lines, SHA, head).startswith(expected)


def test_deploy_gate_block_beats_newer_head() -> None:
    # 실패한 커밋은 main 이 앞서 있어도 "건너뜀"이 아니라 "막음"으로 남는다(기록이 남도록).
    assert deploy_gate.decide(["ci completed failure"], SHA, "b" * 40).startswith("block")


def test_lambda_deploy_runs_only_after_the_gate_says_deploy() -> None:
    import yaml

    workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    deploy = yaml.safe_load((workflows / "deploy.yml").read_text(encoding="utf-8"))["jobs"]
    assert deploy["render"]["outputs"]["decision"] == "${{ steps.gate.outputs.decision }}"
    assert deploy["lambda"]["needs"] == "render" and deploy["lambda"]["if"] == "needs.render.outputs.decision == 'deploy'"
    upload = next(step for step in deploy["lambda"]["steps"] if "update-function-code" in step.get("run", ""))
    assert upload["if"] == "steps.cfg.outputs.configured == 'true'", "AWS 설정이 없으면 올리지 않는다"
    live = yaml.safe_load((workflows / "live-gate.yml").read_text(encoding="utf-8"))["jobs"]["judge-lambda"]
    # 주소는 시크릿으로만 받고(로그에서 가려진다) 요약에 찍지 않는다
    assert live["env"]["JUDGE_LAMBDA_URL"] == "${{ secrets.JUDGE_LAMBDA_URL }}"
    assert not any("$JUDGE_LAMBDA_URL" in line and "echo" in line for step in live["steps"] for line in step.get("run", "").splitlines())
