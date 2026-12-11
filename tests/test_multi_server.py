"""서버 두 대가 저장소 하나를 나눠 쓸 때.

서버마다 따로 연 연결(SQLite 는 같은 파일, Postgres 는 같은 스키마)로 서비스 두 개를 만들고, 한쪽에서 한 일이
다른 쪽에서 보이는지와 동시에 쓸 때 하나도 잃지 않는지를 본다. 맨 아래 시험은 실제로 프로세스 두 개를 띄운다.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import httpx
import pytest

from batondesk import accounts
from batondesk.llm.base import LLMRequest, LLMResponse
from batondesk.llm.scripted import QueueLLM, agent_payload, fake_final, fake_respond, fake_response
from batondesk.service import ServiceError, SupportService
from batondesk.settings import REPO_ROOT, Settings
from batondesk.store.db import Database, Store

from .conftest import PG_URL, needs_postgres

SUPPORTED = {"claims": [{"claim": "c", "label": "supported", "evidence_ids": ["T1"], "reason": "일치"}]}
PENDING = {"status": "pending", "customer_signal": "none", "reason": "확인 대기", "confirmation_quote": "", "confidence": "high"}
RESOLVED = {"status": "resolved", "customer_signal": "none", "reason": "처리함", "confirmation_quote": "", "confidence": "high"}
VISITOR = "visitor-1"


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=needs_postgres)])
def open_store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Callable[[], Store]]:
    """부를 때마다 같은 데이터베이스에 새 연결을 여는 함수. 서버 한 대가 연결 하나(Postgres 는 풀 하나)를 갖는 것과 같다."""
    opened: list[Store] = []
    if request.param == "sqlite":
        path = tmp_path / "shared.sqlite3"

        def connect() -> Store:
            opened.append(Database(path))
            return opened[-1]

        yield connect
        for store in opened:
            store.close()
        return

    import psycopg

    from batondesk.store.postgres import PostgresDatabase

    assert PG_URL
    schema = f"t_{secrets.token_hex(6)}"
    with psycopg.connect(PG_URL, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")

    def connect_pg() -> Store:
        opened.append(PostgresDatabase(PG_URL, schema=schema, pool_max=4))
        return opened[-1]

    try:
        yield connect_pg
    finally:
        for store in opened:
            store.close()
        with psycopg.connect(PG_URL, autocommit=True) as admin:
            admin.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.fixture
async def servers(open_store: Callable[[], Store], settings: Settings) -> AsyncIterator[tuple[SupportService, SupportService]]:
    pair = (SupportService(settings, llm=QueueLLM(), db=open_store()), SupportService(settings, llm=QueueLLM(), db=open_store()))
    for server in pair:
        server.resolution_inline = True
    yield pair
    for server in pair:
        await server.aclose()


def llm_of(server: SupportService) -> QueueLLM:
    inner = server.llm.inner  # type: ignore[union-attr]
    assert isinstance(inner, QueueLLM)
    return inner


async def test_confirmation_code_issued_on_one_server_is_honoured_on_the_other(servers: tuple[SupportService, SupportService]) -> None:
    a, b = servers
    conv = a.create_conversation("C-1002", sandbox_id=VISITOR)
    llm_of(a).push(
        fake_response(tool_calls=[("check_cancellation", {"order_id": "BM-24022"})]),
        fake_respond(agent_payload("취소하면 74,000원이 환불됩니다. 취소할까요?", citations=["T1"])),
        fake_final(SUPPORTED),
        fake_final(PENDING),
    )
    first = await a.handle_customer_message(conv["id"], "BM-24022 주문 취소해 주세요")
    assert first["turn"]["outcome"] == "answered"
    assert b.commerce_store.sandbox(VISITOR).orders["BM-24022"]["status"] == "paid"

    # 두 번째 메시지는 다른 서버가 받는다. 대화·근거·확인 코드를 저장소에서 읽어 이어 간다.
    code = next(iter(b.repo.get_conversation(conv["id"])["pending"]))
    llm_of(b).push(
        fake_response(tool_calls=[("execute_confirmed_action", {"confirmation_code": code})]),
        fake_respond(agent_payload("취소했습니다.", citations=["T1"])),
        fake_final(SUPPORTED),
        fake_final(RESOLVED),
    )
    second = await b.handle_customer_message(conv["id"], "네, 취소해 주세요")
    assert second["turn"]["outcome"] == "answered"

    for server in servers:
        sandbox = server.commerce_store.sandbox(VISITOR)
        assert sandbox.orders["BM-24022"]["status"] == "cancelled"
        assert sandbox.audit == [{"action": "cancel", "order_id": "BM-24022", "refund": 74000}]
    assert [m["role"] for m in a.repo.messages(conv["id"])] == ["customer", "ai", "customer", "ai"]
    # 다른 방문자의 샌드박스는 그대로다.
    assert a.commerce_store.sandbox("visitor-2").orders["BM-24022"]["status"] == "paid"


class GatedLLM(QueueLLM):
    """첫 호출에서 멈춰 서서, 턴이 도는 중인 상태를 만들어 준다."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.entered.set()
        await self.gate.wait()
        return await super().complete(request)


