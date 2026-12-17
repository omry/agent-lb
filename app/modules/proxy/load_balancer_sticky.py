from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import replace
from typing import TYPE_CHECKING

from app.core.audit.service import AuditService
from app.core.balancer import (
    ROUTING_POLICY_BURN_FIRST,
    TRAFFIC_CLASS_FOREGROUND,
    AccountState,
    ResetPreferenceWindow,
    RoutingCostsByAccount,
    RoutingStrategy,
    SelectionResult,
    TrafficClass,
    select_account,
)
from app.core.balancer.eligibility import prefer_regular_accounts
from app.core.utils.request_id import get_request_id
from app.db.models import Account, AccountStatus, StickySessionKind
from app.modules.proxy.budget_selection import (
    select_account_preferring_budget_safe,
    state_above_sticky_budget_threshold,
)
from app.modules.proxy.sticky_repository import touch_sticky_session

if TYPE_CHECKING:
    from app.modules.proxy.sticky_repository import StickySessionsRepository

logger = logging.getLogger(__name__)

_STICKY_GRACE_PERIOD_SECONDS = 10.0
_STICKY_EXISTING_UNSET = object()
_RECOVERABLE_STATUSES = frozenset(
    {
        AccountStatus.ACTIVE,
        AccountStatus.RATE_LIMITED,
        AccountStatus.QUOTA_EXCEEDED,
    }
)


