from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from typing import Any, Mapping, cast

import anyio
from fastapi import WebSocket
from pydantic import ValidationError

from app.core.clients.proxy import (
    ProxyResponseError,
)
from app.core.clients.proxy_websocket import (
    UpstreamResponsesWebSocket,
    filter_inbound_websocket_headers,
)
from app.core.errors import (
    openai_error,
    response_failed_event,
)
from app.core.exceptions import AppError
from app.core.openai.exceptions import ClientPayloadError
from app.core.openai.parsing import parse_sse_event
from app.core.openai.response_observability import (
    extract_openai_response_metadata,
)
from app.core.types import JsonValue
from app.core.utils.request_id import get_request_id
from app.core.utils.sse import format_sse_event, parse_sse_data_json
from app.db.models import (
    Account,
)
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy._service.http_bridge.retryable_overload import (
    retryable_overload_event,
)
from app.modules.proxy._service.support import (
    _clear_websocket_request_error_overrides,
    _DownstreamWebSocketActivity,
    _event_type_from_payload,
    _record_response_event,
    _request_log_useragent_fields,
    _wait_for_websocket_continuity_gap,
    _websocket_full_replay_should_wait_for_continuity,
    _WebSocketContinuityState,
    _WebSocketRequestState,
    _WebSocketUpstreamControl,
    is_first_output_event,
)
from app.modules.proxy._service.websocket import downstream_close
from app.modules.proxy._service.websocket.connect_mixin import _WebSocketConnectMixin
from app.modules.proxy._service.websocket.facade import _facade
from app.modules.proxy._service.websocket.finalize_mixin import _WebSocketFinalizeMixin
from app.modules.proxy._service.websocket.helpers import (
    _app_error_to_websocket_event,
    _assign_websocket_response_id,
    _find_websocket_request_state_by_response_id,
    _is_websocket_response_create,
    _match_websocket_request_state_for_anonymous_event,
    _matching_websocket_request_states_for_missing_tool_output_error,
    _matching_websocket_request_states_for_previous_response_error,
    _maybe_rewrite_websocket_previous_response_not_found_event,
    _parse_websocket_payload,
    _pop_matching_websocket_request_states,
    _pop_replayable_precreated_websocket_request_state,
    _pop_terminal_websocket_request_state,
    _prepare_websocket_request_state_for_visible_output_replay,
    _record_websocket_continuity_completion,
    _release_websocket_response_create_gate,
    _rewrite_websocket_continuity_corruption_event,
    _rewrite_websocket_downstream_response_id,
    _rewrite_websocket_previous_response_owner_unavailable_event,
    _rewrite_websocket_suppressed_duplicate_tool_call_completion_event,
    _sanitize_websocket_previous_response_error,
    _serialize_websocket_error_event,
    _websocket_continuity_error_fields,
    _websocket_event_error_code,
    _websocket_event_error_message,
    _websocket_event_error_param,
    _websocket_event_error_type,
    _websocket_full_resend_conflicts_with_visible_pending,
    _websocket_precreated_auth_error_code,
    _websocket_precreated_retry_error_code,
    _websocket_request_can_rotate_account,
    _websocket_response_create_text_from_bytes,
    _websocket_response_id,
    _wrapped_websocket_error_event,
)
from app.modules.proxy._service.websocket.owner_mixin import _WebSocketOwnerMixin
from app.modules.proxy._service.websocket.prepare_mixin import _WebSocketPrepareMixin
from app.modules.proxy._service.websocket.protocol import _WebSocketServiceProtocol
from app.modules.proxy._service.websocket.relay_mixin import _WebSocketRelayMixin
from app.modules.proxy._service.websocket.terminal_mixin import _WebSocketTerminalMixin
from app.modules.proxy._service.websocket.upstream_open_mixin import _WebSocketUpstreamOpenMixin
from app.modules.proxy.affinity import (
    _AffinityPolicy,
    _owner_lookup_session_id_from_headers,
    _sticky_key_from_turn_state_header,
)
from app.modules.proxy.helpers import (
    _normalize_error_code,
    _parse_openai_error,
)
from app.modules.proxy.load_balancer import AccountLease
from app.modules.proxy.payload_rejections import rejected_payload_error
from app.modules.proxy.request_policy import (
    openai_invalid_payload_error,
)
from app.modules.proxy.tool_call_dedupe import (
    mark_duplicate_tool_call_downstream_event,
    rewrite_parallel_tool_call_text,
)
from app.modules.proxy.tool_call_dedupe import (
    response_id_from_payload as tool_call_response_id_from_payload,
)


