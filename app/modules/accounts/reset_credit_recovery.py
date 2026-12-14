from __future__ import annotations

from datetime import datetime
from typing import cast

from app.core import usage as usage_core
from app.core.claude_reset_week import FULL_PERCENT
from app.core.usage.quota import apply_usage_quota
from app.core.utils.time import naive_utc_to_epoch, to_utc_naive, utcnow
from app.db.models import Account, AccountStatus
from app.modules.accounts.repository import AccountsRepository
from app.modules.accounts.service_caches import invalidate_additional_quotas_cache
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.usage.refresh_ports import AdditionalUsageRepositoryPort
from app.modules.usage.repository import AdditionalUsageRepository, UsageRepository
from app.modules.usage.updater import UsageUpdater

_FABLE_SCOPED_WEEKLY_QUOTA_KEY = "anthropic_fable_scoped_weekly"
_FABLE_SCOPED_WEEKLY_WINDOW = "primary"
_FABLE_SCOPED_FRESH_SECONDS = 21600
_FABLE_COOLDOWN_KEYS = (
    ("anthropic_top", "anthropic_messages"),
    ("anthropic_top_thinking", "anthropic_messages"),
    ("anthropic_fable_access", "anthropic_fable_probe"),
)
_FULL_ANTHROPIC_COOLDOWN_KEYS = _FABLE_COOLDOWN_KEYS + (
    ("anthropic_opus", "anthropic_messages"),
    ("anthropic_opus_thinking", "anthropic_messages"),
    ("anthropic_standard", "anthropic_messages"),
    ("anthropic_seat", "anthropic_messages"),
)


async def latest_fable_scoped_weekly_percent(
    account_id: str,
    additional_usage_repo: AdditionalUsageRepository | AdditionalUsageRepositoryPort | None,
    *,
    now: datetime | None = None,
) -> float | None:
    if additional_usage_repo is None:
        return None
    repo = cast(AdditionalUsageRepository, additional_usage_repo)
    rows = await repo.latest_by_account(
        _FABLE_SCOPED_WEEKLY_QUOTA_KEY,
        _FABLE_SCOPED_WEEKLY_WINDOW,
        account_ids=[account_id],
    )
    entry = rows.get(account_id)
    if entry is None:
        return None
    now_epoch = naive_utc_to_epoch(to_utc_naive(now) if now is not None else utcnow())
    recorded_epoch = naive_utc_to_epoch(to_utc_naive(entry.recorded_at))
    if now_epoch - recorded_epoch >= _FABLE_SCOPED_FRESH_SECONDS:
        return None
    used = float(entry.used_percent)
    if used >= 100.0 and entry.reset_at is not None and entry.reset_at <= now_epoch:
        return 0.0
    return used


async def anthropic_reset_usage_blocker(
    account_id: str,
    *,
    fable_only: bool,
    secondary_before: float | None,
    additional_usage_repo: AdditionalUsageRepository | AdditionalUsageRepositoryPort | None,
    now: datetime | None = None,
) -> str | None:
    if fable_only:
        fable_before = await latest_fable_scoped_weekly_percent(
            account_id,
            additional_usage_repo,
            now=now,
        )
        if fable_before is None and secondary_before is not None and secondary_before >= FULL_PERCENT:
            fable_before = secondary_before
        if fable_before is None or fable_before < FULL_PERCENT:
            shown = "unread" if fable_before is None else f"{fable_before:g}%"
            return (
                f"A Fable Claude reset needs the account's Fable week at {FULL_PERCENT:g}% used or more; it is {shown}"
            )
        return None
    if secondary_before is None or secondary_before < FULL_PERCENT:
        shown = "unread" if secondary_before is None else f"{secondary_before:g}%"
        return f"A Claude reset needs the account's week at {FULL_PERCENT:g}% used or more; it is {shown}"
    return None


