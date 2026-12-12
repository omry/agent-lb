from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from typing import Any

from app.core.balancer import TRAFFIC_CLASS_FOREGROUND, TRAFFIC_CLASS_OPPORTUNISTIC, TrafficClass
from app.core.config.settings import get_settings
from app.core.providers import normalize_provider_name
from app.core.providers.gemini import GEMINI_PROVIDER_NAME
from app.core.providers.gemini_models import GEMINI_MODEL_REGISTRY, GEMINI_PRIMARY_MODELS, GeminiModel
from app.core.utils.client_session import get_task_class
from app.db.models import AccountStatus, UsageHistory
from app.modules.accounts.subscription_status import CANCELED_SUBSCRIPTION_STATUS, normalize_subscription_status
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy.gemini_errors import GeminiGatewayError
from app.modules.proxy.gemini_request import gemini_session_id
from app.modules.proxy.gemini_usage_log import gemini_repo_factory, record_gemini_gateway_error

_BACKGROUND_PRIORITIES = frozenset({"low", "background"})
logger = logging.getLogger(__name__)
_UNROUTABLE_STATUSES = frozenset(
    {
        AccountStatus.PAUSED,
        AccountStatus.REAUTH_REQUIRED,
        AccountStatus.DEACTIVATED,
    }
)
_LIMITED_STATUSES = frozenset({AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED})


def _header(headers: Mapping[str, str] | None, name: str) -> str | None:
    if not headers:
        return None
    direct = headers.get(name)
    if direct is not None:
        return direct
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def is_gemini_background_request(
    api_key: ApiKeyData | None,
    headers: Mapping[str, str] | None = None,
) -> bool:
    if api_key is not None and api_key.traffic_class == TRAFFIC_CLASS_OPPORTUNISTIC:
        return True
    priority = (_header(headers, "x-agent-lb-priority") or "").strip().lower()
    if priority in _BACKGROUND_PRIORITIES:
        return True
    traffic_header = (_header(headers, "x-agent-lb-traffic-class") or "").strip().lower()
    if traffic_header == TRAFFIC_CLASS_OPPORTUNISTIC:
        return True
    task_class = (get_task_class() or "").strip().lower()
    if not task_class:
        return False
    intents = {intent.strip().lower() for intent in get_settings().gemini_background_intents}
    return task_class in intents


def _remaining_pct(entry: UsageHistory | None, now: float) -> float | None:
    if entry is None or entry.used_percent is None:
        return None
    if entry.reset_at is not None and entry.reset_at <= now:
        return 100.0
    return max(0.0, min(100.0, 100.0 - float(entry.used_percent)))


async def compute_gemini_weekly_remaining_share() -> float | None:
    async with gemini_repo_factory() as repos:
        accounts = [
            account
            for account in await repos.accounts.list_accounts()
            if normalize_provider_name(account.provider) == GEMINI_PROVIDER_NAME
            and account.status not in _UNROUTABLE_STATUSES
            and normalize_subscription_status(account.subscription_status) != CANCELED_SUBSCRIPTION_STATUS
        ]
        account_ids = [account.id for account in accounts]
        if not account_ids:
            return None
        primary_usage = await repos.usage.latest_by_account(window="primary", account_ids=account_ids)
        secondary_usage = await repos.usage.latest_by_account(window="secondary", account_ids=account_ids)
        now = time.time()
        weekly: list[float] = []
        for account in accounts:
            primary_rem = _remaining_pct(primary_usage.get(account.id), now)
            weekly_rem = _remaining_pct(secondary_usage.get(account.id), now)
            status_limited = account.status != AccountStatus.ACTIVE and (
                account.status not in _LIMITED_STATUSES or account.reset_at is None or account.reset_at > now
            )
            limited = (
                status_limited
                or (primary_rem is not None and primary_rem <= 0.0)
                or (weekly_rem is not None and weekly_rem <= 0.0)
            )
            if weekly_rem is not None:
                weekly.append(0.0 if limited else weekly_rem)
            elif limited:
                weekly.append(0.0)
    return round(sum(weekly) / len(weekly) / 100.0, 4) if weekly else None


