"""OpenTelemetry(OTLP/HTTP JSON) 내보내기(obs/otlp.py): 꺼짐이 기본, 켜면 턴마다 한 번, 글은 싣지 않는다."""

from __future__ import annotations

import json

import httpx

from batondesk.llm.scripted import QueueLLM, agent_payload, fake_final, fake_respond
from batondesk.obs import otlp
from batondesk.service import SupportService

from .test_service_api import RESOLVED, SUPPORTED


def test_headers_are_parsed_leniently() -> None:
    assert otlp.parse_headers("authorization=Bearer abc, x-team = a") == {"authorization": "Bearer abc", "x-team": "a"}
    assert otlp.parse_headers("") == {} and otlp.parse_headers(None) == {} and otlp.parse_headers("novalue") == {}
    # 수집기가 보여 주는 OTEL_EXPORTER_OTLP_HEADERS 값(공백이 %20)을 그대로 넣어도 된다.
    assert otlp.parse_headers("Authorization=Basic%20abc123") == {"Authorization": "Basic abc123"}


def test_trace_has_a_root_span_and_children_with_measured_lengths() -> None:
    record = {
        "started_at": "2026-12-08T10:00:00.000+00:00",
        "latency_ms": 1000.0,
        "outcome": "answered",
        "grounding_verdict": "grounded",
        "model": "m",
        "prompt_id": "agent-v12",
        "input_tokens": 10,
        "output_tokens": 5,
        "error": None,
    }
    steps = [
        {"type": "retrieval", "latency_ms": 5.0, "hits": [{"chunk_id": "a"}]},
        {"type": "llm", "purpose": "agent", "model": "m", "latency_ms": 400.0, "usage": {"input_tokens": 10, "output_tokens": 5}},
        {"type": "tool", "name": "get_order", "status": "timeout", "latency_ms": 100.0},
    ]
    body = otlp.build_trace(record, steps, version="abc")
    spans = body["resourceSpans"][0]["scopeSpans"][0]["spans"]
    root, children = spans[0], spans[1:]
    assert root["name"] == "support.turn" and "parentSpanId" not in root and len(root["traceId"]) == 32 and len(root["spanId"]) == 16
    assert [c["name"] for c in children] == ["kb.search", "llm.agent", "tool.get_order"]
    assert all(c["parentSpanId"] == root["spanId"] and c["traceId"] == root["traceId"] for c in children)
    assert int(children[1]["endTimeUnixNano"]) - int(children[1]["startTimeUnixNano"]) == 400_000_000
    assert children[2]["status"]["code"] == otlp.STATUS_ERROR  # 도구 시간 초과
    assert int(root["endTimeUnixNano"]) - int(root["startTimeUnixNano"]) == 1_000_000_000
    attrs = {a["key"]: a["value"] for a in root["attributes"]}
    assert attrs["gen_ai.usage.input_tokens"] == {"intValue": "10"} and attrs["batondesk.outcome"] == {"stringValue": "answered"}


async def _chat(service: SupportService, llm: QueueLLM) -> None:
    conv = service.create_conversation("C-1001", owner_key="v")
    llm.push(fake_respond(agent_payload("7일 이내입니다. 홍길동 고객님", citations=["K1"])), fake_final(SUPPORTED), fake_final(RESOLVED))
    await service.handle_customer_message(conv["id"], "반품 기한이 어떻게 돼요?")


async def test_nothing_is_sent_unless_an_endpoint_is_set(service: SupportService, llm: QueueLLM) -> None:
    sent: list[httpx.Request] = []
    service._http_out = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200)))
    await _chat(service, llm)
    await service.aclose()
    assert sent == []


async def test_a_turn_is_exported_once_without_any_message_text(service: SupportService, llm: QueueLLM) -> None:
    sent: list[httpx.Request] = []
    service._http_out = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200)))
    object.__setattr__(service.settings, "otlp_endpoint", "http://collector:4318/")
    await _chat(service, llm)
    for task in list(service._export_tasks):
        await task
    assert len(sent) == 1 and str(sent[0].url) == "http://collector:4318/v1/traces"
    payload = sent[0].content.decode()
    assert "support.turn" in payload and "7일 이내" not in payload and "반품 기한" not in payload and "홍길동" not in payload
    assert json.loads(payload)["resourceSpans"][0]["scopeSpans"][0]["scope"]["name"] == "batondesk"


async def test_a_failing_collector_does_not_break_the_chat(service: SupportService, llm: QueueLLM) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    service._http_out = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    object.__setattr__(service.settings, "otlp_endpoint", "http://collector:4318")
    await _chat(service, llm)
    for task in list(service._export_tasks):
        assert await task is False
