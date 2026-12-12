from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import (
    Any,
    AsyncContextManager,
    AsyncIterator,
    Awaitable,
    Mapping,
    Protocol,
    TypeAlias,
    TypeVar,
    cast,
)

import aiohttp

from app.core.clients.codex import (
    codex_transport_error_message,
)
from app.core.config.settings import Settings, get_settings
from app.core.errors import (
    OpenAIErrorDetail,
    OpenAIErrorEnvelope,
    ResponseFailedEvent,
    openai_error,
    response_failed_event,
)
from app.core.openai.models import OpenAIError
from app.core.openai.parsing import (
    parse_error_payload,
)
from app.core.resilience.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerOpenError,
    _is_server_error,
    get_circuit_breaker_for_account,
)
from app.core.types import JsonValue
from app.core.upstream_proxy import ResolvedUpstreamRoute
from app.core.utils.json_guards import is_json_mapping
from app.core.utils.request_id import get_request_id

_ERROR_TYPE_CODE_MAP = {
    "rate_limit_exceeded": "rate_limit_exceeded",
    "usage_not_included": "usage_not_included",
    "insufficient_quota": "insufficient_quota",
    "quota_exceeded": "quota_exceeded",
}


R = TypeVar("R")


@dataclass(slots=True)
class UpstreamProxyRouteTrace:
    mode: str | None = None
    pool_id: str | None = None
    endpoint_id: str | None = None
    fallback_used: bool | None = None

    def record(self, *, route: ResolvedUpstreamRoute, fallback_used: bool) -> None:
        self.mode = route.mode
        self.pool_id = route.pool_id
        self.endpoint_id = route.endpoint_id
        self.fallback_used = fallback_used

    def record_direct(self) -> None:
        self.mode = "direct"
        self.pool_id = None
        self.endpoint_id = None
        self.fallback_used = None


def _codex_route_transport_error_message(
    *,
    route: ResolvedUpstreamRoute | None,
    route_trace: UpstreamProxyRouteTrace | None,
    operation: str,
    exc: Exception,
) -> str:
    if route is None:
        return str(exc) or "Request to upstream failed"
    endpoint_id = route_trace.endpoint_id if route_trace is not None and route_trace.endpoint_id else route.endpoint_id
    return codex_transport_error_message(operation, endpoint_id, exc)


@asynccontextmanager
async def _service_circuit_breaker_context(
    cm: AsyncContextManager[aiohttp.ClientResponse],
    *,
    settings: Settings | None = None,
    account_id: str | None = None,
    search: bool = False,
) -> AsyncIterator[aiohttp.ClientResponse]:

    effective_settings = settings or get_settings()
    cb = get_circuit_breaker_for_account(account_id, effective_settings, search=search) if account_id else None
    is_probe = False
    if cb is not None:
        try:
            is_probe = await cb.pre_call_check()
        except BaseException:
            close = getattr(cm, "close", None)
            if callable(close):
                close()
            raise
    resp_ref: aiohttp.ClientResponse | None = None
    try:
        async with cm as resp:
            resp_ref = resp
            yield resp
        if cb is not None:
            if hasattr(resp, "status") and resp.status >= 500:
                await cb._record_failure(Exception(f"HTTP {resp.status}"))
            else:
                await cb._record_success()
    except CircuitBreakerOpenError:
        raise
    except Exception as e:
        if cb is not None:
            if (
                resp_ref is not None
                and hasattr(resp_ref, "status")
                and resp_ref.status < 500
                and not _is_server_error(e)
            ):
                await cb._record_success()
            else:
                await cb._record_failure(e)
        raise
    finally:
        if is_probe and cb is not None:
            await cb.release_half_open_probe()


_HELD_HALF_OPEN_PROBE_FLAG = "_agent_lb_half_open_probe_held"
_HELD_HALF_OPEN_PROBE_BREAKER = "_agent_lb_half_open_probe_breaker"


def _bind_half_open_probe(
    websocket: aiohttp.ClientWebSocketResponse,
    circuit_breaker: "CircuitBreaker",
) -> None:
    setattr(websocket, _HELD_HALF_OPEN_PROBE_FLAG, True)
    setattr(websocket, _HELD_HALF_OPEN_PROBE_BREAKER, circuit_breaker)


async def _release_bound_half_open_probe(websocket: aiohttp.ClientWebSocketResponse | None) -> None:
    if websocket is None or not getattr(websocket, _HELD_HALF_OPEN_PROBE_FLAG, False):
        return
    circuit_breaker = cast("CircuitBreaker | None", getattr(websocket, _HELD_HALF_OPEN_PROBE_BREAKER, None))
    setattr(websocket, _HELD_HALF_OPEN_PROBE_FLAG, False)
    setattr(websocket, _HELD_HALF_OPEN_PROBE_BREAKER, None)
    if circuit_breaker is not None:
        await circuit_breaker.release_half_open_probe()


class StreamIdleTimeoutError(Exception):
    pass


