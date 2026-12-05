from __future__ import annotations

import asyncio
import json
import time
from typing import (
    Any,
    Mapping,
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
    _codex_response_json,
    _codex_response_status,
    _error_details_from_envelope,
    _error_payload_from_response,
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


async def thread_goal_request(
    operation: str,
    payload: Mapping[str, JsonValue],
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    *,
    method: str = "POST",
    timeout_seconds: float | None = None,
    base_url: str | None = None,
    session: aiohttp.ClientSession | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    allow_direct_egress: bool = True,
) -> dict[str, JsonValue]:
    settings = get_settings()
    upstream_base = (base_url or settings.upstream_base_url).rstrip("/")
    url = f"{upstream_base}/codex/thread/goal/{operation}"
    upstream_headers = _build_upstream_headers(headers, access_token, account_id, accept="application/json")
    request_method = method.upper()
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
        operation=f"thread goal {operation}",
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
    payload_dict = dict(payload)
    _maybe_log_upstream_request_start(
        kind=f"thread_goal_{operation}",
        url=url,
        headers=upstream_headers,
        method=request_method,
        payload_summary=_summarize_json_payload(payload_dict),
        payload_json=json.dumps(payload_dict, ensure_ascii=True, separators=(",", ":"))
        if settings.log_upstream_request_payload
        else None,
    )
    try:
        request_kwargs: dict[str, Any] = {
            "headers": upstream_headers,
            "timeout": total_timeout if route is not None else timeout,
        }
        if request_method == "GET":
            request_kwargs["params"] = {key: str(value) for key, value in payload_dict.items() if value is not None}
        else:
            request_kwargs["json"] = payload_dict
        if route is not None:
            active_codex_client = codex_client or await acquire_codex_client(account_id, route)
            try:
                request_with_metadata = getattr(active_codex_client, "request_with_route_metadata", None)
                if callable(request_with_metadata):
                    result = await request_with_metadata(request_method, url, route=route, **request_kwargs)
                    response = result.response
                    if route_trace is not None:
                        route_trace.record(route=result.route, fallback_used=result.fallback_used)
                else:
                    response = await active_codex_client.request(request_method, url, route=route, **request_kwargs)
                    if route_trace is not None:
                        route_trace.record(route=route, fallback_used=False)
            finally:
                await release_codex_client(active_codex_client)
            status_code = _codex_response_status(response)
            if status_code >= 400:
                error_payload = await _codex_error_payload_from_response(response)
                error_code, error_message = _error_details_from_envelope(error_payload)
                raise ProxyResponseError(status_code, error_payload)
            try:
                data = await _codex_response_json(response)
            except Exception as exc:
                error_code = "upstream_error"
                error_message = "Invalid JSON from upstream"
                raise ProxyResponseError(502, openai_error("upstream_error", "Invalid JSON from upstream")) from exc
            if isinstance(data, dict):
                return cast(dict[str, JsonValue], data)
            error_code = "upstream_error"
            error_message = "Unexpected upstream payload"
            raise ProxyResponseError(502, openai_error("upstream_error", "Unexpected upstream payload"))
        assert client_session is not None
        async with _service_circuit_breaker_context(
            client_session.request(request_method, url, **request_kwargs),
            settings=settings,
            account_id=account_id,
        ) as resp:
            status_code = resp.status
            if resp.status >= 400:
                try:
                    error_payload = await _error_payload_from_response(resp)
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    message = str(exc) or "Request to upstream timed out"
                    error_code = "upstream_unavailable"
                    error_message = message
                    raise ProxyResponseError(
                        resp.status,
                        openai_error("upstream_unavailable", message),
                        failure_phase="status",
                    ) from exc
                error_code, error_message = _error_details_from_envelope(error_payload)
                raise ProxyResponseError(resp.status, error_payload, failure_phase="status")
            try:
                data = await resp.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                message = str(exc) or "Request to upstream timed out"
                error_code = "upstream_unavailable"
                error_message = message
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_unavailable", message),
                    failure_phase="body_read",
                ) from exc
            except Exception as exc:
                error_code = "upstream_error"
                error_message = "Invalid JSON from upstream"
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_error", "Invalid JSON from upstream"),
                    failure_phase="parse",
                ) from exc
            if isinstance(data, dict):
                return cast(dict[str, JsonValue], data)
            error_code = "upstream_error"
            error_message = "Unexpected upstream payload"
            raise ProxyResponseError(
                502,
                openai_error("upstream_error", "Unexpected upstream payload"),
                failure_phase="parse",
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
                kind=f"thread_goal_{operation}",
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
