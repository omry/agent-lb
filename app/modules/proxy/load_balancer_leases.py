from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Iterable
from uuid import uuid4

from app.core import usage as usage_core
from app.core.balancer import (
    HEALTH_TIER_PROBING,
    AccountState,
    handle_permanent_failure,
    handle_quota_exceeded,
    handle_rate_limit,
)
from app.core.balancer.types import UpstreamError
from app.core.config.settings import get_settings
from app.db.models import Account, AccountStatus
from app.modules.proxy.account_cache import AccountSelectionCache
from app.modules.proxy.account_lease_policy import (
    record_account_cap_rejection,
    record_account_lease_acquired,
    record_account_lease_released,
    record_account_lease_stale_reclaimed,
    stale_ttl_seconds,
)
from app.modules.proxy.anthropic_rate_limits import KIMI_MONTHLY_LIMIT_REASON
from app.modules.proxy.load_balancer_policy import _normalize_account_routing_policy
from app.modules.proxy.orm_clone import clone_account
from app.modules.proxy.repo_bundle import ProxyRepoFactory
from app.modules.proxy.runtime_state import AccountLease, AccountLeaseKind, RuntimeState
from app.modules.proxy.selection_state_persistence import has_selection_state_changes

if TYPE_CHECKING:
    from app.modules.accounts.repository import AccountsRepository

logger = logging.getLogger(__name__)


