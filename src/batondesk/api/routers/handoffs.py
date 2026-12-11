"""상담원 화면이 쓰는 인계 API.

상담원·관리자 계정은 모든 인계 건을 보고 처리한다. 처리 기록에는 계정의 이름이 남고, 감사 기록에 누가 했는지가 남는다.
고객 계정은 자기 대화의 인계 건만 본다. 체험 설정(`BATONDESK_CUSTOMER_DESK_PREVIEW`, 기본 켜짐)이 켜져 있으면 그 건을
상담원 입장에서 처리해 볼 수 있다. 로그인 전에는 저장된 예시 기록의 인계 건만 본다. 남의 인계 건을 번호로 열면 없는 것과
같은 404 를 받는다(`api/auth.py`).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from batondesk.api.auth import Viewer, audit, ensure_visible, get_viewer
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


def desk_name(viewer: Viewer, service: SupportService, handoff_id: str, given: str) -> str:
    """이 요청이 인계 건을 처리해도 되는지 확인하고, 기록에 남길 상담원 이름을 돌려준다."""
    if viewer.is_staff:
        return viewer.display_name or viewer.actor
    if viewer.role == "visitor":
        raise ServiceError(401, "login_required", "로그인이 필요합니다.")
    handoff = service.repo.get_handoff(handoff_id)
    conv = service.repo.get_conversation(handoff["conversation_id"]) if handoff else None
    own = conv is not None and conv.get("owner_key") == viewer.owner_key
    if not (service.settings.customer_desk_preview and own):
        raise ServiceError(403, "staff_only", "상담원·관리자 계정만 인계 건을 처리할 수 있습니다.")
    return given.strip() or "데모 상담원"


@router.post("/{handoff_id}/claim", summary="상담원이 맡기")
async def claim(
    body: AgentAction,
    handoff_id: str = Depends(visible_handoff),
    viewer: Viewer = Depends(get_viewer),
    service: SupportService = Depends(get_service),
) -> dict[str, Any]:
    name = desk_name(viewer, service, handoff_id, body.agent_name)
    view = service.claim_handoff(handoff_id, name)
    audit(service, viewer, "handoff.claimed", handoff_id, {"as": name})
    return view


@router.post("/{handoff_id}/reply", summary="상담원이 고객에게 답하기")
async def reply(
    body: AgentReply,
    handoff_id: str = Depends(visible_handoff),
    viewer: Viewer = Depends(get_viewer),
    service: SupportService = Depends(get_service),
) -> dict[str, Any]:
    name = desk_name(viewer, service, handoff_id, body.agent_name)
    view = service.agent_reply(handoff_id, name, body.text)
    audit(service, viewer, "handoff.replied", handoff_id, {"as": name})
    return view


@router.post("/{handoff_id}/resolve", summary="인계 건 종료")
async def resolve(
    body: HandoffResolve,
    handoff_id: str = Depends(visible_handoff),
    viewer: Viewer = Depends(get_viewer),
    service: SupportService = Depends(get_service),
) -> dict[str, Any]:
    name = desk_name(viewer, service, handoff_id, body.agent_name)
    view = service.resolve_handoff(handoff_id, name, body.note, body.return_to_ai)
    audit(service, viewer, "handoff.resolved", handoff_id, {"as": name, "return_to_ai": body.return_to_ai})
    return view
