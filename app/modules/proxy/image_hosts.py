from __future__ import annotations

import json
from collections.abc import Iterable, Mapping

from app.core.balancer.tiers import account_tier
from app.core.config.settings_cache import get_settings_cache
from app.core.exceptions import ProxyModelNotAllowed
from app.core.model_aliases import model_is_visible, resolve_model
from app.core.openai.images import is_supported_image_model
from app.core.openai.model_registry import UpstreamModel, get_model_registry
from app.core.providers.openai import OPENAI_PROVIDER_NAME
from app.core.utils.sse import parse_sse_data_json
from app.db.session import get_background_session
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy.caller_policy import resolve_caller_selection_policy
from app.modules.proxy.load_balancer_policy import NO_PLAN_SUPPORT_FOR_MODEL
from app.modules.proxy.model_metadata import allowed_models_for_api_key, model_visibility
from app.modules.proxy.request_policy import resolve_model_alias
from app.modules.team.member_policy import deserialize_allowed_models, model_is_allowed
from app.modules.team.provider_pool_share import resolve_provider_for_model
from app.modules.team.repository import TeamRepository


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


def _host_restrictions(models: Iterable[str]) -> list[str]:
    return [
        slug
        for slug in models
        if not is_supported_image_model(slug) and resolve_provider_for_model(slug) == OPENAI_PROVIDER_NAME
    ]


async def image_hosts(headers: Mapping[str, str], api_key: ApiKeyData | None, *, edit: bool) -> list[str]:
    allowed = allowed_models_for_api_key(api_key)
    allowed_hosts = _host_restrictions(allowed) if allowed is not None else None
    member_hosts: list[str] | None = None
    if api_key and api_key.member_id is not None:
        async with get_background_session() as session:
            member = await TeamRepository(session).get_by_id(api_key.member_id)
            if member is None:
                return []
            member_models = deserialize_allowed_models(member.allowed_models)
        if member_models:
            if allowed_hosts is None:
                member_hosts = _host_restrictions(member_models)
            else:
                allowed_hosts = [slug for slug in allowed_hosts if model_is_allowed(slug, member_models)]
    if allowed_hosts == [] or member_hosts == []:
        raise ProxyModelNotAllowed("Image requests require access to a compatible OpenAI chat model.")

    snapshot = get_model_registry().get_snapshot()
    if snapshot is None:
        return []
    policy = resolve_caller_selection_policy(api_key)
    scope = policy.scoped_account_ids
    routing = await get_settings_cache().get()
    if routing.routing_strategy == "single_account":
        selected = (routing.single_account_id or "").strip()
        if not selected or (scope is not None and selected not in scope):
            return []
        scope = {selected}
    if not policy.allow_personal_fallback:
        shared = {account_id for account_id in snapshot.account_models if account_tier(account_id) == "shared"}
        scope = shared if scope is None else scope & shared
        if not scope:
            return []

    preferred = _turn_model(headers)
    candidates = [
        model
        for model in snapshot.models.values()
        if (allowed_hosts is None or model.slug in allowed_hosts)
        and (member_hosts is None or model_is_allowed(model.slug, member_hosts))
        and _can_host(model, edit=edit)
        and (
            scope is None
            or not snapshot.account_models
            or not scope.isdisjoint(snapshot.model_accounts.get(model.slug, ()))
        )
    ]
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
    if event["type"] == "error" and "error" not in event and "response" not in event:
        return host_rejected(event)
    response = event.get("response", event)
    error = response.get("error") if isinstance(response, dict) else None
    return isinstance(error, dict) and host_rejected(error)
