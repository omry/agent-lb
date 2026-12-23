from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from typing import cast

import anyio
from fastapi import WebSocket

from app.core.balancer.types import UpstreamError
from app.core.errors import (
    OpenAIErrorEnvelope,
    openai_error,
)
from app.core.openai.models import OpenAIEvent
from app.core.openai.response_observability import (
    extract_openai_response_metadata,
    observe_openai_response,
)
from app.core.types import JsonValue
from app.db.models import (
    Account,
)
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_request_counts_against_queue,
)
from app.modules.proxy._service.http_bridge.retryable_overload import (
    retryable_connect_failure,
)
from app.modules.proxy._service.support import (
    _DownstreamWebSocketActivity,
    _stream_settlement_error_payload,
    _StreamSettlement,
    _WebSocketReceiveTimeout,
    _WebSocketRequestState,
    _WebSocketUpstreamControl,
)
from app.modules.proxy._service.websocket.facade import _facade
from app.modules.proxy._service.websocket.helpers import (
    _prepare_websocket_request_state_for_auth_replay,
    _release_websocket_response_create_gate,
    _sanitize_websocket_connect_failure,
    _serialize_websocket_error_event,
    _websocket_auth_failure_requires_reauth,
    _websocket_continuity_response_ids,
    _websocket_downstream_response_id,
    _websocket_event_error_code,
    _websocket_event_error_message,
    _websocket_event_error_type,
    _websocket_receive_timeout_for_pending_requests,
    _wrapped_websocket_error_event,
)
from app.modules.proxy._service.websocket.protocol import _WebSocketServiceProtocol
from app.modules.proxy.helpers import (
    _normalize_error_code,
    _upstream_error_from_openai,
)


