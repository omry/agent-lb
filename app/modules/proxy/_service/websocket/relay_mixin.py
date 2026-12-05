from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import cast

import anyio
from fastapi import WebSocket

from app.core.clients.proxy_websocket import (
    UpstreamResponsesWebSocket,
)
from app.db.models import (
    Account,
)
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy._service.support import (
    _DownstreamWebSocketActivity,
    _WebSocketContinuityState,
    _WebSocketRequestState,
    _WebSocketUpstreamControl,
)
from app.modules.proxy._service.websocket.facade import _facade
from app.modules.proxy._service.websocket.helpers import (
    _pop_replayable_precreated_websocket_request_state,
    _upstream_websocket_disconnect_message,
)
from app.modules.proxy._service.websocket.protocol import _WebSocketServiceProtocol


class _WebSocketRelayMixin:
    async def _relay_upstream_websocket_messages(
        self,
        websocket: WebSocket,
        upstream: UpstreamResponsesWebSocket,
        *,
        account: Account,
        account_id_value: str,
        pending_requests: deque[_WebSocketRequestState],
        pending_lock: anyio.Lock,
        client_send_lock: anyio.Lock,
        api_key: ApiKeyData | None,
        upstream_control: _WebSocketUpstreamControl,
        response_create_gate: asyncio.Semaphore,
        proxy_request_budget_seconds: float,
        stream_idle_timeout_seconds: float,
        downstream_activity: _DownstreamWebSocketActivity,
        codex_session_affinity: bool = True,
        continuity_state: "_WebSocketContinuityState | None" = None,
    ) -> None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        try:
            while True:
                receive_timeout = await proxy._next_websocket_receive_timeout(
                    pending_requests,
                    pending_lock=pending_lock,
                    proxy_request_budget_seconds=proxy_request_budget_seconds,
                    stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                )
                receive_deadline = (
                    None if receive_timeout is None else time.monotonic() + receive_timeout.timeout_seconds
                )
                try:
                    while True:
                        wait_timeout = None if receive_deadline is None else receive_deadline - time.monotonic()
                        if wait_timeout is not None and wait_timeout <= 0:
                            raise asyncio.TimeoutError()
                        keepalive_interval = getattr(_facade().get_settings(), "sse_keepalive_interval_seconds", 10.0)
                        if keepalive_interval > 0:
                            wait_timeout = (
                                keepalive_interval if wait_timeout is None else min(wait_timeout, keepalive_interval)
                            )
                        message = await asyncio.wait_for(
                            upstream.receive(),
                            timeout=wait_timeout,
                        )
                        break
                except asyncio.TimeoutError:
                    if receive_deadline is None or time.monotonic() < receive_deadline:
                        try:
                            await proxy._emit_pending_websocket_keepalive(
                                websocket,
                                pending_requests=pending_requests,
                                pending_lock=pending_lock,
                                client_send_lock=client_send_lock,
                                downstream_activity=downstream_activity,
                                codex_session_affinity=codex_session_affinity,
                            )
                        except Exception:
                            downstream_activity.mark_disconnected()
                            _facade().logger.debug("Downstream websocket disconnected during keepalive", exc_info=True)
                            await proxy._fail_pending_websocket_requests(
                                account=None,
                                account_id_value=account_id_value,
                                pending_requests=pending_requests,
                                pending_lock=pending_lock,
                                error_code="client_disconnected",
                                error_message="Downstream websocket disconnected before response.completed",
                                api_key=api_key,
                                response_create_gate=response_create_gate,
                                status="cancelled",
                                penalize_account=False,
                            )
                            try:
                                await upstream.close()
                            except Exception:
                                _facade().logger.debug(
                                    "Failed to close upstream websocket after downstream keepalive failure",
                                    exc_info=True,
                                )
                            break
                        continue
                    if receive_timeout is None:
                        raise
                    if receive_timeout.fail_all_pending:
                        await proxy._fail_pending_websocket_requests(
                            account=account,
                            account_id_value=account_id_value,
                            pending_requests=pending_requests,
                            pending_lock=pending_lock,
                            error_code=receive_timeout.error_code,
                            error_message=receive_timeout.error_message,
                            api_key=api_key,
                            websocket=websocket,
                            client_send_lock=client_send_lock,
                            response_create_gate=response_create_gate,
                        )
                        upstream_control.reconnect_requested = True
                        try:
                            await upstream.close()
                        except Exception:
                            _facade().logger.debug("Failed to close upstream websocket after timeout", exc_info=True)
                        break
                    await proxy._fail_expired_pending_websocket_requests(
                        account_id_value=account_id_value,
                        pending_requests=pending_requests,
                        pending_lock=pending_lock,
                        request_budget_seconds=proxy_request_budget_seconds,
                        error_code=receive_timeout.error_code,
                        error_message=receive_timeout.error_message,
                        api_key=api_key,
                        websocket=websocket,
                        client_send_lock=client_send_lock,
                        response_create_gate=response_create_gate,
                    )
                    continue
                if message.kind == "text" and message.text is not None:
                    downstream_activity.mark()
                    downstream_activity.relaying = True
                    downstream_text = await proxy._process_upstream_websocket_text(
                        message.text,
                        account=account,
                        account_id_value=account_id_value,
                        pending_requests=pending_requests,
                        pending_lock=pending_lock,
                        api_key=api_key,
                        upstream_control=upstream_control,
                        response_create_gate=response_create_gate,
                        continuity_state=continuity_state,
                        codex_session_affinity=codex_session_affinity,
                    )
                    suppress_downstream_event = upstream_control.suppress_downstream_event
                    downstream_texts = upstream_control.downstream_texts
                    upstream_control.suppress_downstream_event = False
                    upstream_control.downstream_texts = None
                    if downstream_texts is not None:
                        for emitted_text in downstream_texts:
                            try:
                                await proxy._send_downstream_websocket_text(
                                    websocket,
                                    client_send_lock=client_send_lock,
                                    text=emitted_text,
                                    downstream_activity=downstream_activity,
                                )
                            except Exception:
                                downstream_activity.mark_disconnected()
                                _facade().logger.debug(
                                    "Downstream websocket disconnected during upstream relay", exc_info=True
                                )
                                await proxy._fail_pending_websocket_requests(
                                    account=None,
                                    account_id_value=account_id_value,
                                    pending_requests=pending_requests,
                                    pending_lock=pending_lock,
                                    error_code="client_disconnected",
                                    error_message="Downstream websocket disconnected before response.completed",
                                    api_key=api_key,
                                    response_create_gate=response_create_gate,
                                    status="cancelled",
                                    penalize_account=False,
                                )
                                try:
                                    await upstream.close()
                                except Exception:
                                    _facade().logger.debug(
                                        "Failed to close upstream websocket after downstream disconnect",
                                        exc_info=True,
                                    )
                                break
                        if downstream_activity.disconnected:
                            break
                    elif not suppress_downstream_event:
                        try:
                            await proxy._send_downstream_websocket_text(
                                websocket,
                                client_send_lock=client_send_lock,
                                text=downstream_text,
                                downstream_activity=downstream_activity,
                            )
                        except Exception:
                            downstream_activity.mark_disconnected()
                            _facade().logger.debug(
                                "Downstream websocket disconnected during upstream relay", exc_info=True
                            )
                            await proxy._fail_pending_websocket_requests(
                                account=None,
                                account_id_value=account_id_value,
                                pending_requests=pending_requests,
                                pending_lock=pending_lock,
                                error_code="client_disconnected",
                                error_message="Downstream websocket disconnected before response.completed",
                                api_key=api_key,
                                response_create_gate=response_create_gate,
                                status="cancelled",
                                penalize_account=False,
                            )
                            try:
                                await upstream.close()
                            except Exception:
                                _facade().logger.debug(
                                    "Failed to close upstream websocket after downstream disconnect",
                                    exc_info=True,
                                )
                            break
                    downstream_activity.relaying = upstream_control.replay_request_state is not None
                    if upstream_control.reconnect_requested:
                        should_reconnect = upstream_control.replay_request_state is not None
                        if not should_reconnect:
                            async with pending_lock:
                                should_reconnect = not pending_requests
                        if should_reconnect:
                            try:
                                await upstream.close()
                            except Exception:
                                _facade().logger.debug(
                                    "Failed to close upstream websocket for reconnect", exc_info=True
                                )
                            break
                    continue
                if message.kind == "binary" and message.data is not None:
                    downstream_activity.mark()
                    try:
                        await proxy._send_downstream_websocket_bytes(
                            websocket,
                            client_send_lock=client_send_lock,
                            data=message.data,
                            downstream_activity=downstream_activity,
                        )
                    except Exception:
                        downstream_activity.mark_disconnected()
                        _facade().logger.debug(
                            "Downstream websocket disconnected during upstream binary relay", exc_info=True
                        )
                        await proxy._fail_pending_websocket_requests(
                            account=None,
                            account_id_value=account_id_value,
                            pending_requests=pending_requests,
                            pending_lock=pending_lock,
                            error_code="client_disconnected",
                            error_message="Downstream websocket disconnected before response.completed",
                            api_key=api_key,
                            response_create_gate=response_create_gate,
                            status="cancelled",
                            penalize_account=False,
                        )
                        try:
                            await upstream.close()
                        except Exception:
                            _facade().logger.debug(
                                "Failed to close upstream websocket after downstream disconnect",
                                exc_info=True,
                            )
                        break
                    continue
                replay_state = await _pop_replayable_precreated_websocket_request_state(
                    pending_requests,
                    pending_lock=pending_lock,
                )
                if replay_state is not None:
                    upstream_control.reconnect_requested = True
                    upstream_control.replay_request_state = replay_state
                    _facade().logger.info(
                        "Transparent websocket replay after upstream close request_id=%s close_code=%s",
                        replay_state.request_log_id or replay_state.request_id,
                        message.close_code,
                    )
                    try:
                        await upstream.close()
                    except Exception:
                        _facade().logger.debug("Failed to close upstream websocket for replay", exc_info=True)
                    break
                await proxy._fail_pending_websocket_requests(
                    account=account,
                    account_id_value=account_id_value,
                    pending_requests=pending_requests,
                    pending_lock=pending_lock,
                    error_code="stream_incomplete",
                    error_message=_upstream_websocket_disconnect_message(message),
                    api_key=api_key,
                    websocket=websocket,
                    client_send_lock=client_send_lock,
                    response_create_gate=response_create_gate,
                    downstream_activity=downstream_activity,
                )
                break
        except asyncio.CancelledError:
            raise
        except Exception:
            _facade().logger.warning(
                "Upstream websocket reader crashed account_id=%s",
                account_id_value,
                exc_info=True,
            )
            await proxy._fail_pending_websocket_requests(
                account=account,
                account_id_value=account_id_value,
                pending_requests=pending_requests,
                pending_lock=pending_lock,
                error_code="stream_incomplete",
                error_message="Upstream websocket reader crashed before response.completed",
                api_key=api_key,
                websocket=websocket,
                client_send_lock=client_send_lock,
                response_create_gate=response_create_gate,
                downstream_activity=downstream_activity,
            )
        finally:
            async with pending_lock:
                has_pending_requests = bool(pending_requests)
            if not upstream_control.reconnect_requested and has_pending_requests:
                try:
                    await websocket.close()
                except Exception:
                    _facade().logger.debug("Failed to close downstream websocket", exc_info=True)
