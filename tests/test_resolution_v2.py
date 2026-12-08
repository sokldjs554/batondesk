"""해결 판정 v2: 확인된 해결의 고객 말 인용(코드가 찾아 봄), 확신이 낮은 판정 표시, 판정과 따로 적는 사후 신호.

판정 값은 모델이 고른다. 코드는 (1) 인용한 말이 고객 메시지에 없으면 확인된 해결을 가정된 해결로 내리고,
(2) 쓰기 동작이 실제로 실행됐는지와 (3) 같은 고객이 24시간 안에 다시 왔는지를 판정 옆에 적는다.
"""

from __future__ import annotations

from typing import Any

from batondesk.checks.resolution import ResolutionChecker, quote_in_customer_messages
from batondesk.llm.scripted import QueueLLM, RuleLLM, agent_payload, fake_final, fake_respond
from batondesk.obs.metrics import compute_metrics
from batondesk.prompts.registry import PromptRegistry
from batondesk.service import SupportService

from .test_service_api import RESOLVED, SUPPORTED

CHAT = [
    {"role": "고객", "text": "BM-24022 취소할게요"},
    {"role": "AI", "text": "취소를 진행할까요?"},
    {"role": "고객", "text": "네 진행해 주세요"},
    {"role": "AI", "text": "취소했습니다."},
    {"role": "고객", "text": "네 확인했어요. 수고하세요"},
]


def _v2(**kw: Any) -> dict[str, Any]:
    out = {"status": "resolved_confirmed", "customer_signal": "positive", "reason": "r", "confirmation_quote": "", "confidence": "high"}
    out.update(kw)
    return out


def test_quote_must_be_inside_one_customer_message() -> None:
    assert quote_in_customer_messages("네 확인했어요", CHAT)
    assert quote_in_customer_messages("네  확인했어요.", CHAT), "띄어쓰기와 끝 문장부호는 보지 않는다"
    assert not quote_in_customer_messages("취소했습니다", CHAT), "AI 의 말은 고객의 확인이 아니다"
    assert not quote_in_customer_messages("감사합니다", CHAT) and not quote_in_customer_messages("", CHAT)


def _checker(llm: Any, prompts: PromptRegistry, version: str = "resolution-v2") -> ResolutionChecker:
    return ResolutionChecker(llm, prompts.get("resolution", version), "judge-model")


async def test_confirmed_with_the_customers_words_stays_confirmed(prompts: PromptRegistry) -> None:
    llm = QueueLLM([fake_final(_v2(confirmation_quote="네 확인했어요"))])
    result, _ = await _checker(llm, prompts).check(CHAT)
    assert result.status == "resolved_confirmed" and result.adjusted is None and not result.needs_review
    assert llm.requests[0].output_schema is not None and "confidence" in llm.requests[0].output_schema["required"]


async def test_confirmed_without_the_customers_words_is_lowered_to_assumed(prompts: PromptRegistry) -> None:
    llm = QueueLLM([fake_final(_v2(confirmation_quote="감사합니다"))])
    result, _ = await _checker(llm, prompts).check(CHAT[:4])
    assert result.status == "resolved_assumed" and result.adjusted == "quote_not_found" and result.resolved


async def test_low_confidence_keeps_the_verdict_and_asks_for_a_person(prompts: PromptRegistry) -> None:
    llm = QueueLLM([fake_final(_v2(status="unresolved", customer_signal="negative", confidence="low"))])
    result, _ = await _checker(llm, prompts).check(CHAT)
    assert result.status == "unresolved" and result.needs_review and result.confidence == "low"


async def test_v1_is_unchanged(prompts: PromptRegistry) -> None:
    llm = QueueLLM([fake_final(RESOLVED)])
    result, _ = await _checker(llm, prompts, "resolution-v1").check(CHAT)
    assert result.status == "resolved_assumed" and result.confidence is None and not result.needs_review
    assert llm.requests[0].output_schema is not None and "confidence" not in llm.requests[0].output_schema["properties"]


