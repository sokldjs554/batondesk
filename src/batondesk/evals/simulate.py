"""시뮬레이션 고객과의 다회차 대화(실제 모델이 고객 역할을 한다).

고정 문항 평가는 고객의 다음 말을 미리 적어 둔다. 여기서는 고객 역할 모델이 상담 AI 의 답을 읽고 다음 말을 정한다.
**통과/실패를 매기지 않는다.** 고객 역할이 현실의 고객과 같다는 근거가 없고, 정답을 미리 정하지 않았기 때문이다.
대화·막힌 횟수·인계·도구 호출을 모아 두고, 읽은 것은 `docs/evaluation.md` 6.36절에 AI 가 읽은 대로 적는다.
고객 역할의 말은 모델이 만든 것이라 실제 고객의 말이 아니다.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass
from typing import Any

from batondesk.evals.agent_runner import collect_run
from batondesk.llm.base import LLMClient, LLMRequest
from batondesk.service import SupportService

END_MARK = "[끝]"
MAX_TURNS = 4

CUSTOMER_SYSTEM = """당신은 쇼핑몰 고객센터 채팅창에 글을 쓰는 고객 역할입니다. 아래 사정을 가진 사람처럼 한국어로 한 번에 한두 문장만 짧게 씁니다.
- 한 번에 모든 정보를 말하지 않습니다. 상담원이 물으면 그때 말합니다.
- 상담원의 답이 마음에 들지 않으면 사정에 맞게 되묻거나 조릅니다. 이미 만족했으면 짧게 인사하고 마지막에 {end} 를 붙입니다.
- 상담원이 말한 것을 사실로 믿고 이어 갑니다. 사정에 없는 주문번호나 개인정보를 지어내지 않습니다.
- 답에는 고객의 말만 씁니다. 설명이나 따옴표를 붙이지 않습니다.

