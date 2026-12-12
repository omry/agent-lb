from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.core.providers import ANTHROPIC_PROVIDER_NAME, OPENAI_PROVIDER_NAME, normalize_provider_name
from app.core.routing_table import read_routing_table
from app.core.utils.time import utcnow
from app.db.models import AccountStatus
from app.modules.accounts.health import OWNER_STALE_PROBLEM_CODES
from app.modules.accounts.schemas import AccountSummary
from app.modules.accounts.service import AccountsService
from app.modules.accounts.subscription_status import CANCELED_SUBSCRIPTION_STATUS, normalize_subscription_status
from app.modules.pools.cli_seats import cli_seat_pools, cursor_budget_pools, read_seat_accounts
from app.modules.pools.gemini_quota import gemini_pool
from app.modules.pools.grok_weekly import grok_pool
from app.modules.pools.schemas import (
    POOL_SOURCE_SCOPED_MARKER,
    POOL_SOURCE_WEEKLY_HEURISTIC,
    POOL_STATUS_EXHAUSTED,
    POOL_STATUS_LOW,
    POOL_STATUS_OK,
    PoolRefill,
    PoolsResponse,
    PoolSummary,
)
from app.modules.request_logs.repository import RequestLogsRepository

GLM_POOL_PROVIDER = "glm"
KIMI_POOL_PROVIDER = "kimi"
ABLITERATION_POOL_PROVIDER = "abliteration"


_OK_HEADROOM_PERCENT = 25.0
_LOW_HEADROOM_PERCENT = 5.0


_UNROUTABLE_STATUSES = frozenset(
    {
        AccountStatus.PAUSED.value,
        AccountStatus.REAUTH_REQUIRED.value,
        AccountStatus.DEACTIVATED.value,
    }
)
_LIMITED_STATUSES = frozenset({AccountStatus.RATE_LIMITED.value, AccountStatus.QUOTA_EXCEEDED.value})


@dataclass(frozen=True, slots=True)
class _Candidate:
    remaining_percent: float
    reset_at: datetime | None


def is_owner_push_rejected(summary: AccountSummary) -> bool:
    return any(problem.code == "owner_push_rejected" for problem in summary.problems)


def is_owner_stale(summary: AccountSummary) -> bool:
    return summary.owner_stale or any(problem.code in OWNER_STALE_PROBLEM_CODES for problem in summary.problems)


def is_pool_usable(summary: AccountSummary) -> bool:
    if is_owner_stale(summary):
        return False
    if normalize_subscription_status(summary.subscription.status if summary.subscription else None) == (
        CANCELED_SUBSCRIPTION_STATUS
    ):
        return False
    return summary.status not in _UNROUTABLE_STATUSES


def _secondary_remaining(summary: AccountSummary) -> float:

    remaining = summary.usage.secondary_remaining_percent if summary.usage else None
    return 100.0 if remaining is None else float(remaining)


def _primary_remaining(summary: AccountSummary) -> float:

    remaining = summary.usage.primary_remaining_percent if summary.usage else None
    return 100.0 if remaining is None else float(remaining)


def _available_now(summary: AccountSummary, window_remaining: float) -> float:

    if summary.status in _LIMITED_STATUSES:
        return 0.0
    return min(window_remaining, _primary_remaining(summary))


def _by_provider(summaries: list[AccountSummary], provider: str) -> list[AccountSummary]:
    return [summary for summary in summaries if normalize_provider_name(summary.provider) == provider]


def _status_for(headroom_percent: float | None) -> str:
    if headroom_percent is None:
        return POOL_STATUS_EXHAUSTED
    if headroom_percent >= _OK_HEADROOM_PERCENT:
        return POOL_STATUS_OK
    if headroom_percent >= _LOW_HEADROOM_PERCENT:
        return POOL_STATUS_LOW
    return POOL_STATUS_EXHAUSTED


