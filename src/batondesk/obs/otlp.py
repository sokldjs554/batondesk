"""한 턴의 처리 과정을 OpenTelemetry(OTLP/HTTP, JSON)로 내보낸다. 꺼져 있는 것이 기본이다.

켜는 법: 환경 변수 `BATONDESK_OTLP_ENDPOINT`(예: `http://localhost:4318`)를 주면 턴이 끝날 때마다
`<엔드포인트>/v1/traces` 로 트레이스 하나를 보낸다. 추가 헤더는 `BATONDESK_OTLP_HEADERS`(`키=값,키=값`, 비밀이 들어갈 수 있다).

- OpenTelemetry SDK 를 쓰지 않는다. OTLP/HTTP JSON 한 번의 POST 라 의존성을 늘릴 이유가 없다.
- 보내는 것: 턴 하나(`support.turn`)와 그 안의 모델 호출·도구 호출·검색(자식 스팬). 모델 이름, 토큰 수(`gen_ai.usage.*`),
  지연, 결과(answered/asked/handoff), 근거 판정, 도구 이름과 상태. **고객·AI 의 글, 이름, 주문번호는 보내지 않는다.**
- 자식 스팬의 시작 시각은 턴 시작부터 지연을 이어 붙인 근사다(단계별 시작 시각을 따로 저장하지 않는다). 길이는 잰 값이다.
- 보내기에 실패해도 상담에는 영향이 없다(짧은 시간 제한, 실패는 로그만). 실제 수집기(Collector, Jaeger, Tempo 등)와 맞춰 보지 못했고,
  시험은 보내는 JSON 의 모양만 본다(docs/limitations.md).
"""

from __future__ import annotations

import logging
import secrets
from datetime import datetime
from typing import Any
from urllib.parse import unquote

import httpx

log = logging.getLogger("batondesk.otlp")

SCOPE = "batondesk"
KIND_INTERNAL = 1
KIND_CLIENT = 3
STATUS_OK, STATUS_ERROR = 1, 2


def parse_headers(raw: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (raw or "").split(","):
        key, sep, value = part.partition("=")
        if sep and key.strip():
            # OTEL_EXPORTER_OTLP_HEADERS 형식은 값을 URL 인코딩한다(예: `Authorization=Basic%20…`). 수집기가 보여 주는 값을 그대로 붙여 넣을 수 있게 푼다.
            out[key.strip()] = unquote(value.strip())
    return out


def _attr(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}  # OTLP JSON 은 64비트 정수를 문자열로 쓴다
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)}}


def _attrs(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [_attr(k, v) for k, v in data.items() if v is not None]


def _nanos(ts: datetime) -> int:
    return int(ts.timestamp() * 1_000_000_000)


def build_trace(
    record: dict[str, Any], steps: list[dict[str, Any]], *, service_name: str = "batondesk", version: str | None = None
) -> dict[str, Any]:
    """저장하는 턴 기록(`Service._turn_record`)과 단계 목록에서 OTLP/JSON 요청 본문을 만든다."""
    trace_id = secrets.token_hex(16)
    root_id = secrets.token_hex(8)
    start = datetime.fromisoformat(str(record["started_at"]))
    start_ns = _nanos(start)
    end_ns = start_ns + int(float(record["latency_ms"]) * 1_000_000)
    failed = bool(record.get("error"))
    spans: list[dict[str, Any]] = [
        {
            "traceId": trace_id,
            "spanId": root_id,
            "name": "support.turn",
            "kind": KIND_INTERNAL,
            "startTimeUnixNano": str(start_ns),
            "endTimeUnixNano": str(end_ns),
            "attributes": _attrs(
                {
                    "batondesk.outcome": record.get("outcome"),
                    "batondesk.handoff_reason": record.get("handoff_reason"),
                    "batondesk.grounding": record.get("grounding_verdict"),
                    "batondesk.revisions": int(record.get("revisions") or 0),
                    "batondesk.blocked_drafts": int(record.get("blocked_count") or 0),
                    "batondesk.prompt": record.get("prompt_id"),
                    "gen_ai.request.model": record.get("model"),
                    "gen_ai.usage.input_tokens": int(record.get("input_tokens") or 0),
                    "gen_ai.usage.output_tokens": int(record.get("output_tokens") or 0),
                    "batondesk.cost_usd": record.get("cost_usd"),
                }
            ),
            "status": {"code": STATUS_ERROR if failed else STATUS_OK, **({"message": str(record["error"])[:200]} if failed else {})},
        }
    ]
    cursor = start_ns
    for step in steps:
        kind = step.get("type")
        if kind == "llm":
            name, attrs = (
                f"llm.{step.get('purpose', 'call')}",
                {
                    "gen_ai.request.model": step.get("model"),
                    "gen_ai.usage.input_tokens": int((step.get("usage") or {}).get("input_tokens") or 0),
                    "gen_ai.usage.output_tokens": int((step.get("usage") or {}).get("output_tokens") or 0),
                    "batondesk.stop_reason": step.get("stop_reason"),
                },
            )
            span_kind, ok = KIND_CLIENT, True
        elif kind == "tool":
            name, attrs = f"tool.{step.get('name', 'call')}", {"batondesk.tool.status": step.get("status")}
            span_kind, ok = KIND_CLIENT, step.get("status") not in ("timeout", "unavailable")
        elif kind == "retrieval":
            name, attrs = "kb.search", {"batondesk.hits": len(step.get("hits") or [])}
            span_kind, ok = KIND_INTERNAL, True
        else:
            continue
        duration = int(float(step.get("latency_ms") or 0) * 1_000_000)
        spans.append(
            {
                "traceId": trace_id,
                "spanId": secrets.token_hex(8),
                "parentSpanId": root_id,
                "name": name,
                "kind": span_kind,
                "startTimeUnixNano": str(cursor),
                "endTimeUnixNano": str(cursor + duration),
                "attributes": _attrs(attrs),
                "status": {"code": STATUS_OK if ok else STATUS_ERROR},
            }
        )
        cursor += duration
    resource = {"attributes": _attrs({"service.name": service_name, "service.version": version})}
    return {"resourceSpans": [{"resource": resource, "scopeSpans": [{"scope": {"name": SCOPE}, "spans": spans}]}]}


async def export_trace(
    client: httpx.AsyncClient, endpoint: str, body: dict[str, Any], headers: dict[str, str] | None = None, *, timeout_s: float = 2.0
) -> bool:
    """실패해도 예외를 밖으로 내지 않는다(상담이 우선이다)."""
    url = endpoint.rstrip("/") + "/v1/traces"
    try:
        response = await client.post(url, json=body, headers={"content-type": "application/json", **(headers or {})}, timeout=timeout_s)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        # 상태 코드만 남긴다(401 은 인증 값, 400·415 는 본문 형식 문제). 응답 본문과 헤더는 남기지 않는다.
        log.warning("otlp export failed: HTTP %s", exc.response.status_code)
        return False
    except httpx.HTTPError as exc:
        log.warning("otlp export failed: %s", type(exc).__name__)
        return False
    return True
