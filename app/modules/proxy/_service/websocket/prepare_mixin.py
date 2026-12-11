from __future__ import annotations

from typing import Mapping, cast

from app.core.clients.proxy import (
    ProxyResponseError,
)
from app.core.identity import get_request_identity
from app.core.openai.requests import (
    ResponsesRequest,
)
from app.core.types import JsonValue
from app.db.models import (
    StickySessionKind,
)
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy._service.observability import (
    _maybe_log_proxy_request_shape,
)
from app.modules.proxy._service.support import (
    _REQUEST_TRANSPORT_WEBSOCKET,
    _PreparedWebSocketRequest,
    _WebSocketContinuityState,
)
from app.modules.proxy._service.websocket.facade import _facade
from app.modules.proxy._service.websocket.helpers import (
    _trim_websocket_previous_response_input_items,
    _websocket_client_previous_response_full_resend_is_retry_safe,
    _websocket_continuity_anchor_for_payload,
)
from app.modules.proxy._service.websocket.protocol import _WebSocketServiceProtocol
from app.modules.proxy.affinity import (
    _owner_lookup_session_id_from_headers,
    _prompt_cache_key_from_request_model,
    _sticky_key_for_responses_request,
    _sticky_key_from_turn_state_header,
)
from app.modules.proxy.api_key_usage import estimate_api_key_request_usage
from app.modules.proxy.request_policy import (
    apply_api_key_enforcement,
    normalize_responses_request_payload,
    validate_model_access,
)