async def clear_recovered_anthropic_quota_cooldowns(
    account_id: str,
    additional_usage_repo: AdditionalUsageRepository | AdditionalUsageRepositoryPort | None,
    *,
    fable_only: bool = False,
) -> None:
    if additional_usage_repo is None:
        return
    repo = cast(AdditionalUsageRepository, additional_usage_repo)
    keys = _FABLE_COOLDOWN_KEYS if fable_only else _FULL_ANTHROPIC_COOLDOWN_KEYS
    for quota_key, metered_feature in keys:
        rows = await repo.latest_by_account(quota_key, "primary", account_ids=[account_id])
        entry = rows.get(account_id)
        if entry is not None and float(entry.used_percent) >= 100.0:
            await repo.clear_cooldown_if_latest(
                account_id,
                quota_key,
                "primary",
                entry.id,
                metered_feature=metered_feature,
            )
    invalidate_additional_quotas_cache()
    get_account_selection_cache().invalidate()


async def clear_recovered_anthropic_state(
    account_id: str,
    repo: AccountsRepository,
    additional_usage_repo: AdditionalUsageRepository | AdditionalUsageRepositoryPort | None,
    *,
    fable_only: bool = False,
) -> None:
    await clear_recovered_reset_cooldown(account_id, repo)
    await clear_recovered_anthropic_quota_cooldowns(
        account_id,
        additional_usage_repo,
        fable_only=fable_only,
    )


async def refresh_standard_capacity(
    account: Account,
    updater: UsageUpdater,
    usage_repo: UsageRepository,
) -> bool | None:
    started = utcnow()
    if not await updater.force_refresh(account):
        return None
    primary = await usage_repo.latest_entry_for_account(account.id, window="primary")
    secondary = await usage_repo.latest_entry_for_account(account.id, window="secondary")
    monthly = await usage_repo.latest_entry_for_account(account.id, window="monthly")
    if monthly is not None and usage_core.capacity_for_plan(account.plan_type, "monthly") is not None:
        secondary = monthly
    if primary is not None and usage_core.should_use_weekly_primary(primary, secondary):
        secondary, primary = primary, None
    if usage_core.capacity_for_plan(account.plan_type, "primary") == 0:
        primary = None
    if secondary is None:
        return None
    if any(to_utc_naive(row.recorded_at) < started for row in (primary, secondary) if row is not None):
        return None
    credits = next(
        (
            row
            for row in (primary, secondary)
            if row is not None
            and any(value is not None for value in (row.credits_has, row.credits_unlimited, row.credits_balance))
        ),
        secondary,
    )
    status, _, _ = apply_usage_quota(
        status=AccountStatus.ACTIVE,
        primary_used=primary.used_percent if primary else None,
        primary_reset=primary.reset_at if primary else None,
        primary_window_minutes=primary.window_minutes if primary else None,
        runtime_reset=None,
        secondary_used=secondary.used_percent,
        secondary_reset=secondary.reset_at,
        credits_has=credits.credits_has,
        credits_unlimited=credits.credits_unlimited,
        credits_balance=credits.credits_balance,
    )
    return status == AccountStatus.ACTIVE


async def capacity_recorded_since(account_id: str, usage_repo: UsageRepository, since: datetime) -> bool:
    cutoff = to_utc_naive(since)
    readings = [
        await usage_repo.latest_entry_for_account(account_id, window=window) for window in ("primary", "secondary")
    ]
    secondary = readings[1]
    if secondary is None or to_utc_naive(secondary.recorded_at) <= cutoff:
        return False
    return all(
        row.used_percent < 100.0 for row in readings if row is not None and to_utc_naive(row.recorded_at) > cutoff
    )


async def clear_recovered_reset_cooldown(account_id: str, repo: AccountsRepository) -> None:
    current = await repo.reload_by_id(account_id)
    if current is None or current.status not in (
        AccountStatus.ACTIVE,
        AccountStatus.RATE_LIMITED,
        AccountStatus.QUOTA_EXCEEDED,
    ):
        return
    await repo.update_status_if_current(
        account_id,
        AccountStatus.ACTIVE,
        None,
        None,
        blocked_at=None,
        expected_status=current.status,
        expected_deactivation_reason=current.deactivation_reason,
        expected_reset_at=current.reset_at,
        expected_blocked_at=current.blocked_at,
    )
    get_account_selection_cache().invalidate()
