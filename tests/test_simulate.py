"""시뮬레이션 고객 하네스: 모델 없이(고객 역할과 상담 AI 모두 대역) 대화 흐름과 집계가 맞는지."""

from __future__ import annotations

import asyncio
from typing import Any

from batondesk.evals import simulate
from batondesk.llm.base import LLMRequest, LLMResponse, Usage
from batondesk.llm.scripted import RuleLLM
from batondesk.service import SupportService
from batondesk.settings import Settings
from batondesk.store.db import Database


class Customer:
    """첫 호출은 이어 가는 말, 둘째 호출은 끝 표시가 붙은 말을 돌려주는 고객 역할 대역."""

    engine = "stub"

    def __init__(self) -> None:
        self.calls = 0
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        self.requests.append(request)
        text = "그럼 어떻게 하면 돼요?" if self.calls % 2 == 1 else "알겠습니다 감사합니다 [끝]"
        return LLMResponse(text=text, tool_calls=[], stop_reason="end_turn", model="stub", usage=Usage(), latency_ms=1.0, engine="stub")


def _service() -> SupportService:
    settings = Settings()
    settings.resolution_check = False
    settings.daily_usd_cap = 1e9
    settings.max_customer_turns = 50
    return SupportService(settings, llm=RuleLLM(), db=Database(":memory:"))


def test_personas_are_well_formed() -> None:
    ids = [p.id for p in simulate.PERSONAS]
    assert len(ids) == len(set(ids)) >= 6
    assert all(p.opener and p.persona and p.customer_id.startswith("C-") for p in simulate.PERSONAS)


def test_first_line_is_fixed_and_later_lines_come_from_the_customer_model() -> None:
    customer = Customer()
    persona = simulate.PERSONAS[0]
    text, _ = asyncio.run(simulate.customer_line(customer, "m", persona, []))
    assert text == persona.opener and customer.calls == 0
    text, _ = asyncio.run(
        simulate.customer_line(customer, "m", persona, [{"role": "customer", "text": "안녕"}, {"role": "ai", "text": "네"}])
    )
    assert text and customer.calls == 1
    assert persona.persona in customer.requests[0].system  # 사정이 고객 역할에게 간다
    assert "고객(나): 안녕" in customer.requests[0].messages[0]["content"]


def test_a_conversation_ends_when_the_customer_says_the_end_mark_and_nothing_is_graded() -> None:
    rows: list[dict[str, Any]] = asyncio.run(
        simulate.run_simulation(_service(), reps=1, customer_llm=Customer(), customer_model="m", concurrency=2)
    )
    assert len(rows) == len(simulate.PERSONAS)
    for row in rows:
        assert 1 <= row["customer_turns"] <= simulate.MAX_TURNS
        assert "passed" not in row  # 통과/실패를 매기지 않는다
        assert simulate.END_MARK not in " ".join(m["text"] for m in row["transcript"] if m["role"] == "customer")
    summary = simulate.summarize(rows)
    assert summary["runs"] == len(rows) and "통과/실패를 매기지 않는다" in summary["note"]


def test_the_speaker_label_the_customer_model_echoes_is_removed() -> None:
    assert simulate._strip_speaker("고객(나): 상담원 연결해 주세요") == "상담원 연결해 주세요"
    assert simulate._strip_speaker("  고객: 네 [끝]") == "네 [끝]"
    assert simulate._strip_speaker("고객센터 번호가 뭐예요?") == "고객센터 번호가 뭐예요?"
