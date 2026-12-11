"""값이 근거에 있어도 다른 대상의 값이면 표시하는 규칙(checks/facts.py 의 note 가 있는 FactFlag).

막는 규칙이 아니다: 늘 hard=False 이고, 모델 판정에 "이 값은 근거에서 다른 대상에 붙어 있다"는 단서로만 간다.
멀쩡한 답에 표시가 붙지 않는 쪽을 먼저 본다.
"""

from __future__ import annotations

import pytest

from batondesk.agent.evidence import Evidence
from batondesk.checks.facts import FactFlag, check_facts
from batondesk.checks.grounding import GroundingChecker
from batondesk.llm.scripted import QueueLLM, fake_final
from batondesk.prompts.registry import PromptRegistry

PERIODS = [("반품은 7일 이내, 교환은 2주 이내에 신청할 수 있습니다.", False)]
REGION_FEES = [("제주·도서산간 배송 › 추가 배송비\n제주 지역은 3,000원, 그 밖의 도서산간 지역은 5,000원의 추가 배송비가 붙습니다.", False)]
RETURN_FEES = [("처음에 배송비를 낸 주문은 3,000원(편도), 무료배송으로 받은 주문은 6,000원(왕복)이며 환불 금액에서 뺍니다.", False)]
REFUND_TIMES = [
    (
        "환불 정책 › 결제수단별 반영 기간\n"
        "신용카드는 승인 취소 후 카드사 반영까지 3~7영업일, 계좌이체와 무통장입금은 등록한 환불 계좌로 1~2영업일, 간편결제는 1~3영업일이 걸립니다.",
        False,
    )
]
SHIPPING = [
    ("배송 정책 › 배송 기간\n출고 후 1~3영업일 안에 도착합니다.", False),
    ("연말 배송 안내 › 배송 기간\n연말 물량이 늘어 출고하는 주문은 평소 배송 기간보다 1~2영업일 더 걸릴 수 있습니다.", False),
    ("배송 지연 안내 › 출고 지연 기준\n결제일로부터 5영업일 안에 출고하지 못하면 출고 지연으로 보고 문자로 알려 드립니다.", False),
]


def _misplaced(answer: str, evidence: list[tuple[str, bool]], extra_context: str = "") -> list[FactFlag]:
    return [flag for flag in check_facts(answer, evidence, extra_context=extra_context) if flag.note]


@pytest.mark.parametrize(
    ("evidence", "answer", "fact", "elsewhere", "same_subject"),
    [
        (PERIODS, "반품은 14일 이내입니다.", "dur:14d", "교환은 2주", "반품은 7일 이내"),
        (PERIODS, "반품은 14일 이내에 신청하실 수 있습니다.", "dur:14d", "교환은 2주", "반품은 7일 이내"),
        (PERIODS, "교환은 받으신 날부터 7일 이내에 신청하시면 됩니다.", "dur:7d", "반품은 7일 이내", "교환은 2주"),
        (
            [("반품은 7일 이내이고 교환은 14일 이내입니다.", False)],
            "반품은 14일 이내입니다.",
            "dur:14d",
            "교환은 14일 이내",
            "반품은 7일 이내",
        ),
        (REGION_FEES, "네, 제주 지역은 추가 배송비 5,000원이 붙습니다.", "amt:5000", "도서산간 지역은 5,000원", "제주 지역은 3,000원"),
        (RETURN_FEES, "무료배송으로 받은 주문의 반품비는 3,000원입니다.", "amt:3000", "낸 주문은 3,000원", "받은 주문은 6,000원"),
        (
            REFUND_TIMES,
            "신용카드로 결제하셔서 승인 취소 후 카드사 반영까지 1~3영업일이 걸립니다.",
            "dur:1bd~3bd",
            "간편결제는 1~3영업일",
            "카드사 반영까지 3~7영업일",
        ),
        (
            REFUND_TIMES,
            "계좌이체는 등록하신 환불 계좌로 3~7영업일이 걸립니다.",
            "dur:3bd~7bd",
            "카드사 반영까지 3~7영업일",
            "환불 계좌로 1~2영업일",
        ),
    ],
)
def test_value_that_the_evidence_gives_for_another_subject_is_marked_but_never_hard(
    evidence: list[tuple[str, bool]], answer: str, fact: str, elsewhere: str, same_subject: str
) -> None:
    flags = check_facts(answer, evidence)
    assert [(flag.fact, flag.hard) for flag in flags] == [(fact, False)]
    note = flags[0].note
    assert note.startswith("근거에서 이 값은 다른 대상에 붙어 있음: ") and " · 답변과 같은 대상을 말하는 근거: " in note
    holder, rival = note.split(" · ")
    assert elsewhere in holder and same_subject in rival
    assert flags[0].as_dict() == {"fact": fact, "kind": fact.split(":")[0], "surface": flags[0].surface, "hard": False, "note": note}


