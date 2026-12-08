"""저장된 대화 → 평가 문항 후보(evals/replay.py)."""

from __future__ import annotations

import pytest

from batondesk.evals.data import AgentCase
from batondesk.evals.replay import candidate_from_conversation
from batondesk.llm.scripted import QueueLLM, agent_payload, fake_final, fake_respond
from batondesk.service import SupportService

from .test_service_api import SUPPORTED


async def test_a_stored_conversation_becomes_a_candidate_case(service: SupportService, llm: QueueLLM) -> None:
    conv = service.create_conversation("C-1001", owner_key="v")
    llm.push(fake_respond(agent_payload("7일 이내입니다.", citations=["K1"])), fake_final(SUPPORTED), fake_final({"status": "unresolved"}))
    await service.handle_customer_message(conv["id"], "반품 기한이 어떻게 돼요? 010-1234-5678 로 연락 주세요")
    candidate = candidate_from_conversation(service.repo, conv["id"], case_id="A-D-RP-01")
    assert candidate["turns"] == ["반품 기한이 어떻게 돼요? 010-1234-5678 로 연락 주세요"]  # 고객 말만, AI 말은 없다
    assert candidate["customer_id"] == "C-1001" and candidate["expect"]["action"] == ["answer"]
    assert "미검토" in candidate["note"] and "전화번호" in candidate["note"]
    assert AgentCase.model_validate(candidate).split == "dev"  # 평가 자료 형식에 맞는다


def test_unknown_or_empty_conversations_are_refused(service: SupportService) -> None:
    with pytest.raises(LookupError):
        candidate_from_conversation(service.repo, "conv-nope", case_id="A-D-RP-01")
    empty = service.create_conversation("C-1001", owner_key="v")
    with pytest.raises(ValueError):
        candidate_from_conversation(service.repo, empty["id"], case_id="A-D-RP-01")