class LoadBalancerStickyMixin:
    async def _select_with_stickiness(
        self,
        *,
        states: list[AccountState],
        account_map: dict[str, Account],
        sticky_key: str | None,
        sticky_kind: StickySessionKind | None,
        reallocate_sticky: bool,
        sticky_max_age_seconds: int | None,
        budget_threshold_pct: float = 95.0,
        secondary_budget_threshold_pct: float = 100.0,
        headroom_reallocate: bool = False,
        burn_first_sticky_drain: bool = False,
        hold_sticky_until_exhausted: bool = False,
        prefer_earlier_reset_accounts: bool,
        prefer_earlier_reset_window: ResetPreferenceWindow,
        routing_strategy: RoutingStrategy,
        relative_availability_power: float = 2.0,
        relative_availability_top_k: int = 5,
        sticky_repo: StickySessionsRepository | None,
        routing_costs_by_account_id: RoutingCostsByAccount | None = None,
        sticky_existing_account_id: str | None | object = _STICKY_EXISTING_UNSET,
        traffic_class: TrafficClass = TRAFFIC_CLASS_FOREGROUND,
        allow_personal_fallback: bool = True,
        ignore_standard_quota: bool = False,
    ) -> SelectionResult:
        if not sticky_key or not sticky_repo:
            return select_account_preferring_budget_safe(
                states,
                prefer_earlier_reset=prefer_earlier_reset_accounts,
                prefer_earlier_reset_window=prefer_earlier_reset_window,
                routing_strategy=routing_strategy,
                relative_availability_power=relative_availability_power,
                relative_availability_top_k=relative_availability_top_k,
                budget_threshold_pct=budget_threshold_pct,
                traffic_class=traffic_class,
                allow_personal_fallback=allow_personal_fallback,
                ignore_standard_quota=ignore_standard_quota,
                routing_costs_by_account_id=routing_costs_by_account_id,
            )
        if sticky_kind is None:
            raise ValueError("sticky_kind is required when sticky_key is provided")
        states = prefer_regular_accounts(
            states,
            traffic_class=traffic_class,
            allow_personal_fallback=allow_personal_fallback,
            ignore_standard_quota=ignore_standard_quota,
        )
        sticky_put = getattr(sticky_repo, "put", sticky_repo.upsert)
        if sticky_existing_account_id is _STICKY_EXISTING_UNSET:
            existing = await sticky_repo.get_account_id(
                sticky_key,
                kind=sticky_kind,
                max_age_seconds=sticky_max_age_seconds,
            )
        else:
            existing = sticky_existing_account_id if isinstance(sticky_existing_account_id, str) else None
        persist_fallback = True
        apply_sticky_secondary_budget_threshold = False
        rebind_reason = "other"
        if existing:
            pinned = next((state for state in states if state.account_id == existing), None)
            if pinned is not None:
                now = time.time()
                budget_pressured = (
                    not hold_sticky_until_exhausted
                    and sticky_kind
                    in (
                        StickySessionKind.PROMPT_CACHE,
                        StickySessionKind.STICKY_THREAD,
                        StickySessionKind.CODEX_SESSION,
                    )
                    and routing_strategy not in ("sequential_drain", "reset_drain", "single_account")
                    and pinned.status != AccountStatus.RATE_LIMITED
                    and state_above_sticky_budget_threshold(
                        pinned,
                        budget_threshold_pct,
                        secondary_budget_threshold_pct,
                    )
                )
                rate_limit_far_away = (
                    sticky_kind == StickySessionKind.PROMPT_CACHE
                    and pinned.status == AccountStatus.RATE_LIMITED
                    and pinned.reset_at is not None
                    and pinned.reset_at - now >= 600
                )
                burn_first_reallocate = pinned.routing_policy != ROUTING_POLICY_BURN_FIRST
                burn_first_target_selectable = False
                if burn_first_reallocate:
                    burn_first_candidates = [
                        state for state in states if state.routing_policy == ROUTING_POLICY_BURN_FIRST
                    ]
                    if burn_first_candidates:
                        burn_first = select_account(
                            burn_first_candidates,
                            prefer_earlier_reset=prefer_earlier_reset_accounts,
                            routing_strategy=routing_strategy,
                            allow_backoff_fallback=False,
                            deterministic_probe=True,
                            relative_availability_power=relative_availability_power,
                            relative_availability_top_k=relative_availability_top_k,
                            traffic_class=traffic_class,
                            allow_personal_fallback=allow_personal_fallback,
                            ignore_standard_quota=ignore_standard_quota,
                        )
                        burn_first_target_selectable = burn_first.account is not None
                        burn_first_reallocate = burn_first_target_selectable
                sticky_drain_reallocate = (
                    burn_first_sticky_drain
                    and not hold_sticky_until_exhausted
                    and burn_first_target_selectable
                    and sticky_kind
                    in (
                        StickySessionKind.PROMPT_CACHE,
                        StickySessionKind.STICKY_THREAD,
                        StickySessionKind.CODEX_SESSION,
                    )
                    and routing_strategy not in ("sequential_drain", "reset_drain", "single_account")
                    and pinned.status != AccountStatus.RATE_LIMITED
                )
                proactive_reallocate = (
                    budget_pressured or rate_limit_far_away or sticky_drain_reallocate
                ) and burn_first_reallocate
                headroom_pressure_reallocate = headroom_reallocate and budget_pressured
                if not (proactive_reallocate or headroom_pressure_reallocate):
                    pinned_result = select_account(
                        [pinned],
                        prefer_earlier_reset=prefer_earlier_reset_accounts,
                        prefer_earlier_reset_window=prefer_earlier_reset_window,
                        routing_strategy=routing_strategy,
                        allow_backoff_fallback=False,
                        relative_availability_power=relative_availability_power,
                        relative_availability_top_k=relative_availability_top_k,
                        traffic_class=traffic_class,
                        allow_personal_fallback=allow_personal_fallback,
                        ignore_standard_quota=ignore_standard_quota,
                        routing_costs=routing_costs_by_account_id,
                    )
                    if pinned_result.account is not None:
                        await touch_sticky_session(
                            sticky_repo,
                            sticky_key,
                            pinned.account_id,
                            kind=sticky_kind,
                            max_age_seconds=sticky_max_age_seconds,
                        )
                        return pinned_result
                else:
                    if budget_pressured:
                        apply_sticky_secondary_budget_threshold = True
                        pool_best = select_account_preferring_budget_safe(
                            states,
                            prefer_earlier_reset=prefer_earlier_reset_accounts,
                            prefer_earlier_reset_window=prefer_earlier_reset_window,
                            routing_strategy=routing_strategy,
                            relative_availability_power=relative_availability_power,
                            relative_availability_top_k=relative_availability_top_k,
                            deterministic_probe=True,
                            budget_threshold_pct=budget_threshold_pct,
                            secondary_budget_threshold_pct=secondary_budget_threshold_pct,
                            apply_secondary_budget_threshold=True,
                            traffic_class=traffic_class,
                            allow_personal_fallback=allow_personal_fallback,
                            ignore_standard_quota=ignore_standard_quota,
                            routing_costs_by_account_id=routing_costs_by_account_id,
                        )
                        pool_also_exhausted = pool_best.account is not None and (
                            pool_best.account.account_id == pinned.account_id
                            or state_above_sticky_budget_threshold(
                                pool_best.account,
                                budget_threshold_pct,
                                secondary_budget_threshold_pct,
                            )
                        )
                        if pool_also_exhausted:
                            pinned_result = select_account(
                                [pinned],
                                prefer_earlier_reset=prefer_earlier_reset_accounts,
                                prefer_earlier_reset_window=prefer_earlier_reset_window,
                                routing_strategy=routing_strategy,
                                allow_backoff_fallback=False,
                                relative_availability_power=relative_availability_power,
                                relative_availability_top_k=relative_availability_top_k,
                                traffic_class=traffic_class,
                                allow_personal_fallback=allow_personal_fallback,
                                ignore_standard_quota=ignore_standard_quota,
                                routing_costs=routing_costs_by_account_id,
                            )
                            if pinned_result.account is not None:
                                await touch_sticky_session(
                                    sticky_repo,
                                    sticky_key,
                                    pinned.account_id,
                                    kind=sticky_kind,
                                    max_age_seconds=sticky_max_age_seconds,
                                )
                                return pinned_result
                    if rate_limit_far_away:
                        rebind_reason = "rate_limited_failover"
                    elif budget_pressured:
                        rebind_reason = "budget_pressure"
                    elif sticky_drain_reallocate:
                        rebind_reason = "burn_first_drain"
                    reallocate_sticky = True
                if not reallocate_sticky and pinned.status == AccountStatus.RATE_LIMITED:
                    grace_copy = replace(pinned)
                    grace_result = select_account(
                        [grace_copy],
                        now=time.time() + _STICKY_GRACE_PERIOD_SECONDS,
                        prefer_earlier_reset=prefer_earlier_reset_accounts,
                        prefer_earlier_reset_window=prefer_earlier_reset_window,
                        routing_strategy=routing_strategy,
                        allow_backoff_fallback=False,
                        relative_availability_power=relative_availability_power,
                        relative_availability_top_k=relative_availability_top_k,
                        traffic_class=traffic_class,
                        allow_personal_fallback=allow_personal_fallback,
                        ignore_standard_quota=ignore_standard_quota,
                        routing_costs=routing_costs_by_account_id,
                    )
                    if grace_result.account is not None:
                        if sticky_max_age_seconds is not None:
                            await sticky_put(sticky_key, pinned.account_id, kind=sticky_kind)
                        return grace_result
                if reallocate_sticky:
                    await sticky_repo.delete(sticky_key, kind=sticky_kind)
                elif pinned.status not in _RECOVERABLE_STATUSES:
                    rebind_reason = "account_unavailable"
                elif hold_sticky_until_exhausted and pinned.status in (
                    AccountStatus.RATE_LIMITED,
                    AccountStatus.QUOTA_EXCEEDED,
                ):
                    rebind_reason = "rate_limited_failover"
                elif sticky_max_age_seconds is not None:
                    persist_fallback = False
                else:
                    rebind_reason = "rate_limited_failover" if pinned.status == AccountStatus.RATE_LIMITED else "other"
            else:
                await sticky_repo.delete(sticky_key, kind=sticky_kind)
                rebind_reason = "account_unavailable"
        chosen = select_account_preferring_budget_safe(
            states,
            prefer_earlier_reset=prefer_earlier_reset_accounts,
            prefer_earlier_reset_window=prefer_earlier_reset_window,
            routing_strategy=routing_strategy,
            relative_availability_power=relative_availability_power,
            relative_availability_top_k=relative_availability_top_k,
            budget_threshold_pct=budget_threshold_pct,
            secondary_budget_threshold_pct=secondary_budget_threshold_pct,
            apply_secondary_budget_threshold=apply_sticky_secondary_budget_threshold,
            traffic_class=traffic_class,
            allow_personal_fallback=allow_personal_fallback,
            ignore_standard_quota=ignore_standard_quota,
            routing_costs_by_account_id=routing_costs_by_account_id,
        )
        if persist_fallback and chosen.account is not None and chosen.account.account_id in account_map:
            new_account_id = chosen.account.account_id
            if isinstance(existing, str) and existing and new_account_id != existing:
                self._record_sticky_rebind(
                    sticky_key=sticky_key,
                    sticky_kind=sticky_kind,
                    old_account_id=existing,
                    new_account_id=new_account_id,
                    reason=rebind_reason,
                )
            await sticky_put(sticky_key, new_account_id, kind=sticky_kind)
        return chosen

    def _record_sticky_rebind(
        self,
        *,
        sticky_key: str,
        sticky_kind: StickySessionKind,
        old_account_id: str,
        new_account_id: str,
        reason: str,
    ) -> None:
        try:
            key_hash = hashlib.sha256(sticky_key.encode("utf-8")).hexdigest()
            AuditService.log_async(
                "sticky_session_rebound",
                details={
                    "sticky_key_hash": key_hash,
                    "sticky_kind": sticky_kind.value,
                    "old_account_id": old_account_id,
                    "new_account_id": new_account_id,
                    "reason": reason,
                },
                request_id=get_request_id(),
            )
        except Exception:
            logger.warning("Failed to record sticky-session rebind", exc_info=True)
