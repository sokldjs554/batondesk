"""저장소: 두 데이터베이스(SQLite, Postgres)에서 같은 동작을 하는지.

Postgres 쪽은 BATONDESK_TEST_DATABASE_URL 이 있을 때만 돈다(conftest 의 `db`).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from batondesk.settings import Settings
from batondesk.store.db import Database, Store, migrate, open_database, schema_version
from batondesk.store.repo import Repo
from batondesk.store.schema import MIGRATIONS, SCHEMA_VERSION, TYPES, Migration


def _conv(repo: Repo, **kwargs: object) -> str:
    conv = repo.create_conversation(
        customer_id="C-1001", customer_name="김하늘", channel="web", sandbox_id="s", source="scripted", **kwargs
    )  # type: ignore[arg-type]
    return str(conv["id"])


def _turn(**overrides: object) -> dict[str, object]:
    """서비스가 넣는 것과 같은 모양의 턴 기록(모든 칸을 채운다)."""
    record: dict[str, object] = {
        "started_at": "t", "latency_ms": 1.0, "outcome": "answered", "handoff_reason": None, "handoff_source": None,
        "grounding_verdict": "grounded", "revisions": 0, "blocked_count": 0, "engine": "scripted", "model": None,
        "prompt_id": "agent-v1", "prompt_sha": "abc", "llm_calls": 2, "input_tokens": 10, "output_tokens": 5,
        "cache_read_tokens": 0, "cost_usd": None, "tool_calls": 1, "tool_errors": 0, "error": None, "kb_issue": None,
        "detail": {},
    }  # fmt: skip
    return {**record, **overrides}


def test_schema_is_versioned_and_migrating_twice_changes_nothing(db: Store) -> None:
    assert schema_version(db) == SCHEMA_VERSION == MIGRATIONS[-1].version
    assert migrate(db) == [], "이미 적용한 변경은 다시 실행하지 않는다"
    rows = db.all("SELECT version, name FROM schema_migrations ORDER BY version")
    assert [(r["version"], r["name"]) for r in rows] == [(m.version, m.name) for m in MIGRATIONS]


def test_migration_versions_only_grow() -> None:
    versions = [m.version for m in MIGRATIONS]
    assert versions == sorted(set(versions)) and versions[0] == 1


def test_one_schema_text_renders_for_both_databases() -> None:
    for dialect in TYPES:
        for migration in MIGRATIONS:
            statements = migration.statements(dialect)
            assert statements and not any("{" in s.replace("'{}'", "") for s in statements), "채우지 않은 자리가 남지 않는다"
    assert "AUTOINCREMENT" in MIGRATIONS[0].statements("sqlite")[1] and "IDENTITY" in MIGRATIONS[0].statements("postgres")[1]
    assert Migration(9, "x", "A;\n\nB ;").statements("sqlite") == ["A", "B"]


def test_json_columns_round_trip_with_key_order_and_korean(db: Store) -> None:
    repo = Repo(db)
    meta = {"zeta": 1, "alpha": {"한글": ["가", 2.5, None, True]}, "external_key": "채널/1"}
    cid = _conv(repo, meta=meta)
    got = repo.get_conversation(cid)
    assert got is not None and got["meta"] == meta and list(got["meta"]) == ["zeta", "alpha", "external_key"], "키 순서를 바꾸지 않는다"
    assert got["evidence"] == [] and got["pending"] == {} and got["resolution"] is None
    repo.update_conversation(cid, resolution={"status": "resolved"}, evidence=[{"id": "K1"}], turn_count=2)
    again = repo.get_conversation(cid)
    assert again is not None and again["resolution"] == {"status": "resolved"} and again["evidence"] == [{"id": "K1"}]
    assert again["turn_count"] == 2
    repo.update_conversation(cid, resolution=None)
    cleared = repo.get_conversation(cid)
    assert cleared is not None and cleared["resolution"] is None


def test_lookup_by_a_key_inside_json(db: Store) -> None:
    repo = Repo(db)
    cid = _conv(repo, meta={"external_key": "sb:채널-1"})
    _conv(repo, meta={"external_key": "sb:채널-2"})
    found = repo.find_conversation_by_meta("web", "sb:채널-1")
    assert found is not None and found["id"] == cid
    assert repo.find_conversation_by_meta("web", "없는 키") is None
    assert repo.find_conversation_by_meta("sendbird", "sb:채널-1") is None, "채널이 다르면 찾지 않는다"


def test_messages_get_consecutive_numbers_under_concurrent_writers(db: Store) -> None:
    repo = Repo(db)
    cid = _conv(repo)
    with ThreadPoolExecutor(max_workers=8) as pool:
        added = list(pool.map(lambda i: repo.add_message(cid, "customer", f"글 {i}")["seq"], range(40)))
    assert sorted(added) == list(range(1, 41)), "같은 번호가 두 번 나오거나 빠지지 않는다"
    assert [m["seq"] for m in repo.messages(cid)] == list(range(1, 41))
    assert [m["seq"] for m in repo.messages(cid, after_seq=38)] == [39, 40]


def test_only_one_agent_claims_a_waiting_handoff(db: Store) -> None:
    repo = Repo(db)
    cid = _conv(repo)
    handoff = repo.create_handoff(conversation_id=cid, turn_seq=1, reason="r", source="model", summary="요약", snapshot={"k": 1})
    with ThreadPoolExecutor(max_workers=8) as pool:
        wins = list(pool.map(lambda i: repo.claim_handoff(handoff["id"], f"상담원{i}"), range(8)))
    assert wins.count(True) == 1
    stored = repo.get_handoff(handoff["id"])
    assert stored is not None and stored["status"] == "assigned" and stored["assigned_to"] == f"상담원{wins.index(True)}"
    assert repo.claim_handoff(handoff["id"], "늦은 상담원") is False
    assert stored["snapshot"] == {"k": 1}


def test_spend_and_rate_counters_add_up_under_concurrent_writers(db: Store) -> None:
    repo = Repo(db)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: repo.add_spend(0.01), range(20)))
        hits = list(pool.map(lambda _: repo.hit_rate("1.2.3.4"), range(20)))
    spend = repo.spend_today()
    assert spend["calls"] == 20 and spend["usd"] == pytest.approx(0.2)
    assert sorted(hits) == list(range(1, 21))
    assert repo.hit_rate("5.6.7.8") == 1, "다른 키는 따로 센다"


def test_a_channel_message_is_claimed_once_under_concurrent_resends(db: Store) -> None:
    """Sendbird 가 같은 콜백을 겹쳐 보내도 한 요청만 답한다(서버 여러 대, 다시 뜬 서버에서도 같은 저장소를 본다)."""
    repo = Repo(db)
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda _: repo.claim_channel_message("sendbird", "777"), range(10)))
    assert claims.count(True) == 1
    assert repo.claim_channel_message("other", "777"), "채널이 다르면 다른 메시지다"
    old = (datetime.now(tz=UTC) - timedelta(days=40)).isoformat(timespec="milliseconds")
    db.execute("INSERT INTO channel_receipts (channel, message_id, received_at) VALUES ('sendbird', 'old', ?)", (old,))
    repo.prune(conversations_before=(datetime.now(tz=UTC) - timedelta(days=30)).isoformat(timespec="milliseconds"), rate_before_hour="")
    assert repo.claim_channel_message("sendbird", "old") and not repo.claim_channel_message("sendbird", "777")


def test_a_failed_transaction_leaves_nothing_behind(db: Store) -> None:
    repo = Repo(db)
    cid = _conv(repo)
    with pytest.raises(RuntimeError), db.tx() as tx:
        tx.execute("INSERT INTO messages (conversation_id, seq, role, text, created_at) VALUES (?, 1, 'customer', '글', 't')", (cid,))
        raise RuntimeError("중간에 실패")
    assert repo.messages(cid) == []
    assert repo.add_message(cid, "customer", "다시")["seq"] == 1


def test_prune_removes_old_conversations_but_keeps_recordings_and_recent_ones(db: Store) -> None:
    repo = Repo(db)
    now = datetime.now(tz=UTC)
    old_stamp = (now - timedelta(days=40)).isoformat(timespec="milliseconds")
    old = _conv(repo, created_at=old_stamp)
    repo.add_message(old, "customer", "오래된 글", created_at=old_stamp)
    repo.add_turn(old, 1, _turn(started_at=old_stamp))
    repo.create_handoff(conversation_id=old, turn_seq=1, reason="r", source="model", summary="s", snapshot={})
    recent = _conv(repo)
    recording = repo.create_conversation(
        customer_id="C-1", customer_name="n", channel="web", sandbox_id="recorded", source="recorded", created_at=old_stamp
    )["id"]
    old_hour = (now - timedelta(hours=72)).strftime("%Y-%m-%dT%H")
    db.execute("INSERT INTO rate (key, hour, count) VALUES ('k', ?, 3)", (old_hour,))
    repo.hit_rate("k")

    cutoff = (now - timedelta(days=30)).isoformat(timespec="milliseconds")
    removed = repo.prune(conversations_before=cutoff, rate_before_hour=(now - timedelta(hours=48)).strftime("%Y-%m-%dT%H"))
    assert removed == {"conversations": 1, "rate_rows": 1}
    assert repo.get_conversation(old) is None and repo.messages(old) == [] and repo.turns(old) == []
    assert repo.list_handoffs() == []
    assert repo.get_conversation(recent) is not None and repo.get_conversation(recording) is not None
    assert repo.prune(conversations_before="", rate_before_hour="") == {"conversations": 0, "rate_rows": 0}, "0일이면 지우지 않는다"


def test_events_and_turn_rows_keep_types(db: Store) -> None:
    repo = Repo(db)
    cid = _conv(repo)
    repo.add_event("turn.completed", cid, {"n": 1, "글": "값"})
    repo.add_event("other", None, {})
    events = repo.events()
    assert [e["type"] for e in events] == ["other", "turn.completed"] and events[1]["data"] == {"n": 1, "글": "값"}
    assert [e["type"] for e in repo.events("other", limit=5)] == ["other"]
    repo.add_turn(cid, 1, _turn(latency_ms=12.5, cost_usd=0.0012, detail={"steps": [1]}))
    turn = repo.turns(cid)[0]
    assert turn["latency_ms"] == 12.5 and turn["cost_usd"] == pytest.approx(0.0012) and turn["detail"] == {"steps": [1]}
    assert turn["revisions"] == 0 and turn["model"] is None and isinstance(turn["id"], int)


def test_default_database_is_a_sqlite_file_and_survives_reopening(tmp_path: Path) -> None:
    settings = Settings(db_path=tmp_path / "d" / "x.sqlite3", _env_file=None)  # type: ignore[call-arg]
    first = open_database(settings)
    assert isinstance(first, Database) and first.dialect == "sqlite"
    cid = _conv(Repo(first))
    first.close()
    second = open_database(settings)
    assert Repo(second).get_conversation(cid) is not None and schema_version(second) == SCHEMA_VERSION
    second.close()


def test_a_sqlite_file_made_before_versioning_is_adopted(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "old.sqlite3"
    raw = sqlite3.connect(path)
    for statement in MIGRATIONS[0].statements("sqlite"):
        raw.execute(statement)
    raw.execute(
        "INSERT INTO conversations (id, customer_id, customer_name, channel, sandbox_id, status, source, created_at, updated_at)"
        " VALUES ('conv_old', 'C', 'n', 'web', 's', 'open', 'live', 't', 't')"
    )
    raw.commit()
    raw.close()
    db = Database(path)
    assert schema_version(db) == SCHEMA_VERSION and Repo(db).get_conversation("conv_old") is not None
    db.close()


def test_database_url_is_a_secret_and_selects_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(database_url="postgresql://u:pw@db.example.invalid/x", _env_file=None)  # type: ignore[call-arg]
    assert "pw" not in repr(settings) and "pw" not in str(settings.model_dump())
    opened: list[str] = []
    options: list[dict[str, object]] = []

    class Fake:
        def __init__(self, url: str, **kwargs: object) -> None:
            opened.append(url)
            options.append(kwargs)

    monkeypatch.setattr("batondesk.store.postgres.PostgresDatabase", Fake)
    assert isinstance(open_database(settings), Fake) and opened == ["postgresql://u:pw@db.example.invalid/x"]
    assert options == [{"wait_s": settings.database_wait_seconds}]


def test_placeholder_translation_for_postgres() -> None:
    from batondesk.store.postgres import PostgresDatabase, to_postgres

    assert to_postgres("SELECT * FROM t WHERE a = ? AND b LIKE '50%' LIMIT ?") == "SELECT * FROM t WHERE a = %s AND b LIKE '50%%' LIMIT %s"
    with pytest.raises(ValueError, match="스키마 이름"):
        PostgresDatabase("postgresql://unused.invalid/x", schema="x; DROP SCHEMA public")


def test_review_marks_are_replaced_cleared_and_deleted_with_the_conversation(db: Store) -> None:
    repo = Repo(db)
    cid = repo.create_conversation(customer_id="C-1001", customer_name="김하늘", channel="web", sandbox_id="s", source="live")["id"]
    assert repo.review_marks([(cid, 1)]) == {}
    repo.set_review_mark(cid, 1, "checked", "봤음")
    repo.set_review_mark(cid, 1, "fixed", "고침")
    assert repo.review_marks([(cid, 1), (cid, 2)]) == {
        (cid, 1): {"status": "fixed", "note": "고침", "updated_at": repo.review_marks([(cid, 1)])[(cid, 1)]["updated_at"]}
    }
    with pytest.raises(ValueError):
        repo.set_review_mark(cid, 1, "done")
    repo.set_review_mark(cid, 1, None)
    assert repo.review_marks([(cid, 1)]) == {}
    repo.set_review_mark(cid, 2, "no_action")
    repo.delete_conversation(cid)
    assert repo.review_marks([(cid, 2)]) == {}
