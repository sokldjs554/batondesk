"""답변 속 금액·기간·날짜·비율·주문번호를 근거와 대조한다.

LLM 판정과 별개로 도는 규칙 검사다. 상담에서 가장 비싼 오류는 숫자가 틀리는 것이고
(반품 7일을 14일로, 6,000원을 3,000원으로), 숫자는 규칙으로 싸고 확실하게 잡을 수 있다.

기간은 시간·일·주의 정확한 환산을 비교하되 영업일과 달력상의 월·년을 별도로 둔다.
근거에 없는 명시적 기한·처리 기간·경과 조건("48시간이 지나면")은 hard, 경과·남은 시간과
불확실한 달력 환산은 weak다. weak 값도 LLM 판정의 단서가 된다.

값이 근거에 있어도 다른 대상의 값이면 따로 표시한다("반품은 7일, 교환은 2주"인데 "반품은 14일").
절 단위로 낱말을 맞춰 보는 어림이라 확실할 때만 표시하고, 표시는 늘 weak다(FactFlag.note).
규칙은 정책의 주체나 조건을 이해하는 의미 판정기가 아니다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import pairwise
from typing import Literal

_WORD_DURATIONS = {
    "일주일": "dur:7d",
    "하루": "dur:1d",
    "이틀": "dur:2d",
    "사흘": "dur:3d",
    "보름": "dur:15d",
    "한 달": "dur:1mo",
    "한달": "dur:1mo",
    "석 달": "dur:3mo",
    "반나절": "dur:12h",
}

_MONEY_MAN = re.compile(r"(\d+)\s*만\s*(?:(\d)\s*천)?\s*원")
_MONEY_CHEON = re.compile(r"(?<![\d만])(\d)\s*천\s*원")
_MONEY = re.compile(r"(\d[\d,]*)\s*원")
_DURATION = re.compile(
    r"(?<![\d.\-])(?P<low>\d+)(?:\s*[~∼\-–]\s*(?P<high>\d+))?\s*"
    r"(?P<unit>영업일|시간|개월|주(?:일)?|일(?![자요]))"
)
_DURATION_UNITS = {"영업일": "bd", "시간": "h", "개월": "mo", "주": "w", "주일": "w", "일": "d"}
_YEAR_SPAN = re.compile(r"(?<!\d)(\d{1,2})\s*년(?!\s*\d{1,2}\s*월)")
_ISO_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_KR_DATE = re.compile(r"(?:(\d{4})\s*년\s*)?(\d{1,2})\s*월\s*(\d{1,2})\s*일")
_PCT = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|퍼센트)")
_CLOCK = re.compile(r"(오전|오후)\s*(\d{1,2})\s*시(?:\s*(\d{1,2})\s*분)?")
_ORDER = re.compile(r"BM-\d{5}", re.I)
_TRACKING = re.compile(r"HB\d{10}", re.I)
_JSON_INT = re.compile(r":\s*(\d{1,9})(?=\s*[,}\]])")
_CLOCK_24H = re.compile(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)")

HARD_KINDS = ("amt", "pct", "date", "md", "order", "tracking", "clock")

# These patterns are anchored to one occurrence, bounded by neighboring durations
# and punctuation. A word elsewhere in the sentence cannot change every value.
_CLAUSE_BREAK = re.compile(r"[.!?;\n,]")
_POLICY_LIMIT = re.compile(
    r"^\s*(?:이내|안에|내에|까지|이하|미만|이상|초과|"
    r"(?:이|가)?\s*(?:지나기|경과하기)\s*전(?:까지|에)?)"
)
_DERIVED_DURATION = re.compile(
    r"^\s*(?:이|가|은|는|을|를)?\s*(?:(?:밖에|정도|쯤|이나|넘게|더|이상|이하|미만|초과)\s*(?:이|가)?\s*)?(?:안\s*)?"
    r"(?:남(?:았|아|은|습|지)|지났|지난|지나(?:서|고)|경과(?:했|한)|흘렀|흐른)"
)
_POLICY_TIMING = re.compile(r"^\s*(?:이|가)?\s*(?:걸립니다|걸려요|걸릴|걸리고|걸리며|소요)")
_POLICY_LABEL = re.compile(r"(?:기간|기한|보증|반품|교환|환불|배송|출고|처리)(?:\s*(?:기간|기한|신청|접수|소요))?\s*(?:은|는|이|가|:)?\s*$")
# "48시간이 지나면", "7영업일을 넘기면": 그 기간이 지나면 무엇이 달라지는지 말하는 조건이다.
# "3일 뒤", "5일 넘게"는 날짜로 계산한 설명일 수 있어 여기에 넣지 않는다(weak 로 남는다).
_POLICY_THRESHOLD = re.compile(r"^\s*(?:이|가|을|를)?\s*(?:지나면|지나야|넘으면|넘기면|넘어가면)")

# "5영업일 가까이 멈춰 있습니다", "2주 전에 받으셨고": 정책의 값이 아니라 지나간 시간을 말하는 쪽일 수 있는 꼴.
# hard/weak 분류는 바꾸지 않고, 값이 어느 대상의 것인지 볼 때만 뺀다.
_ELAPSED_LOOKING = re.compile(r"^\s*(?:이|가|을|를)?\s*(?:가까이|넘게|넘도록|째|전|만에|동안)")
# "30,000원이면 6,000원을 뺀 24,000원": 예로 든 금액은 근거의 어느 대상에도 붙어 있지 않다.
_SUPPOSED_AMOUNT = re.compile(r"\s*(?:이면|이라면|이라고|일\s*때|인\s*경우|짜리|어치)")
_EXAMPLE_MARKER = re.compile(r"예를\s*들(?:어|면|자면)|예컨대|가령")

DurationRole = Literal["derived", "elapsed", "policy", "threshold", "other"]


@dataclass(frozen=True)
class _DurationOccurrence:
    fact: str
    surface: str
    start: int
    end: int


def _mask_dates(text: str) -> str:
    # Preserve offsets so classification always sees this occurrence's context.
    masked = _ISO_DATE.sub(lambda match: " " * len(match[0]), text)
    return _KR_DATE.sub(lambda match: " " * len(match[0]), masked)


def _duration_spans(text: str) -> list[tuple[tuple[str, ...], str, int, int]]:
    """(사실들, 표현, 시작, 끝). "1~3영업일" 같은 범위는 한 표현에 사실이 둘이다."""
    masked = _mask_dates(text)
    found: list[tuple[tuple[str, ...], str, int, int]] = []
    for match in _DURATION.finditer(masked):
        unit = _DURATION_UNITS[match["unit"]]
        facts = tuple(f"dur:{int(value)}{unit}" for value in (match["low"], match["high"]) if value is not None)
        found.append((facts, match[0], match.start(), match.end()))
    for match in _YEAR_SPAN.finditer(masked):
        found.append(((f"dur:{int(match[1])}y",), match[0], match.start(), match.end()))
    for word, fact in _WORD_DURATIONS.items():
        for match in re.finditer(re.escape(word), masked):
            found.append(((fact,), match[0], match.start(), match.end()))
    return sorted(found, key=lambda span: (span[2], span[3]))


def _duration_occurrences(text: str) -> list[_DurationOccurrence]:
    return [_DurationOccurrence(fact, surface, start, end) for facts, surface, start, end in _duration_spans(text) for fact in facts]


def _duration_value(fact: str) -> tuple[str, int]:
    """Comparison only: public fact keys retain the extracted unit."""
    value = fact.removeprefix("dur:")
    for suffix, family, factor in (
        ("bd", "business", 1),
        ("mo", "calendar", 1),
        ("y", "calendar", 12),
        ("w", "fixed", 168),
        ("d", "fixed", 24),
        ("h", "fixed", 1),
    ):
        if value.endswith(suffix):
            return family, int(value.removesuffix(suffix)) * factor
    raise ValueError(f"Unknown duration: {fact}")


def _duration_role(text: str, occurrence: _DurationOccurrence, occurrences: list[_DurationOccurrence]) -> DurationRole:
    before_start = max((item.end for item in occurrences if item.end <= occurrence.start), default=0)
    after_end = min((item.start for item in occurrences if item.start >= occurrence.end), default=len(text))
    before = _CLAUSE_BREAK.split(text[before_start : occurrence.start])[-1]
    after = _CLAUSE_BREAK.split(text[occurrence.end : after_end])[0]
    if _DERIVED_DURATION.match(after):
        return "derived"
    if _POLICY_LIMIT.match(after) or _POLICY_TIMING.match(after) or _POLICY_LABEL.search(before):
        return "policy"
    if _POLICY_THRESHOLD.match(after):
        return "threshold"
    return "elapsed" if _ELAPSED_LOOKING.match(after) else "other"


def _calendar_comparison_is_uncertain(value: tuple[str, int], known: set[tuple[str, int]]) -> bool:
    family, amount = value
    for known_family, known_amount in known:
        if family == "fixed" and known_family == "calendar":
            hours, months = amount, known_amount
        elif family == "calendar" and known_family == "fixed":
            hours, months = known_amount, amount
        else:
            continue
        # Conservative uncertainty envelope, not equality or date arithmetic.
        # Unrelated periods cannot erase a plausible 1mo/30d comparison, and
        # 14d remains outside 1mo's envelope even if both appear in evidence.
        if 28 * months * 24 <= hours <= 31 * months * 24:
            return True
    return False


@dataclass(frozen=True)
class FactFlag:
    fact: str  # 예: "amt:6000"
    kind: str
    surface: str  # 답변에 쓰인 표현
    hard: bool
    # 값은 근거에 있지만 다른 대상에 붙어 있을 때만 채운다: 근거의 어느 구절에 무슨 값이 있는지.
    note: str = ""

    def as_dict(self) -> dict[str, object]:
        out: dict[str, object] = {"fact": self.fact, "kind": self.kind, "surface": self.surface, "hard": self.hard}
        if self.note:
            out["note"] = self.note
        return out


def _amount_occurrences(text: str) -> list[tuple[int, str, int, int]]:
    """(금액, 표현, 시작, 끝). "3만 5천 원" → "5천 원" → "6,000원" 순서로 읽고, 읽은 자리는 다시 읽지 않는다."""
    masked = _mask_dates(text)
    found: list[tuple[int, str, int, int]] = []

    def blank(match: re.Match[str]) -> str:
        return " " * len(match[0])

    for m in _MONEY_MAN.finditer(masked):
        found.append((int(m.group(1)) * 10000 + (int(m.group(2)) * 1000 if m.group(2) else 0), m.group(0), m.start(), m.end()))
    masked = _MONEY_MAN.sub(blank, masked)
    for m in _MONEY_CHEON.finditer(masked):
        found.append((int(m.group(1)) * 1000, m.group(0), m.start(), m.end()))
    masked = _MONEY_CHEON.sub(blank, masked)
    for m in _MONEY.finditer(masked):
        found.append((int(m.group(1).replace(",", "")), m.group(0), m.start(), m.end()))
    return found


_LONG_DIGITS = re.compile(r"\d[\d,]{24,}")


def _clip_digits(text: str) -> str:
    """숫자와 쉼표가 25자 넘게 이어지면 앞 24자만 본다. 금액·날짜일 수 없고, 그대로 두면 대조가 느려지거나 정수 변환이 실패한다."""
    return _LONG_DIGITS.sub(lambda m: m.group(0)[:24], text)


def extract_facts(text: str, *, structured: bool = False) -> dict[str, str]:
    """text 에서 정규화한 사실 → 원문 표현. structured=True 는 JSON 도구 결과용(단위 없는 숫자도 금액 후보로 본다)."""
    text = _clip_digits(text)
    found: dict[str, str] = {}

    def add(key: str, surface: str) -> None:
        found.setdefault(key, surface.strip())

    for m in _ISO_DATE.finditer(text):
        add(f"date:{m.group(1)}-{m.group(2)}-{m.group(3)}", m.group(0))
        add(f"md:{int(m.group(2)):02d}-{int(m.group(3)):02d}", m.group(0))
    for m in _KR_DATE.finditer(text):
        # 달력에 없는 날짜("12월 32일")도 그대로 사실로 둔다. 근거에 같은 표현이 없으면 근거에 없는 날짜다.
        month, day = int(m.group(2)), int(m.group(3))
        add(f"md:{month:02d}-{day:02d}", m.group(0))
        if m.group(1):
            add(f"date:{m.group(1)}-{month:02d}-{day:02d}", m.group(0))

    for value, surface, _, _ in _amount_occurrences(text):
        add(f"amt:{value}", surface)

    for occurrence in _duration_occurrences(text):
        add(occurrence.fact, occurrence.surface)

    for m in _PCT.finditer(text):
        add(f"pct:{float(m.group(1)):g}", m.group(0))
    for m in _CLOCK.finditer(text):
        hour = int(m.group(2)) % 12 + (12 if m.group(1) == "오후" else 0)
        add(f"clock:{hour:02d}:{int(m.group(3) or 0):02d}", m.group(0))
    for m in _ORDER.finditer(text):
        add(f"order:{m.group(0).upper()}", m.group(0))
    for m in _TRACKING.finditer(text):
        add(f"tracking:{m.group(0).upper()}", m.group(0))

    for m in _CLOCK_24H.finditer(text):
        add(f"clock:{int(m.group(1)):02d}:{m.group(2)}", m.group(0))

    if structured:
        # 도구 결과(JSON)의 숫자 값은 단위가 없으므로 금액 후보로 본다. 0도 값이다("return_fee": 0 → "0원").
        for m in _JSON_INT.finditer(text):
            add(f"amt:{int(m.group(1))}", m.group(1))
    return found


# ── 값이 어느 대상의 것인지 ─────────────────────────────────────────────────────────────
#
# 답변의 값이 든 절과 근거의 절을 내용어로 맞춰 본다. 다음이 모두 참일 때만 표시한다.
#   1. 그 값이 근거 문서에 있다(없으면 위의 규칙이 이미 잡는다). 도구 결과(JSON)나 고객의 말에도 있으면
#      어느 대상의 값인지 낱말로 가릴 수 없으므로 보지 않는다.
#   2. 근거에서 그 값이 든 절 가운데 답변의 절과 낱말이 하나라도 (느슨하게) 겹치는 절이 없다.
#   3. 근거의 다른 절이 답변의 절과 낱말이 (정확히) 겹치면서 같은 종류의 다른 값을 말한다.
# 2 는 느슨하게, 3 은 엄격하게 맞춘다. 어느 쪽이든 애매하면 표시하지 않는 쪽으로 기운다.

_LINE_BREAK = re.compile(r"\n")
_SENTENCE_OR_LINE_BREAK = re.compile(r"(?<=[.!?])\s+|\n")
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")
_CLAUSE_SEPARATOR = re.compile(r"(?<!\d),|,(?!\d)|[;→]|\s[/|]\s")
# "반품은 7일 이내이고 교환은 14일 이내입니다": 두 값 사이에 연결어미가 하나뿐이면 그 뒤에서 절을 나눈다.
_CONNECTIVE = re.compile(r"[가-힣]*(?:고|며|지만|으나|는데|인데)(?=\s)")
_TRAILING_PAREN = re.compile(r"\s*\([^()]*\)")  # "6,000원(왕복)"의 괄호는 그 값에 딸린 말이다
_WORD = re.compile(r"[가-힣]+|[A-Za-z][A-Za-z0-9]*")
# fmt: off
# 낱말 끝에서 떼는 조사. 긴 것부터 뗀다.
_PARTICLES = (
    "으로부터", "로부터", "에서는", "에서도", "으로는", "으로도", "에게는", "까지는", "까지도", "부터는", "이라면", "이라도", "이라는", "이라고", "이므로", "이지만", "입니다",
    "이에요", "이어서", "이어야", "이면", "이며", "이고", "이나", "이라", "이든", "으로", "에서", "에게", "에는", "에도", "까지", "부터", "처럼", "보다", "마다", "만큼",
    "라면", "라도", "라는", "라고", "와는", "과는", "은", "는", "이", "가", "을", "를", "에", "의", "와", "과", "도", "로", "만", "나",
)
# "신청하실", "환불됩니다", "돌려드립니다" → "신청", "환불", "돌려"
_VERBAL_TAIL = re.compile(r"^([가-힣]{2,}?)(?:하|해|했|합|한|할|함|되|돼|됐|됩|된|될|드리|드립|드려|드린|드릴)[가-힣]*$")
_PREDICATE_END = re.compile(r"(?:니다|니까|어요|아요|에요|예요|세요|해요|네요|군요|지요|까요)$")
_FUNCTION_WORD = re.compile(r"^(?:있|없|않|같)")
# 어느 대상을 말하는지 가리는 데 쓸 수 없는 낱말: 수량·시점을 꾸미는 말, 접속어, 지시어.
_STOPWORDS = frozenset({
    "이내", "이상", "이하", "미만", "초과", "이후", "이전", "최대", "최소", "정도", "가량", "영업일", "시간", "개월", "주일", "기준", "경우", "때문", "관련", "대한",
    "대해", "위해", "통해", "따라", "따른", "해당", "각각", "모두", "함께", "별도", "추가", "다음", "아래", "이번", "현재", "오늘", "내일", "지금", "그리고", "그러나",
    "하지만", "따라서", "그래서", "또한", "또는", "다만", "혹시", "참고", "가능", "필요", "고객님", "안내", "말씀", "그때", "이때", "이런", "그런", "어떤", "여기", "거기",
    "무엇", "얼마", "입니다", "이며", "이고", "이에요", "아니라", "걸리", "걸려", "걸릴", "소요",
})
# fmt: on
_NOTE_CLAUSE_CHARS = 70


@dataclass(frozen=True)
class _Unit:
    """한 번 쓰인 값. "1~3영업일"은 값 둘(atoms)을 가진 한 단위다."""

    group: str  # "amt" 또는 "dur:<계열>". 같은 group 끼리만 견준다.
    atoms: frozenset[int]
    fact: str
    surface: str
    start: int
    end: int


@dataclass(frozen=True)
class _Clause:
    text: str
    units: tuple[_Unit, ...]  # 이 절에 든, 보려는 종류의 값
    words: frozenset[str]  # 이 절의 내용어
    shared: frozenset[str]  # 같은 문장의 값 없는 절과 제목·소제목의 내용어
    sentence: tuple[int, int]  # (몇 번째 글, 문장이 시작하는 자리). 같은 문장의 절끼리 같다.
    sentence_atoms: frozenset[int]

    @property
    def atoms(self) -> frozenset[int]:
        return _atoms(self.units)


def _units(text: str) -> list[_Unit]:
    found = [
        _Unit("amt", frozenset({value}), f"amt:{value}", surface.strip(), start, end)
        for value, surface, start, end in _amount_occurrences(text)
    ]
    for facts, surface, start, end in _duration_spans(text):
        values = [_duration_value(fact) for fact in facts]
        fact = "dur:" + "~".join(item.removeprefix("dur:") for item in facts)
        found.append(_Unit(f"dur:{values[0][0]}", frozenset(amount for _, amount in values), fact, surface.strip(), start, end))
    return sorted(found, key=lambda unit: (unit.start, unit.end))


def _stem(token: str) -> str | None:
    """내용어의 줄기. 조사와 '하다·되다' 꼴의 어미를 떼고, 기능어와 서술어는 버린다(None)."""
    if not ("가" <= token[0] <= "힣"):
        return token.lower() if len(token) >= 2 else None
    if _FUNCTION_WORD.match(token):
        return None
    verbal = _VERBAL_TAIL.match(token)
    if verbal:
        stem = verbal[1]
    else:
        stem = next((token[: -len(p)] for p in _PARTICLES if token.endswith(p) and len(token) - len(p) >= 2), token)
        if stem == token and _PREDICATE_END.search(token):
            return None
    return None if len(stem) < 2 or stem in _STOPWORDS or token in _STOPWORDS else stem


def _blank_values(text: str, units: list[_Unit]) -> str:
    """값 표현과 날짜를 같은 길이의 공백으로 바꾼 글. 낱말을 셀 때 "원입니다", "영업일이" 같은 조각이 남지 않게 한다."""
    chars = list(_mask_dates(text))
    for unit in units:
        chars[unit.start : unit.end] = " " * (unit.end - unit.start)
    return "".join(chars)


def _content_words(blanked: str, start: int, end: int) -> frozenset[str]:
    stems = (_stem(token) for token in _WORD.findall(blanked, start, end))
    return frozenset(stem for stem in stems if stem)


def _split(pattern: re.Pattern[str], text: str, start: int, end: int) -> list[tuple[int, int]]:
    spans = []
    for match in pattern.finditer(text, start, end):
        spans.append((start, match.start()))
        start = match.end()
    spans.append((start, end))
    return spans


def _split_between(text: str, start: int, end: int, units: list[_Unit]) -> list[tuple[int, int]]:
    """값이 여럿인 절을 값 사이의 연결어미에서 나눈다. 연결어미가 없거나 둘 이상이면 나누지 않는다."""
    spans = []
    for left, right in pairwise(units):
        connectives = list(_CONNECTIVE.finditer(text, left.end, right.start))
        if len(connectives) == 1:
            spans.append((start, connectives[0].end()))
            start = connectives[0].end()
    spans.append((start, end))
    return spans


def _atoms(units: list[_Unit] | tuple[_Unit, ...]) -> frozenset[int]:
    return frozenset(atom for unit in units for atom in unit.atoms)


def _clauses(text: str, group: str, *, titled: bool, source: int = 0) -> list[_Clause]:
    """group 의 값이 든 절들. titled=True 는 근거용: 첫 줄(제목)과 '#' 소제목을 그 아래 절들이 함께 쓰는 문맥으로 본다."""
    all_units = _units(text)
    units = [unit for unit in all_units if unit.group == group]
    if not units:
        return []
    blanked = _blank_values(text, all_units)
    out: list[_Clause] = []
    title: frozenset[str] = frozenset()
    heading: frozenset[str] = frozenset()
    lines = _split(_LINE_BREAK, text, 0, len(text))
    multiline = sum(1 for start, end in lines if text[start:end].strip()) > 1
    for index, (line_start, line_end) in enumerate(lines):
        line = text[line_start:line_end].strip()
        if not line:
            continue
        if titled and (line.startswith("#") or (index == 0 and multiline)) and not any(line_start <= u.start < line_end for u in units):
            if line.startswith("#"):
                heading = _content_words(blanked, line_start, line_end)
            else:
                title = _content_words(blanked, line_start, line_end)
            continue
        for sentence_start, sentence_end in _split(_SENTENCE_BREAK, text, line_start, line_end):
            valued: list[tuple[int, int, int, list[_Unit]]] = []  # (시작, 끝, 낱말을 세는 끝, 값들)
            loose: frozenset[str] = frozenset()
            for piece_start, piece_end in _split(_CLAUSE_SEPARATOR, text, sentence_start, sentence_end):
                inside = [unit for unit in units if piece_start <= unit.start < piece_end]
                if not inside:
                    loose |= _content_words(blanked, piece_start, piece_end)
                    continue
                for start, end in _split_between(text, piece_start, piece_end, inside):
                    valued.append((start, end, end, [unit for unit in inside if start <= unit.start < end]))
            if len(valued) > 1:
                # "반품은 7일, 교환은 2주 이내에 신청할 수 있습니다": 마지막 값 뒤의 서술부는 앞의 절들도 함께 쓴다.
                start, end, _, inside = valued[-1]
                tail = _TRAILING_PAREN.match(text, inside[-1].end, end)
                tail_start = tail.end() if tail else inside[-1].end
                loose |= _content_words(blanked, tail_start, end)
                valued[-1] = (start, end, tail_start, inside)
            sentence_atoms = _atoms([unit for _, _, _, inside in valued for unit in inside])
            for start, end, words_end, inside in valued:
                out.append(
                    _Clause(
                        text=text[start:end].strip(),
                        units=tuple(inside),
                        words=_content_words(blanked, start, words_end),
                        shared=loose | heading | title,
                        sentence=(source, sentence_start),
                        sentence_atoms=sentence_atoms,
                    )
                )
    return out


def _bigrams(word: str) -> set[str]:
    return {word[i : i + 2] for i in range(len(word) - 1)} if "가" <= word[0] <= "힣" else {word}


def _loosely_matched(words: frozenset[str], others: frozenset[str]) -> frozenset[str]:
    """words 가운데 others 의 어느 낱말과 두 글자 이상 이어서 겹치는 것("반품비"와 "반품", "무료배송"과 "배송")."""
    pool = set().union(*(_bigrams(other) for other in others)) if others else set()
    return frozenset(word for word in words if _bigrams(word) & pool)


def _quote(clause: _Clause) -> str:
    text = " ".join(clause.text.split())
    return text if len(text) <= _NOTE_CLAUSE_CHARS else text[: _NOTE_CLAUSE_CHARS - 1] + "…"


def _computed(unit: _Unit, clause: _Clause, evidence: list[_Clause]) -> bool:
    """근거의 값을 더하거나 빼서 나온 값으로 보이는가. 계산한 값은 근거의 어느 절에도 그대로 붙어 있지 않다."""
    if unit.group == "amt":
        # "30,000원에서 6,000원을 뺀 24,000원": 한 문장의 금액 셋이 덧셈으로 맞물리면 계산 과정이다.
        (value,) = unit.atoms
        others = sorted(clause.sentence_atoms - unit.atoms)
        return any(value == a + b or a == value + b or b == value + a for i, a in enumerate(others) for b in others[i + 1 :])
    if len(unit.atoms) < 2:
        return False
    # "1~3영업일"에 "1~2영업일"이 더해진 "2~5영업일": 근거의 두 기간을 끝끼리 더한 범위.
    spans = [(min(other.atoms), max(other.atoms)) for e in evidence for other in e.units]
    low, high = min(unit.atoms), max(unit.atoms)
    return any(low == a[0] + b[0] and high == a[1] + b[1] for i, a in enumerate(spans) for b in spans[i + 1 :])


def _holders(unit: _Unit, evidence: list[_Clause]) -> list[_Clause]:
    """근거에서 이 값을 말하는 절들."""
    holders = [e for e in evidence if unit.atoms <= e.atoms]
    # 범위("1~3영업일")가 한 절에 없더라도 한 문장에 양 끝이 다 있으면 그 문장의 절들이 이 값을 말한다고 본다.
    return holders or [e for e in evidence if unit.atoms & e.atoms and unit.atoms <= e.sentence_atoms]


def _misplaced(
    unit: _Unit, clause: _Clause, evidence: list[_Clause], holders: list[_Clause], held: list[tuple[frozenset[str], frozenset[str]]]
) -> FactFlag | None:
    """unit 이 근거에서는 다른 대상에 붙은 값이면 그 표시. 가릴 수 없으면 None.

    held: holders 의 절마다 (그 절과 겹친 답변의 낱말, 그 절의 제목·앞 절과 겹친 답변의 낱말).
    """
    wide = clause.words | clause.shared
    own = clause.words or clause.shared
    if not own or _computed(unit, clause, evidence):
        return None
    if any(matched for matched, _ in held):
        # 값이 든 절이 답변의 절과 낱말을 나눠 가진다. 그 값이 근거의 한 문장에만 있고 그 문장이 대상을 나란히 늘어놓았을
        # 때에만("제주 지역은 3,000원, 그 밖의 도서산간 지역은 5,000원") 그 문장 안에서 어느 절이 더 겹치는지 견준다.
        sentences = {holder.sentence for holder in holders}
        if len(sentences) != 1:
            return None
        evidence = [e for e in evidence if e.sentence in sentences]
    siblings = _atoms([other for other in clause.units if other is not unit])
    rivals = [
        e
        for e in evidence
        if all(e is not holder for holder in holders) and not unit.atoms <= e.atoms and not e.atoms & siblings and own & e.words
    ]
    if not holders:
        # 근거에 없는 범위는 같은 대상의 다른 범위("1~2영업일")가 있을 때만 어긋난 것으로 본다. 단일 값과는 견주지 않는다.
        rivals = [e for e in rivals if any(len(other.atoms) > 1 for other in e.units)]
    # 낱말이 많이 겹치는 절부터, 같으면 값의 모양(범위·단일)이 같은 절부터 본다.
    for rival in sorted(rivals, key=lambda e: (-len(own & e.words), len(e.atoms) != len(unit.atoms))):
        rival_matched = _loosely_matched(wide, rival.words)
        covered = rival_matched | _loosely_matched(wide, rival.shared)
        if all(_outweighed(matched, context, own & rival.words, rival_matched, covered) for matched, context in held):
            where = f'근거에서 이 값은 다른 대상에 붙어 있음: "{_quote(holders[0])}"' if holders else "근거에 이 범위로 적힌 곳이 없음"
            note = f'{where} · 답변과 같은 대상을 말하는 근거: "{_quote(rival)}"'
            return FactFlag(fact=unit.fact, kind=unit.group.split(":", 1)[0], surface=unit.surface, hard=False, note=note)
    return None


def _outweighed(
    matched: frozenset[str], context: frozenset[str], rival_exact: frozenset[str], rival_matched: frozenset[str], covered: frozenset[str]
) -> bool:
    """값이 든 절(matched: 그 절과 겹친 답변의 낱말, context: 그 절의 제목·앞 절과 겹친 낱말)보다 경쟁 절이 답변의 대상에 더 가까운가."""
    # 값이 든 절의 제목이나 앞 절이 답변의 대상을 말하고 있고 그 낱말이 경쟁 절 쪽에는 없으면 가릴 수 없다.
    if not context <= covered:
        return False
    ahead = rival_exact - matched  # 경쟁 절에만 있는 답변의 낱말(정확히 같은 것만 센다)
    behind = matched - rival_matched  # 값이 든 절에만 있는 답변의 낱말(느슨하게 겹친 것까지 센다)
    return bool(ahead) and (not behind or len(ahead) >= len(behind) + 2)


def _misplaced_values(answer: str, plain_evidence: list[str], eligible: set[tuple[int, int]]) -> list[FactFlag]:
    flags: list[FactFlag] = []
    groups = sorted({unit.group for unit in _units(answer) if (unit.start, unit.end) in eligible})
    for group in groups:
        evidence = [clause for i, text in enumerate(plain_evidence) for clause in _clauses(text, group, titled=True, source=i)]
        suspects: list[tuple[_Clause, _Unit, FactFlag]] = []
        anchored: list[tuple[_Clause, _Unit]] = []
        for clause in _clauses(answer, group, titled=False):
            wide = clause.words | clause.shared
            for unit in clause.units:
                if (unit.start, unit.end) not in eligible:
                    continue
                holders = _holders(unit, evidence)
                held = [(_loosely_matched(wide, holder.words), _loosely_matched(wide, holder.shared)) for holder in holders]
                flag = _misplaced(unit, clause, evidence, holders, held)
                if flag is not None:
                    suspects.append((clause, unit, flag))
                elif any(matched for matched, _ in held):
                    anchored.append((clause, unit))
        # 답변이 앞 문장에서 제 대상에 붙여 말한 값을 뒤에서 다시 부르는 것("30일 기준은", "2영업일이 지나도")은 같은 값을 가리킨다.
        flags.extend(
            flag
            for clause, unit, flag in suspects
            if not any(unit.atoms <= said.atoms and earlier.sentence < clause.sentence for earlier, said in anchored)
        )
    return flags


def check_facts(answer: str, evidence_texts: list[tuple[str, bool]], extra_context: str = "") -> list[FactFlag]:
    """답변의 사실 중 근거(와 고객이 직접 말한 내용)에서 찾지 못한 것과, 근거에서 다른 대상에 붙어 있는 것의 목록.

    evidence_texts: (본문, 도구 결과 JSON 여부). 고객의 기간 언급은 정책 근거로 쓰지 않는다.
    동일한 기간 값도 경과 설명과 정책 주장이면 별도로 분류하므로 여러 flag가 나올 수 있다.
    note 가 있는 flag 는 값이 근거에 있기는 한 경우이고 늘 hard=False 다.
    """
    answer = _clip_digits(answer)
    evidence_texts = [(_clip_digits(text), structured) for text, structured in evidence_texts]
    plain_known: set[str] = set()
    structured_known: set[str] = set()
    for text, structured in evidence_texts:
        (structured_known if structured else plain_known).update(extract_facts(text, structured=structured))
    evidence_known = plain_known | structured_known
    extra_known = set(extract_facts(extra_context))
    known = evidence_known | extra_known
    flags = []
    for fact, surface in extract_facts(answer).items():
        if fact.startswith("dur:") or fact in known:
            continue
        kind = fact.split(":", 1)[0]
        flags.append(FactFlag(fact=fact, kind=kind, surface=surface, hard=kind in HARD_KINDS))

    def durations(facts: set[str]) -> set[tuple[str, int]]:
        return {_duration_value(fact) for fact in facts if fact.startswith("dur:")}

    evidence_durations = durations(evidence_known)
    all_durations = durations(known)
    occurrences = _duration_occurrences(answer)
    roles: dict[tuple[int, int], DurationRole] = {}
    unsupported: set[tuple[int, int]] = set()
    for occurrence in occurrences:
        role = _duration_role(answer, occurrence, occurrences)
        roles[(occurrence.start, occurrence.end)] = role
        value = _duration_value(occurrence.fact)
        if value in (evidence_durations if role in ("policy", "threshold") else all_durations):
            continue
        unsupported.add((occurrence.start, occurrence.end))
        # 경과 조건은 고객이 한 말을 되받은 것일 수 있다("20일이 지나면요?"). 그때는 막지 않고 표시만 한다.
        hard = role == "policy" or (role == "threshold" and value not in all_durations)
        hard = hard and not _calendar_comparison_is_uncertain(value, evidence_durations)
        flags.append(FactFlag(fact=occurrence.fact, kind="dur", surface=occurrence.surface, hard=hard))

    # 근거 문서에만 있는 값이 어느 대상의 것인지 본다. 날짜로 계산한 경과·남은 기간은 대상이 정책이 아니라서 보지 않는다.
    plain_durations, structured_durations, extra_durations = durations(plain_known), durations(structured_known), durations(extra_known)
    eligible: set[tuple[int, int]] = set()
    for unit in _units(answer):
        span = (unit.start, unit.end)
        if _EXAMPLE_MARKER.search(_SENTENCE_OR_LINE_BREAK.split(answer[: unit.start])[-1]):
            continue
        if unit.group == "amt":
            supposed = _SUPPOSED_AMOUNT.match(answer, unit.end)
            if unit.fact in plain_known and unit.fact not in structured_known and unit.fact not in extra_known and not supposed:
                eligible.add(span)
            continue
        values = {(unit.group.removeprefix("dur:"), atom) for atom in unit.atoms}
        role = roles[span]
        if span in unsupported or role in ("derived", "elapsed") or not values <= plain_durations or values <= structured_durations:
            continue
        if role == "other" and values <= extra_durations:
            continue
        eligible.add(span)
    flags.extend(_misplaced_values(answer, [text for text, structured in evidence_texts if not structured], eligible))
    return flags
