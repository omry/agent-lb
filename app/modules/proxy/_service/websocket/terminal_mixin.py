from __future__ import annotations

import asyncio
import json
from collections import deque
from typing import cast

import anyio
from fastapi import WebSocket

from app.core.errors import (
    response_failed_event,
)
from app.core.utils.sse import format_sse_event
from app.db.models import (
    Account,
)
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy._service.support import (
    _DownstreamWebSocketActivity,
    _WebSocketRequestState,
)
from app.modules.proxy._service.websocket.facade import _facade
from app.modules.proxy._service.websocket.helpers import (
    _release_websocket_response_create_gate,
    _sanitize_websocket_terminal_error_fields,
    _websocket_downstream_response_id,
)
from app.modules.proxy._service.websocket.protocol import _WebSocketServiceProtocol


class _WebSocketTerminalMixin:
    async def _fail_pending_websocket_requests(
        self,
        *,
        account: Account | None = None,
        account_id_value: str | None,
        pending_requests: deque[_WebSocketRequestState],
        pending_lock: anyio.Lock,
        error_code: str,
        error_message: str,
        api_key: ApiKeyData | None,
        websocket: WebSocket | None = None,
        client_send_lock: anyio.Lock | None = None,
        response_create_gate: asyncio.Semaphore | None = None,
        downstream_activity: _DownstreamWebSocketActivity | None = None,
        status: str = "error",
        penalize_account: bool = True,
    ) -> None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        async with pending_lock:
            remaining = list(pending_requests)
            pending_requests.clear()

        penalty_code: str | None = None
        penalty_message: str | None = None
        if penalize_account:
            for request_state in remaining:
                request_error_code = request_state.error_code_override or error_code
                if request_error_code in _facade()._TRANSIENT_RETRY_CODES or _facade()._should_penalize_stream_error(
                    request_error_code
                ):
                    penalty_code = request_error_code
                    penalty_message = request_state.error_message_override or error_message
                    break

        if (
            remaining
            and penalize_account
            and account is not None
            and isinstance(account, Account)
            and penalty_code is not None
        ):
            try:
                await proxy._handle_stream_error(account, {"message": penalty_message or error_message}, penalty_code)
            except Exception:
                _facade().logger.warning(
                    "Failed to record websocket pending-request health penalty account_id=%s error_code=%s",
                    account_id_value,
                    penalty_code,
                    exc_info=True,
                )

        last_index = len(remaining) - 1
        for index, request_state in enumerate(remaining):
            proxy._cancel_request_state_api_key_reservation_heartbeat(request_state)
            request_error_code = request_state.error_code_override or error_code
            request_error_message = request_state.error_message_override or error_message
            request_error_type = request_state.error_type_override or "server_error"
            request_error_param = request_state.error_param_override
            (
                request_error_code,
                request_error_message,
                request_error_type,
                request_error_param,
            ) = _sanitize_websocket_terminal_error_fields(
                request_state=request_state,
                error_code=request_error_code,
                error_message=request_error_message,
                error_type=request_error_type,
                error_param=request_error_param,
            )
            if index == last_index:
                _facade()._maybe_dump_oversized_response_create_request(
                    request_state,
                    account_id_value=account_id_value,
                    error_code=request_error_code,
                    error_message=request_error_message,
                )
            if response_create_gate is not None:
                await _release_websocket_response_create_gate(request_state, response_create_gate)
            if request_state.event_queue is not None:
                await request_state.event_queue.put(
                    format_sse_event(
                        response_failed_event(
                            request_error_code,
                            request_error_message,
                            error_type=request_error_type,
                            response_id=_websocket_downstream_response_id(request_state),
                            error_param=request_error_param,
                        )
                    )
                )
                await request_state.event_queue.put(None)
            if websocket is not None and client_send_lock is not None:
                await proxy._emit_websocket_terminal_error(
                    websocket,
                    client_send_lock=client_send_lock,
                    request_state=request_state,
                    error_code=request_error_code,
                    error_message=request_error_message,
                    error_type=request_error_type,
                    error_param=request_error_param,
                    downstream_activity=downstream_activity,
                )
            await proxy._release_websocket_request_state_reservation(request_state)
            if account_id_value is None:
                continue
            await proxy._write_websocket_connect_failure(
                request_state=request_state,
                account_id=account_id_value,
                api_key=request_state.api_key if request_state.bridge_observation is not None else api_key,
                error_code=request_error_code,
                error_message=request_error_message,
                status=status,
                terminal=True,
            )

    async def _emit_websocket_terminal_error(
        self,
        websocket: WebSocket,
        *,
        client_send_lock: anyio.Lock,
        request_state: _WebSocketRequestState,
        error_code: str,
        error_message: str,
        error_type: str = "server_error",
        error_param: str | None = None,
        downstream_activity: _DownstreamWebSocketActivity | None = None,
    ) -> None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        error_code, error_message, error_type, error_param = _sanitize_websocket_terminal_error_fields(
            request_state=request_state,
            error_code=error_code,
            error_message=error_message,
            error_type=error_type,
            error_param=error_param,
        )
        event = response_failed_event(
            error_code,
            error_message,
            error_type=error_type,
            response_id=_websocket_downstream_response_id(request_state),
            error_param=error_param,
        )
        response_create_gate = request_state.response_create_gate
        if response_create_gate is not None:
            await _release_websocket_response_create_gate(request_state, response_create_gate)
        try:
            await proxy._send_downstream_websocket_text(
                websocket,
                client_send_lock=client_send_lock,
                text=json.dumps(event, ensure_ascii=True, separators=(",", ":")),
                downstream_activity=downstream_activity,
            )
        except Exception:
            _facade().logger.debug("Failed to emit websocket terminal error", exc_info=True)

    async def _send_downstream_websocket_text(
        self,
        websocket: WebSocket,
        *,
        client_send_lock: anyio.Lock,
        text: str,
        downstream_activity: _DownstreamWebSocketActivity | None = None,
    ) -> None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        if downstream_activity is not None:
            downstream_activity.mark()
        async with client_send_lock:
            if downstream_activity is not None:
                downstream_activity.mark()
            await websocket.send_text(text)
            if downstream_activity is not None:
                downstream_activity.mark()

    async def _send_downstream_websocket_bytes(
        self,
        websocket: WebSocket,
        *,
        client_send_lock: anyio.Lock,
        data: bytes,
        downstream_activity: _DownstreamWebSocketActivity | None = None,
    ) -> None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        if downstream_activity is not None:
            downstream_activity.mark()
        async with client_send_lock:
            if downstream_activity is not None:
                downstream_activity.mark()
            await websocket.send_bytes(data)
            if downstream_activity is not None:
                downstream_activity.mark()
