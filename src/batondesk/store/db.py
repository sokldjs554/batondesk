"""저장소.

대화·메시지·턴 실행 기록·인계 티켓·운영 이벤트를 둔다. 데이터베이스는 둘 중 하나다.

- SQLite 한 파일(기본값). 설치할 것이 없어 로컬 실행·테스트·평가에 쓴다.
- Postgres(`BATONDESK_DATABASE_URL` 이 있을 때, `store/postgres.py`). 공개 데모처럼 디스크가
  재배포마다 초기화되는 환경에서 기록을 남기려고 쓴다.

두 구현은 같은 메서드를 갖고(`Store`), SQL 은 `repo.py` 한 곳에 `?` 자리표시로 쓴다.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from batondesk.store.schema import MIGRATIONS, Dialect

if TYPE_CHECKING:
    from batondesk.settings import Settings

JSON_COLUMNS = (
    "evidence_json",
    "pending_json",
    "resolution_json",
    "meta_json",
    "payload_json",
    "detail_json",
    "snapshot_json",
    "data_json",
    "state_json",
)


class StoreUnavailable(Exception):
    """저장소에 닿지 못했다(연결이 끊겼고 다시 맺지도 못함). API 는 503 `store_unavailable` 로 답한다."""


def utcnow() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="milliseconds")


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


class Cursor(Protocol):
    def fetchone(self) -> Any: ...

    def fetchall(self) -> list[Any]: ...


class Tx(Protocol):
    """트랜잭션 안에서 쓰는 연결. 돌려주는 줄은 `row["열"]` 로 읽는다."""

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Cursor: ...


class Store(Protocol):
    dialect: Dialect

    def tx(self) -> AbstractContextManager[Tx]: ...

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None: ...

    def all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]: ...

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        """바뀐 줄 수를 돌려준다."""
        ...

    def json_text(self, column: str, key: str) -> str:
        """JSON 열의 한 키를 글자로 꺼내는 SQL 식. `column` 과 `key` 는 코드에 적은 상수만 넣는다."""
        ...

    def lock_conversation(self, tx: Tx, conversation_id: str) -> None:
        """같은 대화에 번호를 매기는 동안 다른 연결이 끼어들지 못하게 한다."""
        ...

    def lock_key(self, tx: Tx, key: str) -> None:
        """이 트랜잭션이 끝날 때까지 같은 이름(key)을 잠근 다른 연결을 기다리게 한다. 줄이 아직 없어도 쓸 수 있다."""
        ...

    def lock_migrations(self, tx: Tx) -> None:
        """여러 서버가 함께 뜰 때 스키마 변경을 한 번에 하나만 하게 한다."""
        ...

    def close(self) -> None: ...


def decode_row(row: Any, keys: list[str]) -> dict[str, Any]:
    """`*_json` 열을 풀고 이름에서 `_json` 을 뗀다. Postgres 의 JSON 열은 드라이버가 이미 풀어서 준다."""
    out: dict[str, Any] = {}
    for key in keys:
        value = row[key]
        if key in JSON_COLUMNS:
            out[key.removesuffix("_json")] = (json.loads(value) if value else None) if isinstance(value, str) else value
        else:
            out[key] = value
    return out


def migrate(db: Store) -> list[int]:
    """아직 적용하지 않은 스키마 변경을 순서대로 적용하고, 적용한 번호를 돌려준다."""
    applied_now: list[int] = []
    with db.tx() as tx:
        db.lock_migrations(tx)
        tx.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        done = {int(row["version"]) for row in tx.execute("SELECT version FROM schema_migrations").fetchall()}
        for migration in MIGRATIONS:
            if migration.version in done:
                continue
            for statement in migration.statements(db.dialect):
                tx.execute(statement)
            tx.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (migration.version, migration.name, utcnow()),
            )
            applied_now.append(migration.version)
    return applied_now


def schema_version(db: Store) -> int:
    row = db.one("SELECT MAX(version) AS version FROM schema_migrations")
    return int(row["version"]) if row and row["version"] is not None else 0


class Database:
    """SQLite 구현. 연결 하나를 잠금으로 돌려 쓴다."""

    dialect: Dialect = "sqlite"

    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            if self.path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
        migrate(self)

    @contextmanager
    def tx(self) -> Iterator[Tx]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return decode_row(row, row.keys()) if row is not None else None

    def all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [decode_row(row, row.keys()) for row in rows]

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self._lock:
            return self._conn.execute(sql, params).rowcount

    def json_text(self, column: str, key: str) -> str:
        return f"json_extract({column}, '$.{key}')"

    def lock_conversation(self, tx: Tx, conversation_id: str) -> None:
        # BEGIN IMMEDIATE 가 이미 쓰기를 한 줄로 세운다.
        return None

    def lock_key(self, tx: Tx, key: str) -> None:
        # BEGIN IMMEDIATE 가 이미 쓰기를 한 줄로 세운다(다른 프로세스의 연결도 파일 잠금으로 기다린다).
        return None

    def lock_migrations(self, tx: Tx) -> None:
        return None

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def open_database(settings: Settings) -> Store:
    """설정에 맞는 저장소를 연다. 주소가 있으면 Postgres, 없으면 SQLite 파일."""
    if settings.database_url is not None:
        from batondesk.store.postgres import PostgresDatabase  # psycopg 는 Postgres 를 쓸 때만 읽는다

        return PostgresDatabase(settings.database_url.get_secret_value(), wait_s=settings.database_wait_seconds)
    return Database(settings.db_path)
