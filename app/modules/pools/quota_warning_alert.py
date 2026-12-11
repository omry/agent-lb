from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol, cast

from app.core import rails_ask
from app.core.config.settings import get_settings
from app.core.providers import normalize_provider_name
from app.core.thread_delivery import send as send_thread_message
from app.core.utils.time import to_utc_naive
from app.db.session import get_background_session
from app.modules.accounts.repository import AccountsRepository
from app.modules.accounts.service import AccountsService
from app.modules.limit_warmup.repository import LimitWarmupRepository
from app.modules.pools.headroom import headroom_body
from app.modules.pools.quota_warning_eval import (
    EARLY_WARNING_TIERS_PCT,
    QuotaWarningEvent,
    compute_pool_burn_rate_pct_per_hour,
    estimate_eta_to_floor_seconds,
    evaluate_quota_warning_alerts,
    format_duration_plain,
    format_quota_warning_message,
    utc_dt,
)
from app.modules.pools.service import is_pool_usable
from app.modules.usage.repository import AdditionalUsageRepository, UsageRepository

__all__ = [
    "EARLY_WARNING_TIERS_PCT",
    "QuotaWarningAlertScheduler",
    "QuotaWarningEvent",
    "build_quota_warning_alert_scheduler",
    "compute_pool_burn_rate_pct_per_hour",
    "estimate_eta_to_floor_seconds",
    "evaluate_quota_warning_alerts",
    "format_duration_plain",
    "format_quota_warning_message",
    "load_quota_warning_state",
    "save_quota_warning_state",
]

logger = logging.getLogger(__name__)


class _LeaderElectionLike(Protocol):
    async def try_acquire(self) -> bool: ...


def _get_leader_election() -> _LeaderElectionLike:
    module = importlib.import_module("app.core.scheduling.leader_election")
    return cast(_LeaderElectionLike, module.get_leader_election())


def load_quota_warning_state(path: Path) -> dict[str, Any]:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"pools": {}}
    if not isinstance(loaded, dict):
        return {"pools": {}}
    pools = loaded.get("pools")
    return {"pools": dict(pools) if isinstance(pools, dict) else {}}


def save_quota_warning_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.tmp")
    temp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, path)


def _default_deliver(target: str, message: str) -> bool:
    note_result = rails_ask.chat_note(target, message, wake=False)
    if note_result.get("landed"):
        return True
    logger.warning(
        "Quota warning chat_note failed target=%s detail=%s; falling back to thread send",
        target,
        str(note_result.get("detail") or "")[:200],
    )
    try:
        result = send_thread_message(target, message, timeout=30, mode="queue")
    except Exception as exc:
        logger.warning("Quota warning thread delivery failed target=%s detail=%s", target, exc)
        return False
    if result.returncode != 0:
        reason = (result.stderr or result.stdout).strip().splitlines()
        logger.warning(
            "Quota warning thread delivery failed target=%s rc=%s detail=%s",
            target,
            result.returncode,
            (reason[-1] if reason else "")[:200],
        )
        return False
    return True


@dataclass(slots=True)
class QuotaWarningAlertScheduler:
    interval_seconds: int
    target: str
    state_path: Path
    hysteresis_pct: float
    burn_window_hours: int
    enabled: bool
    deliver: Callable[[str, str], bool] = _default_deliver
    now: Callable[[], datetime] = field(default_factory=lambda: lambda: datetime.now(timezone.utc))
    _task: asyncio.Task[None] | None = None
    _stop: asyncio.Event = field(default_factory=asyncio.Event)

    async def start(self) -> None:
        if not self.enabled:
            return
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.check_once()
            except Exception:
                logger.exception("Quota warning alert pass failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                continue

    async def check_once(self) -> list[QuotaWarningEvent]:
        if not await _get_leader_election().try_acquire():
            return []
        now_utc = utc_dt(self.now())
        settings = get_settings()
        state = load_quota_warning_state(self.state_path)
        async with get_background_session() as session:
            accounts_repo = AccountsRepository(session)
            usage_repo = UsageRepository(session)
            service = AccountsService(
                accounts_repo,
                usage_repo,
                AdditionalUsageRepository(session),
                LimitWarmupRepository(session),
            )
            summaries = await service.list_accounts()
            body = headroom_body(summaries, now_utc)
            routable_by_provider: dict[str, list[str]] = {}
            for summary in summaries:
                if is_pool_usable(summary):
                    provider = normalize_provider_name(summary.provider)
                    routable_by_provider.setdefault(provider, []).append(summary.account_id)
            all_ids = [account_id for ids in routable_by_provider.values() for account_id in ids]
            since = to_utc_naive(now_utc - timedelta(hours=self.burn_window_hours))
            history = await usage_repo.bulk_history_since(all_ids, window="secondary", since=since) if all_ids else {}

        burn_rates = {
            provider: compute_pool_burn_rate_pct_per_hour(history, ids)
            for provider, ids in routable_by_provider.items()
        }
        pools = body.get("pools") if isinstance(body.get("pools"), dict) else {}
        events, tracking_state, committed_state = evaluate_quota_warning_alerts(
            pools,
            now=now_utc,
            state=state,
            burn_rates_pct_per_hour=burn_rates,
            floor_share=settings.gemini_background_weekly_floor_share,
            hysteresis_pct=self.hysteresis_pct,
        )
        if not events:
            if tracking_state != state:
                save_quota_warning_state(self.state_path, tracking_state)
            return []

        final_pools = {k: dict(v) for k, v in tracking_state["pools"].items()}
        for event in events:
            logger.warning(
                "quota_warning_alert provider=%s tier=%d downgrade=%s remaining=%.2f target=%s message=%s",
                event.provider,
                event.tier_pct,
                event.is_downgrade,
                event.remaining_pct,
                self.target or "-",
                event.message,
            )
            delivered = True
            if self.target:
                try:
                    delivered = await asyncio.to_thread(self.deliver, self.target, event.message)
                except Exception:
                    logger.exception(
                        "Quota warning alert delivery raised provider=%s target=%s",
                        event.provider,
                        self.target,
                    )
                    delivered = False
            if delivered and event.provider in committed_state["pools"]:
                final_pools[event.provider] = committed_state["pools"][event.provider]
        save_quota_warning_state(self.state_path, {"pools": final_pools})
        return events


def build_quota_warning_alert_scheduler() -> QuotaWarningAlertScheduler:
    settings = get_settings()
    return QuotaWarningAlertScheduler(
        interval_seconds=settings.quota_warning_alert_interval_seconds,
        target=settings.quota_warning_alert_target.strip(),
        state_path=settings.quota_warning_alert_state_path,
        hysteresis_pct=settings.quota_warning_alert_hysteresis_pct,
        burn_window_hours=settings.quota_warning_alert_burn_window_hours,
        enabled=settings.quota_warning_alert_enabled,
    )
