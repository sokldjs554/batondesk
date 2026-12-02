"""LangChain을 통한 Claude 호출. 요청 형식과 재시도·비용 기록은 기존과 같다."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Mapping
from contextvars import ContextVar
from typing import Any, cast

import anthropic
from langchain.chat_models import init_chat_model
from langchain.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage

from batondesk.llm.base import LLMError, LLMRequest, LLMResponse, ToolCall, Usage

# LangChain 응답에는 Anthropic의 HTTP request-id가 없다. 호출마다 헤더를 따로 수집한다.
_request_ids: ContextVar[list[str] | None] = ContextVar("anthropic_request_ids", default=None)


async def _capture_request_id(response: Any) -> None:
    ids = _request_ids.get()
    if ids is not None and (request_id := response.headers.get("request-id")):
        ids.append(request_id)


def _messages(request: LLMRequest) -> list[AnyMessage]:
    messages: list[AnyMessage] = [SystemMessage(content=[{"type": "text", "text": request.system, "cache_control": {"type": "ephemeral"}}])]
    for message in request.messages:
        content = message["content"]
        if message["role"] == "assistant":
            # 서명된 thinking 블록과 도구 호출을 보존한다.
            messages.append(AIMessage(content=content))
        elif isinstance(content, str):
            messages.append(HumanMessage(content=content))
        else:
            for block in content:
                if block["type"] == "tool_result":
                    messages.append(
                        ToolMessage(
                            content=block["content"],
                            tool_call_id=block["tool_use_id"],
                            status="error" if block.get("is_error") else "success",
                        )
                    )
                else:
                    messages.append(HumanMessage(content=[block]))
    return messages


class AnthropicLLM:
    engine = "anthropic"

    def __init__(
        self,
        *,
        timeout_s: float = 60.0,
        max_attempts: int = 3,
        api_key: str | None = None,
        http_client: Any = None,
        thinking_off: frozenset[str] = frozenset(),
    ) -> None:
        self._http_client = http_client if http_client is not None else anthropic.DefaultAsyncHttpxClient()
        self._http_client.event_hooks["response"].append(_capture_request_id)
        self._timeout_s = timeout_s
        self._api_key = api_key
        self.max_attempts = max_attempts
        self.thinking_off = thinking_off  # 사고를 끌 호출 종류(LLMRequest.purpose)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        output_config: dict[str, Any] = {"effort": request.effort}
        if request.output_schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": request.output_schema}
        model = init_chat_model(
            f"anthropic:{request.model}",
            api_key=self._api_key,
            max_tokens=request.max_tokens,
            timeout=self._timeout_s,
            max_retries=0,
            default_headers={"anthropic-version": "2026-10-21"},
            thinking={"type": "disabled" if request.purpose in self.thinking_off else "adaptive"},
            output_config=output_config,
            output_version="v0",
            http_async_client=self._http_client,
        )
        runnable = model.bind_tools(request.tools) if request.tools else model
        messages = _messages(request)
        last_error: LLMError | None = None
        for attempt in range(1, self.max_attempts + 1):
            ids: list[str] = []
            scope = _request_ids.set(ids)
            started = time.perf_counter()
            try:
                message = await runnable.ainvoke(messages)
            except anthropic.APIError as wrapped:
                # LangChain may reclassify SDK errors; use the original error if available.
                exc = wrapped.__cause__ if isinstance(wrapped.__cause__, anthropic.APIError) else wrapped
                if isinstance(exc, anthropic.RateLimitError):
                    kind = "rate_limit"
                elif isinstance(exc, anthropic.APITimeoutError):
                    kind = "timeout"
                elif isinstance(exc, anthropic.APIConnectionError):
                    kind = "connection"
                elif isinstance(exc, anthropic.AuthenticationError):
                    raise LLMError(str(exc), kind="auth", attempts=attempt) from wrapped
                elif isinstance(exc, anthropic.APIStatusError):
                    if exc.status_code < 500:
                        raise LLMError(str(exc), kind="bad_request", attempts=attempt) from wrapped
                    kind = "server"
                else:
                    raise
                last_error = LLMError(str(exc), kind=kind, attempts=attempt)
            else:
                latency_ms = round((time.perf_counter() - started) * 1000, 1)
                if not isinstance(message, AIMessage):
                    raise LLMError("Claude 응답 형식이 올바르지 않습니다", kind="server", attempts=attempt)
                return self._parse(message, request, latency_ms, attempt, ids[-1] if ids else None)
            finally:
                _request_ids.reset(scope)
            if attempt < self.max_attempts:
                await asyncio.sleep(min(8.0, 0.6 * 2 ** (attempt - 1)) + random.random() * 0.4)
        assert last_error is not None
        raise last_error

    @staticmethod
    def _parse(message: AIMessage, request: LLMRequest, latency_ms: float, attempts: int, request_id: str | None) -> LLMResponse:
        metadata = message.response_metadata
        served = str(metadata.get("model") or metadata.get("model_name") or "")
        if not served.startswith(request.model):
            raise LLMError(f"요청한 모델({request.model})과 응답 모델({served})이 다릅니다", kind="server", attempts=attempts)

        raw_content = [{"type": "text", "text": message.content}] if isinstance(message.content, str) else message.content
        tool_calls = [ToolCall(id=call["id"], name=call["name"], input=call["args"]) for call in message.tool_calls if call["id"]]
        usage = message.usage_metadata
        details = cast(Mapping[str, int], usage.get("input_token_details", {})) if usage else {}
        read = details.get("cache_read") or 0
        created = details.get("cache_creation") or (
            (details.get("ephemeral_5m_input_tokens") or 0) + (details.get("ephemeral_1h_input_tokens") or 0)
        )
        # LangChain counts cached tokens in the total; the existing billing model counts them separately.
        uncached = max(0, usage["input_tokens"] - read - created) if usage else 0
        return LLMResponse(
            text="".join(b["text"] for b in raw_content if isinstance(b, dict) and b.get("type") == "text"),
            tool_calls=tool_calls,
            stop_reason=str(metadata.get("stop_reason") or metadata.get("finish_reason")),
            model=served,
            usage=Usage(
                input_tokens=uncached,
                output_tokens=usage["output_tokens"] if usage else 0,
                cache_read_input_tokens=read,
                cache_creation_input_tokens=created,
            ),
            latency_ms=latency_ms,
            attempts=attempts,
            request_id=request_id,
            refusal_category=(metadata.get("stop_details") or {}).get("category"),
            raw_content=raw_content,
            engine="anthropic",
        )
