"""Postgres 구현.

`repo.py` 의 SQL 은 SQLite 와 같은 글자를 쓰고, 여기서 자리표시(`?` → `%s`)만 바꾼다.
연결은 풀에서 빌려 쓴다. 호스팅된 Postgres 는 쉬는 동안 연결을 끊으므로(예: 쓰지 않으면 잠드는
무료 요금제) 빌릴 때마다 살아 있는지 확인하고, 죽은 연결은 풀이 새로 만든다.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from batondesk.store.db import Cursor, Tx, decode_row, migrate
from batondesk.store.schema import Dialect

# 여러 서버가 동시에 뜰 때 스키마 변경을 한 번에 하나만 하게 하는 잠금 번호(아무 고정 값).
_MIGRATION_LOCK = 4_210_611
_SCHEMA_NAME = re.compile(r"[a-z_][a-z0-9_]*")


@lru_cache(maxsize=256)
def to_postgres(sql: str) -> str:
    # 드라이버가 `%` 를 자리표시로 읽으므로 글자 그대로의 `%` 는 두 번 쓴다.
    return sql.replace("%", "%%").replace("?", "%s")


class _PgTx:
    def __init__(self, conn: psycopg.Connection[dict[str, Any]]) -> None:
        self._conn = conn

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Cursor:
        return self._conn.execute(to_postgres(sql), params)


class PostgresDatabase:
    dialect: Dialect = "postgres"

    def __init__(self, url: str, *, schema: str | None = None, pool_max: int = 5, connect_timeout_s: float = 30.0) -> None:
        """`schema` 는 테스트가 서로 다른 이름 공간을 쓰려고 넘긴다. 서비스는 기본(public)을 쓴다."""
        if schema is not None and not _SCHEMA_NAME.fullmatch(schema):
            raise ValueError(f"스키마 이름으로 쓸 수 없습니다: {schema!r}")
        self.schema = schema

        def configure(conn: psycopg.Connection[dict[str, Any]]) -> None:
            if schema is not None:
                conn.execute(f"SET search_path TO {schema}")

        self._pool: ConnectionPool[psycopg.Connection[dict[str, Any]]] = ConnectionPool(
            url,
            min_size=1,
            max_size=pool_max,
            # prepare_threshold=None: 연결을 나눠 쓰는 중계기(PgBouncer) 뒤에서도 되게 서버 쪽 준비된 문장을 쓰지 않는다.
            kwargs={"row_factory": dict_row, "autocommit": True, "prepare_threshold": None},
            configure=configure,
            check=ConnectionPool.check_connection,
            open=False,
        )
        self._pool.open(wait=True, timeout=connect_timeout_s)
        try:
            migrate(self)
        except BaseException:
            self._pool.close()
            raise

    @contextmanager
    def tx(self) -> Iterator[Tx]:
        with self._pool.connection() as conn, conn.transaction():
            yield _PgTx(conn)

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            row = conn.execute(to_postgres(sql), params).fetchone()
        return decode_row(row, list(row)) if row is not None else None

    def all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
            rows = conn.execute(to_postgres(sql), params).fetchall()
        return [decode_row(row, list(row)) for row in rows]

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self._pool.connection() as conn:
            return conn.execute(to_postgres(sql), params).rowcount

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
