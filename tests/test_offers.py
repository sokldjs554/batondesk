"""지킬 수 없는 "도착 예정일을 확인해 드리겠습니다"를 코드가 막는다(checks/offers.py).

문장은 실제 실행에서 나온 것을 그대로 옮겼다(agent-v4~v8 의 개발용 실행, docs/evaluation.md 6.23).
"""

from __future__ import annotations

import pytest

from batondesk.agent.evidence import Evidence
from batondesk.checks.grounding import GroundingChecker
from batondesk.checks.offers import arrival_estimate_offers
from batondesk.llm.scripted import QueueLLM, agent_payload, fake_final, fake_respond
from batondesk.prompts.registry import PromptRegistry
from batondesk.service import SupportService
from batondesk.tools.specs import tool_definitions

SHIPPING = Evidence(id="K1", kind="kb", title="배송 정책 › 배송 기간", turn_seq=1, text="출고 후 1~3영업일 안에 도착합니다.")
PERIOD = "출고 후 1~3영업일 안에 도착합니다."
SUPPORTED = {"claims": [{"claim": "출고 후 1~3영업일", "label": "supported", "evidence_ids": ["K1"], "reason": "일치"}]}
RESOLVED = {"resolved": True, "reason": "답함"}


@pytest.mark.parametrize(
    "sentence",
    [
        "정확한 주문 건의 도착 예정일은 주문번호를 알려 주시면 확인해 드리겠습니다.",
        "특정 주문의 도착 예정일은 주문 확인 후 안내드릴 수 있으니 주문번호를 알려 주세요.",
        "정확한 도착 예정일은 실제 주문 결제 후 확인해 드릴 수 있습니다.",
        "정확한 도착일은 실제 결제 후 주문 상태에서 확인하실 수 있습니다.",
        "정확한 도착일은 출고 당일 문자로 안내되는 운송장 번호로 확인하실 수 있습니다.",
        "정확한 도착 예정일은 주문 후 출고 당일 문자로 안내되는 운송장 번호로 한빛택배에서 확인하실 수 있습니다.",
        "정확한 도착 예정일은 주문 후 출고 당일 문자로 안내되는 운송장 번호로 배송 상황을 확인하실 수 있습니다.",
        "특정 주문의 도착 시점이 궁금하시면 주문번호를 알려 주세요.",
        "주말 결제 주문의 정확한 도착 예정일을 알고 싶으시면 주문번호를 알려 주세요.",
        "정확한 도착 예정일이 필요하시면 주문번호를 알려 주세요.",
        "특정 주문의 도착 시점은 주문번호를 알려주시면 배송 상태를 확인해 안내해 드리겠습니다.",
        "정확한 도착 시점은 한빛택배 운송장 조회로도 확인하실 수 있습니다.",
        # agent-v9 의 실행에서 규칙을 지나쳐 고객에게 나간 모양(6.23절)
        "정확한 날짜는 주문 결제 후 확인해 주세요.",
        "정확한 도착일은 주문하신 뒤 출고되면 주문번호로 배송 위치를 조회해 드릴 수 있습니다.",
        "도착 예정일을 정확히 알고 싶으시면 말씀해 주세요.",
    ],
)
def test_offers_to_find_out_the_arrival_date_are_caught(sentence: str) -> None:
    found = arrival_estimate_offers(f"{PERIOD} {sentence}")
    assert [o.surface for o in found] == [sentence]
    assert "도착 예정일이 없고" in found[0].explanation


@pytest.mark.parametrize(
    "sentence",
    [
        # 못 한다고 한 문장
        "정확한 도착 날짜는 안내해 드리기 어렵습니다.",
        "정확한 도착 예정일은 안내 문서에 명시되어 있지 않아 알려드리기 어렵습니다.",
        "정확한 도착 예정일은 기본 배송 기간에 따라 달라지므로 안내해 드리기 어렵습니다.",
        "정확한 도착 예정일은 주문 후 배송 상황에 따라 달라질 수 있습니다.",
        # agent-v9 의 실행에서 규칙이 잘못 막은 문장(6.23절): "없고"도 못 한다는 말이다
        "정확한 도착 예정일은 안내드릴 수 없고, 출고 후에는 주문번호로 배송 위치를 조회해 드릴 수 있습니다.",
        "도착 예정일은 제가 정확히 확인해 드릴 수 없습니다.",
        # agent-v10 의 실행에서 규칙이 잘못 막은 문장(6.24절). 이제 해 주겠다는 끝맺음만 잡는다
        "정확한 도착일은 안내드리기 어려우니 참고해 주세요.",
        "도착 예정일을 확인해 드리는 것은 제가 도울 수 있는 범위 밖입니다.",
        # 문서의 기간을 말한 문장
        "출고 후 도착까지는 기본적으로 1~3영업일이 걸립니다.",
        "도착 예정은 기본 배송 기간이 출고 후 1~3영업일이라고 안내되어 있습니다.",
        # 지킬 수 있는 안내: 배송 조회는 위치와 상태를 준다
        "주문번호를 알려 주시면 해당 주문의 배송 상황을 확인해 드리겠습니다.",
        "운송장 번호는 출고 당일 문자로 안내드립니다.",
        "도착 예정일은 택배사 기준으로 확인이 필요하니, 추가로 궁금하신 점이 있으면 말씀해 주세요.",
        # 날짜를 말한 문장: 약속이 아니라 날짜를 준 것이라 다른 검사가 본다
        "도착 예정일은 11월 23일(월)~26일(목) 사이로 안내드릴 수 있습니다.",
        # 사람에게 넘기는 문장: 상담원은 택배사에 물어볼 수 있다
        "정확한 도착 예정일은 상담원이 확인해 안내해 드리겠습니다.",
    ],
)
def test_other_sentences_about_arrival_are_left_alone(sentence: str) -> None:
    assert arrival_estimate_offers(f"{PERIOD} {sentence}") == []


