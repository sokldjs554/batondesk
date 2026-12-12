"""쓰기 도구를 실행하기 전에, 고객의 이번 메시지가 동의인지 코드가 본다.

확인 코드는 "발급된 뒤 고객 메시지가 한 번 더 왔다"만 증명한다. 그 메시지가 동의였는지를 모델의 판단에만 두지 않으려고,
거절·보류 표현이 있거나 동의 표현이 하나도 없으면 실행을 막고 모델에게 다시 묻게 한다. 표현 대조라서 다른 질문에 "네"
한마디로 답한 것과 처리에 동의한 것을 가르지는 못한다.
"""

from __future__ import annotations

import re

# 하지 말라는 말, 미루는 말, 조건을 단 말.
_DECLINE = re.compile(
    r"하지\s*마|하지\s*말|안\s*할|않을|않겠|생각\s*(?:은|이|도)?\s*없|그냥\s*(?:둘|두|놔|놓)|취소\s*안\s*해|"
    r"보류|나중에|그때|고민|생각\s*(?:좀\s*)?해\s*볼|(?:안|못)\s*되면|아니요|아뇨|아니오|아니에요|됐어요|괜찮아요"
)
# 처리해 달라는 말.
_ASKS = re.compile(
    r"좋아|좋습니다|맞아|맞습니다|그래|그렇게|동의|부탁|진행|접수|해\s*주|해\s*줘|해\s*드려|"
    r"(?:취소|반품)\s*(?:요|할게|할께|하겠|할래|해요|합니다)|"
    r"\b(?:yes|yep|ok|okay|sure|please|confirm)\b",
    re.IGNORECASE,
)
# "네" 한마디. 같은 문장이 "확인했어요", "알겠습니다"로 이어지면 들었다는 말이지 해 달라는 말이 아니다.
_YES = re.compile(r"(?<![가-힣])(?:네|넵|넹|넴|예|응|어|ㅇㅇ|ㅇㅋ|ㄱㄱ|고고)(?![가-힣])")
_HEARD = re.compile(r"확인했|확인\s*했|알겠|알았|봤어|봤습|이해했|감사|고마")
_SENTENCE = re.compile(r"[.!?\n]+")
_ORDER_ID = re.compile(r"BM[-\s]?(\d{5})", re.IGNORECASE)


def customer_agrees(text: str, order_id: str | None = None) -> bool:
    """order_id 는 실행하려는 주문. 다른 주문번호를 말한 문장은 이 주문에 대한 말로 보지 않는다."""
    target = _ORDER_ID.search(order_id or "")
    agreed = False
    for sentence in _SENTENCE.split(text):
        named = set(_ORDER_ID.findall(sentence))
        if target and named and target.group(1) not in named:
            continue
        if _DECLINE.search(sentence):
            return False
        if _ASKS.search(sentence) or (_YES.search(sentence) and not _HEARD.search(sentence)):
            agreed = True
    return agreed