class _WebSocketMixin(
    _WebSocketPrepareMixin,
    _WebSocketConnectMixin,
    _WebSocketUpstreamOpenMixin,
    _WebSocketOwnerMixin,
    _WebSocketRelayMixin,
    _WebSocketFinalizeMixin,
    _WebSocketTerminalMixin,
):
    async def proxy_responses_websocket(
        self,
        websocket: WebSocket,
        headers: Mapping[str, str],
        *,
        codex_session_affinity: bool,
        openai_cache_affinity: bool,
        api_key: ApiKeyData | None,
    ) -> None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        filtered_headers = filter_inbound_websocket_headers(dict(headers))
        useragent, useragent_group = _request_log_useragent_fields(headers)
        runtime_settings = _facade().get_settings()
        settings = await _facade().get_settings_cache().get()
        prefer_earlier_reset = settings.prefer_earlier_reset_accounts
        sticky_threads_enabled = settings.sticky_threads_enabled
        openai_cache_affinity_max_age_seconds = settings.openai_cache_affinity_max_age_seconds
        routing_strategy = _facade()._routing_strategy(settings)
        pending_requests: deque[_WebSocketRequestState] = deque()
        pending_lock = anyio.Lock()
        client_send_lock = anyio.Lock()
        response_create_gate = asyncio.Semaphore(1)
        upstream: UpstreamResponsesWebSocket | None = None
        upstream_reader: asyncio.Task[None] | None = None
        upstream_control: _WebSocketUpstreamControl | None = None
        continuity_state = proxy._websocket_continuity_state_for_request(
            headers,
            api_key=api_key,
            codex_session_affinity=codex_session_affinity,
        )
        account: Account | None = None
        account_lease: AccountLease | None = None
        upstream_turn_state: str | None = _sticky_key_from_turn_state_header(headers)
        downstream_activity = _DownstreamWebSocketActivity()
        replay_state: _WebSocketRequestState | None = None

        async def release_current_account_lease() -> None:
            nonlocal account_lease
            await proxy._load_balancer.release_account_lease(account_lease)
            account_lease = None

        try:
            while True:
                if upstream_reader is not None and upstream_reader.done():
                    try:
                        await upstream_reader
                    except asyncio.CancelledError:
                        pass
                    if replay_state is None and upstream_control is not None:
                        replay_state = upstream_control.replay_request_state
                    upstream_reader = None
                    downstream_activity.relaying = False
                    upstream_control = None
                    if upstream is not None:
                        try:
                            await upstream.close()
                        except Exception:
                            _facade().logger.debug("Failed to close upstream websocket", exc_info=True)
                    upstream = None
                    await release_current_account_lease()
                    account = None

                text_data: str | None = None
                bytes_data: bytes | None = None
                request_state: _WebSocketRequestState | None = None
                request_state_registered = False
                request_affinity = _AffinityPolicy()
                payload: dict[str, JsonValue] | None = None
                if replay_state is not None:
                    request_state = replay_state
                    replay_state = None
                    request_affinity = request_state.affinity_policy
                    text_data = request_state.request_text
                    if text_data is None:
                        await proxy._release_websocket_request_state_reservation(request_state)
                        await proxy._emit_websocket_terminal_error(
                            websocket,
                            client_send_lock=client_send_lock,
                            request_state=request_state,
                            error_code="stream_incomplete",
                            error_message="Upstream websocket closed before response.completed",
                            error_type="server_error",
                            downstream_activity=downstream_activity,
                        )
                        await _release_websocket_response_create_gate(request_state, response_create_gate)
                        continue
                    payload = _parse_websocket_payload(text_data)
                    if payload is None:
                        await proxy._release_websocket_request_state_reservation(request_state)
                        await proxy._emit_websocket_terminal_error(
                            websocket,
                            client_send_lock=client_send_lock,
                            request_state=request_state,
                            error_code="upstream_error",
                            error_message="Invalid replay request payload",
                            error_type="server_error",
                            downstream_activity=downstream_activity,
                        )
                        await _release_websocket_response_create_gate(request_state, response_create_gate)
                        continue
                    async with pending_lock:
                        pending_requests.append(request_state)
                    proxy._start_request_state_api_key_reservation_heartbeat(
                        request_state,
                        api_key=request_state.api_key or api_key,
                        surface="websocket",
                    )
                    request_state_registered = True
                else:
                    downstream_idle_timeout_seconds = runtime_settings.proxy_downstream_websocket_idle_timeout_seconds
                    message: Any | None = None
                    try:
                        message = await asyncio.wait_for(
                            websocket.receive(),
                            timeout=min(
                                downstream_idle_timeout_seconds, _facade()._DOWNSTREAM_WEBSOCKET_RECEIVE_POLL_SECONDS
                            ),
                        )
                    except asyncio.TimeoutError:
                        close_args = {
                            "pending_lock": pending_lock,
                            "activity": downstream_activity,
                            "idle_timeout_seconds": downstream_idle_timeout_seconds,
                        }
                        if await downstream_close.due(pending_requests, **close_args) is None:
                            continue
                        closed = False
                        async with client_send_lock:
                            try:
                                message = await asyncio.wait_for(websocket.receive(), timeout=0.05)
                            except asyncio.TimeoutError:
                                closed = await downstream_close.close_if_due(websocket, pending_requests, **close_args)
                        if closed:
                            break
                        if message is None:
                            continue
                    downstream_activity.mark()
                    message_type = message["type"]

                    if message_type == "websocket.disconnect":
                        downstream_activity.mark_disconnected()
                        break
                    if message_type != "websocket.receive":
                        continue
                    if downstream_close.draining():
                        async with client_send_lock:
                            if await downstream_close.close_if_due(
                                websocket, pending_requests, pending_lock=pending_lock, activity=downstream_activity
                            ):
                                break

                    text_data = message.get("text")
                    bytes_data = message.get("bytes")
                    if text_data is None and bytes_data is not None:
                        response_create_text = _websocket_response_create_text_from_bytes(bytes_data)
                        if response_create_text is not None:
                            text_data, bytes_data = response_create_text, None

                    if text_data is not None:
                        payload = _parse_websocket_payload(text_data)
                        if payload is not None and _is_websocket_response_create(payload):
                            try:
                                prepared_request = await proxy._prepare_websocket_response_create_request(
                                    payload,
                                    headers=headers,
                                    codex_session_affinity=codex_session_affinity,
                                    openai_cache_affinity=openai_cache_affinity,
                                    sticky_threads_enabled=sticky_threads_enabled,
                                    openai_cache_affinity_max_age_seconds=openai_cache_affinity_max_age_seconds,
                                    api_key=api_key,
                                    continuity_state=continuity_state,
                                    useragent=useragent,
                                    useragent_group=useragent_group,
                                )
                                if await _websocket_full_replay_should_wait_for_continuity(
                                    prepared_request.request_state,
                                    pending_requests,
                                    pending_lock=pending_lock,
                                    codex_session_affinity=codex_session_affinity,
                                ):
                                    await proxy._release_websocket_request_state_reservation(
                                        prepared_request.request_state
                                    )
                                    wait_started_at = time.monotonic()
                                    waited_for_anchor = await _wait_for_websocket_continuity_gap(
                                        pending_requests,
                                        pending_lock=pending_lock,
                                        timeout_seconds=runtime_settings.proxy_request_budget_seconds,
                                    )
                                    _facade().logger.info(
                                        "websocket_full_replay_waited_for_continuity waited=%s elapsed_ms=%s "
                                        "original_items=%s",
                                        waited_for_anchor,
                                        int((time.monotonic() - wait_started_at) * 1000),
                                        prepared_request.request_state.input_item_count,
                                    )
                                    prepared_request = await proxy._prepare_websocket_response_create_request(
                                        payload,
                                        headers=headers,
                                        codex_session_affinity=codex_session_affinity,
                                        openai_cache_affinity=openai_cache_affinity,
                                        sticky_threads_enabled=sticky_threads_enabled,
                                        openai_cache_affinity_max_age_seconds=openai_cache_affinity_max_age_seconds,
                                        api_key=api_key,
                                        continuity_state=continuity_state,
                                        useragent=useragent,
                                        useragent_group=useragent_group,
                                    )
                                request_state = prepared_request.request_state
                                request_affinity = prepared_request.affinity_policy
                                text_data = prepared_request.text_data
                            except ProxyResponseError as exc:
                                (
                                    status_code,
                                    error_payload,
                                    _error_code,
                                    _error_message,
                                ) = _sanitize_websocket_previous_response_error(
                                    previous_response_id=_facade()._previous_response_id_from_payload(payload),
                                    session_id=_owner_lookup_session_id_from_headers(headers),
                                    status_code=exc.status_code,
                                    payload=exc.payload,
                                    error_code="upstream_error",
                                    error_message="Upstream error",
                                    surface="websocket_connect",
                                    expose_stale_previous_response_classifier=codex_session_affinity,
                                )
                                async with client_send_lock:
                                    await websocket.send_text(
                                        _serialize_websocket_error_event(
                                            _wrapped_websocket_error_event(status_code, error_payload)
                                        )
                                    )
                                continue
                            except AppError as exc:
                                async with client_send_lock:
                                    await websocket.send_text(
                                        _serialize_websocket_error_event(_app_error_to_websocket_event(exc))
                                    )
                                continue
                            except (ClientPayloadError, ValidationError) as exc:
                                rejection = rejected_payload_error(
                                    exc, surface="websocket", payload=payload, useragent=useragent
                                )
                                async with client_send_lock:
                                    await websocket.send_text(
                                        _serialize_websocket_error_event(_wrapped_websocket_error_event(400, rejection))
                                    )
                                continue

                if upstream_reader is not None and upstream_reader.done():
                    try:
                        await upstream_reader
                    except asyncio.CancelledError:
                        pass
                    if replay_state is None and upstream_control is not None:
                        replay_state = upstream_control.replay_request_state
                    upstream_reader = None
                    downstream_activity.relaying = False
                    upstream_control = None
                    if upstream is not None:
                        try:
                            await upstream.close()
                        except Exception:
                            _facade().logger.debug("Failed to close upstream websocket", exc_info=True)
                    upstream = None
                    await release_current_account_lease()
                    account = None

                if (
                    request_state is not None
                    and upstream_control is not None
                    and upstream_control.reconnect_requested
                    and upstream_reader is not None
                ):
                    await upstream_reader
                    if replay_state is None:
                        replay_state = upstream_control.replay_request_state
                    upstream_reader = None
                    downstream_activity.relaying = False
                    upstream_control = None
                    if upstream is not None:
                        try:
                            await upstream.close()
                        except Exception:
                            _facade().logger.debug("Failed to close upstream websocket", exc_info=True)
                    upstream = None
                    await release_current_account_lease()
                    account = None

                if (
                    request_state is not None
                    and request_state.previous_response_id is not None
                    and request_state.preferred_account_id is None
                ):
                    try:
                        request_state.preferred_account_id = await proxy._resolve_websocket_previous_response_owner(
                            previous_response_id=request_state.previous_response_id,
                            api_key=request_state.api_key or api_key,
                            session_id=request_state.session_id,
                            surface="websocket",
                        )
                    except ProxyResponseError as exc:
                        error = _parse_openai_error(exc.payload)
                        error_code = _normalize_error_code(
                            error.code if error else None,
                            error.type if error else None,
                        )
                        error_message = error.message if error and error.message else "Upstream error"
                        error_type = error.type if error and error.type else "server_error"
                        error_param = error.param if error else None
                        await proxy._release_websocket_request_state_reservation(request_state)
                        await proxy._write_websocket_connect_failure(
                            account_id=None,
                            api_key=api_key,
                            request_state=request_state,
                            error_code=error_code or "upstream_error",
                            error_message=error_message,
                        )
                        await proxy._emit_websocket_terminal_error(
                            websocket,
                            client_send_lock=client_send_lock,
                            request_state=request_state,
                            error_code=error_code or "upstream_error",
                            error_message=error_message,
                            error_type=error_type,
                            error_param=error_param,
                            downstream_activity=downstream_activity,
                        )
                        request_state = None
                        text_data = None
                        payload = None
                        continue

                if request_state is not None and await _websocket_full_resend_conflicts_with_visible_pending(
                    request_state,
                    pending_requests,
                    pending_lock=pending_lock,
                    codex_session_affinity=codex_session_affinity,
                ):
                    _facade().logger.warning(
                        "Rejecting websocket full resend while prior response is visible request_id=%s input_items=%s",
                        request_state.request_log_id or request_state.request_id,
                        request_state.input_item_count,
                    )
                    await proxy._release_websocket_request_state_reservation(request_state)
                    await proxy._emit_websocket_terminal_error(
                        websocket,
                        client_send_lock=client_send_lock,
                        request_state=request_state,
                        error_code="stream_incomplete",
                        error_message="Previous response is still streaming; retry after the terminal frame",
                        error_type="server_error",
                        downstream_activity=downstream_activity,
                    )
                    request_state = None
                    text_data = None
                    payload = None
                    continue

                if request_state is not None and not request_state_registered:
                    try:
                        proxy._start_request_state_api_key_reservation_heartbeat(
                            request_state,
                            api_key=request_state.api_key or api_key,
                            surface="websocket",
                        )
                        await proxy._acquire_request_state_response_create_admission(
                            request_state,
                            response_create_gate=response_create_gate,
                        )
                        async with pending_lock:
                            pending_requests.append(request_state)
                        request_state_registered = True
                    except ProxyResponseError as exc:
                        error = _parse_openai_error(exc.payload)
                        error_code = _normalize_error_code(
                            error.code if error else None,
                            error.type if error else None,
                        )
                        error_message = error.message if error and error.message else "Upstream error"
                        error_type = error.type if error and error.type else "server_error"
                        error_param = error.param if error else None
                        await proxy._release_websocket_request_state_reservation(request_state)
                        await proxy._write_websocket_connect_failure(
                            account_id=account.id if account else None,
                            api_key=api_key,
                            request_state=request_state,
                            error_code=error_code or "upstream_error",
                            error_message=error_message,
                        )
                        await proxy._emit_websocket_terminal_error(
                            websocket,
                            client_send_lock=client_send_lock,
                            request_state=request_state,
                            error_code=error_code or "upstream_error",
                            error_message=error_message,
                            error_type=error_type,
                            error_param=error_param,
                            downstream_activity=downstream_activity,
                        )
                        await _release_websocket_response_create_gate(request_state, response_create_gate)
                        continue
                    except asyncio.CancelledError:
                        await proxy._release_websocket_request_state_reservation(request_state)
                        if request_state_registered:
                            async with pending_lock:
                                if request_state in pending_requests:
                                    pending_requests.remove(request_state)
                        await _release_websocket_response_create_gate(request_state, response_create_gate)
                        raise
                    except Exception:
                        await proxy._release_websocket_request_state_reservation(request_state)
                        if request_state_registered:
                            async with pending_lock:
                                if request_state in pending_requests:
                                    pending_requests.remove(request_state)
                        await _release_websocket_response_create_gate(request_state, response_create_gate)
                        raise

                if upstream is None:
                    if text_data is not None and payload is None:
                        async with client_send_lock:
                            await websocket.send_text(
                                _serialize_websocket_error_event(
                                    _wrapped_websocket_error_event(400, openai_invalid_payload_error())
                                )
                            )
                        continue
                    if request_state is None:
                        async with client_send_lock:
                            await websocket.send_text(
                                _serialize_websocket_error_event(
                                    _wrapped_websocket_error_event(
                                        400,
                                        openai_error(
                                            "invalid_request_error",
                                            "WebSocket connection has no active upstream session",
                                            error_type="invalid_request_error",
                                        ),
                                    )
                                )
                            )
                        continue
                    connect_headers = _facade()._headers_with_turn_state(filtered_headers, upstream_turn_state)
                    account, upstream = await proxy._connect_proxy_websocket(
                        connect_headers,
                        sticky_key=request_affinity.key,
                        sticky_kind=request_affinity.kind,
                        reallocate_sticky=request_affinity.reallocate_sticky,
                        sticky_max_age_seconds=request_affinity.max_age_seconds,
                        prefer_earlier_reset=prefer_earlier_reset,
                        prefer_earlier_reset_window=_facade()._prefer_earlier_reset_window(settings),
                        routing_strategy=routing_strategy,
                        model=request_state.model,
                        request_state=request_state,
                        api_key=api_key,
                        client_send_lock=client_send_lock,
                        websocket=websocket,
                    )
                    if upstream is None or account is None:
                        proxy._cancel_request_state_api_key_reservation_heartbeat(request_state)
                        if request_state_registered:
                            async with pending_lock:
                                if request_state in pending_requests:
                                    pending_requests.remove(request_state)
                            await _release_websocket_response_create_gate(request_state, response_create_gate)
                        continue
                    account_lease = request_state.websocket_stream_lease
                    request_state.websocket_stream_lease = None
                    upstream_turn_state = _facade()._upstream_turn_state_from_socket(upstream) or upstream_turn_state
                    upstream_control = _WebSocketUpstreamControl()
                    upstream_reader = asyncio.create_task(
                        proxy._relay_upstream_websocket_messages(
                            websocket,
                            upstream,
                            account=account,
                            account_id_value=account.id,
                            pending_requests=pending_requests,
                            pending_lock=pending_lock,
                            client_send_lock=client_send_lock,
                            api_key=api_key,
                            upstream_control=upstream_control,
                            response_create_gate=response_create_gate,
                            continuity_state=continuity_state,
                            proxy_request_budget_seconds=runtime_settings.proxy_request_budget_seconds,
                            stream_idle_timeout_seconds=runtime_settings.stream_idle_timeout_seconds,
                            downstream_activity=downstream_activity,
                            codex_session_affinity=codex_session_affinity,
                        )
                    )

                try:
                    if (
                        text_data is not None
                        and request_state is not None
                        and payload is not None
                        and account is not None
                        and _is_websocket_response_create(payload)
                        and request_state.account_response_create_lease is None
                    ):
                        request_state.account_response_create_lease = (
                            await proxy._acquire_account_response_create_lease_or_overload(
                                account_id=account.id,
                                request_id=request_state.request_log_id or request_state.request_id,
                                surface="websocket",
                            )
                        )
                        request_state.account_response_create_release = proxy._load_balancer.release_account_lease
                    if text_data is not None:
                        await upstream.send_text(text_data)
                    elif bytes_data is not None:
                        await upstream.send_bytes(bytes_data)
                except ProxyResponseError as exc:
                    error = _parse_openai_error(exc.payload)
                    error_code = _normalize_error_code(error.code if error else None, error.type if error else None)
                    error_message = error.message if error and error.message else "Upstream error"
                    error_type = error.type if error and error.type else "server_error"
                    if request_state is not None:
                        await proxy._release_websocket_request_state_reservation(request_state)
                        if request_state_registered:
                            async with pending_lock:
                                if request_state in pending_requests:
                                    pending_requests.remove(request_state)
                            await _release_websocket_response_create_gate(request_state, response_create_gate)
                        await proxy._emit_websocket_terminal_error(
                            websocket,
                            client_send_lock=client_send_lock,
                            request_state=request_state,
                            error_code=error_code or "upstream_error",
                            error_message=error_message,
                            error_type=error_type,
                            error_param=error.param if error else None,
                            downstream_activity=downstream_activity,
                        )
                    continue
                except Exception:
                    replay_candidate = await _pop_replayable_precreated_websocket_request_state(
                        pending_requests,
                        pending_lock=pending_lock,
                    )
                    if replay_candidate is not None:
                        _facade().logger.info(
                            "Transparent websocket replay after upstream send failure request_id=%s",
                            replay_candidate.request_log_id or replay_candidate.request_id,
                        )
                        replay_state = replay_candidate
                        if upstream_reader is not None:
                            await _facade()._await_cancelled_task(
                                upstream_reader, label="proxy websocket upstream reader"
                            )
                            upstream_reader = None
                            downstream_activity.relaying = False
                        upstream_control = None
                        if upstream is not None:
                            try:
                                await upstream.close()
                            except Exception:
                                _facade().logger.debug(
                                    "Failed to close upstream websocket after replayable send failure",
                                    exc_info=True,
                                )
                        upstream = None
                        await release_current_account_lease()
                        account = None
                        continue
                    await proxy._fail_pending_websocket_requests(
                        account=account,
                        account_id_value=account.id if account else None,
                        pending_requests=pending_requests,
                        pending_lock=pending_lock,
                        error_code="stream_incomplete",
                        error_message="Upstream websocket closed before response.completed",
                        api_key=api_key,
                        websocket=websocket,
                        client_send_lock=client_send_lock,
                        response_create_gate=response_create_gate,
                        downstream_activity=downstream_activity,
                    )
                    if upstream_reader is not None:
                        await _facade()._await_cancelled_task(upstream_reader, label="proxy websocket upstream reader")
                        upstream_reader = None
                        downstream_activity.relaying = False
                    upstream_control = None
                    if upstream is not None:
                        try:
                            await upstream.close()
                        except Exception:
                            _facade().logger.debug(
                                "Failed to close upstream websocket after send failure", exc_info=True
                            )
                    upstream = None
                    await release_current_account_lease()
                    account = None
                    continue
        finally:
            if upstream_reader is not None:
                await _facade()._await_cancelled_task(upstream_reader, label="proxy websocket upstream reader")
            if upstream is not None:
                try:
                    await upstream.close()
                except Exception:
                    _facade().logger.debug("Failed to close upstream websocket", exc_info=True)
            await release_current_account_lease()
            if replay_state is not None:
                await proxy._release_websocket_request_state_reservation(replay_state)
                replay_state.api_key_reservation = None
                await _release_websocket_response_create_gate(replay_state, response_create_gate)
            client_disconnected = downstream_activity.disconnected
            await proxy._fail_pending_websocket_requests(
                account=None if client_disconnected else account,
                account_id_value=account.id if account else None,
                pending_requests=pending_requests,
                pending_lock=pending_lock,
                error_code="client_disconnected" if client_disconnected else "stream_incomplete",
                error_message=(
                    "Downstream websocket disconnected before response.completed"
                    if client_disconnected
                    else "Upstream websocket closed before response.completed"
                ),
                api_key=api_key,
                websocket=None if client_disconnected else websocket,
                client_send_lock=None if client_disconnected else client_send_lock,
                response_create_gate=response_create_gate,
                downstream_activity=downstream_activity,
                status="cancelled" if client_disconnected else "error",
                penalize_account=not client_disconnected,
            )

    async def _process_upstream_websocket_text(
        self,
        text: str,
        *,
        account: Account,
        account_id_value: str,
        pending_requests: deque[_WebSocketRequestState],
        pending_lock: anyio.Lock,
        api_key: ApiKeyData | None,
        upstream_control: _WebSocketUpstreamControl,
        response_create_gate: asyncio.Semaphore,
        continuity_state: "_WebSocketContinuityState | None" = None,
        codex_session_affinity: bool = False,
    ) -> str:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        event_block = f"data: {text}\n\n"
        payload = parse_sse_data_json(event_block)
        if payload is None:
            try:
                raw_payload = json.loads(text)
            except json.JSONDecodeError:
                raw_payload = None
            if isinstance(raw_payload, dict):
                payload = cast(dict[str, JsonValue], raw_payload)
                event_block = format_sse_event(payload)
        event = parse_sse_event(event_block)
        event_type = _event_type_from_payload(event, payload)
        response_id = _websocket_response_id(event, payload)
        error_message = _websocket_event_error_message(event_type, payload)
        is_typeless_error_event = (
            isinstance(payload, dict)
            and not isinstance(payload.get("type"), str)
            and isinstance(payload.get("error"), dict)
        )
        is_previous_response_not_found_event = _facade()._is_previous_response_not_found_error(
            code=_normalize_error_code(
                _websocket_event_error_code(event_type, payload),
                _websocket_event_error_type(event_type, payload),
            ),
            param=_websocket_event_error_param(event_type, payload),
            message=error_message,
        )
        is_missing_tool_output_event = _facade()._is_missing_tool_output_error(
            code=_normalize_error_code(
                _websocket_event_error_code(event_type, payload),
                _websocket_event_error_type(event_type, payload),
            ),
            param=_websocket_event_error_param(event_type, payload),
            message=error_message,
        )
        previous_response_id_hint = _facade()._previous_response_id_from_not_found_message(error_message)
        text, payload, event, event_type, _event_block = rewrite_parallel_tool_call_text(
            text,
            payload,
            event_block=format_sse_event(payload) if payload is not None else f"data: {text}\n\n",
        )

        async with pending_lock:
            request_state = None
            created_request_state = None
            has_other_pending_requests = False
            grouped_previous_response_request_states: list[_WebSocketRequestState] = []
            if event_type == "response.created":
                request_state = _assign_websocket_response_id(pending_requests, response_id)
                created_request_state = request_state
                release_create_gate = request_state is not None
            elif response_id is not None:
                request_state = _find_websocket_request_state_by_response_id(pending_requests, response_id)
                release_create_gate = False
            elif response_id is None:
                request_state = _match_websocket_request_state_for_anonymous_event(
                    pending_requests,
                    prefer_previous_response_not_found=is_previous_response_not_found_event
                    or is_missing_tool_output_event,
                    previous_response_id_hint=previous_response_id_hint,
                    error_message=error_message,
                    allow_unanchored_previous_response_error=is_previous_response_not_found_event,
                )
                release_create_gate = False
            else:
                release_create_gate = False
            if request_state is not None:
                if request_state.latency_first_token_ms is None and is_first_output_event(event_type):
                    request_state.latency_first_token_ms = int((time.monotonic() - request_state.started_at) * 1000)
                actual_service_tier = _facade()._service_tier_from_event_payload(payload)
                if actual_service_tier is not None:
                    request_state.actual_service_tier = actual_service_tier
                    request_state.service_tier = actual_service_tier
                if event_type in {"response.created", "response.completed", "response.incomplete", "response.failed"}:
                    request_state.response_meta = extract_openai_response_metadata(
                        event.response if event else None,
                        raw_payload=payload,
                        current=request_state.response_meta,
                    )
                completed_function_call_id = _facade()._response_output_item_done_function_call_id(payload)
                if (
                    completed_function_call_id is not None
                    and completed_function_call_id not in request_state.pending_function_call_ids
                ):
                    request_state.pending_function_call_ids.append(completed_function_call_id)
                if mark_duplicate_tool_call_downstream_event(
                    payload,
                    seen_tool_call_keys=request_state.seen_tool_call_keys,
                    response_id=tool_call_response_id_from_payload(payload) or request_state.request_id,
                    scope_side_effects_by_response_id=False,
                ):
                    request_state.suppressed_duplicate_tool_call = True
                    upstream_control.suppress_downstream_event = True
                    return text
                if event_type in _facade()._TEXT_DELTA_EVENT_TYPES:
                    request_state.downstream_visible = True
                if event_type == "response.created" and request_state.suppress_next_created_downstream:
                    request_state.suppress_next_created_downstream = False
                    upstream_control.suppress_downstream_event = True
                if payload is not None:
                    payload = _rewrite_websocket_downstream_response_id(payload, request_state)
                    text = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
            if (
                event_type in {"response.completed", "response.failed", "response.incomplete", "error"}
                and pending_requests
            ):
                request_state = _pop_terminal_websocket_request_state(
                    pending_requests,
                    response_id=response_id,
                    fallback_request_state=request_state,
                    prefer_previous_response_not_found=is_previous_response_not_found_event
                    or is_missing_tool_output_event,
                    previous_response_id_hint=previous_response_id_hint,
                    error_message=error_message,
                    allow_unanchored_previous_response_error=is_previous_response_not_found_event,
                    allow_precreated_terminal_fallback=event_type
                    in {
                        "response.failed",
                        "response.incomplete",
                        "error",
                    },
                )
                if request_state is None and (is_previous_response_not_found_event or is_missing_tool_output_event):
                    grouped_previous_response_request_states = _pop_matching_websocket_request_states(
                        pending_requests,
                        _matching_websocket_request_states_for_previous_response_error(
                            pending_requests,
                            previous_response_id_hint=previous_response_id_hint,
                            error_message=error_message,
                            allow_unanchored_previous_response_error=is_previous_response_not_found_event,
                        ),
                    )
                    if not grouped_previous_response_request_states and is_missing_tool_output_event:
                        grouped_previous_response_request_states = _pop_matching_websocket_request_states(
                            pending_requests,
                            _matching_websocket_request_states_for_missing_tool_output_error(
                                pending_requests,
                            ),
                        )
                if (
                    request_state is None
                    and event_type == "error"
                    and is_typeless_error_event
                    and not grouped_previous_response_request_states
                ):
                    grouped_previous_response_request_states = list(pending_requests)
                    pending_requests.clear()
                if (
                    event_type == "response.completed"
                    and request_state is not None
                    and request_state.suppressed_duplicate_tool_call
                ):
                    upstream_control.reconnect_requested = True
                    request_state.error_http_status_override = 502
                    event, payload, event_type, rewritten_text = (
                        _rewrite_websocket_suppressed_duplicate_tool_call_completion_event(
                            request_state=request_state,
                        )
                    )
                    text = rewritten_text
                if (
                    request_state is not None
                    and request_state.previous_response_id is not None
                    and is_missing_tool_output_event
                ):
                    request_state.error_http_status_override = 502
                    event, payload, event_type, text = _rewrite_websocket_continuity_corruption_event(
                        request_state=request_state,
                        upstream_control=upstream_control,
                        reason="missing_tool_output",
                        reconnect_requested=True,
                        original_text=text,
                    )
                has_other_pending_requests = bool(pending_requests)
            else:
                request_state = None

        if event_type == "response.created" and release_create_gate and created_request_state is not None:
            await _release_websocket_response_create_gate(created_request_state, response_create_gate)

        if len(grouped_previous_response_request_states) > 1:
            upstream_control.reconnect_requested = True
            downstream_texts: list[str] = []
            grouped_error_reason = (
                "previous_response_not_found"
                if is_previous_response_not_found_event
                else "missing_tool_output"
                if is_missing_tool_output_event
                else "stream_incomplete"
            )
            for grouped_request_state in grouped_previous_response_request_states:
                (
                    grouped_downstream_text,
                    _grouped_event_block,
                    grouped_event,
                    grouped_payload,
                    grouped_event_type,
                ) = _facade()._build_stream_incomplete_terminal_event_for_request(
                    grouped_request_state,
                    reason=grouped_error_reason,
                )
                downstream_texts.append(grouped_downstream_text)
                await proxy._finalize_websocket_request_state(
                    grouped_request_state,
                    account=account,
                    account_id_value=account_id_value,
                    event=grouped_event,
                    event_type=grouped_event_type,
                    payload=grouped_payload,
                    api_key=api_key,
                    upstream_control=upstream_control,
                    response_create_gate=response_create_gate,
                )
            upstream_control.suppress_downstream_event = True
            upstream_control.downstream_texts = downstream_texts
            return downstream_texts[0]

        if len(grouped_previous_response_request_states) == 1 and request_state is None:
            request_state = grouped_previous_response_request_states[0]

        _record_response_event(request_state, event_type)

        if request_state is None:
            if is_previous_response_not_found_event:
                upstream_control.reconnect_requested = True
                fallback_error_code, fallback_error_message = _websocket_continuity_error_fields(
                    reason="previous_response_not_found",
                    expose_stale_previous_response_classifier=codex_session_affinity,
                )
                downstream_text = json.dumps(
                    cast(
                        dict[str, JsonValue],
                        response_failed_event(
                            fallback_error_code,
                            fallback_error_message,
                            error_type="server_error",
                            response_id=get_request_id(),
                        ),
                    ),
                    ensure_ascii=True,
                    separators=(",", ":"),
                )
                return downstream_text
            if is_missing_tool_output_event:
                upstream_control.suppress_downstream_event = True
            return text

        if event_type not in {"response.completed", "response.failed", "response.incomplete", "error"}:
            await proxy._maybe_touch_request_state_api_key_reservation(
                request_state,
                api_key=request_state.api_key or api_key,
                surface="websocket",
            )

        retry_is_previous_response_not_found = is_previous_response_not_found_event
        retry_error_code = _websocket_precreated_retry_error_code(
            request_state,
            event_type=event_type,
            payload=payload,
            has_other_pending_requests=has_other_pending_requests,
            allow_protocol_only_started=True,
        )
        auth_error_code = _websocket_precreated_auth_error_code(
            request_state,
            event_type=event_type,
            payload=payload,
            has_other_pending_requests=has_other_pending_requests,
        )
        if auth_error_code is not None:
            handled_auth_failure = await proxy._handle_precreated_websocket_auth_failure(
                account=account,
                request_state=request_state,
                upstream_control=upstream_control,
                error_message=_websocket_event_error_message(event_type, payload),
            )
            if handled_auth_failure:
                return text
        event, payload, event_type, downstream_text = _maybe_rewrite_websocket_previous_response_not_found_event(
            request_state=request_state,
            event=event,
            payload=payload,
            event_type=event_type,
            upstream_control=upstream_control,
            original_text=text,
        )
        if retry_error_code is None:
            retry_error_code = _websocket_precreated_retry_error_code(
                request_state,
                event_type=event_type,
                payload=payload,
                has_other_pending_requests=has_other_pending_requests,
                allow_protocol_only_started=True,
            )
        if (
            retry_error_code in _facade()._WEBSOCKET_TRANSPARENT_REPLAY_ERROR_CODES
            and request_state.previous_response_id is not None
            and request_state.preferred_account_id is not None
        ):
            if _websocket_request_can_rotate_account(request_state, continuity_state):
                request_state.excluded_account_ids.add(account.id)
                request_state.preferred_account_id = None
            else:
                await proxy._handle_stream_error(
                    account,
                    {"message": _websocket_event_error_message(event_type, payload) or "Upstream error"},
                    retry_error_code,
                )
                event, payload, event_type, downstream_text = (
                    _rewrite_websocket_previous_response_owner_unavailable_event(
                        request_state=request_state,
                    )
                )
                retry_error_code = None
        if retry_error_code is not None:
            if retry_is_previous_response_not_found:
                if not (
                    request_state.fresh_upstream_request_is_retry_safe and request_state.fresh_upstream_request_text
                ):
                    retry_error_code = None
                else:
                    upstream_control.reconnect_requested = True
                    request_state.request_text = request_state.fresh_upstream_request_text
                    request_state.previous_response_id = None
                    request_state.proxy_injected_previous_response_id = False
                    request_state.fresh_upstream_request_is_retry_safe = False
                    request_state.replay_count += 1
                    request_state.awaiting_response_created = True
                    request_state.response_id = None
                    _clear_websocket_request_error_overrides(request_state)
                    upstream_control.suppress_downstream_event = True
                    upstream_control.replay_request_state = request_state
            else:
                upstream_control.reconnect_requested = True
                _prepare_websocket_request_state_for_visible_output_replay(request_state)
                upstream_control.suppress_downstream_event = True
                upstream_control.replay_request_state = request_state
                request_state.excluded_account_ids.add(account.id)
                request_state.preferred_account_id = None
                await proxy._handle_stream_error(
                    account,
                    {"message": _websocket_event_error_message(event_type, payload) or "Upstream error"},
                    retry_error_code,
                )
            if retry_error_code is not None:
                return downstream_text

        if event_type == "response.completed" and continuity_state is not None:
            _record_websocket_continuity_completion(
                continuity_state,
                request_state=request_state,
                response_id=response_id,
            )

        if request_state is not None and event_type in {"response.failed", "error"}:
            if event_type == "error":
                error = event.error if event else None
            else:
                error = event.response.error if event and event.response else None
            terminal_error_code = _normalize_error_code(
                error.code if error else None,
                error.type if error else None,
            )
            terminal_error_message = error.message if error else None
            if _facade()._is_security_work_authorization_required_error(terminal_error_code, terminal_error_message):
                can_retry_security_work = (
                    not account.security_work_authorized
                    and not has_other_pending_requests
                    and request_state.response_id is None
                    and request_state.replay_count < 1
                    and bool(request_state.request_text)
                    and request_state.preferred_account_id != account.id
                    and (
                        request_state.previous_response_id is None
                        or (
                            request_state.fresh_upstream_request_text is not None
                            and request_state.fresh_upstream_request_is_retry_safe
                        )
                    )
                )
                if can_retry_security_work:
                    retry_text = request_state.request_text
                    if request_state.previous_response_id is not None:
                        retry_text = request_state.fresh_upstream_request_text
                    if retry_text:
                        request_state.replay_count += 1
                        request_state.response_id = None
                        request_state.awaiting_response_created = True
                        request_state.require_security_work_authorized = True
                        request_state.error_code_override = _facade()._SECURITY_WORK_AUTHORIZATION_REQUIRED_CODE
                        request_state.error_message_override = terminal_error_message
                        request_state.error_type_override = error.type if error else None
                        request_state.error_param_override = error.param if error else None
                        if retry_text != request_state.request_text:
                            request_state.previous_response_id = None
                            request_state.proxy_injected_previous_response_id = False
                            request_state.request_text = retry_text
                        upstream_control.reconnect_requested = True
                        upstream_control.suppress_downstream_event = True
                        await _release_websocket_response_create_gate(request_state, response_create_gate)
                        upstream_control.downstream_texts = [
                            json.dumps(
                                _facade()._security_work_advisory_event(
                                    code=_facade()._SECURITY_WORK_AUTHORIZATION_REQUIRED_CODE,
                                    message=_facade()._SECURITY_WORK_RETRY_MESSAGE,
                                    request_id=request_state.request_log_id or request_state.request_id,
                                    action="retry_security_work_authorized",
                                    account_id=account.id,
                                ),
                                ensure_ascii=True,
                                separators=(",", ":"),
                            )
                        ]
                        upstream_control.replay_request_state = request_state
                        return downstream_text

        await proxy._finalize_websocket_request_state(
            request_state,
            account=account,
            account_id_value=account_id_value,
            event=event,
            event_type=event_type,
            payload=payload,
            api_key=api_key,
            upstream_control=upstream_control,
            response_create_gate=response_create_gate,
        )
        return retryable_overload_event(downstream_text)
