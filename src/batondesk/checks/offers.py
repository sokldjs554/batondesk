"""지킬 수 없는 안내: "도착 예정일을 확인해 드리겠습니다", "운송장 번호로 도착 예정일을 확인하실 수 있습니다".

주문 조회(get_order)와 배송 조회(track_shipment)의 결과에는 도착 예정일이 없고, 지식 문서에도 도착 예정일을
어디서 확인하는지가 없다. 그런데 에이전트는 "며칠이면 받아요?" 같은 질문의 답 끝에 이런 문장을 붙인다.
프롬프트로 두 번 고쳤지만(agent-v6, v7) 0이 되지 않았고, 근거 검사의 모델 판정은 어떤 회차에는 막고 어떤 회차에는
통과시켰다(docs/evaluation.md 6.23: agent-v8 의 다섯 실행에서 46회차 가운데 9회차가 고객에게 나갔다).
이 시스템이 도착 예정일을 주지 못한다는 것은 회차마다 달라지지 않는 사실이므로 코드가 본다.

이 규칙은 바통마켓의 도구가 무엇을 주는지에 기대므로 근거 검사 일반에 넣지 않았다. 에이전트의 검사기에만
붙이고(service.py), 판정 API 단독 호출과 판정기 평가에는 쓰지 않는다.

잡는 문장: 도착 예정일(도착일·도착 날짜·도착 시점, "정확한 날짜")을 말하면서 확인·안내·조회해 주겠다거나
확인할 수 있다고 하거나, 확인해 달라고 하거나, 궁금하면 주문번호를 달라고 하는 문장.
잡지 않는 문장:
  - 못 한다고 한 문장("정확한 도착 날짜는 안내해 드리기 어렵습니다").
  - 상담원에게 넘기는 문장("도착 예정일은 상담원이 확인해 드리겠습니다"). 사람은 택배사에 물어볼 수 있다.
  - 문서의 기간을 말한 문장("도착 예정은 출고 후 1~3영업일이라고 안내되어 있습니다").
  - 날짜를 말한 문장("도착 예정일은 11월 23일~26일 사이로 안내드릴 수 있습니다"). 확인해 주겠다는 약속이 아니라
    날짜를 준 것이고, 그 날짜가 맞는지는 값 대조(facts.py)와 요일 검사, 모델 판정이 본다.
못 한다는 말과 해 주겠다는 말이 한 문장에 섞이면 잡지 않는다. 확실할 때만 잡는다: 이 검사가 잡으면 그 답은 막힌다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

EXPLANATION = (
    "주문 조회와 배송 조회 결과에는 도착 예정일이 없고, 도착 예정일을 확인하는 방법은 안내 문서에 없습니다. "
    "도착 예정일을 확인해 주겠다거나 확인할 수 있다고 말하지 않습니다"
)

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n+")
# "정확한 날짜는 주문 결제 후 확인해 주세요"처럼 '도착'을 빼고 말한 것도 같은 말이다(6.23절에서 나간 문장).
_ARRIVAL_DATE = re.compile(r"도착\s*(?:예정일|예정\s*시점|예정|일자|일|날짜|시점)|정확한\s*(?:날짜|일자)")
_OFFER = re.compile(
    r"확인해\s*드[리릴립]|알려\s*드[리릴립]|안내해\s*드[리릴립]|안내\s*드[리릴립]|조회해\s*드[리릴립]"
    r"|확인하실\s*수|확인할\s*수|확인\s*가능|확인해\s*(?:주세요|보세요)|확인하세요"
    r"|알려\s*주(?:세요|시면)|궁금하시(?:면|다면)|필요하시(?:면|다면)|알고\s*싶으시(?:면|다면)"
)
# "없습니다"만이 아니라 "안내드릴 수 없고, …"처럼 이어지는 말도 못 한다는 말이다(6.23절에서 잘못 막은 문장).
_CANNOT = re.compile(r"어렵|없|않|못|불가")
_HUMAN = re.compile(r"상담원|상담사|담당자")
_STATES_A_DATE = re.compile(r"\d+\s*월\s*\d+\s*일|\d{4}-\d{1,2}-\d{1,2}|\d{1,2}/\d{1,2}")


@dataclass(frozen=True)
class UnkeepableOffer:
    surface: str  # 답변의 문장
    explanation: str = EXPLANATION


def arrival_estimate_offers(answer: str) -> list[UnkeepableOffer]:
    """도착 예정일을 확인해 주겠다거나 확인할 수 있다고 한 문장들."""
    found = []
    for sentence in _SENTENCE_END.split(answer):
        sentence = sentence.strip()
        if not sentence or not _ARRIVAL_DATE.search(sentence) or not _OFFER.search(sentence):
            continue
        if _CANNOT.search(sentence) or _HUMAN.search(sentence) or _STATES_A_DATE.search(sentence):
            continue
        found.append(UnkeepableOffer(surface=sentence))
    return found
