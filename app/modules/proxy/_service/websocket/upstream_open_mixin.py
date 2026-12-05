from __future__ import annotations

import asyncio
import json
import time
from typing import cast

import aiohttp
import anyio
from fastapi import WebSocket

from app.core.auth.refresh import (
    RefreshError,
)
from app.core.balancer import (
    failover_decision,
)
from app.core.balancer.types import ClassifiedFailure
from app.core.clients.proxy import (
    ProxyResponseError,
)
from app.core.clients.proxy_websocket import (
    UpstreamResponsesWebSocket,
)
from app.core.errors import (
    openai_error,
)
from app.core.upstream_proxy import UpstreamProxyRouteError
from app.db.models import (
    Account,
)
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy._service.support import (
    _record_websocket_route_metadata,
    _WebSocketRequestState,
)
from app.modules.proxy._service.websocket.facade import _facade, _raise_proxy_budget_exhausted
from app.modules.proxy._service.websocket.protocol import _WebSocketServiceProtocol
from app.modules.proxy.helpers import (
    _header_account_id,
    _normalize_error_code,
    _parse_openai_error,
    _upstream_error_from_openai,
)


class _WebSocketUpstreamOpenMixin:
    async def _emit_websocket_security_work_missing_pool(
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
        async with client_send_lock:
            await websocket.send_text(
                json.dumps(
                    _facade()._security_work_advisory_event(
                        code=_facade()._NO_SECURITY_WORK_AUTHORIZED_ACCOUNTS_CODE,
                        message=_facade()._SECURITY_WORK_NO_AUTHORIZED_ACCOUNTS_MESSAGE,
                        request_id=request_state.request_log_id or request_state.request_id,
                        action="forward_original_security_work_error",
                    ),
                    ensure_ascii=True,
                    separators=(",", ":"),
                )
            )
        await proxy._emit_websocket_connect_failure(
            websocket,
            client_send_lock=client_send_lock,
            account_id=account_id,
            api_key=api_key,
            request_state=request_state,
            status_code=400,
            payload=openai_error(
                request_state.error_code_override or _facade()._SECURITY_WORK_AUTHORIZATION_REQUIRED_CODE,
                request_state.error_message_override or "Security work authorization is required",
                error_type=request_state.error_type_override or "invalid_request_error",
            ),
            error_code=request_state.error_code_override or _facade()._SECURITY_WORK_AUTHORIZATION_REQUIRED_CODE,
            error_message=request_state.error_message_override or "Security work authorization is required",
        )

    async def _try_open_websocket_connect_attempt(
        self,
        account: Account,
        headers: dict[str, str],
        *,
        deadline: float,
        api_key: ApiKeyData | None,
        request_state: _WebSocketRequestState,
        client_send_lock: anyio.Lock,
        websocket: WebSocket,
        force_refresh: bool = False,
    ) -> tuple[Account, UpstreamResponsesWebSocket] | None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        try:
            remaining_budget = _facade()._remaining_budget_seconds(deadline)
            if remaining_budget <= 0:
                await proxy._emit_websocket_connect_timeout(
                    websocket=websocket,
                    client_send_lock=client_send_lock,
                    account_id=account.id,
                    api_key=api_key,
                    request_state=request_state,
                )
                return None
            account = await proxy._ensure_fresh_with_budget(
                account,
                force=force_refresh,
                timeout_seconds=remaining_budget,
            )
            if force_refresh and request_state.force_refresh_account_id == account.id:
                request_state.force_refresh_account_id = None

            remaining_budget = _facade()._remaining_budget_seconds(deadline)
            if remaining_budget <= 0:
                await proxy._emit_websocket_connect_timeout(
                    websocket=websocket,
                    client_send_lock=client_send_lock,
                    account_id=account.id,
                    api_key=api_key,
                    request_state=request_state,
                )
                return None
            upstream = await _facade()._call_with_supported_optional_kwargs(
                proxy._open_upstream_websocket_with_budget,
                account,
                headers,
                optional_kwargs={"request_state": request_state},
                timeout_seconds=remaining_budget,
            )
            return account, upstream
        except ProxyResponseError as exc:
            if _facade()._is_proxy_budget_exhausted_error(exc):
                await proxy._emit_websocket_connect_timeout(
                    websocket=websocket,
                    client_send_lock=client_send_lock,
                    account_id=account.id,
                    api_key=api_key,
                    request_state=request_state,
                )
                return None
            if exc.status_code != 401 or force_refresh:
                raise
            return await proxy._retry_websocket_connect_after_401(
                account,
                headers,
                deadline=deadline,
                api_key=api_key,
                request_state=request_state,
                client_send_lock=client_send_lock,
                websocket=websocket,
            )
        except RefreshError as exc:
            if exc.is_permanent:
                await proxy._load_balancer.mark_permanent_failure(account, exc.code)
            await proxy._emit_websocket_connect_failure(
                websocket,
                client_send_lock=client_send_lock,
                account_id=account.id,
                api_key=api_key,
                request_state=request_state,
                status_code=401,
                payload=openai_error(
                    "invalid_api_key",
                    exc.message,
                    error_type="authentication_error",
                ),
                error_code="invalid_api_key",
                error_message=exc.message,
            )
            return None
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            message = str(exc) or "Request to upstream timed out"
            raise ProxyResponseError(
                502,
                openai_error(
                    "upstream_unavailable",
                    message,
                    error_type="server_error",
                ),
            ) from exc

    async def _retry_websocket_connect_after_401(
        self,
        account: Account,
        headers: dict[str, str],
        *,
        deadline: float,
        api_key: ApiKeyData | None,
        request_state: _WebSocketRequestState,
        client_send_lock: anyio.Lock,
        websocket: WebSocket,
    ) -> tuple[Account, UpstreamResponsesWebSocket] | None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        try:
            remaining_budget = _facade()._remaining_budget_seconds(deadline)
            if remaining_budget <= 0:
                await proxy._emit_websocket_connect_timeout(
                    websocket=websocket,
                    client_send_lock=client_send_lock,
                    account_id=account.id,
                    api_key=api_key,
                    request_state=request_state,
                )
                return None
            account = await proxy._ensure_fresh_with_budget(
                account,
                force=True,
                timeout_seconds=remaining_budget,
            )
        except RefreshError as refresh_exc:
            if refresh_exc.is_permanent:
                await proxy._load_balancer.mark_permanent_failure(account, refresh_exc.code)
            await proxy._emit_websocket_connect_failure(
                websocket,
                client_send_lock=client_send_lock,
                account_id=account.id,
                api_key=api_key,
                request_state=request_state,
                status_code=401,
                payload=openai_error(
                    "invalid_api_key",
                    refresh_exc.message,
                    error_type="authentication_error",
                ),
                error_code="invalid_api_key",
                error_message=refresh_exc.message,
            )
            return None
        except (aiohttp.ClientError, asyncio.TimeoutError) as refresh_transport_exc:
            message = str(refresh_transport_exc) or "Request to upstream timed out"
            raise ProxyResponseError(
                502,
                openai_error(
                    "upstream_unavailable",
                    message,
                    error_type="server_error",
                ),
            ) from refresh_transport_exc

        try:
            remaining_budget = _facade()._remaining_budget_seconds(deadline)
            if remaining_budget <= 0:
                await proxy._emit_websocket_connect_timeout(
                    websocket=websocket,
                    client_send_lock=client_send_lock,
                    account_id=account.id,
                    api_key=api_key,
                    request_state=request_state,
                )
                return None
            return account, await proxy._open_upstream_websocket_with_budget(
                account,
                headers,
                timeout_seconds=remaining_budget,
                request_state=request_state,
            )
        except ProxyResponseError as exc:
            if _facade()._is_proxy_budget_exhausted_error(exc):
                await proxy._emit_websocket_connect_timeout(
                    websocket=websocket,
                    client_send_lock=client_send_lock,
                    account_id=account.id,
                    api_key=api_key,
                    request_state=request_state,
                )
                return None
            raise

    async def _decide_websocket_failover_action(
        self,
        *,
        account: Account,
        exc: ProxyResponseError,
        request_state: _WebSocketRequestState,
        attempt: int,
        max_attempts: int,
        deterministic_failover_enabled: bool,
    ) -> str:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        classified = await proxy._handle_websocket_connect_error(account, exc)
        failure_class = classified["failure_class"] if isinstance(classified, dict) else "non_retryable"
        candidates_remaining = max_attempts - attempt
        if exc.status_code == 401 and candidates_remaining > 0:
            action = "failover_next"
        elif deterministic_failover_enabled:
            action = failover_decision(
                failure_class=failure_class,
                downstream_visible=False,
                candidates_remaining=candidates_remaining,
            )
        else:
            action = "surface"
        _facade().logger.info(
            "Failover decision request_id=%s transport=websocket account_id=%s attempt=%d failure_class=%s action=%s",
            request_state.request_log_id or request_state.request_id,
            account.id,
            attempt,
            failure_class,
            action,
        )
        return action

    async def _emit_websocket_connect_timeout(
        self,
        *,
        websocket: WebSocket,
        client_send_lock: anyio.Lock,
        account_id: str | None,
        api_key: ApiKeyData | None,
        request_state: _WebSocketRequestState,
    ) -> None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        await proxy._emit_websocket_proxy_request_timeout(
            websocket,
            client_send_lock=client_send_lock,
            account_id=account_id,
            api_key=api_key,
            request_state=request_state,
        )

    async def _open_upstream_websocket_with_budget(
        self,
        account: Account,
        headers: dict[str, str],
        *,
        timeout_seconds: float,
        request_state: "_WebSocketRequestState | None" = None,
    ) -> UpstreamResponsesWebSocket:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        started_at = time.monotonic()
        try:
            with anyio.fail_after(timeout_seconds):
                return await proxy._open_upstream_websocket(account, headers, request_state=request_state)
        except TimeoutError:
            if time.monotonic() - started_at < timeout_seconds:
                raise
            _raise_proxy_budget_exhausted()

    async def _open_upstream_websocket(
        self,
        account: Account,
        headers: dict[str, str],
        *,
        request_state: "_WebSocketRequestState | None" = None,
    ) -> UpstreamResponsesWebSocket:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        access_token = proxy._encryptor.decrypt(account.access_token_encrypted)
        account_id = _header_account_id(account.chatgpt_account_id)
        connect_lease = await proxy._get_work_admission().acquire_websocket_connect()
        try:
            try:
                route = await proxy._resolve_upstream_route_for_account(account, operation="responses_websocket")
            except UpstreamProxyRouteError as exc:
                if request_state is not None:
                    request_state.upstream_proxy_fail_closed_reason = exc.reason
                raise ProxyResponseError(
                    502,
                    openai_error(
                        "upstream_proxy_unavailable",
                        "Unable to resolve upstream proxy route for websocket request",
                        error_type="server_error",
                    ),
                ) from exc
            upstream = await _facade()._call_with_supported_optional_kwargs(
                _facade().connect_responses_websocket,
                headers,
                access_token,
                account_id,
                optional_kwargs={
                    "route": route,
                    "allow_direct_egress": route is None,
                },
            )
            if request_state is not None:
                _record_websocket_route_metadata(request_state, upstream=upstream, route=route)
            return upstream
        finally:
            connect_lease.release()

    async def _handle_websocket_connect_error(self, account: Account, exc: ProxyResponseError) -> ClassifiedFailure:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        error = _parse_openai_error(exc.payload)
        error_code = _normalize_error_code(error.code if error else None, error.type if error else None)
        return await proxy._handle_stream_error(
            account,
            _upstream_error_from_openai(error),
            error_code,
            http_status=exc.status_code,
        )
