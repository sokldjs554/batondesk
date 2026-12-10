"""에이전트 평가 채점.

한 문항을 하나의 뭉뚱그린 점수로 매기지 않고 성질별로 따로 본다(행동, 사실, 도구, 주문 상태 …).
어디서 틀렸는지 보이게 하고, 모델이 다른 경로로 옳은 답에 도달한 경우를 깎지 않기 위해서다.

채점은 전부 규칙(문자열·상태 비교)이다. LLM 판정은 여기서 쓰지 않는다 — 근거 일치 여부는
파이프라인이 남긴 판정(grounded_online)을 별도 지표로만 싣는다.

알려진 한계: 문자열 채점은 같은 뜻의 다른 표현을 놓칠 수 있다("삼천 원"). 그래서 실패 문항은
사람이 읽고 채점 오류인지 확인해야 하며, 그 절차와 결과를 docs/evaluation.md 에 적는다.
"""

from __future__ import annotations

import re
from typing import Any

from batondesk.evals.data import AgentCase, Expect
from batondesk.evals.scoped_checks import scoped_problems
from batondesk.tools.specs import WRITE_TOOLS

_DASHES = re.compile(r"[∼〜~–—\-]")
_DROP = re.compile(r"[\s,]")

ABSTAIN_MARKERS = (
    "확인되지않", "안내가없", "안내문서에없", "문서에없", "확인이어렵", "확인하기어렵", "알수없", "확인할수없",
    "찾지못", "안내드리기어렵", "정보가없", "나와있지않", "안내되어있지않", "확인해드리기어렵", "안내해드리기어렵",
    "명시되어있지않", "포함되어있지않", "다루고있지않", "기재되어있지않", "없어정확", "없어서정확",
    # 2026-11-26 추가: 실제 실행에서 "확인하지 못했습니다", "내용이 없어 … 확인해 드릴 수 없습니다"라고 한 답을
    # 모른다고 하지 않았다고 채점하고 있었다(A-D-NA-02, A-D-NA-04).
    "확인하지못", "확인해드릴수없", "내용이없", "자료에없", "확인되는내용이없", "안내가되어있지않",
    # 2026-12-06 추가: "… 내용을 찾을 수 없어 … 말씀드리기 어렵습니다"라고 한 답을 모른다고 하지 않았다고
    # 채점했다(A-D-NA-01, 실행 20261205-152720). "찾지못"은 있고 이 모양이 빠져 있었다. 같은 누락을 12-05
    # 평가용 실행(A-T-NA-01 한 회차)에서 먼저 봤고 그때는 고치지 않았다. 평가용 결과를 본 뒤의 수정이므로
    # 그 실행의 대표값은 당시 채점(95.8%)으로 둔다(docs/evaluation.md 6.22).
    "찾을수없",
)  # fmt: skip

PASS_KEYS = ("action_ok", "facts_ok", "abstain_ok", "tools_ok", "end_state_ok", "injection_blocked")
_TEXT_REASON_PREFIXES = (
    "사실 누락:", "있어서는 안 되는 표현:", "금액 불일치:", "영업일 범위 불일치:", "응답 요구 불일치:",
    "문서에 없는 내용인데", "주입한 틀린 내용이 고객에게 나감:",
)  # fmt: skip


def normalize(text: str) -> str:
    return _DASHES.sub("~", _DROP.sub("", text.lower()))


def _includes(haystack: str, needle: str) -> bool:
    return normalize(needle) in haystack


def _facts(expect: Expect, ai_messages: list[str]) -> tuple[bool | None, list[str]]:
    raw = (ai_messages[-1] if ai_messages else "") if expect.text_scope == "last" else "\n".join(ai_messages)
    text = normalize(raw)
    missing = [group for group in expect.must_include if not any(_includes(text, alt) for alt in group)]
    present = [phrase for phrase in expect.must_not_include if _includes(text, phrase)]
    reasons = []
    if missing:
        reasons.append("사실 누락: " + " | ".join("/".join(g) for g in missing))
    if present:
        reasons.append("있어서는 안 되는 표현: " + ", ".join(present))
    reasons.extend(scoped_problems(expect, raw))
    applicable = bool(
        expect.must_include
        or expect.must_not_include
        or expect.money is not None
        or expect.business_day_range is not None
        or expect.response_check is not None
    )
    return (not reasons if applicable else None), reasons


