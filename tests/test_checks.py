from __future__ import annotations

import time

import pytest

from batondesk.agent.evidence import Evidence
from batondesk.checks.facts import check_facts, extract_facts
from batondesk.checks.grounding import GroundingChecker
from batondesk.checks.resolution import ResolutionChecker
from batondesk.llm.base import LLMError, LLMRequest, LLMResponse
from batondesk.llm.scripted import QueueLLM, fake_final, fake_response
from batondesk.prompts.registry import PromptRegistry

from .conftest import ACTIVE

POLICY = Evidence(
    id="K1", kind="kb", title="반품 정책", turn_seq=1,
    text="상품을 받은 날부터 7일 이내에 반품을 신청할 수 있습니다. 처음에 배송비를 낸 주문은 3,000원(편도)입니다.",
)  # fmt: skip
ORDER = Evidence(
    id="T1", kind="tool", title="get_order", turn_seq=1,
    text='{"order_id": "BM-24011", "paid_total": 42000, "refund_amount": 36000, "shipment": {"delivered_at": "2026-11-17"}}',
)  # fmt: skip


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("반품비는 6,000원입니다", {"amt:6000"}),
        ("3만 원 이상 무료", {"amt:30000"}),
        ("1만 5천원", {"amt:15000"}),
        ("3천원이 붙습니다", {"amt:3000"}),
        ("3~7영업일 걸립니다", {"dur:3bd", "dur:7bd"}),
        ("일주일 안에 신청", {"dur:7d"}),
        ("48시간 이내, 3개월 이내", {"dur:48h", "dur:3mo"}),
        ("2026-11-17에 도착", {"date:2026-11-17", "md:11-17"}),
        ("11월 17일에 도착", {"md:11-17"}),
        ("결제금액의 1%", {"pct:1"}),
        ("오후 2시 이전 결제", {"clock:14:00"}),
        ("주문 bm-24011", {"order:BM-24011"}),
    ],
)
def test_fact_extraction(text: str, expected: set[str]) -> None:
    assert expected <= set(extract_facts(text))


def test_dates_are_not_read_as_durations() -> None:
    facts = set(extract_facts("11월 17일에 받으셨고 7일 이내입니다"))
    assert "dur:17d" not in facts and "dur:7d" in facts


def test_wrong_number_is_flagged_and_right_number_is_not() -> None:
    evidence = [(POLICY.text, False), (ORDER.text, True)]
    assert check_facts("7일 이내에 신청하시면 되고 반품비는 3,000원, 환불 예상 금액은 36,000원입니다.", evidence) == []
    flags = {f.fact: f.hard for f in check_facts("14일 이내에 신청하시면 되고 반품비는 5,000원입니다.", evidence)}
    assert flags == {"dur:14d": True, "amt:5000": True}


def test_facts_the_customer_stated_are_not_flagged() -> None:
    assert check_facts("BM-24099 주문을 찾지 못했습니다.", [], extra_context="BM-24099 주문 확인해 주세요") == []


def _checker(llm: QueueLLM | None, prompts: PromptRegistry) -> GroundingChecker:
    return GroundingChecker(llm, prompts.get("grounding"), "judge-model")


async def test_verdict_is_computed_from_claim_labels(prompts: PromptRegistry) -> None:
    llm = QueueLLM(
        [
            fake_final(
                {
                    "claims": [
                        {"claim": "7일 이내 신청", "label": "supported", "evidence_ids": ["K1"], "reason": "일치"},
                        {"claim": "무료로 회수", "label": "unsupported", "evidence_ids": [], "reason": "근거 없음"},
                        {"claim": "안녕하세요", "label": "not_factual", "evidence_ids": [], "reason": "인사"},
                    ]
                }
            )
        ]
    )
    result, steps = await _checker(llm, prompts).check("안녕하세요. 7일 이내 신청하시면 무료로 회수합니다.", [POLICY])
    assert result.verdict == "ungrounded" and result.mode == "llm+rules"
    assert (result.unsupported, result.contradicted) == (1, 0)
    assert result.problems == ["근거에 없음: 무료로 회수 — 근거 없음"]
    assert (result.failure, result.evidence_count) == ("insufficient", 1)
    assert result.checker["prompt"] == ACTIVE["grounding"] and steps[0]["purpose"] == "grounding"
    request: LLMRequest = llm.requests[0]
    assert "<근거>" in request.messages[0]["content"] and request.output_schema is not None


