"""영업일 달력: 주말과 공휴일을 뺀 날.

지식 문서는 "주말·공휴일 주문은 다음 영업일에 출고", "결제 다음 영업일 오전 10시에 제작 시작"처럼
영업일로 말한다. 다음 영업일이 며칠인지를 모델이 스스로 세면 공휴일을 모르는 채로 센다
(공개 데모의 답 "월요일(다음 영업일)에 출고됩니다", docs/how-this-was-built.md 3절). 세는 일은 코드가
하고, 모델과 근거 검사에는 결과만 넘긴다.

공휴일은 2026~2027년 관공서 공휴일이다(대체공휴일, 2026년 지방선거일 포함).
출처: 우주항공청 2026년·2027년 월력요항, 「관공서의 공휴일에 관한 규정」(노동절·제헌절은 2026년부터).
2026-12-05에 검색 결과의 요약으로 확인했고 관보 원문은 이 작업 환경에서 열지 못했다. 2027년은 목록으로 센
공휴일 수(일요일 52 + 공휴일 24 - 겹침 4 = 72)가 월력요항 보도의 72일과 같다.

범위 밖의 날짜(2025년 이전, 2028년 이후)와 나중에 정해지는 임시공휴일은 모른다. 범위 밖을 물으면
None 을 돌려준다. 틀린 날짜를 주는 것보다 주지 않는 편이 낫다.

범위 밖일 때 상담 맥락에는 "다음 영업일이 며칠인지 알 수 없다"는 줄을 넣는다. 처음에는 줄을 아예 넣지
않았는데, 줄이 없을 때 모델이 여섯 번 중 한 번 날짜를 스스로 세어 말했고 근거 검사도 통과시켰다
(docs/evaluation.md 6.20, 6.21). 없다는 것을 알아채게 하는 것보다 모른다고 적어 주는 편이 분명하다.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

WEEKDAYS = "월화수목금토일"

COVERAGE_START = date(2026, 1, 1)
COVERAGE_END = date(2027, 12, 31)

HOLIDAYS: dict[date, str] = {
    # 2026
    date(2026, 1, 1): "신정",
    date(2026, 2, 16): "설날 연휴",
    date(2026, 2, 17): "설날",
    date(2026, 2, 18): "설날 연휴",
    date(2026, 3, 1): "삼일절",
    date(2026, 3, 2): "삼일절 대체공휴일",
    date(2026, 5, 1): "노동절",
    date(2026, 5, 5): "어린이날",
    date(2026, 5, 24): "부처님오신날",
    date(2026, 5, 25): "부처님오신날 대체공휴일",
    date(2026, 6, 3): "지방선거일",
    date(2026, 6, 6): "현충일",
    date(2026, 7, 17): "제헌절",
    date(2026, 8, 15): "광복절",
    date(2026, 8, 17): "광복절 대체공휴일",
    date(2026, 9, 24): "추석 연휴",
    date(2026, 9, 25): "추석",
    date(2026, 9, 26): "추석 연휴",
    date(2026, 10, 3): "개천절",
    date(2026, 10, 5): "개천절 대체공휴일",
    date(2026, 10, 9): "한글날",
    date(2026, 12, 25): "성탄절",
    # 2027
    date(2027, 1, 1): "신정",
    date(2027, 2, 6): "설날 연휴",
    date(2027, 2, 7): "설날",
    date(2027, 2, 8): "설날 연휴",
    date(2027, 2, 9): "설날 대체공휴일",
    date(2027, 3, 1): "삼일절",
    date(2027, 5, 1): "노동절",
    date(2027, 5, 3): "노동절 대체공휴일",
    date(2027, 5, 5): "어린이날",
    date(2027, 5, 13): "부처님오신날",
    date(2027, 6, 6): "현충일",
    date(2027, 7, 17): "제헌절",
    date(2027, 7, 19): "제헌절 대체공휴일",
    date(2027, 8, 15): "광복절",
    date(2027, 8, 16): "광복절 대체공휴일",
    date(2027, 9, 14): "추석 연휴",
    date(2027, 9, 15): "추석",
    date(2027, 9, 16): "추석 연휴",
    date(2027, 10, 3): "개천절",
    date(2027, 10, 4): "개천절 대체공휴일",
    date(2027, 10, 9): "한글날",
    date(2027, 10, 11): "한글날 대체공휴일",
    date(2027, 12, 25): "성탄절",
    date(2027, 12, 27): "성탄절 대체공휴일",
}

# 다음 영업일을 찾을 때 넘겨 보는 날 수. 가장 긴 연휴(주말에 붙은 명절)도 이 안에 끝난다.
_SEARCH_DAYS = 14
# 상담 맥락에 알려 주는 평일 공휴일의 범위. 며칠 전 결제한 주문의 "다음 영업일"도 여기서 읽는다.
NEARBY_BEFORE_DAYS = 7
NEARBY_AFTER_DAYS = 14


def covered(day: date) -> bool:
    return COVERAGE_START <= day <= COVERAGE_END


def closed_reason(day: date) -> str | None:
    """쉬는 날이면 이유(공휴일 이름 또는 요일), 영업일이면 None. 범위 안의 날짜에만 쓴다."""
    if day in HOLIDAYS:
        return HOLIDAYS[day]
    if day.weekday() >= 5:
        return f"{WEEKDAYS[day.weekday()]}요일"
    return None


def is_business_day(day: date) -> bool | None:
    """영업일인지. 달력 범위 밖이면 None(모름)."""
    if not covered(day):
        return None
    return closed_reason(day) is None


def next_business_day(day: date) -> date | None:
    """day 다음에 오는 첫 영업일(day 자신은 세지 않는다). 범위를 벗어나면 None."""
    if not covered(day):
        return None
    for offset in range(1, _SEARCH_DAYS + 1):
        candidate = day + timedelta(days=offset)
        if not covered(candidate):
            return None
        if closed_reason(candidate) is None:
            return candidate
    return None


def nearby_weekday_holidays(day: date) -> list[tuple[date, str]]:
    """day 앞뒤의 평일 공휴일. 주말은 요일만 봐도 쉬는 날이라 넣지 않는다."""
    start = day - timedelta(days=NEARBY_BEFORE_DAYS)
    end = day + timedelta(days=NEARBY_AFTER_DAYS)
    return sorted((d, name) for d, name in HOLIDAYS.items() if start <= d <= end and d.weekday() < 5)


def _short(day: date) -> str:
    return f"{day.month}/{day.day}({WEEKDAYS[day.weekday()]})"


def unknown_line() -> str:
    """다음 영업일을 셀 수 없을 때 주는 줄."""
    return (
        f"영업일: 공휴일 달력이 {COVERAGE_START.year}~{COVERAGE_END.year}년까지만 있어 "
        "다음 영업일이 며칠인지 알 수 없습니다. 날짜나 요일을 세어 말하지 않고 '다음 영업일'이라고만 말합니다."
    )


def business_day_lines(now: datetime) -> list[str]:
    """에이전트와 근거 검사에 함께 주는 줄. 달력 범위 밖이면 날짜를 알 수 없다는 한 줄."""
    today = now.date()
    following = next_business_day(today)
    if following is None:
        return [unknown_line()]
    reason = closed_reason(today)
    status = "오늘은 영업일입니다" if reason is None else f"오늘은 영업일이 아닙니다({reason})"
    lines = [
        f"영업일: {status}. 다음 영업일은 {following.strftime('%Y-%m-%d')} ({WEEKDAYS[following.weekday()]})입니다. "
        "영업일은 주말과 공휴일을 뺀 날입니다."
    ]
    holidays = nearby_weekday_holidays(today)
    if holidays:
        lines.append("가까운 평일 공휴일: " + ", ".join(f"{_short(d)} {name}" for d, name in holidays))
    return lines