class GeminiWeeklyHeadroomCache:
    def __init__(self, *, ttl_seconds: float = 10.0) -> None:
        self._ttl_seconds = ttl_seconds
        self._value: float | None = None
        self._expires_at: float = 0.0
        self._lock = asyncio.Lock()

    async def get(self) -> float | None:
        now = time.monotonic()
        if now < self._expires_at:
            return self._value
        async with self._lock:
            now = time.monotonic()
            if now < self._expires_at:
                return self._value
            value = await compute_gemini_weekly_remaining_share()
            self._value = value
            self._expires_at = time.monotonic() + self._ttl_seconds
            return value

    def invalidate(self) -> None:
        self._expires_at = 0.0


def _shed_error() -> GeminiGatewayError:
    return GeminiGatewayError(
        429,
        "Gemini weekly headroom is at or below background floor; background request shed.",
        code="gemini_background_weekly_breaker",
        headers={"Retry-After": "300"},
    )


def apply_gemini_background_breaker(
    *,
    api_key: ApiKeyData | None,
    choice: GeminiModel,
    headers: Mapping[str, str] | None,
    weekly_remaining_share: float | None,
) -> tuple[GeminiModel, bool]:
    if not is_gemini_background_request(api_key, headers=headers):
        return choice, False
    if choice.canonical_model not in GEMINI_PRIMARY_MODELS:
        return choice, False
    settings = get_settings()
    if weekly_remaining_share is None or weekly_remaining_share > settings.gemini_background_weekly_floor_share:
        return choice, False
    no_downgrade = (_header(headers, "x-agent-lb-no-downgrade") or "").strip() == "1"
    if settings.gemini_background_breaker_action == "shed" or weekly_remaining_share <= 0.0 or no_downgrade:
        raise _shed_error()
    downgraded = GEMINI_MODEL_REGISTRY.get(settings.gemini_background_downgrade_model)
    if downgraded is None:
        raise _shed_error()
    return downgraded, True


async def log_gemini_breaker_error(
    *,
    api_key: ApiKeyData | None,
    choice: GeminiModel,
    body: dict[str, Any],
    useragent: str | None,
    exc: GeminiGatewayError,
) -> None:
    config = body.get("generationConfig")
    thinking = config.get("thinkingConfig") if isinstance(config, dict) else None
    level = thinking.get("thinkingLevel") if isinstance(thinking, dict) else None
    budget = thinking.get("thinkingBudget") if isinstance(thinking, dict) else None
    zero_budget = isinstance(budget, int) and not isinstance(budget, bool) and budget == 0
    effort = level if isinstance(level, str) else ("none" if choice.auxiliary and zero_budget else choice.effort)
    await record_gemini_gateway_error(
        api_key=api_key,
        model=choice.canonical_model,
        reasoning_effort=effort,
        useragent=useragent,
        session_id=gemini_session_id(body),
        error_code=exc.code,
        error_message=exc.message,
        status_code=exc.status_code,
    )


async def resolve_gemini_background_choice(
    *,
    headroom_cache: GeminiWeeklyHeadroomCache,
    api_key: ApiKeyData | None,
    choice: GeminiModel,
    body: dict[str, Any],
    useragent: str | None,
    headers: Mapping[str, str] | None,
) -> tuple[GeminiModel, TrafficClass]:
    is_background = is_gemini_background_request(api_key, headers=headers)
    traffic_class: TrafficClass = TRAFFIC_CLASS_OPPORTUNISTIC if is_background else TRAFFIC_CLASS_FOREGROUND
    if not is_background or choice.auxiliary:
        return choice, traffic_class
    weekly_share = await headroom_cache.get()
    try:
        resolved, downgraded = apply_gemini_background_breaker(
            api_key=api_key,
            choice=choice,
            headers=headers,
            weekly_remaining_share=weekly_share,
        )
    except GeminiGatewayError as exc:
        await log_gemini_breaker_error(api_key=api_key, choice=choice, body=body, useragent=useragent, exc=exc)
        raise
    if downgraded:
        logger.info(
            "gemini_background_downgraded model=%s weekly_remaining_share=%s",
            resolved.canonical_model,
            weekly_share,
        )
    return resolved, traffic_class
