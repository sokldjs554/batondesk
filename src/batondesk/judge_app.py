"""판정 마이크로 API만 따로 띄우는 앱 — 서버리스(Vercel Functions) 배포용.

본 앱(`batondesk.api.app`)과 같은 판정기·프롬프트·요청 형식을 쓴다. 다른 점은 싣지 않는 것들이다.
대화 DB(SQLite), 지식 검색(형태소 분석기), 예시 주문 시스템, 웹 화면이 없다. 그래서 요청마다 새 인스턴스가
떠도 필요한 상태가 없고, 배포 묶음이 작다(형태소 분석기 모델만 100MB가 넘는다).

    POST /v1/checks/grounding   근거 일치 판정(환각 탐지)
    POST /v1/checks/resolution  대화 해결 여부 판정
    GET  /healthz, /v1/release  상태와 배포된 커밋

비용 보호: 서버리스 인스턴스끼리는 메모리를 나누지 않는다. 그래서 하루 비용 상한과 시간당 요청 수는
인스턴스마다 따로 센다(본 앱은 DB 하나로 센다). 배포 전체의 상한은 이 배포에만 쓰는 API 키에
Anthropic 콘솔의 지출 한도를 걸어 둔다. `BATONDESK_JUDGE_API_TOKEN` 을 넣으면 모델을 부르는 요청은
`Authorization: Bearer <토큰>` 이 있어야 한다. 규칙 검사만 하는 요청(`use_llm=false`)은 모델을 부르지 않으므로 막지 않는다.
배포 방법: docs/deploy-vercel.md
"""

from __future__ import annotations

import hmac
import time
from collections import defaultdict, deque
from datetime import datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from batondesk.agent.evidence import Evidence
from batondesk.api.schemas import GroundingCheckRequest, ResolutionCheckRequest
from batondesk.checks.grounding import GroundingChecker
from batondesk.checks.resolution import ResolutionChecker
from batondesk.clock import KST
from batondesk.llm.base import LLMClient, LLMRequest, LLMResponse
from batondesk.prompts.registry import PromptRegistry
from batondesk.settings import Settings

REPOSITORY = "https://github.com/sokldjs554/batondesk"


class JudgeApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class MemoryGuard:
    """인스턴스 하나 안에서만 세는 하루 비용·시간당 요청 한도."""

    def __init__(self, daily_usd_cap: float, per_hour: int) -> None:
        self.daily_usd_cap = daily_usd_cap
        self.per_hour = per_hour
        self._spend: dict[str, float] = defaultdict(float)
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    @staticmethod
    def _today() -> str:
        return datetime.now(KST).date().isoformat()

    def add_spend(self, usd: float) -> None:
        self._spend[self._today()] += usd

    def spent_today(self) -> float:
        return self._spend.get(self._today(), 0.0)

    def check(self, key: str) -> None:
        if self.spent_today() >= self.daily_usd_cap:
            raise JudgeApiError(429, "budget_exhausted", "오늘의 판정 모델 호출 한도를 다 썼습니다.")
        now = time.monotonic()
        hits = self._hits[key]
        while hits and now - hits[0] > 3600:
            hits.popleft()
        if len(hits) >= self.per_hour:
            raise JudgeApiError(429, "rate_limited", "요청이 많습니다. 잠시 뒤에 다시 시도해 주세요.")
        hits.append(now)


class MeteredJudgeLLM:
    """모델 호출마다 추정 비용을 인스턴스의 장부에 더한다."""

    def __init__(self, inner: LLMClient, guard: MemoryGuard) -> None:
        self.inner = inner
        self.guard = guard
        self.engine = inner.engine

    async def complete(self, request: LLMRequest) -> LLMResponse:
        response = await self.inner.complete(request)
        if response.engine == "anthropic":
            self.guard.add_spend(response.cost_usd or 0.0)
        return response


def _make_llm(settings: Settings) -> LLMClient | None:
    mode = settings.effective_llm_mode
    if mode == "live":
        from batondesk.llm.anthropic_llm import AnthropicLLM

        return AnthropicLLM(
            timeout_s=settings.llm_timeout_s,
            max_attempts=settings.llm_max_attempts,
            thinking_off=settings.thinking_off_purposes,
        )
    if mode == "scripted":
        from batondesk.llm.scripted import RuleLLM

        return RuleLLM()
    return None


