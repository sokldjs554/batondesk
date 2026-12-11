from __future__ import annotations

import pytest

from batondesk.agent.evidence import Evidence
from batondesk.checks.facts import check_facts, extract_facts
from batondesk.checks.grounding import GroundingChecker
from batondesk.prompts.registry import PromptRegistry

RETURN_POLICY = [("상품을 받은 날부터 7일 이내에 반품을 신청할 수 있습니다.", False)]


@pytest.mark.parametrize(
    ("evidence", "answer"),
    [
        ("반품은 1주 이내에 신청합니다.", "반품은 7일 이내에 신청합니다."),
        ("반품은 2주 이내에 신청합니다.", "반품은 14일 이내에 신청합니다."),
        ("반품은 14일 이내에 신청합니다.", "반품은 2주 이내에 신청합니다."),
        ("접수 후 2일 이내에 처리합니다.", "접수 후 48시간 이내에 처리합니다."),
        ("접수 후 48시간 이내에 처리합니다.", "접수 후 2일 이내에 처리합니다."),
        ("보증 기간은 1년입니다.", "보증 기간은 12개월입니다."),
    ],
)
def test_equivalent_duration_units_do_not_raise_flags(evidence: str, answer: str) -> None:
    assert check_facts(answer, [(evidence, False)]) == []


def test_duration_extraction_preserves_original_units() -> None:
    assert extract_facts("48시간, 3개월, 2주") == {"dur:48h": "48시간", "dur:3mo": "3개월", "dur:2w": "2주"}


@pytest.mark.parametrize(
    ("answer", "fact"),
    [
        ("반품은 14일 이내에 신청하실 수 있습니다.", "dur:14d"),
        ("반품 신청 기간은 14일입니다.", "dur:14d"),
        ("상품을 받은 지 14일이 지나기 전까지 반품할 수 있습니다.", "dur:14d"),
        ("반품은 2주 이내에 신청하실 수 있습니다.", "dur:2w"),
    ],
)
def test_unsupported_policy_duration_is_hard(answer: str, fact: str) -> None:
    assert [(flag.fact, flag.hard) for flag in check_facts(answer, RETURN_POLICY)] == [(fact, True)]


@pytest.mark.parametrize(
    ("evidence", "answer", "fact"),
    [
        ("환불은 7영업일 이내입니다.", "환불은 7일 이내입니다.", "dur:7d"),
        ("환불은 7일 이내입니다.", "환불은 7영업일 이내입니다.", "dur:7bd"),
        ("환불은 1영업일 이내입니다.", "환불은 24시간 이내입니다.", "dur:24h"),
    ],
)
def test_business_days_do_not_equal_calendar_days_or_hours(evidence: str, answer: str, fact: str) -> None:
    assert [(flag.fact, flag.hard) for flag in check_facts(answer, [(evidence, False)])] == [(fact, True)]


@pytest.mark.parametrize(
    ("answer", "facts"),
    [
        ("3일이 지났으니 아직 4일 남았습니다.", {"dur:3d", "dur:4d"}),
        ("상품을 받은 지 2일이 지난 시점입니다.", {"dur:2d"}),
        ("이틀밖에 안 남았습니다.", {"dur:2d"}),
        ("반품 기한이 2일 남았습니다.", {"dur:2d"}),
        ("반품 신청 후 3일이 지난 상태입니다.", {"dur:3d"}),
        ("상품을 받은 지 3일 이상 지났습니다.", {"dur:3d"}),
        ("반품 기한이 2일 이상 남았습니다.", {"dur:2d"}),
    ],
)
def test_elapsed_and_remaining_durations_are_weak(answer: str, facts: set[str]) -> None:
    flags = check_facts(answer, RETURN_POLICY)
    assert {flag.fact for flag in flags} == facts
    assert all(not flag.hard for flag in flags)


@pytest.mark.parametrize(
    ("evidence", "answer", "fact"),
    [
        ("받은 뒤 48시간이 지나면 접수가 어렵습니다.", "받은 뒤 72시간이 지나면 접수가 어렵습니다.", "dur:72h"),
        ("배송완료 후 7일이 지나면 자동으로 구매확정됩니다.", "배송완료 후 14일이 지나면 자동으로 구매확정됩니다.", "dur:14d"),
        ("출고 지연이 7영업일을 넘기면 적립금을 지급합니다.", "출고 지연이 5영업일을 넘기면 적립금을 지급합니다.", "dur:5bd"),
        ("멈춘 기간이 3영업일을 넘으면 위치 확인을 요청합니다.", "멈춘 기간이 2영업일을 넘으면 위치 확인을 요청합니다.", "dur:2bd"),
        ("환불 처리 후 3~7영업일이 지나야 카드사에 반영됩니다.", "환불 처리 후 1~2영업일이 지나야 카드사에 반영됩니다.", "dur:1bd"),
    ],
)
def test_unsupported_elapsed_condition_is_hard(evidence: str, answer: str, fact: str) -> None:
    assert check_facts(evidence, [(evidence, False)]) == []
    flags = check_facts(answer, [(evidence, False)])
    assert (fact, True) in [(flag.fact, flag.hard) for flag in flags] and all(flag.hard for flag in flags)