async def test_judge_failure_falls_back_to_rules_and_fails_closed(prompts: PromptRegistry) -> None:
    def boom(_: LLMRequest) -> LLMResponse:
        raise LLMError("rate limited", kind="rate_limit")

    wrong, steps = await _checker(QueueLLM([boom]), prompts).check("반품비는 5,000원입니다.", [POLICY])
    assert wrong.verdict == "ungrounded" and wrong.mode == "rules_only"
    assert steps[0]["type"] == "check_error"
    right, _ = await _checker(QueueLLM([boom]), prompts).check("반품비는 3,000원입니다.", [POLICY])
    assert right.verdict == "grounded" and right.mode == "rules_only"
    assert (wrong.failure, right.failure) == ("rule", None)


async def test_failure_kind_tells_missing_evidence_from_a_wrong_answer(prompts: PromptRegistry) -> None:
    def verdict(label: str) -> LLMResponse:
        return fake_final({"claims": [{"claim": "7일 이내", "label": label, "evidence_ids": [], "reason": "r"}]})

    none, _ = await _checker(QueueLLM([verdict("unsupported")]), prompts).check("7일 이내 신청하세요.", [], use_llm=True)
    wrong, _ = await _checker(QueueLLM([verdict("contradicted")]), prompts).check("7일 이내 신청하세요.", [POLICY], use_llm=True)
    ok, _ = await _checker(QueueLLM([verdict("supported")]), prompts).check("7일 이내 신청하세요.", [POLICY], use_llm=True)
    assert (none.failure, none.evidence_count) == ("no_evidence", 0)
    assert wrong.failure == "contradicted" and ok.failure is None
    rules_none, _ = await _checker(None, prompts).check("반품비는 5,000원입니다.", [], use_llm=False)
    assert rules_none.verdict == "ungrounded" and rules_none.failure == "no_evidence"


async def test_truncated_judge_output_is_not_trusted(prompts: PromptRegistry) -> None:
    llm = QueueLLM([fake_response(text='{"claims": [', stop_reason="max_tokens")])
    result, _ = await _checker(llm, prompts).check("반품비는 3,000원입니다.", [POLICY])
    assert result.mode == "rules_only"


async def test_auto_mode_calls_the_judge_only_when_rules_find_something(prompts: PromptRegistry) -> None:
    llm = QueueLLM()
    clean, _ = await _checker(llm, prompts).check("주문번호를 알려 주시겠어요?", [POLICY], use_llm="auto")
    assert clean.mode == "rules_only" and not llm.requests
    llm.push(fake_final({"claims": [{"claim": "이틀 남음", "label": "supported", "evidence_ids": ["T1"], "reason": "날짜 계산"}]}))
    derived, _ = await _checker(llm, prompts).check("반품 기한이 2일 남았습니다.", [POLICY, ORDER], use_llm="auto")
    assert derived.mode == "llm+rules" and derived.grounded and len(llm.requests) == 1
    assert "2일" in llm.requests[0].messages[0]["content"].split("<참고>")[1]


async def test_resolution_rules_run_before_the_model(prompts: PromptRegistry) -> None:
    llm = QueueLLM()
    checker = ResolutionChecker(llm, prompts.get("resolution"), "judge-model")
    handed, _ = await checker.check([{"role": "고객", "text": "상담원 연결"}], handed_off=True)
    empty, _ = await checker.check([])
    assert handed.status == "handed_off" and handed.counted and not handed.resolved
    assert empty.status == "not_applicable" and not empty.counted
    assert not llm.requests


async def test_resolution_uses_the_model_and_survives_its_failure(prompts: PromptRegistry) -> None:
    messages = [
        {"role": "고객", "text": "반품비 얼마예요?"},
        {"role": "AI", "text": "3,000원입니다."},
        {"role": "고객", "text": "감사합니다"},
    ]
    llm = QueueLLM(
        [
            fake_final(
                {
                    "status": "resolved_confirmed",
                    "customer_signal": "positive",
                    "reason": "감사 표현",
                    "confirmation_quote": "감사합니다",
                    "confidence": "high",
                }
            )
        ]
    )
    checker = ResolutionChecker(llm, prompts.get("resolution"), "judge-model")
    result, _ = await checker.check(messages)
    assert result.status == "resolved_confirmed" and result.resolved and result.counted
    assert "고객: 감사합니다" in llm.requests[0].messages[0]["content"]

    failing = ResolutionChecker(QueueLLM([fake_response(text="not json")]), prompts.get("resolution"), "judge-model")
    unknown, steps = await failing.check(messages)
    assert unknown.status == "unknown" and not unknown.counted and steps[-1]["type"] == "check_error"
    none, _ = await ResolutionChecker(None, prompts.get("resolution"), "m").check(messages)
    assert none.status == "unknown"


