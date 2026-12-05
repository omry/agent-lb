from __future__ import annotations

from collections.abc import Collection
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.usage.types import BucketModelAggregate, RequestActivityAggregate
from app.db.models import Account, AdditionalUsageHistory, DashboardSettings, UsageHistory
from app.db.request_models import AccountLimitWarmup, RequestLog
from app.modules.accounts.repository import AccountsRepository
from app.modules.limit_warmup.repository import LimitWarmupRepository
from app.modules.request_logs.repository import RequestLogsRepository
from app.modules.settings.repository import SettingsRepository
from app.modules.usage.repository import AdditionalUsageRepository, UsageRepository
from app.modules.usage.sqlite_history import UsageHistorySnapshot


class DashboardRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._accounts_repo = AccountsRepository(session)
        self._usage_repo = UsageRepository(session)
        self._logs_repo = RequestLogsRepository(session)
        self._additional_usage_repo = AdditionalUsageRepository(session)
        self._limit_warmup_repo = LimitWarmupRepository(session)
        self._settings_repo = SettingsRepository(session)

    async def list_accounts(self) -> list[Account]:
        return await self._accounts_repo.list_accounts()

    async def latest_usage_by_account(self, window: str) -> dict[str, UsageHistory]:
        return await self._usage_repo.latest_by_account(window=window)

    async def bulk_usage_history_since(
        self,
        account_ids: list[str],
        window: str,
        since: datetime,
    ) -> dict[str, list[UsageHistorySnapshot]]:
        return await self._usage_repo.bulk_history_since(account_ids, window, since)

    async def latest_window_minutes(self, window: str) -> int | None:
        return await self._usage_repo.latest_window_minutes(window)

    async def list_logs_since(self, since: datetime) -> list[RequestLog]:
        return await self._logs_repo.list_since(since)

    async def aggregate_logs_by_bucket(
        self,
        since: datetime,
        bucket_seconds: int = 21600,
        *,
        exclude_canceled_subscription_accounts: bool = False,
    ) -> list[BucketModelAggregate]:
        return await self._logs_repo.aggregate_by_bucket(
            since,
            bucket_seconds,
            exclude_canceled_subscription_accounts=exclude_canceled_subscription_accounts,
        )

    async def aggregate_activity_since(
        self,
        since: datetime,
        *,
        exclude_canceled_subscription_accounts: bool = False,
    ) -> RequestActivityAggregate:
        return await self._logs_repo.aggregate_activity_since(
            since,
            exclude_canceled_subscription_accounts=exclude_canceled_subscription_accounts,
        )

    async def top_error_since(
        self,
        since: datetime,
        *,
        exclude_canceled_subscription_accounts: bool = False,
    ) -> str | None:
        return await self._logs_repo.top_error_since(
            since,
            exclude_canceled_subscription_accounts=exclude_canceled_subscription_accounts,
        )

    async def latest_additional_usage_by_account(
        self,
        quota_key: str,
        window: str,
        *,
        account_ids: Collection[str] | None = None,
    ) -> dict[str, AdditionalUsageHistory]:
        return await self._additional_usage_repo.latest_by_account(
            quota_key,
            window,
            account_ids=account_ids,
        )

    async def latest_additional_recorded_at(self) -> datetime | None:
        return await self._additional_usage_repo.latest_recorded_at()

    async def latest_limit_warmups_by_account(self, account_ids: list[str]) -> dict[str, AccountLimitWarmup]:
        return await self._limit_warmup_repo.latest_by_account(account_ids)

    async def get_settings(self) -> DashboardSettings:
        return await self._settings_repo.get_or_create()
