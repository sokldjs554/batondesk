"""문항이 선택한 좁은 응답 계약. 의미 전체를 판정하는 자연어 채점기는 아니다.

금액은 원화 정수, 아라비아 숫자·한글 수사·만/천 혼용을 읽는다. 문항에 선언하지
않은 금액은 통과시키지 않는다. 기간·확인 질문도 아래에 명시한 표현만 지원하며,
지원하지 않는 올바른 표현은 원문을 보고 사람이 검토해야 한다.
"""

from __future__ import annotations

import re
from decimal import Decimal

from batondesk.evals.data import Expect, MoneyExpect

_DIGITS = {char: value for value, char in enumerate("영일이삼사오육칠팔구")}
_SMALL_UNITS = {"십": 10, "백": 100, "천": 1000}
_LARGE_UNITS = {"만": 10000, "억": 100000000}
_ARABIC_NUM = r"\d[\d,]*(?:\.\d+)?"
_HANGUL_NUM = r"[영일이삼사오육칠팔구십백천만억]"
_NUM_PART = rf"(?:{_ARABIC_NUM}|{_HANGUL_NUM})"
# 한글 수사로 시작하는 금액은 바로 앞 글자가 한글이면 읽지 않는다. "금액이 1,000원", "적립금만 1,000원",
# "카드사 1,000원"의 조사·명사 끝 글자(이·만·사)를 수사(2·10000·4)로 읽으면 "이 1,000"이 되어 해석하지 못한
# 금액으로 떨어진다(개발용 A-D-CU-05 가 맞는 답으로 두 번 떨어졌다). 대신 "약삼만원"처럼 한글에 붙여 쓴
# 한글 금액은 읽지 못한다.
_WON = re.compile(rf"(?<![\dA-Za-z.,])(?P<number>(?:{_ARABIC_NUM}|(?<![가-힣]){_HANGUL_NUM})(?:\s*{_NUM_PART})*)\s*원")
_NUMBER_PARTS = re.compile(_NUM_PART)
_BARE_NUMBER = re.compile(r"(?<![\dA-Za-z.,])\d[\d,]*(?:\.\d+)?(?![\dA-Za-z.,])")
_NON_MONEY_ID = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{1,6}-\d+(?!\d)|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}")
_OTHER_UNIT = re.compile(r"\s*(?:영업일|일|시간|개월|월|년|개|번|건|cm|mm|%)")
_NEGATED_AMOUNT = re.compile(r"^(?:이|은|는)?(?:아니라|아닙니다)")
_RANGE = re.compile(r"(?<![\d.])(\d+)~(\d+)영업일|영업일(?:기준(?:으로)?|로|은|는)?(\d+)~(\d+)일")
_IDENTITY = r"(?:본인|신원)(?:확인|인증)"


def _won_value(token: str) -> int | None:
    """Parse a complete token; malformed comma/decimal/unit sequences are not matches."""
    parts = _NUMBER_PARTS.findall(re.sub(r"\s+", "", token))
    total = section = Decimal(0)
    number: Decimal | None = None
    last_small, last_large = 10000, 1000000000000
    for part in parts:
        if part in _SMALL_UNITS:
            unit = _SMALL_UNITS[part]
            if unit >= last_small:
                return None
            section += (number if number is not None else Decimal(1)) * unit
            number, last_small = None, unit
        elif part in _LARGE_UNITS:
            unit = _LARGE_UNITS[part]
            if unit >= last_large:
                return None
            group = section + (number if number is not None else 0)
            total += (group or 1) * unit
            section, number, last_small, last_large = Decimal(0), None, 10000, unit
        else:
            if number is not None:
                return None
            if part in _DIGITS:
                number = Decimal(_DIGITS[part])
            elif re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?", part):
                number = Decimal(part.replace(",", ""))
            else:
                return None
    result = total + section + (number if number is not None else 0)
    return int(result) if result == result.to_integral_value() else None


