"""실행 설정. 환경 변수 `BATONDESK_*` 로 바꾼다(.env.example 참고)."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="BATONDESK_", env_file=".env", extra="ignore")

    # 경로
    kb_dir: Path = REPO_ROOT / "kb"
    data_dir: Path = REPO_ROOT / "data"
    prompts_dir: Path = REPO_ROOT / "prompts"
    web_dir: Path = REPO_ROOT / "web"
    docs_dir: Path = REPO_ROOT / "docs"  # 문서 사이트(/docs)가 읽는 마크다운
    db_path: Path = REPO_ROOT / "var" / "batondesk.sqlite3"
    # Postgres 주소(postgresql://사용자:비밀번호@호스트/DB). 있으면 db_path 대신 쓴다. 비밀번호가 들어 있으니 저장소에 두지 않는다.
    database_url: SecretStr | None = None
    # 이 날수보다 오래 바뀌지 않은 대화를 시작할 때 지운다(저장된 예시 기록은 빼고). 0 이면 지우지 않는다.
    retention_days: int = 30
    # 감사 기록을 두는 날수. 0 이면 지우지 않는다.
    audit_retention_days: int = 365
    # data/recordings 의 저장된 상담 기록(실제 모델로 만든 데모 대화)을 시작할 때 싣는다. 빈 화면 점검용으로 끌 수 있다.
    load_recordings: bool = True

    # LLM
    # auto: ANTHROPIC_API_KEY 가 있으면 live, 없으면 off(대화 API가 503을 돌려주고 화면은 저장 기록만 보여 준다).
    # scripted: LLM이 아닌 규칙 엔진. 테스트와 화면 개발용이며 화면에 그렇게 표시된다.
    llm_mode: Literal["auto", "live", "scripted", "off"] = "auto"
    agent_model: str = "claude-haiku-5-5"
    judge_model: str = "claude-haiku-5-5"
    agent_effort: Literal["low", "medium", "high"] = "low"
    judge_effort: Literal["low", "medium", "high"] = "low"
    # 사고(thinking)를 끌 호출 종류. 쉼표로 나눈 agent / grounding / resolution. 비우면 모두 adaptive.
    # 지연을 줄이려는 설정이다. 바꾸면 실제 모델 평가로 정확도를 다시 본다(docs/evaluation.md 6.6).
    thinking_off: str = ""
    agent_runner: Literal["loop", "langgraph"] = (
        "loop"  # 턴 그래프를 직접 쓴 반복문으로 돌릴지 LangGraph 로 돌릴지(docs/evaluation.md 6.37)
    )
    prefetch_orders: bool = True  # 고객 메시지의 주문번호를 모델 호출 전에 미리 조회(docs/evaluation.md 6.6.1)
    agent_max_tokens: int = 4000
    judge_max_tokens: int = 3000
    llm_timeout_s: float = 60.0
    llm_max_attempts: int = 3

    # 프롬프트 버전(None 이면 prompts/manifest.yaml 의 active)
    agent_prompt: str | None = None
    grounding_prompt: str | None = None
    resolution_prompt: str | None = None

    # 에이전트
    retrieval_k: int = 5
    # 에이전트의 지식 검색 구성. hybrid: BM25 + 문자 n-gram. hybrid_dense: 거기에 임베딩 랭커를 더한다.
    # hybrid_dense 는 OPENAI_API_KEY 가 있어야 하고 고객 질의가 임베딩 API 로 나간다. 키가 없으면 hybrid 로 뜬다.
    retrieval_mode: Literal["hybrid", "hybrid_dense"] = "hybrid"
    embedding_timeout_s: float = 2.0
    max_tool_rounds: int = 6
    grounding_mode: Literal["block", "flag", "off"] = "block"
    max_revisions: int = 1
    resolution_check: bool = True

    # 도구(예시 주문 시스템 호출)
    commerce_url: str | None = None  # None 이면 같은 프로세스의 예시 주문 API를 호출
    tool_timeout_s: float = 2.5
    tool_retries: int = 1

    # 공개 데모 보호
    daily_usd_cap: float = Field(default=1.5, description="하루 모델 호출 추정 비용 상한(USD). 넘으면 live 대화를 막는다.")
    max_customer_turns: int = 40
    # 모델에게 그대로 넘기는 최근 메시지 수(고객·AI·상담원 합쳐서). 그보다 앞선 메시지는 한 줄씩으로 줄여 넘긴다.
    history_window: int = 16
    # 같은 대화에 메시지가 겹쳐 오면 앞선 턴이 끝나기를 이만큼 기다린다. 넘으면 409 로 답한다.
    turn_wait_seconds: float = 30.0
    # 턴을 맡은 서버가 죽었을 때 잠금이 풀리기까지의 시간
    turn_lock_seconds: float = 180.0
    max_message_chars: int = 600
    rate_limit_per_hour: int = 40
    # 처음 뜰 때 만들어 두는 관리자 계정. 비밀번호를 비우면 이 계정은 꺼진다. 값을 바꾸면 계정의 비밀번호가 바뀌고 세션이 끊긴다.
    admin_username: str = "admin"
    admin_password: SecretStr | None = None
    # 고객이 스스로 가입(체험 계정 포함)할 수 있는지. 끄면 관리자가 만든 계정만 로그인한다.
    signup_enabled: bool = True
    signups_per_hour: int = 10  # 한 주소에서 한 시간에 만들 수 있는 계정 수
    # 체험용: 고객 계정이 자기 대화의 인계 건을 상담원 화면에서 맡아 볼 수 있다. 실제 운영이면 끈다(상담원·관리자만 처리).
    customer_desk_preview: bool = True
    session_hours_staff: int = 12
    session_hours_customer: int = 7 * 24
    # 판정 API만 따로 띄운 배포(batondesk.judge_app)에서 모델을 부르는 요청에 요구하는 토큰. 비우면 묻지 않는다.
    judge_api_token: str | None = None
    # Sendbird Chat 봇 연동(src/batondesk/channels/sendbird.py). 앱 ID는 비밀이 아니고, 두 토큰은 비밀이다.
    sendbird_app_id: str | None = None
    sendbird_api_token: str | None = None  # 마스터 API 토큰: 답장 전송과 x-sendbird-signature 검증
    sendbird_bot_token: str | None = None  # 봇을 만들 때 받은 토큰: 서명 헤더가 없는 콜백 검증
    sendbird_customer_id: str = "C-1001"  # Sendbird 사용자가 쓰는 예시 고객(로그인 연동은 하지 않았다)
    sendbird_typing: bool = True  # 답을 만드는 동안 봇의 "입력 중" 표시(그룹 채널)
    sendbird_stream: bool = False  # 검사를 마친 답을 send_stream 으로 나눠 보내기. 켜면 data(근거 제목 등)는 실리지 않는다

    # OpenTelemetry(OTLP/HTTP JSON)로 턴마다 트레이스를 내보낸다(obs/otlp.py). 비우면 꺼져 있다. 헤더에는 비밀이 들어갈 수 있다.
    otlp_endpoint: str | None = None
    otlp_headers: SecretStr | None = None

    # Postgres 연결을 빌릴 때 기다리는 최대 시간(초). 끊긴 연결을 다시 맺는 시간이 들어 있다. 넘으면 503 store_unavailable.
    database_wait_seconds: float = 15.0
    # 긴 폴링(GET /v1/conversations/{id}?wait=)으로 서버가 동시에 붙잡아 둘 대기 요청 수. 가득 차면 기다리지 않고 바로 답한다.
    long_poll_max_waiters: int = 200
    # 긴 폴링이 저장소를 다시 확인하는 간격(초). 다른 서버가 쓴 메시지는 이 간격 안에 보인다.
    long_poll_interval_seconds: float = 0.5

    # 계정 보안. 상담원·관리자 계정이 2단계 인증 없이 로그인하면 화면이 설정하라고 알린다(로그인을 막지는 않는다).
    require_totp_for_staff: bool = False
    # 비밀번호 찾기 메일. smtp_host·smtp_from·public_url 이 모두 있어야 켜진다. 비밀번호는 로그·응답에 내지 않는다.
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    smtp_from: str | None = None
    smtp_starttls: bool = True
    # 메일 속 링크의 앞부분(예: https://demo.example.com). 요청 머리글의 주소를 믿지 않으려고 설정에서만 읽는다.
    public_url: str | None = None

    git_sha: str | None = None

    @property
    def password_reset_available(self) -> bool:
        return bool(self.smtp_host and self.smtp_from and self.public_url)

    @property
    def anthropic_api_key_present(self) -> bool:
        return bool(os.environ.get("ANTHROPIC_API_KEY"))

    @property
    def thinking_off_purposes(self) -> frozenset[str]:
        return frozenset(p.strip() for p in self.thinking_off.split(",") if p.strip())

    @property
    def effective_llm_mode(self) -> Literal["live", "scripted", "off"]:
        if self.llm_mode == "auto":
            return "live" if self.anthropic_api_key_present else "off"
        return self.llm_mode

    @property
    def resolved_git_sha(self) -> str:
        # 이미지에 커밋을 넣지 않고 빌드하면(Render 의 Docker 빌드) BATONDESK_GIT_SHA 가 비거나 "unknown" 이다.
        # 그때는 호스팅이 넣어 주는 값(RENDER_GIT_COMMIT)을 쓴다. "unknown" 을 참으로 보면 배포본이 자기 커밋을 모른다.
        baked = self.git_sha if self.git_sha and self.git_sha != "unknown" else None
        return (
            baked
            or os.environ.get("RENDER_GIT_COMMIT")
            or os.environ.get("VERCEL_GIT_COMMIT_SHA")
            or os.environ.get("GITHUB_SHA")
            or "unknown"
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
