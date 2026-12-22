from __future__ import annotations

import time

from app.core.balancer.exclusions import drop_excluded
from app.core.balancer.state import DRAIN_PRIMARY_THRESHOLD_PCT, DRAIN_SECONDARY_THRESHOLD_PCT
from app.core.balancer.tiers import reserve_account_ids
from app.core.config.settings import get_settings
from app.core.providers.gemini import GEMINI_PROVIDER_NAME
from app.db.models import Account, UsageHistory
from app.modules.accounts.auth_manager import is_locally_owned
from app.modules.api_keys.service_data import ApiKeyData
from app.modules.proxy.gemini_errors import GeminiGatewayError
from app.modules.proxy.gemini_upstream import GeminiUpstreamError
from app.modules.proxy.gemini_usage_log import gemini_repo_factory, scoped_account_ids
from app.modules.proxy.load_balancer import selectable_accounts
from app.modules.proxy.model_account_filter import filter_accounts_for_model

_STICKY_TTL_SECONDS = 3600.0
_MAX_STICKY_ENTRIES = 4096


def _effective_used_pct(entry: UsageHistory | None, now: float) -> float:
    if entry is None or entry.used_percent is None:
        return 0.0
    if entry.reset_at is not None and entry.reset_at <= now:
        return 0.0
    return max(0.0, min(100.0, float(entry.used_percent)))


def _quota_tier(primary_used: float, secondary_used: float) -> int:
    if secondary_used >= 100.0 or primary_used >= 100.0:
        return 2
    if secondary_used >= DRAIN_SECONDARY_THRESHOLD_PCT or primary_used >= DRAIN_PRIMARY_THRESHOLD_PCT:
        return 1
    return 0


class GeminiAuxiliaryPool:
    def __init__(self) -> None:
        self._holds: dict[tuple[str, str], tuple[float, GeminiUpstreamError]] = {}
        self._last_used: dict[tuple[str, str], float] = {}
        self._sticky: dict[tuple[str, str], tuple[str, float]] = {}

    def _prune_sticky(self, now: float) -> None:
        if len(self._sticky) < _MAX_STICKY_ENTRIES:
            return
        cutoff = now - _STICKY_TTL_SECONDS
        self._sticky = {key: val for key, val in self._sticky.items() if val[1] >= cutoff}
        if len(self._sticky) >= _MAX_STICKY_ENTRIES:
            ordered = sorted(self._sticky.items(), key=lambda item: item[1][1], reverse=True)
            self._sticky = dict(ordered[: _MAX_STICKY_ENTRIES // 2])

    async def select(
        self,
        api_key: ApiKeyData | None,
        model: str,
        excluded: set[str],
        last_error: GeminiGatewayError | None,
        sticky_key: str | None = None,
    ) -> Account:
        settings = get_settings()
        scoped = scoped_account_ids(api_key)
        async with gemini_repo_factory() as repos:
            accounts = selectable_accounts(
                [
                    account
                    for account in await repos.accounts.list_accounts()
                    if account.provider == GEMINI_PROVIDER_NAME
                    and (scoped is None or account.id in scoped)
                    and is_locally_owned(account, settings)
                ]
            )
            accounts = filter_accounts_for_model(accounts, model)
            accounts = drop_excluded(accounts, accounts, model)
            account_ids = [account.id for account in accounts]
            primary_usage = (
                await repos.usage.latest_by_account(window="primary", account_ids=account_ids) if account_ids else {}
            )
            secondary_usage = (
                await repos.usage.latest_by_account(window="secondary", account_ids=account_ids) if account_ids else {}
            )
            now = time.time()
            quota_by_id: dict[str, tuple[int, float, float]] = {}
            for account in accounts:
                pri_used = _effective_used_pct(primary_usage.get(account.id), now)
                sec_used = _effective_used_pct(secondary_usage.get(account.id), now)
                quota_by_id[account.id] = (_quota_tier(pri_used, sec_used), sec_used, pri_used)
                repos.accounts.session.expunge(account)
        self._holds = {key: hold for key, hold in self._holds.items() if hold[0] > now}
        reserve = reserve_account_ids()
        healthy = {
            account.id
            for account in accounts
            if account.id not in excluded and (model, account.id) not in self._holds and quota_by_id[account.id][0] == 0
        }
        if reserve and healthy - reserve:
            accounts = [account for account in accounts if account.id not in reserve]
        if sticky_key:
            pinned = self._sticky.get((model, sticky_key))
            if pinned is not None:
                pinned_id, pinned_at = pinned
                if (
                    now - pinned_at < _STICKY_TTL_SECONDS
                    and pinned_id not in excluded
                    and (model, pinned_id) not in self._holds
                ):
                    for account in accounts:
                        if account.id == pinned_id:
                            tier = quota_by_id[account.id][0]
                            if tier == 0 or (tier == 1 and not healthy):
                                self._sticky[(model, sticky_key)] = (account.id, now)
                                self._last_used[(model, account.id)] = now
                                return account
                            break

        def _sort_key(account: Account) -> tuple[int, float, float, float]:
            tier, sec_used, pri_used = quota_by_id[account.id]
            last_used = self._last_used.get((model, account.id), 0.0)
            if tier == 0:
                return (0, float(int(max(sec_used, pri_used) // 10)), last_used, pri_used)
            return (tier, sec_used, pri_used, last_used)

        soonest: tuple[float, GeminiUpstreamError] | None = None
        for account in sorted(accounts, key=_sort_key):
            if account.id in excluded:
                continue
            key = (model, account.id)
            if hold := self._holds.get(key):
                if soonest is None or hold[0] < soonest[0]:
                    soonest = hold
                continue
            self._last_used[key] = now
            if sticky_key:
                self._prune_sticky(now)
                self._sticky[(model, sticky_key)] = (account.id, now)
            return account
        if last_error is not None:
            raise last_error
        if soonest is not None:
            retry_at, error = soonest
            raise GeminiGatewayError(error.status_code, error.message, code=f"upstream_{error.kind}", retry_at=retry_at)
        raise GeminiGatewayError(503, "No Gemini account is available.", code="no_gemini_account")

    def record_failure(self, account_id: str, model: str, exc: GeminiUpstreamError) -> bool:
        if exc.kind not in ("rate_limit", "quota", "transient"):
            return False
        key = (model, account_id)
        delay = 5 if exc.kind == "transient" else 60
        until = exc.reset_at or time.time() + delay
        previous = self._holds.get(key)
        if previous is None or previous[0] < until:
            self._holds[key] = (until, exc)
        return True
