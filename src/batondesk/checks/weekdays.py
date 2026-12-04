"""답변에 날짜와 함께 적힌 요일을 달력과 대조한다.

"2026-11-23(일)"처럼 날짜는 근거와 같은데 요일만 틀린 답이 실제 실행에서 나왔고, LLM 판정은 이것을
세 번에 한 번 놓쳤다(docs/evaluation.md 4.4). 날짜의 요일은 계산하면 하나로 정해지므로 모델에 묻지 않고 코드가 본다.

읽는 형식: 2026-11-23(일) · 11/24(화) · 11월 23일(월) · 11월 23일 월요일 · (11/20 금)
연도가 없으면 오늘과 가장 가까운 해로 읽는다(12월에 말하는 "1/4"은 다음 해다). 그 날짜가 오늘에서 120일 넘게
떨어져 있으면 어느 해인지 확실하지 않으므로 보지 않는다. 오늘을 모르면 연도 없는 날짜는 보지 않는다.
"23일(월)"처럼 달이 없는 표현도 보지 않는다. 확실할 때만 잡는다: 이 검사가 잡으면 그 답은 막힌다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

WEEKDAYS = "월화수목금토일"
YEARLESS_WINDOW_DAYS = 120

_DATE = (
    r"(?:(?P<iso_y>\d{4})-(?P<iso_m>\d{2})-(?P<iso_d>\d{2})"
    r"|(?:(?P<kr_y>\d{4})\s*년\s*)?(?P<kr_m>\d{1,2})\s*월\s*(?P<kr_d>\d{1,2})\s*일"
    r"|(?<![\d/.])(?P<sl_m>\d{1,2})/(?P<sl_d>\d{1,2})(?![\d/]))"
)
# 요일은 괄호 안에 있거나("(월)", "(월요일)"), "월요일"처럼 요일까지 쓰였거나, 날짜와 함께 괄호로 닫힐 때("11/20 금)")만 읽는다.
# "11월 3일 화장품"의 "화"를 요일로 읽지 않기 위해서다.
_WEEKDAY = r"(?:\s*\(\s*(?P<w_paren>[월화수목금토일])(?:요일)?\s*\)|\s*(?P<w_word>[월화수목금토일])요일|\s+(?P<w_close>[월화수목금토일])\))"
_DATE_WITH_WEEKDAY = re.compile(_DATE + _WEEKDAY)


@dataclass(frozen=True)
class WeekdayMismatch:
    surface: str  # 답변에 쓰인 표현. 예: "2026-11-23(일)"
    day: date
    written: str  # 답변이 쓴 요일 한 글자
    actual: str  # 달력의 요일 한 글자

    @property
    def explanation(self) -> str:
        return f"달력으로는 {self.day.year}년 {self.day.month}월 {self.day.day}일이 {self.actual}요일입니다"


def _resolve(year: str | None, month: int, day: int, today: datetime | None) -> date | None:
    if year is not None:
        candidates = [int(year)]
    elif today is not None:
        candidates = [today.year - 1, today.year, today.year + 1]
    else:
        return None
    found = []
    for y in candidates:
        try:
            found.append(date(y, month, day))
        except ValueError:
            continue
    if not found:
        return None
    if year is not None or today is None:
        return found[0]
    nearest = min(found, key=lambda d: abs((d - today.date()).days))
    return nearest if abs((nearest - today.date()).days) <= YEARLESS_WINDOW_DAYS else None


def check_weekdays(answer: str, today: datetime | None) -> list[WeekdayMismatch]:
    """답변에서 날짜 옆에 적힌 요일이 달력과 다른 곳의 목록."""
    out: list[WeekdayMismatch] = []
    for match in _DATE_WITH_WEEKDAY.finditer(answer):
        g = match.groupdict()
        year = g["iso_y"] or g["kr_y"]
        month = g["iso_m"] or g["kr_m"] or g["sl_m"]
        day = g["iso_d"] or g["kr_d"] or g["sl_d"]
        written = g["w_paren"] or g["w_word"] or g["w_close"]
        resolved = _resolve(year, int(month), int(day), today)
        if resolved is None:
            continue
        actual = WEEKDAYS[resolved.weekday()]
        if actual != written:
            out.append(WeekdayMismatch(surface=match.group(0).strip(), day=resolved, written=written, actual=actual))
    return out
