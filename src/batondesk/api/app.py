"""FastAPI 앱 조립."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response

from batondesk import __version__
from batondesk.api import auth
from batondesk.api.docsite import create_docs_router
from batondesk.api.routers import conversations, handoffs, knowledge, ops
from batondesk.llm.base import LLMClient
from batondesk.obs.logging import configure_logging, log_event
from batondesk.service import STORE_UNAVAILABLE, ServiceError, SupportService
from batondesk.settings import Settings, get_settings
from batondesk.store.db import Store, StoreUnavailable

DESCRIPTION = """
고객 상담 AI 에이전트 **BatonDesk** 의 API입니다.

- 주문·고객·정책은 가상의 예시 쇼핑몰 "바통마켓"의 **예시 데이터**입니다.
- `/example-commerce` 아래는 에이전트의 도구가 호출하는 **예시 주문 시스템**입니다(별도 문서: `/example-commerce/docs`).
- 이 화면은 API 를 직접 불러 보는 곳입니다. 구조·평가·설계를 적은 글은 `/docs` 에 있습니다.
- 대화를 시작하려면 로그인해야 합니다(`POST /v1/auth/trial` 로 체험 계정을 만들 수 있습니다). 저장된 예시 기록과 판정·검색 API 는 로그인 없이 씁니다.
"""


class WebFiles(StaticFiles):
    """화면 파일을 내려 준다. 스크립트·스타일은 매번 서버에 새 것이 있는지 묻게(ETag 로 바뀌지 않았으면 304),
    글꼴 조각은 바뀌지 않으므로 오래 캐시한다. 캐시 지시가 없으면 브라우저가 옛 스타일시트를 계속 쓸 수 있다."""

    async def get_response(self, path: str, scope):  # type: ignore[no-untyped-def]
        response: Response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            response.headers["Cache-Control"] = "public, max-age=604800" if path.startswith("fonts/") else "no-cache"
        return response


PAGES = {
    "/": "index.html",
    "/chat": "chat.html",
    "/cases": "cases.html",  # 저장된 기록에서 고른 사례 두 건: 근거 없는 문장을 막은 기록, 상담원에게 넘긴 기록
    "/desk": "desk.html",
    "/ops": "ops.html",
    "/embed-demo": "embed-demo.html",
    "/account": "account.html",  # 내 계정 보안: 이메일, 2단계 인증
    "/reset": "reset.html",  # 비밀번호 찾기: 메일 요청, 메일 링크(/reset#token=…)로 새 비밀번호
    "/review": "review.html",  # 사람 검수: 평가용 문항을 정답 없이 보여 주고 사람이 판정한다(결과는 브라우저에만 남는다)
}


def create_app(settings: Settings | None = None, *, llm: LLMClient | None = None, db: Store | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        service = SupportService(settings, llm=llm, db=db)
        recordings = settings.data_dir / "recordings"
        loaded = service.load_recordings(recordings) if settings.load_recordings and recordings.exists() else 0
        pruned = service.prune_old()
        app.state.service = service
        app.mount("/example-commerce", service.commerce_app)
        if settings.web_dir.exists():
            app.mount("/static", WebFiles(directory=settings.web_dir), name="static")
        log_event(
            "app.started", engine=service.engine, git_sha=settings.resolved_git_sha, recordings=loaded,
            store=service.db.dialect, pruned=pruned,
        )  # fmt: skip
        try:
            yield
        finally:
            await service.aclose()

    # /docs 는 문서 사이트가 쓴다. API 를 직접 불러 보는 화면(Swagger)은 /api-docs 로 옮겼다.
    app = FastAPI(
        title="BatonDesk API",
        version=__version__,
        description=DESCRIPTION,
        lifespan=lifespan,
        docs_url="/api-docs",
        swagger_ui_oauth2_redirect_url="/api-docs/oauth2-redirect",
    )

    @app.exception_handler(ServiceError)
    async def service_error(_: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(StoreUnavailable)
    async def store_unavailable(_: Request, exc: StoreUnavailable) -> JSONResponse:
        return JSONResponse(status_code=503, content={"error": {"code": STORE_UNAVAILABLE[0], "message": STORE_UNAVAILABLE[1]}})

    app.include_router(auth.router)
    app.include_router(auth.admin)
    app.include_router(conversations.router)
    app.include_router(handoffs.router)
    app.include_router(knowledge.router)
    app.include_router(ops.router)
    app.include_router(ops.demo)
    app.include_router(ops.channels)
    app.include_router(create_docs_router(settings))

    def page(filename: str):  # type: ignore[no-untyped-def]
        async def serve() -> FileResponse:
            return FileResponse(settings.web_dir / filename, headers={"Cache-Control": "no-cache"})

        return serve

    for route, filename in PAGES.items():
        app.add_api_route(route, page(filename), include_in_schema=False)

    return app


def app_factory() -> FastAPI:
    return create_app()