def _client_key(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def create_judge_app(settings: Settings | None = None, *, llm: LLMClient | None = None) -> FastAPI:
    settings = settings or Settings()
    guard = MemoryGuard(settings.daily_usd_cap, settings.rate_limit_per_hour)
    raw_llm = llm if llm is not None else _make_llm(settings)
    metered: LLMClient | None = MeteredJudgeLLM(raw_llm, guard) if raw_llm is not None else None
    engine = "off" if raw_llm is None else ("live" if raw_llm.engine == "anthropic" else raw_llm.engine)
    prompts = PromptRegistry(settings.prompts_dir)
    grounding_prompt = prompts.get("grounding", settings.grounding_prompt)
    resolution_prompt = prompts.get("resolution", settings.resolution_prompt)

    app = FastAPI(
        title="BatonDesk 판정 API",
        version="1.0",
        description="고객 상담 답변의 근거 일치(환각 탐지)와 대화 해결 여부를 판정하는 마이크로 API입니다. "
        f"전체 상담 앱과 평가 기록은 [저장소]({REPOSITORY})에 있습니다.",
    )

    @app.exception_handler(JudgeApiError)
    async def judge_error(_: Request, exc: JudgeApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": exc.message}})

    def admit(request: Request) -> None:
        """모델을 부르는 요청에만 거는 검사: 토큰(설정했을 때) → 하루 비용 → 시간당 요청 수."""
        if metered is None:
            return
        if settings.judge_api_token:
            given = request.headers.get("authorization", "")
            if not hmac.compare_digest(given.encode(), f"Bearer {settings.judge_api_token}".encode()):
                raise JudgeApiError(
                    401, "token_required", "모델 판정은 토큰이 있어야 부를 수 있습니다. use_llm=false 로 규칙 검사만 할 수 있습니다."
                )
        guard.check(_client_key(request))

    @app.get("/", summary="이 API 안내")
    async def index() -> dict[str, Any]:
        return {
            "name": "BatonDesk 판정 API",
            "endpoints": {
                "POST /v1/checks/grounding": "근거 일치 판정(환각 탐지)",
                "POST /v1/checks/resolution": "대화 해결 여부 판정",
            },
            "docs": "/docs",
            "engine": engine,
            "token_required_for_model": bool(settings.judge_api_token),
            "repository": REPOSITORY,
        }

    @app.get("/healthz", summary="상태")
    async def healthz() -> dict[str, Any]:
        return {"ok": True, "engine": engine}

    @app.get("/v1/release", summary="배포된 커밋과 프롬프트 버전")
    async def release() -> dict[str, Any]:
        return {
            "commit": settings.resolved_git_sha,
            "engine": engine,
            "judge_model": settings.judge_model,
            "prompts": {"grounding": grounding_prompt.id, "resolution": resolution_prompt.id},
        }

    @app.post(
        "/v1/checks/grounding",
        summary="근거 일치 판정(환각 탐지)",
        description="답변을 주장 단위로 나눠 근거가 뒷받침하는지 판정한다. "
        "모델을 쓸 수 없거나 `use_llm=false` 면 규칙 검사(금액·기간·날짜 대조)만 하고 `mode` 가 `rules_only` 로 온다.",
    )
    async def check_grounding(body: GroundingCheckRequest, request: Request) -> dict[str, Any]:
        if body.use_llm:
            admit(request)
        checker = GroundingChecker(
            metered, grounding_prompt, settings.judge_model, effort=settings.judge_effort, max_tokens=settings.judge_max_tokens
        )
        evidence = [Evidence(id=e.id, kind=e.kind, title=e.title, text=e.text, turn_seq=0) for e in body.evidence]
        conversation = [m.model_dump() for m in body.conversation]
        today = datetime.combine(body.today, datetime.min.time(), tzinfo=KST) if body.today else None
        result, _ = await checker.check(
            body.answer, evidence, conversation, use_llm=body.use_llm, today=today, customer_name=body.customer_name
        )
        return result.model_dump()

    @app.post(
        "/v1/checks/resolution",
        summary="대화 해결 여부 판정",
        description="대화 기록을 읽고 resolved_confirmed / resolved_assumed / unresolved / pending_customer / "
        "not_applicable / handed_off 중 하나로 판정한다.",
    )
    async def check_resolution(body: ResolutionCheckRequest, request: Request) -> dict[str, Any]:
        admit(request)
        checker = ResolutionChecker(metered, resolution_prompt, settings.judge_model, effort=settings.judge_effort)
        result, _ = await checker.check([m.model_dump() for m in body.messages], handed_off=body.handed_off)
        return {**result.model_dump(), "resolved": result.resolved, "counted_in_rate": result.counted}

    return app
