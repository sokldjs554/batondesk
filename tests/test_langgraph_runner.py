"""LangGraph 실행기가 직접 쓴 반복문과 같은 결과를 내는지.

`test_agent_graph.py` 의 모든 시험이 두 실행기로 돌아 단계별 동작을 맞춘다. 여기서는 서비스 전체(규칙 엔진 대역, 개발용 문항)를
두 실행기로 돌려 고객이 보는 답, 인계, 도구 호출, 주문 상태, 턴 기록이 같은지, 진행 표시가 같은 순서인지 본다.
실제 모델로 같은지는 `docs/evaluation.md` 6.37절에 따로 잰 값이 있다. 규칙 엔진은 실제 모델이 아니다.
"""

from __future__ import annotations

import asyncio
from typing import Any

from batondesk.evals import agent_runner
from batondesk.evals.__main__ import DATA
from batondesk.evals.data import load_agent_cases
from batondesk.llm.scripted import RuleLLM
from batondesk.service import SupportService
from batondesk.settings import Settings
from batondesk.store.db import Database


def _service(runner: str) -> SupportService:
    settings = Settings(agent_runner=runner)  # type: ignore[arg-type]
    settings.resolution_check = False
    settings.daily_usd_cap = 1e9
    settings.max_customer_turns = 50
    return SupportService(settings, llm=RuleLLM(), db=Database(":memory:"))


def _comparable(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "ai_messages": run["ai_messages"],
        "final_action": run["final_action"],
        "handed_off": run["handed_off"],
        "handoff_reason": run["handoff_reason"],
        "handoff_source": run["handoff_source"],
        "tools": run["tools"],
        "end_state": run["end_state"],
        "turns": [
            {
                k: t[k]
                for k in ("outcome", "llm_calls", "tool_calls", "tool_errors", "revisions", "blocked_count", "grounding_verdict", "error")
            }
            for t in run["turns"]
        ],
        "step_types": [[s["type"] for s in turn["detail"]["steps"]] for turn in run["trace"]],
    }


async def _run_all(runner: str) -> list[dict[str, Any]]:
    service = _service(runner)
    cases = load_agent_cases(DATA, "dev")
    return [_comparable(await agent_runner.run_case_once(service, case, 1)) for case in cases]


def test_whole_service_gives_the_same_results_with_either_runner() -> None:
    loop_rows = asyncio.run(_run_all("loop"))
    graph_rows = asyncio.run(_run_all("langgraph"))
    assert len(loop_rows) == len(graph_rows) > 60
    different = [i for i, (a, b) in enumerate(zip(loop_rows, graph_rows, strict=True)) if a != b]
    assert not different, f"두 실행기의 결과가 다른 개발용 문항 위치: {different}"


def test_the_runner_is_recorded_on_the_turn() -> None:
    async def go(runner: str) -> str:
        service = _service(runner)
        case = load_agent_cases(DATA, "dev")[0]
        run = await agent_runner.run_case_once(service, case, 1)
        return str(run["trace"][0]["detail"]["runner"])

    assert asyncio.run(go("loop")) == "loop"
    assert asyncio.run(go("langgraph")) == "langgraph"


def test_the_default_runner_does_not_import_langgraph() -> None:
    import subprocess
    import sys

    code = (
        "import sys; from batondesk.settings import Settings; from batondesk.service import SupportService; "
        "assert Settings().agent_runner == 'loop'; assert 'langgraph' not in sys.modules"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
