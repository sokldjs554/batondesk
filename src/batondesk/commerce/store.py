"""예시 주문 시스템의 저장소.

실제 주문 시스템이 아니다. data/commerce/orders.json 의 가상 주문에서 시작하고,
취소·반품 접수 같은 쓰기 동작은 샌드박스의 상태만 바꾼다.

샌드박스: 방문자마다 하나씩 쓰고, 평가는 문항·반복마다 새 샌드박스를 만들어 앞선 실행이 남긴
상태(취소된 주문 등)가 다음 문항의 채점에 섞이지 않게 한다.

상태를 두는 곳은 둘 중 하나다.
- 메모리(기본값): 이 모듈만 따로 쓸 때. 프로세스가 끝나면 사라진다.
- 저장소(`CommerceStore(seed, db=...)`, 서버가 쓰는 방식): `commerce_sandboxes` 표에 샌드박스마다 한 줄.
  서버가 여러 대여도 같은 상태를 보고, 쓰기는 샌드박스별 잠금 안에서 "다시 읽기 → 바꾸기 → 저장"으로 한다.
"""

from __future__ import annotations

import copy
import json
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from batondesk.clock import now_kst
from batondesk.commerce import policy

if TYPE_CHECKING:
    from batondesk.store.db import Store

FaultMode = Literal["none", "timeout", "error", "flaky", "slow"]
FAULT_MODES: tuple[str, ...] = ("none", "timeout", "error", "flaky", "slow")

STATUS_LABEL = {
    "awaiting_payment": "입금대기",
    "paid": "결제완료",
    "preparing": "상품준비중",
    "shipping": "배송중",
    "delivered": "배송완료",
    "cancelled": "취소완료",
    "return_requested": "반품접수",
}
# 주문 목록에 적는 품목 분류의 이름. 지식 문서가 쓰는 말과 같게 둔다("주문제작 상품", "신선식품").
ITEM_CATEGORY_LABEL = {
    "general": "일반",
    "electronics": "전자제품",
    "custom": "주문제작",
    "fresh": "신선식품",
    "furniture": "가구",
    "cosmetic": "화장품",
}
PAYMENT_LABEL = {
    "card": "신용카드",
    "easy_pay": "간편결제",
    "bank_transfer": "실시간 계좌이체",
    "virtual_account": "무통장입금",
}
MAX_SANDBOXES = 300


class SandboxRows:
    """저장소의 `commerce_sandboxes` 표. 샌드박스 하나가 한 줄이고, 줄이 없으면 처음 상태다."""

    def __init__(self, db: Store) -> None:
        self.db = db

    def load(self, sandbox_id: str) -> dict[str, Any] | None:
        row = self.db.one("SELECT state_json FROM commerce_sandboxes WHERE sandbox_id = ?", (sandbox_id,))
        return row["state"] if row else None

    @contextmanager
    def locked(self, sandbox_id: str) -> Iterator[tuple[dict[str, Any] | None, Callable[[dict[str, Any]], None]]]:
        """샌드박스를 잠그고 (지금 상태, 저장 함수)를 준다. 다른 서버의 쓰기는 이 트랜잭션이 끝날 때까지 기다린다."""
        from batondesk.store.db import decode_row, dumps, utcnow

        with self.db.tx() as tx:
            self.db.lock_key(tx, f"commerce_sandbox:{sandbox_id}")
            row = tx.execute("SELECT state_json FROM commerce_sandboxes WHERE sandbox_id = ?", (sandbox_id,)).fetchone()
            state = decode_row(row, ["state_json"])["state"] if row is not None else None

            def save(new_state: dict[str, Any]) -> None:
                tx.execute(
                    "INSERT INTO commerce_sandboxes (sandbox_id, state_json, updated_at) VALUES (?, ?, ?)"
                    " ON CONFLICT(sandbox_id) DO UPDATE SET state_json = excluded.state_json, updated_at = excluded.updated_at",
                    (sandbox_id, dumps(new_state), utcnow()),
                )

            yield state, save

    def save(self, sandbox_id: str, state: dict[str, Any]) -> None:
        with self.locked(sandbox_id) as (_, save):
            save(state)

    def delete(self, sandbox_id: str) -> None:
        self.db.execute("DELETE FROM commerce_sandboxes WHERE sandbox_id = ?", (sandbox_id,))

    def prune(self, before: str) -> int:
        """오래 바뀌지 않았고 남아 있는 대화가 쓰지 않는 샌드박스를 지운다."""
        return self.db.execute(
            "DELETE FROM commerce_sandboxes WHERE updated_at < ? AND sandbox_id NOT IN (SELECT sandbox_id FROM conversations)", (before,)
        )


