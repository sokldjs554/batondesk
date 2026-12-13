"""Postgres 구현.

`repo.py` 의 SQL 은 SQLite 와 같은 글자를 쓰고, 여기서 자리표시(`?` → `%s`)만 바꾼다.
연결은 풀에서 빌려 쓴다. 호스팅된 Postgres 는 쉬는 동안 연결을 끊으므로(예: 쓰지 않으면 잠드는
무료 요금제) 빌릴 때마다 살아 있는지 확인하고, 죽은 연결은 풀이 새로 만든다. 오래 쓴 연결(`max_lifetime`)과
오래 놀린 연결(`max_idle`)은 풀이 미리 닫고 새로 맺는다.

끊김을 만났을 때의 규칙(저장소가 살아 있는지 확인한 직후에도 연결은 끊길 수 있다):

- 읽기(`one`, `all`)는 연결이 끊겨서 실패하면 한 번만 다시 시도한다. 읽기는 몇 번을 해도 같은 결과라 안전하다.
- 쓰기(`execute`, `tx`)는 다시 시도하지 않는다. 문장을 보낸 뒤 연결이 끊기면 서버가 그 문장을 이미 적용했는지
  클라이언트는 알 수 없다(특히 COMMIT 직후). 메시지 번호를 `MAX+1` 로 매기는 `add_message`, 증가분을 더하는
  카운터는 다시 시도하면 두 번 적용될 수 있다. 쓰기가 실패하면 호출한 쪽에 `StoreUnavailable` 로 알린다.
  연결을 빌리는 단계에서 실패하는 경우는 풀이 알아서 다른 연결로 바꾸므로 여기서 다시 시도할 일이 없다.
- 그래도 안 되면(재시도도 실패, 연결을 맺지 못해 대기 시간 초과) `StoreUnavailable` 을 올린다.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any, TypeVar

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout

from batondesk.obs.logging import log_event
from batondesk.store.db import Cursor, StoreUnavailable, Tx, decode_row, migrate
from batondesk.store.schema import Dialect

# 여러 서버가 동시에 뜰 때 스키마 변경을 한 번에 하나만 하게 하는 잠금 번호(아무 고정 값).
_MIGRATION_LOCK = 4_210_611
_SCHEMA_NAME = re.compile(r"[a-z_][a-z0-9_]*")
_T = TypeVar("_T")


def _connect_kwargs(url: str, wait_s: float) -> dict[str, Any]:
    """주소에 연결 시간 제한이 없으면 대기 시간 안에서 끝나게 하나 둔다(응답 없는 서버에 OS 기본값만큼 매달리지 않는다)."""
    return {} if "connect_timeout" in url else {"connect_timeout": max(1, int(wait_s))}


@lru_cache(maxsize=256)
def to_postgres(sql: str) -> str:
    # 드라이버가 `%` 를 자리표시로 읽으므로 글자 그대로의 `%` 는 두 번 쓴다.
    return sql.replace("%", "%%").replace("?", "%s")


# 서버가 연결을 끊었거나(관리자 종료·재시작·유휴 끊김: 08xxx, 57P01~03) 클라이언트가 끊김을 알아챈(sqlstate 없음) 오류.
# 시간 초과(57014)나 교착(40P01)처럼 연결은 멀쩡한 오류는 여기에 들지 않는다.
_LOST_STATES = ("57P01", "57P02", "57P03")


def _connection_lost(exc: psycopg.OperationalError) -> bool:
    if isinstance(exc, PoolTimeout | PoolClosed):
        return False
    state = exc.sqlstate
    return state is None or state.startswith("08") or state in _LOST_STATES


def _unavailable(exc: psycopg.OperationalError) -> StoreUnavailable:
    log_event("store.unavailable", error=type(exc).__name__, sqlstate=exc.sqlstate)
    return StoreUnavailable(f"데이터베이스에 연결하지 못했습니다 ({type(exc).__name__})")


class _PgTx:
    def __init__(self, conn: psycopg.Connection[dict[str, Any]]) -> None:
        self._conn = conn

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Cursor:
        return self._conn.execute(to_postgres(sql), params)


class PostgresDatabase:
    dialect: Dialect = "postgres"

    def __init__(
        self,
        url: str,
        *,
        schema: str | None = None,
        pool_max: int = 5,
        connect_timeout_s: float = 30.0,
        wait_s: float = 15.0,
        max_lifetime_s: float = 1800.0,
        max_idle_s: float = 120.0,
    ) -> None:
        """`schema` 는 테스트가 서로 다른 이름 공간을 쓰려고 넘긴다. 서비스는 기본(public)을 쓴다.

        `connect_timeout_s` 는 처음 뜰 때 풀이 첫 연결을 기다리는 시간, `wait_s` 는 그 뒤 요청마다 연결을 빌리려고 기다리는
        최대 시간이다(끊긴 연결을 다시 맺는 시간 포함). `max_lifetime_s`·`max_idle_s` 는 풀이 연결을 미리 바꾸는 시간이다.
        """
        if schema is not None and not _SCHEMA_NAME.fullmatch(schema):
            raise ValueError(f"스키마 이름으로 쓸 수 없습니다: {schema!r}")
        self.schema = schema

        def configure(conn: psycopg.Connection[dict[str, Any]]) -> None:
            conn._bd_born = time.monotonic()  # type: ignore[attr-defined]  # _check 가 비우기 전에 맺은 연결인지 알아본다
            if schema is not None:
                conn.execute(f"SET search_path TO {schema}")

        self._last_drain = 0.0
        self._pool: ConnectionPool[psycopg.Connection[dict[str, Any]]] = ConnectionPool(
            url,
            min_size=1,
            max_size=pool_max,
            # prepare_threshold=None: 연결을 나눠 쓰는 중계기(PgBouncer) 뒤에서도 되게 서버 쪽 준비된 문장을 쓰지 않는다.
            kwargs={"row_factory": dict_row, "autocommit": True, "prepare_threshold": None, **_connect_kwargs(url, wait_s)},
            configure=configure,
            check=self._check,
            timeout=wait_s,
            max_lifetime=max_lifetime_s,
            max_idle=max_idle_s,
            reconnect_failed=lambda _pool: log_event("store.reconnect_gave_up"),
            open=False,
        )
        self._pool.open(wait=True, timeout=connect_timeout_s)
        try:
            migrate(self)
        except BaseException:
            self._pool.close()
            raise

    def _check(self, conn: psycopg.Connection[dict[str, Any]]) -> None:
        """빌려 주기 전에 연결이 살아 있는지 본다. 죽은 연결을 만나면 놀고 있는 나머지 연결도 한꺼번에 새로 맺게 한다.

        서버가 잠들거나 재시작하면 풀의 연결이 모두 죽는데, 하나씩 확인하며 다음 것을 기다리면 연결 수에 비례해 오래
        걸린다(검증: 연결 4개가 죽은 뒤 첫 요청이 약 7초). 한 개가 죽었다면 같이 놀던 것들도 같은 이유로 죽었을 가능성이 높다.
        """
        try:
            ConnectionPool.check_connection(conn)
        except Exception:
            # 이미 비운 뒤에 맺은 연결이 죽었을 때만 비운다. 비우기 전에 맺은 연결을 쥐고 있던 다른 요청이 같은 시간에
            # 죽은 연결을 만나도, 방금 새로 맺은 연결까지 닫지는 않는다.
            if getattr(conn, "_bd_born", 0.0) > self._last_drain:
                self._last_drain = time.monotonic()
                self._pool.drain()
            raise

    def _read(self, sql: str, params: tuple[Any, ...], fetch: Callable[[psycopg.Cursor[dict[str, Any]]], _T]) -> _T:
        """읽기 한 번. 연결이 끊겨서 실패하면 다른 연결로 한 번만 다시 한다(위 규칙)."""
        text = to_postgres(sql)
        for attempt in (1, 2):
            try:
                with self._pool.connection() as conn:
                    return fetch(conn.execute(text, params))
            except psycopg.OperationalError as exc:
                if attempt == 1 and _connection_lost(exc):
                    log_event("store.read_retried", error=type(exc).__name__, sqlstate=exc.sqlstate)
                    continue
                raise _unavailable(exc) from exc
        raise AssertionError("unreachable")  # pragma: no cover

    @contextmanager
    def tx(self) -> Iterator[Tx]:
        # 다시 시도하지 않는다(위 규칙). 본문에서 난 연결 오류는 StoreUnavailable 로 바꾼다. 본문의 다른 예외는 그대로 지나간다.
        try:
            with self._pool.connection() as conn, conn.transaction():
                yield _PgTx(conn)
        except psycopg.OperationalError as exc:
            raise _unavailable(exc) from exc

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        row = self._read(sql, params, lambda cur: cur.fetchone())
        return decode_row(row, list(row)) if row is not None else None

    def all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        rows = self._read(sql, params, lambda cur: cur.fetchall())
        return [decode_row(row, list(row)) for row in rows]

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        # 쓰기일 수 있어 다시 시도하지 않는다(위 규칙).
        try:
            with self._pool.connection() as conn:
                return conn.execute(to_postgres(sql), params).rowcount
        except psycopg.OperationalError as exc:
            raise _unavailable(exc) from exc

    def json_text(self, column: str, key: str) -> str:
        return f"{column} ->> '{key}'"

    def lock_conversation(self, tx: Tx, conversation_id: str) -> None:
        tx.execute("SELECT id FROM conversations WHERE id = ? FOR UPDATE", (conversation_id,))

    def lock_key(self, tx: Tx, key: str) -> None:
        tx.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (key,))

    def lock_migrations(self, tx: Tx) -> None:
        tx.execute("SELECT pg_advisory_xact_lock(?)", (_MIGRATION_LOCK,))

    def close(self) -> None:
        self._pool.close()
