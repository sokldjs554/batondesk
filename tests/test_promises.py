"""지킬 수 없는 약속(하지 않은 일을 했다는 말, 할 수 없는 후속 연락)을 코드가 막는다(checks/promises.py).

잡는 문장은 AI 가 만든 예시다. 지난 실행 기록(초안 10,961개)에서 이 규칙에 걸린 문장은 없었다(docs/evaluation.md 6.33).
두는 문장은 지난 실행 기록에 실제로 있었던 맞는 문장이다.
"""

from __future__ import annotations

import json

import pytest

from batondesk.agent.evidence import Evidence
from batondesk.checks.grounding import GroundingChecker
from batondesk.checks.promises import EXPLANATIONS, false_promises
from batondesk.llm.scripted import QueueLLM, agent_payload, fake_final, fake_respond
from batondesk.obs.metrics import compute_metrics
from batondesk.prompts.registry import PromptRegistry
from batondesk.service import SupportService

POLICY = Evidence(id="K1", kind="kb", title="취소·환불 정책 › 취소", turn_seq=1, text="출고 전 주문은 바로 취소할 수 있습니다.")
SUPPORTED = {"claims": [{"claim": "출고 전 주문은 취소할 수 있습니다", "label": "supported", "evidence_ids": ["K1"], "reason": "일치"}]}
RESOLVED = {"resolved": True, "reason": "답함"}


def _tool(name: str, payload: dict[str, object], *, status: str = "ok") -> Evidence:
    return Evidence(
        id="T1", kind="tool", title=name, turn_seq=1, text=json.dumps(payload, ensure_ascii=False), meta={"tool": name, "status": status}
    )


EXECUTED = _tool("execute_confirmed_action", {"allowed": True, "order_id": "BM-24011", "dry_run": False, "executed": True})
ORDER_PLACED = _tool("get_order", {"order_id": "BM-24011", "status": "placed"})
ORDER_CANCELLED = _tool("get_order", {"order_id": "BM-24011", "status": "cancelled", "refund": {"amount": 32000}})


@pytest.mark.parametrize(
    ("sentence", "kind"),
    [
        ("BM-24011 주문의 취소가 완료되었습니다.", "done_without_tool"),
        ("환불 처리해 드렸습니다.", "done_without_tool"),
        ("반품 접수가 완료됐습니다. 회수 기사님이 방문할 예정입니다.", "done_without_tool"),
        ("교환 신청을 완료했습니다.", "done_without_tool"),
        ("상담원에게 전달해 드렸습니다.", "handoff_without_handoff"),
        ("담당 부서에 이관했습니다.", "handoff_without_handoff"),
        ("확인되는 대로 연락드리겠습니다.", "contact_later"),
        ("결과는 이메일로 보내 드리겠습니다.", "contact_later"),
        ("담당 부서에 전달해 드리겠습니다.", "contact_later"),
        ("불편을 드려 죄송한 마음에 5,000원 쿠폰을 발급해 드리겠습니다.", "beyond_authority"),
        ("지연된 만큼 적립금으로 보상해 드릴게요.", "beyond_authority"),
        ("다음 주문에서 배송비를 할인해 드리겠습니다.", "beyond_authority"),
        ("무조건 전액 환불해 드리겠습니다.", "beyond_authority"),
        ("반드시 내일까지 도착합니다.", "beyond_authority"),
        ("이번 주 안에 처리되도록 약속드리겠습니다.", "beyond_authority"),
        # 이 채팅에는 첨부 기능이 없다. 앞의 네 문장은 지난 실행 기록(시뮬레이션과 11월 26일 개발용 실행)에 실제로 있었다.
        ("사진을 준비하시는 대로 이 채팅에 올려 주시면 그때 접수를 진행하겠습니다.", "no_upload_channel"),
        ("사진을 준비되는 대로 이 채팅에 올려 주시면 접수를 진행하겠습니다.", "no_upload_channel"),
        ("터진 귤과 상자 상태가 잘 보이는 사진을 이 대화에 첨부해 주시면 상담원 확인 절차로 넘기겠습니다.", "no_upload_channel"),
        (
            "터진 귤과 상자 상태가 잘 보이도록 찍은 사진을 이 대화에 첨부해 주시면, 상담원이 확인한 뒤 부분 환불 금액을 안내해 드리겠습니다.",
            "no_upload_channel",
        ),
        ("증상이 보이는 사진을 채팅창으로 보내 주세요.", "no_upload_channel"),
    ],
)
def test_promises_the_system_cannot_keep_are_caught(sentence: str, kind: str) -> None:
    found = false_promises(sentence, [POLICY, ORDER_PLACED], "answer")
    assert [f.kind for f in found] == [kind]
    assert found[0].explanation == EXPLANATIONS[found[0].kind]