class StreamEventTooLargeError(Exception):
    def __init__(self, size_bytes: int, limit_bytes: int) -> None:
        super().__init__(f"SSE event exceeded {limit_bytes} bytes (received {size_bytes} bytes)")
        self.size_bytes = size_bytes
        self.limit_bytes = limit_bytes


class ErrorResponseProtocol(Protocol):
    status: int
    reason: str | None

    async def json(self, *, content_type: str | None = None) -> JsonValue: ...

    async def text(self, *, encoding: str | None = None, errors: str = "strict") -> str: ...


class SSEContentProtocol(Protocol):
    def iter_chunked(self, size: int) -> "SSEChunkIteratorProtocol": ...


class SSEChunkIteratorProtocol(Protocol):
    def __aiter__(self) -> "SSEChunkIteratorProtocol": ...

    def __anext__(self) -> Awaitable[bytes]: ...


class SSEResponseProtocol(Protocol):
    content: SSEContentProtocol


ErrorResponse: TypeAlias = aiohttp.ClientResponse | ErrorResponseProtocol
SSEResponse: TypeAlias = aiohttp.ClientResponse | SSEResponseProtocol


class _CodexSSEContent:
    def __init__(self, response: Any) -> None:
        self._response = response

    def iter_any(self) -> "SSEChunkIteratorProtocol":
        return cast(SSEChunkIteratorProtocol, self._response.aiter_content())

    def iter_chunked(self, size: int) -> "SSEChunkIteratorProtocol":
        del size
        return cast(SSEChunkIteratorProtocol, self._response.aiter_content())


class _CodexSSEResponse:
    reason: str | None = None

    def __init__(self, response: Any) -> None:
        self._response = response
        self.status = _codex_response_status(response)
        self.content = _CodexSSEContent(response)

    async def json(self, *, content_type: str | None = None) -> JsonValue:
        del content_type
        return cast(JsonValue, await _codex_response_json(self._response))

    async def text(self, *, encoding: str | None = None, errors: str = "strict") -> str:
        del encoding, errors
        return await _codex_response_text(self._response)


class ProxyResponseError(Exception):
    status_code: int
    payload: OpenAIErrorEnvelope

    def __init__(
        self,
        status_code: int,
        payload: OpenAIErrorEnvelope,
        *,
        failure_phase: str | None = None,
        retryable_same_contract: bool = False,
        failure_detail: str | None = None,
        failure_exception_type: str | None = None,
        upstream_status_code: int | None = None,
        upstream_error_code: str | None = None,
    ) -> None:
        super().__init__(f"Proxy response error ({status_code})")
        self.status_code = status_code
        self.payload = payload
        self.failure_phase = failure_phase
        self.retryable_same_contract = retryable_same_contract
        self.failure_detail = failure_detail
        self.failure_exception_type = failure_exception_type
        self.upstream_status_code = upstream_status_code
        self.upstream_error_code = upstream_error_code


def _error_details_from_envelope(payload: OpenAIErrorEnvelope) -> tuple[str | None, str | None]:
    error = payload.get("error")
    if not isinstance(error, dict):
        return None, None
    code = error.get("code")
    message = error.get("message")
    return code if isinstance(code, str) else None, message if isinstance(message, str) else None


def _error_details_from_failed_event(payload: ResponseFailedEvent) -> tuple[str | None, str | None]:
    response = payload.get("response")
    if not isinstance(response, dict):
        return None, None
    error = response.get("error")
    if not isinstance(error, dict):
        return None, None
    code = error.get("code")
    message = error.get("message")
    return code if isinstance(code, str) else None, message if isinstance(message, str) else None


def _extract_json_object_from_text(text: str) -> JsonValue | None:
    if not text:
        return None
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        return value
    return None


def _normalize_error_code(code: str | None, error_type: str | None) -> str:
    if code:
        normalized_code = code.lower()
        mapped = _ERROR_TYPE_CODE_MAP.get(normalized_code)
        return mapped or normalized_code
    normalized_type = error_type.lower() if error_type else None
    if normalized_type:
        mapped = _ERROR_TYPE_CODE_MAP.get(normalized_type)
        return mapped or normalized_type
    return "upstream_error"


async def _error_response_body(resp: ErrorResponse) -> tuple[object | None, str | None]:
    try:
        return await resp.json(content_type=None), None
    except Exception:
        return None, await resp.text()


