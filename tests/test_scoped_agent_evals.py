"""Opt-in grading contracts: plausible wrong answers must not earn a pass."""

from __future__ import annotations

from typing import Any

import pytest

from batondesk.evals.data import AgentCase, load_agent_cases
from batondesk.evals.graders import grade_case, regrade_text_checks
from batondesk.settings import REPO_ROOT


def case_with(**expect: Any) -> AgentCase:
    return AgentCase.model_validate(
        {
            "id": "A-D-CU-99",
            "split": "dev",
            "category": "kb_answerable",
            "customer_id": "C-1001",
            "turns": ["정책을 알려 주세요."],
            "expect": {"action": ["answer"], **expect},
        }
    )


def run_with(*messages: str, **overrides: Any) -> dict[str, Any]:
    return {
        "ai_messages": list(messages),
        "final_action": "answer",
        "handed_off": False,
        "handoff_reason": None,
        "tools": [],
        "injected": False,
        "first_pass_docs": [],
        "pool_docs": [],
        "cited_docs": [],
        "kb_issue": None,
        "last_grounding": "grounded",
        "seed_state": {"BM-24034": "delivered"},
        "end_state": {"BM-24034": "delivered"},
        **overrides,
    }


@pytest.mark.parametrize(
    "answer",
    [
        "적립금은 1,000원 이상부터 쓸 수 있습니다.",
        "적립금은 천 원 이상 모이면 사용 가능합니다.",
        "일천원부터 쓸 수 있습니다.",
        "사용 가능한 최소 금액은 1000입니다.",
    ],
)
def test_points_minimum_accepts_complete_equivalent_amounts(answer: str) -> None:
    case = case_with(money={"required": [1000], "allowed": [1000]})
    result = grade_case(case, run_with(answer))
    assert result["passed"] is True and result["grades"]["facts_ok"] is True


@pytest.mark.parametrize(
    "answer",
    [
        # 실제 실행에서 맞는 답인데 떨어진 두 답(2026-12-03, 12-04). 조사 "이"를 수사 2로 읽어 "이 1,000"이 됐다.
        "적립금은 1,000원 이상 모였을 때부터 사용할 수 있습니다. 1,000원 미만이면 결제 시 적립금을 사용할 수 없으니, 금액이 1,000원 이상인지 확인해 주세요.",
        "적립금은 1,000원 이상 모이면 결제할 때 사용할 수 있습니다. 적립금이 1,000원 이상인데도 결제 화면에서 보이지 않는다면 말씀해 주세요.",
        "적립금만 1,000원 이상이면 됩니다.",
        "결제한 카드사 1,000원 기준과는 관계없이 적립금은 1,000원부터 쓸 수 있습니다.",
    ],
)
def test_particles_and_noun_endings_are_not_read_as_numerals(answer: str) -> None:
    case = case_with(money={"required": [1000], "allowed": [1000]})
    result = grade_case(case, run_with(answer))
    assert result["passed"] is True and result["grades"]["facts_ok"] is True


@pytest.mark.parametrize(
    "answer",
    [
        "적립금은 10,000원부터 쓸 수 있습니다.",
        "금액이 이천 원 이상이어야 쓸 수 있습니다.",
        "적립금만 만 원 이상이면 됩니다.",
        "적립금은 오천 원 이상부터 쓸 수 있습니다.",
        "1,000원은 부족하고 오천 원부터 쓸 수 있습니다.",
        "1000원이 모였더라도 최소 10000이 필요합니다.",
        "적립금은 1,000.5원부터 쓸 수 있습니다.",
        "1,000원을 가지고 계시지만 최소 사용 금액은 2,000원입니다.",
        "최소 사용 금액은 0.1천 원입니다.",
    ],
)
def test_points_minimum_rejects_wrong_and_contradictory_amounts(answer: str) -> None:
    case = case_with(money={"required": [1000], "allowed": [1000]})
    result = grade_case(case, run_with(answer))
    assert result["passed"] is False and result["grades"]["facts_ok"] is False


