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
    CodexTransportError,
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
    _codex_route_transport_error_message,
    _error_details_from_envelope,
    _error_payload_from_response,
    _service_circuit_breaker_context,
)
from app.core.clients.proxy_transport_helpers import (
    _effective_transcribe_connect_timeout,
    _effective_transcribe_total_timeout,
    _maybe_log_upstream_request_complete,
    _maybe_log_upstream_request_start,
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

_TRANSCRIBE_FORWARD_HEADER_PREFIXES = ("x-openai-", "x-codex-")


def _build_upstream_transcribe_headers(
    inbound: Mapping[str, str],
    access_token: str,
    account_id: str | None,
) -> dict[str, str]:

    headers: dict[str, str] = {}
    headers["Authorization"] = f"Bearer {access_token}"
    if account_id:
        headers["chatgpt-account-id"] = account_id
    for key, value in inbound.items():
        lower = key.lower()
        if lower == "user-agent":
            headers[key] = value
        elif lower.startswith(_TRANSCRIBE_FORWARD_HEADER_PREFIXES):
            headers[key] = value
    return headers


def _summarize_transcription_payload(
    *,
    filename: str,
    content_type: str | None,
    prompt: str | None,
    audio_bytes: bytes,
) -> dict[str, JsonValue]:
    return {
        "filename": filename,
        "content_type": content_type,
        "prompt_present": prompt is not None,
        "audio_bytes": len(audio_bytes),
    }


async def transcribe_audio(
    audio_bytes: bytes,
    *,
    filename: str,
    content_type: str | None,
    prompt: str | None,
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    base_url: str | None = None,
    session: aiohttp.ClientSession | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    allow_direct_egress: bool = True,
) -> dict[str, JsonValue]:
    async with lease_http_session(session) as client_session:
        return await _transcribe_audio_with_session(
            audio_bytes,
            filename=filename,
            content_type=content_type,
            prompt=prompt,
            headers=headers,
            access_token=access_token,
            account_id=account_id,
            base_url=base_url,
            session=client_session,
            route=route,
            codex_client=codex_client,
            route_trace=route_trace,
            allow_direct_egress=allow_direct_egress,
        )


async def _transcribe_audio_with_session(
    audio_bytes: bytes,
    *,
    filename: str,
    content_type: str | None,
    prompt: str | None,
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    session: aiohttp.ClientSession,
    base_url: str | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    allow_direct_egress: bool = False,
) -> dict[str, JsonValue]:
    settings = get_settings()
    upstream_base = (base_url or settings.upstream_base_url).rstrip("/")
    url = f"{upstream_base}/transcribe"
    upstream_headers = _build_upstream_transcribe_headers(
        headers,
        access_token,
        account_id,
    )

    effective_total_timeout = _effective_transcribe_total_timeout(
        settings.transcription_request_budget_seconds,
    )
    effective_connect_timeout = _effective_transcribe_connect_timeout(settings.upstream_connect_timeout_seconds)
    timeout = aiohttp.ClientTimeout(
        total=effective_total_timeout,
        sock_connect=effective_connect_timeout,
        sock_read=effective_total_timeout,
    )
    require_route_or_direct_egress_opt_in(
        route=route,
        allow_direct_egress=allow_direct_egress,
        operation="audio transcription",
    )
    if route is None and route_trace is not None:
        route_trace.record_direct()

    normalized_filename = filename.strip() if filename else ""
    if not normalized_filename:
        normalized_filename = "audio.wav"
    normalized_content_type = content_type.strip() if content_type else ""
    if not normalized_content_type:
        normalized_content_type = "application/octet-stream"

    form = aiohttp.FormData()
    form.add_field(
        "file",
        audio_bytes,
        filename=normalized_filename,
        content_type=normalized_content_type,
    )
    if prompt is not None:
        form.add_field("prompt", prompt)

    client_session = session
    started_at = time.monotonic()
    status_code: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    metadata = _summarize_transcription_payload(
        filename=normalized_filename,
        content_type=normalized_content_type,
        prompt=prompt,
        audio_bytes=audio_bytes,
    )
    _maybe_log_upstream_request_start(
        kind="transcribe",
        url=url,
        headers=upstream_headers,
        method="POST",
        payload_summary=json.dumps(metadata, ensure_ascii=True, separators=(",", ":")),
        payload_json=json.dumps(metadata, ensure_ascii=True, separators=(",", ":"))
        if settings.log_upstream_request_payload
        else None,
    )
    try:
        if route is not None:
            active_codex_client = codex_client or await acquire_codex_client(account_id, route)
            data_fields: dict[str, str] = {}
            if prompt is not None:
                data_fields["prompt"] = prompt
            try:
                request_with_metadata = getattr(active_codex_client, "request_with_route_metadata", None)
                request_kwargs: dict[str, Any] = {
                    "files": {
                        "file": (
                            normalized_filename,
                            audio_bytes,
                            normalized_content_type,
                        )
                    },
                    "data": data_fields,
                    "headers": upstream_headers,
                    "timeout": effective_total_timeout,
                }
                if callable(request_with_metadata):
                    result = await request_with_metadata("POST", url, route=route, **request_kwargs)
                    response = result.response
                    if route_trace is not None:
                        route_trace.record(route=result.route, fallback_used=result.fallback_used)
                else:
                    response = await active_codex_client.request("POST", url, route=route, **request_kwargs)
                    if route_trace is not None:
                        route_trace.record(route=route, fallback_used=False)
            except CodexTransportError as exc:
                error_code = "upstream_unavailable"
                error_message = _codex_route_transport_error_message(
                    route=route,
                    route_trace=route_trace,
                    operation="transcribe",
                    exc=exc,
                )
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_unavailable", error_message),
                ) from exc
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
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_error", "Invalid JSON from upstream"),
                ) from exc
            if isinstance(data, dict):
                return cast(dict[str, JsonValue], data)
            error_code = "upstream_error"
            error_message = "Unexpected upstream payload"
            raise ProxyResponseError(
                502,
                openai_error("upstream_error", "Unexpected upstream payload"),
            )
        async with _service_circuit_breaker_context(
            client_session.post(
                url,
                data=form,
                headers=upstream_headers,
                timeout=timeout,
            ),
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
                return data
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
        message = _codex_route_transport_error_message(
            route=route,
            route_trace=route_trace,
            operation="transcribe",
            exc=exc,
        )
        error_code = "upstream_unavailable"
        error_message = message
        raise ProxyResponseError(
            502,
            openai_error("upstream_unavailable", message),
        ) from exc
    finally:
        _maybe_log_upstream_request_complete(
            kind="transcribe",
            url=url,
            headers=upstream_headers,
            method="POST",
            started_at=started_at,
            status_code=status_code,
            error_code=error_code,
            error_message=error_message,
        )