async def test_two_messages_for_one_conversation_run_one_after_the_other(open_store: Callable[[], Store], settings: Settings) -> None:
    slow, other = GatedLLM(), QueueLLM()
    a = SupportService(settings, llm=slow, db=open_store())
    b = SupportService(settings, llm=other, db=open_store())
    a.resolution_inline = b.resolution_inline = True
    try:
        conv = a.create_conversation("C-1002", sandbox_id=VISITOR)
        slow.push(
            fake_response(tool_calls=[("check_cancellation", {"order_id": "BM-24022"})]),
            fake_respond(agent_payload("취소하면 74,000원이 환불됩니다. 취소할까요?", citations=["T1"])),
            fake_final(SUPPORTED),
            fake_final(PENDING),
        )
        first = asyncio.create_task(a.handle_customer_message(conv["id"], "BM-24022 주문 취소해 주세요"))
        await slow.entered.wait()

        # 앞선 턴이 모델을 기다리는 동안 같은 대화의 다음 메시지가 다른 서버로 온다.
        other.push(
            lambda request: fake_response(
                tool_calls=[("execute_confirmed_action", {"confirmation_code": next(iter(b.repo.get_conversation(conv["id"])["pending"]))})]
            ),
            fake_respond(agent_payload("취소했습니다.", citations=["T1"])),
            fake_final(SUPPORTED),
            fake_final(RESOLVED),
        )
        second = asyncio.create_task(b.handle_customer_message(conv["id"], "네, 취소해 주세요"))
        await asyncio.sleep(0.3)
        # 기다리는 쪽은 아직 아무것도 적지 않았고 모델도 부르지 않았다.
        assert not second.done() and other.requests == []
        assert [m["role"] for m in b.repo.messages(conv["id"])] == ["customer"]

        slow.gate.set()
        assert (await first)["turn"]["outcome"] == "answered"
        done = await second
        assert done["turn"]["outcome"] == "answered" and done["conversation"]["turn_count"] == 2
        # 뒤 턴은 앞 턴이 남긴 답과 확인 코드를 읽고 시작했다.
        assert "취소할까요?" in str(other.requests[0].messages)
        assert [(m["role"], m["text"][:6]) for m in a.repo.messages(conv["id"])] == [
            ("customer", "BM-240"),
            ("ai", "취소하면 7"),
            ("customer", "네, 취소해"),
            ("ai", "취소했습니다"),
        ]
        assert a.commerce_store.sandbox(VISITOR).audit == [{"action": "cancel", "order_id": "BM-24022", "refund": 74000}]
    finally:
        await a.aclose()
        await b.aclose()