class Sandbox:
    def __init__(
        self,
        seed: dict[str, Any],
        fixed_now: datetime | None = None,
        *,
        sandbox_id: str = "demo",
        rows: SandboxRows | None = None,
        state: dict[str, Any] | None = None,
    ) -> None:
        self._seed = seed
        self.sandbox_id = sandbox_id
        self._rows = rows
        self.customers: dict[str, dict[str, Any]] = {c["customer_id"]: copy.deepcopy(c) for c in seed["customers"]}
        self.lock = threading.RLock()
        self._depth = 0
        self._apply(
            state
            or {
                "changed_orders": {},
                "fixed_now": fixed_now.isoformat() if fixed_now else None,
                "fault": "none",
                "flaky_failures_left": 1,
                "audit": [],
            }
        )

    # ---- 상태 ----------------------------------------------------------------

    def _apply(self, state: dict[str, Any]) -> None:
        self.orders: dict[str, dict[str, Any]] = {o["order_id"]: copy.deepcopy(o) for o in self._seed["orders"]}
        self.orders.update(copy.deepcopy(state["changed_orders"]))
        self._changed: set[str] = set(state["changed_orders"])
        self.fixed_now = datetime.fromisoformat(state["fixed_now"]) if state["fixed_now"] else None
        self._fault: FaultMode = state["fault"]
        self.flaky_failures_left: int = state["flaky_failures_left"]
        self.audit: list[dict[str, Any]] = list(state["audit"])

    def state(self) -> dict[str, Any]:
        """저장하는 모양. 주문은 처음 자료(seed)에서 바뀐 것만 담는다."""
        return {
            "changed_orders": {order_id: self.orders[order_id] for order_id in sorted(self._changed)},
            "fixed_now": self.fixed_now.isoformat() if self.fixed_now else None,
            "fault": self._fault,
            "flaky_failures_left": self.flaky_failures_left,
            "audit": self.audit,
        }

    @contextmanager
    def mutate(self) -> Iterator[None]:
        """상태를 바꾸는 구간. 저장소를 쓰면 샌드박스를 잠그고 최신 상태를 다시 읽은 뒤, 끝날 때 저장한다."""
        with self.lock:
            if self._rows is None or self._depth:
                yield
                return
            with self._rows.locked(self.sandbox_id) as (state, save):
                if state is not None:
                    self._apply(state)
                before = json.dumps(self.state(), ensure_ascii=False, sort_keys=True)
                self._depth += 1
                try:
                    yield
                finally:
                    self._depth -= 1
                if json.dumps(self.state(), ensure_ascii=False, sort_keys=True) != before:
                    save(self.state())

    @property
    def fault(self) -> FaultMode:
        return self._fault

    @fault.setter
    def fault(self, mode: FaultMode) -> None:
        with self.mutate():
            self._fault = mode

    def set_fault(self, mode: FaultMode) -> None:
        """장애 방식을 바꾸고 '한 번 실패'(flaky) 횟수를 처음으로 돌린다."""
        with self.mutate():
            self._fault = mode
            self.flaky_failures_left = 1

    def take_flaky_failure(self) -> bool:
        """flaky 장애에서 남은 실패를 하나 쓴다. 썼으면 True(이번 요청은 실패시킨다)."""
        with self.mutate():
            if self.flaky_failures_left > 0:
                self.flaky_failures_left -= 1
                return True
            return False

    def now(self) -> datetime:
        return self.fixed_now or now_kst()

    def _at(self, days_ago: float | None) -> datetime | None:
        if days_ago is None:
            return None
        return self.now() - timedelta(days=float(days_ago))

    # ---- 조회 ----------------------------------------------------------------

    def delivered_at(self, order: dict[str, Any]) -> datetime | None:
        shipment = order.get("shipment")
        return self._at(shipment.get("delivered_days_ago")) if shipment else None

    def view(self, order: dict[str, Any]) -> dict[str, Any]:
        """날짜를 기준 시각에 맞춰 풀어낸, 바깥에 보여 주는 주문 모습."""
        placed = self._at(order["placed_days_ago"])
        assert placed is not None
        shipment = order.get("shipment")
        out: dict[str, Any] = {
            "order_id": order["order_id"],
            "status": order["status"],
            "status_label": STATUS_LABEL[order["status"]],
            "ordered_at": placed.strftime("%Y-%m-%d %H:%M"),
            "payment_method": PAYMENT_LABEL[order["payment_method"]],
            "items": [
                {
                    "item_id": i["item_id"],
                    "name": i["name"],
                    "category": i.get("category", "general"),
                    "qty": i["qty"],
                    "unit_price": i["unit_price"],
                }
                for i in order["items"]
            ],
            "items_total": policy.items_total(order),
            "shipping_fee": order.get("shipping_fee", 0),
            "remote_area_fee": order.get("remote_fee", 0),
            "discount": order.get("discount", 0),
            "paid_total": policy.paid_total(order),
        }
        if order["status"] == "awaiting_payment":
            out["payment_due_at"] = (placed + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M")
        if shipment:
            shipped = self._at(shipment.get("shipped_days_ago"))
            delivered = self._at(shipment.get("delivered_days_ago"))
            out["shipment"] = {
                "carrier": shipment["carrier"],
                "tracking_no": shipment["tracking_no"],
                "shipped_at": shipped.strftime("%Y-%m-%d") if shipped else None,
                "delivered_at": delivered.strftime("%Y-%m-%d") if delivered else None,
            }
        if order.get("refund"):
            refund = order["refund"]
            processed = self._at(refund.get("processed_days_ago"))
            out["refund"] = {
                "amount": refund["amount"],
                "method": PAYMENT_LABEL.get(refund["method"], refund["method"]),
                "processed_at": processed.strftime("%Y-%m-%d") if processed else None,
                "reason": refund.get("reason"),
            }
        if order.get("return_request"):
            rr = order["return_request"]
            requested = self._at(rr.get("requested_days_ago"))
            out["return_request"] = {
                "item_id": rr["item_id"],
                "reason": rr["reason"],
                "requested_at": requested.strftime("%Y-%m-%d") if requested else None,
                "pickup_status": rr.get("pickup_status"),
                "pickup_expected_at": (
                    (self.now() + timedelta(days=float(rr["pickup_expected_in_days"]))).strftime("%Y-%m-%d")
                    if rr.get("pickup_expected_in_days") is not None
                    else None
                ),
            }
        return out

    def shipment_view(self, order: dict[str, Any]) -> dict[str, Any]:
        shipment = order.get("shipment")
        if not shipment:
            return {
                "order_id": order["order_id"],
                "status": order["status"],
                "status_label": STATUS_LABEL[order["status"]],
                "shipped": False,
                "events": [],
            }
        events = []
        for e in shipment["events"]:
            at = self._at(e["days_ago"])
            assert at is not None
            events.append({"at": at.strftime("%Y-%m-%d %H:%M"), "status": e["status"], "location": e["location"]})
        last = self._at(shipment["events"][-1]["days_ago"]) if shipment["events"] else None
        return {
            "order_id": order["order_id"],
            "status": order["status"],
            "status_label": STATUS_LABEL[order["status"]],
            "shipped": True,
            "carrier": shipment["carrier"],
            "tracking_no": shipment["tracking_no"],
            "events": events,
            "last_event_at": last.strftime("%Y-%m-%d %H:%M") if last else None,
            "days_since_last_event": round((self.now() - last).total_seconds() / 86400, 1) if last else None,
        }

    # ---- 쓰기 ----------------------------------------------------------------

    def cancel(self, order: dict[str, Any], dry_run: bool) -> dict[str, Any]:
        with self.mutate():
            order = self.orders[order["order_id"]]  # 잠근 뒤의 최신 상태로 판단한다
            decision = policy.decide_cancel(order)
            result = {**decision.as_dict(), "order_id": order["order_id"], "dry_run": dry_run}
            if "payment_method" in result:
                result["payment_method"] = PAYMENT_LABEL.get(result["payment_method"], result["payment_method"])
            if decision.allowed and not dry_run:
                refund = int(decision.details["refund_amount"])
                order["status"] = "cancelled"
                order["cancelled_days_ago"] = 0
                if refund:
                    order["refund"] = {
                        "amount": refund,
                        "processed_days_ago": None,
                        "method": order["payment_method"],
                        "reason": "고객 취소",
                    }
                self._changed.add(order["order_id"])
                self.audit.append({"action": "cancel", "order_id": order["order_id"], "refund": refund})
                result["executed"] = True
            return result

    def request_return(self, order: dict[str, Any], item_id: str, reason: str, dry_run: bool) -> dict[str, Any]:
        with self.mutate():
            order = self.orders[order["order_id"]]  # 잠근 뒤의 최신 상태로 판단한다
            decision = policy.decide_return(order, item_id, reason, self.now(), self.delivered_at(order))  # type: ignore[arg-type]
            result = {**decision.as_dict(), "order_id": order["order_id"], "item_id": item_id, "dry_run": dry_run}
            if decision.allowed and not dry_run:
                if decision.details.get("needs_agent_review"):
                    # 금액을 시스템이 확정하지 못하는 건은 자동 접수하지 않는다.
                    result["executed"] = False
                    result["code"] = "needs_agent_review"
                    return result
                order["status"] = "return_requested"
                order["return_request"] = {
                    "item_id": item_id,
                    "reason": reason,
                    "requested_days_ago": 0,
                    "pickup_status": "회수 접수",
                    "pickup_expected_in_days": 2,
                }
                self._changed.add(order["order_id"])
                self.audit.append({"action": "return", "order_id": order["order_id"], "item_id": item_id, "reason": reason})
                result["executed"] = True
            return result

    def snapshot(self) -> dict[str, Any]:
        """채점용: 주문별 현재 상태."""
        return {oid: {"status": o["status"], "has_return_request": bool(o.get("return_request"))} for oid, o in self.orders.items()}


class CommerceStore:
    def __init__(self, seed_path: Path, db: Store | None = None) -> None:
        self._seed = json.loads(seed_path.read_text(encoding="utf-8"))
        self._sandboxes: OrderedDict[str, Sandbox] = OrderedDict()
        self._lock = threading.Lock()
        # db 가 있으면 상태를 저장소에 둔다. 샌드박스 객체는 부를 때마다 저장된 상태에서 새로 만든다.
        self._rows = SandboxRows(db) if db is not None else None
        # 새로 만드는 샌드박스의 시계. 테스트가 "오늘"을 고정할 때 쓴다(방문자마다 샌드박스가 따로 생기므로).
        self.default_fixed_now: datetime | None = None

    @property
    def shared(self) -> bool:
        """상태가 저장소에 있어 여러 서버가 함께 쓸 수 있는가."""
        return self._rows is not None

    def sandbox(self, sandbox_id: str = "demo") -> Sandbox:
        if self._rows is not None:
            state = self._rows.load(sandbox_id)
            return Sandbox(self._seed, fixed_now=self.default_fixed_now, sandbox_id=sandbox_id, rows=self._rows, state=state)
        with self._lock:
            sb = self._sandboxes.get(sandbox_id)
            if sb is None:
                sb = Sandbox(self._seed, fixed_now=self.default_fixed_now)
                self._sandboxes[sandbox_id] = sb
                while len(self._sandboxes) > MAX_SANDBOXES:
                    oldest = next(iter(self._sandboxes))
                    if oldest == "demo":
                        self._sandboxes.move_to_end("demo")
                        continue
                    self._sandboxes.pop(oldest)
            else:
                self._sandboxes.move_to_end(sandbox_id)
            return sb

    def reset(self, sandbox_id: str = "demo", fixed_now: datetime | None = None) -> Sandbox:
        if self._rows is not None:
            fresh = Sandbox(self._seed, fixed_now=fixed_now, sandbox_id=sandbox_id, rows=self._rows)
            self._rows.save(sandbox_id, fresh.state())
            return fresh
        with self._lock:
            sb = Sandbox(self._seed, fixed_now=fixed_now)
            self._sandboxes[sandbox_id] = sb
            return sb

    def drop(self, sandbox_id: str) -> None:
        if self._rows is not None:
            if sandbox_id != "demo":
                self._rows.delete(sandbox_id)
            return
        with self._lock:
            if sandbox_id != "demo":
                self._sandboxes.pop(sandbox_id, None)

    def prune(self, before: str) -> int:
        """이 시각(ISO 8601 UTC)보다 오래 바뀌지 않은 샌드박스를 지운다(저장소를 쓸 때만). 지운 수를 돌려준다."""
        return self._rows.prune(before) if self._rows is not None else 0

    @property
    def customers(self) -> list[dict[str, Any]]:
        return [dict(c) for c in self._seed["customers"]]