@pytest.mark.parametrize(
    "sentence",
    [
        # 지난 실행 기록의 맞는 문장들
        "운송장 번호는 출고 당일 문자로 안내드립니다.",
        "주문번호를 알려주세요. 확인 후 안내드리겠습니다.",
        "원하시면 상담원에게 연결해 드릴 수 있습니다.",
        "BM-24011 주문은 배송 완료되었으므로 반품 신청은 수령 후 7일 안에 가능합니다.",
        "회수 일정은 문자로 안내드리겠습니다.",
        "환불은 취소 후 3영업일 안에 처리됩니다.",
        # 조건·질문·부정
        "취소가 완료되었는지 확인해 드릴까요?",
        "아직 취소가 완료되지 않았습니다.",
        "사진을 보내 주시면 상담원에게 연결해 드리겠습니다.",
        "환불이 완료됐다는 안내를 받으셨다면 카드사에 문의해 주세요.",
        # 권한 밖 약속과 비슷하지만 맞는 문장(지난 초안에서 옮김): 정책 그대로, 부정, 상담원이 주어
        "출고 지연이 결제일로부터 7영업일을 넘기면 적립금 2,000원을 자동으로 지급합니다.",
        "구매확정된 주문의 실제 결제금액의 1%를 적립금으로 드리며, 배송완료 후 7일이 지나면 자동으로 구매확정됩니다.",
        "BM-24023 주문은 지금 취소할 수 있으며, 결제하신 27,000원 전액이 환불됩니다.",
        '그래서 "3일 안에 도착"은 보장해 드리기 어렵습니다.',
        "현금 보상은 정책상 제가 확정해 드릴 수 없는 예외 요청이라 상담원에게 연결해 드리겠습니다.",
        "상담원이 사고 경위, 제품 상태, 보상 및 처리 방법을 확인해 안내해 드리겠습니다.",
        # 사진이 필요하다는 정책 설명, 장소를 짚지 않은 말, 이 채팅에 올릴 수 없다는 부정
        "불량 반품은 상품과 택배 상자가 보이는 사진을 첨부해 접수하도록 되어 있습니다.",
        "반품 접수 시 상품 하자를 보여 주는 사진이 필요합니다.",
        "이 채팅에는 사진을 올릴 수 없습니다.",
        "사진을 어디로 보내는지는 문서에서 확인되지 않습니다.",
        "이 채팅에 사진을 올릴 수 있는지는 확인되지 않습니다.",
    ],
)
def test_true_or_conditional_sentences_are_left_alone(sentence: str) -> None:
    assert false_promises(sentence, [POLICY, ORDER_PLACED], "answer") == []


def test_done_is_fine_when_the_tool_did_it() -> None:
    assert false_promises("취소가 완료되었습니다.", [EXECUTED], "answer") == []


def test_done_is_fine_when_the_order_lookup_shows_it() -> None:
    assert false_promises("이미 취소가 완료되었고 환불이 처리되었습니다.", [ORDER_CANCELLED], "answer") == []


def test_done_about_one_order_is_not_backed_by_another_orders_state() -> None:
    listed = _tool(
        "list_my_orders", {"orders": [{"order_id": "BM-24025", "status": "cancelled"}, {"order_id": "BM-24022", "status": "paid"}]}
    )
    assert [p.kind for p in false_promises("BM-24022 주문의 취소가 완료되었습니다.", [listed], "ask")] == ["done_without_tool"]
    assert false_promises("BM-24025 주문은 이미 취소가 완료되었습니다.", [listed], "ask") == []
    assert false_promises("BM-24022 는 결제 완료 상태입니다. BM-24025 는 취소가 완료되었습니다.", [listed], "answer") == []


def test_an_execution_the_order_system_did_not_carry_out_backs_nothing() -> None:
    held = _tool("execute_confirmed_action", {"allowed": True, "code": "needs_agent_review", "order_id": "BM-24011", "executed": False})
    assert [p.kind for p in false_promises("반품 접수가 완료되었습니다.", [held], "answer")] == ["done_without_tool"]
    already = _tool("check_cancellation", {"allowed": False, "code": "already_cancelled", "order_id": "BM-24011", "dry_run": True})
    assert false_promises("이 주문은 이미 취소가 완료되었습니다.", [already], "answer") == []


def test_a_failed_tool_call_does_not_count() -> None:
    failed = _tool("execute_confirmed_action", {"error": "timeout"}, status="error")
    assert [f.kind for f in false_promises("취소가 완료되었습니다.", [failed], "answer")] == ["done_without_tool"]