class _WebSocketFinalizeMixin:
    async def _handle_precreated_websocket_auth_failure(
        self,
        *,
        account: Account,
        request_state: "_WebSocketRequestState",
        upstream_control: "_WebSocketUpstreamControl",
        error_message: str | None,
    ) -> bool:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        if _prepare_websocket_request_state_for_auth_replay(request_state) is None:
            return False

        if _websocket_auth_failure_requires_reauth(error_message):
            failure_code = _facade()._WEBSOCKET_SESSION_EXPIRED_FAILURE_CODE
        elif request_state.auth_replay_counts_by_account.get(account.id, 0) == 0:
            request_state.auth_replay_counts_by_account[account.id] = 1
            request_state.force_refresh_account_id = account.id
            request_state.preferred_account_id = account.id
            upstream_control.reconnect_requested = True
            upstream_control.suppress_downstream_event = True
            upstream_control.replay_request_state = request_state
            return True
        else:
            failure_code = _facade()._WEBSOCKET_AUTH_INVALIDATED_FAILURE_CODE

        await proxy._load_balancer.mark_permanent_failure(account, failure_code)
        request_state.force_refresh_account_id = None
        request_state.preferred_account_id = None
        request_state.excluded_account_ids.add(account.id)
        upstream_control.reconnect_requested = True
        upstream_control.suppress_downstream_event = True
        upstream_control.replay_request_state = request_state
        return True

    async def _next_websocket_receive_timeout(
        self,
        pending_requests: deque[_WebSocketRequestState],
        *,
        pending_lock: anyio.Lock,
        proxy_request_budget_seconds: float,
        stream_idle_timeout_seconds: float,
    ) -> _WebSocketReceiveTimeout | None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        async with pending_lock:
            started_ats = [
                request_state.started_at
                for request_state in pending_requests
                if _http_bridge_request_counts_against_queue(request_state)
            ]
        return _websocket_receive_timeout_for_pending_requests(
            started_ats,
            proxy_request_budget_seconds=proxy_request_budget_seconds,
            stream_idle_timeout_seconds=stream_idle_timeout_seconds,
        )

    async def _emit_pending_websocket_keepalive(
        self,
        websocket: WebSocket,
        *,
        pending_requests: deque[_WebSocketRequestState],
        pending_lock: anyio.Lock,
        client_send_lock: anyio.Lock,
        downstream_activity: _DownstreamWebSocketActivity,
        codex_session_affinity: bool,
    ) -> bool:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        async with pending_lock:
            keepalive_ids = [
                request_state.response_id for request_state in pending_requests if request_state.response_id is not None
            ]
            precreated_request_ids = [
                request_state.request_id for request_state in pending_requests if request_state.response_id is None
            ]
        emitted = False
        for response_id in keepalive_ids:
            event = {
                "type": "response.in_progress",
                "response": {"id": response_id, "status": "in_progress"},
            }
            await proxy._send_downstream_websocket_text(
                websocket,
                client_send_lock=client_send_lock,
                text=json.dumps(event, ensure_ascii=True, separators=(",", ":")),
                downstream_activity=downstream_activity,
            )
            emitted = True
        if codex_session_affinity:
            for request_id in precreated_request_ids:
                event = {
                    "type": "codex.keepalive",
                    "request_id": request_id,
                    "status": "pending_response_created",
                }
                await proxy._send_downstream_websocket_text(
                    websocket,
                    client_send_lock=client_send_lock,
                    text=json.dumps(event, ensure_ascii=True, separators=(",", ":")),
                    downstream_activity=downstream_activity,
                )
                emitted = True
        return emitted

    async def _fail_expired_pending_websocket_requests(
        self,
        *,
        account_id_value: str | None,
        pending_requests: deque[_WebSocketRequestState],
        pending_lock: anyio.Lock,
        request_budget_seconds: float,
        error_code: str,
        error_message: str,
        api_key: ApiKeyData | None,
        websocket: WebSocket | None = None,
        client_send_lock: anyio.Lock | None = None,
        response_create_gate: asyncio.Semaphore | None = None,
    ) -> None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        now = time.monotonic()
        async with pending_lock:
            expired_requests = [
                request_state
                for request_state in list(pending_requests)
                if now >= request_state.started_at + request_budget_seconds
            ]
            for request_state in expired_requests:
                pending_requests.remove(request_state)
        if not expired_requests:
            return
        await proxy._fail_pending_websocket_requests(
            account_id_value=account_id_value,
            pending_requests=deque(expired_requests),
            pending_lock=anyio.Lock(),
            error_code=error_code,
            error_message=error_message,
            api_key=api_key,
            websocket=websocket,
            client_send_lock=client_send_lock,
            response_create_gate=response_create_gate,
        )

    async def _finalize_websocket_request_state(
        self,
        request_state: _WebSocketRequestState,
        *,
        account: Account,
        account_id_value: str,
        event: OpenAIEvent | None,
        event_type: str | None,
        payload: dict[str, JsonValue] | None,
        api_key: ApiKeyData | None,
        upstream_control: _WebSocketUpstreamControl,
        response_create_gate: asyncio.Semaphore,
    ) -> None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        status = "success"
        error_code = None
        error_message = None
        usage = None
        error_payload: UpstreamError | None = None
        response_id = request_state.response_id or request_state.request_id
        response_service_tier = request_state.service_tier

        if request_state.draining_until_terminal:
            await _release_websocket_response_create_gate(request_state, response_create_gate)
            await proxy._release_websocket_reservation(request_state.api_key_reservation)
            request_state.api_key_reservation = None
            return

        if event_type == "error":
            error = event.error if event else None
            status = "error"
            error_code = _normalize_error_code(
                error.code if error else _websocket_event_error_code(event_type, payload),
                error.type if error else _websocket_event_error_type(event_type, payload),
            )
            error_message = error.message if error else _websocket_event_error_message(event_type, payload)
            error_payload = _upstream_error_from_openai(error)
        elif event_type in {"response.failed", "response.incomplete"}:
            status = "error"
            error = event.response.error if event and event.response else None
            error_code = _normalize_error_code(error.code if error else None, error.type if error else None)
            error_message = error.message if error else None
            if event_type == "response.failed":
                error_payload = _upstream_error_from_openai(error)
            usage = event.response.usage if event and event.response else None
            if event and event.response and event.response.id:
                response_id = event.response.id
        elif event_type == "response.completed":
            usage = event.response.usage if event and event.response else None
            if event and event.response and event.response.id:
                response_id = event.response.id

        actual_service_tier = _facade()._service_tier_from_event_payload(payload)
        if actual_service_tier is not None:
            request_state.actual_service_tier = actual_service_tier
            response_service_tier = actual_service_tier

        settlement = _StreamSettlement(
            status=status,
            model=request_state.model or "",
            service_tier=response_service_tier,
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            cached_input_tokens=(
                usage.input_tokens_details.cached_tokens if usage and usage.input_tokens_details else None
            ),
            error_code=error_code,
            error_message=error_message,
            error=error_payload,
        )
        if event_type in {"response.failed", "response.incomplete", "error"}:
            settlement.record_success = False
        if event_type in {"response.failed", "error"}:
            settlement.account_health_error = _facade()._should_penalize_stream_error(error_code) and not getattr(
                request_state,
                "account_health_error_handled",
                False,
            )
        if request_state.suppressed_duplicate_tool_call and error_code == "stream_incomplete":
            settlement.account_health_error = False
        if (
            error_code == "stream_incomplete"
            and request_state.previous_response_id is not None
            and error_message == "Upstream websocket closed before response.completed"
        ):
            settlement.account_health_error = False
        proxy._cancel_request_state_api_key_reservation_heartbeat(request_state)
        await _release_websocket_response_create_gate(request_state, response_create_gate)
        await proxy._settle_stream_api_key_usage(
            api_key,
            request_state.api_key_reservation,
            settlement,
            response_id,
        )
        if settlement.account_health_error:
            await proxy._handle_stream_error(
                account,
                _stream_settlement_error_payload(settlement),
                settlement.error_code or "upstream_error",
            )
            upstream_control.reconnect_requested = True
            upstream_control.retire_after_drain = True
        elif settlement.record_success:
            await proxy._load_balancer.record_success(account)
            for remembered_response_id in _websocket_continuity_response_ids(request_state, response_id):
                proxy._remember_websocket_previous_response_owner(
                    previous_response_id=remembered_response_id,
                    api_key_id=api_key.id if api_key is not None else None,
                    account_id=account_id_value,
                    session_id=request_state.session_id,
                )

        latency_ms = int((time.monotonic() - request_state.started_at) * 1000)
        cached_input_tokens = usage.input_tokens_details.cached_tokens if usage and usage.input_tokens_details else None
        reasoning_tokens = (
            usage.output_tokens_details.reasoning_tokens if usage and usage.output_tokens_details else None
        )
        obs = extract_openai_response_metadata(
            event.response if event else None,
            raw_payload=payload,
            current=request_state.response_meta,
        )
        request_state.response_meta = obs
        if status == "success" and (
            request_state.pending_function_call_ids
            or obs.stop_reason in ("tool_calls", "pause_turn", "elicitation", "approval_required")
        ):
            status = "interrupted"
        if not request_state.skip_request_log:
            request_log_response_id = (
                _websocket_downstream_response_id(request_state) if settlement.record_success else response_id
            )
            observe_openai_response(
                request_id=request_log_response_id,
                account_id=account_id_value,
                requested_model=request_state.model,
                metadata=obs,
            )
            await proxy._write_request_log(
                identity=request_state.identity,
                factory_attribution=request_state.factory_attribution,
                request_attribution=request_state.request_attribution,
                account_id=account_id_value,
                api_key=api_key,
                request_id=request_log_response_id,
                model=request_state.model or "",
                latency_ms=latency_ms,
                status=status,
                error_code=error_code,
                error_message=error_message,
                upstream_observation=request_state.bridge_observation,
                input_tokens=usage.input_tokens if usage else None,
                output_tokens=usage.output_tokens if usage else None,
                cached_input_tokens=cached_input_tokens,
                reasoning_tokens=reasoning_tokens,
                reasoning_effort=request_state.reasoning_effort,
                transport=request_state.transport,
                service_tier=response_service_tier,
                requested_service_tier=request_state.requested_service_tier,
                actual_service_tier=request_state.actual_service_tier,
                latency_first_token_ms=request_state.latency_first_token_ms,
                session_id=request_state.client_session_id or request_state.session_id,
                upstream_proxy_route_mode=request_state.upstream_proxy_route_mode,
                upstream_proxy_pool_id=request_state.upstream_proxy_pool_id,
                upstream_proxy_endpoint_id=request_state.upstream_proxy_endpoint_id,
                upstream_proxy_fallback_used=(
                    request_state.upstream_proxy_fallback_used if request_state.upstream_proxy_endpoint_id else None
                ),
                upstream_proxy_fail_closed_reason=request_state.upstream_proxy_fail_closed_reason,
                useragent=request_state.useragent,
                useragent_group=request_state.useragent_group,
                response_model=obs.response_model,
                stop_reason=obs.stop_reason,
                stop_details_category=obs.stop_details_category,
            )

    async def _emit_websocket_connect_failure(
        self,
        websocket: WebSocket,
        *,
        client_send_lock: anyio.Lock,
        account_id: str | None,
        api_key: ApiKeyData | None,
        request_state: _WebSocketRequestState,
        status_code: int,
        payload: OpenAIErrorEnvelope,
        error_code: str,
        error_message: str,
    ) -> None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        status_code, payload, error_code, error_message = _sanitize_websocket_connect_failure(
            request_state=request_state,
            status_code=status_code,
            payload=payload,
            error_code=error_code,
            error_message=error_message,
        )
        status_code, payload = retryable_connect_failure(status_code, payload)
        await proxy._release_websocket_request_state_reservation(request_state)
        await proxy._write_websocket_connect_failure(
            account_id=account_id,
            api_key=api_key,
            request_state=request_state,
            error_code=error_code,
            error_message=error_message,
        )
        response_create_gate = request_state.response_create_gate
        if response_create_gate is not None:
            await _release_websocket_response_create_gate(request_state, response_create_gate)
        async with client_send_lock:
            await websocket.send_text(
                _serialize_websocket_error_event(_wrapped_websocket_error_event(status_code, payload))
            )

    async def _emit_websocket_proxy_request_timeout(
        self,
        websocket: WebSocket,
        *,
        client_send_lock: anyio.Lock,
        account_id: str | None,
        api_key: ApiKeyData | None,
        request_state: _WebSocketRequestState,
    ) -> None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        await proxy._emit_websocket_connect_failure(
            websocket,
            client_send_lock=client_send_lock,
            account_id=account_id,
            api_key=api_key,
            request_state=request_state,
            status_code=502,
            payload=openai_error(
                "upstream_request_timeout",
                "Proxy request budget exhausted",
                error_type="server_error",
            ),
            error_code="upstream_request_timeout",
            error_message="Proxy request budget exhausted",
        )
