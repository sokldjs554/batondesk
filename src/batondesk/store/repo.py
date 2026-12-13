"""저장소 접근 함수 모음. SQL은 여기에만 둔다."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Any

from batondesk.store.db import Store, dumps, utcnow

# 방문자에게 보이는 대화: 자기가 만든 것과 저장된 예시 기록. `{c}` 는 conversations 표의 이름이나 별칭이다.
VISIBLE_TO_OWNER = "({c}.owner_key = ? OR {c}.source = 'recorded')"


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


class Repo:
    def __init__(self, db: Store) -> None:
        self.db = db

    # ---- 대화 -----------------------------------------------------------------

    def create_conversation(
        self,
        *,
        customer_id: str,
        customer_name: str,
        channel: str,
        sandbox_id: str,
        source: str,
        meta: dict[str, Any] | None = None,
        conversation_id: str | None = None,
        created_at: str | None = None,
        owner_key: str | None = None,
    ) -> dict[str, Any]:
        cid = conversation_id or new_id("conv")
        now = created_at or utcnow()
        self.db.execute(
            "INSERT INTO conversations"
            " (id, customer_id, customer_name, channel, sandbox_id, status, source, created_at, updated_at, meta_json, owner_key)"
            " VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)",
            (cid, customer_id, customer_name, channel, sandbox_id, source, now, now, dumps(meta or {}), owner_key),
        )
        conv = self.get_conversation(cid)
        assert conv is not None
        return conv

    def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM conversations WHERE id = ?", (conversation_id,))

    def find_conversation_by_meta(self, channel: str, external_key: str) -> dict[str, Any] | None:
        return self.db.one(
            f"SELECT * FROM conversations WHERE channel = ? AND {self.db.json_text('meta_json', 'external_key')} = ?"
            " AND status != 'closed' ORDER BY created_at DESC LIMIT 1",
            (channel, external_key),
        )

    def list_conversations(
        self, *, status: str | None = None, source: str | None = None, limit: int = 50, owner_key: str | None = None
    ) -> list[dict[str, Any]]:
        """`owner_key` 를 주면 그 방문자가 만든 대화와 저장된 예시 기록만 돌려준다. 안 주면 전부다."""
        where, params = [], []
        if owner_key is not None:
            where.append(VISIBLE_TO_OWNER.format(c="conversations"))
            params.append(owner_key)
        if status:
            where.append("status = ?")
            params.append(status)
        if source:
            where.append("source = ?")
            params.append(source)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        return self.db.all(f"SELECT * FROM conversations {clause} ORDER BY updated_at DESC LIMIT ?", (*params, limit))

    def previous_conversation(self, *, customer_id: str, owner_key: str, exclude_id: str, since: str) -> dict[str, Any] | None:
        """같은 방문자가 같은 예시 고객으로 `since` 뒤에 쓴 다른 대화 가운데 가장 최근 것."""
        return self.db.one(
            "SELECT * FROM conversations WHERE customer_id = ? AND owner_key = ? AND id != ? AND source != 'recorded'"
            " AND updated_at >= ? ORDER BY updated_at DESC LIMIT 1",
            (customer_id, owner_key, exclude_id, since),
        )

    def update_conversation(self, conversation_id: str, **fields: Any) -> None:
        if not fields:
            return
        columns, params = [], []
        for key, value in fields.items():
            if key in ("evidence", "pending", "resolution", "meta"):
                columns.append(f"{key}_json = ?")
                params.append(dumps(value) if value is not None else None)
            else:
                columns.append(f"{key} = ?")
                params.append(value)
        columns.append("updated_at = ?")
        params.append(utcnow())
        self.db.execute(f"UPDATE conversations SET {', '.join(columns)} WHERE id = ?", (*params, conversation_id))

    # ---- 메시지 ---------------------------------------------------------------

    def add_message(
        self, conversation_id: str, role: str, text: str, payload: dict[str, Any] | None = None, created_at: str | None = None
    ) -> dict[str, Any]:
        with self.db.tx() as conn:
            # 번호는 "지금까지 가장 큰 번호 + 1" 이다. 서버가 여러 대여도 같은 번호가 두 번 나오지 않게 대화 줄을 먼저 잡는다.
            self.db.lock_conversation(conn, conversation_id)
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS next FROM messages WHERE conversation_id = ?", (conversation_id,)
            ).fetchone()
            seq = int(row["next"])
            now = created_at or utcnow()
            conn.execute(
                "INSERT INTO messages (conversation_id, seq, role, text, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (conversation_id, seq, role, text, dumps(payload or {}), now),
            )
            conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conversation_id))
        return {"seq": seq, "role": role, "text": text, "payload": payload or {}, "created_at": now}

    def messages(self, conversation_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
        return self.db.all(
            "SELECT seq, role, text, payload_json, created_at FROM messages WHERE conversation_id = ? AND seq > ? ORDER BY seq",
            (conversation_id, after_seq),
        )

    # ---- 턴 실행 기록 ----------------------------------------------------------

    def add_turn(self, conversation_id: str, turn_seq: int, record: dict[str, Any]) -> None:
        columns = (
            "started_at", "latency_ms", "outcome", "handoff_reason", "handoff_source", "grounding_verdict",
            "revisions", "blocked_count", "engine", "model", "prompt_id", "prompt_sha", "llm_calls",
            "input_tokens", "output_tokens", "cache_read_tokens", "cost_usd", "tool_calls", "tool_errors",
            "error", "kb_issue",
        )  # fmt: skip
        values = [record.get(c) for c in columns]
        self.db.execute(
            f"INSERT INTO turns (conversation_id, turn_seq, {', '.join(columns)}, detail_json)"
            f" VALUES (?, ?, {', '.join('?' for _ in columns)}, ?)",
            (conversation_id, turn_seq, *values, dumps(record.get("detail", {}))),
        )

    def turns(self, conversation_id: str) -> list[dict[str, Any]]:
        return self.db.all("SELECT * FROM turns WHERE conversation_id = ? ORDER BY turn_seq", (conversation_id,))

    # ---- 인계 -----------------------------------------------------------------

    def create_handoff(
        self,
        *,
        conversation_id: str,
        turn_seq: int,
        reason: str,
        source: str,
        summary: str,
        snapshot: dict[str, Any],
        handoff_id: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        hid = handoff_id or new_id("ho")
        self.db.execute(
            "INSERT INTO handoffs (id, conversation_id, turn_seq, reason, source, summary, status, created_at, snapshot_json)"
            " VALUES (?, ?, ?, ?, ?, ?, 'waiting', ?, ?)",
            (hid, conversation_id, turn_seq, reason, source, summary, created_at or utcnow(), dumps(snapshot)),
        )
        handoff = self.get_handoff(hid)
        assert handoff is not None
        return handoff

    def get_handoff(self, handoff_id: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM handoffs WHERE id = ?", (handoff_id,))

    def open_handoff_for(self, conversation_id: str) -> dict[str, Any] | None:
        return self.db.one(
            "SELECT * FROM handoffs WHERE conversation_id = ? AND status != 'resolved' ORDER BY created_at DESC LIMIT 1",
            (conversation_id,),
        )

    def latest_handoff_for(self, conversation_id: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM handoffs WHERE conversation_id = ? ORDER BY created_at DESC LIMIT 1", (conversation_id,))

    def list_handoffs(self, status: str | None = None, limit: int = 100, owner_key: str | None = None) -> list[dict[str, Any]]:
        where, params = [], []
        if owner_key is not None:
            where.append(VISIBLE_TO_OWNER.format(c="c"))
            params.append(owner_key)
        if status:
            where.append("h.status = ?")
            params.append(status)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        return self.db.all(
            f"SELECT h.* FROM handoffs h JOIN conversations c ON c.id = h.conversation_id {clause} ORDER BY h.created_at DESC LIMIT ?",
            (*params, limit),
        )

    def claim_handoff(self, handoff_id: str, agent_name: str) -> bool:
        """기다리는 인계 건을 맡는다. 확인과 변경을 한 문장으로 해서, 두 상담원이 동시에 눌러도 한 명만 맡는다."""
        changed = self.db.execute(
            "UPDATE handoffs SET status = 'assigned', assigned_to = ?, assigned_at = ? WHERE id = ? AND status = 'waiting'",
            (agent_name, utcnow(), handoff_id),
        )
        return changed == 1

    def update_handoff(self, handoff_id: str, **fields: Any) -> None:
        columns = ", ".join(f"{k} = ?" for k in fields)
        self.db.execute(f"UPDATE handoffs SET {columns} WHERE id = ?", (*fields.values(), handoff_id))

    # ---- 이벤트·한도 -----------------------------------------------------------

    def add_event(self, type_: str, conversation_id: str | None, data: dict[str, Any], ts: str | None = None) -> None:
        self.db.execute(
            "INSERT INTO events (ts, type, conversation_id, data_json) VALUES (?, ?, ?, ?)",
            (ts or utcnow(), type_, conversation_id, dumps(data)),
        )

    def events(self, type_: str | None = None, limit: int = 200, owner_key: str | None = None) -> list[dict[str, Any]]:
        """`owner_key` 를 주면 그 방문자가 만든 대화의 이벤트만 돌려준다(대화에 묶이지 않은 이벤트는 빠진다)."""
        where, params = [], []
        join = ""
        if owner_key is not None:
            join = "JOIN conversations c ON c.id = e.conversation_id"
            where.append("c.owner_key = ?")
            params.append(owner_key)
        if type_:
            where.append("e.type = ?")
            params.append(type_)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        return self.db.all(f"SELECT e.* FROM events e {join} {clause} ORDER BY e.id DESC LIMIT ?", (*params, limit))

    def claim_channel_message(self, channel: str, message_id: str) -> bool:
        """처음 받은 메시지면 기록하고 True. 이미 받은 메시지면 False(채널이 같은 콜백을 다시 보낸 것)."""
        inserted = self.db.execute(
            "INSERT INTO channel_receipts (channel, message_id, received_at) VALUES (?, ?, ?) ON CONFLICT (channel, message_id) DO NOTHING",
            (channel, message_id, utcnow()),
        )
        return inserted == 1

    def spend_today(self) -> dict[str, Any]:
        day = datetime.now(tz=UTC).strftime("%Y-%m-%d")
        row = self.db.one("SELECT usd, calls FROM budget WHERE day = ?", (day,))
        return {"day": day, "usd": float(row["usd"]) if row else 0.0, "calls": int(row["calls"]) if row else 0}

    def add_spend(self, usd: float) -> None:
        day = datetime.now(tz=UTC).strftime("%Y-%m-%d")
        self.db.execute(
            "INSERT INTO budget (day, usd, calls) VALUES (?, ?, 1)"
            " ON CONFLICT(day) DO UPDATE SET usd = budget.usd + excluded.usd, calls = budget.calls + 1",
            (day, usd),
        )

    def hit_rate(self, key: str) -> int:
        """이번 시간대의 호출 수를 1 올리고 올린 뒤의 값을 돌려준다."""
        hour = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H")
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO rate (key, hour, count) VALUES (?, ?, 1) ON CONFLICT(key, hour) DO UPDATE SET count = rate.count + 1",
                (key, hour),
            )
            row = conn.execute("SELECT count FROM rate WHERE key = ? AND hour = ?", (key, hour)).fetchone()
        return int(row["count"])

    # ---- 검토 대기열의 처리 상태 ---------------------------------------------------

    REVIEW_STATUSES = ("checked", "fixed", "no_action")

    def review_marks(self, keys: list[tuple[str, int]]) -> dict[tuple[str, int], dict[str, Any]]:
        """(대화 번호, 턴 번호)마다 남긴 처리 상태. 표시가 없는 턴은 들어 있지 않다."""
        if not keys:
            return {}
        wanted = set(keys)
        marks: dict[tuple[str, int], dict[str, Any]] = {}
        for conversation_id in {cid for cid, _ in keys}:
            for row in self.db.all("SELECT * FROM review_marks WHERE conversation_id = ?", (conversation_id,)):
                key = (row["conversation_id"], int(row["turn_seq"]))
                if key in wanted:
                    marks[key] = {"status": row["status"], "note": row["note"], "updated_at": row["updated_at"]}
        return marks

    def set_review_mark(self, conversation_id: str, turn_seq: int, status: str | None, note: str = "") -> None:
        """status 가 None 이면 표시를 지운다(다시 "미확인"으로)."""
        with self.db.tx() as conn:
            conn.execute("DELETE FROM review_marks WHERE conversation_id = ? AND turn_seq = ?", (conversation_id, turn_seq))
            if status is not None:
                if status not in self.REVIEW_STATUSES:
                    raise ValueError(f"알 수 없는 처리 상태: {status}")
                conn.execute(
                    "INSERT INTO review_marks (conversation_id, turn_seq, status, note, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (conversation_id, turn_seq, status, note, utcnow()),
                )

    # ---- 계정·세션·감사 기록 -------------------------------------------------------

    ACCOUNT_COLUMNS = (
        "id, username, role, display_name, customer_id, trial, disabled, created_at, last_login_at, email,"
        " CASE WHEN totp_enabled_at IS NULL THEN 0 ELSE 1 END AS totp_enabled"
    )

    def create_account(
        self,
        *,
        account_id: str,
        username: str,
        password_hash: str,
        role: str,
        display_name: str,
        customer_id: str | None = None,
        trial: bool = False,
        email: str | None = None,
    ) -> dict[str, Any] | None:
        """계정을 만든다. 같은 아이디가 이미 있으면 None."""
        inserted = self.db.execute(
            "INSERT INTO accounts (id, username, password_hash, role, display_name, customer_id, trial, created_at, email)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (username) DO NOTHING",
            (account_id, username, password_hash, role, display_name, customer_id, 1 if trial else 0, utcnow(), email),
        )
        return self.get_account(account_id) if inserted == 1 else None

    def get_account(self, account_id: str) -> dict[str, Any] | None:
        return self.db.one(f"SELECT {self.ACCOUNT_COLUMNS} FROM accounts WHERE id = ?", (account_id,))

    def account_by_username(self, username: str, *, with_hash: bool = False) -> dict[str, Any] | None:
        columns = self.ACCOUNT_COLUMNS + (", password_hash" if with_hash else "")
        return self.db.one(f"SELECT {columns} FROM accounts WHERE username = ?", (username,))

    def password_hash(self, account_id: str) -> str | None:
        row = self.db.one("SELECT password_hash FROM accounts WHERE id = ?", (account_id,))
        return str(row["password_hash"]) if row else None

    def list_accounts(self, *, include_trial: bool = False, limit: int = 200) -> list[dict[str, Any]]:
        clause = "" if include_trial else "WHERE trial = 0"
        return self.db.all(f"SELECT {self.ACCOUNT_COLUMNS} FROM accounts {clause} ORDER BY created_at DESC LIMIT ?", (limit,))

    def count_accounts(self) -> dict[str, int]:
        rows = self.db.all("SELECT role, trial, COUNT(*) AS n FROM accounts GROUP BY role, trial")
        out = {"customer": 0, "agent": 0, "admin": 0, "trial": 0}
        for row in rows:
            out["trial" if row["trial"] else row["role"]] += int(row["n"])
        return out

    def update_account(self, account_id: str, **fields: Any) -> None:
        if not fields:
            return
        columns = ", ".join(f"{k} = ?" for k in fields)
        self.db.execute(f"UPDATE accounts SET {columns} WHERE id = ?", (*fields.values(), account_id))

    def create_session(self, token_hash: str, account_id: str, expires_at: str) -> None:
        now = utcnow()
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO sessions (token_hash, account_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token_hash, account_id, now, expires_at),
            )
            conn.execute("UPDATE accounts SET last_login_at = ? WHERE id = ?", (now, account_id))

    def session_account(self, token_hash: str) -> dict[str, Any] | None:
        """살아 있는 세션의 계정. 세션이 끝났거나 계정이 꺼졌으면 None."""
        return self.db.one(
            "SELECT a.id, a.username, a.role, a.display_name, a.customer_id, a.trial, a.disabled, a.created_at, a.last_login_at,"
            " a.email, CASE WHEN a.totp_enabled_at IS NULL THEN 0 ELSE 1 END AS totp_enabled, s.expires_at FROM sessions s JOIN accounts a ON a.id = s.account_id"
            " WHERE s.token_hash = ? AND s.expires_at > ? AND a.disabled = 0",
            (token_hash, utcnow()),
        )

    def delete_session(self, token_hash: str) -> None:
        self.db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    def delete_sessions_for(self, account_id: str, *, keep: str | None = None) -> int:
        """한 계정의 세션을 모두 끊는다. `keep` 은 남길 세션(비밀번호를 바꾼 그 브라우저)."""
        if keep is None:
            return self.db.execute("DELETE FROM sessions WHERE account_id = ?", (account_id,))
        return self.db.execute("DELETE FROM sessions WHERE account_id = ? AND token_hash != ?", (account_id, keep))

    # ---- 2단계 인증·비밀번호 재설정 -----------------------------------------------------

    def accounts_by_email(self, email: str, *, limit: int = 5) -> list[dict[str, Any]]:
        """이 주소를 가진 켜져 있는 계정. 같은 주소를 여러 계정이 쓸 수 있다(가입할 때 중복을 알려 주지 않으려고)."""
        return self.db.all(
            f"SELECT {self.ACCOUNT_COLUMNS} FROM accounts WHERE email = ? AND disabled = 0 ORDER BY created_at LIMIT ?", (email, limit)
        )

    def totp_state(self, account_id: str) -> dict[str, Any] | None:
        return self.db.one(
            "SELECT totp_secret, totp_enabled_at, totp_last_step, totp_pending_secret, totp_pending_at FROM accounts WHERE id = ?",
            (account_id,),
        )

    def set_totp_pending(self, account_id: str, secret: str) -> None:
        self.db.execute("UPDATE accounts SET totp_pending_secret = ?, totp_pending_at = ? WHERE id = ?", (secret, utcnow(), account_id))

    def activate_totp(self, account_id: str, *, secret: str, step: int, recovery_hashes: list[str]) -> bool:
        """확인을 마친 비밀을 켜고 복구 코드(해시)를 새로 둔다. 그 사이 비밀이 바뀌었거나 이미 켜져 있으면 False."""
        now = utcnow()
        with self.db.tx() as conn:
            updated = conn.execute(
                "UPDATE accounts SET totp_secret = ?, totp_enabled_at = ?, totp_last_step = ?, totp_pending_secret = NULL,"
                " totp_pending_at = NULL WHERE id = ? AND totp_pending_secret = ? AND totp_enabled_at IS NULL RETURNING id",
                (secret, now, step, account_id, secret),
            ).fetchone()
            if updated is None:
                return False
            conn.execute("DELETE FROM recovery_codes WHERE account_id = ?", (account_id,))
            for code_hash in recovery_hashes:
                conn.execute(
                    "INSERT INTO recovery_codes (account_id, code_hash, created_at) VALUES (?, ?, ?)", (account_id, code_hash, now)
                )
        return True

    def clear_totp(self, account_id: str) -> None:
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE accounts SET totp_secret = NULL, totp_enabled_at = NULL, totp_last_step = NULL, totp_pending_secret = NULL,"
                " totp_pending_at = NULL WHERE id = ?",
                (account_id,),
            )
            conn.execute("DELETE FROM recovery_codes WHERE account_id = ?", (account_id,))

    def claim_totp_step(self, account_id: str, step: int) -> bool:
        """이 30초 구간을 처음 쓰는 것이면 기록하고 True. 같은 구간이나 더 앞 구간이면 False(같은 코드를 두 번 받지 않는다)."""
        changed = self.db.execute(
            "UPDATE accounts SET totp_last_step = ? WHERE id = ? AND (totp_last_step IS NULL OR totp_last_step < ?)",
            (step, account_id, step),
        )
        return changed == 1

    def use_recovery_code(self, account_id: str, code_hash: str) -> bool:
        """안 쓴 복구 코드면 쓴 것으로 표시하고 True. 확인과 표시를 한 문장으로 해서 같은 코드를 두 번 받지 않는다."""
        changed = self.db.execute(
            "UPDATE recovery_codes SET used_at = ? WHERE account_id = ? AND code_hash = ? AND used_at IS NULL",
            (utcnow(), account_id, code_hash),
        )
        return changed == 1

    def recovery_codes_left(self, account_id: str) -> int:
        row = self.db.one("SELECT COUNT(*) AS n FROM recovery_codes WHERE account_id = ? AND used_at IS NULL", (account_id,))
        return int(row["n"]) if row else 0

    def create_password_reset(self, account_id: str, token_hash: str, expires_at: str) -> None:
        """재설정 토큰(해시)을 둔다. 그 계정의 앞선 토큰은 지운다(가장 나중에 받은 메일의 링크만 쓴다)."""
        with self.db.tx() as conn:
            conn.execute("DELETE FROM password_resets WHERE account_id = ?", (account_id,))
            conn.execute(
                "INSERT INTO password_resets (token_hash, account_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token_hash, account_id, utcnow(), expires_at),
            )

    def live_password_reset(self, token_hash: str) -> str | None:
        """쓰지 않았고 기한이 남은 토큰이면 그 계정의 번호."""
        row = self.db.one(
            "SELECT account_id FROM password_resets WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?", (token_hash, utcnow())
        )
        return str(row["account_id"]) if row else None

    def claim_password_reset(self, token_hash: str) -> bool:
        """토큰을 쓴 것으로 표시하고 True. 이미 썼거나 기한이 지났으면 False. 한 문장이라 두 요청이 같이 와도 하나만 된다."""
        now = utcnow()
        changed = self.db.execute(
            "UPDATE password_resets SET used_at = ? WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?", (now, token_hash, now)
        )
        return changed == 1

    def drop_password_resets(self, account_id: str) -> None:
        self.db.execute("DELETE FROM password_resets WHERE account_id = ?", (account_id,))

    def add_audit(
        self, *, actor_id: str | None, actor: str, role: str, action: str, target: str | None = None, data: dict[str, Any] | None = None
    ) -> None:
        self.db.execute(
            "INSERT INTO audit_log (ts, actor_id, actor, role, action, target, data_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (utcnow(), actor_id, actor, role, action, target, dumps(data or {})),
        )

    def audited_since(self, *, actor_id: str | None, action: str, target: str, since: str) -> bool:
        """이 계정이 `since` 뒤에 같은 대상에 같은 일을 한 기록이 있는지."""
        row = self.db.one(
            "SELECT 1 AS hit FROM audit_log WHERE actor_id = ? AND action = ? AND target = ? AND ts >= ? LIMIT 1",
            (actor_id, action, target, since),
        )
        return row is not None

    def prune_audit(self, *, before: str) -> int:
        """보관 기간이 지난 감사 기록을 지운다."""
        return self.db.execute("DELETE FROM audit_log WHERE ts < ?", (before,))

    def audit_log(self, *, action: str | None = None, actor: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        where, params = [], []
        if action:
            where.append("action = ?")
            params.append(action)
        if actor:
            where.append("actor = ?")
            params.append(actor)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        return self.db.all(f"SELECT * FROM audit_log {clause} ORDER BY id DESC LIMIT ?", (*params, limit))

    # ---- 턴 잠금 ---------------------------------------------------------------

    def acquire_turn(self, conversation_id: str, holder: str, *, expires_at: str) -> bool:
        """이 대화의 턴을 맡는다. 다른 요청이 맡고 있으면 False. 기한이 지난 잠금은 치우고 가져간다."""
        self.db.execute("DELETE FROM turn_locks WHERE conversation_id = ? AND expires_at < ?", (conversation_id, utcnow()))
        inserted = self.db.execute(
            "INSERT INTO turn_locks (conversation_id, holder, expires_at) VALUES (?, ?, ?) ON CONFLICT (conversation_id) DO NOTHING",
            (conversation_id, holder, expires_at),
        )
        return inserted == 1

    def release_turn(self, conversation_id: str, holder: str) -> None:
        self.db.execute("DELETE FROM turn_locks WHERE conversation_id = ? AND holder = ?", (conversation_id, holder))

    def prune_accounts(self, *, before: str) -> dict[str, int]:
        """끝난 세션을 지우고, `before` 가 있으면 그 전에 만들어져 남은 대화가 없는 체험 계정을 지운다."""
        sessions = self.db.execute("DELETE FROM sessions WHERE expires_at < ?", (utcnow(),))
        self.db.execute("DELETE FROM password_resets WHERE expires_at < ?", (utcnow(),))
        trial = 0
        if before:
            old = self.db.all(
                "SELECT a.id FROM accounts a WHERE a.trial = 1 AND a.created_at < ?"
                " AND COALESCE(a.last_login_at, a.created_at) < ?"
                " AND NOT EXISTS (SELECT 1 FROM conversations c WHERE c.owner_key = 'a-' || a.id) LIMIT 500",
                (before, before),
            )
            for row in old:
                with self.db.tx() as conn:
                    conn.execute("DELETE FROM sessions WHERE account_id = ?", (row["id"],))
                    conn.execute("DELETE FROM recovery_codes WHERE account_id = ?", (row["id"],))
                    conn.execute("DELETE FROM password_resets WHERE account_id = ?", (row["id"],))
                    conn.execute("DELETE FROM accounts WHERE id = ?", (row["id"],))
            trial = len(old)
        return {"sessions": sessions, "trial_accounts": trial}

    # ---- 정리 -----------------------------------------------------------------

    def delete_conversation(self, conversation_id: str) -> None:
        with self.db.tx() as conn:
            for table in ("messages", "turns", "handoffs", "review_marks", "turn_locks"):
                conn.execute(f"DELETE FROM {table} WHERE conversation_id = ?", (conversation_id,))
            conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))

    def prune(self, *, conversations_before: str, rate_before_hour: str) -> dict[str, int]:
        """오래된 대화(저장된 예시 기록은 빼고)와 지난 시간대의 요청 수를 지운다. 지운 수를 돌려준다."""
        old = self.db.all(
            "SELECT id FROM conversations WHERE source != 'recorded' AND updated_at < ? ORDER BY updated_at LIMIT 500",
            (conversations_before,),
        )
        for row in old:
            self.delete_conversation(row["id"])
        rate = self.db.execute("DELETE FROM rate WHERE hour < ?", (rate_before_hour,))
        self.db.execute("DELETE FROM channel_receipts WHERE received_at < ?", (conversations_before,))
        return {"conversations": len(old), "rate_rows": rate}
