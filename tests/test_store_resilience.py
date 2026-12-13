"""Postgres 연결이 끊겼을 때 저장소가 어떻게 되는지.

실제로 연결을 죽여서 본다. 공유 서버는 멈추지 않는다.

- `pg_terminate_backend`: 풀이 맺은 연결(application_name 으로 가려낸다)만 서버 쪽에서 끊는다.
- 닿지 않는 서버: 공유 서버 앞에 이 파일의 중계기를 두고, 중계기를 닫았다 다시 열어 서버가 사라졌다 돌아온 것을 흉내 낸다.

BATONDESK_TEST_DATABASE_URL 이 없으면 건너뛴다.
"""

from __future__ import annotations

import secrets
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import closing, suppress
from urllib.parse import urlsplit

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from psycopg_pool import PoolTimeout

from batondesk.api.app import create_app
from batondesk.llm.scripted import QueueLLM
from batondesk.settings import Settings
from batondesk.store.db import StoreUnavailable
from batondesk.store.postgres import PostgresDatabase
from batondesk.store.repo import Repo

from .conftest import PG_URL, needs_postgres, start_conversation

pytestmark = needs_postgres


def _admin() -> psycopg.Connection[tuple[object, ...]]:
    assert PG_URL
    return psycopg.connect(PG_URL, autocommit=True)


def _terminate(app_name: str) -> int:
    """이 이름으로 붙은 연결을 서버에서 모두 끊고, 끊은 수를 돌려준다. 풀이 곧바로 새로 맺는 연결은 세지 않는다."""
    with _admin() as admin:
        rows = admin.execute(
            "SELECT pid, pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = %s AND pid <> pg_backend_pid()",
            (app_name,),
        ).fetchall()
        pids = [int(row[0]) for row in rows]
        # 서버가 끊기를 마칠 때까지 잠깐 기다린다.
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            alive = admin.execute("SELECT count(*) FROM pg_stat_activity WHERE pid = ANY(%s)", (pids,)).fetchone()
            if alive is not None and alive[0] == 0:
                break
            time.sleep(0.02)
    return len(pids)


def _backends(app_name: str) -> int:
    with _admin() as admin:
        row = admin.execute("SELECT count(*) FROM pg_stat_activity WHERE application_name = %s", (app_name,)).fetchone()
    assert row is not None
    return int(row[0])


class Pg:
    """테스트마다 새 스키마와, 그 스키마를 쓰는 풀. 풀의 연결은 `app_name` 으로 알아본다."""

    def __init__(self, url: str, schema: str, app_name: str) -> None:
        self.url, self.schema, self.app_name = url, schema, app_name

    def open(self, **options: object) -> PostgresDatabase:
        return PostgresDatabase(make_conninfo(self.url, application_name=self.app_name), schema=self.schema, pool_max=4, **options)  # type: ignore[arg-type]


@pytest.fixture
def pg() -> Iterator[Pg]:
    assert PG_URL
    schema = f"t_{secrets.token_hex(6)}"
    with _admin() as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
    try:
        yield Pg(PG_URL, schema, f"bd_resilience_{secrets.token_hex(4)}")
    finally:
        with _admin() as admin:
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.fixture
def store(pg: Pg) -> Iterator[PostgresDatabase]:
    db = pg.open(wait_s=5.0)
    try:
        yield db
    finally:
        db.close()


def _several_backends(db: PostgresDatabase, app_name: str, count: int = 3) -> None:
    """풀이 연결을 여러 개 맺게 한다(동시에 빌려 두었다가 돌려준다)."""
    held = []
    try:
        for _ in range(count):
            conn = db._pool.getconn()
            held.append(conn)
    finally:
        for conn in held:
            db._pool.putconn(conn)
    assert _backends(app_name) >= count


def test_idle_connections_killed_by_the_server_are_replaced_on_the_next_use(pg: Pg, store: PostgresDatabase) -> None:
    repo = Repo(store)
    conv = repo.create_conversation(customer_id="C-1001", customer_name="김하늘", channel="web", sandbox_id="s", source="live")
    repo.add_message(conv["id"], "customer", "첫 글")
    _several_backends(store, pg.app_name)
    killed = _terminate(pg.app_name)
    assert killed >= 3, "풀이 쥔 연결이 모두 서버 쪽에서 끊겼다"

    # 풀이 빌려 줄 때 죽은 연결을 알아보고 새로 맺는다. 읽기도 쓰기도 그대로 된다.
    started = time.monotonic()
    assert [m["text"] for m in repo.messages(conv["id"])] == ["첫 글"]
    assert time.monotonic() - started < 2.0, "연결이 여러 개 죽어 있어도 하나씩 기다리며 시간을 끌지 않는다"
    assert repo.add_message(conv["id"], "customer", "둘째 글")["seq"] == 2
    _terminate(pg.app_name)
    assert repo.get_conversation(conv["id"]) is not None
    assert [m["seq"] for m in repo.messages(conv["id"])] == [1, 2]