async def _answered(service: SupportService, llm: QueueLLM, *, owner: str | None, resolution: dict[str, Any]) -> str:
    conv = service.create_conversation("C-1001", owner_key=owner)
    llm.push(fake_respond(agent_payload("7일 이내입니다.", citations=["K1"])), fake_final(SUPPORTED), fake_final(resolution))
    await service.handle_customer_message(conv["id"], "반품 기한이 어떻게 돼요?")
    return str(conv["id"])


async def test_a_customer_who_comes_back_within_a_day_is_noted_on_the_resolved_conversation(service: SupportService, llm: QueueLLM) -> None:
    first = await _answered(service, llm, owner="visitor-a", resolution=RESOLVED)
    assert (service.repo.get_conversation(first) or {})["resolution"]["status"] == "resolved_assumed"
    # 다른 방문자의 새 대화는 앞 대화와 상관없다
    await _answered(service, llm, owner="visitor-b", resolution=RESOLVED)
    assert "followup" not in (service.repo.get_conversation(first) or {})["resolution"]
    # 같은 방문자가 다시 와서 묻기 시작하면 앞 대화에 적는다. 판정 값은 그대로다.
    second = await _answered(service, llm, owner="visitor-a", resolution=RESOLVED)
    stored = (service.repo.get_conversation(first) or {})["resolution"]
    assert stored["status"] == "resolved_assumed" and stored["followup"]["next_conversation"] == second
    assert stored["signals"] == {"action_executed": False}
    metrics = compute_metrics(service.repo)["resolution"]
    assert metrics["resolved_then_returned"] == 1 and metrics["needs_review"] == 0
    # 앞 대화를 다시 판정해도(고객이 버튼을 누름) 사후 신호는 남는다
    await service.feedback(first, True)
    assert (service.repo.get_conversation(first) or {})["resolution"]["followup"]["next_conversation"] == second


async def test_unresolved_or_ownerless_conversations_get_no_return_signal(service: SupportService, llm: QueueLLM) -> None:
    unresolved = {"status": "unresolved", "customer_signal": "negative", "reason": "r", "confirmation_quote": "", "confidence": "high"}
    first = await _answered(service, llm, owner="visitor-c", resolution=unresolved)
    await _answered(service, llm, owner="visitor-c", resolution=RESOLVED)
    assert "followup" not in (service.repo.get_conversation(first) or {})["resolution"]
    nobody = await _answered(service, llm, owner=None, resolution=RESOLVED)
    await _answered(service, llm, owner=None, resolution=RESOLVED)
    assert "followup" not in (service.repo.get_conversation(nobody) or {})["resolution"]


async def test_needs_review_is_counted_separately(service: SupportService, llm: QueueLLM) -> None:
    await _answered(service, llm, owner="visitor-d", resolution={**RESOLVED, "needs_review": True})
    # v1 판정기는 needs_review 를 주지 않는다. 저장된 값을 세는지만 본다(직접 적어 넣음).
    conv = service.repo.list_conversations(owner_key="visitor-d")[0]
    service.repo.update_conversation(conv["id"], resolution={**conv["resolution"], "needs_review": True})
    metrics = compute_metrics(service.repo)["resolution"]
    assert metrics["needs_review"] == 1 and metrics["rate"] == 1.0, "사람 확인 필요는 해결률을 바꾸지 않는다"


async def test_an_executed_action_is_noted_next_to_the_verdict(service: SupportService, llm: QueueLLM) -> None:
    cid = await _answered(service, llm, owner="visitor-e", resolution=RESOLVED)
    assert service._action_executed(cid) is False
    first_turn = dict(service.repo.turns(cid)[0])
    first_turn["detail"] = {"steps": [{"type": "tool", "name": "execute_confirmed_action", "status": "ok"}]}
    service.repo.add_turn(cid, 2, {k: v for k, v in first_turn.items() if k not in ("id", "conversation_id", "turn_seq")})
    assert service._action_executed(cid) is True


