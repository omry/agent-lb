from __future__ import annotations

from typing import cast

import anyio

from app.core.clients.proxy import (
    ProxyResponseError,
)
from app.core.exceptions import ProxyAuthError
from app.modules.api_keys.service import ApiKeysService
from app.modules.api_keys.service_data import ApiKeyData, ApiKeyInvalidError
from app.modules.proxy._service.observability import (
    _record_continuity_fail_closed,
    _record_continuity_owner_resolution,
)
from app.modules.proxy._service.websocket.facade import _facade
from app.modules.proxy._service.websocket.protocol import _WebSocketServiceProtocol


class _WebSocketOwnerMixin:
    async def _refresh_websocket_api_key_policy(self, api_key: ApiKeyData | None) -> ApiKeyData | None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        if api_key is None:
            return None

        with anyio.CancelScope(shield=True):
            async with proxy._repo_factory() as repos:
                service = ApiKeysService(repos.api_keys)
                try:
                    return await service.get_key_by_id(api_key.id)
                except ApiKeyInvalidError as exc:
                    raise ProxyAuthError(str(exc)) from exc

    def _remember_websocket_previous_response_owner(
        self,
        *,
        previous_response_id: str | None,
        api_key_id: str | None,
        account_id: str | None,
        session_id: str | None = None,
    ) -> None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        if previous_response_id is None or account_id is None:
            return
        response_id = previous_response_id.strip()
        if not response_id:
            return
        account_id_value = account_id.strip()
        if not account_id_value:
            return
        cache_keys = [(response_id, api_key_id, None)]
        normalized_session_id = _facade()._normalize_session_id(session_id)
        if normalized_session_id is not None:
            cache_keys.append((response_id, api_key_id, normalized_session_id))
        for cache_key in cache_keys:
            proxy._websocket_previous_response_account_index.pop(cache_key, None)
            proxy._websocket_previous_response_account_index[cache_key] = account_id_value
        while (
            len(proxy._websocket_previous_response_account_index)
            > _facade()._WEBSOCKET_PREVIOUS_RESPONSE_ACCOUNT_CACHE_LIMIT
        ):
            proxy._websocket_previous_response_account_index.pop(
                next(iter(proxy._websocket_previous_response_account_index))
            )

    def _remember_websocket_previous_response_owner_miss(
        self,
        *,
        previous_response_id: str | None,
        api_key_id: str | None,
        request_cache_scope: str | None,
    ) -> None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        del previous_response_id, api_key_id, request_cache_scope

        return None

    async def _resolve_websocket_previous_response_owner(
        self,
        *,
        previous_response_id: str | None,
        api_key: ApiKeyData | None,
        session_id: str | None = None,
        surface: str,
    ) -> str | None:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        if previous_response_id is None:
            return None
        response_id = previous_response_id.strip()
        if not response_id:
            return None
        api_key_id = api_key.id if api_key is not None else None
        session_id_value = _facade()._normalize_session_id(session_id)
        cache_key = (response_id, api_key_id, session_id_value)
        cached_account_id = proxy._websocket_previous_response_account_index.get(cache_key)
        if cached_account_id is not None:
            _record_continuity_owner_resolution(
                surface=surface,
                source="request_cache",
                outcome="hit",
                previous_response_id=response_id,
                session_id=session_id_value,
            )
            return cached_account_id
        fallback_account_id = (
            proxy._websocket_previous_response_account_index.get((response_id, api_key_id, None))
            if session_id_value is not None
            else None
        )
        try:
            async with proxy._repo_factory() as repos:
                account_id = await repos.request_logs.find_latest_account_id_for_response_id(
                    response_id=response_id,
                    api_key_id=api_key_id,
                    session_id=session_id_value,
                )
        except Exception as exc:
            if fallback_account_id is not None:
                _record_continuity_owner_resolution(
                    surface=surface,
                    source="request_cache_fallback",
                    outcome="hit",
                    previous_response_id=response_id,
                    session_id=session_id_value,
                )
                _facade().logger.warning(
                    "Previous response owner lookup failed; using cached owner pin",
                    exc_info=True,
                )
                return fallback_account_id
            _record_continuity_owner_resolution(
                surface=surface,
                source="request_logs",
                outcome="fail_closed",
                previous_response_id=response_id,
                session_id=session_id_value,
            )
            _record_continuity_fail_closed(
                surface=surface,
                reason="owner_lookup_failed",
                previous_response_id=response_id,
                session_id=session_id_value,
            )
            _facade().logger.warning("Previous response owner lookup failed; failing closed", exc_info=True)
            raise ProxyResponseError(
                502,
                _facade()._previous_response_owner_lookup_failed_error_envelope(),
            ) from exc
        if account_id is None:
            if fallback_account_id is not None:
                _record_continuity_owner_resolution(
                    surface=surface,
                    source="request_cache_fallback",
                    outcome="hit",
                    previous_response_id=response_id,
                    session_id=session_id_value,
                )
            else:
                _record_continuity_owner_resolution(
                    surface=surface,
                    source="request_logs",
                    outcome="miss",
                    previous_response_id=response_id,
                    session_id=session_id_value,
                )
            return fallback_account_id
        proxy._remember_websocket_previous_response_owner(
            previous_response_id=response_id,
            api_key_id=api_key_id,
            account_id=account_id,
            session_id=session_id_value,
        )
        _record_continuity_owner_resolution(
            surface=surface,
            source="request_logs",
            outcome="hit",
            previous_response_id=response_id,
            session_id=session_id_value,
        )
        return account_id
