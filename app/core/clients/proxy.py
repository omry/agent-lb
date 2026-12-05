from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import random
import time
from typing import (
    Any,
    AsyncContextManager,
    AsyncIterator,
    Awaitable,
    Callable,
    Final,
    Mapping,
    cast,
)
from urllib.parse import urlparse, urlunparse

import aiohttp
from aiohttp import hdrs
from aiohttp.client_ws import DEFAULT_WS_CLIENT_TIMEOUT, WebSocketDataQueue
from aiohttp.http_websocket import WS_KEY, WebSocketReader, WebSocketWriter
from curl_cffi.const import CurlWsFlag
from multidict import CIMultiDict

from app.core.clients import upstream_body
from app.core.clients.codex import (
    CodexClient,
    CodexTransportError,
    require_route_or_direct_egress_opt_in,
)
from app.core.clients.codex_pool import acquire_codex_client, release_codex_client
from app.core.clients.http import lease_http_session
from app.core.clients.proxy_codex_control import (
    CodexControlResponse,
    codex_control_request,
)
from app.core.clients.proxy_compact import (
    _CompactCommandTransport,
    _is_retryable_compact_status,
    compact_responses,
)
from app.core.clients.proxy_errors import (
    _ERROR_TYPE_CODE_MAP,
    ErrorResponseProtocol,
    ProxyResponseError,
    R,
    SSEChunkIteratorProtocol,
    SSEContentProtocol,
    SSEResponse,
    SSEResponseProtocol,
    StreamEventTooLargeError,
    StreamIdleTimeoutError,
    UpstreamProxyRouteTrace,
    _bind_half_open_probe,
    _codex_error_payload_from_response,
    _codex_response_body,
    _codex_response_headers,
    _codex_response_json,
    _codex_response_status,
    _codex_response_text,
    _codex_route_transport_error_message,
    _CodexSSEContent,
    _CodexSSEResponse,
    _error_details_from_envelope,
    _error_details_from_failed_event,
    _error_event_from_response,
    _error_event_from_response_body,
    _error_payload_from_raw_body,
    _error_payload_from_response,
    _error_payload_from_response_body,
    _error_response_body,
    _extract_json_object_from_text,
    _extract_upstream_message,
    _normalize_error_code,
    _openai_error_detail,
    _release_bound_half_open_probe,
    _service_circuit_breaker_context,
)
from app.core.clients.proxy_images import (
    _BLOCKED_LITERAL_HOSTS,
    _IMAGE_INLINE_CHUNK_SIZE,
    _IMAGE_INLINE_MAX_BYTES,
    _IMAGE_INLINE_TIMEOUT_SECONDS,
    ImageFetchContent,
    ImageFetchResponse,
    ImageFetchSession,
    SafeImageFetchTarget,
    _as_image_fetch_session,
    _build_pinned_request_url,
    _fetch_image_data_url,
    _inline_content_images,
    _inline_input_image_urls,
    _is_disallowed_ip,
    _parse_ip_literal,
    _resolve_global_ips,
    _resolve_safe_image_fetch_target,
)
from app.core.clients.proxy_payload_slim import (
    _RESPONSE_CREATE_IMAGE_OMISSION_NOTICE,
    _RESPONSE_CREATE_TOOL_OUTPUT_OMISSION_NOTICE,
    _UPSTREAM_RESPONSE_CREATE_MAX_BYTES,
    _UPSTREAM_RESPONSE_CREATE_WARN_BYTES,
    _WEBSOCKET_RESPONSE_CREATE_EXCLUDED_FIELDS,
    _build_websocket_response_create_payload,
    _is_inline_image_reference,
    _prepare_websocket_response_create_payload,
    _response_create_inline_image_notice_item,
    _response_create_inline_image_notice_part,
    _response_create_recent_suffix_start,
    _response_create_too_large_error_envelope,
    _should_slim_historical_tool_output,
    _slim_historical_response_content,
    _slim_historical_response_content_part,
    _slim_historical_response_input_item,
    _slim_response_create_payload_for_upstream,
)
from app.core.clients.proxy_thread_goal import (
    thread_goal_request,
)
from app.core.clients.proxy_transcribe import (
    _TRANSCRIBE_FORWARD_HEADER_PREFIXES,
    _build_upstream_transcribe_headers,
    _summarize_transcription_payload,
    _transcribe_audio_with_session,
    transcribe_audio,
)
from app.core.clients.proxy_transport_helpers import (
    _COMPACT_CONNECT_TIMEOUT_OVERRIDE,
    _COMPACT_TOTAL_TIMEOUT_OVERRIDE,
    _HOP_BY_HOP_HEADER_NAMES,
    _STREAM_CONNECT_TIMEOUT_OVERRIDE,
    _STREAM_IDLE_TIMEOUT_OVERRIDE,
    _STREAM_TOTAL_TIMEOUT_OVERRIDE,
    _TRANSCRIBE_CONNECT_TIMEOUT_OVERRIDE,
    _TRANSCRIBE_TOTAL_TIMEOUT_OVERRIDE,
    _UPSTREAM_TRACE_HEADER_ALLOWLIST,
    _build_upstream_headers,
    _build_upstream_websocket_headers,
    _effective_compact_connect_timeout,
    _effective_compact_total_timeout,
    _effective_stream_timeout,
    _effective_transcribe_connect_timeout,
    _effective_transcribe_total_timeout,
    _interesting_upstream_header_keys,
    _json_body_kwargs,
    _maybe_log_upstream_request_complete,
    _maybe_log_upstream_request_start,
    _remaining_total_timeout,
    _should_drop_inbound_header,
    _summarize_input_value,
    _summarize_json_payload,
    _summarize_upstream_target,
    filter_inbound_headers,
    override_stream_timeouts,
    pop_compact_timeout_overrides,
    pop_stream_timeout_overrides,
    pop_transcribe_timeout_overrides,
    push_compact_timeout_overrides,
    push_stream_timeout_overrides,
    push_transcribe_timeout_overrides,
)
from app.core.config.settings import Settings, get_settings
from app.core.conversation_archive import archive_json, archive_text
from app.core.errors import (
    OpenAIErrorEnvelope,
    openai_error,
    response_failed_event,
)
from app.core.openai.model_registry import get_model_registry
from app.core.openai.parsing import (
    parse_error_payload,
    parse_sse_event,
)
from app.core.openai.requests import ResponsesRequest
from app.core.resilience.circuit_breaker import (
    CircuitBreakerOpenError,
    get_circuit_breaker_for_account,
)
from app.core.types import JsonObject, JsonValue
from app.core.upstream_proxy import ResolvedUpstreamRoute
from app.core.utils.request_id import get_request_id
from app.core.utils.sse import (
    ChunkIdleTimeoutError,
    format_sse_event,
    iter_idle_bounded_chunks,
)
from app.core.utils.sse import (
    find_sse_separator as _find_sse_separator,
)
from app.core.utils.sse import (
    pop_sse_event as _pop_sse_event,
)

_SSE_EVENT_TYPE_ALIASES = {
    "response.text.delta": "response.output_text.delta",
    "response.audio.delta": "response.output_audio.delta",
    "response.audio_transcript.delta": "response.output_audio_transcript.delta",
}


_RESPONSE_STREAM_TERMINAL_EVENT_TYPES = frozenset(
    {
        "response.completed",
        "response.failed",
        "response.incomplete",
    }
)


