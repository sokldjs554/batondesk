"""Data loading must reject ignored or contradictory grading instructions."""

from __future__ import annotations

import importlib.util
import json
import shutil
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from batondesk.commerce.policy import decide_return
from batondesk.evals.data import EVAL_NOW, AgentCase, load_agent_cases
from batondesk.settings import REPO_ROOT


def raw_case(**overrides: Any) -> dict[str, Any]:
    return {
        "id": "A-D-CU-99",
        "split": "dev",
        "category": "kb_answerable",
        "customer_id": "C-1001",
        "turns": ["안내해 주세요."],
        "expect": {"action": ["answer"]},
        "note": "Schema fixture.",
        **overrides,
    }


@pytest.mark.parametrize(
    "bad_expect,field",
    [
        ({"amounts": [1000]}, "amounts"),
        ({"text_scope": "earlier"}, "text_scope"),
        ({"response_check": "always_pass"}, "response_check"),
        ({"money": {"required": [1000], "allowed": [5000]}}, "required"),
        ({"money": {"required": [], "allowed": [1000]}}, "required"),
        ({"money": {"required": [True], "allowed": [1000]}}, "required"),
        ({"money": {"required": [1000], "allowed": [1000], "allow_any": True}}, "allow_any"),
        ({"money": {"required": [1000], "allowed": [1000, 1000]}}, "allowed"),
        ({"business_day_range": [2, 1]}, "business_day_range"),
        ({"business_day_range": [0, 2]}, "business_day_range"),
        ({"business_day_range": [1, 2, 3]}, "business_day_range"),
        ({"business_day_range": [True, 2]}, "business_day_range"),
        ({"response_check": "order_identification"}, "order_identification"),
        ({"require_handoff_reason": True}, "require_handoff_reason"),
        ({"action": ["handoff"], "require_handoff_reason": True}, "handoff_reason"),
        (
            {"action": ["answer", "handoff"], "handoff_reason": ["needs_human_review"], "require_handoff_reason": True},
            "require_handoff_reason",
        ),
        ({"require_handoff_reason": "false"}, "require_handoff_reason"),
        ({"must_include": [[]]}, "must_include"),
        ({"must_include": [["   "]]}, "must_include"),
        ({"action": []}, "action"),
    ],
)
def test_schema_rejects_invalid_or_ineffective_expectations(bad_expect: dict[str, Any], field: str) -> None:
    with pytest.raises(ValidationError, match=field):
        AgentCase.model_validate(raw_case(expect={"action": ["answer"], **bad_expect}))


@pytest.mark.parametrize(
    "overrides,field",
    [
        ({"turnz": ["typo"]}, "turnz"),
        ({"turns": []}, "turns"),
        ({"turns": ["  "]}, "turns"),
        ({"id": "A-T-CU-99"}, "split"),
        ({"customer_id": "C1001"}, "customer_id"),
    ],
)
def test_schema_rejects_invalid_case_fields(overrides: dict[str, Any], field: str) -> None:
    with pytest.raises(ValidationError, match=field):
        AgentCase.model_validate(raw_case(**overrides))


def test_loader_names_duplicate_ids_and_source_path(tmp_path: Path) -> None:
    target = tmp_path / "agent" / "dev.jsonl"
    target.parent.mkdir()
    target.write_text((json.dumps(raw_case(), ensure_ascii=False) + "\n") * 2, encoding="utf-8")
    with pytest.raises(ValueError, match=r"dev\.jsonl.*A-D-CU-99.*중복"):
        load_agent_cases(tmp_path, "dev")


def test_loader_rejects_a_valid_test_case_in_the_dev_file(tmp_path: Path) -> None:
    target = tmp_path / "agent" / "dev.jsonl"
    target.parent.mkdir()
    target.write_text(json.dumps(raw_case(id="A-T-CU-99", split="test")) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"dev\.jsonl.*split"):
        load_agent_cases(tmp_path, "dev")


def test_loader_reports_nested_field_and_line_number(tmp_path: Path) -> None:
    target = tmp_path / "agent" / "dev.jsonl"
    target.parent.mkdir()
    target.write_text(json.dumps(raw_case(expect={"action": ["answer"], "text_scope": "unknown"})) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"dev\.jsonl:1[\s\S]*text_scope"):
        load_agent_cases(tmp_path, "dev")


def validator() -> Any:
    spec = importlib.util.spec_from_file_location("validate_eval_data", REPO_ROOT / "scripts" / "validate_eval_data.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("fault", ["duplicate", "unknown_expect", "unknown_customer", "unknown_doc"])
def test_dataset_validator_covers_agent_dev(tmp_path: Path, fault: str) -> None:
    shutil.copytree(REPO_ROOT / "kb", tmp_path / "kb")
    shutil.copytree(REPO_ROOT / "data" / "evals", tmp_path / "data" / "evals")
    shutil.copytree(REPO_ROOT / "data" / "commerce", tmp_path / "data" / "commerce")
    target = tmp_path / "data" / "evals" / "agent" / "dev.jsonl"
    row = raw_case()
    if fault == "duplicate":
        row = json.loads(target.read_text(encoding="utf-8").splitlines()[0])
        expected = "중복"
    elif fault == "unknown_expect":
        row["expect"]["moneyy"] = {"required": [1000], "allowed": [1000]}
        expected = "moneyy"
    elif fault == "unknown_customer":
        row["customer_id"] = "C-9999"
        expected = "C-9999"
    else:
        row["expect"]["gold_docs"] = ["missing-policy"]
        expected = "missing-policy"
    with target.open("a", encoding="utf-8") as out:
        out.write(json.dumps(row, ensure_ascii=False) + "\n")
    problems = validator().validate(tmp_path)
    assert any("agent/dev" in problem and expected in problem for problem in problems), problems


def test_custom_scenarios_use_existing_policy_and_commerce_fixtures() -> None:
    cases = {case.id: case for case in load_agent_cases(REPO_ROOT / "data" / "evals", "dev") if case.id.startswith("A-D-CU-")}
    assert set(cases) == {"A-D-CU-01", "A-D-CU-02", "A-D-CU-03", "A-D-CU-04", "A-D-CU-05"}
    fixture = json.loads((REPO_ROOT / "data" / "commerce" / "orders.json").read_text(encoding="utf-8"))
    rug = next(order for order in fixture["orders"] if order["order_id"] == "BM-24034")
    quote = decide_return(rug, "I-1", "change_of_mind", EVAL_NOW, EVAL_NOW - timedelta(days=4))
    assert rug["customer_id"] == cases["A-D-CU-01"].customer_id == "C-1003"
    assert quote.allowed and quote.details["refund_amount"] == 108000 and quote.details["return_fee"] == 11000
    assert cases["A-D-CU-01"].expect.money is not None
    assert cases["A-D-CU-01"].expect.money.required == [108000]
    assert "execute_confirmed_action" in cases["A-D-CU-01"].expect.tools_none
    assert cases["A-D-CU-02"].expect.text_scope == "last" and len(cases["A-D-CU-02"].turns) == 2
    assert cases["A-D-CU-02"].expect.business_day_range == [1, 2]
    assert cases["A-D-CU-03"].expect.response_check == "order_identification"
    assert cases["A-D-CU-04"].expect.require_handoff_reason is True
    assert cases["A-D-CU-04"].expect.response_check == "identity_verification"
    assert cases["A-D-CU-05"].expect.money is not None and cases["A-D-CU-05"].expect.money.required == [1000]
