from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone

from cryptography.fernet import InvalidToken
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, AdditionalUsageHistory, UsageHistory
from app.modules.federation.schemas import (
    FederationMirrorAdditionalUsageWindow,
    FederationMirrorUsageWindow,
)

_ADDITIONAL_WINDOW_LOOKBACK = timedelta(days=14)


def coerce_account_status(value: str) -> AccountStatus:
    try:
        return AccountStatus(value)
    except ValueError:
        return AccountStatus.ACTIVE


def has_empty_refresh(account: Account, encryptor: TokenEncryptor) -> bool:
    try:
        return encryptor.decrypt(account.refresh_token_encrypted) == ""
    except (InvalidToken, UnicodeError):
        return False


def expiry_from_ms(expires_at_ms: int | None) -> datetime | None:
    return (
        datetime.fromtimestamp(expires_at_ms / 1000, tz=timezone.utc).replace(tzinfo=None)
        if expires_at_ms is not None
        else None
    )


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


async def load_mirror_quota_snapshots(
    session: AsyncSession,
    account_ids: list[str],
) -> tuple[dict[str, list[FederationMirrorUsageWindow]], dict[str, list[FederationMirrorAdditionalUsageWindow]]]:
    usage_by_account: dict[str, list[FederationMirrorUsageWindow]] = defaultdict(list)
    additional_by_account: dict[str, list[FederationMirrorAdditionalUsageWindow]] = defaultdict(list)
    if not account_ids:
        return usage_by_account, additional_by_account

    latest_usage_ids = (
        select(func.max(UsageHistory.id))
        .where(UsageHistory.account_id.in_(account_ids), UsageHistory.window.is_not(None))
        .group_by(UsageHistory.account_id, UsageHistory.window)
    )
    usage_rows = (await session.scalars(select(UsageHistory).where(UsageHistory.id.in_(latest_usage_ids)))).all()
    for row in usage_rows:
        if row.window is None:
            continue
        usage_by_account[row.account_id].append(
            FederationMirrorUsageWindow(
                window=row.window,
                used_percent=row.used_percent,
                reset_at=row.reset_at,
                window_minutes=row.window_minutes,
                recorded_at=row.recorded_at,
                credits_has=row.credits_has,
                credits_unlimited=row.credits_unlimited,
                credits_balance=row.credits_balance,
            )
        )

    cutoff = utcnow() - _ADDITIONAL_WINDOW_LOOKBACK
    latest_add_ids = (
        select(func.max(AdditionalUsageHistory.id))
        .where(
            AdditionalUsageHistory.account_id.in_(account_ids),
            AdditionalUsageHistory.recorded_at >= cutoff,
        )
        .group_by(
            AdditionalUsageHistory.account_id,
            AdditionalUsageHistory.quota_key,
            AdditionalUsageHistory.window,
        )
    )
    add_rows = (
        await session.scalars(select(AdditionalUsageHistory).where(AdditionalUsageHistory.id.in_(latest_add_ids)))
    ).all()
    for row in add_rows:
        additional_by_account[row.account_id].append(
            FederationMirrorAdditionalUsageWindow(
                limit_name=row.limit_name,
                metered_feature=row.metered_feature,
                quota_key=row.quota_key,
                window=row.window,
                used_percent=row.used_percent,
                reset_at=row.reset_at,
                window_minutes=row.window_minutes,
                recorded_at=row.recorded_at,
            )
        )

    return usage_by_account, additional_by_account


async def sync_mirror_quota_snapshots(
    session: AsyncSession,
    *,
    account_id: str,
    provider: str,
    usage_windows: list[FederationMirrorUsageWindow],
    additional_usage_windows: list[FederationMirrorAdditionalUsageWindow],
) -> bool:
    inserted = False
    if usage_windows:
        existing_rows = (
            await session.execute(
                select(UsageHistory.window, func.max(UsageHistory.recorded_at))
                .where(UsageHistory.account_id == account_id, UsageHistory.window.is_not(None))
                .group_by(UsageHistory.window)
            )
        ).all()
        existing = {window: _naive_utc(recorded_at) for window, recorded_at in existing_rows if recorded_at is not None}
        for item in usage_windows:
            recorded_at = _naive_utc(item.recorded_at)
            prev = existing.get(item.window)
            if prev is not None and recorded_at <= prev:
                continue
            session.add(
                UsageHistory(
                    account_id=account_id,
                    provider=provider,
                    recorded_at=recorded_at,
                    window=item.window,
                    used_percent=item.used_percent,
                    reset_at=item.reset_at,
                    window_minutes=item.window_minutes,
                    credits_has=item.credits_has,
                    credits_unlimited=item.credits_unlimited,
                    credits_balance=item.credits_balance,
                )
            )
            existing[item.window] = recorded_at
            inserted = True

    if additional_usage_windows:
        existing_add_rows = (
            await session.execute(
                select(
                    AdditionalUsageHistory.quota_key,
                    AdditionalUsageHistory.window,
                    func.max(AdditionalUsageHistory.recorded_at),
                )
                .where(AdditionalUsageHistory.account_id == account_id)
                .group_by(AdditionalUsageHistory.quota_key, AdditionalUsageHistory.window)
            )
        ).all()
        existing_add = {
            (quota_key, window): _naive_utc(recorded_at)
            for quota_key, window, recorded_at in existing_add_rows
            if recorded_at is not None
        }
        for item in additional_usage_windows:
            quota_key = item.quota_key or item.limit_name
            recorded_at = _naive_utc(item.recorded_at)
            prev = existing_add.get((quota_key, item.window))
            if prev is not None and recorded_at <= prev:
                continue
            session.add(
                AdditionalUsageHistory(
                    account_id=account_id,
                    quota_key=quota_key,
                    limit_name=item.limit_name,
                    metered_feature=item.metered_feature,
                    window=item.window,
                    used_percent=item.used_percent,
                    reset_at=item.reset_at,
                    window_minutes=item.window_minutes,
                    recorded_at=recorded_at,
                )
            )
            existing_add[(quota_key, item.window)] = recorded_at
            inserted = True

    return inserted