async def test_waiting_for_a_running_turn_gives_up_with_409_and_a_dead_servers_lock_expires(
    open_store: Callable[[], Store], settings: Settings
) -> None:
    settings.turn_wait_seconds = 0.3
    slow, other = GatedLLM(), QueueLLM()
    a = SupportService(settings, llm=slow, db=open_store())
    b = SupportService(settings, llm=other, db=open_store())
    a.resolution_inline = b.resolution_inline = True
    try:
        conv = a.create_conversation("C-1002", sandbox_id=VISITOR)
        slow.push(fake_respond(agent_payload("무엇을 도와드릴까요?", action="ask")), fake_final(PENDING))
        first = asyncio.create_task(a.handle_customer_message(conv["id"], "안녕하세요"))
        await slow.entered.wait()
        with pytest.raises(ServiceError) as refused:
            await b.handle_customer_message(conv["id"], "저기요")
        assert (refused.value.status_code, refused.value.code) == (409, "turn_in_progress")
        assert [m["text"] for m in b.repo.messages(conv["id"])] == ["안녕하세요"]
        slow.gate.set()
        await first
        assert b.db.all("SELECT * FROM turn_locks") == []

        # 턴을 맡은 서버가 죽어 잠금이 남았다. 기한이 지나면 다음 메시지가 가져간다.
        assert b.repo.acquire_turn(conv["id"], "dead-server", expires_at="2000-01-01T00:00:00.000+00:00")
        other.push(fake_respond(agent_payload("네, 말씀해 주세요.", action="ask")), fake_final(PENDING))
        assert (await b.handle_customer_message(conv["id"], "저기요"))["conversation"]["turn_count"] == 2
    finally:
        await a.aclose()
        await b.aclose()


async def test_order_system_api_shares_fault_and_reset_across_servers(servers: tuple[SupportService, SupportService]) -> None:
    a, b = servers
    headers = {"X-Sandbox-Id": VISITOR, "X-Customer-Id": "C-1002"}
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=a.commerce_app), base_url="http://a", headers=headers) as on_a,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=b.commerce_app), base_url="http://b", headers=headers) as on_b,
    ):
        assert (await on_a.put("/sandbox/fault", json={"mode": "flaky"})).json() == {"fault": "flaky"}
        # '한 번 실패'는 두 서버를 합쳐 한 번이다.
        assert (await on_b.get("/orders/BM-24022")).status_code == 500
        assert (await on_a.get("/orders/BM-24022")).status_code == 200
        assert (await on_b.get("/sandbox")).json()["fault"] == "flaky"

        assert (await on_a.put("/sandbox/fault", json={"mode": "none"})).status_code == 200
        assert (await on_b.post("/orders/BM-24022/cancel", json={"dry_run": False})).json()["executed"] is True
        assert (await on_a.get("/orders/BM-24022")).json()["status"] == "cancelled"

        assert (await on_a.post("/sandbox/reset", json={"fixed_now": "2026-11-20T10:00:00+09:00"})).status_code == 200
        seen = (await on_b.get("/sandbox")).json()
        assert seen["orders"]["BM-24022"]["status"] == "paid" and seen["audit"] == [] and seen["clock_fixed"] is True