def _checker(llm: QueueLLM | None, prompts: PromptRegistry, *, on: bool = True) -> GroundingChecker:
    return GroundingChecker(llm, prompts.get("grounding"), "judge-model", block_arrival_offers=on)


OFFER = "정확한 도착 예정일은 주문번호를 알려 주시면 확인해 드리겠습니다."


async def test_the_rule_blocks_even_when_the_model_judge_passes_the_answer(prompts: PromptRegistry) -> None:
    result, _ = await _checker(QueueLLM([fake_final(SUPPORTED)]), prompts).check(f"{PERIOD} {OFFER}", [SHIPPING])
    assert result.verdict == "ungrounded" and result.unsupported == 1
    assert result.problems[0].startswith(f"근거에 없음: {OFFER}") and result.problems[0].endswith("(규칙 검사)")


async def test_the_rule_does_not_repeat_what_the_model_judge_already_flagged(prompts: PromptRegistry) -> None:
    # 모델은 마침표를 떼고 옮긴다.
    flagged = {"claims": [{"claim": OFFER.rstrip("."), "label": "contradicted", "evidence_ids": [], "reason": "근거에 없는 안내"}]}
    result, _ = await _checker(QueueLLM([fake_final(flagged)]), prompts).check(f"{PERIOD} {OFFER}", [SHIPPING])
    assert result.verdict == "ungrounded" and len(result.problems) == 1 and "규칙 검사" not in result.problems[0]


async def test_the_rule_alone_does_not_call_the_model(prompts: PromptRegistry) -> None:
    """되묻는 말(ask)은 규칙에 걸린 것이 있을 때만 모델 판정을 부른다. 이 규칙은 모델에게 물을 것이 없어 부르지 않는다."""
    llm = QueueLLM()
    result, steps = await _checker(llm, prompts).check("도착 예정일이 궁금하시면 주문번호를 알려 주세요.", [], use_llm="auto")
    assert llm.requests == [] and steps == []
    assert result.verdict == "ungrounded" and result.mode == "rules_only"
    assert result.problems == [
        f"지킬 수 없는 안내: 도착 예정일이 궁금하시면 주문번호를 알려 주세요. — {arrival_estimate_offers(OFFER)[0].explanation}"
    ]


async def test_the_rule_is_off_unless_asked_for(prompts: PromptRegistry) -> None:
    """판정 API 단독 호출과 판정기 평가는 이 규칙을 쓰지 않는다. 바통마켓의 도구에 기대는 규칙이기 때문이다."""
    result, _ = await _checker(QueueLLM([fake_final(SUPPORTED)]), prompts, on=False).check(f"{PERIOD} {OFFER}", [SHIPPING])
    assert result.verdict == "grounded"


async def test_service_holds_the_offer_and_sends_the_rewrite(service: SupportService, llm: QueueLLM) -> None:
    """에이전트의 검사기에는 규칙이 켜져 있다: 모델 판정이 통과시킨 초안도 고객에게 가지 않고 다시 쓰게 한다."""
    assert service.grounding_checker().block_arrival_offers is False
    conv = service.create_conversation("C-1001")
    llm.push(
        fake_respond(agent_payload(f"{PERIOD} {OFFER}", citations=["K1"])),
        fake_final(SUPPORTED),
        fake_respond(agent_payload(PERIOD, citations=["K1"])),
        fake_final(SUPPORTED),
        fake_final(RESOLVED),
    )
    await service.handle_customer_message(conv["id"], "지금 주문하면 며칠 걸려요?")
    view = service.conversation_view(conv["id"], with_trace=True)
    assert [m["text"] for m in view["messages"] if m["role"] == "ai"] == [PERIOD]
    turn = view["turns"][0]
    assert turn["outcome"] == "answered" and turn["revisions"] == 1 and turn["blocked_count"] == 1
    feedback = llm.requests[2].messages[-1]["content"][0]["content"]
    assert "도착 예정일을 확인해 주겠다거나 확인할 수 있다고 말하지 않습니다" in feedback


def test_v9_no_longer_tells_the_model_to_call_tracking_for_arrival_estimates(prompts: PromptRegistry) -> None:
    def description(version: str) -> str:
        tools = {t["name"]: t for t in tool_definitions(prompts.get("agent", version).tool_descriptions)}
        return str(tools["track_shipment"]["description"])

    assert "도착 예정, " in description("agent-v8"), "v8 까지는 그때의 설명 그대로 나간다"
    assert "도착 예정, " not in description("agent-v9") and "도착 예정일은 없다" in description("agent-v9")
    assert description("agent-v10") == description("agent-v9"), "v10 은 프롬프트의 한 문장만 뺐다"