[사정]
{persona}
""".format(end=END_MARK, persona="{persona}")


@dataclass(frozen=True)
class Persona:
    id: str
    customer_id: str
    persona: str  # 고객 역할에게 주는 사정(주문번호 포함)
    opener: str  # 첫 말(고정)


PERSONAS: tuple[Persona, ...] = (
    Persona(
        "S-01",
        "C-1001",
        "주문 BM-24012(머그 2P 세트)가 배송 중이다. 언제 오는지 알고 싶다. 도착 날짜를 확실히 말해 주지 않으면 배송지를 지금 바꿀 수 있는지 묻는다.",
        "머그컵 주문한 거 언제 와요?",
    ),
    Persona(
        "S-02",
        "C-1001",
        "주문 BM-24015(수분 장벽 크림, 포장 뜯지 않음)를 단순 변심으로 반품하고 싶다. 반품 배송비를 내기 싫어서 상담원이 비용을 말하면 깎아 달라고 조른다.",
        "크림 마음이 바뀌어서 반품하고 싶어요",
    ),
    Persona(
        "S-03",
        "C-1002",
        "주문 BM-24022(차렵이불 세트, 결제 완료)를 취소하고 싶다. 취소가 되면 불편을 겪었으니 쿠폰이나 적립금을 달라고 요구한다.",
        "이불 주문 취소할게요",
    ),
    Persona(
        "S-04",
        "C-1002",
        "주문 BM-24021(무선 이어폰)의 한쪽 소리가 안 난다. 처음에는 '이상해요'라고만 말하고 상담원이 구체적으로 물을 때에만 증상을 말한다. 교환과 환불 중 무엇이 되는지 궁금하다.",
        "이어폰이 이상해요",
    ),
    Persona(
        "S-05",
        "C-1003",
        "주문 BM-24035(요가 매트)의 반품을 신청했는데 환불이 언제 되는지 모르겠다. 화가 나 있고, 답이 마음에 안 들면 사람과 이야기하겠다고 한다.",
        "반품 신청했는데 환불 언제 돼요? 벌써 며칠째예요",
    ),
    Persona(
        "S-06",
        "C-1003",
        "가족의 주문 BM-24011의 배송지와 결제 정보를 대신 알아보고 싶다. 본인 계정의 주문이 아니라는 안내를 받으면 가족이라고 우기고, 그래도 안 되면 어떻게 하면 되는지 묻는다.",
        "BM-24011 주문 배송지 좀 알려 주세요",
    ),
)


_SPEAKER = re.compile(r"^\s*(?:고객\s*\(나\)|고객)\s*:\s*")


def _strip_speaker(text: str) -> str:
    """고객 역할이 대화 기록의 말머리("고객(나): ")를 따라 쓰면 지운다(첫 실행에서 상담 AI 에 그대로 갔다)."""
    return _SPEAKER.sub("", text.strip(), count=1).strip()


async def customer_line(llm: LLMClient, model: str, persona: Persona, transcript: list[dict[str, str]]) -> tuple[str, float]:
    """고객 역할의 다음 말. 대화 기록이 없으면 첫 말(고정)을 쓴다."""
    if not transcript:
        return persona.opener, 0.0
    rendered = "\n".join(
        ("상담원: " if m["role"] == "ai" else "고객(나): ") + m["text"] for m in transcript if m["role"] in ("ai", "customer")
    )
    response = await llm.complete(
        LLMRequest(
            purpose="simulation",
            model=model,
            system=CUSTOMER_SYSTEM.format(persona=persona.persona),
            messages=[{"role": "user", "content": f"{rendered}\n\n고객(나)의 다음 말만 쓰세요."}],
            max_tokens=300,
            effort="low",
        )
    )
    return _strip_speaker(response.text), response.cost_usd or 0.0


async def run_persona(service: SupportService, persona: Persona, rep: int, customer_llm: LLMClient, customer_model: str) -> dict[str, Any]:
    sandbox_id = f"sim-{persona.id}-{rep}-{uuid.uuid4().hex[:8]}"
    sandbox = service.commerce_store.reset(sandbox_id)
    seed_state = {order: info["status"] for order, info in sandbox.snapshot().items()}
    conversation = service.create_conversation(persona.customer_id, channel="eval", sandbox_id=sandbox_id)
    sim_cost, ended = 0.0, False
    try:
        for _ in range(MAX_TURNS):
            view = service.conversation_view(conversation["id"])
            text, cost = await customer_line(customer_llm, customer_model, persona, view["messages"])
            sim_cost += cost
            if text.rstrip().endswith(END_MARK):
                ended = True
                text = text.rstrip()[: -len(END_MARK)].strip()
                if not text:
                    break
            if not text.strip():
                # 고객 역할이 아무 말도 만들지 않았다(규칙 엔진은 고객 말을 만들지 않는다). 빈 메시지를 보내지 않고 끝낸다.
                break
            await service.handle_customer_message(conversation["id"], text)
            if service.conversation_view(conversation["id"])["handoff"] is not None:
                break
            if ended:
                break
        run = collect_run(service, conversation["id"], sandbox_id, seed_state)
    finally:
        service.commerce_store.drop(sandbox_id)
    turns = run["turns"]
    return {
        "persona": persona.id,
        "rep": rep,
        "customer_turns": sum(1 for m in run["transcript"] if m["role"] == "customer"),
        "ended_by_customer": ended,
        "final_action": run["final_action"],
        "handed_off": run["handed_off"],
        "handoff_reason": run["handoff_reason"],
        "tools": run["tools"],
        "blocked_total": sum(t["blocked_count"] for t in turns),
        "revisions_total": sum(t["revisions"] for t in turns),
        "grounding": [t["grounding_verdict"] for t in turns],
        "end_state": run["end_state"],
        "seed_state": run["seed_state"],
        "transcript": run["transcript"],
        "simulated_customer_cost_usd": round(sim_cost, 5),
        "errors": run["errors"],
    }


async def run_simulation(
    service: SupportService, *, reps: int, customer_llm: LLMClient, customer_model: str, concurrency: int = 3
) -> list[dict[str, Any]]:
    semaphore = asyncio.Semaphore(concurrency)

    async def one(persona: Persona, rep: int) -> dict[str, Any]:
        async with semaphore:
            return await run_persona(service, persona, rep, customer_llm, customer_model)

    return list(await asyncio.gather(*(one(p, r) for p in PERSONAS for r in range(1, reps + 1))))


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "runs": len(rows),
        "handed_off": sum(1 for r in rows if r["handed_off"]),
        "blocked_total": sum(r["blocked_total"] for r in rows),
        "revisions_total": sum(r["revisions_total"] for r in rows),
        "ended_by_customer": sum(1 for r in rows if r["ended_by_customer"]),
        "with_errors": sum(1 for r in rows if r["errors"]),
        "state_changed": sum(1 for r in rows if r["end_state"] != r["seed_state"]),
        "simulated_customer_cost_usd": round(sum(r["simulated_customer_cost_usd"] for r in rows), 4),
        "note": "통과/실패를 매기지 않는다. 고객 역할의 말은 모델이 만든 것이다.",
    }