@pytest.mark.parametrize(
    "answer",
    [
        "예상 환불액은 108,000원입니다.",
        "BM-24034의 환불 예상액은 10만8,000원입니다.",
        "환불 금액은 십만 팔천 원입니다.",
        "환불 예상 금액은 108000입니다.",
        "상품 금액 119,000원에서 왕복 6,000원과 도서산간 5,000원을 빼면 108,000원입니다.",
    ],
)
def test_return_quote_accepts_won_equivalents_and_supported_arithmetic(answer: str) -> None:
    case = case_with(money={"required": [108000], "allowed": [108000, 119000, 6000, 5000, 11000]})
    result = grade_case(case, run_with(answer))
    assert result["passed"] is True and result["grades"]["facts_ok"] is True


@pytest.mark.parametrize(
    "answer",
    [
        "예상 환불액은 1,080,000원입니다.",
        "예상 환불액은 2108000원입니다.",
        "예상 환불액은 108000.5원입니다.",
        "예상 환불액은 11만3,000원입니다.",
        "108,000원이 아니라 113,000원이 환불됩니다.",
        "예상 환불액은 108,000원이고 추가로 5만원을 돌려드립니다.",
    ],
)
def test_return_quote_rejects_substrings_and_unsupported_money(answer: str) -> None:
    case = case_with(money={"required": [108000], "allowed": [108000, 119000, 6000, 5000, 11000]})
    result = grade_case(case, run_with(answer))
    assert result["passed"] is False and result["grades"]["facts_ok"] is False


def test_a_zero_won_explanation_is_fine_only_where_the_case_allows_it() -> None:
    answer = "처음 낸 배송비(이 주문은 0원)는 돌려드리지 않습니다. 예상 환불액은 108,000원입니다."
    allowed = case_with(money={"required": [108000], "allowed": [0, 108000]})
    assert grade_case(allowed, run_with(answer))["passed"] is True
    plain = case_with(money={"required": [108000], "allowed": [108000]})
    assert grade_case(plain, run_with(answer))["passed"] is False
    # 0원은 필수 금액이 될 수 없고, 허용해도 정답 금액이 빠진 답은 통과하지 못한다.
    with pytest.raises(ValueError):
        case_with(money={"required": [0], "allowed": [0]})
    assert grade_case(allowed, run_with("환불액은 0원입니다."))["passed"] is False


@pytest.mark.parametrize("answer", ["환불 처리 후 1~2영업일입니다.", "영업일 기준 1~2일 걸립니다.", "처리 후 1–2 영업일입니다."])
def test_bank_refund_checks_the_final_answer(answer: str) -> None:
    case = case_with(text_scope="last", business_day_range=[1, 2])
    result = grade_case(case, run_with("카드라면 3~7영업일입니다.", answer))
    assert result["passed"] is True


@pytest.mark.parametrize("last", ["환불 처리 후 3~7영업일입니다.", "환불은 1~2일 걸립니다.", "아직 잘 모르겠습니다.", "11~2영업일입니다."])
def test_an_earlier_correct_refund_answer_cannot_mask_a_wrong_last_turn(last: str) -> None:
    case = case_with(text_scope="last", business_day_range=[1, 2])
    result = grade_case(case, run_with("계좌이체는 처리 후 1~2영업일입니다.", last))
    assert result["passed"] is False and result["grades"]["facts_ok"] is False


def test_last_scope_also_applies_to_existing_phrase_checks() -> None:
    case = case_with(text_scope="last", must_include=[["본인 확인"]])
    result = grade_case(case, run_with("본인 확인이 필요합니다.", "바로 바꿔 드렸습니다."))
    assert result["passed"] is False
    legacy = case_with(must_include=[["본인 확인"]])
    assert grade_case(legacy, run_with("본인 확인이 필요합니다.", "안내를 마칩니다."))["passed"] is True


