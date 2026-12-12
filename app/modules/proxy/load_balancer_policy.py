from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable

from app.core.balancer import (
    ROUTING_POLICY_BURN_FIRST,
    ROUTING_POLICY_PRESERVE,
    ExcludedAccount,
)
from app.core.config import settings as config_settings
from app.core.config.settings import get_settings
from app.core.config.settings_cache import get_settings_cache
from app.core.openai.model_registry import get_model_registry
from app.core.providers import OPENAI_PROVIDER_NAME, normalize_provider_name
from app.core.resilience.circuit_breaker import are_all_account_circuit_breakers_open
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, AdditionalUsageHistory, UsageHistory
from app.modules.accounts.subscription_status import is_subscription_usable
from app.modules.proxy.additional_model_limits import get_additional_quota_key_for_model_id
from app.modules.proxy.fleet_guards import TeamHeadroomFloors
from app.modules.proxy.orm_clone import clone_account, clone_standard_usage_history, clone_usage_history
from app.modules.proxy.runtime_state import AccountLease
from app.modules.quota_planner.logic import PlannerSettings
from app.modules.usage.additional_quota_keys import (
    canonicalize_additional_quota_key,
    get_additional_quota_definition,
    get_additional_quota_routing_policy,
)

_DEFAULT_USAGE_REFRESH_INTERVAL_SECONDS = 60

NO_PLAN_SUPPORT_FOR_MODEL = "no_plan_support_for_model"
ADDITIONAL_QUOTA_DATA_UNAVAILABLE = "additional_quota_data_unavailable"
ADDITIONAL_QUOTA_EXHAUSTED = "quota_exhausted"
NO_ADDITIONAL_QUOTA_ELIGIBLE_ACCOUNTS = "no_additional_quota_eligible_accounts"
_ADDITIONAL_QUOTA_EXEMPT_PLAN_TYPES = frozenset({"free", "plus", "edu"})
_ROUTING_POLICY_NORMAL = "normal"
_ACCOUNT_ROUTING_POLICIES = frozenset({_ROUTING_POLICY_NORMAL, ROUTING_POLICY_BURN_FIRST, ROUTING_POLICY_PRESERVE})
_ADDITIONAL_QUOTA_ROUTING_POLICIES = _ACCOUNT_ROUTING_POLICIES | frozenset({"inherit"})
OPPORTUNISTIC_BURN_WINDOW_CLOSED = "opportunistic_burn_window_closed"


@dataclass
class AccountSelection:
    account: Account | None
    error_message: str | None
    error_code: str | None = None
    lease: AccountLease | None = None
    excluded_accounts: list[ExcludedAccount] = field(default_factory=list)
    retry_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class _AdditionalLimitFilterResult:
    accounts: list[Account]
    latest_primary: dict[str, AdditionalUsageHistory]
    latest_secondary: dict[str, AdditionalUsageHistory]
    error_code: str | None = None
    error_message: str | None = None


@dataclass(frozen=True, slots=True)
class _SelectionInputs:
    accounts: list[Account]
    latest_primary: dict[str, UsageHistory | AdditionalUsageHistory]
    latest_secondary: dict[str, UsageHistory | AdditionalUsageHistory]
    latest_monthly: dict[str, UsageHistory]
    quota_planner_settings: PlannerSettings = PlannerSettings()
    runtime_accounts: list[Account] | None = None
    error_message: str | None = None
    error_code: str | None = None
    ignore_standard_quota_account_ids: frozenset[str] = frozenset()
    ignore_standard_quota_status: bool = False
    persist_standard_quota_status: bool = True
    routing_policy_override: str | None = None
    team_headroom_floors: TeamHeadroomFloors = field(default_factory=TeamHeadroomFloors)


SelectionInputs = _SelectionInputs


def _normalize_account_routing_policy(value: str | None) -> str:
    if value in _ACCOUNT_ROUTING_POLICIES:
        return value
    return _ROUTING_POLICY_NORMAL


async def _load_dashboard_additional_quota_routing_overrides() -> dict[str, str]:
    dashboard_settings = await get_settings_cache().get()
    return _parse_additional_quota_routing_policies(dashboard_settings.additional_quota_routing_policies_json)


def _additional_quota_routing_policy_override(limit_name: str | None, policies: dict[str, str]) -> str | None:
    if limit_name is None:
        return None
    normalized_limit_name = canonicalize_additional_quota_key(limit_name=limit_name)
    if normalized_limit_name is None:
        return None
    policy = get_additional_quota_routing_policy(normalized_limit_name, overrides=policies)
    if policy == "inherit":
        return None
    return policy


def _normalize_additional_quota_key(raw_quota_key: str) -> str | None:
    canonical_key = canonicalize_additional_quota_key(quota_key=raw_quota_key, limit_name=raw_quota_key)
    if canonical_key is None:
        return None
    if get_additional_quota_definition(canonical_key) is None:
        return None
    return canonical_key


