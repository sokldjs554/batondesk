"""긴 폴링: `GET /v1/conversations/{id}?after_seq=N&wait=초`.

`wait` 없이 부르면 예전과 같다(test_service_api.py 가 본다). 여기서는 기다리는 쪽의 동작을 본다:
새 메시지가 오면 일찍 답하는지, 오지 않으면 `wait` 만큼 기다린 뒤 같은 모양으로 답하는지, 상한을 지키는지,
다른 서버가 저장소에 쓴 메시지도 보이는지, 기다리는 요청 수를 묶는지.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from batondesk import service as service_module
from batondesk.api.app import create_app
from batondesk.llm.scripted import QueueLLM
from batondesk.service import LONG_POLL_MAX_WAIT_S, SupportService
from batondesk.settings import Settings
from batondesk.store.db import Database, Store

from .conftest import PG_URL, needs_postgres, start_conversation


@pytest.fixture
def settings(settings: Settings) -> Settings:  # conftest 의 설정에 긴 폴링 값만 바꾼다
    return settings.model_copy(update={"long_poll_interval_seconds": 0.1, "long_poll_max_waiters": 2})


def _handed_off(client: TestClient) -> tuple[str, str, int]:
    """상담원에게 넘어간 대화를 만들고 (대화 번호, 인계 번호, 마지막 메시지 번호)를 돌려준다."""
    cid = start_conversation(client)
    handoff = client.post(f"/v1/conversations/{cid}/handoff").json()["handoff"]
    # 첫 답장은 상담원 배정 안내도 함께 남긴다. 그 메시지가 시험 중에 끼지 않게 먼저 한 번 답해 둔다.
    assert client.post(f"/v1/handoffs/{handoff['id']}/reply", json={"agent_name": "민지", "text": "접수했습니다."}).status_code == 200
    view = client.get(f"/v1/conversations/{cid}").json()
    return cid, handoff["id"], int(view["messages"][-1]["seq"])


def _service(client: TestClient) -> SupportService:
    service = client.app.state.service  # type: ignore[attr-defined]
    assert isinstance(service, SupportService)
    return service


def _poll(client: TestClient, cid: str, after_seq: int, wait: float) -> tuple[dict[str, Any], float]:
    started = time.monotonic()
    response = client.get(f"/v1/conversations/{cid}", params={"after_seq": after_seq, "wait": wait})
    assert response.status_code == 200, response.text
    return response.json(), time.monotonic() - started


def test_without_wait_the_answer_is_immediate_and_unchanged(client: TestClient) -> None:
    cid, _, last = _handed_off(client)
    plain, plain_s = _poll(client, cid, last, 0)
    assert plain["messages"] == [] and plain_s < 1.0
    assert plain == client.get(f"/v1/conversations/{cid}?after_seq={last}").json()
    assert client.get(f"/v1/conversations/{cid}?wait=-1").status_code == 422


def test_returns_as_soon_as_a_message_newer_than_the_cursor_exists(client: TestClient) -> None:
    cid, handoff_id, last = _handed_off(client)
    # 이미 새 메시지가 있으면 기다리지 않는다.
    _service(client).agent_reply(handoff_id, "민지", "먼저 온 답")
    early, early_s = _poll(client, cid, last - 1, 10)
    assert [m["text"] for m in early["messages"]][-1] == "먼저 온 답" and early_s < 1.0

    cursor = int(client.get(f"/v1/conversations/{cid}").json()["messages"][-1]["seq"])
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting: Future[tuple[dict[str, Any], float]] = pool.submit(_poll, client, cid, cursor, 10)
        time.sleep(0.4)
        assert not waiting.done(), "새 메시지가 없는 동안은 붙잡고 있다"
        reply = client.post(f"/v1/handoffs/{handoff_id}/reply", json={"agent_name": "민지", "text": "지금 확인합니다."})
        assert reply.status_code == 200
        view, elapsed = waiting.result(timeout=8)
    assert [m["text"] for m in view["messages"]] == ["지금 확인합니다."]
    assert view["messages"][0]["seq"] == cursor + 1 and view["status"] == "handed_off"
    assert 0.3 < elapsed < 3.0, "메시지가 오자마자 답한다(10초를 다 기다리지 않는다)"


def test_answers_in_the_same_shape_when_the_wait_runs_out(client: TestClient) -> None:
    cid, _, last = _handed_off(client)
    view, elapsed = _poll(client, cid, last, 1.0)
    assert 0.9 <= elapsed < 3.0
    assert view["messages"] == []
    assert view == client.get(f"/v1/conversations/{cid}?after_seq={last}").json()
    assert _service(client)._poll_waiting == 0 and _service(client)._pollers == {}, "끝난 요청은 대기자 기록을 남기지 않는다"


def test_wait_is_capped(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    assert LONG_POLL_MAX_WAIT_S == 25.0
    monkeypatch.setattr(service_module, "LONG_POLL_MAX_WAIT_S", 0.6)
    cid, _, last = _handed_off(client)
    _, elapsed = _poll(client, cid, last, 3600)
    assert 0.5 <= elapsed < 2.5, "요청한 시간이 아니라 상한만큼만 기다린다"


def test_a_message_in_another_conversation_does_not_end_the_wait(client: TestClient) -> None:
    cid, _, last = _handed_off(client)
    other = client.post("/v1/conversations", json={}).json()["id"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(_poll, client, cid, last, 1.2)
        time.sleep(0.3)
        _service(client).repo.add_message(other, "customer", "다른 대화의 글")
        view, elapsed = waiting.result(timeout=8)
    assert view["messages"] == [] and elapsed >= 1.1


def test_waiters_are_bounded_and_the_extra_request_is_answered_immediately(client: TestClient) -> None:
    cid, handoff_id, last = _handed_off(client)  # 설정의 상한은 2
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(_poll, client, cid, last, 10)
        second = pool.submit(_poll, client, cid, last, 10)
        deadline = time.monotonic() + 3
        while _service(client)._poll_waiting < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _service(client)._poll_waiting == 2

        third_view, third_s = _poll(client, cid, last, 10)  # 자리가 없으니 기다리지 않고 지금 상태로 답한다
        assert third_view["messages"] == [] and third_s < 1.0
        assert not first.done() and not second.done()

        _service(client).agent_reply(handoff_id, "민지", "답장")
        for waiter in (first, second):
            view, elapsed = waiter.result(timeout=8)
            assert [m["text"] for m in view["messages"]][-1] == "답장" and elapsed < 3.0
    assert _service(client)._poll_waiting == 0
    # 자리가 비면 다시 기다릴 수 있다.
    cursor = int(client.get(f"/v1/conversations/{cid}").json()["messages"][-1]["seq"])
    _, again = _poll(client, cid, cursor, 0.5)
    assert again >= 0.4


def test_closing_the_service_releases_waiters(client: TestClient) -> None:
    cid, _, last = _handed_off(client)
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(_poll, client, cid, last, 20)
        time.sleep(0.3)
        _service(client)._closing = True
        _service(client)._wake_pollers(None)
        _, elapsed = waiting.result(timeout=8)
    assert elapsed < 3.0
    _service(client)._closing = False


# ---- 서버가 둘일 때 -------------------------------------------------------------------------


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=needs_postgres)])
def connect(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Callable[[], Store]]:
    """부를 때마다 같은 데이터베이스에 새 연결을 여는 함수(서버 한 대가 연결 하나를 갖는 것과 같다)."""
    opened: list[Store] = []
    if request.param == "sqlite":
        path = tmp_path / "shared.sqlite3"

        def sqlite_store() -> Store:
            opened.append(Database(path))
            return opened[-1]

        yield sqlite_store
        for store in opened:
            store.close()
        return

    import psycopg

    from batondesk.store.postgres import PostgresDatabase

    assert PG_URL
    schema = f"t_{secrets.token_hex(6)}"
    with psycopg.connect(PG_URL, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")

    def postgres_store() -> Store:
        opened.append(PostgresDatabase(PG_URL, schema=schema, pool_max=4))
        return opened[-1]

    try:
        yield postgres_store
    finally:
        for store in opened:
            store.close()
        with psycopg.connect(PG_URL, autocommit=True) as admin:
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


def test_a_message_written_through_another_server_is_seen(settings: Settings, connect: Callable[[], Store]) -> None:
    app = create_app(settings, llm=QueueLLM(), db=connect())
    other = SupportService(settings, llm=QueueLLM(), db=connect())  # 같은 저장소를 쓰는 두 번째 서버(이 서버의 신호는 닿지 않는다)
    try:
        with TestClient(app) as client:
            cid, handoff_id, last = _handed_off(client)
            with ThreadPoolExecutor(max_workers=1) as pool:
                waiting = pool.submit(_poll, client, cid, last, 10)
                time.sleep(0.5)
                assert not waiting.done()
                other.agent_reply(handoff_id, "민지", "다른 서버에서 쓴 답")
                view, elapsed = waiting.result(timeout=8)
            assert [m["text"] for m in view["messages"]][-1] == "다른 서버에서 쓴 답"
            assert 0.4 < elapsed < 3.0, "저장소를 다시 읽는 간격 안에 찾는다"
    finally:
        asyncio.run(other.aclose())
