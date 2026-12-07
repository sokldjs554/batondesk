"""상담원 화면이 쓰는 인계 API.

방문자는 자기가 만든 대화의 인계 건과 저장된 예시 기록의 인계 건만 보고 처리한다. 남의 인계 건을
번호로 열면 없는 것과 같은 404 를 받는다. 관리자로 로그인하면 전부 본다(`api/auth.py`).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from batondesk.api.auth import Viewer, ensure_visible, get_viewer
from batondesk.api.deps import get_service
from batondesk.api.schemas import AgentAction, AgentReply, HandoffResolve
from batondesk.service import ServiceError, SupportService

router = APIRouter(prefix="/v1/handoffs", tags=["상담원 인계"])


def visible_handoff(handoff_id: str, viewer: Viewer = Depends(get_viewer), service: SupportService = Depends(get_service)) -> str:
    """이 요청을 보낸 쪽이 볼 수 있는 인계 건인지 확인하고 번호를 돌려준다."""
    not_found = ServiceError(404, "handoff_not_found", "인계 건을 찾을 수 없습니다.")
    handoff = service.repo.get_handoff(handoff_id)
    if handoff is None:
        raise not_found
    ensure_visible(service, viewer, handoff["conversation_id"], not_found=not_found)
    return handoff_id


@router.get("", summary="인계 목록")
async def list_handoffs(
    status: str | None = Query(default=None, description="waiting | assigned | resolved"),
    viewer: Viewer = Depends(get_viewer),
    service: SupportService = Depends(get_service),
) -> dict[str, Any]:
    return {"handoffs": service.handoff_list(status, owner_key=viewer.scope)}


@router.get("/{handoff_id}", summary="인계 건 상세(대화·근거·도구 결과·미해결 사유)")
async def get_handoff(handoff_id: str = Depends(visible_handoff), service: SupportService = Depends(get_service)) -> dict[str, Any]:
    return service.handoff_view(handoff_id)


@router.post("/{handoff_id}/claim", summary="상담원이 맡기")
async def claim(
    body: AgentAction, handoff_id: str = Depends(visible_handoff), service: SupportService = Depends(get_service)
) -> dict[str, Any]:
    return service.claim_handoff(handoff_id, body.agent_name)


@router.post("/{handoff_id}/reply", summary="상담원이 고객에게 답하기")
async def reply(
    body: AgentReply, handoff_id: str = Depends(visible_handoff), service: SupportService = Depends(get_service)
) -> dict[str, Any]:
    return service.agent_reply(handoff_id, body.agent_name, body.text)


@router.post("/{handoff_id}/resolve", summary="인계 건 종료")
async def resolve(
    body: HandoffResolve, handoff_id: str = Depends(visible_handoff), service: SupportService = Depends(get_service)
) -> dict[str, Any]:
    return service.resolve_handoff(handoff_id, body.agent_name, body.note, body.return_to_ai)
