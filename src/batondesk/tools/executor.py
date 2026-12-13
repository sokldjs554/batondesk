"""도구 실행기.

모델이 요청한 도구 호출을 검증하고 실행한 뒤, 모델에게 돌려줄 결과와 실행 기록을 만든다.

안전장치(프롬프트가 아니라 코드로 강제하는 것):
1. 허용 목록 — 정의되지 않은 도구 이름은 실행하지 않는다.
2. 고객 범위 — 주문 조회에는 대화에 묶인 고객 ID만 실린다. 모델이 다른 고객을 지정할 방법이 없다.
3. 쓰기 전 고객 확인 — 취소·반품 접수는 "확인(check_*)으로 받은 코드"가 있어야 하고,
   그 코드는 발급된 턴에서는 쓸 수 없다. 즉 고객 메시지가 한 번 더 온 뒤에만 실행된다.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from batondesk.agent.evidence import Evidence, EvidencePool
from batondesk.kb.models import Chunk, SearchHit
from batondesk.kb.retriever import KnowledgeBase
from batondesk.tools.client import CallOutcome, CommerceClient
from batondesk.tools.consent import customer_agrees
from batondesk.tools.specs import PHOTO_REQUIRED_REASONS, RETURN_REASONS, TOOL_NAMES

_ORDER_ID_RE = re.compile(r"^BM-\d{5}$")
_ITEM_ID_RE = re.compile(r"I-[0-9]{1,3}")


@dataclass
class PendingAction:
    code: str
    action: str  # "cancel" | "return"
    order_id: str
    item_id: str | None
    reason: str | None
    issued_turn: int
    used: bool = False

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


@dataclass
class ToolContext:
    customer_id: str
    sandbox_id: str
    turn_seq: int
    today: date
    pool: EvidencePool
    pending: dict[str, PendingAction] = field(default_factory=dict)
    retrieval_k: int = 5
    customer_text: str | None = None  # 이번 턴의 고객 메시지. 쓰기 실행 전에 동의 표현을 본다(None 이면 보지 않음)


@dataclass
class ToolResult:
    name: str
    args: dict[str, Any]
    content: str  # 모델에게 돌려주는 본문(JSON 문자열)
    is_error: bool
    status: str  # ok | not_found | rejected | unavailable | timeout | invalid | denied
    latency_ms: float
    attempts: int = 1
    evidence_ids: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)

    def trace(self) -> dict[str, Any]:
        return {
            "type": "tool",
            "name": self.name,
            "args": self.args,
            "status": self.status,
            "is_error": self.is_error,
            "latency_ms": self.latency_ms,
            "attempts": self.attempts,
            "evidence_ids": self.evidence_ids,
            **({"detail": self.detail} if self.detail else {}),
        }


_FAILURE_GUIDE = {
    "timeout": "주문 시스템이 제한 시간 안에 응답하지 않았습니다. 재시도까지 실패했습니다. 주문 정보를 추측해서 답하지 마세요.",
    "unavailable": "주문 시스템에 오류가 있어 조회하지 못했습니다. 재시도까지 실패했습니다. 주문 정보를 추측해서 답하지 마세요.",
}


class ToolExecutor:
    def __init__(self, kb: KnowledgeBase, commerce: CommerceClient) -> None:
        self.kb = kb
        self.commerce = commerce

    async def run(self, name: str, args: Any, ctx: ToolContext) -> ToolResult:
        started = time.perf_counter()
        if name not in TOOL_NAMES:
            return self._invalid(name, args, f"허용되지 않은 도구입니다: {name}", started, status="denied")
        if not isinstance(args, dict):
            return self._invalid(name, {}, "도구 인자는 객체여야 합니다.", started)
        handler = getattr(self, f"_tool_{name}")
        result: ToolResult = await handler(args, ctx, started)
        if result.is_error and not result.evidence_ids:
            # 실패한 호출도 근거 묶음에 남긴다. 에이전트는 이 오류 문구를 보고 답을 쓰는데("주문번호 형식이 아닙니다",
            # "주문 시스템이 응답하지 않습니다"), 근거 판정기가 그것을 못 보면 맞는 안내를 근거 없음으로 막는다.
            # 근거의 제목에는 형식을 확인한 주문번호만 적는다. 거부된 호출의 나머지 인자는 모델이 쓴 글 그대로라, 근거에
            # 넣으면 그 글의 숫자·문장이 주문 시스템이 준 근거처럼 규칙 대조·판정 모델·상담원 화면에 섞인다.
            # 실행 기록(trace)에는 받은 인자를 그대로 둔다.
            body = json.loads(result.content)
            ev = ctx.pool.add_tool_result(name, _checked_args(result.args), body, ctx.turn_seq, result.status)
            result.evidence_ids = [ev.id]
            result.content = json.dumps({"evidence_id": ev.id, **body}, ensure_ascii=False)
        return result

    # ---- 지식 검색 ------------------------------------------------------------

    def search(self, query: str, ctx: ToolContext) -> list[Evidence]:
        hits = self.kb.search(query, k=ctx.retrieval_k, today=ctx.today)
        found = [ctx.pool.add_chunk(h.chunk, ctx.today, ctx.turn_seq, query, h.score) for h in hits]
        # 공지는 한 건의 안내를 절로 나눠 색인한 것이라, 한 절만 읽으면 수치나 적용 범위를 놓친다
        # (개발용 A-D-CF-04: "출고 시점" 절만 검색되어 "1~2영업일 더 걸린다"는 절을 못 봤다).
        # 공지의 한 절이 걸리면 같은 공지의 나머지 절도 함께 준다. 순위(검색 평가)는 바꾸지 않는다.
        seen = {e.id for e in found}
        # 함께 읽어야 하는 절(front matter 의 read_together)은 한쪽만 검색돼도 둘 다 준다.
        # "내일 아침에 주문하면 며칠이면 받아요?"에는 "배송 기간" 절만 오고 "출고 시점" 절이 오지 않아, 모델이
        # "토요일 주문의 출고 시점은 안내 문서에 없다"고 답했다(개발용 A-D-CF-06, 최근 6회차 중 4회차).
        # 거꾸로 "출고 시점"만 오면 "배송 기간"과 그 절을 고치는 공지가 빠진다. 순위(검색 평가)는 바꾸지 않는다.
        companions: list[tuple[Chunk, SearchHit]] = []
        for hit in hits:
            for chunk in self.kb.companions_of(hit.chunk.chunk_id):
                ev = ctx.pool.add_chunk(chunk, ctx.today, ctx.turn_seq, query, hit.score, expanded_from=hit.chunk.chunk_id)
                companions.append((chunk, hit))
                if ev.id not in seen:
                    seen.add(ev.id)
                    found.append(ev)
        for hit in hits:
            if hit.chunk.doc_type != "notice":
                continue
            for sibling in self.kb.chunks_of(hit.chunk.doc_id):
                ev = ctx.pool.add_chunk(sibling, ctx.today, ctx.turn_seq, query, hit.score, expanded_from=hit.chunk.chunk_id)
                if ev.id not in seen:
                    seen.add(ev.id)
                    found.append(ev)
        # 시행 중인 공지가 정책의 한 절을 고치고 있으면(front matter 의 amends), 그 절이 검색됐을 때 공지도 함께 준다.
        # 공지는 다른 절들과 다섯 자리를 두고 겨루기 때문에, 고쳐지는 절만 오고 공지는 밀려나는 일이 있다
        # (평가용 A-T-CF-05: "배송 기간" 절은 매번 왔는데 연말 배송 지연 공지는 여섯 번 중 세 번 5위 밖이었고,
        # 그 세 번 모두 공지 없이 "1~3영업일"만 안내했다). 끝난 공지는 붙이지 않는다. 순위(검색 평가)는 바꾸지 않는다.
        # 함께 온 절을 고치는 공지도 같이 준다("출고 시점"으로 "배송 기간"이 딸려 오면 연말 공지도 온다).
        for source, hit in [(h.chunk, h) for h in hits] + companions:
            for chunk in self.kb.amendments_for(source.chunk_id, ctx.today):
                ev = ctx.pool.add_chunk(chunk, ctx.today, ctx.turn_seq, query, hit.score, expanded_from=source.chunk_id)
                if ev.id not in seen:
                    seen.add(ev.id)
                    found.append(ev)
        return found

    def item_category_docs(self, order: Evidence, ctx: ToolContext) -> list[Evidence]:
        """조회한 주문의 품목 분류에만 적용되는 문서(신선식품 등)를 근거로 더한다.

        고객 글에는 상품 이름만 있어서("제주 감귤 3kg 반품하고 싶어요") 검색이 그 품목의 문서를 못 가져올 수 있다.
        품목 분류는 주문 시스템이 알고 있으므로, 주문을 조회했으면 그 분류의 문서를 함께 준다
        (개발용 A-D-UT-01: 신선식품 주문에 일반 단순변심 반품 조건을 안내했다). 검색 순위(검색 평가)는 바꾸지 않는다.
        """
        try:
            items = json.loads(order.text).get("items", [])
        except (ValueError, AttributeError):
            return []
        categories = list(dict.fromkeys(str(i["category"]) for i in items if isinstance(i, dict) and i.get("category")))
        order_id = str(order.meta.get("args", {}).get("order_id", ""))
        found: list[Evidence] = []
        for category in categories:
            for chunk in self.kb.chunks_for_item_category(category, ctx.today):
                found.append(ctx.pool.add_chunk(chunk, ctx.today, ctx.turn_seq, f"주문 {order_id} 의 품목 분류: {category}", 0.0))
        return found

    def tool_docs(self, tool: str, ctx: ToolContext) -> list[Evidence]:
        """이 도구의 결과와 함께 읽어야 하는 문서(front matter 의 with_tool)를 근거로 더한다.

        고객이 주문번호 없이 상품만 말하면("영화티켓 환불 하고 싶어요") 모델은 주문 목록을 조회한다. 그 상품이 목록에
        없을 때 필요한 것은 "바통마켓이 팔지 않는 상품, 다른 곳에서 산 상품" 안내인데, 고객의 말("콘서트 표", "호텔 숙박")이
        그 문서와 겹치지 않으면 검색으로는 오지 않는다. 그래서 주문 목록 조회 결과에 그 문서를 함께 준다
        (사용자 평가 C 질문: 팔지 않는 상품이라는 말 없이 주문번호만 되물었다). 검색 순위(검색 평가)는 바꾸지 않는다.
        """
        return [
            ctx.pool.add_chunk(chunk, ctx.today, ctx.turn_seq, f"도구 {tool} 의 결과와 함께 주는 문서", 0.0)
            for chunk in self.kb.chunks_with_tool(tool, ctx.today)
        ]

    async def _tool_search_knowledge(self, args: dict[str, Any], ctx: ToolContext, started: float) -> ToolResult:
        query = str(args.get("query", "")).strip()
        if not query:
            return self._invalid("search_knowledge", args, "query 가 비어 있습니다.", started)
        await self.kb.warm([query])
        found = self.search(query, ctx)
        body = {
            "query": query,
            "passages": [{"evidence_id": e.id, "title": e.title, "text": e.text} for e in found],
            "note": "검색 결과에 답이 없으면 없다고 말하세요. 결과에 없는 내용을 지어내지 마세요."
            if found
            else "일치하는 문서가 없습니다.",
        }
        return ToolResult(
            "search_knowledge",
            {"query": query},
            json.dumps(body, ensure_ascii=False),
            False,
            "ok",
            _ms(started),
            evidence_ids=[e.id for e in found],
            detail={"hits": [{"evidence_id": e.id, "chunk_id": e.meta["chunk_id"], "score": e.meta["score"]} for e in found]},
        )

    # ---- 주문 조회 ------------------------------------------------------------

    async def _tool_list_my_orders(self, args: dict[str, Any], ctx: ToolContext, started: float) -> ToolResult:
        outcome = await self.commerce.call(
            "GET", f"/customers/{ctx.customer_id}/orders", sandbox_id=ctx.sandbox_id, customer_id=ctx.customer_id
        )
        return self._from_outcome("list_my_orders", {}, outcome, ctx, started)

    async def _tool_get_order(self, args: dict[str, Any], ctx: ToolContext, started: float) -> ToolResult:
        order_id = _norm_order_id(args.get("order_id"))
        if order_id is None:
            return self._invalid("get_order", args, "주문번호 형식이 아닙니다. 형식: BM-숫자5자리 (예: BM-12345)", started)
        outcome = await self.commerce.call("GET", f"/orders/{order_id}", sandbox_id=ctx.sandbox_id, customer_id=ctx.customer_id)
        return self._from_outcome("get_order", {"order_id": order_id}, outcome, ctx, started)

    async def _tool_track_shipment(self, args: dict[str, Any], ctx: ToolContext, started: float) -> ToolResult:
        order_id = _norm_order_id(args.get("order_id"))
        if order_id is None:
            return self._invalid("track_shipment", args, "주문번호 형식이 아닙니다. 형식: BM-숫자5자리", started)
        outcome = await self.commerce.call("GET", f"/orders/{order_id}/shipment", sandbox_id=ctx.sandbox_id, customer_id=ctx.customer_id)
        return self._from_outcome("track_shipment", {"order_id": order_id}, outcome, ctx, started)

    # ---- 취소·반품: 확인 → (다음 턴) 실행 ----------------------------------------

    async def _tool_check_cancellation(self, args: dict[str, Any], ctx: ToolContext, started: float) -> ToolResult:
        order_id = _norm_order_id(args.get("order_id"))
        if order_id is None:
            return self._invalid("check_cancellation", args, "주문번호 형식이 아닙니다. 형식: BM-숫자5자리", started)
        outcome = await self.commerce.call(
            "POST",
            f"/orders/{order_id}/cancel",
            sandbox_id=ctx.sandbox_id,
            customer_id=ctx.customer_id,
            json_body={"dry_run": True},
        )
        if outcome.ok and outcome.data.get("allowed"):
            outcome.data["confirmation_code"] = self._issue(ctx, "cancel", order_id, None, None)
            outcome.data["next_step"] = (
                "고객에게 환불 금액을 알리고 취소할지 물어보세요. 고객이 다음 메시지에서 동의하면 execute_confirmed_action 을 부르세요."
            )
        return self._from_outcome("check_cancellation", {"order_id": order_id}, outcome, ctx, started)

    async def _tool_check_return(self, args: dict[str, Any], ctx: ToolContext, started: float) -> ToolResult:
        order_id = _norm_order_id(args.get("order_id"))
        item_id = str(args.get("item_id", "")).strip()
        reason = str(args.get("reason", "")).strip()
        if order_id is None:
            return self._invalid("check_return", args, "주문번호 형식이 아닙니다. 형식: BM-숫자5자리", started)
        # item_id 는 주문 시스템이 결과에 그대로 되돌려 주므로 형식이 맞는 값만 보낸다(되돌아온 글은 근거가 된다).
        if reason not in RETURN_REASONS or not _ITEM_ID_RE.fullmatch(item_id):
            return self._invalid(
                "check_return", args, f"item_id(형식: I-숫자, 예: I-1)와 reason({', '.join(RETURN_REASONS)})이 필요합니다.", started
            )
        clean = {"order_id": order_id, "item_id": item_id, "reason": reason}
        outcome = await self.commerce.call(
            "POST",
            f"/orders/{order_id}/returns",
            sandbox_id=ctx.sandbox_id,
            customer_id=ctx.customer_id,
            json_body={"item_id": item_id, "reason": reason, "dry_run": True},
        )
        if outcome.ok and outcome.data.get("allowed") and reason in PHOTO_REQUIRED_REASONS:
            # 불량·오배송·파손 반품은 사진을 첨부해야 접수된다(kb/defective-items.md). 이 서비스에는 사진을 받는 곳이 없어
            # 사진 없이 접수하지 않는다(저장소 주인의 결정, 2026-12-10). 확인 코드를 주지 않으므로 실행도 되지 않는다.
            outcome.data["photo_required"] = True
            outcome.data["accepted_in_chat"] = False
            outcome.data["next_step"] = (
                "이 반품은 사진 첨부가 필요한 사유라서 이 채팅에서는 접수하지 않습니다(사진을 받는 곳이 없습니다). "
                "환불 예상 금액은 안내해도 되지만 접수했다거나 접수하겠다고 말하지 마세요. 사진을 보내는 방법은 문서에서 "
                "확인되지 않는다고 말하고, 상담원에게 넘겨 드릴지 물어보세요."
            )
        elif outcome.ok and outcome.data.get("allowed") and not outcome.data.get("needs_agent_review"):
            outcome.data["confirmation_code"] = self._issue(ctx, "return", order_id, item_id, reason)
            outcome.data["next_step"] = (
                "고객에게 반품 배송비와 환불 예상 금액을 알리고 접수할지 물어보세요. 고객이 다음 메시지에서 동의하면 execute_confirmed_action 을 부르세요."
            )
        return self._from_outcome("check_return", clean, outcome, ctx, started)

    async def _tool_execute_confirmed_action(self, args: dict[str, Any], ctx: ToolContext, started: float) -> ToolResult:
        code = str(args.get("confirmation_code", "")).strip()
        clean = {"confirmation_code": code}
        pending = ctx.pending.get(code)
        if pending is None or pending.used:
            return self._denied(
                "execute_confirmed_action",
                clean,
                "유효한 확인 코드가 아닙니다. check_cancellation 또는 check_return 으로 먼저 확인하세요.",
                started,
            )
        if pending.issued_turn >= ctx.turn_seq:
            return self._denied(
                "execute_confirmed_action",
                clean,
                "이 코드는 방금 발급되었습니다. 고객에게 내용을 안내하고 고객의 동의 메시지를 받은 다음 턴에 실행할 수 있습니다.",
                started,
            )
        if ctx.customer_text is not None and not customer_agrees(ctx.customer_text, pending.order_id):
            return self._denied(
                "execute_confirmed_action",
                clean,
                "고객의 이번 메시지에서 동의를 확인하지 못했습니다. 실행하지 않았습니다. 처리 내용을 다시 안내하고 진행할지 물어보세요.",
                started,
            )
        if pending.action == "return" and pending.reason in PHOTO_REQUIRED_REASONS:
            return self._denied(
                "execute_confirmed_action",
                clean,
                "불량·오배송·파손 반품은 사진 첨부가 필요한데 이 채팅에서는 사진을 받을 수 없어 접수하지 않습니다. 상담원 연결을 안내하세요.",
                started,
            )
        body: dict[str, Any]
        if pending.action == "cancel":
            path, body = f"/orders/{pending.order_id}/cancel", {"dry_run": False}
        else:
            path = f"/orders/{pending.order_id}/returns"
            body = {"item_id": pending.item_id, "reason": pending.reason, "dry_run": False}
        outcome = await self.commerce.call(
            "POST", path, sandbox_id=ctx.sandbox_id, customer_id=ctx.customer_id, json_body=body, idempotent=False
        )
        if outcome.ok and outcome.data.get("executed"):
            pending.used = True
        return self._from_outcome(
            "execute_confirmed_action",
            {**clean, "action": pending.action, "order_id": pending.order_id},
            outcome,
            ctx,
            started,
        )

    # ---- 내부 ----------------------------------------------------------------

    def _issue(self, ctx: ToolContext, action: str, order_id: str, item_id: str | None, reason: str | None) -> str:
        code = f"CF-{secrets.token_hex(3).upper()}"
        ctx.pending[code] = PendingAction(code, action, order_id, item_id, reason, ctx.turn_seq)
        return code

    def _from_outcome(self, name: str, args: dict[str, Any], outcome: CallOutcome, ctx: ToolContext, started: float) -> ToolResult:
        if outcome.ok:
            ev = ctx.pool.add_tool_result(name, args, outcome.data, ctx.turn_seq, "ok")
            body: dict[str, Any] = {"evidence_id": ev.id, "result": outcome.data}
            docs = self.tool_docs(name, ctx)
            if docs:
                body["related_knowledge"] = [{"evidence_id": d.id, "title": d.title, "text": d.text} for d in docs]
            content = json.dumps(body, ensure_ascii=False)
            detail = {"with_docs": [d.meta["chunk_id"] for d in docs]} if docs else {}
            return ToolResult(name, args, content, False, "ok", _ms(started), outcome.attempts, [ev.id], detail)
        if outcome.status == "not_found":
            # "없다"는 것도 답변의 근거가 된다(없는 주문을 있다고 말하면 안 되므로).
            data = {"found": False, "message": outcome.error or "찾을 수 없습니다."}
            ev = ctx.pool.add_tool_result(name, args, data, ctx.turn_seq, "not_found")
            content = json.dumps({"evidence_id": ev.id, "result": data}, ensure_ascii=False)
            return ToolResult(name, args, content, False, "not_found", _ms(started), outcome.attempts, [ev.id])
        guide = _FAILURE_GUIDE.get(outcome.status, outcome.error or "요청이 거부되었습니다.")
        content = json.dumps({"error": outcome.status, "message": guide, "attempts": outcome.attempts}, ensure_ascii=False)
        return ToolResult(name, args, content, True, outcome.status, _ms(started), outcome.attempts, detail={"error": outcome.error})

    def _invalid(self, name: str, args: Any, message: str, started: float, status: str = "invalid") -> ToolResult:
        content = json.dumps({"error": status, "message": message}, ensure_ascii=False)
        return ToolResult(name, args if isinstance(args, dict) else {}, content, True, status, _ms(started))

    def _denied(self, name: str, args: dict[str, Any], message: str, started: float) -> ToolResult:
        return self._invalid(name, args, message, started, status="denied")


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)


def _norm_order_id(value: Any) -> str | None:
    text = str(value or "").strip().upper().replace(" ", "")
    return text if _ORDER_ID_RE.match(text) else None


def _checked_args(args: dict[str, Any]) -> dict[str, Any]:
    order_id = _norm_order_id(args.get("order_id"))
    return {"order_id": order_id} if order_id else {}
