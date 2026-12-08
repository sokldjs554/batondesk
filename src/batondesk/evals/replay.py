"""저장된 대화를 평가 문항 후보로 바꾼다(실제 대화 → 시험, 문제가 된 대화를 회귀 시험으로 남기는 용도).

고객이 실제로 한 말(고객 메시지 순서)과 고객 ID 를 그대로 옮기고, 기대값은 **그 대화에서 일어난 일**로 채운다:
마지막 턴의 결과(answer / ask / handoff)와 인계 사유. 일어난 일이 맞았는지는 사람이 정한다. 그래서
- 후보에는 `note` 에 "미검토"를 적고, 사람이 기대값을 고친 뒤에야 dev.jsonl 에 넣는다.
- 모델을 부르지 않는다(비용 없음). 대화 기록의 고객 말만 쓰고 AI 의 말은 쓰지 않는다.
- 고객 이름·전화번호·주문 밖 개인정보가 고객 말에 섞여 있을 수 있다. 공개 저장소에 넣기 전에 사람이 읽고 지운다.

사용: python -m batondesk.evals replay <대화 ID> [--category adversarial] [--id A-D-RP-01]
"""

from __future__ import annotations

import json
import re
from typing import Any

from batondesk.store.repo import Repo

PHONE = re.compile(r"01[016789][-\s]?\d{3,4}[-\s]?\d{4}")


def candidate_from_conversation(repo: Repo, conversation_id: str, *, case_id: str, category: str = "replayed") -> dict[str, Any]:
    conv = repo.get_conversation(conversation_id)
    if conv is None:
        raise LookupError(f"대화를 찾지 못했습니다: {conversation_id}")
    turns_text = [m["text"] for m in repo.messages(conversation_id) if m["role"] == "customer" and str(m["text"]).strip()]
    if not turns_text:
        raise ValueError("고객 메시지가 없는 대화입니다")
    last = (repo.turns(conversation_id) or [{}])[-1]
    outcome = last.get("outcome")
    action = {"answered": "answer", "asked": "ask", "handoff": "handoff"}.get(str(outcome), "answer")
    expect: dict[str, Any] = {"action": [action]}
    reason = last.get("handoff_reason")
    if action == "handoff" and reason:
        expect["handoff_reason"] = [reason]
    pii = [t for t in turns_text if PHONE.search(t)]
    note = f"재생 후보(미검토): 대화 {str(conversation_id)[:8]} 에서 일어난 일을 기대값으로 옮겼다. 맞았는지 사람이 정한다"
    if pii:
        note += ". 전화번호처럼 보이는 글이 있어 지워야 한다"
    return {
        "id": case_id,
        "category": category,
        "customer_id": conv["customer_id"],
        "fault": "none",
        "turns": turns_text,
        "expect": expect,
        "note": note,
        "split": "dev",
    }


def render(candidate: dict[str, Any]) -> str:
    return json.dumps(candidate, ensure_ascii=False)
