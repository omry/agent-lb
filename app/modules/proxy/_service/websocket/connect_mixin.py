from __future__ import annotations

from typing import cast

import anyio
from fastapi import WebSocket

from app.core.balancer import (
    ResetPreferenceWindow,
    RoutingStrategy,
)
from app.core.clients.proxy import (
    ProxyResponseError,
)
from app.core.clients.proxy_websocket import (
    UpstreamResponsesWebSocket,
)
from app.core.errors import (
    openai_error,
)
from app.db.models import (
    Account,
    StickySessionKind,
)
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy._service.observability import (
    _record_continuity_fail_closed,
)
from app.modules.proxy._service.support import (
    _request_log_useragent_fields,
    _WebSocketConnectFailureEmitted,
    _WebSocketRequestState,
)
from app.modules.proxy._service.websocket.facade import _facade
from app.modules.proxy._service.websocket.helpers import (
    _websocket_connect_deadline,
)
from app.modules.proxy._service.websocket.protocol import _WebSocketServiceProtocol
from app.modules.proxy.helpers import (
    _normalize_error_code,
    _parse_openai_error,
)
from app.modules.proxy.pool_exhaustion import websocket_selection_failure


class _WebSocketConnectMixin:
    async def _connect_proxy_websocket(
        self,
        headers: dict[str, str],
        *,
        sticky_key: str | None,
        sticky_kind: StickySessionKind | None,
        prefer_earlier_reset: bool,
        routing_strategy: RoutingStrategy,
        prefer_earlier_reset_window: ResetPreferenceWindow = "secondary",
        model: str | None,
        request_state: _WebSocketRequestState,
        api_key: ApiKeyData | None,
        client_send_lock: anyio.Lock,
        websocket: WebSocket,
        reallocate_sticky: bool = False,
        sticky_max_age_seconds: int | None = None,
    ) -> tuple[Account | None, UpstreamResponsesWebSocket | None]:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        if request_state.useragent is None and request_state.useragent_group is None:
            request_state.useragent, request_state.useragent_group = _request_log_useragent_fields(headers)
        deadline = _websocket_connect_deadline(request_state, _facade().get_settings().proxy_request_budget_seconds)
        base_settings = _facade().get_settings()
        max_attempts = _facade()._WEBSOCKET_MAX_ACCOUNT_ATTEMPTS
        excluded_account_ids: set[str] = set(request_state.excluded_account_ids)
        last_failover_exc: ProxyResponseError | None = None
        last_failover_account: Account | None = None
        for attempt in range(max_attempts):
            is_retry = attempt > 0
            forced_refresh_account_id = request_state.force_refresh_account_id
            preferred_account_id = forced_refresh_account_id or request_state.preferred_account_id
            require_preferred_account = (
                request_state.previous_response_id is not None and request_state.preferred_account_id is not None
            ) or request_state.file_required_preferred_account
            try:
                account = await proxy._select_websocket_connect_account(
                    deadline,
                    sticky_key=sticky_key,
                    sticky_kind=sticky_kind,
                    prefer_earlier_reset=prefer_earlier_reset,
                    prefer_earlier_reset_window=prefer_earlier_reset_window,
                    routing_strategy=routing_strategy,
                    model=model,
                    request_state=request_state,
                    api_key=api_key,
                    client_send_lock=client_send_lock,
                    websocket=websocket,
                    reallocate_sticky=True if is_retry else reallocate_sticky,
                    sticky_max_age_seconds=sticky_max_age_seconds,
                    exclude_account_ids=excluded_account_ids,
                    preferred_account_id=preferred_account_id,
                    require_security_work_authorized=request_state.require_security_work_authorized,
                    require_preferred_account=require_preferred_account,
                    defer_no_account_error=last_failover_exc is not None and not require_preferred_account,
                )
            except _WebSocketConnectFailureEmitted:
                return None, None
            selected_stream_lease = request_state.websocket_stream_lease
            request_state.websocket_stream_lease = None
            if account is None:
                await proxy._load_balancer.release_account_lease(selected_stream_lease)
                if (
                    last_failover_exc is not None
                    and not require_preferred_account
                    and _facade()._remaining_budget_seconds(deadline) <= 0
                ):
                    await proxy._emit_websocket_connect_timeout(
                        websocket=websocket,
                        client_send_lock=client_send_lock,
                        account_id=None,
                        api_key=api_key,
                        request_state=request_state,
                    )
                    return None, None
                if last_failover_exc is not None and not require_preferred_account:
                    break
                return None, None
            if forced_refresh_account_id is not None and account.id != forced_refresh_account_id:
                request_state.force_refresh_account_id = None
                if request_state.preferred_account_id == forced_refresh_account_id:
                    request_state.preferred_account_id = None

            try:
                connect_result = await proxy._try_open_websocket_connect_attempt(
                    account,
                    headers,
                    deadline=deadline,
                    api_key=api_key,
                    request_state=request_state,
                    client_send_lock=client_send_lock,
                    websocket=websocket,
                    force_refresh=forced_refresh_account_id == account.id,
                )
            except ProxyResponseError as exc:
                action = await proxy._decide_websocket_failover_action(
                    account=account,
                    exc=exc,
                    request_state=request_state,
                    attempt=attempt + 1,
                    max_attempts=max_attempts,
                    deterministic_failover_enabled=getattr(base_settings, "deterministic_failover_enabled", True),
                )
                if action == "failover_next":
                    await proxy._load_balancer.release_account_lease(selected_stream_lease)
                    last_failover_exc = exc
                    last_failover_account = account
                    excluded_account_ids.add(account.id)
                    continue
                error = _parse_openai_error(exc.payload)
                error_code = _normalize_error_code(error.code if error else None, error.type if error else None)
                error_message = error.message if error else None
                await proxy._load_balancer.release_account_lease(selected_stream_lease)
                selected_stream_lease = None
                await proxy._emit_websocket_connect_failure(
                    websocket,
                    client_send_lock=client_send_lock,
                    account_id=account.id,
                    api_key=api_key,
                    request_state=request_state,
                    status_code=exc.status_code,
                    payload=exc.payload,
                    error_code=error_code or "upstream_error",
                    error_message=error_message or "Upstream error",
                )
                return None, None
            except BaseException:
                await proxy._load_balancer.release_account_lease(selected_stream_lease)
                raise

            if connect_result is None:
                await proxy._load_balancer.release_account_lease(selected_stream_lease)
                return None, None
            request_state.websocket_stream_lease = selected_stream_lease
            return connect_result

        if last_failover_exc is not None and last_failover_account is not None:
            error = _parse_openai_error(last_failover_exc.payload)
            error_code = _normalize_error_code(error.code if error else None, error.type if error else None)
            error_message = error.message if error else None
            await proxy._emit_websocket_connect_failure(
                websocket,
                client_send_lock=client_send_lock,
                account_id=last_failover_account.id,
                api_key=api_key,
                request_state=request_state,
                status_code=last_failover_exc.status_code,
                payload=last_failover_exc.payload,
                error_code=error_code or "upstream_error",
                error_message=error_message or "Upstream error",
            )
        return None, None

    async def _select_websocket_connect_account(
        self,
        deadline: float,
        *,
        sticky_key: str | None,
        sticky_kind: StickySessionKind | None,
        prefer_earlier_reset: bool,
        routing_strategy: RoutingStrategy,
        prefer_earlier_reset_window: ResetPreferenceWindow = "secondary",
        model: str | None,
        request_state: _WebSocketRequestState,
        api_key: ApiKeyData | None,
        client_send_lock: anyio.Lock,
        websocket: WebSocket,
        reallocate_sticky: bool,
        sticky_max_age_seconds: int | None,
        exclude_account_ids: set[str],
        preferred_account_id: str | None,
        require_security_work_authorized: bool = False,
        require_preferred_account: bool = False,
        defer_no_account_error: bool = False,
    ) -> Account | None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        try:
            selection = await proxy._select_account_with_budget_compatible(
                deadline,
                request_id=request_state.request_log_id or request_state.request_id,
                kind="websocket",
                api_key=api_key,
                sticky_key=sticky_key,
                sticky_kind=sticky_kind,
                reallocate_sticky=reallocate_sticky,
                sticky_max_age_seconds=sticky_max_age_seconds,
                prefer_earlier_reset_accounts=prefer_earlier_reset,
                prefer_earlier_reset_window=prefer_earlier_reset_window,
                routing_strategy=routing_strategy,
                model=model,
                exclude_account_ids=exclude_account_ids,
                preferred_account_id=preferred_account_id,
                require_security_work_authorized=require_security_work_authorized,
                lease_kind="stream",
                estimated_lease_tokens=_facade()._estimated_lease_tokens_from_request_usage_budget(
                    request_state.request_usage_budget
                ),
                fallback_on_preferred_account_unavailable=not require_preferred_account,
            )
        except ProxyResponseError as exc:
            if _facade()._is_proxy_budget_exhausted_error(exc):
                await proxy._emit_websocket_connect_timeout(
                    websocket=websocket,
                    client_send_lock=client_send_lock,
                    account_id=None,
                    api_key=api_key,
                    request_state=request_state,
                )
                raise _WebSocketConnectFailureEmitted
            raise

        account = selection.account
        if (
            account is not None
            and require_preferred_account
            and preferred_account_id is not None
            and account.id != preferred_account_id
        ):
            await proxy._load_balancer.release_account_lease(selection.lease)
            message = "Previous response owner account is unavailable; retry later."
            _record_continuity_fail_closed(
                surface="websocket_connect",
                reason="owner_account_unavailable",
                previous_response_id=request_state.previous_response_id,
                session_id=request_state.session_id,
                upstream_error_code="previous_response_owner_unavailable",
            )
            await proxy._emit_websocket_connect_failure(
                websocket,
                client_send_lock=client_send_lock,
                account_id=preferred_account_id,
                api_key=api_key,
                request_state=request_state,
                status_code=502,
                payload=openai_error(
                    "previous_response_owner_unavailable",
                    message,
                    error_type="server_error",
                ),
                error_code="previous_response_owner_unavailable",
                error_message=message,
            )
            return None
        if account:
            request_state.websocket_stream_lease = selection.lease
            return account
        if defer_no_account_error:
            _facade().logger.warning(
                "Websocket account selection deferred no-account error request_id=%s model=%s "
                "preferred_account_id=%s require_preferred=%s error_code=%s error=%s excluded_count=%s",
                request_state.request_log_id or request_state.request_id,
                model,
                preferred_account_id,
                require_preferred_account,
                selection.error_code,
                selection.error_message,
                len(exclude_account_ids),
            )
            return None
        error_code = selection.error_code or "no_accounts"
        error_message = selection.error_message or "No active accounts available"
        if require_security_work_authorized and error_code == _facade()._NO_SECURITY_WORK_AUTHORIZED_ACCOUNTS_CODE:
            await proxy._emit_websocket_security_work_missing_pool(
                websocket,
                client_send_lock=client_send_lock,
                account_id=preferred_account_id,
                api_key=api_key,
                request_state=request_state,
            )
            return None
        if require_preferred_account and preferred_account_id is not None:
            if request_state.file_required_preferred_account and _facade()._is_local_account_cap_code(error_code):
                await proxy._emit_websocket_connect_failure(
                    websocket,
                    client_send_lock=client_send_lock,
                    account_id=preferred_account_id,
                    api_key=api_key,
                    request_state=request_state,
                    status_code=429,
                    payload=openai_error(
                        error_code,
                        error_message,
                        error_type="rate_limit_error",
                    ),
                    error_code=error_code,
                    error_message=error_message,
                )
                return None
            message = "Previous response owner account is unavailable; retry later."
            _record_continuity_fail_closed(
                surface="websocket_connect",
                reason="owner_account_unavailable",
                previous_response_id=request_state.previous_response_id,
                session_id=request_state.session_id,
                upstream_error_code=error_code,
            )
            await proxy._emit_websocket_connect_failure(
                websocket,
                client_send_lock=client_send_lock,
                account_id=preferred_account_id,
                api_key=api_key,
                request_state=request_state,
                status_code=502,
                payload=openai_error(
                    "previous_response_owner_unavailable",
                    message,
                    error_type="server_error",
                ),
                error_code="previous_response_owner_unavailable",
                error_message=message,
            )
            return None
        _facade().logger.warning(
            "Websocket account selection failed request_id=%s model=%s preferred_account_id=%s "
            "require_preferred=%s error_code=%s error=%s excluded_count=%s api_key_present=%s",
            request_state.request_log_id or request_state.request_id,
            model,
            preferred_account_id,
            require_preferred_account,
            error_code,
            error_message,
            len(exclude_account_ids),
            api_key is not None,
        )
        status_code, payload = websocket_selection_failure(selection, error_code, error_message, requested_model=model)
        await proxy._emit_websocket_connect_failure(
            websocket,
            client_send_lock=client_send_lock,
            account_id=None,
            api_key=api_key,
            request_state=request_state,
            status_code=status_code,
            payload=payload,
            error_code=error_code,
            error_message=error_message,
        )
        return None