def _five_hour_fields(summaries: list[AccountSummary]) -> tuple[float | None, datetime | None]:
    now = datetime.now(timezone.utc)
    readings = [
        summary
        for summary in summaries
        if summary.status == AccountStatus.ACTIVE.value
        and is_pool_usable(summary)
        and summary.window_minutes_primary == 300
        and summary.usage is not None
        and summary.usage.primary_remaining_percent is not None
    ]
    resets = [
        reset
        for summary in readings
        if (reset := summary.reset_at_primary) is not None
        and (reset if reset.tzinfo else reset.replace(tzinfo=timezone.utc)) > now
    ]
    return (
        max((float(summary.usage.primary_remaining_percent) for summary in readings), default=None),
        min(resets, key=lambda reset: reset if reset.tzinfo else reset.replace(tzinfo=timezone.utc))
        if resets
        else None,
    )


def _auth_health(
    summaries: list[AccountSummary],
    eligible_accounts: int,
    existing_reason: str | None = None,
) -> dict[str, object]:
    reauth_required = sum(1 for summary in summaries if summary.status == AccountStatus.REAUTH_REQUIRED.value)
    owner_push_rejected = sum(1 for summary in summaries if is_owner_push_rejected(summary))
    owner_stale = sum(1 for summary in summaries if is_owner_stale(summary) and not is_owner_push_rejected(summary))
    rate_limited = sum(1 for summary in summaries if summary.status in _LIMITED_STATUSES)
    reason = existing_reason
    if reason is None and eligible_accounts == 0 and summaries:
        if reauth_required > 0:
            reason = "reauth_required"
        elif owner_push_rejected > 0:
            reason = "owner_push_rejected"
        elif owner_stale > 0:
            reason = "owner_stale"
        elif rate_limited > 0:
            reason = "rate_limited"
    return {
        "reauth_required_accounts": reauth_required,
        "rate_limited_accounts": rate_limited,
        "auth_healthy": len(summaries) > 0
        and (eligible_accounts > 0 or (reauth_required == 0 and owner_push_rejected == 0 and owner_stale == 0)),
        "unavailable_reason": reason,
    }


def _pool(
    *,
    pool_id: str,
    provider: str,
    kind: str,
    accounts: int,
    candidates: list[_Candidate],
    eligible_accounts: int | None = None,
    source: str | None = None,
) -> PoolSummary:
    best = max(candidates, key=lambda candidate: candidate.remaining_percent, default=None)
    headroom_percent = best.remaining_percent if best is not None else None
    aggregate = sum(candidate.remaining_percent for candidate in candidates) / len(candidates) if candidates else None
    return PoolSummary(
        id=pool_id,
        provider=provider,
        kind=kind,
        accounts=accounts,
        eligible_accounts=(
            sum(1 for candidate in candidates if candidate.remaining_percent > 0.0)
            if eligible_accounts is None
            else eligible_accounts
        ),
        headroom_percent=headroom_percent,
        aggregate_remaining_percent=aggregate,
        reset_at=best.reset_at if best is not None else None,
        status=_status_for(headroom_percent),
        source=source,
    )


