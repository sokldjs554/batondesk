"""Stored AI replies per involved conversation, including direct handoffs."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from batondesk.obs.metrics import compute_metrics
from batondesk.store.db import Database
from batondesk.store.repo import Repo


@pytest.fixture
def repo() -> Iterator[Repo]:
    db = Database(":memory:")
    yield Repo(db)
    db.close()


def _conversation(repo: Repo, *, source: str = "live", turns: int = 0, replies: int = 0) -> str:
    conversation = repo.create_conversation(customer_id="C-1001", customer_name="고객", channel="web", sandbox_id="test", source=source)
    cid = str(conversation["id"])
    repo.update_conversation(cid, turn_count=turns)
    for index in range(replies):
        repo.add_message(cid, "ai", f"답변 {index + 1}")
    return cid


def _handoff(repo: Repo, cid: str) -> str:
    handoff = repo.create_handoff(
        conversation_id=cid, turn_seq=0, reason="customer_request", source="customer", summary="상담원 연결 요청", snapshot={}
    )
    return str(handoff["id"])


@pytest.mark.parametrize("empty_conversations", [0, 1])
def test_no_involved_conversations_has_no_response_average(repo: Repo, empty_conversations: int) -> None:
    # An untouched conversation must not turn an undefined 0/0 into an average of zero.
    for _ in range(empty_conversations):
        _conversation(repo)

    metrics = compute_metrics(repo)

    assert metrics.get("responses") == {"total": 0, "conversations": 0, "per_conversation": None}
    assert metrics["conversations"]["ai_involved"] == 0


def test_direct_handoff_without_ai_reply_has_zero_average_in_api(client: TestClient) -> None:
    started = client.post("/v1/conversations", json={"customer_id": "C-1001"})
    assert started.status_code == 200
    cid = started.json()["id"]
    handed = client.post(f"/v1/conversations/{cid}/handoff")
    assert handed.status_code == 200
    assert handed.json()["conversation"]["turn_count"] == 0

    response = client.get("/v1/metrics/summary")

    assert response.status_code == 200
    metrics = response.json()
    assert metrics.get("responses") == {"total": 0, "conversations": 1, "per_conversation": 0.0}
    assert metrics["conversations"]["ai_involved"] == 1
    assert metrics["handoff"]["rate"] == 1.0


def test_response_count_uses_stored_ai_messages_instead_of_turn_count(repo: Repo) -> None:
    cid = _conversation(repo, turns=4, replies=3)
    for role in ("customer", "customer", "agent", "system"):
        repo.add_message(cid, role, "응답 수에서 제외할 메시지")

    metrics = compute_metrics(repo, "live")

    assert metrics.get("responses") == {"total": 3, "conversations": 1, "per_conversation": 3.0}


def test_eleven_responses_across_eight_involved_conversations_rounds_to_two_places(repo: Repo) -> None:
    for replies in (3, 2, 2, 1, 1, 1, 1):
        _conversation(repo, turns=replies, replies=replies)
    _handoff(repo, _conversation(repo))
    _conversation(repo)  # The ninth conversation has no turns or handoff.

    metrics = compute_metrics(repo)

    assert metrics.get("responses") == {"total": 11, "conversations": 8, "per_conversation": 1.38}
    assert metrics["conversations"]["total"] == 9
    assert metrics["conversations"]["ai_involved"] == 8


def test_multiple_replies_and_handoffs_do_not_duplicate_conversations(repo: Repo) -> None:
    answered = _conversation(repo, turns=3, replies=3)
    direct = _conversation(repo)
    for cid in (answered, direct):
        first = _handoff(repo, cid)
        repo.update_handoff(first, status="resolved")
        _handoff(repo, cid)
    repo.update_conversation(answered, status="closed")

    metrics = compute_metrics(repo)

    assert metrics.get("responses") == {"total": 3, "conversations": 2, "per_conversation": 1.5}
    assert metrics["conversations"]["ai_involved"] == 2
    assert metrics["handoff"]["conversations"] == 2


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (None, {"total": 7, "conversations": 4, "per_conversation": 1.75}),
        ("", {"total": 7, "conversations": 4, "per_conversation": 1.75}),
        ("live", {"total": 2, "conversations": 2, "per_conversation": 1.0}),
        ("recorded", {"total": 4, "conversations": 1, "per_conversation": 4.0}),
        ("rule-engine", {"total": 1, "conversations": 1, "per_conversation": 1.0}),
        ("missing", {"total": 0, "conversations": 0, "per_conversation": None}),
    ],
)
def test_source_filter_applies_to_both_response_counts(repo: Repo, source: str | None, expected: dict[str, int | float | None]) -> None:
    _conversation(repo, source="live", turns=2, replies=2)
    _handoff(repo, _conversation(repo, source="live"))
    _conversation(repo, source="recorded", turns=4, replies=4)
    _conversation(repo, source="rule-engine", turns=1, replies=1)
    _conversation(repo, source="live")
    _conversation(repo, source="recorded")

    metrics = compute_metrics(repo, source)

    assert metrics.get("responses") == expected
    assert metrics["conversations"]["ai_involved"] == expected["conversations"]
    assert metrics["source"] == (source or "all")
