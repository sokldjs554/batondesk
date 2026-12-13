"""스키마와 버전 관리.

스키마를 바꿀 때는 `MIGRATIONS` 끝에 새 항목을 더한다. 앞의 항목은 고치지 않는다 —
이미 적용한 데이터베이스(공개 데모의 Postgres)는 `schema_migrations` 에 적힌 번호 다음 것만 실행한다.

SQL 은 한 벌만 쓰고 두 데이터베이스에서 다른 자리만 `{이름}` 으로 비워 둔다(`TYPES`).
시각은 두 곳 모두 ISO 8601 UTC 문자열(TEXT)로 둔다. 문자열 순서가 시간 순서와 같고,
API 가 돌려주는 값이 데이터베이스 종류에 따라 달라지지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Dialect = Literal["sqlite", "postgres"]

TYPES: dict[Dialect, dict[str, str]] = {
    "sqlite": {"serial": "INTEGER PRIMARY KEY AUTOINCREMENT", "json": "TEXT", "real": "REAL"},
    # JSON(JSONB 아님): 넣은 글자 그대로 돌려준다. JSONB 는 키 순서를 바꿔서 화면에 보이는 순서가 SQLite 와 달라진다.
    "postgres": {"serial": "BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY", "json": "JSON", "real": "DOUBLE PRECISION"},
}

BASELINE = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    customer_name TEXT NOT NULL,
    channel TEXT NOT NULL,
    sandbox_id TEXT NOT NULL,
    status TEXT NOT NULL,            -- open | handed_off | closed
    source TEXT NOT NULL,            -- live | rule-engine | recorded
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    turn_count INTEGER NOT NULL DEFAULT 0,
    evidence_json {json} NOT NULL DEFAULT '[]',
    pending_json {json} NOT NULL DEFAULT '{{}}',
    resolution_json {json},
    feedback TEXT,
    meta_json {json} NOT NULL DEFAULT '{{}}'
);
CREATE TABLE IF NOT EXISTS messages (
    id {serial},
    conversation_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,              -- customer | ai | agent | system
    text TEXT NOT NULL,
    payload_json {json} NOT NULL DEFAULT '{{}}',
    created_at TEXT NOT NULL,
    UNIQUE (conversation_id, seq)
);
CREATE TABLE IF NOT EXISTS turns (
    id {serial},
    conversation_id TEXT NOT NULL,
    turn_seq INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    latency_ms {real} NOT NULL,
    outcome TEXT NOT NULL,           -- answered | asked | handoff
    handoff_reason TEXT,
    handoff_source TEXT,
    grounding_verdict TEXT,
    revisions INTEGER NOT NULL DEFAULT 0,
    blocked_count INTEGER NOT NULL DEFAULT 0,
    engine TEXT NOT NULL,
    model TEXT,
    prompt_id TEXT,
    prompt_sha TEXT,
    llm_calls INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd {real},
    tool_calls INTEGER NOT NULL DEFAULT 0,
    tool_errors INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    kb_issue TEXT,
    detail_json {json} NOT NULL DEFAULT '{{}}',
    UNIQUE (conversation_id, turn_seq)
);
CREATE TABLE IF NOT EXISTS handoffs (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    turn_seq INTEGER NOT NULL,
    reason TEXT NOT NULL,
    source TEXT NOT NULL,            -- model | system | customer
    summary TEXT NOT NULL,
    status TEXT NOT NULL,            -- waiting | assigned | resolved
    created_at TEXT NOT NULL,
    assigned_to TEXT,
    assigned_at TEXT,
    resolved_at TEXT,
    resolution_note TEXT,
    snapshot_json {json} NOT NULL DEFAULT '{{}}'
);
CREATE TABLE IF NOT EXISTS events (
    id {serial},
    ts TEXT NOT NULL,
    type TEXT NOT NULL,
    conversation_id TEXT,
    data_json {json} NOT NULL DEFAULT '{{}}'
);
CREATE TABLE IF NOT EXISTS budget (
    day TEXT PRIMARY KEY,
    usd {real} NOT NULL DEFAULT 0,
    calls INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS rate (
    key TEXT NOT NULL,
    hour TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key, hour)
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages (conversation_id, seq);
CREATE INDEX IF NOT EXISTS idx_messages_conv_role ON messages (conversation_id, role);
CREATE INDEX IF NOT EXISTS idx_conversations_source ON conversations (source, id);
CREATE INDEX IF NOT EXISTS idx_turns_conv ON turns (conversation_id, turn_seq);
CREATE INDEX IF NOT EXISTS idx_events_type ON events (type, ts);
CREATE INDEX IF NOT EXISTS idx_handoffs_status ON handoffs (status, created_at);
CREATE INDEX IF NOT EXISTS idx_handoffs_conv ON handoffs (conversation_id, created_at)
"""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str

    def statements(self, dialect: Dialect) -> list[str]:
        rendered = self.sql.format(**TYPES[dialect])
        return [s.strip() for s in rendered.split(";") if s.strip()]