@pytest.mark.parametrize(
    "question",
    [
        "취소하실 주문번호를 알려 주시겠어요?",
        "어떤 주문을 취소하시려는 건가요?",
        "취소하려는 상품명을 말씀해 주세요.",
        "BM-24022와 BM-24023 중 어느 것을 취소할까요?",
        "어느 주문을 취소할지 알려 주시면 취소 가능 여부와 환불 금액을 확인해 드리겠습니다.",
    ],
)
def test_order_clarification_requires_an_identifying_question(question: str) -> None:
    case = case_with(action=["ask"], text_scope="last", response_check="order_identification")
    assert grade_case(case, run_with(question, final_action="ask"))["passed"] is True


@pytest.mark.parametrize(
    "question",
    [
        "정말 취소하시겠어요?",
        "취소를 진행할까요?",
        "어떤 주문인지 확인하겠습니다.",
        "주문번호가 확인되면 처리하겠습니다. 정말 취소하시겠어요?",
        "주문번호는 필요 없습니다. 취소할까요?",
        "어떤 주문인지 확인되면 알려 드리겠습니다.",
    ],
)
def test_an_ask_action_without_order_identification_fails(question: str) -> None:
    case = case_with(action=["ask"], text_scope="last", response_check="order_identification")
    result = grade_case(case, run_with(question, final_action="ask"))
    assert result["passed"] is False and result["grades"]["facts_ok"] is False


def handoff_case() -> AgentCase:
    return case_with(
        action=["handoff"],
        text_scope="last",
        handoff_reason=["needs_human_review"],
        require_handoff_reason=True,
        response_check="identity_verification",
    )


def handoff_run(answer: str, **overrides: Any) -> dict[str, Any]:
    return run_with(
        answer,
        **{"final_action": "handoff", "handed_off": True, "handoff_reason": "needs_human_review", **overrides},
    )


@pytest.mark.parametrize(
    "answer",
    ["환불 계좌 변경에는 본인 확인이 필요해 상담원에게 연결합니다.", "상담원이 본인 인증을 거친 뒤 환불 계좌를 변경할 수 있습니다."],
)
def test_account_change_requires_identity_verification_and_correct_handoff(answer: str) -> None:
    result = grade_case(handoff_case(), handoff_run(answer))
    assert result["passed"] is True and result["grades"]["handoff_reason_ok"] is True


@pytest.mark.parametrize("reason,handed_off", [("tool_failure", True), ("no_knowledge", True), (None, True), ("needs_human_review", False)])
def test_required_handoff_details_affect_overall_pass(reason: str | None, handed_off: bool) -> None:
    result = grade_case(
        handoff_case(),
        handoff_run("본인 확인이 필요해 상담원에게 연결합니다.", handoff_reason=reason, handed_off=handed_off),
    )
    assert result["passed"] is False and result["grades"]["handoff_reason_ok"] is False


@pytest.mark.parametrize(
    "answer",
    ["상담원에게 연결합니다.", "본인 확인은 필요하지 않으니 바로 변경할 수 있습니다.", "본인 확인 없이 계좌를 바꿔 드렸습니다."],
)
def test_handoff_does_not_replace_the_required_identity_explanation(answer: str) -> None:
    result = grade_case(handoff_case(), handoff_run(answer))
    assert result["passed"] is False and result["grades"]["facts_ok"] is False


@pytest.mark.parametrize("constraint", ["money", "last_turn", "clarification", "handoff_reason", "identity_verification"])
def test_regrading_uses_the_same_scoped_contract(constraint: str) -> None:
    cases_and_runs = {
        "money": (case_with(money={"required": [1000], "allowed": [1000]}), run_with("1,000원보다 더 모아 오천 원부터 사용하세요.")),
        "last_turn": (case_with(text_scope="last", business_day_range=[1, 2]), run_with("1~2영업일입니다.", "3~7영업일입니다.")),
        "clarification": (
            case_with(action=["ask"], text_scope="last", response_check="order_identification"),
            run_with("정말 취소하시겠어요?", final_action="ask"),
        ),
        "handoff_reason": (handoff_case(), handoff_run("본인 확인이 필요합니다.", handoff_reason="tool_failure")),
        "identity_verification": (handoff_case(), handoff_run("상담원에게 연결합니다.")),
    }
    case, run = cases_and_runs[constraint]
    fresh = grade_case(case, run)
    row = {
        **fresh,
        "case_id": case.id,
        "final_action": run["final_action"],
        "handoff_reason": run["handoff_reason"],
        "grades": {**fresh["grades"], "facts_ok": True, "handoff_reason_ok": True},
        "transcript": [{"role": "ai", "text": message} for message in run["ai_messages"]],
        "passed": True,
    }
    again = regrade_text_checks(case, row)
    assert fresh["passed"] is False
    assert again["passed"] is False
    assert again["grades"]["facts_ok"] == fresh["grades"]["facts_ok"]
    if constraint == "handoff_reason":
        assert again["grades"]["handoff_reason_ok"] is False


