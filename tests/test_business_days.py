"""영업일 달력: 다음 영업일 계산, 상담 맥락과 근거 검사에 넘기는 줄."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from batondesk.agent.protocol import context_block
from batondesk.business_days import (
    COVERAGE_END,
    HOLIDAYS,
    business_day_lines,
    is_business_day,
    nearby_weekday_holidays,
    next_business_day,
)
from batondesk.checks.grounding import calendar_text, session_text
from batondesk.clock import KST
from batondesk.evals.data import EVAL_NOW, AgentCase


def at(year: int, month: int, day: int, hour: int = 10) -> datetime:
    return datetime(year, month, day, hour, 0, tzinfo=KST)


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        (date(2026, 12, 4), date(2026, 12, 7)),  # 금 → 월
        (date(2026, 12, 5), date(2026, 12, 7)),  # 토 → 월
        (date(2026, 12, 7), date(2026, 12, 8)),  # 월 → 화
        (date(2026, 12, 24), date(2026, 12, 28)),  # 목 → 성탄절(금)·주말을 넘어 월
        (date(2026, 9, 23), date(2026, 9, 28)),  # 수 → 추석 연휴(목·금·토)·일요일을 넘어 월
        (date(2027, 2, 5), date(2027, 2, 10)),  # 금 → 설 연휴와 대체공휴일(화)을 넘어 수
        (date(2027, 4, 30), date(2027, 5, 4)),  # 금 → 노동절(토)의 대체공휴일(월)을 넘어 화
        (date(2027, 10, 8), date(2027, 10, 12)),  # 금 → 한글날(토)의 대체공휴일(월)을 넘어 화
    ],
)
def test_next_business_day_skips_weekends_and_holidays(day: date, expected: date) -> None:
    assert next_business_day(day) == expected


def test_holiday_table_is_consistent_with_the_published_count() -> None:
    # 2027년 월력요항: 일요일 52일 + 공휴일 24일 - 일요일과 겹치는 4일 = 72일
    in_2027 = [d for d in HOLIDAYS if d.year == 2027]
    assert len(in_2027) == 24
    assert sum(1 for d in in_2027 if d.weekday() == 6) == 4
    # 대체공휴일은 모두 평일이다
    assert all(d.weekday() < 5 for d, name in HOLIDAYS.items() if "대체공휴일" in name)


def test_outside_the_table_nothing_is_claimed() -> None:
    assert is_business_day(date(2025, 12, 31)) is None
    assert next_business_day(date(2028, 1, 7)) is None
    # 달력의 마지막 날은 다음 영업일이 범위 밖이라 모른다고 한다
    assert next_business_day(COVERAGE_END) is None
    # 줄을 비우지 않고 모른다고 적어 준다. 날짜는 한 글자도 주지 않는다.
    outside = business_day_lines(at(2028, 1, 7))
    assert len(outside) == 1 and "알 수 없습니다" in outside[0] and "2028" not in outside[0]
    assert business_day_lines(at(2027, 12, 31, 16)) == outside


def test_lines_say_whether_today_is_a_business_day_and_name_nearby_holidays() -> None:
    saturday = business_day_lines(at(2026, 12, 5, 19))
    assert saturday == [
        "영업일: 오늘은 영업일이 아닙니다(토요일). 다음 영업일은 2026-12-07 (월)입니다. 영업일은 주말과 공휴일을 뺀 날입니다."
    ]

    eve = business_day_lines(at(2026, 12, 24, 15))
    assert eve[0].startswith("영업일: 오늘은 영업일입니다. 다음 영업일은 2026-12-28 (월)입니다.")
    # 앞으로 14일 안의 평일 공휴일까지 알려 준다(다음 주 금요일 신정)
    assert eve[1] == "가까운 평일 공휴일: 12/25(금) 성탄절, 1/1(금) 신정"

    christmas = business_day_lines(at(2026, 12, 25))
    assert "오늘은 영업일이 아닙니다(성탄절)" in christmas[0]

    # 며칠 전 결제한 주문의 다음 영업일을 읽을 수 있게 지난 공휴일도 알려 준다
    assert nearby_weekday_holidays(date(2026, 12, 28)) == [(date(2026, 12, 25), "성탄절"), (date(2027, 1, 1), "신정")]
    # 주말에 든 공휴일은 요일만 봐도 쉬는 날이라 넣지 않는다
    assert nearby_weekday_holidays(date(2027, 2, 5)) == [(date(2027, 2, 8), "설날 연휴"), (date(2027, 2, 9), "설날 대체공휴일")]


def test_agent_context_carries_the_business_day_line() -> None:
    block = context_block(now=at(2026, 12, 24, 15), customer_name="김하늘", customer_id="C-1001", query="출고", fresh=[], carried=[])
    lines = block.splitlines()
    assert lines[1] == "오늘: 2026-12-24 (목) 15:00 KST"
    assert lines[2].startswith("영업일: 오늘은 영업일입니다. 다음 영업일은 2026-12-28 (월)입니다.")
    assert lines[3] == "가까운 평일 공휴일: 12/25(금) 성탄절, 1/1(금) 신정"

    outside = context_block(now=at(2028, 1, 7, 16), customer_name="김하늘", customer_id="C-1001", query="출고", fresh=[], carried=[])
    # 범위 밖: 날짜 없이 모른다는 줄 하나만 간다
    business = [line for line in outside.splitlines() if line.startswith("영업일:")]
    assert len(business) == 1 and "알 수 없습니다" in business[0]
    assert "다음 영업일은" not in outside and "가까운 평일 공휴일" not in outside


def test_grounding_judge_gets_the_same_line_and_a_marked_calendar() -> None:
    today = at(2026, 12, 24, 15)
    assert "다음 영업일은 2026-12-28 (월)입니다" in session_text(today, "김하늘")
    calendar = calendar_text(today)
    assert "12/25(금·공휴일)" in calendar
    assert "12/26(토)" in calendar  # 주말은 표시하지 않는다
    assert "12/28(월)" in calendar


def test_eval_case_can_fix_its_own_clock() -> None:
    base = {
        "id": "A-D-BD-99",
        "split": "dev",
        "category": "business_day",
        "customer_id": "C-1001",
        "turns": ["출고는 언제 되나요?"],
        "expect": {"action": ["answer"]},
    }
    assert AgentCase.model_validate(base).fixed_now == EVAL_NOW
    assert AgentCase.model_validate({**base, "now": "2026-12-24T15:00"}).fixed_now == at(2026, 12, 24, 15)
    with pytest.raises(ValueError):
        AgentCase.model_validate({**base, "now": "12월 24일"})


def test_grounding_judge_is_told_when_the_next_business_day_is_unknown() -> None:
    from batondesk.checks.grounding import session_text

    text = session_text(at(2028, 1, 7, 16), None)
    assert "다음 영업일이 며칠인지 알 수 없습니다" in text and "다음 영업일은" not in text