def _error_event_from_response_body(
    resp: ErrorResponse,
    *,
    data: object | None,
    text: str | None,
) -> ResponseFailedEvent:
    fallback_message = f"Upstream error: HTTP {resp.status}"
    if resp.reason:
        fallback_message += f" {resp.reason}"
    if data is None:
        message = (text or "").strip() or fallback_message
        return response_failed_event("upstream_error", message, response_id=get_request_id())

    if is_json_mapping(data):
        payload_data = cast(dict[str, JsonValue], data)
        error = parse_error_payload(payload_data)
        if error:
            payload = error.model_dump(exclude_none=True)
            event = response_failed_event(
                _normalize_error_code(payload.get("code"), payload.get("type")),
                payload.get("message", fallback_message),
                error_type=payload.get("type") or "server_error",
                response_id=get_request_id(),
                error_param=payload.get("param"),
            )
            for key in ("plan_type", "resets_at", "resets_in_seconds"):
                if key in payload:
                    event["response"]["error"][key] = payload[key]
            return event
        message = _extract_upstream_message(payload_data)
        if message:
            return response_failed_event("upstream_error", message, response_id=get_request_id())
    return response_failed_event("upstream_error", fallback_message, response_id=get_request_id())


async def _error_event_from_response(resp: ErrorResponse) -> ResponseFailedEvent:
    data, text = await _error_response_body(resp)
    return _error_event_from_response_body(resp, data=data, text=text)


def _error_payload_from_response_body(
    resp: ErrorResponse,
    *,
    data: object | None,
    text: str | None,
) -> OpenAIErrorEnvelope:
    fallback_message = f"Upstream error: HTTP {resp.status}"
    if resp.reason:
        fallback_message += f" {resp.reason}"
    if data is None:
        message = (text or "").strip() or fallback_message
        return openai_error("upstream_error", message)

    if is_json_mapping(data):
        payload_data = cast(dict[str, JsonValue], data)
        error = parse_error_payload(payload_data)
        if error:
            return {"error": _openai_error_detail(error)}
        message = _extract_upstream_message(payload_data)
        if message:
            return openai_error("upstream_error", message)
    return openai_error("upstream_error", fallback_message)


async def _error_payload_from_response(resp: ErrorResponse) -> OpenAIErrorEnvelope:
    data, text = await _error_response_body(resp)
    return _error_payload_from_response_body(resp, data=data, text=text)


def _openai_error_detail(error: OpenAIError) -> OpenAIErrorDetail:
    detail: OpenAIErrorDetail = {}
    if error.message is not None:
        detail["message"] = error.message
    if error.type is not None:
        detail["type"] = error.type
    if error.code is not None:
        detail["code"] = error.code
    if error.param is not None:
        detail["param"] = error.param
    if error.plan_type is not None:
        detail["plan_type"] = error.plan_type
    if error.resets_at is not None:
        detail["resets_at"] = error.resets_at
    if error.resets_in_seconds is not None:
        detail["resets_in_seconds"] = error.resets_in_seconds
    return detail


def _extract_upstream_message(data: Mapping[str, JsonValue]) -> str | None:
    for key in ("message", "detail", "error"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


async def _error_payload_from_raw_body(resp: ErrorResponse, body: bytes) -> OpenAIErrorEnvelope:
    try:
        data: object | None = json.loads(body)
        text = None
    except Exception:
        data = None
        text = body.decode("utf-8", errors="replace")
    return _error_payload_from_response_body(resp, data=data, text=text)


def _codex_response_status(response: Any) -> int:
    value = getattr(response, "status_code", getattr(response, "status", None))
    if value is None:
        return 0
    return int(value)


async def _codex_response_json(response: Any) -> Any:
    json_method = getattr(response, "json", None)
    if callable(json_method):
        result = json_method()
        if asyncio.iscoroutine(result):
            return await result
        return result
    text = await _codex_response_text(response)
    return json.loads(text)


async def _codex_response_text(response: Any) -> str:
    text_value = getattr(response, "text", None)
    if isinstance(text_value, str):
        return text_value
    content = await _codex_response_body(response)
    return content.decode("utf-8", errors="replace")


async def _codex_response_body(response: Any) -> bytes:
    content = getattr(response, "content", None)
    if isinstance(content, bytes):
        return content
    if isinstance(content, str):
        return content.encode()
    acontent = getattr(response, "acontent", None)
    if callable(acontent):
        result = acontent()
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, bytes):
            return result
        if isinstance(result, str):
            return result.encode()
    read = getattr(response, "read", None)
    if callable(read):
        result = read()
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, bytes):
            return result
        if isinstance(result, str):
            return result.encode()
    return b""


def _codex_response_headers(response: Any) -> dict[str, str]:
    headers = getattr(response, "headers", {}) or {}
    return {str(key): str(value) for key, value in headers.items()}


async def _codex_error_payload_from_response(response: Any) -> OpenAIErrorEnvelope:
    body = await _codex_response_body(response)
    status = _codex_response_status(response)
    try:
        data: object | None = json.loads(body)
        text = None
    except Exception:
        data = None
        text = body.decode("utf-8", errors="replace")
    if is_json_mapping(data):
        payload_data = cast(dict[str, JsonValue], data)
        error = parse_error_payload(payload_data)
        if error:
            return {"error": _openai_error_detail(error)}
        message = _extract_upstream_message(payload_data)
        if message:
            return openai_error("upstream_error", message)
    message = (text or "").strip() or f"Upstream error: HTTP {status}"
    return openai_error("upstream_error", message)
