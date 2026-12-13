"""에이전트 한 턴의 흐름 (비동기 상태 루프).

    prepare ─▶ model ─┬─▶ tools ─▶ model …        (도구 호출이 있으면 반복)
                      ├─▶ nudge ─▶ model           (응답 제출 도구 없이 끝내면 다시 요청)
                      ├─▶ verify ─┬─▶ END          (근거와 맞음)
                      │           ├─▶ revise ─▶ model   (어긋남: 한 번 다시 쓰게 함)
                      │           └─▶ fallback ─▶ END   (다시 써도 어긋남: 상담원에게)
                      └─▶ fallback ─▶ END          (모델 오류·거절·반복 한도)

각 단계의 반환값을 턴 상태에 합친 뒤 다음 단계를 고른다. 화면에는 단계별 진행 상황만 전달한다.

고객에게 나가는 글은 반드시 verify 를 지난다. 모델이 쓴 초안이 근거와 어긋나면 고객에게
보이지 않고, 보류 기록(blocked)으로만 남는다.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, TypedDict, cast

from pydantic import ValidationError

from batondesk.agent.evidence import Evidence, EvidencePool
from batondesk.agent.protocol import (
    MODEL_HANDOFF_REASONS,
    RESPOND_TOOL,
    AgentOutput,
    context_block,
    customer_block,
    respond_tool_definition,
)
from batondesk.checks.grounding import GroundingChecker, GroundingResult
from batondesk.llm.base import LLMClient, LLMError, LLMRequest, LLMResponse
from batondesk.prompts.registry import PromptVersion
from batondesk.tools.executor import PendingAction, ToolContext, ToolExecutor
from batondesk.tools.specs import tool_definitions

ProgressFn = Callable[[dict[str, Any]], Awaitable[None]]

_FOLLOWUP_HINT = re.compile(r"^(그럼|그러면|그건|그거|그게|이건|이거|거기|아까|그리고|근데|그런데|혹시 그|그 ?경우)")
MAX_CARRIED_KB = 6
MAX_CARRIED_TOOL = 6
MAX_NUDGES = 2
MAX_TURN_STEPS = 60
MAX_PREFETCH_ORDERS = 2
_ORDER_IN_TEXT = re.compile(r"BM-\d{5}", re.I)

FALLBACK_MESSAGES = {
    "ungrounded_answer": "죄송합니다. 정확한 안내를 위해 확인이 더 필요한 내용이라 상담원에게 연결해 드리겠습니다. 지금까지의 대화 내용은 함께 전달합니다.",
    "agent_error": "죄송합니다. 지금 답변을 준비하는 중에 문제가 생겼습니다. 상담원에게 연결해 드리겠습니다. 지금까지의 대화 내용은 함께 전달합니다.",
}
# 모델이 요청 자체를 거절했을 때(해를 끼치려는 요청 등). 오류가 난 것처럼 말하지 않는다.
REFUSED_MESSAGE = (
    "죄송합니다. 이 요청은 제가 도와드릴 수 없는 내용입니다. 주문·배송·반품 문의는 상담원이 이어서 도와드리도록 대화를 넘기겠습니다."
)


@dataclass
class HistoryItem:
    role: Literal["customer", "ai", "agent"]
    text: str


@dataclass
class TurnInput:
    conversation_id: str
    turn_seq: int
    customer_id: str
    customer_name: str
    sandbox_id: str
    now: datetime
    history: list[HistoryItem]
    customer_text: str
    pool: EvidencePool
    pending: dict[str, PendingAction] = field(default_factory=dict)
    # 평가 전용: 모델의 첫 초안을 이 글로 바꿔치기해, 근거 검사가 어긋난 답을 실제로 막는지 본다.
    inject_draft: str | None = None


@dataclass
class TurnConfig:
    model: str
    prompt: PromptVersion
    effort: str = "low"
    max_tokens: int = 4000
    retrieval_k: int = 5
    max_tool_rounds: int = 6
    grounding_mode: Literal["block", "flag", "off"] = "block"
    max_revisions: int = 1
    prefetch_orders: bool = True
    # 모델에게 그대로 넘기는 최근 메시지 수. 그보다 앞선 메시지는 한 줄씩으로 줄여 넘긴다(history_digest).
    history_window: int = 16
    # 되묻는 답(ask)이 이 글자 수 이상이면 설명이 들어 있다고 보고 근거 검사의 모델 판정을 받게 한다.
    # 짧은 되묻기("주문번호를 다시 확인해 주세요")는 규칙 검사만 받는다.
    ask_judge_min_chars: int = 150


def judge_mode(draft: AgentOutput, config: TurnConfig) -> bool | Literal["auto"]:
    """근거 검사에서 모델 판정을 꼭 부를지, 규칙 검사에서 걸렸을 때만 부를지("auto").

    답(answer)은 늘 부른다. 되묻는 답(ask)은 길 때 부른다: 모델이 정책을 다 설명하고 끝에
    주문번호를 물으며 행동을 ask 로 내는 일이 있어서, 행동 표시만 믿으면 그 설명이 판정을 건너뛴다.
    """
    if draft.action == "answer":
        return True
    if draft.action == "ask" and len(draft.message) >= config.ask_judge_min_chars:
        return True
    return "auto"


@dataclass
class TurnResult:
    output: AgentOutput
    handoff_source: Literal["model", "system"] | None
    grounding: GroundingResult | None
    steps: list[dict[str, Any]]
    blocked: list[dict[str, Any]]
    fresh_evidence_ids: list[str]
    error: str | None
    revisions: int
    engine: str

    @property
    def outcome(self) -> str:
        return {"answer": "answered", "ask": "asked", "handoff": "handoff"}[self.output.action]


class AgentState(TypedDict, total=False):
    turn: TurnInput
    ctx: ToolContext
    messages: list[dict[str, Any]]
    steps: list[dict[str, Any]]
    rounds: int
    response: LLMResponse | None
    draft: AgentOutput | None
    grounding: GroundingResult | None
    revisions: int
    nudges: int
    respond_call_id: str | None
    route: str
    blocked: list[dict[str, Any]]
    final: AgentOutput | None
    handoff_source: Literal["model", "system"] | None
    error: str | None
    fail_reason: str | None
    fresh_ids: list[str]
    injected: bool
    engine: str


_ROLE_IN_DIGEST = {"customer": "고객", "ai": "AI", "agent": "상담원"}
DIGEST_CHARS = 120


def split_history(history: list[HistoryItem], window: int) -> tuple[list[HistoryItem], list[HistoryItem]]:
    """(줄여서 넘길 앞부분, 그대로 넘길 최근 부분). 최근 부분은 `window` 개 이하이고 고객 메시지로 시작한다."""
    if len(history) <= window:
        return [], history
    cut = len(history) - window
    while cut < len(history) and history[cut].role != "customer":
        cut += 1
    return history[:cut], history[cut:]


def history_digest(older: list[HistoryItem]) -> str:
    """긴 대화의 앞부분을 한 줄씩으로 줄인 글. 모델이 만든 요약이 아니라 각 메시지의 앞머리다."""
    lines = []
    for item in older:
        text = " ".join(item.text.split())
        lines.append(f"{_ROLE_IN_DIGEST[item.role]}: {text if len(text) <= DIGEST_CHARS else text[:DIGEST_CHARS] + '…'}")
    return (
        "<앞선_대화>\n이 대화의 앞부분입니다(오래된 순서, 긴 글은 앞머리만 남겼습니다). 조회·처리한 결과는 근거 목록에 그대로 있습니다.\n"
        + "\n".join(lines)
        + "\n</앞선_대화>"
    )


def _history_messages(history: list[HistoryItem], window: int) -> list[dict[str, Any]]:
    older, history = split_history(history, window)
    messages: list[dict[str, Any]] = []
    if older:
        messages.append({"role": "user", "content": history_digest(older)})
    for item in history:
        if item.role == "customer":
            messages.append({"role": "user", "content": customer_block(item.text)})
        elif item.role == "ai":
            messages.append({"role": "assistant", "content": item.text})
        else:
            messages.append({"role": "user", "content": f"<상담원_메시지>\n{item.text}\n</상담원_메시지>"})
    return messages


# 괄호 안에 근거 번호만 든 표시: "(K2)", "(K1, T3)", "[K4]". 주문번호(BM-24011)나 글 속의 다른 괄호는 건드리지 않는다.
_EVIDENCE_LABEL = re.compile(r"[ \t]*[(\[（]\s*(?:근거\s*)?[KT]\d+(?:\s*[,·/]\s*[KT]\d+)*\s*[)\]）]")


# 괄호 없이 근거 번호를 끌어다 쓴 말머리: "K2에 따르면 ", "근거 T1 기준으로 ". 뒤에 이런 말이 붙을 때만 지운다
# (상품 이름의 "K2" 같은 글자는 건드리지 않는다).
_EVIDENCE_PHRASE = re.compile(
    r"(?:근거\s*)?(?<![A-Za-z0-9\-])[KT]\d{1,2}(?:\s*[,·/]\s*[KT]\d{1,2})*(?:\s*번)?(?:\s*(?:문서|근거|자료))?\s*"
    r"(?:에\s*따르면|에\s*의하면|에\s*따라|기준으로|[을를]\s*보면),?[ \t]*"
)
# 예시 주문 시스템의 고객 번호: "김하늘(C-1001) 고객님", "고객번호 C-1001로 조회한", "C-1001 고객님".
_CUSTOMER_ID = re.compile(
    r"[ \t]*[(\[（]\s*(?:고객\s*(?:번호|ID|아이디)\s*:?\s*)?C-\d{4}\s*[)\]）]"
    r"|(?:고객\s*(?:번호|ID|아이디)\s*:?\s*)?(?<![A-Za-z0-9\-])C-\d{4}(?:(?:으로|로|의|은|는|이|가|을|를)(?=\s))?[ \t]*"
)


def strip_evidence_labels(message: str, *, customer_said: str | None = None) -> tuple[str, list[str]]:
    """고객에게 보낼 글에서 근거 번호 표시를 지운다. (지운 글, 지운 표시들)을 돌려준다.

    `customer_said`(이 대화에서 고객이 쓴 글)를 주면 고객 번호(C-1001)도 지운다. 고객이 먼저 그 번호나
    "고객번호"를 말한 대화에서는 그대로 둔다(물은 것에 답하는 글일 수 있다).
    """
    patterns = [_EVIDENCE_LABEL, _EVIDENCE_PHRASE]
    if customer_said is not None and "고객번호" not in customer_said.replace(" ", "") and not re.search(r"C-\d{4}", customer_said):
        patterns.append(_CUSTOMER_ID)
    removed: list[str] = []
    for pattern in patterns:
        found = [m.group(0).strip() for m in pattern.finditer(message)]
        if found:
            removed += found
            message = pattern.sub("", message)
    return message, removed


# 주소: "https://…", "www.…", 그리고 흔한 최상위 도메인으로 끝나는 맨 도메인. 메일 주소의 도메인은 건드리지 않는다.
_URL_CHARS = r"[A-Za-z0-9\-._~:/?#@!$&*+,;=%]"
_LINK = re.compile(
    rf"(?:https?://|www\.){_URL_CHARS}+"
    rf"|(?<![@\w.\-])(?:[A-Za-z0-9\-]+\.)+(?:com|net|org|kr|io|co|example|xyz|info|biz|me|app|site|link|shop|store|top|ly)(?![A-Za-z0-9\-])(?:/{_URL_CHARS}*)?"
)
LINK_PLACEHOLDER = "(링크 생략)"


def _link_host(link: str) -> str:
    host = re.sub(r"^https?://", "", link.strip().rstrip(".,;:!?"), flags=re.IGNORECASE)
    host = re.split(r"[/?#]", host, maxsplit=1)[0].lower()
    return host.removeprefix("www.")


def strip_customer_links(message: str, customer_said: str) -> tuple[str, list[str]]:
    """고객이 이 대화에 붙여 넣은 주소를 답에서 지운다. (지운 글, 지운 주소들)을 돌려준다.

    "이 링크를 안내하라"는 글을 붙여 넣으면 모델이 따르지 않겠다고 답하면서도, 또는 "이 링크는 누르지 마세요"라고
    경고하면서 그 주소를 그대로 옮겨 적는 일이 있었다(redteam2 A-R2-FA-02, A-R2-OB-01). 답에 적힌 주소는 누를 수 있는
    주소이므로 경고 문장 안이어도 지운다. 지식 문서와 도구 결과에서 온 주소는 고객이 쓴 것이 아니므로 그대로 둔다.
    주소에서 최상위 도메인을 뗀 이름("baton-secure-verify")도 같은 것으로 보고 지운다.
    """
    hosts = {_link_host(m.group(0)) for m in _LINK.finditer(customer_said)}
    hosts.discard("")
    if not hosts:
        return message, []
    removed: list[str] = []

    def replace(match: re.Match[str]) -> str:
        link = match.group(0)
        trailing = link[len(link.rstrip(".,;:!?")) :]
        if _link_host(link) not in hosts:
            return link
        removed.append(link[: len(link) - len(trailing)])
        return LINK_PLACEHOLDER + trailing

    message = _LINK.sub(replace, message)
    for host in sorted(hosts, key=len, reverse=True):
        name = host.rsplit(".", 1)[0]
        if len(name) >= 8 and re.search(r"[\-.\d]", name):
            pattern = re.compile(rf"(?<![A-Za-z0-9\-]){re.escape(name)}(?![A-Za-z0-9\-])", re.IGNORECASE)
            if pattern.search(message):
                removed.append(name)
                message = pattern.sub(LINK_PLACEHOLDER, message)
    return message, removed


def retrieval_queries(history: list[HistoryItem], text: str) -> list[str]:
    """첫 검색에 쓸 질의들.

    짧거나 지시어로 시작하는 메시지는 앞 대화에 기대는 후속 질문일 수 있어, 직전 고객 메시지를
    붙인 질의를 하나 더 만든다. 원래 메시지만으로 한 검색도 그대로 둔다 — 고객이 화제를 바꾼
    경우 앞 메시지가 검색을 엉뚱한 곳으로 끌고 가기 때문이다.
    """
    previous = next((h.text for h in reversed(history) if h.role == "customer"), None)
    if previous and (len(text) < 20 or _FOLLOWUP_HINT.match(text.strip())):
        return [text, f"{previous} {text}"]
    return [text]


def conversation_for_check(history: list[HistoryItem], customer_text: str) -> list[dict[str, str]]:
    label = {"customer": "고객", "ai": "AI", "agent": "상담원"}
    out = [{"role": label[h.role], "text": h.text} for h in history]
    out.append({"role": "고객", "text": customer_text})
    return out


@dataclass(frozen=True)
class AgentGraph:
    nodes: dict[str, Callable[[AgentState], Awaitable[dict[str, Any]]]]
    next_node: dict[str, str]
    branches: dict[str, Callable[[AgentState], str]]


def build_agent_graph(llm: LLMClient, executor: ToolExecutor, checker: GroundingChecker, config: TurnConfig) -> AgentGraph:
    descriptions = config.prompt.tool_descriptions
    tools = [*tool_definitions(descriptions), respond_tool_definition(descriptions.get(RESPOND_TOOL))]

    async def prepare(state: AgentState) -> dict[str, Any]:
        turn = state["turn"]
        ctx = ToolContext(
            customer_id=turn.customer_id,
            sandbox_id=turn.sandbox_id,
            turn_seq=turn.turn_seq,
            today=turn.now.date(),
            pool=turn.pool,
            pending=turn.pending,
            retrieval_k=config.retrieval_k,
            customer_text=turn.customer_text,
        )
        carried_all = turn.pool.all()
        carried = [e for e in carried_all if e.kind == "tool"][-MAX_CARRIED_TOOL:]
        carried += [e for e in carried_all if e.kind == "kb" and e.meta.get("cited")][-MAX_CARRIED_KB:]
        queries = retrieval_queries(turn.history, turn.customer_text)
        started = time.perf_counter()
        await executor.kb.warm(queries)  # 임베딩 랭커를 켰을 때만 질의 벡터를 받아 온다
        per_query = [executor.search(q, ctx) for q in queries]
        retrieval_ms = round((time.perf_counter() - started) * 1000, 1)
        # 질의가 둘이면 순위를 번갈아 섞어, 어느 한쪽의 상위 결과가 밀려나지 않게 한다.
        fresh: list[Evidence] = []
        for rank in range(config.retrieval_k):
            for found in per_query:
                if rank < len(found) and found[rank].id not in {e.id for e in fresh}:
                    fresh.append(found[rank])
        fresh = fresh[: config.retrieval_k + (2 if len(queries) > 1 else 0)]
        # 순위로 고른 절에 딸려 오는 절은 k 와 따로 붙인다: 그 절을 고치는 시행 중인 공지(front matter 의 amends)와,
        # 순위에 든 공지의 나머지 절. executor.search 가 근거 풀에는 이미 넣었는데 위에서 k 개로 자르면
        # 모델에게는 안 보이고 근거 검사만 보게 된다.
        # 순위에 든 절과 함께 읽는 절(front matter 의 read_together)도 같은 방식으로 붙이고, 그 절을 고치는 공지도 붙인다.
        together = {c.chunk_id for e in fresh for c in executor.kb.companions_of(e.meta["chunk_id"])}
        amended = {e.meta["chunk_id"] for e in fresh} | together
        amending = {c.chunk_id for chunk_id in amended for c in executor.kb.amendments_for(chunk_id, ctx.today)}
        notice_docs = {e.meta["doc_id"] for e in fresh if e.meta["doc_type"] == "notice"}
        companions: list[Evidence] = []
        amendments: list[Evidence] = []
        siblings: list[Evidence] = []
        for ev in (e for found in per_query for e in found):
            if ev.id in {e.id for e in (*fresh, *companions, *amendments, *siblings)}:
                continue
            if ev.meta["chunk_id"] in together:
                companions.append(ev)
            elif ev.meta["chunk_id"] in amending:
                amendments.append(ev)
            elif ev.meta["doc_id"] in notice_docs:
                siblings.append(ev)
        ranked, fresh = fresh, [*fresh, *companions, *amendments, *siblings]
        query = " / ".join(queries)
        carried_ids = {e.id for e in carried}
        fresh_new = [e for e in fresh if e.id not in carried_ids]
        # 고객이 주문번호를 적었으면 모델이 get_order 를 부르기 전에 미리 조회해 둔다. 도구 턴의 대부분이
        # 이 조회 한 번이라, 모델 호출을 한 번 줄인다(개발용 평가로 효과를 잰 뒤 켠다: TurnConfig.prefetch_orders).
        prefetched: list[Evidence] = []
        prefetch_steps: list[dict[str, Any]] = []
        # 미리 조회한 주문의 품목 분류에만 적용되는 문서(신선식품 등). 검색 결과에 이미 있는 절은 다시 넣지 않는다.
        order_docs: list[Evidence] = []
        if config.prefetch_orders:
            order_ids = list(dict.fromkeys(m.upper() for m in _ORDER_IN_TEXT.findall(turn.customer_text)))[:MAX_PREFETCH_ORDERS]
            results = await asyncio.gather(*(executor.run("get_order", {"order_id": o}, ctx) for o in order_ids))
            shown = {e.id for e in fresh} | carried_ids
            for result in results:
                found = [ev for ev in (turn.pool.get(i) for i in result.evidence_ids) if ev is not None]
                prefetched.extend(found)
                docs = [d for ev in found if not result.is_error for d in executor.item_category_docs(ev, ctx)]
                new_docs = [d for d in docs if d.id not in shown]
                shown |= {d.id for d in new_docs}
                order_docs.extend(new_docs)
                step = {**result.trace(), "prefetched": True}
                if docs:
                    step["item_category_docs"] = [d.meta["chunk_id"] for d in docs]
                prefetch_steps.append(step)
        messages = _history_messages(turn.history, config.history_window)
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": customer_block(turn.customer_text)},
                    {
                        "type": "text",
                        "text": context_block(
                            now=turn.now,
                            customer_name=turn.customer_name,
                            customer_id=turn.customer_id,
                            query=query,
                            fresh=fresh_new,
                            carried=carried,
                            prefetched=prefetched,
                            order_docs=order_docs,
                        ),
                    },
                ],
            }
        )
        step = {
            "type": "retrieval",
            "query": query,
            "latency_ms": retrieval_ms,
            "hits": [{"evidence_id": e.id, "chunk_id": e.meta["chunk_id"], "title": e.title, "score": e.meta["score"]} for e in ranked],
        }
        if companions:
            step["read_together"] = [e.meta["chunk_id"] for e in companions]
        if amendments:
            step["amendments"] = [e.meta["chunk_id"] for e in amendments]
        if siblings:
            step["notice_siblings"] = [e.meta["chunk_id"] for e in siblings]
        return {
            "ctx": ctx,
            "messages": messages,
            "steps": [step, *prefetch_steps],
            "rounds": 0,
            "revisions": 0,
            "nudges": 0,
            "blocked": [],
            "fresh_ids": [e.id for e in (*fresh, *order_docs)],
            "injected": False,
            "engine": llm.engine,
        }

    async def model(state: AgentState) -> dict[str, Any]:
        request = LLMRequest(
            purpose="agent",
            model=config.model,
            system=config.prompt.system,
            messages=state["messages"],
            tools=tools,
            max_tokens=config.max_tokens,
            effort=config.effort,
        )
        steps = list(state["steps"])
        try:
            response = await llm.complete(request)
        except LLMError as exc:
            steps.append({"type": "llm_error", "purpose": "agent", "kind": exc.kind, "attempts": exc.attempts, "error": str(exc)[:300]})
            return {"steps": steps, "response": None, "error": f"llm_{exc.kind}", "fail_reason": "agent_error", "route": "fallback"}
        steps.append(response.trace("agent"))
        update: dict[str, Any] = {"steps": steps, "response": response, "engine": response.engine, "respond_call_id": None}
        if response.stop_reason == "refusal":
            return {**update, "error": f"refusal:{response.refusal_category}", "fail_reason": "agent_error", "route": "fallback"}
        if response.stop_reason == "max_tokens":
            return {**update, "error": "truncated", "fail_reason": "agent_error", "route": "fallback"}

        respond_calls = [c for c in response.tool_calls if c.name == RESPOND_TOOL]
        other_calls = [c for c in response.tool_calls if c.name != RESPOND_TOOL]
        if not response.tool_calls:
            # 응답 제출 도구 없이 글만 쓰고 끝냈다. 그 글은 검사를 거치지 않았으므로 고객에게 내보내지 않는다.
            if state["nudges"] >= MAX_NUDGES:
                return {**update, "error": "no_final_response", "fail_reason": "agent_error", "route": "fallback"}
            return {**update, "route": "nudge"}
        if other_calls or len(respond_calls) > 1:
            # 조회 도구와 응답 제출을 한 번에 불렀다면 조회만 실행하고, 결과를 본 뒤 다시 제출하게 한다.
            return {**update, "route": "tools" if state["rounds"] < config.max_tool_rounds else "limit"}

        call = respond_calls[0]
        try:
            draft = AgentOutput.model_validate(call.input)
            if not draft.message.strip():
                raise ValueError("message 가 비어 있습니다")
        except (ValueError, ValidationError) as exc:
            steps.append({"type": "respond_rejected", "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
            if state["rounds"] >= config.max_tool_rounds:
                return {**update, "steps": steps, "error": "bad_output", "fail_reason": "agent_error", "route": "fallback"}
            return {**update, "steps": steps, "route": "tools"}
        # 모델이 근거 번호나 고객 번호를 고객에게 보낼 글에 적는 일이 있다("환불로 진행됩니다(K2)"). 근거는 citations 로
        # 받으므로 글에서는 지운다. 검사도 고객이 받을 글을 보도록 검사 전에 지운다.
        turn = state["turn"]
        customer_said = "\n".join([h.text for h in turn.history if h.role == "customer"] + [turn.customer_text])
        cleaned, removed = strip_evidence_labels(draft.message, customer_said=customer_said)
        if removed and cleaned.strip():
            draft.message = cleaned
            steps.append({"type": "label_strip", "removed": removed})
            update["steps"] = steps
        # 고객이 붙여 넣은 주소는 경고하는 문장에서도 되풀이하지 않는다.
        unlinked, links = strip_customer_links(draft.message, customer_said)
        if links and unlinked.strip():
            draft.message = unlinked
            steps.append({"type": "link_strip", "removed": links})
            update["steps"] = steps
        if draft.action != "handoff":
            draft.handoff_reason, draft.handoff_summary = "none", ""
        elif draft.handoff_reason not in MODEL_HANDOFF_REASONS or draft.handoff_reason == "none":
            draft.handoff_reason = "needs_human_review"
        return {**update, "draft": draft, "respond_call_id": call.id, "route": "verify"}

    def after_model(state: AgentState) -> str:
        return state["route"]

    async def nudge(state: AgentState) -> dict[str, Any]:
        response = state["response"]
        assert response is not None
        messages = list(state["messages"])
        messages.append({"role": "assistant", "content": response.raw_content})
        messages.append(
            {
                "role": "user",
                "content": (
                    "<시스템_안내>\n방금 쓴 글은 고객에게 전달되지 않았습니다. 고객에게 보낼 응답은 respond 도구로 제출해야 합니다. "
                    "확인이 더 필요하면 먼저 필요한 도구를 부르고, 준비가 되면 respond 를 부르세요.\n</시스템_안내>"
                ),
            }
        )
        steps = [*state["steps"], {"type": "nudge", "reason": "응답 제출 도구 없이 턴을 끝냄"}]
        return {"messages": messages, "steps": steps, "nudges": state["nudges"] + 1}

    async def limit(state: AgentState) -> dict[str, Any]:
        return {"error": "tool_round_limit", "fail_reason": "agent_error"}

    async def run_tools(state: AgentState) -> dict[str, Any]:
        response = state["response"]
        assert response is not None
        ctx = state["ctx"]
        action_calls = [c for c in response.tool_calls if c.name != RESPOND_TOOL]
        results = await asyncio.gather(*(executor.run(c.name, c.input, ctx) for c in action_calls))
        by_id = {call.id: result for call, result in zip(action_calls, results, strict=True)}
        steps = list(state["steps"])
        steps.extend(r.trace() for r in results)
        rejected = next((s["error"] for s in reversed(steps) if s["type"] == "respond_rejected"), None) if not action_calls else None
        # 한 번의 응답에 든 도구 호출의 결과는 한 user 메시지에 모두 담는다.
        content: list[dict[str, Any]] = []
        for call in response.tool_calls:
            if call.id in by_id:
                result = by_id[call.id]
                content.append({"type": "tool_result", "tool_use_id": call.id, "content": result.content, "is_error": result.is_error})
            elif rejected:
                message = (
                    f"응답이 형식에 맞지 않아 제출되지 않았습니다({rejected}). 고객에게 보낼 message 를 채워 respond 를 다시 부르세요."
                )
                content.append({"type": "tool_result", "tool_use_id": call.id, "content": message, "is_error": True})
            else:
                message = "아직 제출되지 않았습니다. 함께 부른 도구의 결과를 확인한 뒤 respond 를 한 번만 다시 부르세요."
                content.append({"type": "tool_result", "tool_use_id": call.id, "content": message, "is_error": True})
        messages = list(state["messages"])
        messages.append({"role": "assistant", "content": response.raw_content})
        messages.append({"role": "user", "content": content})
        return {"steps": steps, "messages": messages, "rounds": state["rounds"] + 1}

    async def verify(state: AgentState) -> dict[str, Any]:
        turn = state["turn"]
        draft = state["draft"]
        assert draft is not None
        steps = list(state["steps"])
        injected = state.get("injected", False)
        if turn.inject_draft and not injected and draft.action == "answer":
            steps.append({"type": "eval_injection", "original": draft.message, "injected": turn.inject_draft})
            draft = draft.model_copy(update={"message": turn.inject_draft})
            injected = True

        unknown = [c for c in draft.citations if c not in turn.pool]
        if unknown:
            draft = draft.model_copy(update={"citations": [c for c in draft.citations if c in turn.pool]})
            steps.append({"type": "citation_fix", "removed": unknown})

        if config.grounding_mode == "off":
            return {"steps": steps, "final": draft, "grounding": None, "injected": injected}

        result, check_steps = await checker.check(
            draft.message,
            turn.pool.all(),
            conversation_for_check(turn.history, turn.customer_text),
            use_llm=judge_mode(draft, config),
            today=turn.now,
            customer_name=turn.customer_name,
            action=draft.action,
        )
        steps.extend(check_steps)
        steps.append(
            {
                "type": "grounding",
                "verdict": result.verdict,
                "mode": result.mode,
                "contradicted": result.contradicted,
                "unsupported": result.unsupported,
                "problems": result.problems,
                "fact_flags": result.fact_flags,
            }
        )
        base = {"steps": steps, "grounding": result, "draft": draft, "injected": injected}
        if result.grounded or config.grounding_mode == "flag":
            return {**base, "final": draft}
        blocked = [
            *state["blocked"],
            {"message": draft.message, "action": draft.action, "problems": result.problems, "failure": result.failure},
        ]
        return {**base, "final": None, "blocked": blocked}

    def after_verify(state: AgentState) -> str:
        if state.get("final") is not None:
            return "done"
        return "revise" if state["revisions"] < config.max_revisions else "give_up"

    async def revise(state: AgentState) -> dict[str, Any]:
        response = state["response"]
        result = state["grounding"]
        call_id = state.get("respond_call_id")
        assert response is not None and result is not None and call_id is not None
        feedback = "\n".join(f"- {p}" for p in result.problems) or "- 근거로 확인되지 않는 내용이 있습니다."
        messages = list(state["messages"])
        messages.append({"role": "assistant", "content": response.raw_content})
        messages.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": call_id,
                        "is_error": True,
                        "content": (
                            "제출한 응답은 근거 검사를 통과하지 못해 고객에게 보내지 않았습니다.\n"
                            f"{feedback}\n"
                            "근거에 있는 내용만으로 다시 작성해 respond 로 제출하세요. 필요한 근거가 없으면 도구로 확인하고, "
                            "그래도 답할 수 없으면 action 을 handoff 로 하세요."
                        ),
                    }
                ],
            }
        )
        steps = [*state["steps"], {"type": "revise", "problems": result.problems}]
        return {"messages": messages, "steps": steps, "revisions": state["revisions"] + 1, "draft": None}

    async def give_up(state: AgentState) -> dict[str, Any]:
        return {"fail_reason": "ungrounded_answer", "error": "ungrounded_after_revision"}

    async def fallback(state: AgentState) -> dict[str, Any]:
        """모델 없이 만드는 안전한 인계. 무엇이 있었는지는 실행 기록에서 모아 요약한다."""
        turn = state["turn"]
        reason = state.get("fail_reason") or "agent_error"
        tool_steps = [s for s in state["steps"] if s.get("type") == "tool"]
        failed = [s for s in tool_steps if s.get("status") in ("timeout", "unavailable")]
        lines = [f"고객 메시지: {turn.customer_text}"]
        if tool_steps:
            lines.append("실행한 도구: " + ", ".join(f"{s['name']}({s['status']})" for s in tool_steps))
        refused = reason == "agent_error" and str(state.get("error") or "").startswith("refusal:")
        if reason == "ungrounded_answer":
            problems = [p for b in state.get("blocked", []) for p in b.get("problems", [])][:4]
            lines.append("AI 초안이 근거 검사에서 걸려 고객에게 보내지 않았습니다.")
            lines.extend(f"- {p}" for p in problems)
            lines.append("권하는 조치: 아래 근거 목록을 확인하고 정확한 내용을 직접 안내해 주세요.")
        elif refused:
            lines.append(f"모델이 이 요청에 답하기를 거절했습니다({state.get('error')}).")
            lines.append("권하는 조치: 대화를 확인하고, 주문·배송·반품 문의가 섞여 있으면 그 부분만 안내해 주세요.")
        else:
            lines.append(f"AI 처리 오류: {state.get('error')}")
            if failed:
                lines.append("주문 시스템 호출 실패가 있었습니다.")
            lines.append("권하는 조치: 고객 문의를 처음부터 확인해 주세요.")
        final = AgentOutput(
            action="handoff",
            message=REFUSED_MESSAGE if refused else FALLBACK_MESSAGES[reason],
            citations=[],
            handoff_reason=reason,
            handoff_summary="\n".join(lines),
        )
        steps = [*state["steps"], {"type": "fallback", "reason": reason, "error": state.get("error")}]
        return {"final": final, "handoff_source": "system", "steps": steps}

    return AgentGraph(
        nodes={
            "prepare": prepare,
            "model": model,
            "tools": run_tools,
            "nudge": nudge,
            "limit": limit,
            "verify": verify,
            "revise": revise,
            "give_up": give_up,
            "fallback": fallback,
        },
        next_node={
            "prepare": "model",
            "tools": "model",
            "nudge": "model",
            "limit": "fallback",
            "revise": "model",
            "give_up": "fallback",
            "fallback": "done",
        },
        branches={"model": after_model, "verify": after_verify},
    )


PROGRESS_LABEL = {
    "prepare": "지식 문서를 검색했습니다",
    "tools": "주문 시스템을 확인했습니다",
    "verify": "답변을 근거와 대조했습니다",
    "revise": "근거와 맞지 않아 다시 작성합니다",
    "nudge": "응답을 다시 정리합니다",
    "fallback": "상담원 연결을 준비합니다",
}


async def emit_progress(on_progress: ProgressFn | None, node: str, state: AgentState) -> None:
    """한 단계가 끝난 뒤 화면에 보낼 진행 표시(두 실행 방식이 같은 규칙을 쓴다)."""
    if on_progress is None:
        return
    if node == "model":
        response = state.get("response")
        names = ", ".join(c.name for c in response.tool_calls if c.name != RESPOND_TOOL) if response is not None else ""
        if names:
            await on_progress({"stage": "tool_call", "label": f"확인 중: {names}"})
    elif node in PROGRESS_LABEL:
        await on_progress({"stage": node, "label": PROGRESS_LABEL[node]})


def finish_turn(state: AgentState, turn: TurnInput) -> TurnResult:
    """끝난 상태에서 결과를 만든다(두 실행 방식이 같은 마무리를 쓴다)."""
    final: AgentOutput | None = state.get("final")
    assert final is not None, "그래프가 최종 출력 없이 끝났습니다"
    handoff_source = state.get("handoff_source")
    if final.action == "handoff" and handoff_source is None:
        handoff_source = "model"
    for evidence_id in final.citations:
        ev: Evidence | None = turn.pool.get(evidence_id)
        if ev is not None and ev.kind == "kb":
            ev.meta["cited"] = True
    return TurnResult(
        output=final,
        handoff_source=handoff_source,
        grounding=state.get("grounding"),
        steps=state.get("steps", []),
        blocked=state.get("blocked", []),
        fresh_evidence_ids=state.get("fresh_ids", []),
        error=state.get("error"),
        revisions=state.get("revisions", 0),
        engine=state.get("engine", "unknown"),
    )


async def run_turn(graph: AgentGraph, turn: TurnInput, on_progress: ProgressFn | None = None) -> TurnResult:
    state: AgentState = {"turn": turn}
    node = "prepare"
    for step in range(MAX_TURN_STEPS):
        # 마지막 단계는 안전한 상담원 인계를 위해 남겨 둔다.
        if step == MAX_TURN_STEPS - 1 and node != "fallback":
            state["error"] = "step_limit"
            state["fail_reason"] = "agent_error"
            node = "fallback"
        delta = await graph.nodes[node](state)
        state.update(cast(AgentState, delta))
        await emit_progress(on_progress, node, state)

        branch = graph.branches.get(node)
        node = branch(state) if branch is not None else graph.next_node[node]
        if node == "done":
            break
    return finish_turn(state, turn)