def test_same_order_cancelled_from_two_servers_at_once_executes_once(servers: tuple[SupportService, SupportService]) -> None:
    barrier = threading.Barrier(2)
    results: list[dict[str, object]] = []

    def cancel(server: SupportService) -> None:
        sandbox = server.commerce_store.sandbox(VISITOR)  # 둘 다 "결제완료"인 상태를 읽은 뒤에 시작한다
        barrier.wait()
        results.append(sandbox.cancel(sandbox.orders["BM-24022"], dry_run=False))

    threads = [threading.Thread(target=cancel, args=(server,)) for server in servers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(bool(r.get("executed")) for r in results) == [False, True]
    assert servers[0].commerce_store.sandbox(VISITOR).audit == [{"action": "cancel", "order_id": "BM-24022", "refund": 74000}]


def test_changes_to_different_orders_from_two_servers_are_both_kept(servers: tuple[SupportService, SupportService]) -> None:
    a, b = servers
    seed = a.commerce_store.sandbox(VISITOR)
    cancellable = [o["order_id"] for o in seed.orders.values() if seed.cancel(o, dry_run=True)["allowed"]]
    assert len(cancellable) >= 2
    barrier = threading.Barrier(2)

    def cancel(server: SupportService, order_id: str) -> None:
        sandbox = server.commerce_store.sandbox(VISITOR)
        barrier.wait()
        sandbox.cancel(sandbox.orders[order_id], dry_run=False)

    threads = [threading.Thread(target=cancel, args=pair) for pair in ((a, cancellable[0]), (b, cancellable[1]))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    after = b.commerce_store.sandbox(VISITOR)
    assert {after.orders[cancellable[0]]["status"], after.orders[cancellable[1]]["status"]} == {"cancelled"}
    assert sorted(entry["order_id"] for entry in after.audit) == sorted(cancellable[:2])


def test_rate_limit_and_spend_are_counted_across_servers(servers: tuple[SupportService, SupportService]) -> None:
    a, b = servers

    def work(server: SupportService) -> None:
        for _ in range(25):
            server.repo.hit_rate("203.0.113.9")
            server.repo.add_spend(0.01)

    threads = [threading.Thread(target=work, args=(server,)) for server in servers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert a.repo.hit_rate("203.0.113.9") == 51
    spend = b.repo.spend_today()
    assert spend["calls"] == 50 and spend["usd"] == pytest.approx(0.5)


class LiveQueueLLM(QueueLLM):
    engine = "anthropic"  # 요청 한도와 비용 상한은 실제 모델 모드에서만 건다


async def test_hourly_limit_and_daily_cap_hold_when_requests_alternate_between_servers(
    open_store: Callable[[], Store], settings: Settings
) -> None:
    limited = settings.model_copy(update={"rate_limit_per_hour": 3, "daily_usd_cap": 1.0})
    pair = [SupportService(limited, llm=LiveQueueLLM(), db=open_store()) for _ in range(2)]
    conv = pair[0].create_conversation("C-1002", sandbox_id=VISITOR)
    try:
        for turn in range(3):
            server = pair[turn % 2]
            server.resolution_inline = True
            llm_of(server).push(fake_respond(agent_payload("안내드립니다.", citations=["K1"])), fake_final(SUPPORTED), fake_final(PENDING))
            await server.handle_customer_message(conv["id"], "반품 배송비 얼마예요?", client_key="203.0.113.9")
        with pytest.raises(ServiceError) as refused:
            await pair[1].handle_customer_message(conv["id"], "하나만 더요", client_key="203.0.113.9")
        assert refused.value.code == "rate_limited"
        # 한 서버가 쓴 비용이 다른 서버의 상한 검사에 잡힌다.
        pair[0].repo.add_spend(1.0)
        with pytest.raises(ServiceError) as capped:
            await pair[1].handle_customer_message(conv["id"], "하나만 더요", client_key="198.51.100.7")
        assert capped.value.code == "budget_exhausted"
    finally:
        for server in pair:
            await server.aclose()


def test_unused_sandbox_rows_are_pruned_but_those_of_kept_conversations_stay(servers: tuple[SupportService, SupportService]) -> None:
    a, b = servers
    a.create_conversation("C-1002", sandbox_id=VISITOR)
    for sandbox_id in (VISITOR, "visitor-gone"):
        a.commerce_store.sandbox(sandbox_id).set_fault("slow")
    assert b.commerce_store.prune("9999-01-01T00:00:00.000+00:00") == 1
    assert b.commerce_store.sandbox(VISITOR).fault == "slow"
    assert b.commerce_store.sandbox("visitor-gone").fault == "none"


def test_login_made_on_one_server_is_valid_on_the_other_and_ends_everywhere(servers: tuple[SupportService, SupportService]) -> None:
    a, b = servers
    account = a.repo.create_account(
        account_id=accounts.new_account_id(), username="minji", password_hash=accounts.hash_password("a long password"),
        role="agent", display_name="민지",
    )  # fmt: skip
    assert account is not None
    assert b.repo.create_account(account_id="other", username="minji", password_hash="x", role="admin", display_name="x") is None, (
        "다른 서버에서 같은 아이디로 또 만들 수 없다"
    )
    a.repo.create_session("session-hash", account["id"], "2999-01-01T00:00:00.000+00:00")
    seen = b.repo.session_account("session-hash")
    assert seen is not None and seen["username"] == "minji" and seen["role"] == "agent"
    # B 에서 계정을 끄면 A 가 받아 둔 로그인도 바로 끊긴다. 서버 메모리에 세션을 두지 않기 때문이다.
    b.repo.update_account(account["id"], disabled=1)
    assert a.repo.session_account("session-hash") is None
    b.repo.update_account(account["id"], disabled=0)
    b.repo.delete_session("session-hash")
    assert a.repo.session_account("session-hash") is None
    a.audit(actor_id=account["id"], actor="minji", role="agent", action="handoff.claimed", target="ho_1")
    assert [e["action"] for e in b.repo.audit_log(actor="minji")] == ["handoff.claimed"]


# ---- 실제 프로세스 두 개 -------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_two_server_processes_share_conversations_and_order_state(tmp_path: Path) -> None:
    """`batondesk serve` 두 개를 같은 SQLite 파일로 띄우고, 요청을 번갈아 보낸다(규칙 엔진, 모델 호출 없음)."""
    env = {
        **os.environ,
        "BATONDESK_LLM_MODE": "scripted",
        "BATONDESK_LOAD_RECORDINGS": "false",
        "BATONDESK_DB_PATH": str(tmp_path / "shared.sqlite3"),
    }
    env.pop("BATONDESK_DATABASE_URL", None)
    ports = [free_port(), free_port()]
    cli = Path(sys.executable).parent / "batondesk"
    procs = [
        subprocess.Popen(
            [str(cli), "serve", "--port", str(port)], env=env, cwd=REPO_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        for port in ports
    ]
    try:
        bases = [f"http://127.0.0.1:{port}" for port in ports]
        deadline = time.monotonic() + 60
        for base in bases:
            while True:
                try:
                    if httpx.get(f"{base}/healthz", timeout=2).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                assert time.monotonic() < deadline, "서버가 뜨지 않았습니다"
                time.sleep(0.3)

        with httpx.Client(timeout=30) as visitor:  # 로그인 쿠키를 두 서버에 같이 보낸다
            a, b = bases
            # A 에서 만든 계정과 로그인 세션을 B 가 그대로 알아본다(둘 다 저장소에 있다).
            joined = visitor.post(f"{a}/v1/auth/trial", json={"customer_id": "C-1002"})
            assert joined.status_code == 200, joined.text
            assert visitor.get(f"{b}/v1/auth/me").json()["account"]["username"] == joined.json()["account"]["username"]
            created = visitor.post(f"{a}/v1/conversations", json={})
            assert created.status_code == 200, created.text
            conversation_id = created.json()["id"]

            sent = visitor.post(f"{b}/v1/conversations/{conversation_id}/messages", json={"text": "반품 배송비 얼마예요?"})
            assert sent.status_code == 200, sent.text
            seen = visitor.get(f"{a}/v1/conversations/{conversation_id}").json()
            assert [m["role"] for m in seen["messages"]] == ["customer", "ai"]

            assert visitor.put(f"{a}/v1/demo/fault", json={"mode": "error"}).json() == {"fault": "error"}
            assert visitor.get(f"{b}/v1/demo/sandbox").json()["fault"] == "error"
            failing = visitor.post(f"{b}/v1/conversations/{conversation_id}/messages", json={"text": "BM-24022 주문 어디쯤이에요?"}).json()
            # A 에서 켠 장애가 B 의 도구 호출에 걸리고, B 가 만든 인계 건을 A 가 본다.
            assert failing["handoff"]["reason"] == "tool_failure"
            assert visitor.get(f"{a}/v1/conversations/{conversation_id}").json()["status"] == "handed_off"
    finally:
        for proc in procs:
            proc.terminate()
        for proc in procs:
            proc.wait(timeout=20)