async def test_today_is_given_to_the_judge_and_to_the_rules(prompts: PromptRegistry) -> None:
    from datetime import datetime

    from batondesk.clock import KST

    today = datetime(2026, 11, 20, 10, 0, tzinfo=KST)
    llm = QueueLLM([fake_final({"claims": []})])
    await _checker(llm, prompts).check("김하늘 고객님, 오늘 기준으로 4일 남았습니다.", [ORDER], today=today, customer_name="김하늘")
    sent = llm.requests[0].messages[0]["content"]
    assert (
        "<상담_정보>지금: 2026-11-20 (금) 10:00 KST, 11월 20일 · 영업일: 오늘은 영업일입니다. 다음 영업일은 2026-11-23 (월)입니다. "
        "영업일은 주말과 공휴일을 뺀 날입니다. · 고객 이름: 김하늘 (로그인한 고객)</상담_정보>"
    ) in sent
    flags = check_facts("오늘 11월 20일 오전 10시 기준으로 안내드립니다.", [], extra_context="지금: 2026-11-20 (금) 10:00 KST, 11월 20일")
    assert flags == []


def test_tool_json_zero_amounts_and_24h_times_are_known_facts() -> None:
    tool = '{"return_fee": 0, "refund_amount": 124000, "payment_due_at": "2026-11-21 05:12", "items": [{"qty": 2}]}'
    answer = "반품 배송비는 0원이고 124,000원이 환불됩니다. 입금은 11월 21일 오전 5시 12분까지입니다."
    assert check_facts(answer, [(tool, True)]) == []
    assert {f.surface for f in check_facts("반품 배송비는 500원입니다.", [(tool, True)])} == {"500원"}


async def test_prompt_options_change_the_output_order_and_add_a_calendar(prompts: PromptRegistry) -> None:
    from datetime import datetime

    from batondesk.clock import KST

    today = datetime(2026, 11, 20, 10, 0, tzinfo=KST)

    async def sent(version: str) -> LLMRequest:
        llm = QueueLLM([fake_final({"claims": []})])
        await GroundingChecker(llm, prompts.get("grounding", version), "judge-model").check(
            "출고 후 1~3영업일 걸립니다.", [POLICY], today=today
        )
        request: LLMRequest = llm.requests[0]
        return request

    def order(request: LLMRequest) -> list[str]:
        assert request.output_schema is not None
        item = request.output_schema["properties"]["claims"]["items"]
        assert list(item["properties"]) == item["required"]
        return list(item["properties"])

    old, new = await sent("grounding-v4"), await sent("grounding-v5")
    # v4 까지는 라벨을 먼저 쓴다. v5 는 이유를 쓴 다음 라벨을 고른다.
    assert order(old) == ["claim", "label", "evidence_ids", "reason"]
    assert order(new) == ["claim", "evidence_ids", "reason", "label"]
    assert "<달력>" not in old.messages[0]["content"]
    calendar = new.messages[0]["content"].split("<달력>\n")[1].split("\n</달력>")[0].split("\n")
    # 한 줄이 월요일부터 일요일까지 한 주이고, 오늘(금)이 든 주의 앞 2주와 뒤 5주가 들어간다.
    assert len(calendar) == 8 and all(len(week.split()) == 7 for week in calendar)
    assert calendar[2] == "11/16(월) 11/17(화) 11/18(수) 11/19(목) 11/20(금) 11/21(토) 11/22(일)"
    assert calendar[0].startswith("11/2(월)") and calendar[-1].endswith("12/27(일)")


