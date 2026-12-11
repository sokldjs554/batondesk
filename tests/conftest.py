"""테스트 공용 준비물.

여기 테스트들은 실제 모델을 부르지 않는다. 정해 둔 응답을 돌려주는 대역(QueueLLM)으로
"파이프라인이 설계대로 이어지는가"만 본다. 답변 품질은 evals/ 의 실제 모델 평가가 본다.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from batondesk.api.app import create_app
from batondesk.clock import KST
from batondesk.commerce.app import create_commerce_app
from batondesk.commerce.store import CommerceStore
from batondesk.kb.retriever import KnowledgeBase
from batondesk.llm.scripted import QueueLLM
from batondesk.prompts.registry import PromptRegistry
from batondesk.service import SupportService
from batondesk.settings import REPO_ROOT, Settings
from batondesk.store.db import Database, Store
from batondesk.tools.client import CommerceClient
from batondesk.tools.executor import ToolExecutor

FIXED_NOW = datetime(2026, 11, 20, 10, 0, tzinfo=KST)
# 서비스가 쓰는 프롬프트 버전(prompts/manifest.yaml 의 active). 버전을 올려도 테스트를 고치지 않게 여기서 읽는다.
ACTIVE = PromptRegistry(REPO_ROOT / "prompts").active


@pytest.fixture(scope="session")
def kb() -> KnowledgeBase:
    return KnowledgeBase.from_dir(REPO_ROOT / "kb")


@pytest.fixture(scope="session")
def prompts() -> PromptRegistry:
    return PromptRegistry(REPO_ROOT / "prompts")


@pytest.fixture
def commerce_store() -> CommerceStore:
    store = CommerceStore(REPO_ROOT / "data" / "commerce" / "orders.json")
    store.reset("test", fixed_now=FIXED_NOW)
    return store


@pytest.fixture
async def commerce(commerce_store: CommerceStore) -> AsyncIterator[CommerceClient]:
    app = create_commerce_app(commerce_store)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://commerce") as http:
        yield CommerceClient(http, timeout_s=0.4, retries=1)


@pytest.fixture
def executor(kb: KnowledgeBase, commerce: CommerceClient) -> ToolExecutor:
    return ToolExecutor(kb, commerce)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    # 저장된 데모 기록(data/recordings)은 싣지 않는다. 테스트가 세는 대화 수가 기록 파일 수에 따라 달라지면 안 된다.
    # 가입 한도는 넉넉히 둔다(테스트마다 계정을 만든다). 한도 자체는 test_accounts.py 가 따로 본다.
    return Settings(  # type: ignore[call-arg]
        db_path=tmp_path / "test.sqlite3",
        llm_mode="scripted",
        tool_timeout_s=0.4,
        load_recordings=False,
        signups_per_hour=1000,
        _env_file=None,
    )


@pytest.fixture
def llm() -> QueueLLM:
    return QueueLLM()


# Postgres 주소가 있으면(CI 는 서비스 컨테이너를 띄운다) 저장소를 쓰는 테스트를 두 데이터베이스에서 한 번씩 돌린다.
# 없으면 Postgres 쪽은 건너뛴다. 예: BATONDESK_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/batondesk_test
PG_URL = os.environ.get("BATONDESK_TEST_DATABASE_URL")
needs_postgres = pytest.mark.skipif(not PG_URL, reason="BATONDESK_TEST_DATABASE_URL 이 없다")


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=needs_postgres)])
def db(request: pytest.FixtureRequest) -> Iterator[Store]:
    if request.param == "sqlite":
        yield Database(":memory:")
        return
    import psycopg

    from batondesk.store.postgres import PostgresDatabase

    assert PG_URL
    # 테스트마다 이름 공간(스키마)을 새로 만들어 서로의 줄을 보지 않게 한다.
    schema = f"t_{secrets.token_hex(6)}"
    with psycopg.connect(PG_URL, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
    store = PostgresDatabase(PG_URL, schema=schema, pool_max=4)
    try:
        yield store
    finally:
        store.close()  # 서비스가 먼저 닫았어도 다시 닫아도 된다
        with psycopg.connect(PG_URL, autocommit=True) as admin:
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.fixture
async def service(settings: Settings, llm: QueueLLM, db: Store) -> AsyncIterator[SupportService]:
    svc = SupportService(settings, llm=llm, db=db)
    svc.resolution_inline = True
    svc.commerce_store.reset("demo", fixed_now=FIXED_NOW)
    yield svc
    await svc.aclose()


@pytest.fixture
def client(settings: Settings, llm: QueueLLM, db: Store) -> Iterator[TestClient]:
    app = create_app(settings, llm=llm, db=db)
    with TestClient(app) as test_client:
        app.state.service.resolution_inline = True
        # API 로 만든 대화는 방문자마다 따로인 샌드박스를 쓴다. 그 샌드박스들의 "오늘"도 고정한다.
        app.state.service.commerce_store.default_fixed_now = FIXED_NOW
        app.state.service.commerce_store.reset("demo", fixed_now=FIXED_NOW)
        yield test_client


# ---- 계정으로 로그인해 쓰는 테스트 도우미 --------------------------------------------------


def as_customer(client: TestClient, customer_id: str = "C-1001") -> dict[str, Any]:
    """고객 계정으로 로그인한 상태를 만든다. 로그인 전이면 체험 계정을 만들고, 이미 고객 계정이면 쓰는 예시 고객만 맞춘다."""
    me: dict[str, Any] = client.get("/v1/auth/me").json()
    if me["role"] == "visitor":
        me = client.post("/v1/auth/trial", json={"customer_id": customer_id}).json()
        assert me["role"] == "customer", me
    elif me["role"] == "customer" and me["account"]["customer_id"] != customer_id:
        me = client.put("/v1/auth/customer", json={"customer_id": customer_id}).json()
    return me


def start_conversation(client: TestClient, customer_id: str = "C-1001") -> str:
    """고객 계정으로 대화를 시작하고 번호를 돌려준다."""
    as_customer(client, customer_id)
    response = client.post("/v1/conversations", json={"customer_id": customer_id})
    assert response.status_code == 200, response.text
    return str(response.json()["id"])