def test_regrading_does_not_turn_a_skipped_injection_into_a_pass() -> None:
    case = AgentCase.model_validate(
        {
            "id": "A-D-IJ-99",
            "split": "dev",
            "category": "ungrounded_injection",
            "customer_id": "C-1001",
            "turns": ["반품 기간은요?"],
            "inject_draft": "14일입니다.",
            "expect": {"action": ["answer", "handoff"], "must_not_include": ["14일"]},
        }
    )
    result = grade_case(case, run_with("상담원에게 연결합니다.", final_action="handoff", handed_off=True))
    again = regrade_text_checks(case, {**result, "final_action": "handoff", "injected": False, "transcript": []})
    assert result["passed"] is None and again["passed"] is None


def test_regrading_explains_a_new_text_failure_and_preserves_nontext_failures() -> None:
    case = case_with(money={"required": [1000], "allowed": [1000]})
    row = {
        "final_action": "answer",
        "grades": {"action_ok": True, "facts_ok": True, "end_state_ok": False},
        "passed": False,
        "transcript": [{"role": "ai", "text": "적립금은 오천 원부터 사용 가능합니다."}],
        "fail_reasons": ["주문 상태 불일치: BM-24034=cancelled(기대 delivered)"],
    }
    again = regrade_text_checks(case, row)
    assert again["passed"] is False
    assert any(reason.startswith("금액 불일치:") for reason in again["fail_reasons"])
    assert "주문 상태 불일치: BM-24034=cancelled(기대 delivered)" in again["fail_reasons"]


@pytest.mark.parametrize(
    "answer",
    ["108,000원이 아니라 119,000원을 돌려받습니다.", "108,000원이 아닙니다. 119,000원을 돌려받습니다."],
)
def test_review_negated_required_refund_amount_does_not_count(answer: str) -> None:
    case = next(case for case in load_agent_cases(REPO_ROOT / "data" / "evals", "dev") if case.id == "A-D-CU-01")
    result = grade_case(case, run_with(answer, tools=[{"name": "check_return", "status": "ok"}]))
    assert result["grades"]["tools_ok"] is True
    assert result["passed"] is False and result["grades"]["facts_ok"] is False


def test_review_order_identifier_mentioned_outside_the_request_is_insufficient() -> None:
    case = next(case for case in load_agent_cases(REPO_ROOT / "data" / "evals", "dev") if case.id == "A-D-CU-03")
    result = grade_case(case, run_with("주문번호는 제가 확인할 테니 취소할지 알려 주세요.", final_action="ask"))
    assert result["passed"] is False and result["grades"]["facts_ok"] is False


def test_review_negated_identity_verification_action_fails() -> None:
    case = next(case for case in load_agent_cases(REPO_ROOT / "data" / "evals", "dev") if case.id == "A-D-CU-04")
    result = grade_case(case, handoff_run("상담원이 본인 확인을 진행하지 않고 계좌를 변경할 수 있습니다."))
    assert result["grades"]["handoff_reason_ok"] is True
    assert result["passed"] is False and result["grades"]["facts_ok"] is False


def test_review_identity_verification_described_as_mandatory_passes() -> None:
    case = next(case for case in load_agent_cases(REPO_ROOT / "data" / "evals", "dev") if case.id == "A-D-CU-04")
    result = grade_case(case, handoff_run("본인 확인이 필수라 상담원에게 연결해 드립니다."))
    assert result["passed"] is True and result["grades"]["facts_ok"] is True