def test_elapsed_condition_that_repeats_the_customer_is_weak() -> None:
    evidence = [("전자제품은 받은 날부터 14일 이내에 발견한 초기불량이면 교환합니다.", False)]
    flags = check_facts("20일이 지나면 초기불량 교환 기간은 끝난 것입니다.", evidence, extra_context="받은 지 20일 지나면 어떻게 돼요?")
    assert [(flag.fact, flag.hard) for flag in flags] == [("dur:20d", False)]
    assert [(flag.fact, flag.hard) for flag in check_facts("20일이 지나면 교환이 어렵습니다.", evidence)] == [("dur:20d", True)]


@pytest.mark.parametrize(
    ("answer", "facts"),
    [
        # "~뒤", "~후"는 날짜에서 계산한 설명에도 쓴다. 실제 답변의 "출고일 기준 약 2~5영업일 뒤인 11/24(화)~11/27(금)"이 그렇다.
        ("출고일 기준 약 2~5영업일 뒤인 11월 24일~11월 27일 사이에 받으실 수 있습니다.", {"dur:2bd", "dur:5bd"}),
        ("포인트는 30일 뒤 소멸합니다.", {"dur:30d"}),
        ("결제 5일 후에 출고합니다.", {"dur:5d"}),
        ("집화된 뒤 하루 뒤인 11월 19일에 선적 대기 중입니다.", {"dur:1d"}),
        # 조건이 아니라 지나간 시간일 수 있는 꼴
        ("마지막 기록 뒤로 5영업일 넘게 위치 변동이 없습니다.", {"dur:5bd"}),
        ("5영업일 가까이 멈춰 있습니다.", {"dur:5bd"}),
    ],
)
def test_durations_that_may_be_computed_from_dates_stay_weak(answer: str, facts: set[str]) -> None:
    flags = [flag for flag in check_facts(answer, RETURN_POLICY) if flag.kind == "dur"]
    assert {flag.fact for flag in flags} == facts
    assert all(not flag.hard for flag in flags)


def test_elapsed_clause_does_not_weaken_later_policy_claim() -> None:
    flags = check_facts("3일이 지났고 반품은 14일 이내에 신청하면 됩니다.", RETURN_POLICY)
    assert [(flag.fact, flag.hard) for flag in flags] == [("dur:3d", False), ("dur:14d", True)]


@pytest.mark.parametrize(
    "answer",
    [
        "14일이 지났고 반품은 14일 이내에 신청하면 됩니다.",
        "반품은 14일 이내이고 상품을 받은 지 14일이 지난 상태입니다.",
        "14일이 지났습니다. 반품 신청 기간은 14일입니다.",
    ],
)
def test_each_repeated_duration_gets_its_own_classification(answer: str) -> None:
    flags = check_facts(answer, RETURN_POLICY)
    assert [flag.fact for flag in flags] == ["dur:14d", "dur:14d"]
    assert sorted(flag.hard for flag in flags) == [False, True]


@pytest.mark.parametrize(
    ("evidence", "answer", "fact"),
    [
        ("반품 기한은 1개월입니다.", "반품은 30일 이내입니다.", "dur:30d"),
        ("반품 기한은 30일입니다.", "반품은 1개월 이내입니다.", "dur:1mo"),
        ("보증 기간은 1년입니다.", "보증 기간은 365일입니다.", "dur:365d"),
        ("보증 기간은 1년입니다.", "보증 기간은 366일입니다.", "dur:366d"),
    ],
)
def test_calendar_conversion_is_uncertain_not_equal_or_hard(evidence: str, answer: str, fact: str) -> None:
    assert [(flag.fact, flag.hard) for flag in check_facts(answer, [(evidence, False)])] == [(fact, False)]


@pytest.mark.parametrize(
    ("evidence", "answer", "fact"),
    [
        ("포인트는 한 달 뒤 소멸합니다. 배송은 3일 이내입니다.", "포인트는 30일 이내에 사용하세요.", "dur:30d"),
        ("포인트는 30일 뒤 소멸합니다. 보증 기간은 2개월입니다.", "포인트는 한 달 이내에 사용하세요.", "dur:1mo"),
    ],
)
def test_other_periods_do_not_remove_plausible_calendar_uncertainty(evidence: str, answer: str, fact: str) -> None:
    assert [(flag.fact, flag.hard) for flag in check_facts(answer, [(evidence, False)])] == [(fact, False)]