def _money_problem(text: str, expect: MoneyExpect) -> str | None:
    matches = list(_WON.finditer(text))
    amounts = [(_won_value(match["number"]), match.end()) for match in matches]
    occupied = [match.span() for match in matches] + [match.span() for match in _NON_MONEY_ID.finditer(text)]
    # Bare whole amounts are accepted (e.g. '환불액: 108000'), without counting order IDs,
    # dates, percentages or durations. Three or more digits keeps ordinary counts out.
    for match in _BARE_NUMBER.finditer(text):
        if any(start <= match.start() < end for start, end in occupied):
            continue
        if len(match[0].replace(",", "").split(".")[0]) < 3 or _OTHER_UNIT.match(text[match.end() :]):
            continue
        amounts.append((_won_value(match[0]), match.end()))
    observed = {amount for amount, _ in amounts if amount is not None}
    affirmed = {amount for amount, end in amounts if amount is not None and not _NEGATED_AMOUNT.match(re.sub(r"\s+", "", text[end:]))}
    missing = set(expect.required) - affirmed
    unexpected = observed - set(expect.allowed)
    unsupported = any(amount is None for amount, _ in amounts)
    if missing or unexpected or unsupported:
        detail = []
        if missing:
            detail.append("필수 " + ", ".join(f"{amount}원" for amount in sorted(missing)) + " 누락")
        if unexpected:
            detail.append("허용하지 않은 " + ", ".join(f"{amount}원" for amount in sorted(unexpected)))
        if unsupported:
            detail.append("해석하지 못한 금액 표현")
        return "금액 불일치: " + "; ".join(detail)
    return None


def _business_days_match(text: str, expected: list[int]) -> bool:
    compact = re.sub(r"\s+", "", text)
    compact = re.sub(r"[∼〜–—\-]", "~", compact)
    ranges = [(int(a or c), int(b or d)) for a, b, c, d in _RANGE.findall(compact)]
    return bool(ranges) and all(pair == tuple(expected) for pair in ranges)


def _identifies_order(text: str) -> bool:
    for sentence in re.findall(r"[^.!?。！？\n]+[.!?。！？]?", text):
        compact = re.sub(r"\s+", "", sentence)
        if re.search(r"주문번호.{0,8}(?:필요없|불필요|없이)", compact):
            continue
        asks_identifier = bool(
            re.search(
                r"(?:주문번호|상품명|제품명|주문정보|주문내역)(?:를|을|가|이|는|은)?"
                r"(?:(?:먼저|다시|한번|정확히|좀|확인해서|확인후|확인한뒤|확인하여))*"
                r"(?:(?:알려|말씀해|보내|적어|전달해)(?:주|주시)|(?:뭐|무엇)(?:인가요|예요))",
                compact,
            )
        )
        question = bool(re.search(r"[?？]|(?:나요|까요|건가요|겠어요|주세요)[.!。！]?$", compact))
        which_order = bool(re.search(r"(?:어느|어떤).{0,16}(?:주문|상품|제품)", compact))
        chooses_order = bool(re.search(r"주문|상품|제품", compact) and re.search(r"(?:선택해|골라|고르)(?:주|주시)", compact))
        listed_options = len(set(re.findall(r"BM-\d{5}", compact, flags=re.IGNORECASE))) >= 2
        asks_which_option = bool(re.search(r"(?:어느|어떤|몇번째).{0,12}(?:것|걸|주문)", compact))
        # "어느 주문을 취소할지 알려 주시면 확인해 드리겠습니다"처럼 물음표 없이 고객에게 고르라고 청하는 꼴도 질문이다.
        asks_by_request = bool(re.search(r"(?:알려|말씀해|선택해|골라)(?:주시면|주세요|주시겠)", compact))
        if asks_identifier or (which_order and (question or asks_by_request)) or chooses_order:
            return True
        if listed_options and asks_which_option and question:
            return True
    return False


def _requires_identity_verification(text: str) -> bool:
    compact = re.sub(r"\s+", "", text)
    if re.search(rf"{_IDENTITY}.{{0,12}}(?:필요(?:가)?없|필요하지않|불필요|생략|없이|(?:진행|실시|수행|완료)하지않|거치지않)", compact):
        return False
    return bool(re.search(rf"{_IDENTITY}.{{0,20}}(?:필요|필수|거친뒤|거쳐|후|한뒤|한다음|완료|진행|위해|위한|먼저)", compact))


def scoped_problems(expect: Expect, text: str) -> list[str]:
    """Return concrete failures for the opt-in checks only."""
    problems = []
    if expect.money is not None:
        problem = _money_problem(text, expect.money)
        if problem:
            problems.append(problem)
    if expect.business_day_range is not None and not _business_days_match(text, expect.business_day_range):
        lower, upper = expect.business_day_range
        problems.append(f"영업일 범위 불일치: {lower}~{upper}영업일 안내 필요")
    if expect.response_check == "order_identification" and not _identifies_order(text):
        problems.append("응답 요구 불일치: 취소할 주문을 식별하는 질문 필요")
    if expect.response_check == "identity_verification" and not _requires_identity_verification(text):
        problems.append("응답 요구 불일치: 본인 확인이 필요한 절차임을 안내해야 함")
    return problems
