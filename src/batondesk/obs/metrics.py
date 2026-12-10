"""운영 지표 집계.

지표 정의(화면에도 같은 문구로 보여 준다):
- AI 관여 대화: AI 처리 턴이 1회 이상이거나 인계 기록이 있는 대화.
  AI 응답 없이 바로 상담원에게 인계된 대화도 포함한다.
- 해결률 = (확인된 해결 + 가정된 해결) ÷ (해결 + 미해결 + 상담원 인계).
  인사뿐인 대화, 고객 답을 기다리는 대화, 판정하지 못한 대화는 분모에서 뺀다.
- 고객 확인 해결률 = 확인된 해결 ÷ 같은 분모. 고객이 해결됐다고 말하거나 버튼을 누른 대화만 센다.
  "가정된 해결"(답을 받고 말없이 끝남)은 실제로 풀렸는지 모르므로 이 값을 첫 지표로 보여 준다.
- 재문의율 = 해결로 본 대화 중 24시간 안에 같은 고객이 다시 문의한 대화 ÷ 해결로 본 대화.
  방문자를 알 수 있는 대화(owner_key 있음)만 볼 수 있으므로 그 대화만 분모에 넣는다.
- 검증된 해결 = 해결로 본 대화 중 (1) 고객에게 나간 답이 모두 근거 검사를 통과했고
  (2) 24시간 관찰 기간이 끝났으며 (3) 그 안에 다시 문의하지 않은 대화. 비율의 분모는 해결률과 같다.
  관찰 기간이 끝나지 않은 해결은 "지켜보는 중"으로 따로 센다.
- 인계율 = 상담원에게 넘어간 대화 ÷ AI 관여 대화.
- 대화당 응답 수 = AI 관여 대화에 저장된 AI 메시지 수 ÷ AI 관여 대화 수.
  같은 source 필터를 분자와 분모에 적용하며, 분모가 0이면 평균은 없다.
- 근거 보류: AI 초안이 근거 검사에 걸려 고객에게 나가지 않은 횟수.
  그중 약속 규칙에 걸린 것: 하지 않은 일을 했다거나 할 수 없는 연락·권한 밖의 보상을 약속해 막힌 초안(checks/promises.py).
- 첫 초안 통과율 = 근거 검사를 받은 턴 중 첫 초안이 그대로 통과한 턴 ÷ 근거 검사를 받은 턴.
  다시 써서 통과한 턴은 고객에게는 맞는 답이 나갔지만 첫 초안은 틀렸던 것이라 분자에 넣지 않는다.
- 지연 시간: 고객 메시지를 받은 때부터 AI 응답을 저장할 때까지(서버 안에서 잰 값).
"""

from __future__ import annotations

import math
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from batondesk.agent.protocol import HANDOFF_REASON_LABEL
from batondesk.store.repo import VISIBLE_TO_OWNER, Repo

RESOLVED = ("resolved_confirmed", "resolved_assumed")
OBSERVATION_HOURS = 24  # service.RETURN_WINDOW_HOURS 와 같은 값: 이 시간이 지나야 재문의 여부가 정해진다


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = (len(ordered) - 1) * q
    low, high = math.floor(rank), math.ceil(rank)
    if low == high:
        return round(ordered[low], 1)
    return round(ordered[low] + (ordered[high] - ordered[low]) * (rank - low), 1)


def _dist(values: list[float]) -> dict[str, Any]:
    return {
        "n": len(values),
        "p50": percentile(values, 0.5),
        "p95": percentile(values, 0.95),
        "max": round(max(values), 1) if values else None,
    }


def _ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _quality(involved: list[dict[str, Any]], turns: list[dict[str, Any]], now: datetime | None = None) -> dict[str, Any]:
    """해결 판정 위에 얹는 사후 지표: 재문의율과 검증된 해결. 판정 값은 바꾸지 않는다."""
    now = now or datetime.now(tz=UTC)
    cutoff = (now - timedelta(hours=OBSERVATION_HOURS)).isoformat(timespec="milliseconds")
    ungrounded = {t["conversation_id"] for t in turns if t["grounding_verdict"] == "ungrounded"}
    resolved = [c for c in involved if (c["resolution"] or {}).get("status") in RESOLVED]

    def returned(c: dict[str, Any]) -> bool:
        return bool(((c["resolution"] or {}).get("followup") or {}).get("returned_within_24h"))

    trackable = [c for c in resolved if c.get("owner_key")]
    verified = watching = 0
    for c in resolved:
        if returned(c) or c["id"] in ungrounded:
            continue
        if str(c["updated_at"]) > cutoff:
            watching += 1
        else:
            verified += 1
    return {
        "recontact": {
            "trackable": len(trackable),
            "returned": sum(1 for c in trackable if returned(c)),
            "untracked": len(resolved) - len(trackable),
            "rate": _ratio(sum(1 for c in trackable if returned(c)), len(trackable)),
        },
        "verified": verified,
        "watching": watching,
    }


