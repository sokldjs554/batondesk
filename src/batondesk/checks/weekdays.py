"""답변에 날짜와 함께 적힌 요일을 달력과 대조한다.

"2026-11-23(일)"처럼 날짜는 근거와 같은데 요일만 틀린 답이 실제 실행에서 나왔고, LLM 판정은 이것을
세 번에 한 번 놓쳤다(docs/evaluation.md 4.4). 날짜의 요일은 계산하면 하나로 정해지므로 모델에 묻지 않고 코드가 본다.

읽는 형식: 2026-11-23(일) · 11/24(화) · 11월 23일(월) · 11월 23일 월요일 · (11/20 금) · (11월 23일, 월요일) · 월요일(11월 23일)
연도가 없으면 오늘과 가장 가까운 해로 읽는다(12월에 말하는 "1/4"은 다음 해다). 그 날짜가 오늘에서 120일 넘게
떨어져 있으면 어느 해인지 확실하지 않으므로 보지 않는다. 오늘을 모르면 연도 없는 날짜는 보지 않는다.

달이 없는 "23일(월)"은 두 가지로 읽는다.
- 같은 문장의 앞에 날짜가 있으면 그 달을 잇는다: "11월 23일(월)~26일(목)"의 26일은 11월 26일이다. 앞 날짜보다 작거나 같은
  날("11월 28일(토)~2일(수)")은 다음 달로 읽되, 같은 달로 읽어도 맞으면 잡지 않는다.
- 앞에 날짜가 없으면 오늘이 든 달과 그 앞뒤 달에서 찾는다. 세 달 어디에서도 그 요일이 아닐 때만 잡는다.
확실할 때만 잡는다: 이 검사가 잡으면 그 답은 막힌다.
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
# 요일은 괄호 안에 있거나("(월)", "(월요일)"), "월요일"처럼 요일까지 쓰였거나, 날짜와 함께 괄호로 닫힐 때("11/20 금)", "11월 23일, 월요일)")만 읽는다.
# "11월 3일 화장품"의 "화"를 요일로 읽지 않기 위해서다.
_WEEKDAY = (
    r"(?:\s*\(\s*(?P<w_paren>[월화수목금토일])(?:요일)?\s*\)|\s*(?P<w_word>[월화수목금토일])요일|\s+(?P<w_close>[월화수목금토일])\)"
    r"|\s*,\s*(?P<w_comma>[월화수목금토일])요일\s*\))"
)
_ANY_DATE = re.compile(_DATE)
_DATE_WITH_WEEKDAY = re.compile(_DATE + _WEEKDAY)
_WEEKDAY_WITH_DATE = re.compile(r"(?P<w_first>[월화수목금토일])요일\s*\(\s*" + _DATE + r"\s*\)")
# 달이 없는 날은 괄호에 든 요일만 읽는다. "주 3일 월요일, 수요일"의 3일은 날짜가 아니다. "매월 1일(월)"처럼 달을 정하지 않은 말도 뺀다.
_DAY_WITH_WEEKDAY = re.compile(r"(?<![\d/.\-월])(?<!월\s)(?P<day>\d{1,2})\s*일\s*\(\s*(?P<w_day>[월화수목금토일])(?:요일)?\s*\)")
_SENTENCE_BREAK = re.compile(r"[.!?]\s|\n")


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


def _resolved(match: re.Match[str], today: datetime | None) -> date | None:
    g = match.groupdict()
    month = g["iso_m"] or g["kr_m"] or g["sl_m"]
    day = g["iso_d"] or g["kr_d"] or g["sl_d"]
    return _resolve(g["iso_y"] or g["kr_y"], int(month), int(day), today)


def _in_month(first: date, offset: int, day: int) -> date | None:
    """first 가 든 달에서 offset 달 떨어진 달의 day 일. 그 달에 그런 날이 없으면 None."""
    months = first.year * 12 + first.month - 1 + offset
    try:
        return date(months // 12, months % 12 + 1, day)
    except ValueError:
        return None


def _monthless_candidates(day: int, anchor: date | None, today: datetime | None) -> list[date]:
    """달 없이 적힌 day 일이 가리킬 수 있는 날짜들. 첫 번째가 가장 그럴듯한 날이다."""
    if anchor is not None:
        offsets = [0] if day > anchor.day else [1, 0]
        base = anchor
    elif today is not None:
        offsets = [0, 1, -1] if day >= today.day else [1, 0, -1]
        base = today.date()
    else:
        return []
    return [found for found in (_in_month(base, offset, day) for offset in offsets) if found is not None]


def check_weekdays(answer: str, today: datetime | None) -> list[WeekdayMismatch]:
    """답변에서 날짜 옆에 적힌 요일이 달력과 다른 곳의 목록."""
    found: list[tuple[int, WeekdayMismatch]] = []
    for pattern in (_DATE_WITH_WEEKDAY, _WEEKDAY_WITH_DATE):
        for match in pattern.finditer(answer):
            g = match.groupdict()
            written = g.get("w_first") or g.get("w_paren") or g.get("w_word") or g.get("w_close") or g.get("w_comma")
            resolved = _resolved(match, today)
            if resolved is None or written is None:
                continue
            actual = WEEKDAYS[resolved.weekday()]
            if actual != written:
                found.append((match.start(), WeekdayMismatch(surface=match.group(0).strip(), day=resolved, written=written, actual=actual)))

    dated = [(match.start(), match.end(), _resolved(match, today)) for match in _ANY_DATE.finditer(answer)]
    for match in _DAY_WITH_WEEKDAY.finditer(answer):
        if any(start <= match.start() < end for start, end, _ in dated):
            continue
        # 같은 문장에서 바로 앞에 나온 날짜가 달을 정한다. 그 날짜를 읽지 못했으면(어느 해인지 모름) 이 날도 보지 않는다.
        before = [
            (end, resolved) for _, end, resolved in dated if end <= match.start() and not _SENTENCE_BREAK.search(answer, end, match.start())
        ]
        if before and before[-1][1] is None:
            continue
        candidates = _monthless_candidates(int(match["day"]), before[-1][1] if before else None, today)
        written = match["w_day"]
        if candidates and all(WEEKDAYS[candidate.weekday()] != written for candidate in candidates):
            day = candidates[0]
            found.append(
                (match.start(), WeekdayMismatch(surface=match.group(0).strip(), day=day, written=written, actual=WEEKDAYS[day.weekday()]))
            )
    return [mismatch for _, mismatch in sorted(found, key=lambda item: item[0])]
