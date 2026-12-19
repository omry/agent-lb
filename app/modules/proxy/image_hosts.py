from __future__ import annotations

import json
from collections.abc import Mapping

from app.core.config.settings import get_settings
from app.core.config.settings_cache import get_settings_cache
from app.core.exceptions import TeamModelNotAllowedError
from app.core.model_aliases import model_is_visible, resolve_model
from app.core.openai.images import is_supported_image_model
from app.core.openai.model_registry import UpstreamModel, get_model_registry
from app.core.utils.sse import parse_sse_data_json
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy.caller_policy import resolve_caller_selection_policy
from app.modules.proxy.load_balancer_policy import NO_PLAN_SUPPORT_FOR_MODEL
from app.modules.proxy.model_metadata import allowed_models_for_api_key, model_visibility
from app.modules.proxy.request_policy import resolve_model_alias
from app.modules.team.gate import check_member_gate


def _turn_model(headers: Mapping[str, str]) -> str | None:
    raw = headers.get("x-codex-turn-metadata")
    if not raw or len(raw) > 16384:
        return None
    try:
        metadata = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    model = metadata.get("model") if isinstance(metadata, dict) else None
    if not isinstance(model, str) or not model.strip() or not model_is_visible(model):
        return None
    return resolve_model_alias(resolve_model(model))


def _can_host(model: UpstreamModel, *, edit: bool) -> bool:
    return (
        bool(model.slug.strip())
        and model.supported_in_api
        and model_visibility(model) == "list"
        and model_is_visible(model.slug)
        and not is_supported_image_model(model.slug)
        and not model.raw.get("model_specialty")
        and not model.raw.get("allow_only_chatgpt_workspace_executor")
        and not model.raw.get("allow_only_codex_cloud_agent_orchestrator")
        and "text" in model.input_modalities
        and (not edit or "image" in model.input_modalities)
    )


async def image_hosts(headers: Mapping[str, str], api_key: ApiKeyData | None, *, edit: bool) -> list[str]:
    override = (get_settings().images_host_model or "").strip()
    if override:
        return [override] if model_is_visible(override) else []

    snapshot = get_model_registry().get_snapshot()
    if snapshot is None:
        return []
    scope = resolve_caller_selection_policy(api_key).scoped_account_ids
    routing = await get_settings_cache().get()
    if routing.routing_strategy == "single_account":
        selected = (routing.single_account_id or "").strip()
        if not selected or (scope is not None and selected not in scope):
            return []
        scope = {selected}

    preferred = _turn_model(headers)
    allowed = allowed_models_for_api_key(api_key)
    allowed_hosts = {slug for slug in allowed or () if not is_supported_image_model(slug)}
    if allowed is not None and preferred not in allowed_hosts:
        preferred = None
    candidates = [
        model
        for model in snapshot.models.values()
        if (not allowed_hosts or model.slug in allowed_hosts)
        and _can_host(model, edit=edit)
        and (
            scope is None
            or not snapshot.account_models
            or not scope.isdisjoint(snapshot.model_accounts.get(model.slug, ()))
        )
    ]
    if preferred and any(model.slug == preferred for model in candidates):
        try:
            await check_member_gate(api_key, model=preferred)
        except TeamModelNotAllowedError:
            preferred = None
    candidates.sort(key=lambda model: (model.slug != preferred, model.priority, model.slug))
    return [model.slug for model in candidates[:2]]


def host_rejected(error: Mapping[str, object]) -> bool:
    code = error.get("code")
    if code in ("model_not_found", "unsupported_model", NO_PLAN_SUPPORT_FOR_MODEL):
        return error.get("param") in (None, "model")
    return code in ("unsupported_tool", "tool_not_supported")


def first_event_rejects_host(chunk: str | None) -> bool:
    if not chunk or len(chunk) > 16384:
        return False
    event = parse_sse_data_json(chunk)
    if not event or event.get("type") not in ("response.failed", "error"):
        return False
    response = event.get("response", event)
    error = response.get("error") if isinstance(response, dict) else None
    return isinstance(error, dict) and host_rejected(error)
