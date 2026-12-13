"""고객 대화 API."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse

from batondesk.api.auth import Viewer, get_viewer, open_conversation, require_login
from batondesk.api.deps import client_key, get_service
from batondesk.api.schemas import ConversationCreate, FeedbackCreate, MessageCreate
from batondesk.channels.sendbird import stream_chunks
from batondesk.service import STORE_UNAVAILABLE, ServiceError, SupportService
from batondesk.store.db import StoreUnavailable

router = APIRouter(prefix="/v1/conversations", tags=["대화"])

# 검사를 마친 답을 조각으로 보낼 때 조각 사이에 두는 간격(초). 조각이 한 덩어리로 도착하지 않게 하는 값이다.
DELTA_GAP_SECONDS = 0.03


@router.post(
    "",
    summary="대화 시작",
    description="로그인해야 한다. 고객 계정은 자기 계정에 연결된 예시 고객으로만 시작한다(`customer_id` 는 비워도 된다). "
    "상담원·관리자는 `customer_id` 로 고객을 정한다.",
)
async def create_conversation(
    body: ConversationCreate, viewer: Viewer = Depends(require_login), service: SupportService = Depends(get_service)
) -> dict[str, Any]:
    if viewer.role == "customer":
        if body.customer_id is not None and body.customer_id != viewer.customer_id:
            raise ServiceError(403, "not_your_customer", "다른 고객으로는 대화를 시작할 수 없습니다.")
        customer_id = viewer.customer_id
    else:
        customer_id = body.customer_id
    if customer_id is None:
        raise ServiceError(422, "customer_required", "customer_id 가 필요합니다.")
    return service.create_conversation(customer_id, channel=body.channel, sandbox_id=viewer.sandbox_id, owner_key=viewer.owner_key)


@router.get(
    "",
    summary="대화 목록",
    description="로그인 전에는 저장된 예시 기록만, 고객 계정은 거기에 자기 대화를 더해 받는다. 상담원·관리자는 전부 받는다.",
)
async def list_conversations(
    status: str | None = Query(default=None, description="open | handed_off | closed"),
    source: str | None = Query(default=None, description="live | recorded | rule-engine"),
    limit: int = Query(default=50, ge=1, le=200),
    viewer: Viewer = Depends(get_viewer),
    service: SupportService = Depends(get_service),
) -> dict[str, Any]:
    return {"conversations": service.conversation_list(status=status, source=source, limit=limit, owner_key=viewer.scope)}


@router.get(
    "/{conversation_id}",
    summary="대화 조회",
    description="저장된 예시 기록은 누구나, 그 밖의 대화는 만든 계정과 상담원·관리자만 연다. 남의 대화 번호는 없는 번호와 같은 404 를 받는다. "
    "아래의 메시지·상담원 연결·피드백도 같다.",
)
async def get_conversation(
    request: Request,
    conversation_id: str = Depends(open_conversation),
    after_seq: int = Query(default=0, ge=0, description="이 번호 뒤의 메시지만 받는다(새 메시지 확인용)"),
    trace: bool = Query(default=False, description="true 면 턴별 실행 기록과 근거를 함께 준다"),
    wait: float = Query(
        default=0.0,
        ge=0,
        description="초. `after_seq` 뒤의 메시지가 아직 없으면 이 시간까지(25초가 상한) 기다렸다가 답한다(긴 폴링). 0 이면 기다리지 않는다. "
        "기다리는 요청이 서버의 상한(`BATONDESK_LONG_POLL_MAX_WAITERS`)에 이르면 기다리지 않고 바로 답한다.",
    ),
    service: SupportService = Depends(get_service),
) -> dict[str, Any]:
    if wait <= 0:
        return service.conversation_view(conversation_id, after_seq=after_seq, with_trace=trace)
    return await service.conversation_view_waiting(
        conversation_id, after_seq=after_seq, with_trace=trace, wait=wait, is_disconnected=request.is_disconnected
    )


@router.post("/{conversation_id}/messages", summary="고객 메시지 보내기(응답을 한 번에 받음)")
async def post_message(
    body: MessageCreate, request: Request, conversation_id: str = Depends(open_conversation), service: SupportService = Depends(get_service)
) -> dict[str, Any]:
    return await service.handle_customer_message(conversation_id, body.text, client_key=client_key(request))


@router.post(
    "/{conversation_id}/messages/stream",
    summary="고객 메시지 보내기(진행 상황을 SSE로 받음)",
    description="이벤트: `progress`(단계 안내) → `delta`(답변 조각) → `result`(최종 응답) 또는 `error`. `delta` 는 근거 검사를 "
    "마친 답을 나눠 보내는 것이다. 모델이 쓰는 중인 글자가 아니므로 첫 글자까지 기다리는 시간은 줄지 않는다. `delta` 의 `text` 를 "
    "이어 붙이면 `result.message.text` 와 같다.",
)
async def post_message_stream(
    conversation_id: str,
    body: MessageCreate,
    request: Request,
    viewer: Viewer = Depends(get_viewer),
    service: SupportService = Depends(get_service),
) -> StreamingResponse:
    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
    key = client_key(request)

    async def on_progress(event: dict[str, Any]) -> None:
        await queue.put(("progress", event))

    async def run() -> None:
        try:
            # 볼 수 없는 대화도 다른 오류처럼 error 이벤트로 알린다(이 응답은 이미 스트림으로 시작했다).
            open_conversation(conversation_id, viewer, service)
            result = await service.handle_customer_message(conversation_id, body.text, on_progress=on_progress, client_key=key)
            await queue.put(("result", result))
        except ServiceError as exc:
            await queue.put(("error", {"code": exc.code, "message": exc.message, "status": exc.status_code}))
        except StoreUnavailable:
            code, message = STORE_UNAVAILABLE
            await queue.put(("error", {"code": code, "message": message, "status": 503}))
        except Exception:
            await queue.put(("error", {"code": "internal_error", "message": "처리 중 오류가 발생했습니다.", "status": 500}))
            raise
        finally:
            await queue.put(None)

    async def stream() -> AsyncIterator[str]:
        task = asyncio.create_task(run())
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                event, data = item
                if event == "result":
                    # 검사를 통과한 최종 글만 조각으로 보낸다. 상담원 대기 중(standby)처럼 AI 답이 없으면 조각도 없다.
                    message = data.get("message") or {}
                    if message.get("role") == "ai" and message.get("text"):
                        for chunk in stream_chunks(message["text"]):
                            yield f"event: delta\ndata: {json.dumps({'text': chunk}, ensure_ascii=False)}\n\n"
                            await asyncio.sleep(DELTA_GAP_SECONDS)
                yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"
        finally:
            # 연결이 끊겨도 턴은 끝까지 처리해 기록을 남긴다.
            if not task.done():
                await asyncio.shield(task)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/{conversation_id}/handoff", summary="고객이 상담원 연결을 요청")
async def request_handoff(
    conversation_id: str = Depends(open_conversation), service: SupportService = Depends(get_service)
) -> dict[str, Any]:
    return await service.request_handoff(conversation_id)


@router.post("/{conversation_id}/feedback", summary="해결 여부 피드백")
async def feedback(
    body: FeedbackCreate, conversation_id: str = Depends(open_conversation), service: SupportService = Depends(get_service)
) -> dict[str, Any]:
    return await service.feedback(conversation_id, body.resolved)