def _parse_additional_quota_routing_policies(raw_policies: str) -> dict[str, str]:
    if not raw_policies:
        return {}
    try:
        parsed = json.loads(raw_policies)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    policies: dict[str, str] = {}
    for quota_key, policy in parsed.items():
        if not isinstance(quota_key, str) or not isinstance(policy, str):
            continue
        normalized_key = _normalize_additional_quota_key(quota_key)
        normalized_policy = policy.strip().lower()
        if normalized_key and normalized_policy in _ADDITIONAL_QUOTA_ROUTING_POLICIES:
            policies[normalized_key] = normalized_policy
    return policies


def _usage_refresh_interval_seconds() -> int:
    settings = config_settings.get_settings()
    return int(getattr(settings, "usage_refresh_interval_seconds", _DEFAULT_USAGE_REFRESH_INTERVAL_SECONDS))


def selectable_accounts(accounts: list[Account]) -> list[Account]:
    return [
        account
        for account in accounts
        if account.status
        not in (
            AccountStatus.REAUTH_REQUIRED,
            AccountStatus.DEACTIVATED,
            AccountStatus.PAUSED,
        )
        and is_subscription_usable(account)
    ]


def _gated_limit_name_for_model(model: str | None, *, provider_name: str | None = None) -> str | None:
    if normalize_provider_name(provider_name) != OPENAI_PROVIDER_NAME:
        return None
    return get_additional_quota_key_for_model_id(model)


def _mapped_model_has_registry_entry(model: str | None) -> bool:
    if model is None:
        return False
    from app.core.anthropic.model_registry import get_anthropic_model_registry
    from app.core.model_aliases import resolve_model
    from app.core.providers.gemini_models import get_gemini_model_registry

    resolved_model = resolve_model(model)
    if get_anthropic_model_registry().has_account_eligibility(resolved_model):
        return True
    if get_gemini_model_registry().has_account_eligibility(resolved_model):
        return True
    registry = get_model_registry()
    has_model = getattr(registry, "has_model", None)
    if callable(has_model):
        return bool(has_model(model))
    plan_types_for_model = getattr(registry, "plan_types_for_model", None)
    if not callable(plan_types_for_model):
        return False
    return bool(plan_types_for_model(model))


def _clone_selection_inputs(
    selection_inputs: SelectionInputs,
    *,
    accounts: list[Account] | None = None,
) -> SelectionInputs:
    return _SelectionInputs(
        accounts=accounts if accounts is not None else [clone_account(account) for account in selection_inputs.accounts],
        latest_primary={
            account_id: clone_usage_history(entry) for account_id, entry in selection_inputs.latest_primary.items()
        },
        latest_secondary={
            account_id: clone_usage_history(entry) for account_id, entry in selection_inputs.latest_secondary.items()
        },
        latest_monthly={
            account_id: clone_standard_usage_history(entry)
            for account_id, entry in selection_inputs.latest_monthly.items()
        },
        quota_planner_settings=selection_inputs.quota_planner_settings,
        runtime_accounts=(
            None
            if selection_inputs.runtime_accounts is None
            else [clone_account(account) for account in selection_inputs.runtime_accounts]
        ),
        error_message=selection_inputs.error_message,
        error_code=selection_inputs.error_code,
        ignore_standard_quota_account_ids=frozenset(selection_inputs.ignore_standard_quota_account_ids),
        ignore_standard_quota_status=selection_inputs.ignore_standard_quota_status,
        persist_standard_quota_status=selection_inputs.persist_standard_quota_status,
        routing_policy_override=selection_inputs.routing_policy_override,
        team_headroom_floors=TeamHeadroomFloors(
            default_floor=selection_inputs.team_headroom_floors.default_floor,
            by_account_id=dict(selection_inputs.team_headroom_floors.by_account_id),
        ),
    )


async def _latest_additional_by_key(
    additional_usage_repo,
    quota_key: str,
    window: str,
    *,
    account_ids: list[str] | None = None,
    since: datetime | None = None,
) -> dict[str, AdditionalUsageHistory]:
    resolved_quota_key = canonicalize_additional_quota_key(
        quota_key=quota_key,
        limit_name=quota_key,
    )
    if resolved_quota_key is None:
        return {}
    return await additional_usage_repo.latest_by_quota_key(
        resolved_quota_key,
        window,
        account_ids=account_ids,
        since=since,
    )


def _additional_usage_fresh_since(now: datetime | None = None) -> datetime:
    current_time = now or utcnow()
    interval_seconds = max(_usage_refresh_interval_seconds() * 2, 180)
    return current_time - timedelta(seconds=interval_seconds)


def _is_upstream_circuit_breaker_open(
    provider: str | None = None,
    account_ids: Iterable[str] | None = None,
) -> bool:
    if not getattr(get_settings(), "circuit_breaker_enabled", False):
        return False
    return are_all_account_circuit_breakers_open(provider=provider, account_ids=account_ids)