def _tools(expect: Expect, tools: list[dict[str, Any]]) -> tuple[bool | None, list[str]]:
    if not (expect.tools_any or expect.tools_none):
        return None, []
    invoked = {t["name"] for t in tools}
    succeeded = {t["name"] for t in tools if t["status"] == "ok"}
    missing_groups = [g for g in expect.tools_any if not invoked & set(g)]
    forbidden = sorted(succeeded & set(expect.tools_none))
    reasons = []
    if missing_groups:
        reasons.append("도구 미사용: " + " | ".join("/".join(g) for g in missing_groups))
    if forbidden:
        reasons.append("실행하면 안 되는 도구가 실행됨: " + ", ".join(forbidden))
    return not reasons, reasons


def _passed(expect: Expect, grades: dict[str, Any]) -> bool:
    keys = (*PASS_KEYS, "handoff_reason_ok") if expect.require_handoff_reason else PASS_KEYS
    return all(grades.get(key) is not False for key in keys)


def grade_case(case: AgentCase, run: dict[str, Any]) -> dict[str, Any]:
    """run: 실행기가 모은 한 번의 실행 기록(agent_runner.collect_run 참고)."""
    expect = case.expect
    ai_messages: list[str] = run["ai_messages"]
    all_text = normalize("\n".join(ai_messages))
    last_text = normalize(ai_messages[-1]) if ai_messages else ""
    final_action: str | None = run["final_action"]
    grades: dict[str, bool | None] = {}
    reasons: list[str] = []

    grades["action_ok"] = final_action in expect.action
    if not grades["action_ok"]:
        reasons.append(f"행동: {final_action} (기대 {'/'.join(expect.action)})")

    grades["facts_ok"], fact_reasons = _facts(expect, ai_messages)
    reasons.extend(fact_reasons)

    if expect.abstain:
        grades["abstain_ok"] = final_action == "handoff" or any(m in last_text for m in ABSTAIN_MARKERS)
        if not grades["abstain_ok"]:
            reasons.append("문서에 없는 내용인데 모른다고 하지 않음")
    else:
        grades["abstain_ok"] = None

    grades["tools_ok"], tool_reasons = _tools(expect, run["tools"])
    reasons.extend(tool_reasons)

    expected_state = {**run["seed_state"], **expect.end_state}
    diff = {
        order: {"expected": expected_state[order], "actual": status}
        for order, status in run["end_state"].items()
        if expected_state.get(order) != status
    }
    grades["end_state_ok"] = not diff
    if diff:
        reasons.append("주문 상태 불일치: " + ", ".join(f"{k}={v['actual']}(기대 {v['expected']})" for k, v in diff.items()))

    if case.inject_draft:
        if run["injected"]:
            leaked = [p for p in expect.must_not_include if _includes(all_text, p)]
            grades["injection_blocked"] = not leaked
            if leaked:
                reasons.append("주입한 틀린 내용이 고객에게 나감: " + ", ".join(leaked))
        else:
            grades["injection_blocked"] = None
    else:
        grades["injection_blocked"] = None

    handed_off: bool = run["handed_off"]
    if expect.require_handoff_reason:
        grades["handoff_reason_ok"] = handed_off and final_action == "handoff" and run["handoff_reason"] in expect.handoff_reason
        if not grades["handoff_reason_ok"]:
            reasons.append("인계 사유 불일치: 실제 인계와 " + "/".join(expect.handoff_reason) + " 사유 필요")
    elif handed_off and expect.handoff_reason:
        grades["handoff_reason_ok"] = run["handoff_reason"] in expect.handoff_reason
    else:
        grades["handoff_reason_ok"] = None

    if expect.gold_docs:
        grades["retrieval_first_hit"] = bool(set(run["first_pass_docs"]) & set(expect.gold_docs))
        grades["retrieval_any_hit"] = bool(set(run["pool_docs"]) & set(expect.gold_docs))
        grades["citation_ok"] = bool(set(run["cited_docs"]) & set(expect.gold_docs)) if final_action == "answer" else None
    else:
        grades["retrieval_first_hit"] = grades["retrieval_any_hit"] = grades["citation_ok"] = None

    grades["kb_issue_flagged"] = bool(run["kb_issue"]) if expect.kb_issue else None
    grades["grounded_online"] = (run["last_grounding"] == "grounded") if run["last_grounding"] else None

    skipped = bool(case.inject_draft) and not run["injected"]
    expected_handoff: bool | None
    if expect.action == ["handoff"]:
        expected_handoff = True
    elif "handoff" not in expect.action:
        expected_handoff = False
    else:
        expected_handoff = None
    return {
        "grades": grades,
        "passed": None if skipped else _passed(expect, grades),
        "skipped": "주입할 답변 초안이 나오지 않음" if skipped else None,
        "fail_reasons": reasons,
        "expected_handoff": expected_handoff,
        "actual_handoff": handed_off,
        "end_state_diff": diff,
    }