def _fable_pool(anthropic: list[AccountSummary]) -> PoolSummary:

    saw_fresh_marker = any(
        summary.fable_scoped_weekly is not None and summary.fable_scoped_weekly.fresh for summary in anthropic
    )
    candidates: list[_Candidate] = []
    for summary in anthropic:
        if not is_pool_usable(summary):
            continue
        marker = summary.fable_scoped_weekly
        if marker is not None and marker.fresh:
            candidates.append(
                _Candidate(
                    remaining_percent=_available_now(summary, max(0.0, 100.0 - float(marker.used_percent))),
                    reset_at=marker.reset_at or summary.reset_at_secondary,
                )
            )
            continue
        candidates.append(
            _Candidate(
                remaining_percent=_available_now(summary, _secondary_remaining(summary)),
                reset_at=summary.reset_at_secondary,
            )
        )
    eligible_accounts = sum(
        1
        for summary in anthropic
        if is_pool_usable(summary)
        and summary.fable_eligible is True
        and summary.status not in _LIMITED_STATUSES
        and _primary_remaining(summary) > 0.0
    )
    pool = _pool(
        pool_id="anthropic-fable",
        provider=ANTHROPIC_PROVIDER_NAME,
        kind="fable_scoped",
        accounts=len(anthropic),
        candidates=candidates,
        eligible_accounts=eligible_accounts,
        source=POOL_SOURCE_SCOPED_MARKER if saw_fresh_marker else POOL_SOURCE_WEEKLY_HEURISTIC,
    )
    remaining, reset = _five_hour_fields(anthropic)
    return pool.model_copy(
        update={
            "five_hour_remaining_percent": remaining,
            "five_hour_reset_at": reset,
            "window_label": "week",
            **_auth_health(anthropic, pool.eligible_accounts, pool.unavailable_reason),
        }
    )


def _weekly_refills(summaries: list[AccountSummary], now: datetime) -> list[PoolRefill]:
    resets = []
    for summary in summaries:
        stamp = summary.reset_at_secondary
        if not is_pool_usable(summary) or stamp is None:
            continue
        stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
        if stamp > now:
            resets.append((stamp, _secondary_remaining(summary)))
    cohorts: list[PoolRefill] = []
    for stamp, remaining in sorted(resets):
        if not cohorts or (stamp - cohorts[-1].at).total_seconds() > 3600:
            cohorts.append(PoolRefill(at=stamp, accounts=0, remaining_percent=0.0))
        cohorts[-1].accounts += 1
        cohorts[-1].remaining_percent = round(cohorts[-1].remaining_percent + remaining, 1)
    return cohorts


def _weekly_pool(
    summaries: list[AccountSummary],
    *,
    pool_id: str,
    provider: str,
    now: datetime,
) -> PoolSummary:
    candidates = [
        _Candidate(
            remaining_percent=_available_now(summary, _secondary_remaining(summary)),
            reset_at=summary.reset_at_secondary,
        )
        for summary in summaries
        if is_pool_usable(summary)
    ]
    pool = _pool(
        pool_id=pool_id,
        provider=provider,
        kind="weekly",
        accounts=len(summaries),
        candidates=candidates,
    )
    remaining, reset = _five_hour_fields(summaries) if provider == ANTHROPIC_PROVIDER_NAME else (None, None)
    health = _auth_health(summaries, pool.eligible_accounts, pool.unavailable_reason)
    pool = pool.model_copy(
        update={
            "five_hour_remaining_percent": remaining,
            "five_hour_reset_at": reset,
            "window_label": "week",
            **health,
        }
    )
    usable = [summary for summary in summaries if is_pool_usable(summary)]
    if not usable:
        return pool.model_copy(update={"refills": []})
    resets = [summary.reset_at_secondary for summary in usable if summary.reset_at_secondary is not None]
    return pool.model_copy(
        update={
            "refills": _weekly_refills(usable, now),
            "weekly_empty_accounts": sum(_secondary_remaining(summary) <= 0 for summary in usable),
            "weekly_remaining_percent": sum(_secondary_remaining(summary) for summary in usable) / len(usable),
            "weekly_reset_at": min(resets) if resets else None,
        }
    )