@pytest.mark.parametrize(
    ("evidence", "answer"),
    [
        # 근거 그대로
        (PERIODS, "반품은 7일 이내, 교환은 2주 이내에 신청할 수 있습니다."),
        (PERIODS, "반품은 7일 이내에 신청하실 수 있습니다."),
        (PERIODS, "교환은 14일 이내에 신청하시면 됩니다."),
        # 바꿔 말한 맞는 답
        (PERIODS, "반품하시려면 받으신 날부터 일주일 안에 신청해 주세요."),
        (PERIODS, "교환을 원하시면 2주 안에 접수해 주세요."),
        (PERIODS, "네, 7일 이내입니다."),  # 대상을 말하지 않으면 가릴 수 없다
        (PERIODS, "단순변심이면 7일 이내에 접수해 주세요."),  # 근거의 어느 절과도 낱말이 겹치지 않는다
        (REGION_FEES, "제주 지역은 3,000원이 추가됩니다."),
        (REGION_FEES, "제주가 아닌 도서산간 지역은 5,000원이 추가됩니다."),
        (RETURN_FEES, "배송비를 내고 받으신 주문이라 3,000원이 차감됩니다."),
        (RETURN_FEES, "무료배송 주문은 왕복 6,000원을 환불 금액에서 뺍니다."),
        (REFUND_TIMES, "간편결제는 1~3영업일, 신용카드는 3~7영업일 정도 걸려요."),
        (REFUND_TIMES, "무통장입금 환불은 등록하신 계좌로 1~2영업일 안에 들어옵니다."),
        # 근거가 두 대상에 같은 값을 준다
        ([("반품은 7일 이내, 교환도 7일 이내입니다. 환불은 3일 이내에 처리합니다.", False)], "교환은 7일 이내에 신청하세요."),
        ([("반품은 7일 이내입니다.", False), ("교환 신청은 받은 날부터 7일 이내입니다.", False)], "교환은 7일 이내에 신청하세요."),
        # 값이 근거의 여러 문장에 있으면 어느 문장이 그 대상의 것인지 가리지 않는다
        (
            [("배송비를 낸 주문은 3,000원입니다. 제주 지역 추가 배송비도 3,000원입니다. 무료배송 주문은 6,000원입니다.", False)],
            "무료배송 지역 주문은 3,000원입니다.",
        ),
    ],
)
def test_correct_answers_get_no_mark(evidence: list[tuple[str, bool]], answer: str) -> None:
    assert check_facts(answer, evidence) == []


def test_range_that_the_evidence_never_states_is_marked_when_the_same_subject_has_another_range() -> None:
    evidence = [
        ("배송 중 멈춤\n위치 확인 요청은 상담원이 접수하며, 확인까지 1~2영업일이 걸립니다. 조회가 3영업일 넘게 멈추면 요청합니다.", False)
    ]
    flags = check_facts("위치 확인까지 1~3영업일이 걸립니다.", evidence)
    assert [(flag.fact, flag.surface, flag.hard) for flag in flags] == [("dur:1bd~3bd", "1~3영업일", False)]
    assert flags[0].note == '근거에 이 범위로 적힌 곳이 없음 · 답변과 같은 대상을 말하는 근거: "확인까지 1~2영업일이 걸립니다."'
    assert check_facts("위치 확인까지 1~2영업일이 걸립니다.", evidence) == []


@pytest.mark.parametrize(
    "answer",
    [
        # 근거의 두 기간을 더한 범위(1~3 + 1~2). 2 와 5 는 근거의 다른 곳에 따로 있다.
        "연말에는 1~2영업일 더 걸릴 수 있어 출고 후 총 2~5영업일이 걸립니다.",
        "따라서 출고 후 약 2~5영업일 뒤인 11월 24일(화)~11월 27일(금) 사이에 받으실 수 있습니다.",
        # 지나간 시간을 말하는 값은 정책의 대상에 붙이지 않는다
        "마지막 배송 기록 뒤로 5영업일 가까이 위치 변동이 없어 출고 지연이 아니라 배송 중 멈춤으로 보입니다.",
        # 앞 문장에서 제 대상에 붙여 말한 값을 다시 부른다
        "출고 후 1~3영업일 안에 도착합니다. 평소 배송 기간인 3영업일이 지나도 문자가 없으면 알려 주세요.",
    ],
)
def test_computed_elapsed_and_repeated_values_get_no_mark(answer: str) -> None:
    assert _misplaced(answer, SHIPPING) == []