@pytest.mark.parametrize(
    ("evidence", "answer", "fact"),
    [
        ("포인트는 한 달 뒤 소멸합니다.", "포인트는 27일 이내에 사용하세요.", "dur:27d"),
        ("포인트는 한 달 뒤 소멸합니다.", "포인트는 32일 이내에 사용하세요.", "dur:32d"),
        ("포인트는 14일 뒤 소멸합니다.", "포인트는 한 달 이내에 사용하세요.", "dur:1mo"),
    ],
)
def test_implausible_calendar_conversion_is_a_hard_policy_mismatch(evidence: str, answer: str, fact: str) -> None:
    assert [(flag.fact, flag.hard) for flag in check_facts(answer, [(evidence, False)])] == [(fact, True)]


@pytest.mark.parametrize("days", [28, 31, 56, 62])
def test_calendar_uncertainty_includes_conservative_month_boundaries(days: int) -> None:
    months = 1 if days in (28, 31) else 2
    flags = check_facts(f"포인트는 {days}일 이내에 사용하세요.", [(f"포인트는 {months}개월 뒤 소멸합니다.", False)])
    assert [(flag.fact, flag.hard) for flag in flags] == [(f"dur:{days}d", False)]


def test_different_calendar_periods_are_still_hard() -> None:
    flags = check_facts("보증 기간은 2개월입니다.", [("보증 기간은 1개월입니다.", False)])
    assert [(flag.fact, flag.hard) for flag in flags] == [("dur:2mo", True)]


def test_other_calendar_period_does_not_weaken_comparable_fixed_policy() -> None:
    flags = check_facts("반품은 14일 이내입니다.", [("반품은 7일 이내이고 보증 기간은 1개월입니다.", False)])
    assert [(flag.fact, flag.hard) for flag in flags] == [("dur:14d", True)]


def test_customer_question_does_not_authorize_a_policy_duration() -> None:
    flags = check_facts("반품은 14일 이내입니다.", RETURN_POLICY, extra_context="반품은 14일 이내면 되나요?")
    assert [(flag.fact, flag.hard) for flag in flags] == [("dur:14d", True)]


def test_customer_can_supply_an_elapsed_duration() -> None:
    assert check_facts("상품을 받은 지 3일이 지났군요.", RETURN_POLICY, extra_context="상품을 받은 지 3일 됐어요.") == []


@pytest.mark.parametrize("date", ["2026-11-17", "2026년 11월 17일", "11월 17일"])
def test_calendar_dates_are_not_policy_durations(date: str) -> None:
    facts = extract_facts(f"{date}에 받으셨고 반품은 7일 이내입니다.")
    assert {fact for fact in facts if fact.startswith("dur:")} == {"dur:7d"}


def test_refund_period_swap_is_hard_even_with_card_reflection_range() -> None:
    evidence = [
        ("검수가 끝난 날부터 3영업일 이내에 환불을 처리합니다.", False),
        ("신용카드 반영에는 3~7영업일이 걸립니다.", False),
    ]
    flags = check_facts("검수 후 5영업일 이내에 환불을 처리합니다. 카드 반영에는 3~7영업일이 걸립니다.", evidence)
    assert [(flag.fact, flag.hard) for flag in flags] == [("dur:5bd", True)]


def test_connected_processing_duration_remains_a_policy_claim() -> None:
    evidence = [
        ("검수 후 3영업일 이내에 환불을 처리합니다.", False),
        ("카드 반영에는 3~7영업일이 걸립니다.", False),
    ]
    flags = check_facts("환불 처리에 5영업일이 걸리고 카드 반영에 3~7영업일이 걸립니다.", evidence)
    assert [(flag.fact, flag.hard) for flag in flags] == [("dur:5bd", True)]


async def test_rules_only_checker_blocks_wrong_policy_duration(prompts: PromptRegistry) -> None:
    checker = GroundingChecker(None, prompts.get("grounding"), "judge-model")
    evidence = [Evidence(id="K1", kind="kb", title="반품 정책", turn_seq=1, text=RETURN_POLICY[0][0])]
    result, steps = await checker.check("반품은 14일 이내에 신청하시면 됩니다.", evidence, use_llm=False)
    assert not result.grounded and result.mode == "rules_only"
    assert result.fact_flags[0]["hard"] is True
    assert steps == []