def test_a_read_whose_connection_dies_after_the_check_is_retried_once(
    pg: Pg, store: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    monkeypatch.setattr("batondesk.store.postgres.log_event", lambda event, **_: events.append(event))
    # 빌릴 때 확인한 직후에 끊기는 경우를 만들려고 확인을 끄고 죽은 연결을 그대로 받는다.
    monkeypatch.setattr(store._pool, "_check", None)
    store.execute("CREATE TABLE probe (n INTEGER)")
    store.execute("INSERT INTO probe VALUES (?)", (7,))
    assert store.one("SELECT n FROM probe") == {"n": 7}
    assert _terminate(pg.app_name) >= 1

    assert store.one("SELECT n FROM probe") == {"n": 7}, "죽은 연결로 실패한 읽기는 새 연결로 한 번 다시 한다"
    assert events == ["store.read_retried"]


def test_a_write_on_a_dead_connection_is_not_retried_and_reports_unavailable(
    pg: Pg, store: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store._pool, "_check", None)
    store.execute("CREATE TABLE probe (n INTEGER)")
    store.execute("INSERT INTO probe VALUES (1)")
    _terminate(pg.app_name)
    with pytest.raises(StoreUnavailable):
        store.execute("INSERT INTO probe VALUES (2)")
    # 죽은 연결은 풀이 버렸다. 다음 쓰기는 된다. 앞의 쓰기를 알아서 다시 하지 않았으므로 줄은 하나뿐이다.
    store.execute("INSERT INTO probe VALUES (3)")
    assert [r["n"] for r in store.all("SELECT n FROM probe ORDER BY n")] == [1, 3]


def test_a_transaction_cut_off_midway_leaves_nothing_and_the_pool_recovers(pg: Pg, store: PostgresDatabase) -> None:
    repo = Repo(store)
    conv = repo.create_conversation(customer_id="C-1001", customer_name="김하늘", channel="web", sandbox_id="s", source="live")
    with pytest.raises(StoreUnavailable), store.tx() as tx:
        tx.execute(
            "INSERT INTO messages (conversation_id, seq, role, text, payload_json, created_at) VALUES (?, 1, 'customer', '반쪽', '{}', 't')",
            (conv["id"],),
        )
        _terminate(pg.app_name)  # 커밋 전에 연결이 죽는다
        tx.execute("SELECT 1")
    assert repo.messages(conv["id"]) == [], "끝나지 못한 트랜잭션은 반영되지 않는다"
    assert repo.add_message(conv["id"], "customer", "다시")["seq"] == 1


def test_other_errors_in_a_transaction_pass_through_unchanged(store: PostgresDatabase) -> None:
    class Boom(Exception):
        pass

    with pytest.raises(Boom), store.tx() as tx:
        tx.execute("SELECT 1")
        raise Boom
    with pytest.raises(psycopg.errors.UndefinedTable):  # 연결 문제가 아닌 SQL 오류는 StoreUnavailable 이 아니다
        store.one("SELECT * FROM no_such_table")


def test_connections_do_not_outlive_max_idle(pg: Pg) -> None:
    db = pg.open(wait_s=5.0, max_idle_s=0.3, max_lifetime_s=600)
    try:
        _several_backends(db, pg.app_name, 3)
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline and _backends(pg.app_name) > 1:
            time.sleep(0.1)
        assert _backends(pg.app_name) == 1, "놀고 있던 연결은 닫히고 최소 한 개만 남는다"
        assert db.one("SELECT 1 AS x") == {"x": 1}
    finally:
        db.close()


# ---- 서버에 닿지 못할 때 ---------------------------------------------------------------------


class Relay:
    """공유 서버 앞에 두는 TCP 중계기. 닫으면 포트가 닫히고 맺어 둔 연결도 모두 끊긴다. 다시 열면 같은 포트로 돌아온다."""

    def __init__(self, host: str, port: int) -> None:
        self.target = (host, port)
        with closing(socket.socket()) as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self._listener: socket.socket | None = None
        self._conns: list[socket.socket] = []
        self._lock = threading.Lock()

    def start(self) -> None:
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", self.port))
        listener.listen(16)
        self._listener = listener
        threading.Thread(target=self._accept, args=(listener,), daemon=True).start()

    def stop(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            # accept 에서 기다리는 스레드를 깨우려면 닫기 전에 shutdown 을 해야 포트가 실제로 닫힌다.
            with suppress(OSError):
                listener.shutdown(socket.SHUT_RDWR)
            listener.close()
        with self._lock:
            conns, self._conns = self._conns, []
        for conn in conns:
            with suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
            conn.close()

    def _accept(self, listener: socket.socket) -> None:
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            try:
                upstream = socket.create_connection(self.target, timeout=5)
            except OSError:
                client.close()
                continue
            with self._lock:
                self._conns += [client, upstream]
            for src, dst in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pump, args=(src, dst), daemon=True).start()

    @staticmethod
    def _pump(src: socket.socket, dst: socket.socket) -> None:
        try:
            while data := src.recv(65536):
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for sock in (src, dst):
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)


