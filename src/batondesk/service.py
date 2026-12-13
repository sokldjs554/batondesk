"""상담 서비스: 대화 한 건의 생애(문의 → AI 응답 → 인계 → 상담원 응대 → 종료)를 다룬다.

API 계층은 이 클래스만 부르고, 이 클래스는 에이전트 그래프·판정기·저장소를 묶는다.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from batondesk import accounts
from batondesk.agent.evidence import EvidencePool
from batondesk.agent.graph import AgentGraph, HistoryItem, ProgressFn, TurnConfig, TurnInput, TurnResult, build_agent_graph, run_turn
from batondesk.agent.protocol import HANDOFF_REASON_LABEL
from batondesk.checks.grounding import GroundingChecker
from batondesk.checks.resolution import RESOLVED, ResolutionChecker, ResolutionResult
from batondesk.commerce.app import create_commerce_app
from batondesk.commerce.store import CommerceStore
from batondesk.kb.embeddings import DenseIndex, OpenAIQueryEmbedder, load_dense_index
from batondesk.kb.retriever import KnowledgeBase
from batondesk.llm.base import LLMClient, LLMError, LLMRequest, LLMResponse
from batondesk.obs import otlp
from batondesk.obs.logging import log_event
from batondesk.prompts.registry import PromptRegistry
from batondesk.settings import Settings
from batondesk.store.db import Store, open_database, schema_version, utcnow
from batondesk.store.repo import Repo
from batondesk.tools.client import CommerceClient
from batondesk.tools.executor import PendingAction, ToolExecutor

ROLE_LABEL = {"customer": "고객", "ai": "AI", "agent": "상담원"}
PRUNE_EVERY_S = 6 * 3600  # 보관 기간이 지난 대화를 지우는 간격(서버가 뜰 때 한 번, 그 뒤로는 새 대화가 생길 때 확인)
RETURN_WINDOW_HOURS = 24  # 해결로 본 대화 뒤에 같은 고객이 다시 오면 신호로 남기는 시간
STANDBY_NOTICE = "상담원이 대화를 이어받았습니다. 보내신 메시지는 상담원에게 전달되며, AI는 답하지 않습니다."


# 저장소에 닿지 못했을 때 API 가 돌려주는 오류(코드, 안내문). 연결이 끊긴 채 다시 맺지 못한 경우다(store/postgres.py).
STORE_UNAVAILABLE = ("store_unavailable", "데이터베이스에 잠시 연결하지 못했습니다. 잠시 뒤에 다시 시도해 주세요.")


# 긴 폴링이 한 번에 붙잡아 둘 수 있는 가장 긴 시간(초). 호스팅의 요청 제한시간보다 짧게 둔다.
LONG_POLL_MAX_WAIT_S = 25.0


class ServiceError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class _NotifyingRepo(Repo):
    """메시지를 쓰면 이 서버에서 기다리는 긴 폴링 요청을 바로 깨운다(다른 서버가 쓴 메시지는 폴링이 찾는다)."""

    def __init__(self, db: Store, notify: Callable[[str], None]) -> None:
        super().__init__(db)
        self._notify = notify

    def add_message(self, conversation_id: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        message = super().add_message(conversation_id, *args, **kwargs)
        self._notify(conversation_id)  # 저장이 끝난 뒤에 깨운다
        return message


class MeteredLLM:
    """모델 호출마다 추정 비용을 하루 한도 장부에 더한다."""

    def __init__(self, inner: LLMClient, repo: Repo) -> None:
        self.inner = inner
        self.repo = repo
        self.engine = inner.engine

    async def complete(self, request: LLMRequest) -> LLMResponse:
        response = await self.inner.complete(request)
        if response.engine == "anthropic":
            self.repo.add_spend(response.cost_usd or 0.0)
        return response


class SupportService:
    def __init__(self, settings: Settings, *, llm: LLMClient | None = None, db: Store | None = None) -> None:
        self.settings = settings
        self.db = db or open_database(settings)
        # 긴 폴링 대기자: 대화 번호 → 깨우는 신호들. 대기자 수는 settings.long_poll_max_waiters 로 묶는다.
        self._pollers: dict[str, set[asyncio.Event]] = {}
        self._pollers_lock = threading.Lock()
        self._poll_loop: asyncio.AbstractEventLoop | None = None
        self._poll_waiting = 0
        self._closing = False
        self.repo = _NotifyingRepo(self.db, self._wake_pollers)
        self.sync_admin_account()
        self._pruned_at = time.monotonic()
        self.kb = KnowledgeBase.from_dir(settings.kb_dir)
        self.embedder: OpenAIQueryEmbedder | None = None
        if settings.retrieval_mode == "hybrid_dense":
            self._enable_dense()
        self.prompts = PromptRegistry(settings.prompts_dir)
        # 예시 주문 상태도 같은 저장소에 둔다. 서버가 여러 대여도 한 방문자의 취소·반품이 어느 서버에서나 보인다.
        self.commerce_store = CommerceStore(settings.data_dir / "commerce" / "orders.json", db=self.db)
        self.commerce_app = create_commerce_app(self.commerce_store)
        if settings.commerce_url:
            self._http = httpx.AsyncClient(base_url=settings.commerce_url)
        else:
            self._http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.commerce_app), base_url="http://example-commerce")
        self.commerce = CommerceClient(self._http, timeout_s=settings.tool_timeout_s, retries=settings.tool_retries)
        self.executor = ToolExecutor(self.kb, self.commerce)

        raw_llm = llm
        if raw_llm is None:
            mode = settings.effective_llm_mode
            if mode == "live":
                from batondesk.llm.anthropic_llm import AnthropicLLM

                raw_llm = AnthropicLLM(
                    timeout_s=settings.llm_timeout_s,
                    max_attempts=settings.llm_max_attempts,
                    thinking_off=settings.thinking_off_purposes,
                )
            elif mode == "scripted":
                from batondesk.llm.scripted import RuleLLM

                raw_llm = RuleLLM()
        self.llm: LLMClient | None = MeteredLLM(raw_llm, self.repo) if raw_llm is not None else None
        self._graphs: dict[tuple[str, str, str], AgentGraph] = {}
        self._background: set[asyncio.Task[Any]] = set()
        self._export_tasks: set[asyncio.Task[bool]] = set()
        # OTLP 로 내보낼 때만 쓰는 바깥 연결(평소에는 열지 않는다). 시험에서는 transport 를 바꿔 끼운다.
        self._http_out = httpx.AsyncClient()
        self.resolution_inline = False  # 테스트·평가에서는 True 로 두어 판정이 끝난 뒤 응답한다

    def sync_admin_account(self) -> None:
        """설정의 관리자 아이디·비밀번호에 계정을 맞춘다(서버가 뜰 때 부른다).

        비밀번호가 설정에 있으면 계정을 만들거나 비밀번호를 그 값으로 맞추고, 값이 바뀌었으면 전에 내준 세션을 끊는다.
        비밀번호가 없으면 그 계정을 꺼 둔다.
        """
        username = accounts.normalize_username(self.settings.admin_username)
        secret = self.settings.admin_password
        existing = self.repo.account_by_username(username, with_hash=True)
        if secret is None:
            if existing is not None and not existing["disabled"]:
                self.repo.update_account(existing["id"], disabled=1)
                self.repo.delete_sessions_for(existing["id"])
            return
        password = secret.get_secret_value()
        if existing is None:
            self.repo.create_account(
                account_id=accounts.new_account_id(),
                username=username,
                password_hash=accounts.hash_password(password),
                role="admin",
                display_name="관리자",
            )
            return
        if existing["role"] != "admin" or not accounts.verify_password(password, existing["password_hash"]):
            self.repo.update_account(existing["id"], password_hash=accounts.hash_password(password), role="admin", disabled=0)
            self.repo.delete_sessions_for(existing["id"])
        elif existing["disabled"]:
            self.repo.update_account(existing["id"], disabled=0)

    def audit(
        self, *, actor_id: str | None, actor: str, role: str, action: str, target: str | None = None, data: dict[str, Any] | None = None
    ) -> None:
        """누가 무엇을 했는지 감사 기록에 남긴다(로그인, 계정 변경, 인계 처리, 검토 표시, 장애 재현 설정)."""
        self.repo.add_audit(actor_id=actor_id, actor=actor, role=role, action=action, target=target, data=data)

    def _enable_dense(self) -> None:
        """임베딩 랭커를 켠다. 키나 청크 벡터가 없으면 켜지 않고 BM25 + 문자 n-gram 으로 뜬다."""
        api_key = os.environ.get("OPENAI_API_KEY")
        index = load_dense_index(self.settings.data_dir / "embeddings" / "kb.json", self.kb.chunks, self.kb.questions)
        if not api_key or index is None or index.covered == 0:
            log_event("retrieval.dense_unavailable", has_key=bool(api_key), has_index=index is not None)
            return
        embedder = OpenAIQueryEmbedder(api_key, model=index.model, dimensions=index.dimensions, timeout_s=self.settings.embedding_timeout_s)
        self.use_dense(index, embedder)

    def use_dense(self, index: DenseIndex, embedder: OpenAIQueryEmbedder) -> None:
        self.embedder = embedder
        self.kb.attach_dense(index, embedder)
        self.kb.default_mode = "hybrid_dense"

    def retrieval_info(self) -> dict[str, Any]:
        info: dict[str, Any] = {"mode": self.kb.default_mode}
        if self.embedder is not None:
            info["embedding"] = {
                "model": self.embedder.model,
                "dimensions": self.embedder.dimensions,
                "calls": self.embedder.calls,
                "failures": self.embedder.failures,
            }
        return info

    async def aclose(self) -> None:
        self._closing = True  # 기다리는 긴 폴링 요청이 바로 답하고 끝나게 한다
        self._wake_pollers(None)
        if self.embedder is not None:
            await self.embedder.aclose()
        for task in list(self._background):
            with contextlib.suppress(Exception):
                await task
        for export in list(self._export_tasks):
            with contextlib.suppress(Exception):
                await export
        await self._http_out.aclose()
        await self._http.aclose()
        self.db.close()

    # ---- 상태 ----------------------------------------------------------------

    @property
    def engine(self) -> str:
        """live(실제 모델) | rule-engine(LLM 아님) | off | scripted(테스트 대역)"""
        if self.llm is None:
            return "off"
        return {"anthropic": "live"}.get(self.llm.engine, self.llm.engine)

    def store_info(self) -> dict[str, Any]:
        """어떤 데이터베이스를 쓰는지(주소는 내보내지 않는다)."""
        return {
            "kind": self.db.dialect,
            # SQLite 는 컨테이너 안의 파일이라 공개 데모에서는 재배포할 때 지워진다.
            "survives_redeploy": self.db.dialect == "postgres",
            "schema_version": schema_version(self.db),
            "retention_days": self.settings.retention_days or None,
        }

    def prune_old(self) -> dict[str, int]:
        """보관 기간이 지난 대화와 지난 시간대의 요청 수를 지운다.

        서버가 뜰 때 한 번, 그 뒤로는 새 대화가 만들어질 때 여섯 시간에 한 번꼴로 부른다. 서버가 오래 떠 있어도
        화면에 적은 보관 기간을 넘겨 남지 않게 하려는 것이다.
        """
        self._pruned_at = time.monotonic()
        now = datetime.now(tz=UTC)
        days = self.settings.retention_days
        before = (now - timedelta(days=days)).isoformat(timespec="milliseconds") if days > 0 else ""
        pruned = self.repo.prune(
            # 0 이면 대화는 지우지 않는다(가장 이른 시각보다 앞선 것은 없다).
            conversations_before=before,
            rate_before_hour=(now - timedelta(hours=48)).strftime("%Y-%m-%dT%H"),
        )
        pruned.update(self.repo.prune_accounts(before=before))
        if self.settings.audit_retention_days > 0:
            audit_before = (now - timedelta(days=self.settings.audit_retention_days)).isoformat(timespec="milliseconds")
            pruned["audit_entries"] = self.repo.prune_audit(before=audit_before)
        pruned["sandboxes"] = self.commerce_store.prune(before)
        return pruned

    def engine_info(self) -> dict[str, Any]:
        spend = self.repo.spend_today()
        engine = self.engine
        labels = {
            "live": f"실제 모델 호출 ({self.settings.agent_model})",
            "rule-engine": "규칙 엔진 (LLM 아님, 개발·테스트용)",
            "scripted": "테스트 대역 (LLM 아님)",
            "off": "모델 호출 꺼짐 — 저장된 상담 기록만 볼 수 있습니다",
        }
        return {
            "engine": engine,
            "label": labels.get(engine, engine),
            "agent_model": self.settings.agent_model if engine == "live" else None,
            "judge_model": self.settings.judge_model if engine == "live" else None,
            "budget": {
                "daily_usd_cap": self.settings.daily_usd_cap,
                "spent_usd_today": round(spend["usd"], 4),
                "llm_calls_today": spend["calls"],
                "exhausted": spend["usd"] >= self.settings.daily_usd_cap,
            },
        }

    def _graph(self) -> tuple[AgentGraph, TurnConfig]:
        assert self.llm is not None
        prompt = self.prompts.get("agent", self.settings.agent_prompt)
        grounding_prompt = self.prompts.get("grounding", self.settings.grounding_prompt)
        key = (prompt.id, self.settings.agent_model, grounding_prompt.id)
        config = TurnConfig(
            model=self.settings.agent_model,
            prompt=prompt,
            effort=self.settings.agent_effort,
            max_tokens=self.settings.agent_max_tokens,
            retrieval_k=self.settings.retrieval_k,
            max_tool_rounds=self.settings.max_tool_rounds,
            grounding_mode=self.settings.grounding_mode,
            max_revisions=self.settings.max_revisions,
            prefetch_orders=self.settings.prefetch_orders,
            history_window=self.settings.history_window,
        )
        if key not in self._graphs:
            checker = GroundingChecker(
                self.llm,
                grounding_prompt,
                self.settings.judge_model,
                effort=self.settings.judge_effort,
                max_tokens=self.settings.judge_max_tokens,
                block_arrival_offers=True,
                block_false_promises=True,
            )
            self._graphs[key] = build_agent_graph(self.llm, self.executor, checker, config)
        return self._graphs[key], config

    def grounding_checker(self) -> GroundingChecker:
        return GroundingChecker(
            self.llm,
            self.prompts.get("grounding", self.settings.grounding_prompt),
            self.settings.judge_model,
            effort=self.settings.judge_effort,
            max_tokens=self.settings.judge_max_tokens,
        )

    def resolution_checker(self) -> ResolutionChecker:
        return ResolutionChecker(
            self.llm,
            self.prompts.get("resolution", self.settings.resolution_prompt),
            self.settings.judge_model,
            effort=self.settings.judge_effort,
        )

    # ---- 대화 ----------------------------------------------------------------

    def customers(self) -> list[dict[str, Any]]:
        return self.commerce_store.customers

    def create_conversation(
        self,
        customer_id: str,
        *,
        channel: str = "web",
        sandbox_id: str = "demo",
        meta: dict[str, Any] | None = None,
        owner_key: str | None = None,
    ) -> dict[str, Any]:
        customer = next((c for c in self.customers() if c["customer_id"] == customer_id), None)
        if customer is None:
            raise ServiceError(404, "customer_not_found", "예시 고객을 찾을 수 없습니다.")
        if self.engine == "off":
            raise ServiceError(503, "llm_unavailable", "이 서버에는 모델 호출이 꺼져 있습니다. 저장된 상담 기록을 확인해 주세요.")
        if time.monotonic() - self._pruned_at > PRUNE_EVERY_S:
            self.prune_old()
        conv = self.repo.create_conversation(
            customer_id=customer_id,
            customer_name=customer["name"],
            channel=channel,
            sandbox_id=sandbox_id,
            source=self.engine,
            meta=meta,
            owner_key=owner_key,
        )
        self.repo.add_event("conversation.created", conv["id"], {"channel": channel, "source": self.engine})
        return self.conversation_view(conv["id"])

    def _require(self, conversation_id: str) -> dict[str, Any]:
        conv = self.repo.get_conversation(conversation_id)
        if conv is None:
            raise ServiceError(404, "conversation_not_found", "대화를 찾을 수 없습니다.")
        return conv

    @contextlib.asynccontextmanager
    async def _turn(self, conversation_id: str) -> AsyncIterator[None]:
        """한 대화의 턴을 한 번에 하나만 돌린다(서버가 여러 대여도 저장소의 잠금 줄 하나를 본다).

        같은 대화에 메시지가 겹쳐 오면 뒤에 온 것은 앞선 턴이 끝나기를 기다렸다가 그 결과(대화 기록, 근거 묶음,
        확인 코드)를 읽고 시작한다. `turn_wait_seconds` 를 넘겨 기다리면 409 로 답한다.
        """
        holder = secrets.token_hex(8)
        deadline = time.monotonic() + self.settings.turn_wait_seconds
        while True:
            expires_at = (datetime.now(tz=UTC) + timedelta(seconds=self.settings.turn_lock_seconds)).isoformat(timespec="milliseconds")
            if self.repo.acquire_turn(conversation_id, holder, expires_at=expires_at):
                break
            if time.monotonic() >= deadline:
                raise ServiceError(409, "turn_in_progress", "앞선 메시지에 답하는 중입니다. 답이 온 뒤에 다시 보내 주세요.")
            await asyncio.sleep(0.1)
        try:
            yield
        finally:
            self.repo.release_turn(conversation_id, holder)

    async def handle_customer_message(
        self,
        conversation_id: str,
        text: str,
        *,
        on_progress: ProgressFn | None = None,
        client_key: str | None = None,
        inject_draft: str | None = None,
    ) -> dict[str, Any]:
        self._require(conversation_id)
        async with self._turn(conversation_id):
            return await self._handle_customer_message(
                conversation_id, text, on_progress=on_progress, client_key=client_key, inject_draft=inject_draft
            )

    async def _handle_customer_message(
        self,
        conversation_id: str,
        text: str,
        *,
        on_progress: ProgressFn | None,
        client_key: str | None,
        inject_draft: str | None,
    ) -> dict[str, Any]:
        conv = self._require(conversation_id)
        text = text.strip()
        if not text:
            raise ServiceError(422, "empty_message", "메시지가 비어 있습니다.")
        if len(text) > self.settings.max_message_chars:
            raise ServiceError(422, "message_too_long", f"메시지는 {self.settings.max_message_chars}자까지 보낼 수 있습니다.")
        if conv["source"] == "recorded":
            raise ServiceError(409, "recorded_conversation", "저장된 상담 기록에는 메시지를 보낼 수 없습니다.")
        if conv["status"] == "closed":
            raise ServiceError(409, "conversation_closed", "종료된 대화입니다. 새 대화를 시작해 주세요.")

        if conv["status"] == "handed_off":
            message = self.repo.add_message(conversation_id, "customer", text)
            self.repo.add_event("message.customer_while_handed_off", conversation_id, {"seq": message["seq"]})
            return {"standby": True, "notice": STANDBY_NOTICE, "conversation": self.conversation_view(conversation_id)}

        if self.llm is None:
            raise ServiceError(503, "llm_unavailable", "이 서버에는 모델 호출이 꺼져 있습니다. 저장된 상담 기록을 확인해 주세요.")
        if conv["turn_count"] >= self.settings.max_customer_turns:
            raise ServiceError(409, "conversation_too_long", "대화가 길어졌습니다. 새 대화를 시작해 주세요.")
        if self.engine == "live":
            if self.repo.spend_today()["usd"] >= self.settings.daily_usd_cap:
                raise ServiceError(429, "budget_exhausted", "오늘의 데모 모델 호출 한도를 다 썼습니다. 저장된 상담 기록을 확인해 주세요.")
            if client_key and self.repo.hit_rate(client_key) > self.settings.rate_limit_per_hour:
                raise ServiceError(429, "rate_limited", "요청이 많습니다. 잠시 뒤에 다시 시도해 주세요.")

        history = [
            HistoryItem(role=m["role"], text=m["text"])
            for m in self.repo.messages(conversation_id)
            if m["role"] in ("customer", "ai", "agent")
        ]
        self.repo.add_message(conversation_id, "customer", text)
        if conv["turn_count"] == 0:
            self._note_return(conv)
        sandbox = self.commerce_store.sandbox(conv["sandbox_id"])
        pool = EvidencePool.load(conv["evidence"])
        pending = {code: PendingAction(**data) for code, data in (conv["pending"] or {}).items()}
        turn_seq = conv["turn_count"] + 1
        turn = TurnInput(
            conversation_id=conversation_id,
            turn_seq=turn_seq,
            customer_id=conv["customer_id"],
            customer_name=conv["customer_name"],
            sandbox_id=conv["sandbox_id"],
            now=sandbox.now(),
            history=history,
            customer_text=text,
            pool=pool,
            pending=pending,
            inject_draft=inject_draft,
        )
        graph, config = self._graph()
        started_at = utcnow()
        started = time.perf_counter()
        if self.settings.agent_runner == "langgraph":
            from batondesk.agent.lg import run_turn_langgraph  # langgraph 는 고를 때만 불러온다

            result = await run_turn_langgraph(graph, turn, on_progress)
        else:
            result = await run_turn(graph, turn, on_progress)
        latency_ms = round((time.perf_counter() - started) * 1000, 1)

        record = self._turn_record(result, config, started_at, latency_ms)
        citations = [e.model_dump() for cid in result.output.citations if (e := pool.get(cid)) is not None]
        payload = {
            "turn_seq": turn_seq,
            "action": result.output.action,
            "citations": citations,
            "handoff_reason": result.output.handoff_reason if result.output.action == "handoff" else None,
            "engine": result.engine,
            "grounding": result.grounding.verdict if result.grounding else None,
        }
        ai_message = self.repo.add_message(conversation_id, "ai", result.output.message, payload)
        self.repo.add_turn(conversation_id, turn_seq, record)
        self.repo.update_conversation(
            conversation_id,
            evidence=pool.dump(),
            pending={code: p.as_dict() for code, p in pending.items()},
            turn_count=turn_seq,
        )
        self._emit_turn_events(conversation_id, turn_seq, result, record)
        self._export_trace(record, result.steps)

        handoff = None
        if result.output.action == "handoff":
            handoff = self._open_handoff(
                conversation_id,
                turn_seq,
                reason=result.output.handoff_reason,
                source=result.handoff_source or "model",
                summary=result.output.handoff_summary,
                result=result,
                pool=pool,
            )
        await self._schedule_resolution(conversation_id)
        return {
            "standby": False,
            "message": ai_message,
            "handoff": handoff,
            "turn": self._turn_summary(record),
            "conversation": self.conversation_view(conversation_id),
        }

    # ---- 턴 기록 ---------------------------------------------------------------

    def _turn_record(self, result: TurnResult, config: TurnConfig, started_at: str, latency_ms: float) -> dict[str, Any]:
        llm_steps = [s for s in result.steps if s["type"] == "llm"]
        tool_steps = [s for s in result.steps if s["type"] == "tool"]
        costs = [s["cost_usd"] for s in llm_steps if s.get("cost_usd") is not None]
        stage: dict[str, float] = {"retrieval": 0.0, "llm_agent": 0.0, "llm_checks": 0.0, "tools": 0.0}
        for s in result.steps:
            if s["type"] == "retrieval":
                stage["retrieval"] += s.get("latency_ms", 0.0)
            elif s["type"] == "llm":
                stage["llm_agent" if s["purpose"] == "agent" else "llm_checks"] += s["latency_ms"]
            elif s["type"] == "tool" and s["name"] != "search_knowledge":
                stage["tools"] += s["latency_ms"]
        served = next((s["model"] for s in llm_steps if s["purpose"] == "agent"), None)
        return {
            "started_at": started_at,
            "latency_ms": latency_ms,
            "outcome": result.outcome,
            "handoff_reason": result.output.handoff_reason if result.output.action == "handoff" else None,
            "handoff_source": result.handoff_source,
            "grounding_verdict": result.grounding.verdict if result.grounding else None,
            "revisions": result.revisions,
            "blocked_count": len(result.blocked),
            "engine": result.engine,
            "model": served or config.model,
            "prompt_id": config.prompt.id,
            "prompt_sha": config.prompt.sha256[:12],
            "llm_calls": len(llm_steps),
            "input_tokens": sum(s["usage"]["input_tokens"] for s in llm_steps),
            "output_tokens": sum(s["usage"]["output_tokens"] for s in llm_steps),
            "cache_read_tokens": sum(s["usage"]["cache_read_input_tokens"] for s in llm_steps),
            "cost_usd": round(sum(costs), 6) if costs else None,
            "tool_calls": len(tool_steps),
            "tool_errors": sum(1 for s in tool_steps if s["status"] in ("timeout", "unavailable")),
            "error": result.error,
            "kb_issue": result.output.kb_issue or None,
            "detail": {
                "steps": result.steps,
                "blocked": result.blocked,
                "grounding": result.grounding.model_dump() if result.grounding else None,
                "stage_latency_ms": {k: round(v, 1) for k, v in stage.items()},
                "fresh_evidence_ids": result.fresh_evidence_ids,
                "cited": result.output.citations,
                "runner": self.settings.agent_runner,
            },
        }

    @staticmethod
    def _turn_summary(record: dict[str, Any]) -> dict[str, Any]:
        keys = ("latency_ms", "outcome", "grounding_verdict", "revisions", "blocked_count", "engine", "model",
                "prompt_id", "llm_calls", "tool_calls", "tool_errors", "cost_usd", "error")  # fmt: skip
        return {k: record.get(k) for k in keys} | {"stage_latency_ms": record["detail"]["stage_latency_ms"]}

    def _emit_turn_events(self, conversation_id: str, turn_seq: int, result: TurnResult, record: dict[str, Any]) -> None:
        base = {"turn_seq": turn_seq, "engine": result.engine, "model": record["model"], "prompt": record["prompt_id"]}
        for step in result.steps:
            if step["type"] == "llm":
                data = {**base, **{k: step[k] for k in ("purpose", "latency_ms", "attempts", "usage", "cost_usd", "stop_reason")}}
                self._event("llm.call", conversation_id, data)
            elif step["type"] == "tool":
                data = {**base, **{k: step[k] for k in ("name", "status", "latency_ms", "attempts")}}
                self._event("tool.call", conversation_id, data)
            elif step["type"] == "retrieval":
                data = {**base, "query": step["query"], "hits": [h["chunk_id"] for h in step["hits"]], "latency_ms": step["latency_ms"]}
                self._event("kb.search", conversation_id, data)
            elif step["type"] in ("llm_error", "check_error"):
                self._event("error", conversation_id, {**base, **step})
        if result.blocked:
            self._event("grounding.blocked", conversation_id, {**base, "blocked": result.blocked})
        if result.output.kb_issue:
            self._event("kb.issue", conversation_id, {**base, "note": result.output.kb_issue, "cited": result.output.citations})
        self._event(
            "turn.completed",
            conversation_id,
            {**base, "outcome": record["outcome"], "latency_ms": record["latency_ms"], "grounding": record["grounding_verdict"],
             "llm_calls": record["llm_calls"], "tool_calls": record["tool_calls"], "tool_errors": record["tool_errors"],
             "cost_usd": record["cost_usd"], "error": record["error"]},
        )  # fmt: skip

    def _export_trace(self, record: dict[str, Any], steps: list[dict[str, Any]]) -> None:
        """OTLP 엔드포인트가 설정돼 있으면 이 턴의 트레이스를 뒤에서 보낸다. 글(고객·AI 메시지)은 싣지 않는다."""
        endpoint = self.settings.otlp_endpoint
        if not endpoint:
            return
        headers = otlp.parse_headers(self.settings.otlp_headers.get_secret_value() if self.settings.otlp_headers else None)
        body = otlp.build_trace(record, steps, version=self.settings.git_sha)
        task = asyncio.create_task(otlp.export_trace(self._http_out, endpoint, body, headers))
        self._export_tasks.add(task)
        task.add_done_callback(self._export_tasks.discard)

    def _event(self, type_: str, conversation_id: str | None, data: dict[str, Any]) -> None:
        self.repo.add_event(type_, conversation_id, data)
        log_event(type_, conversation_id=conversation_id, **data)

    # ---- 인계 -----------------------------------------------------------------

    def _open_handoff(
        self,
        conversation_id: str,
        turn_seq: int,
        *,
        reason: str,
        source: str,
        summary: str,
        result: TurnResult | None,
        pool: EvidencePool,
    ) -> dict[str, Any]:
        messages = self.repo.messages(conversation_id)
        last_customer = next((m["text"] for m in reversed(messages) if m["role"] == "customer"), "")
        tool_steps = [s for s in (result.steps if result else []) if s["type"] == "tool"]
        snapshot = {
            "customer_question": last_customer,
            "reason_label": HANDOFF_REASON_LABEL.get(reason, reason),
            "evidence": pool.dump(),
            "cited": result.output.citations if result else [],
            "tool_calls": [{k: s.get(k) for k in ("name", "args", "status", "latency_ms", "attempts")} for s in tool_steps],
            "blocked_drafts": result.blocked if result else [],
            "grounding_problems": result.grounding.problems if result and result.grounding else [],
            "message_seq_at_handoff": messages[-1]["seq"] if messages else 0,
        }
        handoff = self.repo.create_handoff(
            conversation_id=conversation_id, turn_seq=turn_seq, reason=reason, source=source, summary=summary, snapshot=snapshot
        )
        self.repo.update_conversation(conversation_id, status="handed_off")
        self.repo.add_message(
            conversation_id,
            "system",
            "상담원에게 대화를 넘겼습니다. 대화 내용과 확인한 근거가 함께 전달되었습니다.",
            {"kind": "handoff_opened", "handoff_id": handoff["id"], "reason": reason, "reason_label": snapshot["reason_label"]},
        )
        self._event(
            "handoff.created", conversation_id, {"handoff_id": handoff["id"], "reason": reason, "source": source, "turn_seq": turn_seq}
        )
        return handoff

    async def request_handoff(self, conversation_id: str) -> dict[str, Any]:
        """고객이 직접 상담원 연결 버튼을 누른 경우."""
        conv = self._require(conversation_id)
        if conv["source"] == "recorded":
            raise ServiceError(409, "recorded_conversation", "저장된 상담 기록입니다.")
        if conv["status"] == "handed_off":
            return {"handoff": self.repo.open_handoff_for(conversation_id), "conversation": self.conversation_view(conversation_id)}
        if conv["status"] == "closed":
            raise ServiceError(409, "conversation_closed", "종료된 대화입니다.")
        messages = self.repo.messages(conversation_id)
        recent = [f"{ROLE_LABEL[m['role']]}: {m['text']}" for m in messages if m["role"] in ROLE_LABEL][-4:]
        summary = "고객이 상담원 연결 버튼을 눌렀습니다(AI 요약 없음).\n최근 대화:\n" + "\n".join(recent or ["(대화 없음)"])
        self.repo.add_message(conversation_id, "customer", "상담원과 이야기하고 싶어요.", {"kind": "handoff_button"})
        handoff = self._open_handoff(
            conversation_id, conv["turn_count"], reason="customer_request", source="customer", summary=summary,
            result=None, pool=EvidencePool.load(conv["evidence"]),
        )  # fmt: skip
        await self._schedule_resolution(conversation_id)
        return {"handoff": handoff, "conversation": self.conversation_view(conversation_id)}

    def _require_handoff(self, handoff_id: str) -> dict[str, Any]:
        handoff = self.repo.get_handoff(handoff_id)
        if handoff is None:
            raise ServiceError(404, "handoff_not_found", "인계 건을 찾을 수 없습니다.")
        conv = self._require(handoff["conversation_id"])
        if conv["source"] == "recorded":
            raise ServiceError(409, "recorded_conversation", "저장된 상담 기록은 바꿀 수 없습니다.")
        return handoff

    def claim_handoff(self, handoff_id: str, agent_name: str) -> dict[str, Any]:
        handoff = self._require_handoff(handoff_id)
        if handoff["status"] == "resolved":
            raise ServiceError(409, "handoff_resolved", "이미 종료된 인계 건입니다.")
        if handoff["status"] == "waiting" and self.repo.claim_handoff(handoff_id, agent_name):
            self.repo.add_message(
                handoff["conversation_id"], "system", f"상담원 {agent_name} 님이 대화를 확인하고 있습니다.",
                {"kind": "handoff_assigned", "handoff_id": handoff_id},
            )  # fmt: skip
            self._event("handoff.assigned", handoff["conversation_id"], {"handoff_id": handoff_id, "agent": agent_name})
        return self.handoff_view(handoff_id)

    def agent_reply(self, handoff_id: str, agent_name: str, text: str) -> dict[str, Any]:
        text = text.strip()
        if not text:
            raise ServiceError(422, "empty_message", "메시지가 비어 있습니다.")
        handoff = self._require_handoff(handoff_id)
        if handoff["status"] == "resolved":
            raise ServiceError(409, "handoff_resolved", "이미 종료된 인계 건입니다.")
        if handoff["status"] == "waiting":
            self.claim_handoff(handoff_id, agent_name)
        self.repo.add_message(handoff["conversation_id"], "agent", text, {"agent": agent_name, "handoff_id": handoff_id})
        self._event("handoff.agent_reply", handoff["conversation_id"], {"handoff_id": handoff_id, "agent": agent_name})
        return self.handoff_view(handoff_id)

    def resolve_handoff(self, handoff_id: str, agent_name: str, note: str, return_to_ai: bool) -> dict[str, Any]:
        handoff = self._require_handoff(handoff_id)
        if handoff["status"] == "resolved":
            return self.handoff_view(handoff_id)
        self.repo.update_handoff(
            handoff_id, status="resolved", resolved_at=utcnow(), resolution_note=note.strip(),
            assigned_to=handoff["assigned_to"] or agent_name,
        )  # fmt: skip
        conversation_id = handoff["conversation_id"]
        if return_to_ai:
            self.repo.update_conversation(conversation_id, status="open")
            notice = "상담원 응대가 끝났습니다. 이어지는 문의는 다시 AI가 답합니다."
        else:
            self.repo.update_conversation(conversation_id, status="closed")
            notice = "상담원이 상담을 종료했습니다. 이용해 주셔서 감사합니다."
        self.repo.add_message(
            conversation_id, "system", notice, {"kind": "handoff_resolved", "handoff_id": handoff_id, "return_to_ai": return_to_ai}
        )
        self._event("handoff.resolved", conversation_id, {"handoff_id": handoff_id, "agent": agent_name, "return_to_ai": return_to_ai})
        return self.handoff_view(handoff_id)

    # ---- 해결 여부 --------------------------------------------------------------

    async def feedback(self, conversation_id: str, resolved: bool) -> dict[str, Any]:
        conv = self._require(conversation_id)
        if conv["source"] == "recorded":
            raise ServiceError(409, "recorded_conversation", "저장된 상담 기록입니다.")
        value = "resolved" if resolved else "not_resolved"
        self.repo.update_conversation(conversation_id, feedback=value)
        self._event("feedback", conversation_id, {"value": value})
        await self.update_resolution(conversation_id)
        return self.conversation_view(conversation_id)

    async def _schedule_resolution(self, conversation_id: str) -> None:
        if not self.settings.resolution_check:
            return
        if self.resolution_inline:
            await self.update_resolution(conversation_id)
            return
        task = asyncio.create_task(self.update_resolution(conversation_id))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def transcript(self, conversation_id: str) -> list[dict[str, str]]:
        return [{"role": ROLE_LABEL[m["role"]], "text": m["text"]} for m in self.repo.messages(conversation_id) if m["role"] in ROLE_LABEL]

    async def update_resolution(self, conversation_id: str) -> ResolutionResult:
        conv = self._require(conversation_id)
        handed_off = self.repo.latest_handoff_for(conversation_id) is not None
        source = "judge"
        if handed_off:
            result, _ = await self.resolution_checker().check([], handed_off=True)
            source = "rule"
        elif conv["feedback"] == "resolved":
            result = ResolutionResult(status="resolved_confirmed", customer_signal="positive", reason="고객이 '해결됐어요'를 눌렀습니다.")
            source = "customer_feedback"
        elif conv["feedback"] == "not_resolved":
            result = ResolutionResult(status="unresolved", customer_signal="negative", reason="고객이 '아직이에요'를 눌렀습니다.")
            source = "customer_feedback"
        else:
            try:
                result, steps = await self.resolution_checker().check(self.transcript(conversation_id))
            except LLMError as exc:  # 방어: check() 가 잡지 못한 경우
                result, steps = ResolutionResult(status="unknown", reason=str(exc)[:200]), []
            for step in steps:
                if step["type"] == "llm":
                    self._event(
                        "llm.call",
                        conversation_id,
                        {k: step[k] for k in ("purpose", "latency_ms", "attempts", "usage", "cost_usd", "model")},
                    )
        previous = conv["resolution"] or {}
        stored = {
            **result.model_dump(),
            "source": source,
            "updated_at": utcnow(),
            "signals": {"action_executed": self._action_executed(conversation_id)},
        }
        if previous.get("followup"):
            stored["followup"] = previous["followup"]  # 다시 판정해도 사후 신호는 남긴다
        self.repo.update_conversation(conversation_id, resolution=stored)
        return result

    def _action_executed(self, conversation_id: str) -> bool:
        """이 대화에서 쓰기 동작(취소·반품 접수 등)이 실제로 실행되었는가 — 판정과 따로 적는 사실."""
        return any(
            step.get("type") == "tool" and step.get("name") == "execute_confirmed_action" and step.get("status") == "ok"
            for t in self.repo.turns(conversation_id)
            for step in (t["detail"] or {}).get("steps") or []
        )

    def _note_return(self, conv: dict[str, Any]) -> None:
        """같은 방문자가 같은 고객으로 24시간 안에 새 대화를 열어 묻기 시작하면, 앞 대화의 해결 판정에 그 사실을 붙인다.

        "해결"로 판정한 대화 뒤에 고객이 다시 왔다면 실제로는 풀리지 않았을 수 있다. 판정 값은 바꾸지 않고 신호만 남긴다.
        방문자를 알 수 없는 대화(owner_key 없음: 웹훅·Sendbird)는 보지 않는다."""
        if not conv.get("owner_key"):
            return
        now = datetime.now(tz=UTC)
        since = (now - timedelta(hours=RETURN_WINDOW_HOURS)).isoformat(timespec="milliseconds")
        prev = self.repo.previous_conversation(
            customer_id=conv["customer_id"], owner_key=conv["owner_key"], exclude_id=conv["id"], since=since
        )
        resolution = (prev or {}).get("resolution") or {}
        if prev is None or resolution.get("status") not in RESOLVED or resolution.get("followup"):
            return
        followup = {"returned_within_24h": True, "next_conversation": conv["id"], "at": utcnow()}
        self.repo.update_conversation(prev["id"], resolution={**resolution, "followup": followup})
        self._event("resolution.customer_returned", prev["id"], {"next_conversation": conv["id"], "status": resolution["status"]})

    # ---- 조회용 모습 -------------------------------------------------------------

    def conversation_view(self, conversation_id: str, *, after_seq: int = 0, with_trace: bool = False) -> dict[str, Any]:
        conv = self._require(conversation_id)
        handoff = self.repo.latest_handoff_for(conversation_id)
        view: dict[str, Any] = {
            "id": conv["id"],
            "customer_id": conv["customer_id"],
            "customer_name": conv["customer_name"],
            "channel": conv["channel"],
            "status": conv["status"],
            "source": conv["source"],
            "created_at": conv["created_at"],
            "updated_at": conv["updated_at"],
            "turn_count": conv["turn_count"],
            "feedback": conv["feedback"],
            "resolution": conv["resolution"],
            "handoff": _handoff_brief(handoff),
            "messages": self.repo.messages(conversation_id, after_seq=after_seq),
            "meta": conv["meta"],
        }
        if with_trace:
            view["turns"] = self.repo.turns(conversation_id)
            view["evidence"] = conv["evidence"]
        return view

    def _wake_pollers(self, conversation_id: str | None) -> None:
        """`conversation_id` 를 기다리는 요청을 깨운다. None 이면 모두 깨운다. 다른 스레드에서 불려도 된다."""
        loop = self._poll_loop
        if loop is None:
            return
        with self._pollers_lock:
            events = [e for key, group in self._pollers.items() if conversation_id in (None, key) for e in group]
        for event in events:
            with contextlib.suppress(RuntimeError):  # 이벤트 루프가 이미 닫힌 뒤
                loop.call_soon_threadsafe(event.set)

    async def conversation_view_waiting(
        self,
        conversation_id: str,
        *,
        after_seq: int = 0,
        with_trace: bool = False,
        wait: float = 0.0,
        is_disconnected: Callable[[], Awaitable[bool]] | None = None,
    ) -> dict[str, Any]:
        """`conversation_view` 와 같은 답을 주되, `after_seq` 뒤의 메시지가 아직 없으면 최대 `wait` 초(상한 25초) 기다린다.

        - 기다리는 동안 저장소 연결도 잠금도 쥐지 않는다. `long_poll_interval_seconds` 마다 저장소를 짧게 다시 읽고(다른
          서버가 쓴 메시지도 이 간격 안에 보인다), 이 서버가 쓴 메시지는 신호로 바로 깨어난다.
        - 기다리는 요청이 `long_poll_max_waiters` 에 이르면 기다리지 않고 지금 상태로 바로 답한다.
        - 시간이 다 되면 새 메시지 없이 지금 상태로 답한다(`wait` 없이 부른 것과 같은 모양).
        """
        wait = min(max(wait, 0.0), LONG_POLL_MAX_WAIT_S)
        if wait <= 0.0 or self._closing or self._poll_waiting >= self.settings.long_poll_max_waiters:
            return self.conversation_view(conversation_id, after_seq=after_seq, with_trace=with_trace)
        loop = asyncio.get_running_loop()
        self._poll_loop = loop
        event = asyncio.Event()
        with self._pollers_lock:
            self._pollers.setdefault(conversation_id, set()).add(event)
        self._poll_waiting += 1  # 이벤트 루프 안에서만 바뀌고, 위의 확인과 이 줄 사이에 await 가 없다
        try:
            deadline = loop.time() + wait
            while True:
                event.clear()  # 지운 뒤에 읽는다: 읽은 뒤에 온 신호는 남아 있어 곧바로 다시 읽는다
                if await asyncio.to_thread(self.repo.messages, conversation_id, after_seq):
                    break
                remaining = deadline - loop.time()
                if remaining <= 0 or self._closing or (is_disconnected is not None and await is_disconnected()):
                    break
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(event.wait(), timeout=min(self.settings.long_poll_interval_seconds, remaining))
        finally:
            self._poll_waiting -= 1
            with self._pollers_lock:
                group = self._pollers.get(conversation_id)
                if group is not None:
                    group.discard(event)
                    if not group:
                        del self._pollers[conversation_id]
        return self.conversation_view(conversation_id, after_seq=after_seq, with_trace=with_trace)

    def conversation_list(
        self, *, status: str | None = None, source: str | None = None, limit: int = 50, owner_key: str | None = None
    ) -> list[dict[str, Any]]:
        out = []
        for conv in self.repo.list_conversations(status=status, source=source, limit=limit, owner_key=owner_key):
            messages = self.repo.messages(conv["id"])
            first = next((m["text"] for m in messages if m["role"] == "customer"), "")
            out.append(
                {
                    "id": conv["id"],
                    "customer_name": conv["customer_name"],
                    "status": conv["status"],
                    "source": conv["source"],
                    "channel": conv["channel"],
                    "created_at": conv["created_at"],
                    "updated_at": conv["updated_at"],
                    "turn_count": conv["turn_count"],
                    "first_message": first[:80],
                    "resolution": (conv["resolution"] or {}).get("status"),
                    "handoff": _handoff_brief(self.repo.latest_handoff_for(conv["id"])),
                    "title": (conv["meta"] or {}).get("title"),
                }
            )
        return out

    def handoff_view(self, handoff_id: str) -> dict[str, Any]:
        handoff = self.repo.get_handoff(handoff_id)
        if handoff is None:
            raise ServiceError(404, "handoff_not_found", "인계 건을 찾을 수 없습니다.")
        conv = self._require(handoff["conversation_id"])
        return {
            **handoff,
            "reason_label": HANDOFF_REASON_LABEL.get(handoff["reason"], handoff["reason"]),
            "conversation": self.conversation_view(conv["id"], with_trace=True),
        }

    def handoff_list(self, status: str | None = None, owner_key: str | None = None) -> list[dict[str, Any]]:
        out = []
        for handoff in self.repo.list_handoffs(status, owner_key=owner_key):
            conv = self.repo.get_conversation(handoff["conversation_id"])
            if conv is None:
                continue
            out.append(
                {
                    "id": handoff["id"],
                    "conversation_id": handoff["conversation_id"],
                    "status": handoff["status"],
                    "reason": handoff["reason"],
                    "reason_label": HANDOFF_REASON_LABEL.get(handoff["reason"], handoff["reason"]),
                    "source": handoff["source"],
                    "created_at": handoff["created_at"],
                    "assigned_to": handoff["assigned_to"],
                    "customer_name": conv["customer_name"],
                    "customer_question": (handoff["snapshot"] or {}).get("customer_question", ""),
                    "conversation_source": conv["source"],
                }
            )
        return out

    # ---- 저장된 상담 기록 ----------------------------------------------------------

    def export_conversation(self, conversation_id: str) -> dict[str, Any]:
        conv = self._require(conversation_id)
        return {
            "conversation": conv,
            "messages": self.repo.messages(conversation_id),
            "turns": self.repo.turns(conversation_id),
            "handoffs": [h for h in self.repo.list_handoffs() if h["conversation_id"] == conversation_id],
        }

    def import_recording(self, data: dict[str, Any], *, recording_id: str, title: str, provenance: dict[str, Any]) -> str:
        """실제 실행에서 내보낸 대화를 '저장된 기록'으로 싣는다.

        같은 내용이 이미 있으면 건너뛴다. 기록 파일이 바뀌었으면 지우고 다시 싣는다 — 데이터베이스가
        재배포 뒤에도 남는 환경(Postgres)에서 옛 기록이 계속 보이지 않게 하려는 것이다.
        """
        conv = data["conversation"]
        cid = f"rec_{recording_id}"
        digest = hashlib.sha256(json.dumps([data, title, provenance], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
        existing = self.repo.get_conversation(cid)
        if existing is not None:
            if (existing["meta"] or {}).get("recording_sha") == digest:
                return cid
            self.repo.delete_conversation(cid)
        meta = {
            **(conv.get("meta") or {}),
            "title": title,
            "provenance": provenance,
            "recorded_source": conv["source"],
            "recording_sha": digest,
        }
        self.repo.create_conversation(
            customer_id=conv["customer_id"], customer_name=conv["customer_name"], channel=conv["channel"],
            sandbox_id="recorded", source="recorded", meta=meta, conversation_id=cid, created_at=conv["created_at"],
        )  # fmt: skip
        for m in data["messages"]:
            self.repo.add_message(cid, m["role"], m["text"], m["payload"], created_at=m["created_at"])
        for t in data["turns"]:
            record = {k: v for k, v in t.items() if k not in ("id", "conversation_id", "turn_seq")}
            self.repo.add_turn(cid, t["turn_seq"], record)
        for h in data["handoffs"]:
            created = self.repo.create_handoff(
                conversation_id=cid, turn_seq=h["turn_seq"], reason=h["reason"], source=h["source"], summary=h["summary"],
                snapshot=h["snapshot"] or {}, handoff_id=f"{h['id']}_{recording_id}", created_at=h["created_at"],
            )  # fmt: skip
            self.repo.update_handoff(
                created["id"], status=h["status"], assigned_to=h["assigned_to"], assigned_at=h["assigned_at"],
                resolved_at=h["resolved_at"], resolution_note=h["resolution_note"],
            )  # fmt: skip
        self.repo.update_conversation(
            cid, status=conv["status"], turn_count=conv["turn_count"], evidence=conv["evidence"],
            resolution=conv["resolution"], feedback=conv["feedback"],
        )  # fmt: skip
        self.db.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (conv["updated_at"], cid))
        return cid

    def load_recordings(self, directory: Path) -> int:
        count = 0
        for path in sorted(directory.glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            self.import_recording(data["export"], recording_id=path.stem, title=data["title"], provenance=data["provenance"])
            count += 1
        return count


def _handoff_brief(handoff: dict[str, Any] | None) -> dict[str, Any] | None:
    if handoff is None:
        return None
    return {
        "id": handoff["id"],
        "status": handoff["status"],
        "reason": handoff["reason"],
        "reason_label": HANDOFF_REASON_LABEL.get(handoff["reason"], handoff["reason"]),
        "source": handoff["source"],
        "summary": handoff["summary"],
        "created_at": handoff["created_at"],
        "assigned_to": handoff["assigned_to"],
        "resolved_at": handoff["resolved_at"],
    }
