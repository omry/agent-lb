from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import (
    Any,
    Mapping,
)

import aiohttp

from app.core.clients import upstream_body
from app.core.clients.codex import (
    CodexClient,
    require_route_or_direct_egress_opt_in,
)
from app.core.clients.codex_pool import acquire_codex_client, release_codex_client
from app.core.clients.http import lease_http_session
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
from app.core.clients.proxy_images import (
    _as_image_fetch_session,
    _inline_input_image_urls,
)
from app.core.clients.proxy_transport_helpers import (
    _build_upstream_headers,
    _effective_compact_connect_timeout,
    _effective_compact_total_timeout,
    _json_body_kwargs,
    _maybe_log_upstream_request_complete,
    _maybe_log_upstream_request_start,
    _remaining_total_timeout,
    _summarize_json_payload,
)
from app.core.config.settings import get_settings
from app.core.conversation_archive import archive_json
from app.core.errors import (
    openai_error,
)
from app.core.openai.models import CompactResponsePayload
from app.core.openai.parsing import (
    parse_compact_response_payload,
)
from app.core.openai.requests import ResponsesCompactRequest
from app.core.resilience.circuit_breaker import (
    CircuitBreakerOpenError,
)
from app.core.upstream_proxy import ResolvedUpstreamRoute


async def compact_responses(
    payload: ResponsesCompactRequest,
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    session: aiohttp.ClientSession | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    allow_direct_egress: bool = True,
) -> CompactResponsePayload:
    async with lease_http_session(session) as client_session:
        transport = _CompactCommandTransport(
            payload=payload,
            headers=headers,
            access_token=access_token,
            account_id=account_id,
            session=client_session,
            route=route,
            codex_client=codex_client,
            route_trace=route_trace,
            allow_direct_egress=allow_direct_egress,
        )
        return await transport.execute()


def _is_retryable_compact_status(status_code: int) -> bool:
    return status_code in {500, 502, 503, 504}


