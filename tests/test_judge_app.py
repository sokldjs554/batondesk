"""판정 API만 띄운 앱(batondesk.judge_app, Vercel 배포용)의 동작.

본 앱과 같은 판정 결과를 내는지, 모델을 부르는 요청에만 토큰·비용·요청 수 검사를 거는지,
형태소 분석기·DB 없이 뜨는지를 본다. 실제 모델은 부르지 않는다.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from batondesk.judge_app import create_judge_app
from batondesk.llm.scripted import QueueLLM, fake_final
from batondesk.settings import REPO_ROOT, Settings

from .conftest import ACTIVE

GROUNDING_BODY = {
    "answer": "반품은 14일 이내에 가능하고 배송비는 5,000원입니다.",
    "evidence": [{"id": "K1", "text": "받은 날부터 7일 이내에 반품을 신청할 수 있습니다. 반품 배송비는 3,000원입니다."}],
    "use_llm": False,
}
CONTRADICTED = {"claims": [{"claim": "14일 이내", "label": "contradicted", "evidence_ids": ["K1"], "reason": "7일"}]}


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(_env_file=None, db_path=tmp_path / "unused.sqlite3", llm_mode="off", **overrides)  # type: ignore[call-arg]


def test_same_verdicts_as_the_main_app(tmp_path: Path) -> None:
    llm = QueueLLM()
    client = TestClient(create_judge_app(_settings(tmp_path), llm=llm))

    rules = client.post("/v1/checks/grounding", json=GROUNDING_BODY).json()
    assert rules["mode"] == "rules_only" and rules["verdict"] == "ungrounded"
    assert {f["surface"] for f in rules["fact_flags"]} == {"14일", "5,000원"}
    assert llm.requests == []  # 규칙 검사는 모델을 부르지 않는다

    llm.push(fake_final(CONTRADICTED))
    judged = client.post("/v1/checks/grounding", json={**GROUNDING_BODY, "use_llm": True}).json()
    assert judged["mode"] == "llm+rules" and judged["contradicted"] == 1 and judged["checker"]["prompt"] == ACTIVE["grounding"]

    llm.push(
        fake_final(
            {"status": "unresolved", "customer_signal": "negative", "reason": "고객이 반박", "confirmation_quote": "", "confidence": "high"}
        )
    )
    resolution = client.post("/v1/checks/resolution", json={"messages": [{"role": "고객", "text": "아닌데요"}]}).json()
    assert resolution["status"] == "unresolved" and resolution["resolved"] is False and resolution["counted_in_rate"] is True
    assert client.post("/v1/checks/resolution", json={"messages": [], "handed_off": True}).json()["status"] == "handed_off"


def test_without_a_model_it_still_answers(tmp_path: Path) -> None:
    client = TestClient(create_judge_app(_settings(tmp_path)))
    assert client.get("/healthz").json() == {"ok": True, "engine": "off"}
    judged = client.post("/v1/checks/grounding", json={**GROUNDING_BODY, "use_llm": True}).json()
    assert judged["mode"] == "rules_only"
    unknown = client.post("/v1/checks/resolution", json={"messages": [{"role": "고객", "text": "아닌데요"}]}).json()
    assert unknown["status"] == "unknown"


def test_token_is_asked_only_for_model_calls(tmp_path: Path) -> None:
    llm = QueueLLM()
    client = TestClient(create_judge_app(_settings(tmp_path, judge_api_token="s3cret"), llm=llm))

    assert client.post("/v1/checks/grounding", json=GROUNDING_BODY).status_code == 200
    refused = client.post("/v1/checks/grounding", json={**GROUNDING_BODY, "use_llm": True})
    assert refused.status_code == 401 and refused.json()["error"]["code"] == "token_required"
    wrong = client.post("/v1/checks/resolution", json={"messages": []}, headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    assert llm.requests == []

    llm.push(fake_final(CONTRADICTED))
    ok = client.post("/v1/checks/grounding", json={**GROUNDING_BODY, "use_llm": True}, headers={"Authorization": "Bearer s3cret"})
    assert ok.status_code == 200 and ok.json()["mode"] == "llm+rules"
    assert client.get("/").json()["token_required_for_model"] is True


def test_rate_and_budget_limits_per_instance(tmp_path: Path) -> None:
    llm = QueueLLM()
    client = TestClient(create_judge_app(_settings(tmp_path, rate_limit_per_hour=1), llm=llm))
    llm.push(fake_final(CONTRADICTED))
    assert client.post("/v1/checks/grounding", json={**GROUNDING_BODY, "use_llm": True}).status_code == 200
    limited = client.post("/v1/checks/grounding", json={**GROUNDING_BODY, "use_llm": True})
    assert limited.status_code == 429 and limited.json()["error"]["code"] == "rate_limited"
    # 규칙 검사는 한도와 상관없이 된다
    assert client.post("/v1/checks/grounding", json=GROUNDING_BODY).status_code == 200

    broke = TestClient(create_judge_app(_settings(tmp_path, daily_usd_cap=0.0), llm=QueueLLM()))
    spent = broke.post("/v1/checks/resolution", json={"messages": [{"role": "고객", "text": "아닌데요"}]})
    assert spent.status_code == 429 and spent.json()["error"]["code"] == "budget_exhausted"


def test_release_reports_the_vercel_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    monkeypatch.setenv("VERCEL_GIT_COMMIT_SHA", "abc1234")
    release = TestClient(create_judge_app(_settings(tmp_path))).get("/v1/release").json()
    assert release["commit"] == "abc1234"
    assert release["prompts"] == {"grounding": ACTIVE["grounding"], "resolution": ACTIVE["resolution"]}


def test_vercel_entry_loads_without_heavy_dependencies() -> None:
    """api/index.py 를 Vercel 처럼 불러도 형태소 분석기·DB·대화 서비스를 불러오지 않는다(배포 묶음에 없다)."""
    code = (
        "import runpy, sys\n"
        "app = runpy.run_path('api/index.py')['app']\n"
        "heavy = [m for m in ('kiwipiepy', 'numpy', 'sqlite3', 'uvicorn', 'batondesk.service', 'batondesk.kb.retriever') if m in sys.modules]\n"
        "assert not heavy, heavy\n"
        "print(type(app).__name__)\n"
    )
    env = {**os.environ, "BATONDESK_LLM_MODE": "off"}
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "FastAPI"