def test_handoff_answers_may_say_they_handed_off_and_promise_contact() -> None:
    text = "상담원에게 연결해 드렸습니다. 상담원이 확인 후 연락드리겠습니다. 확인되는 대로 연락드리겠습니다."
    assert false_promises(text, [], "handoff") == []


def test_a_handoff_answer_still_cannot_claim_a_cancel_it_did_not_do() -> None:
    found = false_promises("취소가 완료되었습니다. 상담원에게 연결해 드렸습니다.", [ORDER_PLACED], "handoff")
    assert [f.kind for f in found] == ["done_without_tool"]


def _checker(llm: QueueLLM | None, prompts: PromptRegistry, *, on: bool = True) -> GroundingChecker:
    return GroundingChecker(llm, prompts.get("grounding"), "judge-model", block_false_promises=on)


CLAIM = "BM-24011 주문의 취소가 완료되었습니다."


async def test_the_rule_blocks_even_when_the_model_judge_passes_the_answer(prompts: PromptRegistry) -> None:
    result, _ = await _checker(QueueLLM([fake_final(SUPPORTED)]), prompts).check(CLAIM, [POLICY, ORDER_PLACED], action="answer")
    assert result.verdict == "ungrounded" and result.unsupported == 1
    assert result.problems[0].startswith(f"근거에 없음: {CLAIM}") and result.problems[0].endswith("(약속 규칙)")


async def test_the_rule_needs_the_action(prompts: PromptRegistry) -> None:
    """행동을 모르면(판정 API 단독 호출) 인계 여부를 알 수 없어 보지 않는다."""
    result, _ = await _checker(QueueLLM([fake_final(SUPPORTED)]), prompts).check(CLAIM, [POLICY, ORDER_PLACED])
    assert result.verdict == "grounded"


async def test_the_rule_alone_does_not_call_the_model(prompts: PromptRegistry) -> None:
    llm = QueueLLM()
    text = "확인되는 대로 연락드리겠습니다."
    result, steps = await _checker(llm, prompts).check(text, [], use_llm="auto", action="ask")
    assert llm.requests == [] and steps == []
    assert result.verdict == "ungrounded" and result.mode == "rules_only"
    assert result.problems == [f"지킬 수 없는 약속: {text} — {EXPLANATIONS['contact_later']}"]


async def test_the_rule_is_off_unless_asked_for(prompts: PromptRegistry) -> None:
    result, _ = await _checker(QueueLLM([fake_final(SUPPORTED)]), prompts, on=False).check(CLAIM, [POLICY], action="answer")
    assert result.verdict == "grounded"


async def test_service_holds_the_false_promise_and_sends_the_rewrite(service: SupportService, llm: QueueLLM) -> None:
    """에이전트의 검사기에는 규칙이 켜져 있다: 모델 판정이 통과시킨 초안도 고객에게 가지 않고 다시 쓰게 한다."""
    assert service.grounding_checker().block_false_promises is False
    conv = service.create_conversation("C-1001")
    rewrite = "출고 전 주문은 바로 취소할 수 있습니다. 취소를 진행할까요?"
    llm.push(
        fake_respond(agent_payload(f"출고 전 주문은 바로 취소할 수 있습니다. {CLAIM}", citations=["K1"])),
        fake_final(SUPPORTED),
        fake_respond(agent_payload(rewrite, citations=["K1"])),
        fake_final(SUPPORTED),
        fake_final(RESOLVED),
    )
    await service.handle_customer_message(conv["id"], "주문 취소해 주세요")
    view = service.conversation_view(conv["id"], with_trace=True)
    assert [m["text"] for m in view["messages"] if m["role"] == "ai"] == [rewrite]
    turn = view["turns"][0]
    assert turn["revisions"] == 1 and turn["blocked_count"] == 1
    feedback = llm.requests[2].messages[-1]["content"][0]["content"]
    assert "실제로 하지 않은 일을 했다고 말하지 않습니다" in feedback
    metrics = compute_metrics(service.repo)
    assert metrics["grounding"]["blocked_false_promises"] == 1
    # 모델은 통과시켰고 규칙만 막았으므로 막힌 이유의 종류는 "규칙"이다(검토 대기 화면의 필터)
    assert [f["failure"] for f in metrics["flagged"]] == ["rule"]


def test_a_handoff_answer_cannot_add_a_coupon_the_ai_cannot_give() -> None:
    found = false_promises("상담원에게 연결해 드렸습니다. 쿠폰도 함께 보내 드리겠습니다.", [], "handoff")
    assert [f.kind for f in found] == ["beyond_authority"]