_SSE_READ_CHUNK_SIZE = 1 * 1024


_WEBSOCKET_TRANSPORT_HEADROOM_BYTES: Final[int] = 2 * 1024 * 1024


_NATIVE_CODEX_ORIGINATORS = frozenset(
    {
        "Codex Desktop",
        "codex_atlas",
        "codex_chatgpt_desktop",
        "codex_cli_rs",
        "codex_exec",
        "codex_vscode",
    }
)


_NATIVE_CODEX_STREAM_HEADER_KEYS = frozenset(
    {
        "x-codex-turn-state",
        "x-codex-turn-metadata",
        "x-codex-beta-features",
    }
)


_AUTO_WEBSOCKET_HANDSHAKE_FALLBACK_STATUSES = frozenset({426})


_WEBSOCKET_HANDSHAKE_ERROR_HINTS = (
    ("account_deactivated", "account has been deactivated"),
    ("usage_not_included", "usage not included"),
    ("insufficient_quota", "insufficient quota"),
    ("quota_exceeded", "quota exceeded"),
    ("usage_limit_reached", "usage limit reached"),
    ("rate_limit_exceeded", "rate limit"),
)


logger = logging.getLogger(__name__)


_EDGE_REJECT_RETRY_WINDOW_SECONDS = 180.0


_EDGE_REJECT_FIRST_BACKOFF_SECONDS = 1.0


_EDGE_REJECT_MAX_BACKOFF_SECONDS = 30.0


def _infer_websocket_handshake_error_code(status: int | None, message: str) -> str:
    lowered = message.lower()
    for code, hint in _WEBSOCKET_HANDSHAKE_ERROR_HINTS:
        if hint in lowered:
            return code
    if status == 401:
        return "invalid_api_key"
    if status == 404:
        return "not_found"
    if status == 429:
        return "rate_limit_exceeded"
    return "upstream_error"


def edge_rejection_retry_delay(attempt: int, rejected_for: float, *, budget: float | None = None) -> float | None:

    ceiling = min(_EDGE_REJECT_MAX_BACKOFF_SECONDS, _EDGE_REJECT_FIRST_BACKOFF_SECONDS * 2 ** (attempt - 1))
    delay = random.uniform(ceiling / 2, ceiling)
    limit = _EDGE_REJECT_RETRY_WINDOW_SECONDS if budget is None else min(_EDGE_REJECT_RETRY_WINDOW_SECONDS, budget)
    if rejected_for + delay > limit:
        return None
    return delay


def _is_bare_edge_rejection(exc: aiohttp.WSServerHandshakeError) -> bool:

    if exc.status != 403:
        return False
    extracted = _extract_json_object_from_text(exc.message or "")
    return extracted is None or parse_error_payload(extracted) is None


def _error_payload_from_websocket_handshake_error(exc: aiohttp.WSServerHandshakeError) -> OpenAIErrorEnvelope:
    message = exc.message or str(exc)
    extracted = _extract_json_object_from_text(message)
    if extracted is not None:
        error = parse_error_payload(extracted)
        if error is not None:
            return {"error": _openai_error_detail(error)}

    code = _infer_websocket_handshake_error_code(exc.status, message)
    if code == "invalid_api_key":
        return openai_error(code, message, error_type="authentication_error")
    if code == "not_found":
        return openai_error(code, message, error_type="invalid_request_error")
    if code == "rate_limit_exceeded":
        return openai_error(code, message, error_type="rate_limit_error")
    return openai_error(code, message)


async def _iter_sse_events(
    resp: SSEResponse,
    idle_timeout_seconds: float,
    max_event_bytes: int,
) -> AsyncIterator[str]:
    buffer = bytearray()
    iter_any = getattr(resp.content, "iter_any", None)
    chunks = iter_any() if callable(iter_any) else resp.content.iter_chunked(_SSE_READ_CHUNK_SIZE)
    try:
        async for chunk in iter_idle_bounded_chunks(chunks, idle_seconds=idle_timeout_seconds):
            if not chunk:
                continue
            if not buffer:
                sep = _find_sse_separator(chunk)
                if sep is not None and sep[0] + sep[1] == len(chunk):
                    if len(chunk) > max_event_bytes:
                        raise StreamEventTooLargeError(len(chunk), max_event_bytes)
                    if chunk.strip():
                        yield chunk.decode("utf-8", errors="replace")
                    continue
            buffer.extend(chunk)
            while True:
                raw_event = _pop_sse_event(buffer)
                if raw_event is None:
                    if len(buffer) > max_event_bytes:
                        raise StreamEventTooLargeError(len(buffer), max_event_bytes)
                    break
                if len(raw_event) > max_event_bytes:
                    raise StreamEventTooLargeError(len(raw_event), max_event_bytes)
                if raw_event.strip():
                    yield raw_event.decode("utf-8", errors="replace")
    except ChunkIdleTimeoutError:
        raise StreamIdleTimeoutError() from None
    if buffer:
        if len(buffer) > max_event_bytes:
            raise StreamEventTooLargeError(len(buffer), max_event_bytes)
        yield bytes(buffer).decode("utf-8", errors="replace")


def _normalize_sse_data_line(line: str) -> str:
    if not line.startswith("data:"):
        return line
    data = line[5:].strip()
    if not data or data == "[DONE]":
        return line
    try:
        payload = json.loads(data)
    except json.JSONDecodeError:
        return line
    if not isinstance(payload, dict):
        return line
    event_type = payload.get("type")
    if isinstance(event_type, str) and event_type in _SSE_EVENT_TYPE_ALIASES:
        payload["type"] = _SSE_EVENT_TYPE_ALIASES[event_type]
        return f"data: {json.dumps(payload, ensure_ascii=True, separators=(',', ':'))}"
    return line


def _normalize_sse_event_block(event_block: str) -> str:
    if not event_block:
        return event_block

    if not any(alias in event_block for alias in _SSE_EVENT_TYPE_ALIASES):
        return event_block

    if event_block.endswith("\r\n\r\n"):
        line_separator = "\r\n"
        terminator = "\r\n\r\n"
        body = event_block[: -len(terminator)]
    elif event_block.endswith("\n\n"):
        line_separator = "\n"
        terminator = "\n\n"
        body = event_block[: -len(terminator)]
    else:
        line_separator = "\r\n" if "\r\n" in event_block else "\n"
        terminator = ""
        body = event_block

    lines = body.splitlines()
    if not lines:
        return event_block

    normalized_lines: list[str] = []
    changed = False
    for line in lines:
        normalized_line = _normalize_sse_data_line(line)
        if normalized_line != line:
            changed = True
        normalized_lines.append(normalized_line)
    if not changed:
        return event_block

    normalized = line_separator.join(normalized_lines)
    if terminator:
        return normalized + terminator
    return normalized