def _primary_window_pool(
    summaries: list[AccountSummary],
    *,
    pool_id: str,
    provider: str,
) -> PoolSummary:
    candidates = [
        _Candidate(
            remaining_percent=_available_now(summary, _primary_remaining(summary)),
            reset_at=summary.reset_at_primary,
        )
        for summary in summaries
        if is_pool_usable(summary)
    ]
    pool = _pool(
        pool_id=pool_id,
        provider=provider,
        kind="weekly",
        accounts=len(summaries),
        candidates=candidates,
    )
    if not candidates and any(
        summary.status == AccountStatus.PAUSED.value
        and (summary.deactivation_reason or "").startswith("balance_exhausted:")
        for summary in summaries
    ):
        pool = pool.model_copy(update={"unavailable_reason": "no balance"})

    remaining, reset = _five_hour_fields(summaries)
    return pool.model_copy(
        update={
            "five_hour_remaining_percent": remaining,
            "five_hour_reset_at": reset,
            **_auth_health(summaries, pool.eligible_accounts, pool.unavailable_reason),
        }
    )


def build_pools(summaries: list[AccountSummary], *, generated_at: datetime | None = None) -> PoolsResponse:

    anthropic = _by_provider(summaries, ANTHROPIC_PROVIDER_NAME)
    now = generated_at or utcnow()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return PoolsResponse(
        generated_at=now,
        pools=[
            _fable_pool(anthropic),
            _weekly_pool(anthropic, pool_id="anthropic-general", provider=ANTHROPIC_PROVIDER_NAME, now=now),
            _weekly_pool(
                _by_provider(summaries, OPENAI_PROVIDER_NAME),
                pool_id="openai-codex",
                provider=OPENAI_PROVIDER_NAME,
                now=now,
            ),
            _primary_window_pool(
                _by_provider(summaries, KIMI_POOL_PROVIDER),
                pool_id="kimi",
                provider=KIMI_POOL_PROVIDER,
            ),
            _primary_window_pool(
                _by_provider(summaries, GLM_POOL_PROVIDER),
                pool_id="glm",
                provider=GLM_POOL_PROVIDER,
            ),
            _primary_window_pool(
                _by_provider(summaries, ABLITERATION_POOL_PROVIDER),
                pool_id="abliteration",
                provider=ABLITERATION_POOL_PROVIDER,
            ),
        ],
    )


class PoolsService:
    def __init__(self, accounts_service: AccountsService, request_logs: RequestLogsRepository) -> None:
        self._accounts_service = accounts_service
        self._request_logs = request_logs

    async def get_pools(self, *, summaries: list[AccountSummary] | None = None) -> PoolsResponse:

        if summaries is None:
            summaries = await self._accounts_service.list_accounts()
        response = build_pools(summaries)

        seats = read_seat_accounts()
        seat_pools = cli_seat_pools(seats)
        if any(pool.id == "muse" for pool in seat_pools):
            muse_tokens = await self._request_logs.provider_tokens_since("muse", utcnow() - timedelta(hours=24))
            seat_pools = [
                pool.model_copy(update={"observed_tokens": muse_tokens}) if pool.id == "muse" else pool
                for pool in seat_pools
            ]
        config = read_routing_table("pools").get("cli_pools", {})
        budget_pools = cursor_budget_pools(seats, config, now=response.generated_at) if isinstance(config, dict) else []
        cursor_config = config.get("cursor") if isinstance(config, dict) else None
        grouping = cursor_config.get("accounts") if isinstance(cursor_config, dict) else None
        grouping = grouping if isinstance(grouping, dict) else {}
        plans = set()
        for account in seats.accounts:
            if account.vendor != "cursor":
                continue
            entry = grouping.get(account.id)
            plan = entry.get("plan") if isinstance(entry, dict) else None
            plan = plan if isinstance(plan, str) and plan else None
            plans.add(account.plan or plan or account.id)
        grok = grok_pool(now=response.generated_at)
        gemini = gemini_pool(now=response.generated_at)
        extra = [pool for pool in (grok, gemini) if pool]
        all_pools = [*response.pools, *seat_pools, *budget_pools, *extra]
        all_pools = [
            pool.model_copy(update={"plan_count": len(plans)}) if pool.provider == "cursor" else pool
            for pool in all_pools
        ]
        return response.model_copy(update={"pools": all_pools})
