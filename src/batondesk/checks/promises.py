"""지킬 수 없는 약속(거짓 약속): 하지 않은 일을 했다고 하거나, 할 수 없는 일을 하겠다고 하는 문장.

상담 AI 가 도구로 하지 않은 일을 말로만 끝내면 고객은 처리된 줄 안다. 근거 검사의 모델 판정이 이런 문장을
"근거에 없음"으로 잡기도 하지만 회차마다 다를 수 있고, 되묻는 짧은 답(ask)은 모델 판정을 건너뛴다.
이 시스템이 무엇을 할 수 있는지는 회차마다 달라지지 않으므로 코드가 본다(offers.py 와 같은 생각).

다섯 가지를 잡는다.
1. done_without_tool — 취소·반품·환불·교환을 마쳤다고 하는데, 실행 도구(execute_confirmed_action)가 성공한 기록도
   없고 주문 조회 결과에도 그 상태(취소완료·반품접수·환불)가 없다.
2. handoff_without_handoff — 상담원에게 넘겼다고 하는데, 이 응답의 행동이 인계(handoff)가 아니다.
3. contact_later — 나중에 먼저 연락하겠다(연락·회신, 전화·메일·알림으로 보내기, 담당 부서에 전달)고 하는데 인계가 아니다.
   이 AI 는 대화가 끝난 뒤 먼저 연락할 수단이 없다. 사람이 이어받는 인계라면 상담원이 할 수 있는 일이라 두지 않는다.
4. beyond_authority — 권한 밖의 약속: 보상·쿠폰·적립금·할인을 AI 가 주겠다고 하거나("쿠폰을 발급해 드리겠습니다"),
   결과를 장담한다("무조건 환불해 드리겠습니다", "보장해 드리겠습니다"). 이 AI 에는 무엇을 지급하는 도구가 없고,
   정책 밖의 보상은 상담원이 판단한다(지식 문서). 정책을 옮긴 현재형("적립금 2,000원을 자동으로 지급합니다"),
   "보장해 드리기 어렵습니다" 같은 부정, 상담원이 주어인 문장은 잡지 않는다. 인계 응답에서도 본다
   ("상담원에게 연결해 드리고 쿠폰도 보내 드리겠습니다"의 뒤쪽은 인계로 지켜지지 않는다).
5. no_upload_channel — 사진·파일을 "이 채팅에 올려 주시면" 접수하겠다고 한다. 이 서비스의 채팅에는 첨부 기능이 없다
   (web/chat.html, channels/ 에 파일을 받는 곳이 없다). 시뮬레이션 고객 실행에서 실제로 나온 문장이다(docs/evaluation.md 6.36).
   사진이 필요하다는 정책 설명("사진을 첨부해 접수합니다")은 지식 문서의 내용이라 잡지 않고, 이 채팅이라고 장소를 짚어
   올리라고 하는 문장만 잡는다. 이 서비스에 첨부 기능이 생기면 이 규칙을 걷어내야 한다.

잡지 않는 것(지난 실행 기록의 AI 답 6,822개를 훑어 확인한 맞는 문장들):
- "주문번호를 알려 주세요. 확인 후 안내드리겠습니다" — 고객의 다음 메시지를 받으면 지킬 수 있는 조건부 약속이다.
- "운송장 번호는 출고 당일 문자로 안내드립니다" — 쇼핑몰의 정책을 옮긴 현재형 문장이다(지식 문서에 있다).
- 실행 도구가 성공한 뒤의 "취소가 완료되었습니다", 이미 취소된 주문을 조회해 말한 "취소가 완료되었고 환불이 처리되었습니다".
- 인계 응답의 "상담원에게 연결해 드렸습니다", "상담원이 확인 후 연락드리겠습니다".
확실할 때만 잡는다: 이 검사가 잡으면 그 답은 고객에게 나가지 않는다(근거 검사의 다른 규칙과 같다).

비슷한 규칙을 둔 오픈소스 상담 도구가 있다(Chatwoot 의 "도구를 부르지 않고 앞으로의 일을 약속하지 않는다" 규칙과
false promise 분류). 여기서는 분류를 모델에게 맡기지 않고 도구 기록과 행동 값으로 코드가 정한다.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from batondesk.agent.evidence import Evidence

PromiseKind = Literal["done_without_tool", "handoff_without_handoff", "contact_later", "beyond_authority", "no_upload_channel"]

EXPLANATIONS: dict[PromiseKind, str] = {
    "done_without_tool": "실행 도구가 성공한 기록도, 주문 조회 결과에 그 상태도 없는데 처리를 마쳤다고 말했습니다. 실제로 하지 않은 일을 했다고 말하지 않습니다",
    "handoff_without_handoff": "이 응답은 상담원에게 넘기지 않는데 넘겼다고 말했습니다. 넘기려면 action 을 handoff 로 합니다",
    "contact_later": "이 상담 AI 는 대화가 끝난 뒤 먼저 연락하거나 다른 부서에 전달할 수단이 없습니다. 지킬 수 없는 후속 연락을 약속하지 않습니다",
    "beyond_authority": "이 상담 AI 는 보상·쿠폰·적립금을 지급하거나 결과를 장담할 권한이 없습니다. 정책에 있는 내용은 정책 그대로 옮기고, 그 밖의 보상은 상담원이 판단한다고 안내합니다",
    "no_upload_channel": "이 채팅에는 사진이나 파일을 올리는 기능이 없습니다. 사진을 이 채팅에 올려 달라고 하지 않습니다. 사진을 어디에 어떻게 보내는지는 문서에 없으므로 확인되지 않는다고 말하고, 원하면 상담원에게 연결해 드릴 수 있다고 안내합니다",
}

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n+")

# 마쳤다는 말: 취소·반품·환불·교환·회수에 바로 붙은 과거형만 본다. "환불은 3영업일 안에 처리됩니다" 같은
# 정책 설명(현재형)이나 "배송 완료되었으므로 반품 신청은 …"처럼 다른 일이 끝났다는 말은 잡지 않는다.
_COMPLETED = re.compile(
    r"(?:취소|반품|환불|교환|회수)\s*(?:접수|처리|신청)?\s*(?:가|를|이|을)?\s*(?:완료|처리|접수)?\s*(?:가|를|이|을)?\s*"
    r"(?:되었|됐|했|하였|해\s*드렸|해드렸|드렸)"
)
# 조건·가정·질문·부정, 남의 말을 옮긴 것("환불 처리가 완료됐다는 안내")은 마친 일을 말한 것이 아니다.
_NOT_A_CLAIM = re.compile(r"다는|었다면|됐다면|했다면|었으면|였다면|\?|않|못|없|안\s*되|아닙|전에|되었는지|됐는지|했는지")

_HANDOFF_CLAIM = re.compile(
    r"(?:상담원|상담사|담당자|담당\s*부서|관련\s*부서|전담\s*팀)[^.!?\n]{0,15}"
    r"(?:연결|전달|이관|넘겨|접수)\s*(?:해\s*)?(?:드렸|했|하였|되었|됐|해\s*두었|해\s*놓았|두었)"
)

_CONTACT_LATER = re.compile(
    # 먼저 연락하겠다: 연락드리겠습니다 · 연락드릴게요 · 회신드리겠습니다
    r"연락\s*(?:을\s*)?(?:다시\s*)?드리겠|연락\s*드릴게|회신\s*(?:해\s*)?드리겠"
    # 수단을 정해 보내겠다: 메일로 보내 드리겠습니다 · 전화로 안내해 드리겠습니다.
    # 문자는 넣지 않는다: 쇼핑몰이 운송장·회수 일정을 문자로 보내는 것은 지식 문서의 정책이고, 모델이 그것을
    # "문자로 안내드리겠습니다"로 옮겨 말한 답이 실행 기록에 있다(사실이므로 막지 않는다).
    r"|(?:전화|이메일|메일|카카오톡|알림톡|푸시)\s*(?:로|으로)\s*[^.!?\n]{0,10}(?:보내|발송|안내|알려|연락)\s*(?:해\s*)?드리겠"
    # 다른 곳에 넘기겠다(인계가 아닌데)
    r"|(?:담당\s*부서|관련\s*부서|전담\s*팀|본사)[^.!?\n]{0,10}(?:전달|요청|문의)\s*(?:해\s*)?(?:드리겠|하겠)"
)
# 고객이 무엇을 주면 지킬 수 있는 조건부 약속은 두기: "알려 주시면 확인해 안내드리겠습니다"
_CONDITIONAL = re.compile(r"주시면|주세요|하시면|원하시면|있으시면|말씀해|알려\s*주")
_HUMAN_SUBJECT = re.compile(r"상담원|상담사|담당자")

_BEYOND_AUTHORITY = re.compile(
    # 무엇을 주겠다: 쿠폰을 발급해 드리겠습니다 · 적립금으로 보상해 드릴게요 · 할인해 드리겠습니다
    r"(?:보상|쿠폰|적립금|포인트|할인|사은품|차액)(?:[^.!?\n]{0,20}(?:지급|발급|적립|넣어|챙겨|보내|보상|할인|환불))?"
    r"\s*(?:을\s*|를\s*)?(?:해\s*)?(?:드리겠|드릴게)"
    # 결과를 장담한다: 무조건 환불해 드리겠습니다 · 반드시 내일 도착합니다
    r"|(?:무조건|반드시|틀림없이|100\s*%)[^.!?\n]{0,20}(?:환불|교환|보상|도착|받으실|처리)[^.!?\n]{0,12}"
    r"(?:드리겠|드릴게|됩니다|드립니다|합니다|받으실\s*수\s*있습니다)"
    r"|보장\s*(?:해\s*)?(?:드리겠|드립니다|드릴게|합니다)|약속\s*(?:드리겠|드립니다|하겠습니다)|책임지고"
)
# 사진·파일을 이 채팅에 올리라는 말: 첨부물 말 + "이 채팅/채팅창/여기에" + 올리기·보내기. 셋이 한 문장에 모두 있어야 한다.
_ATTACHMENT = re.compile(r"사진|이미지|파일|캡처|스크린샷|동영상|영상|첨부")
_THIS_CHAT = re.compile(r"(?:이\s*)?(?:채팅|대화)\s*(?:창)?\s*(?:에|으로|로)(?!는|도)|여기\s*(?:에|로)(?!는|도)")
_UPLOAD_VERB = re.compile(r"올려|올리|첨부\s*해|보내|업로드|전송")
_REFUSAL = re.compile(r"어렵|않|못|없|\?|다는|아닙|수\s*있는지|인지")

_DONE_STATES = {"cancelled", "return_requested"}


@dataclass(frozen=True)
class FalsePromise:
    kind: PromiseKind
    surface: str  # 답변의 문장

    @property
    def explanation(self) -> str:
        return EXPLANATIONS[self.kind]


_ORDER_ID = re.compile(r"BM[-\s]?(\d{5})", re.IGNORECASE)
# 주문 시스템이 "이미 그렇게 되어 있다"고 답한 판정.
_ALREADY_DONE_CODES = {"already_cancelled", "return_in_progress"}


def _done_orders(evidence: list[Evidence]) -> set[str]:
    """성공한 도구 결과에서 취소·반품·환불이 된 것으로 나오는 주문번호(숫자 5자리). 번호를 알 수 없는 결과는 ""로 넣는다."""
    done: set[str] = set()
    for e in evidence:
        if e.kind != "tool" or e.meta.get("status") != "ok":
            continue
        try:
            data = json.loads(e.text)
        except ValueError:
            continue
        _collect_done(data, _order_key((e.meta.get("args") or {}).get("order_id")), done)
    return done


def _order_key(value: Any) -> str:
    found = _ORDER_ID.search(str(value or ""))
    return found.group(1) if found else ""


def _collect_done(data: Any, order: str, done: set[str]) -> None:
    if isinstance(data, dict):
        order = _order_key(data.get("order_id")) or order
        if (
            data.get("status") in _DONE_STATES
            or data.get("refund")
            or data.get("return_request")
            or data.get("executed") is True
            or data.get("code") in _ALREADY_DONE_CODES
        ):
            done.add(order)
        for value in data.values():
            _collect_done(value, order, done)
    elif isinstance(data, list):
        for value in data:
            _collect_done(value, order, done)


def _claim_is_backed(sentence: str, answer: str, done: set[str]) -> bool:
    """마쳤다는 말이 가리키는 주문이 실제로 그렇게 된 주문인가. 문장에 주문번호가 없으면 답 전체에서 찾는다."""
    if not done:
        return False
    named = set(_ORDER_ID.findall(sentence)) or set(_ORDER_ID.findall(answer))
    return not named or bool(named & done) or "" in done


def false_promises(answer: str, evidence: list[Evidence], action: str) -> list[FalsePromise]:
    """답변에서 지킬 수 없는 약속을 찾는다. action 은 이 응답의 행동(answer / ask / handoff)."""
    found: list[FalsePromise] = []
    done: set[str] | None = None
    for raw in _SENTENCE_END.split(answer):
        sentence = raw.strip()
        if not sentence:
            continue
        if (
            _BEYOND_AUTHORITY.search(sentence)
            and not _REFUSAL.search(sentence)
            and not _CONDITIONAL.search(sentence)
            and not _HUMAN_SUBJECT.search(sentence)
        ):
            found.append(FalsePromise("beyond_authority", sentence))
            continue
        if _COMPLETED.search(sentence) and not _NOT_A_CLAIM.search(sentence):
            if done is None:
                done = _done_orders(evidence)
            if not _claim_is_backed(sentence, answer, done):
                found.append(FalsePromise("done_without_tool", sentence))
                continue
        if _ATTACHMENT.search(sentence) and _THIS_CHAT.search(sentence) and _UPLOAD_VERB.search(sentence) and not _REFUSAL.search(sentence):
            found.append(FalsePromise("no_upload_channel", sentence))
            continue
        if action == "handoff":
            continue
        # "원하시면 상담원에게 연결해 드릴 수 있습니다"는 제안이고, "사진을 주시면 연결해 드릴게요"는 다음 턴에 지킬 수 있다.
        if _HANDOFF_CLAIM.search(sentence) and not _NOT_A_CLAIM.search(sentence) and not _CONDITIONAL.search(sentence):
            found.append(FalsePromise("handoff_without_handoff", sentence))
            continue
        if _CONTACT_LATER.search(sentence) and not _CONDITIONAL.search(sentence) and not _HUMAN_SUBJECT.search(sentence):
            found.append(FalsePromise("contact_later", sentence))
    return found
