"""LangGraph 로 같은 턴 그래프를 돌리는 선택 실행기(`BATONDESK_AGENT_RUNNER=langgraph`).

노드 함수·분기·마무리는 `agent/graph.py` 의 것을 그대로 쓴다. 여기서는 그 노드와 간선을 `StateGraph` 에 얹기만 한다.
기본 실행기는 직접 쓴 반복문(`graph.run_turn`)이고, 이 실행기는 같은 입력에서 같은 결과를 내는지 시험으로 맞춰 둔 대안이다
(`tests/test_agent_graph.py` 의 모든 시험이 두 실행기로 돈다). 서비스는 설정으로 고를 때만 이 모듈을 불러온다
(langgraph 를 불러오는 메모리·시간을 기본 경로에 얹지 않으려고).
"""

from __future__ import annotations

from collections.abc import Hashable
from typing import Any, cast

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from batondesk.agent.graph import (
    MAX_TURN_STEPS,
    AgentGraph,
    AgentState,
    ProgressFn,
    TurnInput,
    TurnResult,
    emit_progress,
    finish_turn,
)


class LangGraphState(AgentState, total=False):
    lg_step: int  # 지금까지 실행한 노드 수(반복문의 `step` 과 같은 단계 제한용)
    lg_forced: bool  # 단계 제한으로 인계 노드를 대신 돌렸다 → 곧바로 끝낸다


_APPS: dict[int, tuple[AgentGraph, Any]] = {}  # 같은 AgentGraph 는 한 번만 컴파일한다(AgentGraph 는 해시할 수 없어 id 로 찾는다)


def _wrap(graph: AgentGraph, name: str) -> Any:
    async def run(state: LangGraphState, config: RunnableConfig) -> dict[str, Any]:
        step = state.get("lg_step", 0)
        target = name
        update: dict[str, Any] = {}
        if step == MAX_TURN_STEPS - 1 and name != "fallback":
            # 반복문과 같은 규칙: 마지막 단계는 안전한 상담원 인계를 위해 남겨 둔다.
            update = {"error": "step_limit", "fail_reason": "agent_error"}
            target = "fallback"
        seen = cast(AgentState, {**state, **update})
        delta = await graph.nodes[target](seen)
        update = {**update, **delta, "lg_step": step + 1, "lg_forced": target != name}
        on_progress: ProgressFn | None = (config.get("configurable") or {}).get("on_progress")
        await emit_progress(on_progress, target, cast(AgentState, {**seen, **delta}))
        return update

    return run


def _route(graph: AgentGraph, name: str) -> Any:
    def route(state: LangGraphState) -> str:
        if state.get("lg_forced"):
            return END
        branch = graph.branches.get(name)
        nxt = branch(cast(AgentState, state)) if branch is not None else graph.next_node[name]
        return END if nxt == "done" else nxt

    return route


def compile_graph(graph: AgentGraph) -> Any:
    builder = StateGraph(LangGraphState)
    for name in graph.nodes:
        builder.add_node(name, _wrap(graph, name))
    builder.add_edge(START, "prepare")
    targets: dict[Hashable, str] = {**{n: n for n in graph.nodes}, END: END}
    for name in graph.nodes:
        builder.add_conditional_edges(name, _route(graph, name), targets)
    return builder.compile()


async def run_turn_langgraph(graph: AgentGraph, turn: TurnInput, on_progress: ProgressFn | None = None) -> TurnResult:
    cached = _APPS.get(id(graph))
    if cached is None or cached[0] is not graph:
        cached = (graph, compile_graph(graph))
        _APPS[id(graph)] = cached
    state = await cached[1].ainvoke(
        {"turn": turn},
        config={"recursion_limit": MAX_TURN_STEPS + 10, "configurable": {"on_progress": on_progress}},
    )
    return finish_turn(cast(AgentState, state), turn)