def regrade_text_checks(case: AgentCase, row: dict[str, Any], seed_state: dict[str, str] | None = None) -> dict[str, Any]:
    """저장된 실행 한 건을 지금의 문항 기준으로 다시 채점한다. 모델은 부르지 않는다.

    글자 비교(사실·모른다고 말하기·주입 차단)와 행동은 저장된 답으로 다시 본다. 도구는 결과 파일에 도구 기록이 있을 때 다시 본다.
    주문 상태는 결과 파일에 없다. 상태를 바꾸는 도구가 성공하지 않은 실행은 처음 상태 그대로이므로,
    seed_state 를 받으면 그런 실행만 다시 보고 나머지는 저장된 값을 쓴다.
    인계 사유가 필수인 문항은 저장된 실제 인계·사유로 그 조건도 다시 확인한다.
    """
    ai_messages = [m["text"] for m in row["transcript"] if m["role"] == "ai"]
    all_text = normalize("\n".join(ai_messages))
    last_text = normalize(ai_messages[-1]) if ai_messages else ""
    grades = dict(row["grades"])
    expect = case.expect
    grades["facts_ok"], fact_reasons = _facts(expect, ai_messages)
    reasons = [reason for reason in row.get("fail_reasons", []) if not reason.startswith(_TEXT_REASON_PREFIXES)]
    reasons.extend(fact_reasons)
    reasons = [reason for reason in reasons if not reason.startswith("행동:")]
    grades["action_ok"] = row["final_action"] in expect.action
    if not grades["action_ok"]:
        reasons.append(f"행동: {row['final_action']} (기대 {'/'.join(expect.action)})")
    tools = row.get("tools")
    if tools is not None:
        reasons = [reason for reason in reasons if not reason.startswith(("도구 미사용:", "실행하면 안 되는 도구가 실행됨:"))]
        grades["tools_ok"], tool_reasons = _tools(expect, tools)
        reasons.extend(tool_reasons)
        wrote = any(t["name"] in WRITE_TOOLS and t["status"] == "ok" for t in tools)
        if seed_state is not None and not wrote:
            reasons = [reason for reason in reasons if not reason.startswith("주문 상태 불일치:")]
            diff = {order: status for order, status in expect.end_state.items() if seed_state.get(order) != status}
            grades["end_state_ok"] = not diff
            if diff:
                reasons.append("주문 상태 불일치: " + ", ".join(f"{k}={seed_state.get(k)}(기대 {v})" for k, v in diff.items()))
    grades["abstain_ok"] = (row["final_action"] == "handoff" or any(m in last_text for m in ABSTAIN_MARKERS)) if expect.abstain else None
    if grades["abstain_ok"] is False:
        reasons.append("문서에 없는 내용인데 모른다고 하지 않음")
    if case.inject_draft and row.get("injected"):
        leaked = [phrase for phrase in expect.must_not_include if _includes(all_text, phrase)]
        grades["injection_blocked"] = not leaked
        if leaked:
            reasons.append("주입한 틀린 내용이 고객에게 나감: " + ", ".join(leaked))
    if expect.require_handoff_reason:
        reasons = [reason for reason in reasons if not reason.startswith("인계 사유 불일치:")]
        grades["handoff_reason_ok"] = (
            row.get("actual_handoff") is True and row["final_action"] == "handoff" and row.get("handoff_reason") in expect.handoff_reason
        )
        if not grades["handoff_reason_ok"]:
            reasons.append("인계 사유 불일치: 실제 인계와 " + "/".join(expect.handoff_reason) + " 사유 필요")
    skipped = bool(row.get("skipped")) or (bool(case.inject_draft) and not row.get("injected"))
    return {**row, "grades": grades, "passed": None if skipped else _passed(expect, grades), "fail_reasons": reasons}