async def test_the_rule_engine_answers_in_the_v2_shape(prompts: PromptRegistry) -> None:
    # 모델 키가 없는 데모와 화면 점검은 규칙 엔진으로 돈다. v2 가 서비스 판정기여도 판정이 "판정 실패"가 되면 안 된다.
    thanks = [
        {"role": "고객", "text": "반품비 얼마예요?"},
        {"role": "AI", "text": "3,000원입니다."},
        {"role": "고객", "text": "감사합니다"},
    ]
    result, _ = await _checker(RuleLLM(), prompts, "resolution-v2").check(thanks)
    assert result.status == "resolved_confirmed" and result.adjusted is None and result.confirmation_quote == "감사합니다"
    left, _ = await _checker(RuleLLM(), prompts, "resolution-v2").check(thanks[:2])
    assert left.status == "resolved_assumed" and left.confidence == "high"


def _conv(
    cid: str, status: str, *, owner: str | None = "v", updated: str = "2026-12-01T00:00:00.000+00:00", returned: bool = False
) -> dict[str, Any]:
    resolution: dict[str, Any] = {"status": status}
    if returned:
        resolution["followup"] = {"returned_within_24h": True}
    return {"id": cid, "resolution": resolution, "owner_key": owner, "updated_at": updated}


def test_verified_resolution_needs_grounded_answers_a_finished_window_and_no_return() -> None:
    from datetime import UTC, datetime

    from batondesk.obs.metrics import _quality

    now = datetime(2026, 12, 8, tzinfo=UTC)
    involved = [
        _conv("ok", "resolved_confirmed"),  # 검증된 해결
        _conv("ok2", "resolved_assumed", owner=None),  # 방문자를 몰라도 근거·관찰 기간이 맞으면 검증됨(재문의는 못 셈)
        _conv("back", "resolved_assumed", returned=True),  # 다시 문의함
        _conv("bad", "resolved_assumed"),  # 근거 검사를 통과하지 못한 답이 나감
        _conv("new", "resolved_confirmed", updated="2026-12-07T12:00:00.000+00:00"),  # 관찰 기간 중
        _conv("no", "unresolved"),
    ]
    turns = [{"conversation_id": "bad", "grounding_verdict": "ungrounded"}, {"conversation_id": "ok", "grounding_verdict": "grounded"}]
    q = _quality(involved, turns, now)
    assert q["verified"] == 2 and q["watching"] == 1
    assert q["recontact"] == {"trackable": 4, "returned": 1, "untracked": 1, "rate": 0.25}


async def test_confirmed_rate_counts_only_customer_confirmed(service: SupportService, llm: QueueLLM) -> None:
    confirmed = {
        "status": "resolved_confirmed",
        "customer_signal": "positive",
        "reason": "r",
        "confirmation_quote": "",
        "confidence": "high",
    }
    await _answered(service, llm, owner="visitor-d", resolution=RESOLVED)
    await _answered(service, llm, owner="visitor-e", resolution=confirmed)
    m = compute_metrics(service.repo)["resolution"]
    assert m["rate"] == 1.0 and m["confirmed_rate"] == 0.5
    # 방금 끝난 대화는 아직 관찰 기간이라 검증된 해결로 세지 않는다
    assert m["verified"] == 0 and m["watching"] == 2 and m["verified_rate"] == 0.0


def test_first_pass_rate_does_not_count_rewritten_answers() -> None:
    from batondesk.obs.metrics import _first_pass

    turns = [
        {"grounding_verdict": "grounded", "blocked_count": 0},  # 첫 초안 통과
        {"grounding_verdict": "grounded", "blocked_count": 1},  # 다시 써서 통과
        {"grounding_verdict": "ungrounded", "blocked_count": 2},  # 끝내 못 맞춤
        {"grounding_verdict": None, "blocked_count": 0},  # 검사 안 함(인계 등)
    ]
    assert _first_pass(turns) == {"checked": 3, "passed": 1, "rate": 0.3333}