def _normalize_stream_event_payload(payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
    event_type = payload.get("type")
    if isinstance(event_type, str) and event_type in _SSE_EVENT_TYPE_ALIASES:
        normalized = dict(payload)
        normalized["type"] = _SSE_EVENT_TYPE_ALIASES[event_type]
        return normalized
    error = parse_error_payload(payload)
    if error is not None:
        detail = error.model_dump(exclude_none=True)
        event = response_failed_event(
            _normalize_error_code(detail.get("code"), detail.get("type")),
            detail.get("message", "Upstream websocket error"),
            error_type=detail.get("type") or "server_error",
            response_id=get_request_id(),
            error_param=detail.get("param"),
        )
        for key in ("plan_type", "resets_at", "resets_in_seconds"):
            if key in detail:
                event["response"]["error"][key] = detail[key]
        return cast(dict[str, JsonValue], event)
    if event_type == "error":
        message = _extract_upstream_message(payload) or "Upstream websocket error"
        code = payload.get("code")
        error_type = payload.get("error_type") or payload.get("type")
        normalized_code = _normalize_error_code(
            code if isinstance(code, str) else None,
            error_type if isinstance(error_type, str) else None,
        )
        if not isinstance(code, str) and normalized_code == "error":
            normalized_code = "upstream_error"
        return cast(
            dict[str, JsonValue],
            response_failed_event(
                normalized_code,
                message,
                error_type=error_type if isinstance(error_type, str) and error_type != "error" else "server_error",
                response_id=get_request_id(),
            ),
        )
    return payload


def _to_websocket_upstream_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme == "https":
        scheme = "wss"
    elif parsed.scheme == "http":
        scheme = "ws"
    else:
        scheme = parsed.scheme
    return urlunparse((scheme, parsed.netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))


def _configured_stream_transport(
    *,
    transport: str,
    transport_override: str | None = None,
) -> str:
    return transport_override if transport_override is not None else transport


def _has_native_codex_transport_headers(headers: Mapping[str, str]) -> bool:
    normalized = {key.lower(): value for key, value in headers.items()}
    originator = normalized.get("originator")
    if _is_native_codex_originator(originator):
        return True
    return any(key in normalized for key in _NATIVE_CODEX_STREAM_HEADER_KEYS)


def _is_native_codex_originator(originator: str | None) -> bool:
    if originator is None:
        return False
    stripped = originator.strip()
    if not stripped:
        return False
    return stripped in _NATIVE_CODEX_ORIGINATORS


def _payload_uses_image_generation_tool(payload: Mapping[str, JsonValue]) -> bool:
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return False
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tool_type = tool.get("type")
        if tool_type == "image_generation":
            return True
    return False


def _ws_transport_payload_budget_bytes(settings: Settings | object) -> int:

    max_sse_event_bytes = getattr(settings, "max_sse_event_bytes", 16 * 1024 * 1024)
    return max(1 * 1024 * 1024, max_sse_event_bytes - _WEBSOCKET_TRANSPORT_HEADROOM_BYTES)


def _resolve_stream_transport(
    *,
    settings: Settings | object,
    transport: str,
    transport_override: str | None,
    model: str | None,
    headers: Mapping[str, str],
    has_image_generation_tool: bool = False,
    payload_size_estimate_bytes: int | None = None,
) -> str:
    configured = _configured_stream_transport(transport=transport, transport_override=transport_override)
    if configured == "websocket":
        return "websocket"
    if configured == "http":
        return "http"
    if payload_size_estimate_bytes is not None and payload_size_estimate_bytes > _ws_transport_payload_budget_bytes(
        settings
    ):
        return "http"
    if has_image_generation_tool:
        return "http"
    if _has_native_codex_transport_headers(headers):
        return "websocket"

    registry = get_model_registry()
    prefers_websockets = getattr(registry, "prefers_websockets", None)
    if callable(prefers_websockets):
        if prefers_websockets(model):
            return "websocket"
        return "http"

    snapshot = registry.get_snapshot()
    if snapshot is None or not isinstance(model, str):
        return "http"
    upstream_model = snapshot.models.get(model)
    if upstream_model and upstream_model.prefer_websockets:
        return "websocket"
    return "http"


def _should_fallback_to_http_after_websocket_handshake_error(
    transport_mode: str,
    exc: aiohttp.WSServerHandshakeError,
) -> bool:
    return _should_fallback_to_http_after_websocket_status(transport_mode, exc.status)


def _should_fallback_to_http_after_websocket_status(transport_mode: str, status: int | None) -> bool:
    return transport_mode == "auto" and status in _AUTO_WEBSOCKET_HANDSHAKE_FALLBACK_STATUSES


async def _open_upstream_websocket(
    *,
    session: aiohttp.ClientSession,
    url: str,
    headers: Mapping[str, str],
    connect_timeout_seconds: float,
    max_msg_size: int,
    account_id: str | None = None,
    hold_half_open_probe: bool = False,
) -> tuple[AsyncContextManager[aiohttp.ClientWebSocketResponse], aiohttp.ClientWebSocketResponse]:
    settings = get_settings()
    circuit_breaker = get_circuit_breaker_for_account(account_id, settings) if account_id else None
    is_probe = False
    if circuit_breaker is not None:
        is_probe = await circuit_breaker.pre_call_check()

    request_obj = getattr(session, "request", None)
    if not callable(request_obj):
        try:
            websocket_cm = session.ws_connect(
                url,
                headers=headers,
                receive_timeout=None,
                autoping=True,
                autoclose=True,
                max_msg_size=max_msg_size,
            )
            websocket = await asyncio.wait_for(websocket_cm.__aenter__(), timeout=connect_timeout_seconds)
            if hold_half_open_probe and is_probe and circuit_breaker is not None:
                _bind_half_open_probe(websocket, circuit_breaker)
            return websocket_cm, websocket
        except Exception as exc:
            if circuit_breaker is not None:
                await circuit_breaker._record_failure(exc)
            raise
        finally:
            if is_probe and circuit_breaker is not None and not hold_half_open_probe:
                await circuit_breaker.release_half_open_probe()
    request = cast(Callable[..., Awaitable[aiohttp.ClientResponse]], request_obj)

    request_headers = CIMultiDict(headers)
    request_headers.setdefault(hdrs.UPGRADE, "websocket")
    request_headers.setdefault(hdrs.CONNECTION, "Upgrade")
    request_headers.setdefault(hdrs.SEC_WEBSOCKET_VERSION, "13")
    sec_key = base64.b64encode(os.urandom(16)).decode()
    request_headers[hdrs.SEC_WEBSOCKET_KEY] = sec_key

    timeout = aiohttp.ClientTimeout(total=connect_timeout_seconds, sock_connect=connect_timeout_seconds)
    try:
        try:
            resp = await request(
                hdrs.METH_GET,
                url,
                headers=request_headers,
                timeout=timeout,
                read_until_eof=False,
            )
        except Exception as exc:
            if circuit_breaker is not None:
                await circuit_breaker._record_failure(exc)
            raise

        async def _raise_handshake_error(message: str) -> None:
            body_text = ""
            try:
                body_text = (await resp.text()).strip()
            except Exception:
                body_text = ""
            raise aiohttp.WSServerHandshakeError(
                resp.request_info,
                resp.history,
                message=body_text or message,
                status=resp.status,
                headers=resp.headers,
            )

        _cb_recorded = False
        try:
            if circuit_breaker is not None:
                if resp.status >= 500:
                    await circuit_breaker._record_failure(Exception(f"WebSocket handshake failed: HTTP {resp.status}"))
                    _cb_recorded = True
                elif resp.status != 101:
                    await circuit_breaker._record_success()
                    _cb_recorded = True

            if resp.status != 101:
                await _raise_handshake_error("Invalid response status")

            if resp.headers.get(hdrs.UPGRADE, "").lower() != "websocket":
                await _raise_handshake_error("Invalid upgrade header")

            if resp.headers.get(hdrs.CONNECTION, "").lower() != "upgrade":
                await _raise_handshake_error("Invalid connection header")

            response_key = resp.headers.get(hdrs.SEC_WEBSOCKET_ACCEPT, "")
            expected_key = base64.b64encode(hashlib.sha1(sec_key.encode() + WS_KEY).digest()).decode()
            if response_key != expected_key:
                await _raise_handshake_error("Invalid challenge response")

            conn = resp.connection
            assert conn is not None
            conn_proto = conn.protocol
            assert conn_proto is not None
            conn_proto.read_timeout = None

            transport = conn.transport
            assert transport is not None
            reader = WebSocketDataQueue(conn_proto, 2**16, loop=session._loop)
            conn_proto.set_parser(WebSocketReader(reader, max_msg_size), reader)
            writer = WebSocketWriter(conn_proto, transport, use_mask=True, compress=0, notakeover=False)
        except BaseException as exc:
            if circuit_breaker is not None and not _cb_recorded and isinstance(exc, Exception):
                await circuit_breaker._record_failure(exc)
                _cb_recorded = True
            resp.close()
            raise

        websocket = session._ws_response_class(
            reader,
            writer,
            None,
            resp,
            DEFAULT_WS_CLIENT_TIMEOUT,
            True,
            True,
            session._loop,
            heartbeat=None,
            compress=0,
            client_notakeover=False,
        )
        if hold_half_open_probe and is_probe and circuit_breaker is not None:
            _bind_half_open_probe(websocket, circuit_breaker)
        return websocket, websocket
    finally:
        if is_probe and circuit_breaker is not None and not hold_half_open_probe:
            await circuit_breaker.release_half_open_probe()


async def _stream_websocket_events(
    websocket: aiohttp.ClientWebSocketResponse,
    *,
    idle_timeout_seconds: float,
    total_timeout_seconds: float | None,
    max_event_bytes: int,
) -> AsyncIterator[str]:
    deadline = None if total_timeout_seconds is None else time.monotonic() + total_timeout_seconds

    while True:
        timeout_seconds = idle_timeout_seconds
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError
            timeout_seconds = min(timeout_seconds, remaining)

        try:
            message = await asyncio.wait_for(websocket.receive(), timeout=timeout_seconds)
        except asyncio.TimeoutError as exc:
            if deadline is not None and deadline - time.monotonic() <= 0:
                raise
            raise StreamIdleTimeoutError() from exc

        if message.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED}:
            break
        if message.type == aiohttp.WSMsgType.ERROR:
            exc = websocket.exception()
            if exc is None and isinstance(message.data, BaseException):
                exc = message.data
            raise exc or aiohttp.ClientError("Upstream websocket error")
        if message.type not in {aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY}:
            continue

        if message.type == aiohttp.WSMsgType.TEXT:
            text = message.data
        else:
            text = message.data.decode("utf-8", errors="replace")
        text_bytes = text.encode("utf-8")
        if len(text_bytes) > max_event_bytes:
            raise StreamEventTooLargeError(len(text_bytes), max_event_bytes)

        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        normalized = _normalize_stream_event_payload(payload)
        event_type = normalized.get("type")
        yield format_sse_event(normalized)
        if isinstance(event_type, str) and event_type in _RESPONSE_STREAM_TERMINAL_EVENT_TYPES:
            break