@dataclass(slots=True)
class _CompactCommandTransport:
    payload: ResponsesCompactRequest
    headers: Mapping[str, str]
    access_token: str
    account_id: str | None
    session: aiohttp.ClientSession
    route: ResolvedUpstreamRoute | None = None
    codex_client: CodexClient | None = None
    route_trace: UpstreamProxyRouteTrace | None = None
    allow_direct_egress: bool = False

    async def execute(self) -> CompactResponsePayload:
        settings = get_settings()
        upstream_base = settings.upstream_base_url.rstrip("/")
        url = f"{upstream_base}/codex/responses/compact"
        require_route_or_direct_egress_opt_in(
            route=self.route,
            allow_direct_egress=self.allow_direct_egress,
            operation="responses compact",
        )
        if self.route is None and self.route_trace is not None:
            self.route_trace.record_direct()
        upstream_headers = _build_upstream_headers(
            self.headers,
            self.access_token,
            self.account_id,
            accept="application/json",
        )
        pre_request_started_at = time.monotonic()
        compact_timeout_seconds = _effective_compact_total_timeout(settings.upstream_compact_timeout_seconds)
        effective_connect_timeout = _effective_compact_connect_timeout(settings.upstream_connect_timeout_seconds)
        payload_dict = self.payload.to_payload()
        if settings.image_inline_fetch_enabled:
            payload_dict = await _inline_input_image_urls(
                payload_dict,
                _as_image_fetch_session(self.session),
                effective_connect_timeout,
            )
        try:
            gzipped_payload = await upstream_body.gzip_body(
                json.dumps(payload_dict, ensure_ascii=True, separators=(",", ":")).encode("utf-8"),
                deadline=None if compact_timeout_seconds is None else pre_request_started_at + compact_timeout_seconds,
            )
        except upstream_body.CompressionDeadlineExceeded as exc:
            raise ProxyResponseError(
                504,
                openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
                failure_phase="request",
                failure_detail="request budget ran out while compressing the body",
                failure_exception_type=type(exc).__name__,
            ) from exc
        now = time.monotonic()
        compact_timeout_seconds = _remaining_total_timeout(
            compact_timeout_seconds,
            pre_request_started_at,
            now,
        )
        effective_connect_timeout = max(
            0.001,
            _remaining_total_timeout(
                effective_connect_timeout,
                pre_request_started_at,
                now,
            )
            or effective_connect_timeout,
        )
        timeout = aiohttp.ClientTimeout(
            total=compact_timeout_seconds,
            sock_connect=effective_connect_timeout,
            sock_read=compact_timeout_seconds,
        )
        started_at = time.monotonic()
        status_code: int | None = None
        error_code: str | None = None
        error_message: str | None = None
        failure_phase: str | None = None
        payload_object: str | None = None
        failure_detail: str | None = None
        failure_exception_type: str | None = None
        retryable_same_contract: bool | None = None
        _maybe_log_upstream_request_start(
            kind="responses_compact",
            url=url,
            headers=upstream_headers,
            method="POST",
            payload_summary=_summarize_json_payload(payload_dict),
            payload_json=json.dumps(payload_dict, ensure_ascii=True, separators=(",", ":"))
            if settings.log_upstream_request_payload
            else None,
        )
        archive_json(
            direction="codex_to_server",
            kind="compact",
            transport="http",
            payload=payload_dict,
            account_id=self.account_id,
            method="POST",
            url=url,
            headers=upstream_headers,
        )
        body_kwargs = _json_body_kwargs(payload_dict, gzipped_payload, upstream_headers)
        try:
            if self.route is not None:
                active_codex_client = self.codex_client or await acquire_codex_client(self.account_id, self.route)
                request_kwargs: dict[str, Any] = dict(body_kwargs)
                if compact_timeout_seconds is not None:
                    request_kwargs["timeout"] = compact_timeout_seconds
                try:
                    request_with_metadata = getattr(active_codex_client, "request_with_route_metadata", None)
                    if callable(request_with_metadata):
                        result = await request_with_metadata("POST", url, route=self.route, **request_kwargs)
                        resp = result.response
                        if self.route_trace is not None:
                            self.route_trace.record(route=result.route, fallback_used=result.fallback_used)
                    else:
                        resp = await active_codex_client.request("POST", url, route=self.route, **request_kwargs)
                        if self.route_trace is not None:
                            self.route_trace.record(route=self.route, fallback_used=False)
                finally:
                    await release_codex_client(active_codex_client)
                status_code = _codex_response_status(resp)
                if status_code >= 400:
                    error_payload = await _codex_error_payload_from_response(resp)
                    archive_json(
                        direction="server_to_codex",
                        kind="compact",
                        transport="http",
                        payload=error_payload,
                        account_id=self.account_id,
                        method="POST",
                        url=url,
                        status_code=status_code,
                        headers=upstream_headers,
                    )
                    error_code, error_message = _error_details_from_envelope(error_payload)
                    failure_phase = "status"
                    failure_detail = error_message
                    retryable_same_contract = _is_retryable_compact_status(status_code)
                    raise ProxyResponseError(
                        status_code,
                        error_payload,
                        failure_phase=failure_phase,
                        retryable_same_contract=retryable_same_contract,
                        failure_detail=failure_detail,
                        upstream_status_code=status_code,
                    )
                try:
                    data = await _codex_response_json(resp)
                except Exception as exc:
                    error_code = "upstream_error"
                    error_message = "Invalid JSON from upstream"
                    failure_phase = "parse"
                    failure_detail = str(exc) or error_message
                    failure_exception_type = type(exc).__name__
                    raise ProxyResponseError(
                        502,
                        openai_error("upstream_error", "Invalid JSON from upstream"),
                        failure_phase=failure_phase,
                        failure_detail=failure_detail,
                        failure_exception_type=failure_exception_type,
                        upstream_status_code=status_code,
                    ) from exc
                parsed = parse_compact_response_payload(data)
                archive_json(
                    direction="server_to_codex",
                    kind="compact",
                    transport="http",
                    payload=data,
                    account_id=self.account_id,
                    method="POST",
                    url=url,
                    status_code=status_code,
                    headers=upstream_headers,
                )
                if parsed:
                    payload_object = parsed.object
                    return parsed
                error_code = "upstream_error"
                error_message = "Unexpected upstream payload"
                failure_phase = "parse"
                failure_detail = f"payload_type={type(data).__name__}"
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_error", "Unexpected upstream payload"),
                    failure_phase=failure_phase,
                    failure_detail=failure_detail,
                    upstream_status_code=status_code,
                )
            async with _service_circuit_breaker_context(
                self.session.post(
                    url,
                    **body_kwargs,
                    timeout=timeout,
                ),
                settings=settings,
                account_id=self.account_id,
            ) as resp:
                status_code = resp.status
                if resp.status >= 400:
                    error_payload = await _error_payload_from_response(resp)
                    archive_json(
                        direction="server_to_codex",
                        kind="compact",
                        transport="http",
                        payload=error_payload,
                        account_id=self.account_id,
                        method="POST",
                        url=url,
                        status_code=status_code,
                        headers=upstream_headers,
                    )
                    error_code, error_message = _error_details_from_envelope(error_payload)
                    failure_phase = "status"
                    failure_detail = error_message
                    retryable_same_contract = _is_retryable_compact_status(resp.status)
                    raise ProxyResponseError(
                        resp.status,
                        error_payload,
                        failure_phase=failure_phase,
                        retryable_same_contract=retryable_same_contract,
                        failure_detail=failure_detail,
                        upstream_status_code=resp.status,
                    )
                try:
                    data = await resp.json(content_type=None)
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    message = str(exc) or "Request to upstream timed out"
                    error_code = "upstream_unavailable"
                    error_message = message
                    failure_phase = "body_read"
                    failure_detail = message
                    failure_exception_type = type(exc).__name__
                    retryable_same_contract = True
                    raise ProxyResponseError(
                        502,
                        openai_error("upstream_unavailable", message),
                        failure_phase=failure_phase,
                        retryable_same_contract=retryable_same_contract,
                        failure_detail=failure_detail,
                        failure_exception_type=failure_exception_type,
                        upstream_status_code=resp.status,
                    ) from exc
                except Exception as exc:
                    error_code = "upstream_error"
                    error_message = "Invalid JSON from upstream"
                    failure_phase = "parse"
                    failure_detail = str(exc) or error_message
                    failure_exception_type = type(exc).__name__
                    raise ProxyResponseError(
                        502,
                        openai_error("upstream_error", "Invalid JSON from upstream"),
                        failure_phase=failure_phase,
                        failure_detail=failure_detail,
                        failure_exception_type=failure_exception_type,
                        upstream_status_code=resp.status,
                    ) from exc
                parsed = parse_compact_response_payload(data)
                archive_json(
                    direction="server_to_codex",
                    kind="compact",
                    transport="http",
                    payload=data,
                    account_id=self.account_id,
                    method="POST",
                    url=url,
                    status_code=status_code,
                    headers=upstream_headers,
                )
                if parsed:
                    payload_object = parsed.object
                    return parsed
                error_code = "upstream_error"
                error_message = "Unexpected upstream payload"
                failure_phase = "parse"
                failure_detail = f"payload_type={type(data).__name__}"
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_error", "Unexpected upstream payload"),
                    failure_phase=failure_phase,
                    failure_detail=failure_detail,
                    upstream_status_code=resp.status,
                )
        except ProxyResponseError as exc:
            if error_code is None and error_message is None:
                error_code, error_message = _error_details_from_envelope(exc.payload)
            failure_phase = failure_phase or exc.failure_phase
            failure_detail = failure_detail or exc.failure_detail
            failure_exception_type = failure_exception_type or exc.failure_exception_type
            if retryable_same_contract is None:
                retryable_same_contract = exc.retryable_same_contract
            raise
        except CircuitBreakerOpenError as exc:
            error_code = "upstream_unavailable"
            error_message = "Upstream circuit breaker is open"
            failure_phase = "connect"
            failure_detail = str(exc)
            failure_exception_type = type(exc).__name__
            retryable_same_contract = True
            raise ProxyResponseError(
                503,
                openai_error("upstream_unavailable", error_message),
                failure_phase=failure_phase,
                retryable_same_contract=retryable_same_contract,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
            ) from exc
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            message = str(exc) or "Request to upstream timed out"
            error_code = "upstream_unavailable"
            error_message = message
            failure_phase = "connect"
            failure_detail = message
            failure_exception_type = type(exc).__name__
            retryable_same_contract = True
            raise ProxyResponseError(
                502,
                openai_error("upstream_unavailable", message),
                failure_phase=failure_phase,
                retryable_same_contract=retryable_same_contract,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
            ) from exc
        except Exception as exc:
            if self.route is None:
                raise
            message = str(exc) or "Request to upstream failed before response"
            error_code = "upstream_unavailable"
            error_message = message
            failure_phase = "connect"
            failure_detail = message
            failure_exception_type = type(exc).__name__
            retryable_same_contract = True
            raise ProxyResponseError(
                502,
                openai_error("upstream_unavailable", message),
                failure_phase=failure_phase,
                retryable_same_contract=retryable_same_contract,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
            ) from exc
        finally:
            _maybe_log_upstream_request_complete(
                kind="responses_compact",
                url=url,
                headers=upstream_headers,
                method="POST",
                started_at=started_at,
                status_code=status_code,
                error_code=error_code,
                error_message=error_message,
                failure_phase=failure_phase,
                payload_object=payload_object,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
                retryable_same_contract=retryable_same_contract,
            )