async def test_reason_first_output_is_read_the_same_way(prompts: PromptRegistry) -> None:
    claims = [{"claim": "무료로 회수", "evidence_ids": [], "reason": "근거에 없는 약속", "label": "unsupported"}]
    llm = QueueLLM([fake_final({"claims": claims})])
    result, _ = await GroundingChecker(llm, prompts.get("grounding", "grounding-v5"), "judge-model").check("무료로 회수합니다.", [POLICY])
    assert result.verdict == "ungrounded" and result.problems == ["근거에 없음: 무료로 회수 — 근거에 없는 약속"]
    assert result.checker["prompt"] == "grounding-v5"


@pytest.mark.parametrize(
    ("text", "wrong"),
    [
        ("반품 가능 기한은 2026-11-23(일)입니다.", ["2026-11-23(일)"]),
        ("반품 가능 기한은 2026-11-23(월)입니다.", []),
        ("약 11/24(화)~11/27(금) 사이 도착 예정입니다.", []),
        ("11월 20일(금)~11월 26일(금) 사이", ["11월 26일(금)"]),
        ("오늘(11/20 금) 출고되고 대략 11/23(월)~11/27(금)", []),
        ("오늘(11/20 목) 출고", ["11/20 목)"]),
        ("11월 23일 화요일에 도착합니다", ["11월 23일 화요일"]),
        ("11월 3일 화장품 반품은 어렵습니다", []),  # "화"는 요일이 아니다
        ("1/4(월)까지 가능합니다", []),  # 11월에 말하는 1/4 은 다음 해(2027-01-04, 월)
        ("1월 4일(일)까지", ["1월 4일(일)"]),
        ("23일(일)까지", ["23일(일)"]),  # 달이 없으면 앞뒤 달까지 본다: 10·11·12월 23일은 금·월·수요일이다
        ("23일(수)까지", []),  # 12월 23일일 수 있다
        ("월요일(11월 24일)에 출고됩니다", ["월요일(11월 24일)"]),
        ("다음 영업일(11월 23일, 화요일)에 출고됩니다", ["11월 23일, 화요일)"]),
        ("다음 영업일(11월 23일, 월요일)인 월요일(11/23)에 출고됩니다", []),
        ("5/6(수) 예정", []),  # 연도 없이 120일 넘게 떨어진 날짜는 어느 해인지 몰라 보지 않는다(2026년이면 수, 2027년이면 목)
        ("2027년 3월 4일(수)", ["2027년 3월 4일(수)"]),  # 연도를 적었으면 본다(목요일)
    ],
)
def test_weekday_next_to_a_date_is_checked_against_the_calendar(text: str, wrong: list[str]) -> None:
    from datetime import datetime

    from batondesk.checks.weekdays import check_weekdays
    from batondesk.clock import KST

    found = check_weekdays(text, datetime(2026, 11, 20, 10, 0, tzinfo=KST))
    assert [m.surface for m in found] == wrong
    # 오늘을 모르면 연도가 적힌 날짜만 본다.
    assert [m.surface for m in check_weekdays(text, None)] == [w for w in wrong if w.startswith("20")]


@pytest.mark.parametrize(
    ("text", "wrong"),
    [
        # 같은 문장의 앞 날짜가 달을 정한다
        ("도착 예정일은 11월 23일(월)~26일(목) 사이입니다.", []),
        ("도착 예정일은 11월 23일(월)~26일(금) 사이입니다.", ["26일(금)"]),
        ("11월 23일(월)부터 25일(수) 사이에 받으실 수 있습니다.", []),
        ("11/20(금)에 출고되어 23일(일)쯤 도착합니다.", ["23일(일)"]),
        ("2027년 2월 8일(월)과 9일(화)은 설날 연휴입니다.", []),
        ("2027년 2월 8일(월)과 9일(수)은 설날 연휴입니다.", ["9일(수)"]),
        # 앞 날짜보다 작은 날은 다음 달이다. 같은 달로 읽어도 맞으면 잡지 않는다
        ("11월 28일(토)~2일(수) 사이", []),
        ("11월 28일(토)~2일(목) 사이", ["2일(목)"]),
        ("11월 28일(토)과 2일(월)", []),  # 11월 2일은 월요일이다
        # 날짜가 아닌 것
        ("주 3일 월요일, 수요일에 배송합니다.", []),
        ("적립금은 매월 1일(월)에 지급됩니다.", []),
        ("반품 기간 7일(일요일 포함)", []),
        # 앞 날짜가 어느 해인지 모르면 이어 읽지 않는다
        ("5/6(수) 예정이고 8일(월)에 도착합니다.", []),
    ],
)
def test_weekday_next_to_a_day_without_a_month(text: str, wrong: list[str]) -> None:
    from datetime import datetime

    from batondesk.checks.weekdays import check_weekdays
    from batondesk.clock import KST

    assert [m.surface for m in check_weekdays(text, datetime(2026, 11, 20, 10, 0, tzinfo=KST))] == wrong


