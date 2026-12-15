from __future__ import annotations

import time
from datetime import datetime, timedelta

from app.core import usage as usage_core
from app.core.usage.types import UsageCostSummary, UsageMetricsSummary, UsageWindowRow
from app.core.utils.time import utcnow
from app.modules.accounts.repository import AccountsRepository
from app.modules.accounts.subscription_status import subscription_usable_accounts
from app.modules.pools.cli_seats import read_seat_accounts, seat_activity
from app.modules.request_logs.repository import RequestLogsRepository
from app.modules.usage.builders import (
    build_usage_history_response,
    build_usage_summary_response,
    build_usage_window_response,
)
from app.modules.usage.mappers import usage_history_to_window_row
from app.modules.usage.repository import UsageRepository
from app.modules.usage.schemas import (
    CallerUsageResponse,
    CallerUsageRow,
    SeatActivity,
    UsageHistoryResponse,
    UsageSummaryResponse,
    UsageWindowResponse,
)

_LOG_METRICS_CACHE_TTL_SECONDS = 60.0
_LOG_METRICS_CACHE: dict[
    tuple[str, int, tuple[str, ...]],
    tuple[float, UsageMetricsSummary, UsageCostSummary],
] = {}


class UsageService:
    def __init__(
        self,
        usage_repo: UsageRepository,
        logs_repo: RequestLogsRepository,
        accounts_repo: AccountsRepository,
    ) -> None:
        self._usage_repo = usage_repo
        self._logs_repo = logs_repo
        self._accounts_repo = accounts_repo

    async def get_usage_summary(self, provider: str | None = None) -> UsageSummaryResponse:
        now = utcnow()
        accounts = subscription_usable_accounts(await self._accounts_repo.list_accounts())
        if provider:
            accounts = [account for account in accounts if account.provider.lower() == provider.lower()]
        account_ids = {account.id for account in accounts}

        latest = await self._latest_usage_rows(("primary", "secondary", "monthly"), account_ids)
        primary_rows, secondary_rows = usage_core.normalize_weekly_only_rows(
            latest["primary"],
            latest["secondary"],
        )

        secondary_minutes = usage_core.resolve_window_minutes("secondary", secondary_rows)
        metrics_override: UsageMetricsSummary | None = None
        cost_override: UsageCostSummary | None = None
        if secondary_minutes:
            metrics_override, cost_override = await self._log_window_metrics(
                now=now,
                secondary_minutes=secondary_minutes,
                account_ids=account_ids,
                provider=provider,
            )
        response = build_usage_summary_response(
            accounts=accounts,
            primary_rows=primary_rows,
            secondary_rows=secondary_rows,
            monthly_rows=latest["monthly"],
            logs_secondary=[],
            metrics_override=metrics_override,
            cost_override=cost_override,
        )
        seats = read_seat_accounts()
        members = [account for account in seats.accounts if not provider or account.vendor == provider.lower()]
        activity = seat_activity(members, now)
        payload = activity.model_dump(exclude={"models"})
        payload["models"] = [{"model": item.model, "runs": item.runs} for item in activity.models]
        return response.model_copy(
            update={"provider": provider, "seat_activity": SeatActivity(**payload) if members else None}
        )

    async def _log_window_metrics(
        self,
        *,
        now: datetime,
        secondary_minutes: int,
        account_ids: set[str],
        provider: str | None,
    ) -> tuple[UsageMetricsSummary, UsageCostSummary]:

        cache_key = (provider or "", secondary_minutes, tuple(sorted(account_ids)))
        mono_now = time.monotonic()
        cached = _LOG_METRICS_CACHE.get(cache_key)
        if cached is not None and mono_now - cached[0] < _LOG_METRICS_CACHE_TTL_SECONDS:
            return cached[1], cached[2]

        since = now - timedelta(minutes=secondary_minutes)
        metrics, cost = await self._logs_repo.aggregate_usage_window(
            since,
            account_ids=account_ids,
            include_unattributed=not bool(provider),
        )
        for key in [k for k, v in _LOG_METRICS_CACHE.items() if mono_now - v[0] >= _LOG_METRICS_CACHE_TTL_SECONDS]:
            _LOG_METRICS_CACHE.pop(key, None)
        _LOG_METRICS_CACHE[cache_key] = (mono_now, metrics, cost)
        return metrics, cost

    async def get_usage_callers(self, hours: int) -> CallerUsageResponse:
        now = utcnow()
        accounts = subscription_usable_accounts(await self._accounts_repo.list_accounts())
        rows = await self._logs_repo.aggregate_callers_window(
            now - timedelta(hours=hours), now, account_ids={account.id for account in accounts}
        )
        return CallerUsageResponse(
            window_hours=hours,
            callers=[
                CallerUsageRow(
                    caller_user=user,
                    caller_machine=machine,
                    requests=requests,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cost_usd=cost_usd,
                    unpriced_requests=unpriced_requests,
                    unpriced_tokens=unpriced_tokens,
                )
                for user, machine, requests, input_tokens, output_tokens, cost_usd, unpriced_requests, unpriced_tokens in rows
            ],
        )

    async def get_usage_history(self, hours: int) -> UsageHistoryResponse:
        now = utcnow()
        since = now - timedelta(hours=hours)
        accounts = subscription_usable_accounts(await self._accounts_repo.list_accounts())
        account_ids = {account.id for account in accounts}
        usage_rows = _usage_rows_for_accounts(
            [row.to_window_row() for row in await self._usage_repo.aggregate_since(since, window="primary")],
            account_ids,
        )

        return build_usage_history_response(
            hours=hours,
            usage_rows=usage_rows,
            accounts=accounts,
            window="primary",
        )

    async def get_usage_window(self, window: str) -> UsageWindowResponse:
        window_key = (window or "").lower()
        if window_key not in {"primary", "secondary"}:
            raise ValueError("window must be 'primary' or 'secondary'")
        accounts = subscription_usable_accounts(await self._accounts_repo.list_accounts())
        account_ids = {account.id for account in accounts}
        latest = await self._latest_usage_rows(("primary", "secondary"), account_ids)
        primary_rows, secondary_rows = usage_core.normalize_weekly_only_rows(
            latest["primary"],
            latest["secondary"],
        )
        usage_rows = primary_rows if window_key == "primary" else secondary_rows
        window_minutes = usage_core.resolve_window_minutes(window_key, usage_rows)
        return build_usage_window_response(
            window_key=window_key,
            window_minutes=window_minutes,
            usage_rows=usage_rows,
            accounts=accounts,
        )

    async def _latest_usage_rows(
        self, windows: tuple[str, ...], account_ids: set[str]
    ) -> dict[str, list[UsageWindowRow]]:
        latest = await self._usage_repo.latest_by_window(windows)
        return {
            window: [usage_history_to_window_row(entry) for key, entry in entries.items() if key in account_ids]
            for window, entries in latest.items()
        }


def _usage_rows_for_accounts(rows: list[UsageWindowRow], account_ids: set[str]) -> list[UsageWindowRow]:
    return [row for row in rows if row.account_id in account_ids]
