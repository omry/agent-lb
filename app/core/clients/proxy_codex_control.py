from __future__ import annotations

import asyncio
import contextlib
import json
import time
from dataclasses import dataclass
from typing import (
    Mapping,
    Sequence,
    cast,
)

import aiohttp

from app.core.clients.codex import (
    CodexClient,
    require_route_or_direct_egress_opt_in,
)
from app.core.clients.codex_pool import acquire_codex_client, release_codex_client
from app.core.clients.http import acquire_http_client
from app.core.clients.proxy_errors import (
    ProxyResponseError,
    UpstreamProxyRouteTrace,
    _codex_error_payload_from_response,
    _codex_response_body,
    _codex_response_headers,
    _codex_response_status,
    _error_details_from_envelope,
    _error_payload_from_raw_body,
    _service_circuit_breaker_context,
)
from app.core.clients.proxy_transport_helpers import (
    _build_upstream_headers,
    _effective_stream_timeout,
    _maybe_log_upstream_request_complete,
    _maybe_log_upstream_request_start,
    _summarize_json_payload,
)
from app.core.config.settings import get_settings
from app.core.errors import (
    openai_error,
)
from app.core.resilience.circuit_breaker import (
    CircuitBreakerOpenError,
)
from app.core.types import JsonValue
from app.core.upstream_proxy import ResolvedUpstreamRoute


@dataclass(frozen=True)
class CodexControlResponse:
    status_code: int
    body: bytes
    headers: Mapping[str, str]


async def codex_control_request(
    path: str,
    *,
    method: str,
    payload: bytes | None,
    query_params: Mapping[str, str] | Sequence[tuple[str, str]],
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    timeout_seconds: float | None = None,
    base_url: str | None = None,
    session: aiohttp.ClientSession | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    allow_direct_egress: bool = True,
) -> CodexControlResponse:
    settings = get_settings()
    upstream_base = (base_url or settings.upstream_base_url).rstrip("/")
    normalized_path = path.strip("/")
    upstream_path = normalized_path if normalized_path.startswith("wham/") else f"codex/{normalized_path}"
    url = f"{upstream_base}/{upstream_path}"
    request_method = method.upper()
    upstream_headers = _build_upstream_headers(headers, access_token, account_id, accept=headers.get("accept", "*/*"))
    content_type = next((value for key, value in headers.items() if key.lower() == "content-type"), None)
    if content_type:
        upstream_headers["Content-Type"] = content_type
    elif payload is None:
        upstream_headers.pop("Content-Type", None)
    total_timeout = (
        max(0.001, timeout_seconds)
        if timeout_seconds is not None
        else _effective_stream_timeout(settings.proxy_request_budget_seconds, "total")
    )
    connect_timeout = min(
        _effective_stream_timeout(settings.upstream_connect_timeout_seconds, "connect"),
        total_timeout,
    )
    timeout = aiohttp.ClientTimeout(
        total=total_timeout,
        sock_connect=connect_timeout,
        sock_read=total_timeout,
    )
    require_route_or_direct_egress_opt_in(
        route=route,
        allow_direct_egress=allow_direct_egress,
        operation=f"Codex control {normalized_path}",
    )
    if route is None and route_trace is not None:
        route_trace.record_direct()
    if route is not None:
        lease = None
        client_session = None
    elif session is None:
        lease = await acquire_http_client()
        client_session = lease.client.session
    else:
        lease = None
        client_session = session
    started_at = time.monotonic()
    status_code: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    payload_summary: dict[str, JsonValue] | None = None
    if payload and content_type and "json" in content_type.lower():
        with contextlib.suppress(Exception):
            decoded = json.loads(payload)
            if isinstance(decoded, dict):
                payload_summary = cast(dict[str, JsonValue], decoded)
    _maybe_log_upstream_request_start(
        kind=f"codex_control_{normalized_path.replace('/', '_')}",
        url=url,
        headers=upstream_headers,
        method=request_method,
        payload_summary=_summarize_json_payload(payload_summary or {}),
        payload_json=payload.decode("utf-8", errors="replace")
        if payload is not None and settings.log_upstream_request_payload
        else None,
    )
    try:
        if route is not None:
            active_codex_client = codex_client or await acquire_codex_client(account_id, route)
            try:
                request_kwargs = {
                    "route": route,
                    "params": query_params,
                    "data": payload,
                    "headers": upstream_headers,
                    "timeout": total_timeout,
                }
                request_with_metadata = getattr(active_codex_client, "request_with_route_metadata", None)
                if callable(request_with_metadata):
                    result = await request_with_metadata(request_method, url, **request_kwargs)
                    response = result.response
                    if route_trace is not None:
                        route_trace.record(route=result.route, fallback_used=result.fallback_used)
                else:
                    response = await active_codex_client.request(request_method, url, **request_kwargs)
                    if route_trace is not None:
                        route_trace.record(route=route, fallback_used=False)
            finally:
                await release_codex_client(active_codex_client)
            status_code = _codex_response_status(response)
            body = await _codex_response_body(response)
            if status_code >= 400:
                error_payload = await _codex_error_payload_from_response(response)
                error_code, error_message = _error_details_from_envelope(error_payload)
                raise ProxyResponseError(status_code, error_payload)
            return CodexControlResponse(
                status_code=status_code,
                body=body,
                headers=_codex_response_headers(response),
            )
        assert client_session is not None
        async with _service_circuit_breaker_context(
            client_session.request(
                request_method,
                url,
                params=query_params,
                data=payload,
                headers=upstream_headers,
                timeout=timeout,
            ),
            settings=settings,
            account_id=account_id,
            search="search" in normalized_path.split("/"),
        ) as resp:
            status_code = resp.status
            try:
                body = await resp.read()
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                message = str(exc) or "Request to upstream timed out"
                error_code = "upstream_unavailable"
                error_message = message
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_unavailable", message),
                    failure_phase="body_read",
                ) from exc
            if resp.status >= 400:
                error_payload = await _error_payload_from_raw_body(resp, body)
                error_code, error_message = _error_details_from_envelope(error_payload)
                raise ProxyResponseError(resp.status, error_payload, failure_phase="status")
            return CodexControlResponse(
                status_code=resp.status,
                body=body,
                headers={key: value for key, value in resp.headers.items()},
            )
    except ProxyResponseError as exc:
        if error_code is None and error_message is None:
            error_code, error_message = _error_details_from_envelope(exc.payload)
        raise
    except CircuitBreakerOpenError as exc:
        error_code = "upstream_unavailable"
        error_message = "Upstream circuit breaker is open"
        raise ProxyResponseError(
            503,
            openai_error("upstream_unavailable", error_message),
            failure_phase="connect",
        ) from exc
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        message = str(exc) or "Request to upstream timed out"
        error_code = "upstream_unavailable"
        error_message = message
        raise ProxyResponseError(
            502,
            openai_error("upstream_unavailable", message),
            failure_phase="connect",
        ) from exc
    except Exception as exc:
        if route is None:
            raise
        message = str(exc) or "Request to upstream failed before response"
        error_code = "upstream_unavailable"
        error_message = message
        raise ProxyResponseError(
            502,
            openai_error("upstream_unavailable", message),
            failure_phase="connect",
        ) from exc
    finally:
        try:
            _maybe_log_upstream_request_complete(
                kind=f"codex_control_{normalized_path.replace('/', '_')}",
                url=url,
                headers=upstream_headers,
                method=request_method,
                started_at=started_at,
                status_code=status_code,
                error_code=error_code,
                error_message=error_message,
            )
        finally:
            if lease is not None:
                await lease.close()