def _blocked_failure(detail: dict[str, Any]) -> str | None:
    """막힌 초안이 있었으면 그 초안들의 이유 종류(근거 없음 / 어긋남 / 모자람 / 규칙). 기록에 없으면 None."""
    for draft in detail.get("blocked") or []:
        if draft.get("failure"):
            return str(draft["failure"])
    return None


def _first_pass(turns: list[dict[str, Any]]) -> dict[str, Any]:
    checked = [t for t in turns if t["grounding_verdict"]]
    passed = sum(1 for t in checked if t["grounding_verdict"] == "grounded" and not t["blocked_count"])
    return {"checked": len(checked), "passed": passed, "rate": _ratio(passed, len(checked))}


def _with_review_marks(repo: Repo, flagged: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """보여 줄 검토 대상마다 처리 상태(`review`)를 붙인다. 표시가 없으면 None 이다."""
    marks = repo.review_marks([(f["conversation_id"], f["turn_seq"]) for f in flagged])
    return [{**f, "review": marks.get((f["conversation_id"], f["turn_seq"]))} for f in flagged]


def compute_metrics(repo: Repo, source: str | None = None, owner_key: str | None = None) -> dict[str, Any]:
    """`owner_key` 를 주면 그 방문자가 만든 대화와 저장된 예시 기록만으로 계산한다."""
    conditions: list[str] = []
    values: list[Any] = []
    if source:
        conditions.append("c.source = ?")
        values.append(source)
    if owner_key is not None:
        conditions.append(VISIBLE_TO_OWNER.format(c="c"))
        values.append(owner_key)
    params = tuple(values)
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    conversations = repo.db.all(f"SELECT c.* FROM conversations c {where}", params)
    turns = repo.db.all(f"SELECT t.* FROM turns t JOIN conversations c ON c.id = t.conversation_id {where} ORDER BY t.id", params)
    handoffs = repo.db.all(
        f"SELECT h.* FROM handoffs h JOIN conversations c ON c.id = h.conversation_id {where} ORDER BY h.created_at", params
    )
    # EXISTS avoids multiplying messages by handoff tickets; DISTINCT counts each
    # involved conversation once even when it has several stored AI replies.
    responses = repo.db.one(
        f"""SELECT COUNT(m.id) AS total, COUNT(DISTINCT c.id) AS conversations
            FROM conversations c
            LEFT JOIN messages m ON m.conversation_id = c.id AND m.role = 'ai'
            {where} {"AND" if conditions else "WHERE"}
                (c.turn_count >= 1 OR EXISTS (
                    SELECT 1 FROM handoffs h WHERE h.conversation_id = c.id
                ))""",
        params,
    )
    assert responses is not None
    responses["per_conversation"] = round(responses["total"] / responses["conversations"], 2) if responses["conversations"] else None

    handed_off_ids = {h["conversation_id"] for h in handoffs}
    involved = [c for c in conversations if c["turn_count"] >= 1 or c["id"] in handed_off_ids]
    statuses = Counter((c["resolution"] or {}).get("status", "unknown") for c in involved)
    resolved = statuses["resolved_confirmed"] + statuses["resolved_assumed"]
    denominator = resolved + statuses["unresolved"] + statuses["handed_off"]

    quality = _quality(involved, turns)

    reasons = Counter(h["reason"] for h in handoffs)
    waiting = [h for h in handoffs if h["status"] == "waiting"]

    stage: dict[str, list[float]] = {"retrieval": [], "llm_agent": [], "llm_checks": [], "tools": []}
    tool_status: Counter[str] = Counter()
    tool_names: Counter[str] = Counter()
    zero_hit = 0
    doc_use: Counter[str] = Counter()
    for t in turns:
        detail = t["detail"] or {}
        for key, value in (detail.get("stage_latency_ms") or {}).items():
            if key in stage and value:
                stage[key].append(float(value))
        for step in detail.get("steps") or []:
            if step["type"] == "tool":
                tool_status[step["status"]] += 1
                tool_names[step["name"]] += 1
            elif step["type"] == "retrieval" and not step["hits"]:
                zero_hit += 1
        for evidence_id in detail.get("cited") or []:
            doc_use[evidence_id[0]] += 1

    flagged = []
    for t in turns:
        reasons_ = []
        if t["blocked_count"]:
            reasons_.append("근거 검사에 걸린 초안이 있음")
        if t["handoff_reason"] == "ungrounded_answer":
            reasons_.append("근거와 맞는 답을 만들지 못해 인계")
        if t["error"]:
            reasons_.append(f"처리 오류: {t['error']}")
        if t["tool_errors"]:
            reasons_.append("주문 시스템 호출 실패")
        if t["kb_issue"]:
            reasons_.append("지식 문서 점검 요청")
        if reasons_:
            detail = t["detail"] or {}
            flagged.append(
                {
                    "conversation_id": t["conversation_id"],
                    "turn_seq": t["turn_seq"],
                    "started_at": t["started_at"],
                    "reasons": reasons_,
                    "blocked": detail.get("blocked") or [],
                    "kb_issue": t["kb_issue"],
                    "outcome": t["outcome"],
                    # 막힌 이유의 종류(근거 검사 결과의 failure). 마지막 초안이 통과했으면 비어 있다
                    "failure": ((detail.get("grounding") or {}).get("failure")) or _blocked_failure(detail),
                }
            )

    costs = [t["cost_usd"] for t in turns if t["cost_usd"] is not None]
    return {
        "source": source or "all",
        "conversations": {
            "total": len(conversations),
            "ai_involved": len(involved),
            "open": sum(1 for c in conversations if c["status"] == "open"),
            "handed_off": sum(1 for c in conversations if c["status"] == "handed_off"),
            "closed": sum(1 for c in conversations if c["status"] == "closed"),
        },
        "responses": responses,
        "resolution": {
            "by_status": dict(statuses),
            "resolved_confirmed": statuses["resolved_confirmed"],
            "resolved_assumed": statuses["resolved_assumed"],
            "unresolved": statuses["unresolved"],
            "handed_off": statuses["handed_off"],
            "excluded": len(involved) - denominator,
            "denominator": denominator,
            "rate": round(resolved / denominator, 4) if denominator else None,
            "confirmed_rate": _ratio(statuses["resolved_confirmed"], denominator),
            "recontact": quality["recontact"],
            "verified": quality["verified"],
            "verified_rate": _ratio(quality["verified"], denominator),
            "watching": quality["watching"],
            # resolution-v2 부터: 판정기가 확신이 낮다고 한 대화(사람이 다시 볼 것). 판정 값과 해결률은 그대로 센다.
            "needs_review": sum(1 for c in involved if (c["resolution"] or {}).get("needs_review")),
            # 해결로 본 대화 뒤에 같은 방문자가 같은 고객으로 24시간 안에 다시 문의한 수(service._note_return)
            "resolved_then_returned": sum(
                1
                for c in involved
                if (c["resolution"] or {}).get("status") in ("resolved_confirmed", "resolved_assumed")
                and ((c["resolution"] or {}).get("followup") or {}).get("returned_within_24h")
            ),
        },
        "handoff": {
            "conversations": len(handed_off_ids),
            "rate": round(len(handed_off_ids) / len(involved), 4) if involved else None,
            "waiting": len(waiting),
            "by_reason": [{"reason": r, "label": HANDOFF_REASON_LABEL.get(r, r), "count": n} for r, n in reasons.most_common()],
            "by_source": dict(Counter(h["source"] for h in handoffs)),
        },
        "turns": {
            "total": len(turns),
            "by_outcome": dict(Counter(t["outcome"] for t in turns)),
            "latency_ms": _dist([float(t["latency_ms"]) for t in turns]),
            "stage_latency_ms": {k: _dist(v) for k, v in stage.items()},
            "errors": sum(1 for t in turns if t["error"]),
        },
        "grounding": {
            "by_verdict": dict(Counter(t["grounding_verdict"] or "not_checked" for t in turns)),
            "blocked_drafts": sum(t["blocked_count"] for t in turns),
            "turns_with_revision": sum(1 for t in turns if t["revisions"]),
            "blocked_false_promises": sum(
                1
                for t in turns
                for b in (t["detail"] or {}).get("blocked") or []
                if any(str(p).startswith("지킬 수 없는 약속") or "(약속 규칙)" in str(p) for p in b.get("problems") or [])
            ),
            "ungrounded_handoffs": sum(1 for t in turns if t["handoff_reason"] == "ungrounded_answer"),
            "first_pass": _first_pass(turns),
        },
        "llm": {
            "calls": sum(t["llm_calls"] for t in turns),
            "input_tokens": sum(t["input_tokens"] for t in turns),
            "output_tokens": sum(t["output_tokens"] for t in turns),
            "cache_read_tokens": sum(t["cache_read_tokens"] for t in turns),
            "cost_usd": round(sum(costs), 4) if costs else None,
            "by_engine": dict(Counter(t["engine"] for t in turns)),
            "by_model": dict(Counter(t["model"] or "-" for t in turns)),
            "by_prompt": dict(Counter(t["prompt_id"] or "-" for t in turns)),
        },
        "tools": {
            "calls": sum(tool_names.values()),
            "by_status": dict(tool_status),
            "by_name": dict(tool_names),
            "failures": tool_status["timeout"] + tool_status["unavailable"],
        },
        "retrieval": {"zero_hit_turns": zero_hit, "cited_kb": doc_use["K"], "cited_tool": doc_use["T"]},
        "flagged": _with_review_marks(repo, flagged[-50:][::-1]),
    }