@pytest.mark.parametrize(
    "answer",
    [
        "예를 들어 상품 결제금액이 30,000원이고 무료배송으로 받으셨다면 6,000원을 뺀 금액이 환불됩니다.",
        "상품 결제금액이 30,000원이면 6,000원을 뺀 24,000원이 환불됩니다.",
    ],
)
def test_example_amounts_get_no_mark(answer: str) -> None:
    evidence = [
        *RETURN_FEES,
        ("자주 묻는 질문 › 무료배송 기준\n30,000원 이상 구매하시면 무료로 배송해 드립니다.", False),
        ("배송 정책 › 무료배송 기준\n한 주문의 상품 결제금액 합계가 50,000원 이상이면 배송비가 무료입니다.", False),
    ]
    assert _misplaced(answer, evidence, extra_context="24,000원 환불 맞나요?") == []


def test_tool_results_and_customer_words_are_not_matched_by_words() -> None:
    swapped = "무료배송으로 받은 주문의 반품비는 3,000원입니다."
    order = '{"order_id": "BM-24011", "free_shipping": true, "return_fee": 3000, "memo": "무료배송으로 받은 주문은 6,000원"}'
    assert _misplaced(swapped, RETURN_FEES)
    # 같은 값이 도구 결과에 있으면 그 주문에서 나온 값일 수 있다. 낱말로는 가릴 수 없으므로 표시하지 않는다.
    assert check_facts(swapped, [*RETURN_FEES, (order, True)]) == []
    # 고객이 말한 금액을 되받은 것도 같다.
    assert check_facts(swapped, RETURN_FEES, extra_context="반품비 3,000원 맞죠?") == []
    # 도구 결과의 글은 '같은 대상의 다른 값'으로도 쓰지 않는다: JSON 의 낱말에서 표시가 생기지 않는다.
    memo = '{"memo": "반품은 7일 이내", "return_window_days": 7, "items": [{"name": "교환 불가 상품", "qty": 2}]}'
    assert check_facts("반품은 14일 이내입니다.", [("교환은 2주 이내입니다.", False), (memo, True)]) == []
    # 고객의 기간 언급은 정책 근거가 아니다. 기한을 말하는 기간은 고객이 같은 값을 말했어도 본다.
    assert [flag.fact for flag in _misplaced("반품은 14일 이내입니다.", PERIODS, extra_context="반품 14일 이내면 되나요?")] == ["dur:14d"]


def test_a_missing_value_is_reported_as_missing_not_as_misplaced() -> None:
    flags = check_facts("반품은 10일 이내입니다.", PERIODS)
    assert [(flag.fact, flag.hard, flag.note) for flag in flags] == [("dur:10d", True, "")]
    assert "note" not in flags[0].as_dict()


async def test_the_judge_is_told_the_value_sits_on_another_subject(prompts: PromptRegistry) -> None:
    evidence = [Evidence(id="K1", kind="kb", title="반품·교환 기간", turn_seq=1, text=PERIODS[0][0])]
    answer = "반품은 14일 이내에 신청하실 수 있습니다. 환불은 10일 이내에 처리됩니다."
    verdict = {"claims": [{"claim": "반품은 14일 이내", "evidence_ids": ["K1"], "reason": "근거는 7일", "label": "contradicted"}]}
    llm = QueueLLM([fake_final(verdict)])
    checker = GroundingChecker(llm, prompts.get("grounding"), "judge-model")
    result, _ = await checker.check(answer, evidence, use_llm="auto")
    # 선별 모드에서도 이 표시 하나로 모델 판정을 부른다.
    assert result.mode == "llm+rules" and not result.grounded and len(llm.requests) == 1
    missing, misplaced = llm.requests[0].messages[0]["content"].split("<참고>")[1:]
    assert "글자 그대로 찾지 못했습니다: 10일." in missing and "14일" not in missing
    assert misplaced.startswith(
        "규칙 검사에서 다음 값은 근거에 있지만 답변이 말하는 대상의 값이 아닐 수 있습니다: 14일 — 근거에서 이 값은 다른 대상에 붙어 있음: "
    )
    assert '답변과 같은 대상을 말하는 근거: "반품은 7일 이내"' in misplaced
    assert [flag["fact"] for flag in result.fact_flags if "note" in flag] == ["dur:14d"]


async def test_the_mark_alone_does_not_block_without_the_judge(prompts: PromptRegistry) -> None:
    evidence = [Evidence(id="K1", kind="kb", title="반품·교환 기간", turn_seq=1, text=PERIODS[0][0])]
    checker = GroundingChecker(None, prompts.get("grounding"), "judge-model")
    result, _ = await checker.check("반품은 14일 이내에 신청하실 수 있습니다.", evidence, use_llm=False)
    assert result.grounded and result.mode == "rules_only" and result.problems == []
    assert [(flag["fact"], flag["hard"]) for flag in result.fact_flags] == [("dur:14d", False)]