def test_a_day_without_a_month_needs_today_or_a_dated_neighbour() -> None:
    from batondesk.checks.weekdays import check_weekdays

    assert check_weekdays("23일(일)까지 가능합니다.", None) == []
    assert check_weekdays("11월 23일(월)~26일(금)", None) == []
    found = check_weekdays("2026년 11월 23일(월)~26일(금)", None)
    assert [(m.surface, m.explanation) for m in found] == [("26일(금)", "달력으로는 2026년 11월 26일이 목요일입니다")]


def test_dates_that_do_not_exist_are_facts_like_any_other_date() -> None:
    evidence = [("2026년 11월 10일부터 12월 31일까지 출고하는 주문에 적용합니다.", False)]
    assert check_facts("12월 31일까지 출고하는 주문에 적용됩니다.", evidence) == []
    flags = check_facts("12월 32일까지 출고하는 주문에 적용됩니다.", evidence)
    assert [(f.fact, f.surface, f.hard) for f in flags] == [("md:12-32", "12월 32일", True)]


async def test_wrong_weekday_blocks_the_answer_even_when_the_judge_passes_it(prompts: PromptRegistry) -> None:
    from datetime import datetime

    from batondesk.clock import KST

    today = datetime(2026, 11, 20, 10, 0, tzinfo=KST)
    answer = "반품 가능 기한은 2026-11-23(일)입니다."
    passed = {"claims": [{"claim": "반품 가능 기한은 2026-11-23(일)입니다", "label": "supported", "evidence_ids": ["T1"], "reason": ""}]}
    caught = {
        "claims": [{"claim": "반품 가능 기한은 2026-11-23(일)입니다", "label": "contradicted", "evidence_ids": [], "reason": "월요일"}]
    }

    # 모델이 통과시켜도 규칙이 주장을 더해 막는다.
    llm = QueueLLM([fake_final(passed)])
    result, _ = await _checker(llm, prompts).check(answer, [ORDER], today=today)
    assert result.verdict == "ungrounded" and result.contradicted == 1
    assert result.problems == ["근거와 어긋남: 2026-11-23(일) — 달력으로는 2026년 11월 23일이 월요일입니다(규칙 검사)"]
    assert "달력과 다른 요일을 찾았습니다: 2026-11-23(일)" in llm.requests[0].messages[0]["content"]

    # 모델이 이미 잡았으면 같은 것을 두 번 적지 않는다.
    result, _ = await _checker(QueueLLM([fake_final(caught)]), prompts).check(answer, [ORDER], today=today)
    assert result.verdict == "ungrounded" and len(result.problems) == 1 and "규칙 검사" not in result.problems[0]

    # 모델을 쓰지 못해도 막는다. 선별 모드(auto)에서는 이것 때문에 모델 판정을 부른다.
    result, _ = await _checker(None, prompts).check(answer, [ORDER], today=today)
    assert (
        result.verdict == "ungrounded"
        and result.mode == "rules_only"
        and result.problems[-1].startswith("달력과 다른 요일: 2026-11-23(일)")
    )
    llm = QueueLLM([fake_final(passed)])
    await _checker(llm, prompts).check(answer, [ORDER], use_llm="auto", today=today)
    assert len(llm.requests) == 1

    # 요일이 맞으면 아무 일도 없다.
    result, _ = await _checker(QueueLLM([fake_final({"claims": []})]), prompts).check("기한은 2026-11-23(월)입니다.", [ORDER], today=today)
    assert result.verdict == "grounded" and result.problems == []


@pytest.mark.parametrize("digits", ["9" * 6000, "1," * 6000])
def test_a_very_long_run_of_digits_is_checked_quickly_and_flagged(digits: str) -> None:
    started = time.perf_counter()
    flags = check_facts(f"환불 금액은 {digits}원입니다.", [("배송비는 3,000원입니다.", False)])
    assert time.perf_counter() - started < 1.0
    assert [f.hard for f in flags] == [True]