async def _stream_codex_websocket_events(
    websocket: Any,
    *,
    idle_timeout_seconds: float,
    total_timeout_seconds: float | None,
    max_event_bytes: int,
) -> AsyncIterator[str]:
    deadline = None if total_timeout_seconds is None else time.monotonic() + total_timeout_seconds

    while True:
        timeout_seconds = idle_timeout_seconds
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError
            timeout_seconds = min(timeout_seconds, remaining)

        try:
            data, flags = await asyncio.wait_for(websocket.recv(), timeout=timeout_seconds)
        except asyncio.TimeoutError as exc:
            if deadline is not None and deadline - time.monotonic() <= 0:
                raise
            raise StreamIdleTimeoutError() from exc

        if flags & int(CurlWsFlag.CLOSE):
            break
        if flags & int(CurlWsFlag.TEXT):
            text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)
        elif isinstance(data, bytes):
            text = data.decode("utf-8", errors="replace")
        else:
            text = str(data)
        text_bytes = text.encode("utf-8")
        if len(text_bytes) > max_event_bytes:
            raise StreamEventTooLargeError(len(text_bytes), max_event_bytes)

        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        normalized = _normalize_stream_event_payload(payload)
        event_type = normalized.get("type")
        yield format_sse_event(normalized)
        if isinstance(event_type, str) and event_type in _RESPONSE_STREAM_TERMINAL_EVENT_TYPES:
            break


async def _close_unmanaged_websocket(websocket: Any | None) -> None:
    if websocket is None:
        return
    close = getattr(websocket, "close", None)
    if not callable(close):
        return
    result = close()
    if asyncio.iscoroutine(result):
        await result


