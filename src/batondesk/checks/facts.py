"""답변 속 금액·기간·날짜·비율·주문번호를 근거와 대조한다.

LLM 판정과 별개로 도는 규칙 검사다. 상담에서 가장 비싼 오류는 숫자가 틀리는 것이고
(반품 7일을 14일로, 6,000원을 3,000원으로), 숫자는 규칙으로 싸고 확실하게 잡을 수 있다.

기간은 시간·일·주의 정확한 환산을 비교하되 영업일과 달력상의 월·년을 별도로 둔다.
근거에 없는 명시적 기한·처리 기간은 hard, 경과·남은 시간과 불확실한 달력 환산은 weak다.
weak 값도 LLM 판정의 단서가 된다. 규칙은 정책의 주체나 조건을 연결하는 의미 판정기가 아니다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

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


@dataclass(frozen=True)
class _DurationOccurrence:
    fact: str
    surface: str
    start: int
    end: int


def _duration_occurrences(text: str) -> list[_DurationOccurrence]:
    # Preserve offsets so classification always sees this occurrence's context.
    masked = _ISO_DATE.sub(lambda match: " " * len(match[0]), text)
    masked = _KR_DATE.sub(lambda match: " " * len(match[0]), masked)
    found = []
    for match in _DURATION.finditer(masked):
        unit = _DURATION_UNITS[match["unit"]]
        for value in (match["low"], match["high"]):
            if value is not None:
                found.append(_DurationOccurrence(f"dur:{int(value)}{unit}", match[0], match.start(), match.end()))
    for match in _YEAR_SPAN.finditer(masked):
        found.append(_DurationOccurrence(f"dur:{int(match[1])}y", match[0], match.start(), match.end()))
    for word, fact in _WORD_DURATIONS.items():
        for match in re.finditer(re.escape(word), masked):
            found.append(_DurationOccurrence(fact, match[0], match.start(), match.end()))
    return sorted(found, key=lambda occurrence: (occurrence.start, occurrence.end))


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


def _is_policy_duration(text: str, occurrence: _DurationOccurrence, occurrences: list[_DurationOccurrence]) -> bool:
    before_start = max((item.end for item in occurrences if item.end <= occurrence.start), default=0)
    after_end = min((item.start for item in occurrences if item.start >= occurrence.end), default=len(text))
    before = _CLAUSE_BREAK.split(text[before_start : occurrence.start])[-1]
    after = _CLAUSE_BREAK.split(text[occurrence.end : after_end])[0]
    if _DERIVED_DURATION.match(after):
        return False
    if _POLICY_LIMIT.match(after):
        return True
    return bool(_POLICY_TIMING.match(after) or _POLICY_LABEL.search(before))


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

    def as_dict(self) -> dict[str, object]:
        return {"fact": self.fact, "kind": self.kind, "surface": self.surface, "hard": self.hard}


def extract_facts(text: str, *, structured: bool = False) -> dict[str, str]:
    """text 에서 정규화한 사실 → 원문 표현. structured=True 는 JSON 도구 결과용(단위 없는 숫자도 금액 후보로 본다)."""
    found: dict[str, str] = {}

    def add(key: str, surface: str) -> None:
        found.setdefault(key, surface.strip())

    masked = text
    for m in _ISO_DATE.finditer(text):
        add(f"date:{m.group(1)}-{m.group(2)}-{m.group(3)}", m.group(0))
        add(f"md:{int(m.group(2)):02d}-{int(m.group(3)):02d}", m.group(0))
    for m in _KR_DATE.finditer(text):
        month, day = int(m.group(2)), int(m.group(3))
        if 1 <= month <= 12 and 1 <= day <= 31:
            add(f"md:{month:02d}-{day:02d}", m.group(0))
            if m.group(1):
                add(f"date:{m.group(1)}-{month:02d}-{day:02d}", m.group(0))
    masked = _ISO_DATE.sub(" ", masked)
    masked = _KR_DATE.sub(" ", masked)

    for m in _MONEY_MAN.finditer(masked):
        value = int(m.group(1)) * 10000 + (int(m.group(2)) * 1000 if m.group(2) else 0)
        add(f"amt:{value}", m.group(0))
    masked = _MONEY_MAN.sub(" ", masked)
    for m in _MONEY_CHEON.finditer(masked):
        add(f"amt:{int(m.group(1)) * 1000}", m.group(0))
    masked = _MONEY_CHEON.sub(" ", masked)
    for m in _MONEY.finditer(masked):
        add(f"amt:{int(m.group(1).replace(',', ''))}", m.group(0))
    masked = _MONEY.sub(" ", masked)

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


def check_facts(answer: str, evidence_texts: list[tuple[str, bool]], extra_context: str = "") -> list[FactFlag]:
    """답변의 사실 중 근거(와 고객이 직접 말한 내용)에서 찾지 못한 것의 목록.

    evidence_texts: (본문, 도구 결과 JSON 여부). 고객의 기간 언급은 정책 근거로 쓰지 않는다.
    동일한 기간 값도 경과 설명과 정책 주장이면 별도로 분류하므로 여러 flag가 나올 수 있다.
    """
    evidence_known: set[str] = set()
    for text, structured in evidence_texts:
        evidence_known.update(extract_facts(text, structured=structured))
    known = evidence_known | set(extract_facts(extra_context))
    flags = []
    for fact, surface in extract_facts(answer).items():
        if fact.startswith("dur:") or fact in known:
            continue
        kind = fact.split(":", 1)[0]
        flags.append(FactFlag(fact=fact, kind=kind, surface=surface, hard=kind in HARD_KINDS))

    evidence_durations = {_duration_value(fact) for fact in evidence_known if fact.startswith("dur:")}
    all_durations = {_duration_value(fact) for fact in known if fact.startswith("dur:")}
    occurrences = _duration_occurrences(answer)
    for occurrence in occurrences:
        policy = _is_policy_duration(answer, occurrence, occurrences)
        value = _duration_value(occurrence.fact)
        supported = evidence_durations if policy else all_durations
        if value in supported:
            continue
        hard = policy and not _calendar_comparison_is_uncertain(value, evidence_durations)
        flags.append(FactFlag(fact=occurrence.fact, kind="dur", surface=occurrence.surface, hard=hard))
    return flags
