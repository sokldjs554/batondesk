"""운영 화면이 쓰는 API: 지표, 실행 기록, 프롬프트 버전, 배포 정보, 데모 제어."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from batondesk import __version__
from batondesk.api.auth import Viewer, audit, get_viewer, require_admin, require_login
from batondesk.api.deps import get_service
from batondesk.api.schemas import FaultSet, WebhookMessage
from batondesk.channels import sendbird
from batondesk.clock import parse_now
from batondesk.obs.metrics import compute_metrics
from batondesk.service import ServiceError, SupportService

router = APIRouter(tags=["운영"])
log = logging.getLogger("batondesk.channels")
_STARTED = time.time()


@router.get("/healthz", summary="상태 확인", tags=["운영"])
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/v1/release", summary="배포된 코드·프롬프트·모델 정보")
async def release(service: SupportService = Depends(get_service)) -> dict[str, Any]:
    settings = service.settings
    in_use = {
        "agent": service.prompts.get("agent", settings.agent_prompt),
        "grounding": service.prompts.get("grounding", settings.grounding_prompt),
        "resolution": service.prompts.get("resolution", settings.resolution_prompt),
    }
    return {
        "name": "batondesk",
        "version": __version__,
        "git_sha": settings.resolved_git_sha,
        "uptime_s": round(time.time() - _STARTED),
        "engine": service.engine_info(),
        "store": service.store_info(),
        "prompts": {kind: {"id": version.id, "sha256": version.sha256[:12]} for kind, version in in_use.items()},
        "knowledge_base": {"documents": len(service.kb.docs), "chunks": len(service.kb.chunks)},
        "retrieval": service.retrieval_info(),
        "grounding_mode": settings.grounding_mode,
        "data_notice": "주문·고객·정책은 가상의 예시 쇼핑몰 '바통마켓'의 예시 데이터입니다.",
    }


@router.get("/v1/prompts", summary="프롬프트 버전 목록")
async def prompts(service: SupportService = Depends(get_service)) -> dict[str, Any]:
    lock = service.prompts.read_lock()
    return {
        "active": service.prompts.active,
        "versions": [{**v.describe(), "locked": v.id in lock} for v in service.prompts.all_versions()],
    }


@router.get("/v1/prompts/{version_id}", summary="프롬프트 버전 본문")
async def prompt_detail(version_id: str, service: SupportService = Depends(get_service)) -> dict[str, Any]:
    version = service.prompts.versions.get(version_id)
    if version is None:
        raise ServiceError(404, "prompt_not_found", "프롬프트 버전을 찾을 수 없습니다.")
    return {**version.describe(), "system": version.system, "tool_descriptions": version.tool_descriptions}


@router.get(
    "/v1/evals",
    summary="저장소에 커밋된 평가 결과 요약",
    description="`eval_results/index.json` 을 그대로 돌려준다. 실제 모델로 돌린 평가 실행만 들어 있다.",
)
async def evals(service: SupportService = Depends(get_service)) -> dict[str, Any]:
    path = service.settings.data_dir.parent / "eval_results" / "index.json"
    if not path.exists():
        return {"available": False, "note": "실제 모델로 돌린 평가 결과가 아직 저장소에 없습니다.", "sections": []}
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


@router.get("/v1/metrics/summary", summary="운영 지표")
async def metrics_summary(
    source: str | None = Query(default=None, description="live | recorded | rule-engine. 비우면 전체"),
    viewer: Viewer = Depends(get_viewer),
    service: SupportService = Depends(get_service),
) -> dict[str, Any]:
    # 상담원·관리자가 아니면 자기 계정의 대화와 저장된 예시 기록만으로 계산한 값을 준다.
    return {**compute_metrics(service.repo, source, owner_key=viewer.scope), "engine": service.engine_info(), "viewer": viewer.role}


class ReviewMark(BaseModel):
    status: Literal["checked", "fixed", "no_action"] | None = Field(
        description="checked 확인함 · fixed 고침(지식 문서·프롬프트·코드) · no_action 손볼 것 없음. null 이면 표시를 지워 다시 미확인으로 둔다."
    )
    note: str = Field(default="", max_length=500, description="무엇을 봤고 무엇을 했는지 한두 문장")


@router.put("/v1/review/{conversation_id}/{turn_seq}", summary="검토 대기열의 처리 상태 남기기(관리자 전용)")
async def mark_review(
    conversation_id: str,
    turn_seq: int,
    body: ReviewMark,
    viewer: Viewer = Depends(require_admin),
    service: SupportService = Depends(get_service),
) -> dict[str, Any]:
    if not any(t["turn_seq"] == turn_seq for t in service.repo.turns(conversation_id)):
        raise ServiceError(404, "turn_not_found", "그 대화의 그 턴을 찾을 수 없습니다.")
    service.repo.set_review_mark(conversation_id, turn_seq, body.status, body.note.strip())
    service.repo.add_event("review.marked", conversation_id, {"turn_seq": turn_seq, "status": body.status})
    audit(service, viewer, "review.marked", f"{conversation_id}#{turn_seq}", {"status": body.status})
    marks = service.repo.review_marks([(conversation_id, turn_seq)])
    return {"conversation_id": conversation_id, "turn_seq": turn_seq, "review": marks.get((conversation_id, turn_seq))}


@router.get("/v1/events", summary="최근 운영 이벤트(로그)")
async def events(
    type: str | None = Query(default=None, description="llm.call | tool.call | kb.search | handoff.created | turn.completed …"),
    limit: int = Query(default=100, ge=1, le=500),
    viewer: Viewer = Depends(get_viewer),
    service: SupportService = Depends(get_service),
) -> dict[str, Any]:
    # 고객 계정에는 자기 대화의 이벤트만 준다. 대화에 묶이지 않은 이벤트는 상담원·관리자만 본다.
    return {"events": service.repo.events(type, limit, owner_key=viewer.scope)}


# ---- 데모 제어 -------------------------------------------------------------------

demo = APIRouter(prefix="/v1/demo", tags=["데모 제어"])


@demo.get("/customers", summary="예시 고객과 주문")
async def demo_customers(viewer: Viewer = Depends(get_viewer), service: SupportService = Depends(get_service)) -> dict[str, Any]:
    sandbox = service.commerce_store.sandbox(viewer.sandbox_id)
    out = []
    for customer in service.customers():
        orders = [sandbox.view(o) for o in sandbox.orders.values() if o["customer_id"] == customer["customer_id"]]
        out.append(
            {
                **customer,
                "orders": [
                    {
                        "order_id": o["order_id"],
                        "status_label": o["status_label"],
                        "items": ", ".join(i["name"] for i in o["items"]),
                        "paid_total": o["paid_total"],
                        "ordered_at": o["ordered_at"],
                    }
                    for o in orders
                ],
            }
        )
    return {"customers": out, "notice": "가상의 예시 고객·주문입니다."}


@demo.get("/sandbox", summary="예시 주문 시스템 상태")
async def demo_sandbox(viewer: Viewer = Depends(get_viewer), service: SupportService = Depends(get_service)) -> dict[str, Any]:
    sandbox = service.commerce_store.sandbox(viewer.sandbox_id)
    return {"fault": sandbox.fault, "now": sandbox.now().isoformat(timespec="seconds"), "audit": list(sandbox.audit)}


@demo.put(
    "/fault",
    summary="예시 주문 시스템 장애 재현 켜기/끄기",
    description="로그인한 계정의 주문 데이터에만 적용된다. 로그인 전에 보는 공용 데이터는 바꿀 수 없다.",
)
async def demo_fault(
    body: FaultSet, viewer: Viewer = Depends(require_login), service: SupportService = Depends(get_service)
) -> dict[str, Any]:
    sandbox = service.commerce_store.sandbox(viewer.sandbox_id)
    sandbox.set_fault(body.mode)
    service.repo.add_event("demo.fault_set", None, {"mode": body.mode})
    audit(service, viewer, "demo.fault_set", viewer.sandbox_id, {"mode": body.mode})
    return {"fault": sandbox.fault}


@demo.post("/reset", summary="예시 주문 데이터 초기화", description="로그인한 계정의 주문 데이터를 처음 상태로 돌린다.")
async def demo_reset(
    request: Request, viewer: Viewer = Depends(require_login), service: SupportService = Depends(get_service)
) -> dict[str, Any]:
    fixed = parse_now(request.query_params.get("fixed_now"))
    service.commerce_store.reset(viewer.sandbox_id, fixed_now=fixed)
    audit(service, viewer, "demo.reset", viewer.sandbox_id)
    return {"reset": True}


# ---- 채널 연동 -------------------------------------------------------------------

channels = APIRouter(prefix="/v1/channels", tags=["채널 연동"])


@channels.post(
    "/webhook",
    summary="외부 채팅 채널용 웹훅",
    description="메신저·채팅 플랫폼이 고객 메시지를 이 주소로 보내면 답변을 JSON으로 돌려준다. "
    "같은 (channel, external_user_key) 의 메시지는 같은 대화로 이어진다. 특정 플랫폼의 서명 검증은 넣지 않았다.",
)
async def webhook(body: WebhookMessage, service: SupportService = Depends(get_service)) -> dict[str, Any]:
    key = f"{body.channel}:{body.external_user_key}"
    conv = service.repo.find_conversation_by_meta(body.channel, key)
    if conv is None:
        view = service.create_conversation(body.customer_id, channel=body.channel, meta={"external_key": key})
        conversation_id = view["id"]
    else:
        conversation_id = conv["id"]
    result = await service.handle_customer_message(conversation_id, body.text, client_key=key)
    if result["standby"]:
        return {"conversation_id": conversation_id, "reply": None, "action": "standby", "notice": result["notice"]}
    message = result["message"]
    return {
        "conversation_id": conversation_id,
        "reply": message["text"],
        "action": message["payload"]["action"],
        "sources": [{"id": c["id"], "title": c["title"]} for c in message["payload"]["citations"]],
        "handoff": bool(result["handoff"]),
    }


# ---- Sendbird Chat 봇 ----------------------------------------------------------

_tasks: set[asyncio.Task[None]] = set()


async def _reply_to_sendbird(service: SupportService, message: sendbird.BotMessage, *, verified_by: sendbird.VerifiedBy) -> None:
    settings = service.settings
    assert settings.sendbird_api_token
    client = sendbird.SendbirdClient(settings.sendbird_app_id or message.app_id, settings.sendbird_api_token)
    key = f"sendbird:{message.channel_url}:{message.sender_id}"
    typing = settings.sendbird_typing and message.channel_type == "group"
    try:
        if verified_by == "refetch":
            if not await client.confirm_message(message):
                log.warning("sendbird callback not confirmed", extra={"message_id": message.message_id})
                service.repo.add_event("channel.sendbird.rejected", None, {"message_id": message.message_id, "verified_by": verified_by})
                return
            # 다시 읽어 확인한 메시지만 받은 것으로 적는다. 꾸민 요청이 앞으로 올 번호를 먼저 차지하지 못하게.
            if not service.repo.claim_channel_message("sendbird", message.message_id):
                return
        if typing:
            await client.typing(message.channel_url, message.bot_userid, on=True)
        conv = service.repo.find_conversation_by_meta("sendbird", key)
        if conv is None:
            view = service.create_conversation(settings.sendbird_customer_id, channel="sendbird", meta={"external_key": key})
            conversation_id = view["id"]
        else:
            conversation_id = conv["id"]
        service.repo.add_event("channel.sendbird.received", conversation_id, {"message_id": message.message_id, "verified_by": verified_by})
        result = await service.handle_customer_message(conversation_id, message.text, client_key=key)
        if typing:
            await client.typing(message.channel_url, message.bot_userid, on=False)
            typing = False
        if result["standby"]:
            return  # 상담원이 이어받은 대화: 봇은 답하지 않는다
        reply = result["message"]
        payload = reply["payload"]
        if settings.sendbird_stream:
            await client.send_bot_stream(message.bot_userid, message.channel_url, reply["text"], target_message_id=message.message_id)
        else:
            data = json.dumps(
                {
                    "conversation_id": conversation_id,
                    "action": payload["action"],
                    "sources": [c["title"] for c in payload["citations"]],
                    "handoff": bool(result["handoff"]),
                },
                ensure_ascii=False,
            )
            await client.send_bot_message(message.bot_userid, message.channel_url, reply["text"], data=data)
        service.repo.add_event(
            "channel.sendbird.replied",
            conversation_id,
            {"message_id": message.message_id, "verified_by": verified_by, "streamed": settings.sendbird_stream},
        )
    except ServiceError as exc:
        await client.send_bot_message(message.bot_userid, message.channel_url, exc.message)
    except Exception:  # 콜백은 이미 200 으로 끝났다. 실패는 로그로만 남긴다.
        log.exception("sendbird reply failed", extra={"message_id": message.message_id})
    finally:
        if typing:
            await client.typing(message.channel_url, message.bot_userid, on=False)
        await client.http.aclose()


@channels.post(
    "/sendbird/bot",
    summary="Sendbird Chat 봇 콜백",
    description="Sendbird 봇의 콜백 주소. 서명(x-sendbird-signature, 마스터 API 토큰의 HMAC-SHA256) 또는 "
    "봇 토큰을 확인한 뒤 바로 200을 돌려주고, 답변은 Sendbird Platform API로 채널에 올린다. "
    "같은 메시지가 다시 와도 한 번만 답한다(받은 메시지 번호를 저장소에 남긴다). 설정 방법: docs/sendbird.md",
)
async def sendbird_bot(request: Request, service: SupportService = Depends(get_service)) -> JSONResponse:
    settings = service.settings
    if not settings.sendbird_api_token:
        return JSONResponse(
            status_code=503, content={"error": {"code": "sendbird_not_configured", "message": "Sendbird 연동이 설정되지 않았습니다."}}
        )
    raw = await request.body()
    try:
        payload = json.loads(raw)
    except ValueError:
        return JSONResponse(status_code=400, content={"error": {"code": "bad_json", "message": "JSON 본문이 아닙니다."}})
    signature = request.headers.get("x-sendbird-signature")
    verified_by = sendbird.verification_path(signature=signature, bot_token=settings.sendbird_bot_token)
    if verified_by != "refetch" and not sendbird.verify(
        raw, payload, signature=signature, api_token=settings.sendbird_api_token, bot_token=settings.sendbird_bot_token
    ):
        return JSONResponse(
            status_code=401, content={"error": {"code": "bad_signature", "message": "Sendbird 요청으로 확인되지 않았습니다."}}
        )
    message = sendbird.parse(payload)
    if message is None:
        return JSONResponse({"ok": True, "queued": False})
    # 서명이나 봇 토큰으로 확인한 메시지는 여기서 받은 것으로 적는다. 같은 번호가 다시 오면 답하지 않는다(재전송).
    # 둘 다 없으면 답을 만들기 전에 그 메시지가 Sendbird 에 실제로 있는지 다시 읽어 보고, 그 뒤에 적는다.
    if verified_by != "refetch" and not service.repo.claim_channel_message("sendbird", message.message_id):
        return JSONResponse({"ok": True, "queued": False})
    task = asyncio.create_task(_reply_to_sendbird(service, message, verified_by=verified_by))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return JSONResponse({"ok": True, "queued": True})