async def _stream_responses_via_websocket(
    *,
    payload_dict: JsonObject,
    url: str,
    headers: Mapping[str, str],
    client_session: aiohttp.ClientSession,
    effective_total_timeout: float,
    effective_connect_timeout: float,
    effective_idle_timeout: float,
    max_event_bytes: int,
    raise_for_status: bool,
    account_id: str | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    allow_direct_egress: bool = True,
) -> AsyncIterator[str]:
    websocket_url = _to_websocket_upstream_url(url)
    request_started_at = time.monotonic()
    request_payload = _prepare_websocket_response_create_payload(payload_dict)
    websocket_cm: AsyncContextManager[aiohttp.ClientWebSocketResponse] | None = None
    websocket: aiohttp.ClientWebSocketResponse | None = None
    circuit_breaker = None
    lifecycle_recorded = False
    seen_terminal = False
    settings = get_settings()
    if account_id is not None:
        circuit_breaker = get_circuit_breaker_for_account(account_id, settings)

    async def _record_lifecycle_success() -> None:
        nonlocal lifecycle_recorded
        if circuit_breaker is None or lifecycle_recorded:
            return
        await circuit_breaker._record_success()
        lifecycle_recorded = True

    async def _record_lifecycle_failure(exc: Exception) -> None:
        nonlocal lifecycle_recorded
        if circuit_breaker is None or lifecycle_recorded:
            return
        await circuit_breaker._record_failure(exc)
        lifecycle_recorded = True

    connect_timeout_seconds = min(
        effective_connect_timeout,
        _remaining_total_timeout(effective_total_timeout, request_started_at, time.monotonic())
        or effective_connect_timeout,
    )
    ws_context: Any | None = None
    active_codex_client: CodexClient | None = None
    if route is not None:
        active_codex_client = codex_client or await acquire_codex_client(account_id, route, pooled=False)
        try:
            opener = getattr(active_codex_client, "open_ws_with_route_metadata", None)
            if callable(opener):
                result = await opener(
                    websocket_url,
                    route=route,
                    headers=headers,
                    timeout=connect_timeout_seconds,
                    max_message_size=max_event_bytes,
                )
                websocket = result.websocket
                ws_context = result.context
                if route_trace is not None:
                    route_trace.record(route=result.route, fallback_used=result.fallback_used)
            else:
                ws_context = await active_codex_client.ws_connect(
                    websocket_url,
                    route=route,
                    headers=headers,
                    timeout=connect_timeout_seconds,
                    max_message_size=max_event_bytes,
                )
                websocket = await ws_context.__aenter__() if hasattr(ws_context, "__aenter__") else ws_context
                if route_trace is not None:
                    route_trace.record(route=route, fallback_used=False)
                if not hasattr(ws_context, "__aenter__"):
                    ws_context = None
        except BaseException as exc:
            await release_codex_client(active_codex_client)
            if isinstance(exc, Exception):
                await _record_lifecycle_failure(exc)
            raise
    else:
        refused = 0
        first_refused_at: float | None = None
        while True:
            try:
                websocket_cm, websocket = await _open_upstream_websocket(
                    session=client_session,
                    url=websocket_url,
                    headers=headers,
                    connect_timeout_seconds=connect_timeout_seconds,
                    max_msg_size=max_event_bytes,
                    account_id=account_id,
                    hold_half_open_probe=True,
                )
                break
            except aiohttp.WSServerHandshakeError as exc:
                if not _is_bare_edge_rejection(exc):
                    raise
                now = time.monotonic()
                refused += 1
                if first_refused_at is None:
                    first_refused_at = now
                delay = edge_rejection_retry_delay(
                    refused,
                    now - first_refused_at,
                    budget=effective_total_timeout - (now - request_started_at),
                )
                if delay is None:
                    raise
                logger.warning(
                    "upstream_websocket_edge_rejected attempt=%d retry_in=%.2fs cf_ray=%s",
                    refused,
                    delay,
                    "present" if exc.headers and exc.headers.get("cf-ray") else "absent",
                )
                await asyncio.sleep(delay)

    try:
        send_json = getattr(websocket, "send_json", None)
        remaining_total_timeout = _remaining_total_timeout(
            effective_total_timeout,
            request_started_at,
            time.monotonic(),
        )
        archive_json(
            direction="codex_to_server",
            kind="responses",
            transport="websocket",
            payload=request_payload,
            account_id=account_id,
            method="GET",
            url=websocket_url,
            headers=headers,
            extra={"frame_type": "text"},
        )
        if callable(send_json):
            await asyncio.wait_for(
                cast(Callable[[JsonObject], Awaitable[None]], send_json)(request_payload),
                timeout=remaining_total_timeout,
            )
        elif route is not None:
            payload_text = json.dumps(request_payload, ensure_ascii=True, separators=(",", ":"))
            send_str = getattr(websocket, "send_str", None)
            if callable(send_str):
                send_result = send_str(payload_text)
                if asyncio.iscoroutine(send_result):
                    await asyncio.wait_for(send_result, timeout=remaining_total_timeout)
            else:
                send_bytes = getattr(websocket, "send_bytes")
                send_result = send_bytes(payload_text.encode())
                if asyncio.iscoroutine(send_result):
                    await asyncio.wait_for(send_result, timeout=remaining_total_timeout)
        else:
            await asyncio.wait_for(
                websocket.send_str(json.dumps(request_payload, ensure_ascii=True, separators=(",", ":"))),
                timeout=remaining_total_timeout,
            )
        remaining_total_timeout = _remaining_total_timeout(
            effective_total_timeout,
            request_started_at,
            time.monotonic(),
        )
        event_iter = (
            _stream_codex_websocket_events(
                websocket,
                idle_timeout_seconds=effective_idle_timeout,
                total_timeout_seconds=remaining_total_timeout,
                max_event_bytes=max_event_bytes,
            )
            if route is not None
            else _stream_websocket_events(
                websocket,
                idle_timeout_seconds=effective_idle_timeout,
                total_timeout_seconds=remaining_total_timeout,
                max_event_bytes=max_event_bytes,
            )
        )
        async for event in event_iter:
            archive_text(
                direction="server_to_codex",
                kind="responses",
                transport="websocket",
                text=event,
                account_id=account_id,
                method="GET",
                url=websocket_url,
                headers=headers,
                extra={"event_format": "sse"},
            )
            parsed_event = parse_sse_event(event)
            if parsed_event and parsed_event.type in _RESPONSE_STREAM_TERMINAL_EVENT_TYPES:
                seen_terminal = True
                await _record_lifecycle_success()
            yield event
        if not seen_terminal:
            await _record_lifecycle_failure(aiohttp.ClientError("Upstream websocket closed without terminal event"))
    except Exception as exc:
        await _record_lifecycle_failure(exc)
        raise
    finally:
        try:
            if ws_context is not None:
                await ws_context.__aexit__(None, None, None)
            elif websocket_cm is not None:
                await websocket_cm.__aexit__(None, None, None)
            else:
                await _close_unmanaged_websocket(websocket)
        finally:
            await release_codex_client(active_codex_client)
            await _release_bound_half_open_probe(websocket)


async def stream_responses(
    payload: ResponsesRequest,
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    base_url: str | None = None,
    raise_for_status: bool = False,
    session: aiohttp.ClientSession | None = None,
    upstream_stream_transport_override: str | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    allow_direct_egress: bool = True,
) -> AsyncIterator[str]:
    effective_allow_direct_egress = allow_direct_egress or (route is None and session is not None)
    async with lease_http_session(session) as client_session:
        async for event_block in _stream_responses_with_session(
            payload=payload,
            headers=headers,
            access_token=access_token,
            account_id=account_id,
            base_url=base_url,
            raise_for_status=raise_for_status,
            session=client_session,
            upstream_stream_transport_override=upstream_stream_transport_override,
            route=route,
            codex_client=codex_client,
            route_trace=route_trace,
            allow_direct_egress=effective_allow_direct_egress,
        ):
            yield event_block