class LoadBalancerLeaseMixin:
    _repo_factory: ProxyRepoFactory
    _runtime: dict[str, RuntimeState]
    _runtime_lock: asyncio.Lock
    _account_locks: dict[str, asyncio.Lock]
    _account_locks_registry_lock: asyncio.Lock
    _selection_inputs_cache: AccountSelectionCache

    async def release_account_lease(self, lease: AccountLease | None) -> None:
        if lease is None:
            return
        async with self._runtime_lock:
            self._release_account_lease_locked(lease, reason="explicit")

    async def acquire_account_lease(
        self,
        account_id: str,
        *,
        kind: AccountLeaseKind,
        estimated_tokens: float = 0.0,
    ) -> AccountLease | None:
        async with self._runtime_lock:
            self._reclaim_stale_account_leases_locked()
            runtime = self._runtime.setdefault(account_id, RuntimeState())
            if kind == "response_create":
                cap = get_settings().proxy_account_response_create_limit
                if cap > 0 and runtime.inflight_response_creates >= cap:
                    record_account_cap_rejection("response_create")
                    return None
            else:
                cap = get_settings().proxy_account_stream_limit
                if cap > 0 and runtime.inflight_streams >= cap:
                    record_account_cap_rejection("stream")
                    return None
            return self._acquire_account_lease_locked(
                account_id,
                kind=kind,
                estimated_tokens=estimated_tokens,
            )

    async def account_pressure_snapshot(self, account_id: str) -> tuple[int, int, float]:
        async with self._runtime_lock:
            runtime = self._runtime.get(account_id)
            if runtime is None:
                return 0, 0, 0.0
            return runtime.inflight_response_creates, runtime.inflight_streams, runtime.leased_tokens

    def _acquire_account_lease_locked(
        self,
        account_id: str,
        *,
        kind: AccountLeaseKind,
        estimated_tokens: float,
    ) -> AccountLease:
        runtime = self._runtime.setdefault(account_id, RuntimeState())
        lease = AccountLease(
            lease_id=uuid4().hex,
            account_id=account_id,
            kind=kind,
            acquired_at=time.monotonic(),
            estimated_tokens=max(0.0, estimated_tokens),
        )
        if runtime.leases is None:
            runtime.leases = {}
        runtime.leases[lease.lease_id] = lease
        if kind == "response_create":
            runtime.inflight_response_creates += 1
        else:
            runtime.inflight_streams += 1
        runtime.leased_tokens += lease.estimated_tokens
        runtime.last_selected_at = time.time()
        runtime.version += 1
        record_account_lease_acquired(kind)
        return lease

    def _account_lease_allowed_locked(self, account_id: str, *, kind: AccountLeaseKind) -> bool:
        runtime = self._runtime.setdefault(account_id, RuntimeState())
        if kind == "response_create":
            cap = get_settings().proxy_account_response_create_limit
            return cap <= 0 or runtime.inflight_response_creates < cap
        cap = get_settings().proxy_account_stream_limit
        return cap <= 0 or runtime.inflight_streams < cap

    def _release_account_lease_locked(self, lease: AccountLease, *, reason: str) -> bool:
        runtime = self._runtime.get(lease.account_id)
        if runtime is None or runtime.leases is None:
            return False
        current = runtime.leases.pop(lease.lease_id, None)
        if current is None:
            return False
        if current.kind == "response_create":
            runtime.inflight_response_creates = max(0, runtime.inflight_response_creates - 1)
        else:
            runtime.inflight_streams = max(0, runtime.inflight_streams - 1)
        runtime.leased_tokens = max(0.0, runtime.leased_tokens - current.estimated_tokens)
        runtime.version += 1
        record_account_lease_released(current.kind, reason)
        if reason == "stale":
            record_account_lease_stale_reclaimed(current.kind)
            logger.warning(
                "Reclaimed stale account lease account_id=%s kind=%s age_seconds=%.3f",
                current.account_id,
                current.kind,
                time.monotonic() - current.acquired_at,
            )
        return True

    def _reclaim_stale_account_leases_locked(self) -> None:
        settings = get_settings()
        now = time.monotonic()
        for runtime in self._runtime.values():
            if not runtime.leases:
                continue
            stale = [
                lease
                for lease in runtime.leases.values()
                if now - lease.acquired_at >= stale_ttl_seconds(lease.kind, settings)
            ]
            for lease in stale:
                self._release_account_lease_locked(lease, reason="stale")

    def _prune_runtime(self, accounts: Iterable[Account]) -> None:
        account_ids = {account.id for account in accounts}
        stale_ids = [
            account_id
            for account_id, runtime in self._runtime.items()
            if account_id not in account_ids and not runtime.leases
        ]
        for account_id in stale_ids:
            self._runtime.pop(account_id, None)

    async def _get_account_lock(self, account_id: str) -> asyncio.Lock:
        lock = self._account_locks.get(account_id)
        if lock is not None:
            return lock
        async with self._account_locks_registry_lock:
            lock = self._account_locks.get(account_id)
            if lock is None:
                lock = asyncio.Lock()
                self._account_locks[account_id] = lock
            return lock

    async def mark_rate_limit(self, account: Account, error: UpstreamError) -> None:
        async with await self._get_account_lock(account.id):
            state = self._state_for(account)
            handle_rate_limit(state, error)
            if error.get("monthly_quota"):
                state.deactivation_reason = KIMI_MONTHLY_LIMIT_REASON
            self._sync_runtime_state(account, state)
            async with self._repo_factory() as repos:
                await self._persist_state(repos.accounts, account, state)
            self._selection_inputs_cache.invalidate()

    async def mark_quota_exceeded(self, account: Account, error: UpstreamError) -> None:
        async with await self._get_account_lock(account.id):
            state = self._state_for(account)
            handle_quota_exceeded(state, error)
            self._sync_runtime_state(account, state)
            async with self._repo_factory() as repos:
                await self._persist_state(repos.accounts, account, state)
            self._selection_inputs_cache.invalidate()

    async def mark_permanent_failure(self, account: Account, error_code: str) -> None:
        async with await self._get_account_lock(account.id):
            state = self._state_for(account)
            handle_permanent_failure(state, error_code)
            self._sync_runtime_state(account, state)
            async with self._repo_factory() as repos:
                await self._persist_state(repos.accounts, account, state)
            self._selection_inputs_cache.invalidate()

    async def cool_down(self, account: Account, seconds: float, *, error_rule: bool = False) -> None:
        async with await self._get_account_lock(account.id):
            state = self._state_for(account)
            now = time.time()
            if error_rule:
                state.error_rule_cooldown_until = now + seconds
            else:
                state.error_count += 1
                state.last_error_at = now
                state.cooldown_until = max(state.cooldown_until or 0.0, now + seconds)
            self._sync_runtime_state(account, state)
            self._selection_inputs_cache.invalidate()

    async def record_error(self, account: Account) -> None:
        await self.record_errors(account, 1)

    async def record_errors(self, account: Account, count: int) -> None:
        if count < 1:
            return
        async with await self._get_account_lock(account.id):
            account_snapshot = clone_account(account)
            state = self._state_for(account)
            state.error_count += count
            state.last_error_at = time.time()
            self._sync_runtime_state(account, state)
            runtime = self._runtime.get(account.id)
            if runtime and runtime.health_tier == HEALTH_TIER_PROBING:
                runtime.probe_success_streak = 0
            async with self._repo_factory() as repos:
                await self._persist_state_if_current(repos.accounts, account_snapshot, state)

    async def record_success(self, account: Account) -> None:
        async with await self._get_account_lock(account.id):
            runtime = self._runtime.get(account.id)
            if runtime and runtime.error_count > 0 and time.time() - (runtime.last_error_at or 0) >= 60:
                runtime.error_count = 0
                runtime.last_error_at = None
                runtime.version += 1
            if runtime and runtime.health_tier == HEALTH_TIER_PROBING:
                runtime.probe_success_streak += 1
                runtime.version += 1

    def _state_for(self, account: Account) -> AccountState:
        runtime = self._runtime.setdefault(account.id, RuntimeState())
        routing_policy = _normalize_account_routing_policy(getattr(account, "routing_policy", None))
        return AccountState(
            account_id=account.id,
            status=account.status,
            used_percent=None,
            reset_at=runtime.reset_at,
            primary_reset_at=None,
            blocked_at=float(account.blocked_at) if account.blocked_at is not None else runtime.blocked_at,
            cooldown_until=runtime.cooldown_until,
            error_rule_cooldown_until=runtime.error_rule_cooldown_until,
            secondary_used_percent=None,
            secondary_reset_at=None,
            last_error_at=runtime.last_error_at,
            last_selected_at=runtime.last_selected_at,
            error_count=runtime.error_count,
            deactivation_reason=account.deactivation_reason,
            plan_type=account.plan_type,
            capacity_credits=usage_core.capacity_for_plan(account.plan_type, "secondary"),
            routing_policy=routing_policy,
            ignore_standard_quota=False,
        )

    def _sync_runtime_state(
        self,
        account: Account,
        state: AccountState,
        *,
        selected: bool = False,
        expected_version: int | None = None,
    ) -> bool:
        runtime = self._runtime.setdefault(account.id, RuntimeState())
        if expected_version is not None and runtime.version != expected_version:
            if selected:
                runtime.last_selected_at = time.time()
                runtime.version += 1
            return False
        dirty = False
        if runtime.reset_at != state.reset_at:
            runtime.reset_at = state.reset_at
            dirty = True
        if runtime.cooldown_until != state.cooldown_until:
            runtime.cooldown_until = state.cooldown_until
            dirty = True
        if runtime.error_rule_cooldown_until != state.error_rule_cooldown_until:
            runtime.error_rule_cooldown_until = state.error_rule_cooldown_until
            dirty = True
        if runtime.blocked_at != state.blocked_at:
            runtime.blocked_at = state.blocked_at
            dirty = True
        if runtime.last_error_at != state.last_error_at:
            runtime.last_error_at = state.last_error_at
            dirty = True
        if runtime.error_count != state.error_count:
            runtime.error_count = state.error_count
            dirty = True
        if account.status != state.status:
            dirty = True
        if account.deactivation_reason != state.deactivation_reason:
            dirty = True
        if selected:
            runtime.last_selected_at = time.time()
            dirty = True
        if dirty:
            runtime.version += 1
        return True

    def _sync_request_selection_state(
        self,
        account: Account,
        state: AccountState,
        *,
        selected: bool,
        preserve_quota_state: bool,
    ) -> None:
        if not preserve_quota_state:
            self._sync_runtime_state(account, state, selected=selected)
            return
        if selected:
            runtime = self._runtime.setdefault(account.id, RuntimeState())
            runtime.last_selected_at = time.time()
            runtime.version += 1

    async def _persist_selection_state(
        self,
        accounts_repo: AccountsRepository,
        account_map: dict[str, Account],
        states: list[AccountState],
        *,
        skip_account_ids: frozenset[str] = frozenset(),
    ) -> set[str]:
        stale_account_ids: set[str] = set()
        for state in states:
            if state.ignore_standard_quota or state.account_id in skip_account_ids:
                continue
            account = account_map.get(state.account_id)
            if account is not None:
                persisted = await self._persist_state_if_current(accounts_repo, account, state)
                if not persisted:
                    stale_account_ids.add(account.id)
        return stale_account_ids

    async def _persist_state(
        self,
        accounts_repo: AccountsRepository,
        account: Account,
        state: AccountState,
    ) -> None:
        reset_at_int = int(state.reset_at) if state.reset_at else None
        blocked_at_int = int(state.blocked_at) if state.blocked_at else None
        persisted_status = (
            AccountStatus.EXCHANGE_UNCERTAIN if account.status == AccountStatus.EXCHANGE_UNCERTAIN else state.status
        )
        persisted_reason = (
            account.deactivation_reason
            if persisted_status == AccountStatus.EXCHANGE_UNCERTAIN
            else state.deactivation_reason
        )
        status_changed = account.status != persisted_status
        reason_changed = account.deactivation_reason != persisted_reason
        reset_changed = account.reset_at != reset_at_int
        blocked_changed = account.blocked_at != blocked_at_int
        if status_changed or reason_changed or reset_changed or blocked_changed:
            updated = await accounts_repo.update_status_if_current(
                account.id,
                persisted_status,
                persisted_reason,
                reset_at_int,
                blocked_at=blocked_at_int,
                expected_status=account.status,
                expected_deactivation_reason=account.deactivation_reason,
                expected_reset_at=account.reset_at,
                expected_blocked_at=account.blocked_at,
            )
            if not updated:
                await accounts_repo.reload_by_id(account.id)
                return
            account.status = persisted_status
            account.deactivation_reason = persisted_reason
            account.reset_at = reset_at_int
            account.blocked_at = blocked_at_int

    async def _persist_state_if_current(
        self,
        accounts_repo: AccountsRepository,
        account: Account,
        state: AccountState,
    ) -> bool:
        reset_at_int = int(state.reset_at) if state.reset_at else None
        blocked_at_int = int(state.blocked_at) if state.blocked_at else None
        persisted_status = (
            AccountStatus.EXCHANGE_UNCERTAIN if account.status == AccountStatus.EXCHANGE_UNCERTAIN else state.status
        )
        persisted_reason = (
            account.deactivation_reason
            if persisted_status == AccountStatus.EXCHANGE_UNCERTAIN
            else state.deactivation_reason
        )
        status_changed = account.status != persisted_status
        reason_changed = account.deactivation_reason != persisted_reason
        reset_changed = account.reset_at != reset_at_int
        blocked_changed = account.blocked_at != blocked_at_int
        if status_changed or reason_changed or reset_changed or blocked_changed:
            updated = await accounts_repo.update_status_if_current(
                account.id,
                persisted_status,
                persisted_reason,
                reset_at_int,
                blocked_at=blocked_at_int,
                expected_status=account.status,
                expected_deactivation_reason=account.deactivation_reason,
                expected_reset_at=account.reset_at,
                expected_blocked_at=account.blocked_at,
            )
            if updated:
                account.status = persisted_status
                account.deactivation_reason = persisted_reason
                account.reset_at = reset_at_int
                account.blocked_at = blocked_at_int
                self._selection_inputs_cache.invalidate()
            return updated
        return True

    async def _persist_selection_state_if_changed(
        self,
        account_map: dict[str, Account],
        states: list[AccountState],
        *,
        skip_account_ids: frozenset[str] = frozenset(),
    ) -> set[str]:
        if not has_selection_state_changes(account_map, states, skip_account_ids=skip_account_ids):
            return set()
        async with self._repo_factory() as repos:
            return await self._persist_selection_state(
                repos.accounts,
                account_map,
                states,
                skip_account_ids=skip_account_ids,
            )