@pytest.fixture
def relay(pg: Pg) -> Iterator[Relay]:
    parts = urlsplit(pg.url)
    relay = Relay(parts.hostname or "127.0.0.1", parts.port or 5432)
    relay.start()
    try:
        yield relay
    finally:
        relay.stop()


def _via(pg: Pg, relay: Relay) -> str:
    return make_conninfo(pg.url, host="127.0.0.1", port=relay.port, application_name=pg.app_name)


def test_opening_against_a_closed_port_fails_instead_of_hanging() -> None:
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    started = time.monotonic()
    with pytest.raises(PoolTimeout):
        PostgresDatabase(f"postgresql://postgres@127.0.0.1:{port}/none", connect_timeout_s=1.0)
    assert time.monotonic() - started < 10


def test_store_answers_unavailable_while_the_server_is_unreachable_and_recovers(pg: Pg, relay: Relay) -> None:
    db = PostgresDatabase(_via(pg, relay), schema=pg.schema, pool_max=4, wait_s=2.0)
    try:
        repo = Repo(db)
        conv = repo.create_conversation(customer_id="C-1001", customer_name="김하늘", channel="web", sandbox_id="s", source="live")
        assert repo.get_conversation(conv["id"]) is not None

        relay.stop()  # 서버가 사라졌다: 포트가 닫히고 맺어 둔 연결이 끊긴다
        started = time.monotonic()
        with pytest.raises(StoreUnavailable):
            repo.get_conversation(conv["id"])
        with pytest.raises(StoreUnavailable):
            repo.add_message(conv["id"], "customer", "닿지 않는 동안")
        assert time.monotonic() - started < 15, "대기 시간 안에 끝난다"

        relay.start()  # 서버가 돌아왔다
        deadline = time.monotonic() + 30
        while True:
            try:
                assert repo.get_conversation(conv["id"]) is not None
                break
            except StoreUnavailable:
                assert time.monotonic() < deadline, "서버가 돌아온 뒤에도 풀이 다시 맺지 못했다"
        assert repo.add_message(conv["id"], "customer", "돌아온 뒤")["seq"] == 1, "닿지 않는 동안의 쓰기는 반영되지 않았다"
    finally:
        db.close()


def test_api_answers_503_store_unavailable_then_recovers(pg: Pg, relay: Relay, tmp_path) -> None:  # type: ignore[no-untyped-def]
    settings = Settings(  # type: ignore[call-arg]
        db_path=tmp_path / "unused.sqlite3", llm_mode="scripted", load_recordings=False, signups_per_hour=1000, _env_file=None
    )
    db = PostgresDatabase(_via(pg, relay), schema=pg.schema, pool_max=4, wait_s=2.0)
    app = create_app(settings, llm=QueueLLM(), db=db)
    with TestClient(app) as client:
        conv_id = start_conversation(client)
        assert client.get(f"/v1/conversations/{conv_id}").status_code == 200

        relay.stop()
        down = client.get(f"/v1/conversations/{conv_id}")
        assert down.status_code == 503
        assert down.json()["error"]["code"] == "store_unavailable"
        assert client.get("/healthz").status_code == 200, "프로세스가 살아 있다는 확인은 저장소와 상관없다"

        relay.start()
        deadline = time.monotonic() + 30
        while (back := client.get(f"/v1/conversations/{conv_id}")).status_code == 503:
            assert time.monotonic() < deadline, "서버가 돌아온 뒤에도 풀이 다시 맺지 못했다"
            time.sleep(0.2)
        assert back.status_code == 200 and back.json()["id"] == conv_id