class _WebSocketPrepareMixin:
    def _websocket_continuity_state_for_request(
        self,
        headers: Mapping[str, str],
        *,
        api_key: ApiKeyData | None,
        codex_session_affinity: bool,
    ) -> "_WebSocketContinuityState":
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        if not codex_session_affinity:
            return _WebSocketContinuityState()
        session_id = _owner_lookup_session_id_from_headers(headers)
        if session_id is None:
            return _WebSocketContinuityState()
        key = (session_id, api_key.id if api_key is not None else None)
        continuity_state = proxy._websocket_continuity_index.get(key)
        if continuity_state is None:
            continuity_state = _WebSocketContinuityState()
            proxy._websocket_continuity_index[key] = continuity_state
        else:
            proxy._websocket_continuity_index.pop(key, None)
            proxy._websocket_continuity_index[key] = continuity_state
        while len(proxy._websocket_continuity_index) > _facade()._WEBSOCKET_CONTINUITY_CACHE_LIMIT:
            proxy._websocket_continuity_index.pop(next(iter(proxy._websocket_continuity_index)))
        return continuity_state

    async def _prepare_websocket_response_create_request(
        self,
        payload: dict[str, JsonValue],
        *,
        headers: Mapping[str, str],
        codex_session_affinity: bool,
        openai_cache_affinity: bool,
        sticky_threads_enabled: bool,
        openai_cache_affinity_max_age_seconds: int,
        api_key: ApiKeyData | None,
        continuity_state: "_WebSocketContinuityState | None" = None,
        useragent: str | None = None,
        useragent_group: str | None = None,
    ) -> _PreparedWebSocketRequest:
        proxy = cast(_WebSocketServiceProtocol, self)
        _ = proxy
        refreshed_api_key = await proxy._refresh_websocket_api_key_policy(api_key)
        client_metadata = _facade()._response_create_client_metadata(payload, headers=headers)
        responses_payload = normalize_responses_request_payload(
            payload,
            openai_compat=openai_cache_affinity,
        )
        previous_response_trimmed_input_count: int | None = None
        previous_response_trimmed_input_fingerprint: str | None = None
        client_full_resend_payload: ResponsesRequest | None = None
        client_full_resend_input_items: list[JsonValue] | None = None
        client_full_resend_retry_safe = False
        if responses_payload.previous_response_id is not None and isinstance(responses_payload.input, list):
            previous_response_input_items = cast(list[JsonValue], responses_payload.input)
            client_full_resend_input_items = previous_response_input_items
            client_full_resend_retry_safe = _websocket_client_previous_response_full_resend_is_retry_safe(
                previous_response_id=responses_payload.previous_response_id,
                input_value=responses_payload.input,
                continuity_state=continuity_state,
            )
            trimmed_input_items = _trim_websocket_previous_response_input_items(previous_response_input_items)
            if len(trimmed_input_items) != len(previous_response_input_items):
                previous_response_trimmed_input_count = len(previous_response_input_items)
                previous_response_trimmed_input_fingerprint = _facade()._fingerprint_input_items(
                    previous_response_input_items
                )
                responses_payload = responses_payload.model_copy(update={"input": trimmed_input_items})
        apply_api_key_enforcement(responses_payload, refreshed_api_key)
        if client_full_resend_retry_safe and client_full_resend_input_items is not None:
            client_full_resend_payload = responses_payload.model_copy(
                update={
                    "previous_response_id": None,
                    "input": client_full_resend_input_items,
                }
            )
        validate_model_access(refreshed_api_key, responses_payload.model)
        proxy._raise_for_unsupported_input_image_references(responses_payload)
        rewritten_file_account_id = await proxy._resolve_file_account_for_responses(responses_payload, headers)
        original_full_resend_payload: ResponsesRequest | None = None
        original_input_item_count: int | None = None
        original_input_fingerprint: str | None = None
        session_anchor = _websocket_continuity_anchor_for_payload(
            continuity_state,
            responses_payload=responses_payload,
            codex_session_affinity=codex_session_affinity,
        )
        if session_anchor is not None:
            original_input_items = cast(list[JsonValue], responses_payload.input)
            original_input_item_count = len(original_input_items)
            original_input_fingerprint = _facade()._fingerprint_input_items(original_input_items)
            original_full_resend_payload = responses_payload
            responses_payload = responses_payload.model_copy(
                update={
                    "previous_response_id": session_anchor.previous_response_id,
                    "input": original_input_items[session_anchor.stored_input_item_count :],
                }
            )
        if (
            continuity_state is not None
            and responses_payload.previous_response_id is not None
            and responses_payload.previous_response_id == continuity_state.last_completed_response_id
            and continuity_state.last_pending_function_call_ids
            and isinstance(responses_payload.input, list)
        ):
            input_items = cast(list[JsonValue], responses_payload.input)
            missing_call_ids = _facade()._missing_function_call_outputs_for_previous_response(
                input_items,
                pending_call_ids=continuity_state.last_pending_function_call_ids,
            )
            if missing_call_ids:
                responses_payload = responses_payload.model_copy(
                    update={
                        "input": _facade()._inject_missing_interrupted_function_call_outputs(
                            input_items,
                            missing_call_ids=missing_call_ids,
                        )
                    }
                )
                _facade().logger.warning(
                    "websocket_interrupted_tool_outputs_injected previous_response_id=%s missing_call_count=%s",
                    responses_payload.previous_response_id,
                    len(missing_call_ids),
                )
        reservation = await proxy._reserve_websocket_api_key_usage(
            refreshed_api_key,
            request_model=responses_payload.model,
            request_service_tier=_facade()._normalize_service_tier_value(
                dict(responses_payload.to_payload()).get("service_tier")
            ),
            request_usage_budget=estimate_api_key_request_usage(responses_payload),
        )
        had_prompt_cache_key = _prompt_cache_key_from_request_model(responses_payload) is not None
        affinity_policy = _sticky_key_for_responses_request(
            responses_payload,
            headers,
            codex_session_affinity=codex_session_affinity,
            openai_cache_affinity=openai_cache_affinity,
            openai_cache_affinity_max_age_seconds=openai_cache_affinity_max_age_seconds,
            sticky_threads_enabled=sticky_threads_enabled,
            api_key=api_key,
        )
        if original_full_resend_payload is not None and responses_payload.prompt_cache_key:
            original_full_resend_payload.prompt_cache_key = responses_payload.prompt_cache_key
        if client_full_resend_payload is not None and responses_payload.prompt_cache_key:
            client_full_resend_payload.prompt_cache_key = responses_payload.prompt_cache_key
        try:
            session_id = _owner_lookup_session_id_from_headers(headers)
            request_state, text_data = proxy._prepare_response_bridge_request_state(
                responses_payload,
                api_key=refreshed_api_key,
                api_key_reservation=reservation,
                include_type_field=True,
                attach_event_queue=False,
                transport=_REQUEST_TRANSPORT_WEBSOCKET,
                client_metadata=client_metadata,
                session_id=session_id,
            )
        except ProxyResponseError:
            await proxy._release_websocket_reservation(reservation)
            raise
        request_state.identity = get_request_identity()
        request_state.useragent = useragent
        request_state.useragent_group = useragent_group
        request_state.expose_stale_previous_response_classifier = codex_session_affinity
        if session_anchor is not None:
            request_state.proxy_injected_previous_response_id = True
            request_state.input_item_count = original_input_item_count or request_state.input_item_count
            request_state.input_full_fingerprint = original_input_fingerprint
            if original_full_resend_payload is not None:
                request_state.fresh_upstream_request_text = _facade()._response_create_text_with_size_guard(
                    original_full_resend_payload,
                    include_type_field=True,
                    client_metadata=client_metadata,
                    request_state=request_state,
                    transport=_REQUEST_TRANSPORT_WEBSOCKET,
                )
            request_state.fresh_upstream_request_is_retry_safe = request_state.fresh_upstream_request_text is not None
            _facade().logger.info(
                "websocket_session_anchor_injected request_id=%s response_id=%s original_items=%s trimmed_to=%s",
                request_state.request_id,
                session_anchor.previous_response_id,
                original_input_item_count,
                len(cast(list[JsonValue], responses_payload.input))
                if isinstance(responses_payload.input, list)
                else None,
            )
        if previous_response_trimmed_input_count is not None:
            request_state.input_item_count = previous_response_trimmed_input_count
            request_state.input_full_fingerprint = previous_response_trimmed_input_fingerprint
            _facade().logger.info(
                "websocket_previous_response_input_trimmed request_id=%s original_items=%s trimmed_to=%s "
                "previous_response_id=%s",
                request_state.request_id,
                previous_response_trimmed_input_count,
                len(cast(list[JsonValue], responses_payload.input))
                if isinstance(responses_payload.input, list)
                else None,
                responses_payload.previous_response_id,
            )
        if client_full_resend_payload is not None and not request_state.proxy_injected_previous_response_id:
            request_state.fresh_upstream_request_text = _facade()._response_create_text_with_size_guard(
                client_full_resend_payload,
                include_type_field=True,
                client_metadata=client_metadata,
                request_state=request_state,
                transport=_REQUEST_TRANSPORT_WEBSOCKET,
            )
            request_state.fresh_upstream_request_is_retry_safe = request_state.fresh_upstream_request_text is not None
            if request_state.fresh_upstream_request_is_retry_safe:
                _facade().logger.info(
                    (
                        "websocket_client_previous_response_full_resend_retry_prepared request_id=%s "
                        "previous_response_id=%s input_items=%s"
                    ),
                    request_state.request_id,
                    responses_payload.previous_response_id,
                    request_state.input_item_count,
                )
        sticky_key_source = "none"
        if affinity_policy.kind == StickySessionKind.CODEX_SESSION:
            sticky_key_source = (
                "turn_state_header" if _sticky_key_from_turn_state_header(headers) is not None else "session_header"
            )
        elif affinity_policy.key:
            sticky_key_source = "payload" if had_prompt_cache_key else "derived"
        _maybe_log_proxy_request_shape(
            "websocket",
            responses_payload,
            headers,
            sticky_kind=affinity_policy.kind.value if affinity_policy.kind is not None else None,
            sticky_key_source=sticky_key_source,
            prompt_cache_key_set=_prompt_cache_key_from_request_model(responses_payload) is not None,
        )
        request_state.affinity_policy = affinity_policy

        if request_state.preferred_account_id is None:
            request_state.preferred_account_id = rewritten_file_account_id
            request_state.file_required_preferred_account = request_state.preferred_account_id is not None
        if request_state.preferred_account_id is None:
            request_state.preferred_account_id = await proxy._resolve_file_account_for_responses(
                responses_payload, headers
            )
            request_state.file_required_preferred_account = request_state.preferred_account_id is not None

        if responses_payload.previous_response_id is None and not request_state.proxy_injected_previous_response_id:
            request_state.fresh_upstream_request_text = text_data
            request_state.fresh_upstream_request_is_retry_safe = True

        return _PreparedWebSocketRequest(
            text_data=text_data,
            request_state=request_state,
            affinity_policy=affinity_policy,
        )