async def _stream_responses_with_session(
    payload: ResponsesRequest,
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    session: aiohttp.ClientSession,
    base_url: str | None = None,
    raise_for_status: bool = False,
    upstream_stream_transport_override: str | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    allow_direct_egress: bool = True,
) -> AsyncIterator[str]:
    settings = get_settings()
    upstream_base = (base_url or settings.upstream_base_url).rstrip("/")
    url = f"{upstream_base}/codex/responses"
    require_route_or_direct_egress_opt_in(
        route=route,
        allow_direct_egress=allow_direct_egress,
        operation="responses stream",
    )
    if route is None and route_trace is not None:
        route_trace.record_direct()
    pre_request_started_at = time.monotonic()

    request_total_timeout = _effective_stream_timeout(
        settings.proxy_request_budget_seconds,
        "total",
    )
    effective_connect_timeout = _effective_stream_timeout(settings.upstream_connect_timeout_seconds, "connect")
    effective_idle_timeout = _effective_stream_timeout(settings.stream_idle_timeout_seconds, "idle")

    seen_terminal = False
    status_code: int | None = None
    last_stream_activity_at: float | None = None
    error_code: str | None = None
    error_message: str | None = None
    client_session = session
    payload_dict = payload.to_payload()
    if settings.image_inline_fetch_enabled:
        payload_dict = await _inline_input_image_urls(
            payload_dict,
            _as_image_fetch_session(client_session),
            effective_connect_timeout,
        )
    payload_json = json.dumps(payload_dict, ensure_ascii=True, separators=(",", ":"))
    payload_bytes = payload_json.encode("utf-8")
    payload_size_estimate_bytes = len(payload_bytes)
    transport_mode = _configured_stream_transport(
        transport=settings.upstream_stream_transport,
        transport_override=upstream_stream_transport_override,
    )
    transport = _resolve_stream_transport(
        settings=settings,
        transport=settings.upstream_stream_transport,
        transport_override=upstream_stream_transport_override,
        model=payload.model,
        headers=headers,
        has_image_generation_tool=_payload_uses_image_generation_tool(payload_dict),
        payload_size_estimate_bytes=payload_size_estimate_bytes,
    )
    if transport == "websocket":
        upstream_headers = _build_upstream_websocket_headers(headers, access_token, account_id)
        method = "GET"
    else:
        upstream_headers = _build_upstream_headers(headers, access_token, account_id)
        method = "POST"

    try:
        gzipped_payload = await upstream_body.gzip_body(
            payload_bytes,
            deadline=None if request_total_timeout is None else pre_request_started_at + request_total_timeout,
        )
    except upstream_body.CompressionDeadlineExceeded:
        error_code = "upstream_request_timeout"
        error_message = "Proxy request budget exhausted"
        yield format_sse_event(
            response_failed_event(error_code, error_message, response_id=get_request_id()),
        )
        return
    remaining_request_timeout = _remaining_total_timeout(
        request_total_timeout,
        pre_request_started_at,
        time.monotonic(),
    )
    timeout = aiohttp.ClientTimeout(
        total=remaining_request_timeout,
        sock_connect=effective_connect_timeout,
        sock_read=None,
    )
    started_at = time.monotonic()

    async def _stream_via_http(
        current_headers: Mapping[str, str],
        current_timeout: aiohttp.ClientTimeout,
    ) -> AsyncIterator[str]:
        nonlocal status_code, last_stream_activity_at, error_code, error_message, seen_terminal

        body_kwargs = _json_body_kwargs(payload_dict, gzipped_payload, current_headers)
        if route is not None:
            active_codex_client = codex_client or await acquire_codex_client(account_id, route)
            try:
                request_kwargs: dict[str, Any] = {
                    **body_kwargs,
                    "timeout": remaining_request_timeout or request_total_timeout,
                    "stream": True,
                }
                request_with_metadata = getattr(active_codex_client, "request_with_route_metadata", None)
                if callable(request_with_metadata):
                    result = await request_with_metadata("POST", url, route=route, **request_kwargs)
                    raw_resp = result.response
                    if route_trace is not None:
                        route_trace.record(route=result.route, fallback_used=result.fallback_used)
                else:
                    raw_resp = await active_codex_client.request("POST", url, route=route, **request_kwargs)
                    if route_trace is not None:
                        route_trace.record(route=route, fallback_used=False)
                resp = _CodexSSEResponse(raw_resp)
                status_code = resp.status
                last_stream_activity_at = time.monotonic()
                if resp.status >= 400:
                    if raise_for_status:
                        error_payload = await _error_payload_from_response(resp)
                        error_code, error_message = _error_details_from_envelope(error_payload)
                        archive_json(
                            direction="server_to_codex",
                            kind="responses",
                            transport="http",
                            payload=error_payload,
                            account_id=account_id,
                            method="POST",
                            url=url,
                            status_code=status_code,
                            headers=current_headers,
                        )
                        raise ProxyResponseError(resp.status, error_payload)
                    event = await _error_event_from_response(resp)
                    error_code, error_message = _error_details_from_failed_event(event)
                    event_block = format_sse_event(event)
                    archive_text(
                        direction="server_to_codex",
                        kind="responses",
                        transport="http",
                        text=event_block,
                        account_id=account_id,
                        method="POST",
                        url=url,
                        status_code=status_code,
                        headers=current_headers,
                        extra={"event_format": "sse"},
                    )
                    yield event_block
                    return

                async for event_block in _iter_sse_events(
                    cast(SSEResponse, resp),
                    effective_idle_timeout,
                    settings.max_sse_event_bytes,
                ):
                    last_stream_activity_at = time.monotonic()
                    event_block = _normalize_sse_event_block(event_block)
                    if any(terminal in event_block for terminal in _RESPONSE_STREAM_TERMINAL_EVENT_TYPES):
                        event = parse_sse_event(event_block)
                        if event and event.type in _RESPONSE_STREAM_TERMINAL_EVENT_TYPES:
                            seen_terminal = True
                    archive_text(
                        direction="server_to_codex",
                        kind="responses",
                        transport="http",
                        text=event_block,
                        account_id=account_id,
                        method="POST",
                        url=url,
                        status_code=status_code,
                        headers=current_headers,
                        extra={"event_format": "sse"},
                    )
                    yield event_block
                    if seen_terminal:
                        break
                return
            finally:
                await release_codex_client(active_codex_client, seen_terminal)

        async with _service_circuit_breaker_context(
            client_session.post(
                url,
                **body_kwargs,
                timeout=current_timeout,
            ),
            settings=settings,
            account_id=account_id,
        ) as resp:
            status_code = resp.status
            last_stream_activity_at = time.monotonic()
            if resp.status >= 400:
                if raise_for_status:
                    error_payload = await _error_payload_from_response(resp)
                    error_code, error_message = _error_details_from_envelope(error_payload)
                    archive_json(
                        direction="server_to_codex",
                        kind="responses",
                        transport="http",
                        payload=error_payload,
                        account_id=account_id,
                        method="POST",
                        url=url,
                        status_code=status_code,
                        headers=current_headers,
                    )
                    raise ProxyResponseError(resp.status, error_payload)
                event = await _error_event_from_response(resp)
                error_code, error_message = _error_details_from_failed_event(event)
                event_block = format_sse_event(event)
                archive_text(
                    direction="server_to_codex",
                    kind="responses",
                    transport="http",
                    text=event_block,
                    account_id=account_id,
                    method="POST",
                    url=url,
                    status_code=status_code,
                    headers=current_headers,
                    extra={"event_format": "sse"},
                )
                yield event_block
                return

            async for event_block in _iter_sse_events(
                resp,
                effective_idle_timeout,
                settings.max_sse_event_bytes,
            ):
                last_stream_activity_at = time.monotonic()
                event_block = _normalize_sse_event_block(event_block)
                if any(terminal in event_block for terminal in _RESPONSE_STREAM_TERMINAL_EVENT_TYPES):
                    event = parse_sse_event(event_block)
                    if event and event.type in _RESPONSE_STREAM_TERMINAL_EVENT_TYPES:
                        seen_terminal = True
                archive_text(
                    direction="server_to_codex",
                    kind="responses",
                    transport="http",
                    text=event_block,
                    account_id=account_id,
                    method="POST",
                    url=url,
                    status_code=status_code,
                    headers=current_headers,
                    extra={"event_format": "sse"},
                )
                yield event_block
                if seen_terminal:
                    break

    _maybe_log_upstream_request_start(
        kind="responses",
        url=url,
        headers=upstream_headers,
        method=method,
        payload_summary=_summarize_json_payload(payload_dict),
        payload_json=payload_json if settings.log_upstream_request_payload else None,
    )
    if transport == "http":
        archive_json(
            direction="codex_to_server",
            kind="responses",
            transport="http",
            payload=payload_dict,
            account_id=account_id,
            method=method,
            url=url,
            headers=upstream_headers,
        )

    async def _stream_via_http_after_websocket_rejection(
        *,
        rejection_status: int | None,
        rejection_message: str,
    ) -> AsyncIterator[str]:
        nonlocal transport, upstream_headers, method, remaining_request_timeout, timeout, started_at

        logger.warning(
            "upstream_websocket_handshake_rejected request_id=%s status=%s target=%s retrying_transport=http",
            get_request_id(),
            rejection_status,
            _summarize_upstream_target(url),
        )
        _maybe_log_upstream_request_complete(
            kind="responses",
            url=url,
            headers=upstream_headers,
            method=method,
            started_at=started_at,
            status_code=rejection_status,
            error_code="upstream_websocket_handshake_rejected",
            error_message=rejection_message,
        )

        transport = "http"
        upstream_headers = _build_upstream_headers(headers, access_token, account_id)
        method = "POST"
        remaining_request_timeout = _remaining_total_timeout(
            request_total_timeout,
            pre_request_started_at,
            time.monotonic(),
        )
        timeout = aiohttp.ClientTimeout(
            total=remaining_request_timeout,
            sock_connect=effective_connect_timeout,
            sock_read=None,
        )
        started_at = time.monotonic()
        _maybe_log_upstream_request_start(
            kind="responses",
            url=url,
            headers=upstream_headers,
            method=method,
            payload_summary=_summarize_json_payload(payload_dict),
            payload_json=payload_json if settings.log_upstream_request_payload else None,
        )
        archive_json(
            direction="codex_to_server",
            kind="responses",
            transport="http",
            payload=payload_dict,
            account_id=account_id,
            method=method,
            url=url,
            headers=upstream_headers,
        )
        async for event_block in _stream_via_http(upstream_headers, timeout):
            yield event_block

    try:
        if transport == "websocket":
            try:
                async for event_block in _stream_responses_via_websocket(
                    payload_dict=payload_dict,
                    url=url,
                    headers=upstream_headers,
                    client_session=client_session,
                    effective_total_timeout=(remaining_request_timeout or settings.proxy_request_budget_seconds),
                    effective_connect_timeout=effective_connect_timeout,
                    effective_idle_timeout=effective_idle_timeout,
                    max_event_bytes=settings.max_sse_event_bytes,
                    raise_for_status=raise_for_status,
                    account_id=account_id,
                    route=route,
                    codex_client=codex_client,
                    route_trace=route_trace,
                ):
                    if status_code is None:
                        status_code = 101
                    event = parse_sse_event(event_block)
                    if event:
                        event_type = event.type
                        if event_type in _RESPONSE_STREAM_TERMINAL_EVENT_TYPES:
                            seen_terminal = True
                    yield event_block
            except aiohttp.WSServerHandshakeError as exc:
                if not _should_fallback_to_http_after_websocket_handshake_error(transport_mode, exc):
                    error_payload = _error_payload_from_websocket_handshake_error(exc)
                    error_code, error_message = _error_details_from_envelope(error_payload)
                    status_code = exc.status
                    if error_message is None:
                        error_message = exc.message or str(exc)
                    if error_code is None:
                        error_code = "upstream_error"
                    response_error_code = cast(str, error_code)
                    response_error_message = cast(str, error_message)
                    if raise_for_status:
                        raise ProxyResponseError(exc.status, error_payload) from exc
                    yield format_sse_event(
                        response_failed_event(response_error_code, response_error_message, response_id=get_request_id())
                    )
                    return

                async for event_block in _stream_via_http_after_websocket_rejection(
                    rejection_status=exc.status,
                    rejection_message=str(exc),
                ):
                    yield event_block
            except CodexTransportError as exc:
                if not _should_fallback_to_http_after_websocket_status(transport_mode, exc.status_code):
                    raise
                async for event_block in _stream_via_http_after_websocket_rejection(
                    rejection_status=exc.status_code,
                    rejection_message=str(exc),
                ):
                    yield event_block
        else:
            async for event_block in _stream_via_http(upstream_headers, timeout):
                yield event_block
    except ProxyResponseError as exc:
        status_code = exc.status_code
        raise
    except StreamIdleTimeoutError:
        error_code = "stream_idle_timeout"
        error_message = "Upstream stream idle timeout"
        yield format_sse_event(
            response_failed_event(
                "stream_idle_timeout",
                "Upstream stream idle timeout",
                response_id=get_request_id(),
            ),
        )
        return
    except StreamEventTooLargeError as exc:
        error_code = "stream_event_too_large"
        error_message = str(exc)
        yield format_sse_event(
            response_failed_event(
                "stream_event_too_large",
                str(exc),
                response_id=get_request_id(),
            ),
        )
        return
    except CircuitBreakerOpenError:
        error_code = "upstream_unavailable"
        error_message = "Upstream circuit breaker is open"
        yield format_sse_event(
            response_failed_event(
                "upstream_unavailable",
                "Upstream circuit breaker is open",
                response_id=get_request_id(),
            ),
        )
        return
    except CodexTransportError as exc:
        error_code = "upstream_unavailable"
        error_message = _codex_route_transport_error_message(
            route=route,
            route_trace=route_trace,
            operation="stream",
            exc=exc,
        )
        response_error_message = cast(str, error_message)
        yield format_sse_event(
            response_failed_event("upstream_unavailable", response_error_message, response_id=get_request_id()),
        )
        return
    except aiohttp.ClientError as exc:
        error_code = "upstream_unavailable"
        error_message = _codex_route_transport_error_message(
            route=route,
            route_trace=route_trace,
            operation="stream",
            exc=exc,
        )
        response_error_message = cast(str, error_message)
        yield format_sse_event(
            response_failed_event("upstream_unavailable", response_error_message, response_id=get_request_id()),
        )
        return
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError as exc:
        if isinstance(exc, aiohttp.ClientError):
            error_code = "upstream_unavailable"
            error_message = (
                _codex_route_transport_error_message(
                    route=route,
                    route_trace=route_trace,
                    operation="stream",
                    exc=exc,
                )
                if route is not None
                else str(exc) or "Request to upstream timed out"
            )
            response_error_message = cast(str, error_message)
            yield format_sse_event(
                response_failed_event("upstream_unavailable", response_error_message, response_id=get_request_id()),
            )
            return
        now = time.monotonic()
        idle_elapsed_seconds = max(0.0, now - last_stream_activity_at) if last_stream_activity_at is not None else None
        if (
            idle_elapsed_seconds is not None
            and effective_idle_timeout <= (request_total_timeout or effective_idle_timeout)
            and idle_elapsed_seconds >= effective_idle_timeout
        ):
            error_code = "stream_idle_timeout"
            error_message = "Upstream stream idle timeout"
            yield format_sse_event(
                response_failed_event(
                    "stream_idle_timeout",
                    "Upstream stream idle timeout",
                    response_id=get_request_id(),
                ),
            )
            return
        total_elapsed_seconds = max(0.0, now - pre_request_started_at)
        if request_total_timeout is None or total_elapsed_seconds < request_total_timeout:
            error_code = "upstream_unavailable"
            error_message = (
                _codex_route_transport_error_message(
                    route=route,
                    route_trace=route_trace,
                    operation="stream",
                    exc=exc,
                )
                if route is not None
                else str(exc) or "Request to upstream timed out"
            )
            response_error_message = cast(str, error_message)
            yield format_sse_event(
                response_failed_event(
                    "upstream_unavailable",
                    response_error_message,
                    response_id=get_request_id(),
                ),
            )
            return
        error_code = "upstream_request_timeout"
        error_message = "Proxy request budget exhausted"
        yield format_sse_event(
            response_failed_event(
                "upstream_request_timeout",
                "Proxy request budget exhausted",
                response_id=get_request_id(),
            ),
        )
        return
    except Exception as exc:
        error_code = "upstream_error"
        error_message = _codex_route_transport_error_message(
            route=route,
            route_trace=route_trace,
            operation="stream",
            exc=exc,
        )
        response_error_message = cast(str, error_message)
        yield format_sse_event(
            response_failed_event("upstream_error", response_error_message, response_id=get_request_id())
        )
        return
    else:
        if not seen_terminal:
            error_code = "stream_incomplete"
            error_message = "Upstream closed stream without completion"
            yield format_sse_event(
                response_failed_event(
                    "stream_incomplete",
                    "Upstream closed stream without completion",
                    response_id=get_request_id(),
                ),
            )
    finally:
        _maybe_log_upstream_request_complete(
            kind="responses",
            url=url,
            headers=upstream_headers,
            method=method,
            started_at=started_at,
            status_code=status_code,
            error_code=error_code,
            error_message=error_message,
        )


