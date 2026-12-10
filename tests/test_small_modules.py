"""작지만 빠지면 조용히 어긋나는 모듈: 기준 시각, 공개 엔드포인트 한도 검사, 명령줄 진입점."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import Request

from batondesk import cli
from batondesk.api.deps import client_key, get_service, guard_llm
from batondesk.clock import KST, now_kst, parse_now
from batondesk.service import ServiceError, SupportService
from batondesk.settings import REPO_ROOT


def test_parse_now_reads_naive_as_kst_and_converts_offsets() -> None:
    assert parse_now(None) is None and parse_now("") is None
    naive = parse_now("2026-11-20T10:00:00")
    assert naive == datetime(2026, 11, 20, 10, 0, tzinfo=KST)
    # 다른 시간대로 적어도 한국 시각으로 바꿔 돌려준다.
    utc = parse_now("2026-11-20T01:00:00+00:00")
    assert utc == naive and utc is not None and utc.utcoffset() == timedelta(hours=9)


def test_now_kst_is_timezone_aware_in_kst() -> None:
    assert now_kst().utcoffset() == timedelta(hours=9)


def _request(headers: dict[str, str], client: tuple[str, int] | None) -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": client,
    }
    return Request(scope)


def test_client_key_prefers_first_forwarded_address() -> None:
    assert client_key(_request({"x-forwarded-for": "203.0.113.5, 10.0.0.1"}, ("10.0.0.1", 1))) == "203.0.113.5"
    assert client_key(_request({}, ("198.51.100.7", 1))) == "198.51.100.7"
    assert client_key(_request({}, None)) == "unknown"


def test_get_service_reads_it_from_app_state() -> None:
    marker = object()
    request = cast(Request, SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(service=marker))))
    assert get_service(request) is marker


def _fake_service(engine: str, spent: float, hits: int, cap: float = 1.5, rate: int = 40) -> SupportService:
    repo = SimpleNamespace(spend_today=lambda: {"usd": spent}, hit_rate=lambda key: hits)
    settings = SimpleNamespace(daily_usd_cap=cap, rate_limit_per_hour=rate)
    return cast(SupportService, SimpleNamespace(engine=engine, repo=repo, settings=settings))


def test_guard_llm_only_applies_to_the_live_engine() -> None:
    # 모델을 부르지 않는 엔진은 한도를 넘었어도 막지 않는다.
    guard_llm(_fake_service("off", spent=99.0, hits=999), "k")
    guard_llm(_fake_service("live", spent=0.0, hits=1), "k")


def test_guard_llm_blocks_when_budget_or_rate_is_exceeded() -> None:
    with pytest.raises(ServiceError) as budget:
        guard_llm(_fake_service("live", spent=1.5, hits=0), "k")
    assert budget.value.code == "budget_exhausted" and budget.value.status_code == 429
    with pytest.raises(ServiceError) as rate:
        guard_llm(_fake_service("live", spent=0.1, hits=41), "k")
    assert rate.value.code == "rate_limited" and rate.value.status_code == 429
    # 한도와 같은 횟수는 허용하고 넘는 순간부터 막는다.
    guard_llm(_fake_service("live", spent=0.1, hits=40), "k")


def _run_cli(monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    monkeypatch.setattr(sys, "argv", ["batondesk", *args])
    cli.main()


def test_cli_prompts_list_and_check_use_the_repository_lock(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _run_cli(monkeypatch, "prompts", "list")
    listed = capsys.readouterr().out
    assert "*" in listed and "agent-v" in listed
    _run_cli(monkeypatch, "prompts", "check")
    assert "잠긴 버전의 내용은 바뀌지 않았습니다" in capsys.readouterr().out


def test_cli_prompts_check_exits_nonzero_when_the_lock_does_not_match(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from batondesk.prompts.registry import PromptRegistry

    monkeypatch.setattr(PromptRegistry, "check_lock", lambda self: ["agent-v1 의 내용이 잠금과 다르다"])
    with pytest.raises(SystemExit) as exit_info:
        _run_cli(monkeypatch, "prompts", "check")
    assert exit_info.value.code == 1
    assert "agent-v1 의 내용이 잠금과 다르다" in capsys.readouterr().err


def test_cli_serve_passes_host_and_port_to_uvicorn(monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: calls.append((a, k)))
    _run_cli(monkeypatch, "serve", "--host", "127.0.0.1", "--port", "9001")
    assert calls == [(("batondesk.api.app:app_factory",), {"factory": True, "host": "127.0.0.1", "port": 9001})]


def test_secret_scanner_flags_real_looking_values_and_ignores_placeholders(tmp_path: Path) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("scan_secrets", REPO_ROOT / "scripts" / "scan_secrets.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    fake_key = "sk-ant-" + "a1B2" * 8  # 시험용으로 조립한 가짜 값(소스에 한 덩어리로 두지 않는다)
    (tmp_path / "leak.txt").write_text(f"key = {fake_key}\nok = 1\n", encoding="utf-8")
    (tmp_path / "doc.md").write_text("키 형식은 sk-ant-... 입니다. AKIAIOSFODNN7EXAMPLE 은 예시.\n", encoding="utf-8")
    (tmp_path / "pem.txt").write_text("-----BEGIN RSA " + "PRIVATE KEY-----\n", encoding="utf-8")
    found = module.scan(tmp_path, ["leak.txt", "doc.md", "pem.txt", "missing.txt"])
    assert [(name, number) for name, number, _ in found] == [("leak.txt", 1), ("pem.txt", 1)]
    assert all(fake_key not in label for _, _, label in found)