# 대화를 만든 방문자를 가리키는 열. 값은 방문자 쿠키의 해시다(쿠키 자체를 두지 않는다).
# 비어 있으면(웹훅·Sendbird 로 들어온 대화, 이 열이 생기기 전의 대화) 관리자만 목록에서 본다.
OWNER_KEY = """
ALTER TABLE conversations ADD COLUMN owner_key TEXT;
CREATE INDEX IF NOT EXISTS idx_conversations_owner ON conversations (owner_key, updated_at)
"""

# 외부 채널(Sendbird)이 같은 메시지를 다시 보냈는지 알아보는 표. 서버가 다시 떠도, 여러 대가 떠도 한 번만 답한다.
CHANNEL_RECEIPTS = """
CREATE TABLE IF NOT EXISTS channel_receipts (
    channel TEXT NOT NULL,
    message_id TEXT NOT NULL,
    received_at TEXT NOT NULL,
    PRIMARY KEY (channel, message_id)
)
"""

# 검토 대기열의 처리 상태. 막힌 초안이 있던 턴마다 한 줄이다. 대화를 지우면 같이 지운다.
REVIEW_MARKS = """
CREATE TABLE IF NOT EXISTS review_marks (
    conversation_id TEXT NOT NULL,
    turn_seq INTEGER NOT NULL,
    status TEXT NOT NULL,            -- checked | fixed | no_action
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (conversation_id, turn_seq)
)
"""

# 예시 주문 시스템의 샌드박스 상태(바뀐 주문, 장애 설정, 고정한 시각, 처리 기록). 서버가 여러 대여도 같은 상태를 본다.
COMMERCE_SANDBOXES = """
CREATE TABLE IF NOT EXISTS commerce_sandboxes (
    sandbox_id TEXT PRIMARY KEY,
    state_json {json} NOT NULL,
    updated_at TEXT NOT NULL
)
"""

# 사용자 계정, 로그인 세션, 감사 기록.
# 비밀번호는 scrypt 해시로만 둔다. 세션은 쿠키 값의 SHA-256 만 둔다(표가 새도 그 값으로는 로그인할 수 없다).
# 감사 기록에는 누가(계정) 무엇을 했는지를 남기고, 고치거나 지우는 API 는 두지 않는다.
ACCOUNTS = """
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL,              -- customer | agent | admin
    display_name TEXT NOT NULL,
    customer_id TEXT,                -- 고객 계정이 연결된 예시 고객
    trial INTEGER NOT NULL DEFAULT 0,
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_login_at TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_account ON sessions (account_id);
CREATE TABLE IF NOT EXISTS audit_log (
    id {serial},
    ts TEXT NOT NULL,
    actor_id TEXT,
    actor TEXT NOT NULL,
    role TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT,
    data_json {json} NOT NULL DEFAULT '{{}}'
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log (ts)
"""

# 한 대화의 턴을 한 번에 하나만 돌리기 위한 표. 줄이 있으면 그 대화는 누군가 답을 만드는 중이다.
# 서버가 죽어 줄이 남아도 expires_at 이 지나면 다음 요청이 가져간다.
TURN_LOCKS = """
CREATE TABLE IF NOT EXISTS turn_locks (
    conversation_id TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    expires_at TEXT NOT NULL
)
"""

# 계정 보안: 이메일(비밀번호 찾기용), 2단계 인증(TOTP) 비밀과 복구 코드, 비밀번호 재설정 토큰.
# TOTP 비밀은 코드를 계산하는 데 다시 쓰므로 해시로 둘 수 없다. 복구 코드와 재설정 토큰은 SHA-256 해시만 둔다.
# totp_last_step 은 이미 쓴 30초 구간이다(같은 코드를 두 번 받지 않으려고 둔다).
ACCOUNT_SECURITY = """
ALTER TABLE accounts ADD COLUMN email TEXT;
ALTER TABLE accounts ADD COLUMN totp_secret TEXT;
ALTER TABLE accounts ADD COLUMN totp_enabled_at TEXT;
ALTER TABLE accounts ADD COLUMN totp_last_step INTEGER;
ALTER TABLE accounts ADD COLUMN totp_pending_secret TEXT;
ALTER TABLE accounts ADD COLUMN totp_pending_at TEXT;
CREATE INDEX IF NOT EXISTS idx_accounts_email ON accounts (email);
CREATE TABLE IF NOT EXISTS recovery_codes (
    account_id TEXT NOT NULL,
    code_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    used_at TEXT,
    PRIMARY KEY (account_id, code_hash)
);
CREATE TABLE IF NOT EXISTS password_resets (
    token_hash TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_password_resets_account ON password_resets (account_id)
"""

# 1 은 버전 관리를 넣기 전부터 있던 스키마다. IF NOT EXISTS 라서, 버전 표 없이 만들어진 SQLite 파일에도 그대로 얹힌다.
MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "baseline", BASELINE),
    Migration(2, "conversation_owner", OWNER_KEY),
    Migration(3, "channel_receipts", CHANNEL_RECEIPTS),
    Migration(4, "review_marks", REVIEW_MARKS),
    Migration(5, "commerce_sandboxes", COMMERCE_SANDBOXES),
    Migration(6, "accounts", ACCOUNTS),
    Migration(7, "turn_locks", TURN_LOCKS),
    Migration(8, "account_security", ACCOUNT_SECURITY),
)

SCHEMA_VERSION = MIGRATIONS[-1].version