__all__ = [
    "CodexControlResponse",
    "ErrorResponseProtocol",
    "ImageFetchContent",
    "ImageFetchResponse",
    "ImageFetchSession",
    "ProxyResponseError",
    "R",
    "SSEChunkIteratorProtocol",
    "SSEContentProtocol",
    "SSEResponseProtocol",
    "SafeImageFetchTarget",
    "StreamEventTooLargeError",
    "StreamIdleTimeoutError",
    "UpstreamProxyRouteTrace",
    "_BLOCKED_LITERAL_HOSTS",
    "_COMPACT_CONNECT_TIMEOUT_OVERRIDE",
    "_COMPACT_TOTAL_TIMEOUT_OVERRIDE",
    "_CodexSSEContent",
    "_CodexSSEResponse",
    "_CompactCommandTransport",
    "_ERROR_TYPE_CODE_MAP",
    "_HOP_BY_HOP_HEADER_NAMES",
    "_IMAGE_INLINE_CHUNK_SIZE",
    "_IMAGE_INLINE_MAX_BYTES",
    "_IMAGE_INLINE_TIMEOUT_SECONDS",
    "_RESPONSE_CREATE_IMAGE_OMISSION_NOTICE",
    "_RESPONSE_CREATE_TOOL_OUTPUT_OMISSION_NOTICE",
    "_STREAM_CONNECT_TIMEOUT_OVERRIDE",
    "_STREAM_IDLE_TIMEOUT_OVERRIDE",
    "_STREAM_TOTAL_TIMEOUT_OVERRIDE",
    "_TRANSCRIBE_CONNECT_TIMEOUT_OVERRIDE",
    "_TRANSCRIBE_FORWARD_HEADER_PREFIXES",
    "_TRANSCRIBE_TOTAL_TIMEOUT_OVERRIDE",
    "_UPSTREAM_RESPONSE_CREATE_MAX_BYTES",
    "_UPSTREAM_RESPONSE_CREATE_WARN_BYTES",
    "_UPSTREAM_TRACE_HEADER_ALLOWLIST",
    "_WEBSOCKET_RESPONSE_CREATE_EXCLUDED_FIELDS",
    "_as_image_fetch_session",
    "_bind_half_open_probe",
    "_build_pinned_request_url",
    "_build_upstream_headers",
    "_build_upstream_transcribe_headers",
    "_build_upstream_websocket_headers",
    "_build_websocket_response_create_payload",
    "_close_unmanaged_websocket",
    "_codex_error_payload_from_response",
    "_codex_response_body",
    "_codex_response_headers",
    "_codex_response_json",
    "_codex_response_status",
    "_codex_response_text",
    "_codex_route_transport_error_message",
    "_configured_stream_transport",
    "_effective_compact_connect_timeout",
    "_effective_compact_total_timeout",
    "_effective_stream_timeout",
    "_effective_transcribe_connect_timeout",
    "_effective_transcribe_total_timeout",
    "_error_details_from_envelope",
    "_error_details_from_failed_event",
    "_error_event_from_response",
    "_error_event_from_response_body",
    "_error_payload_from_raw_body",
    "_error_payload_from_response",
    "_error_payload_from_response_body",
    "_error_payload_from_websocket_handshake_error",
    "_error_response_body",
    "_extract_json_object_from_text",
    "_extract_upstream_message",
    "_fetch_image_data_url",
    "_has_native_codex_transport_headers",
    "_infer_websocket_handshake_error_code",
    "_inline_content_images",
    "_inline_input_image_urls",
    "_interesting_upstream_header_keys",
    "_is_bare_edge_rejection",
    "_is_disallowed_ip",
    "_is_inline_image_reference",
    "_is_native_codex_originator",
    "_is_retryable_compact_status",
    "_iter_sse_events",
    "_json_body_kwargs",
    "_maybe_log_upstream_request_complete",
    "_maybe_log_upstream_request_start",
    "_normalize_error_code",
    "_normalize_sse_data_line",
    "_normalize_sse_event_block",
    "_normalize_stream_event_payload",
    "_open_upstream_websocket",
    "_openai_error_detail",
    "_parse_ip_literal",
    "_payload_uses_image_generation_tool",
    "_prepare_websocket_response_create_payload",
    "_release_bound_half_open_probe",
    "_remaining_total_timeout",
    "_resolve_global_ips",
    "_resolve_safe_image_fetch_target",
    "_resolve_stream_transport",
    "_response_create_inline_image_notice_item",
    "_response_create_inline_image_notice_part",
    "_response_create_recent_suffix_start",
    "_response_create_too_large_error_envelope",
    "_service_circuit_breaker_context",
    "_should_drop_inbound_header",
    "_should_fallback_to_http_after_websocket_handshake_error",
    "_should_fallback_to_http_after_websocket_status",
    "_should_slim_historical_tool_output",
    "_slim_historical_response_content",
    "_slim_historical_response_content_part",
    "_slim_historical_response_input_item",
    "_slim_response_create_payload_for_upstream",
    "_stream_codex_websocket_events",
    "_stream_responses_via_websocket",
    "_stream_responses_with_session",
    "_stream_websocket_events",
    "_summarize_input_value",
    "_summarize_json_payload",
    "_summarize_transcription_payload",
    "_summarize_upstream_target",
    "_to_websocket_upstream_url",
    "_transcribe_audio_with_session",
    "_ws_transport_payload_budget_bytes",
    "codex_control_request",
    "compact_responses",
    "edge_rejection_retry_delay",
    "filter_inbound_headers",
    "override_stream_timeouts",
    "pop_compact_timeout_overrides",
    "pop_stream_timeout_overrides",
    "pop_transcribe_timeout_overrides",
    "push_compact_timeout_overrides",
    "push_stream_timeout_overrides",
    "push_transcribe_timeout_overrides",
    "stream_responses",
    "thread_goal_request",
    "transcribe_audio",
]
