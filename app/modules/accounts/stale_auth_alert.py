from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import logging
import os
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, cast

from app.core.config.settings import get_settings
from app.core.providers import normalize_provider_name
from app.core.thread_delivery import send as send_thread_message
from app.core.utils.time import format_reset_time
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.accounts.repository import AccountsRepository
from app.modules.accounts.subscription_status import is_subscription_usable
from app.modules.federation.owner_health import OWNER_STALE_AFTER
from app.modules.federation.push_health import recent_push_rejection

logger = logging.getLogger(__name__)

_EXCLUDED_POOL_STATUSES = frozenset({AccountStatus.PAUSED, AccountStatus.DEACTIVATED})


class _LeaderElectionLike(Protocol):
    async def try_acquire(self) -> bool: ...


def _get_leader_election() -> _LeaderElectionLike:
    module = importlib.import_module("app.core.scheduling.leader_election")
    return cast(_LeaderElectionLike, module.get_leader_election())


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _iso_utc(value: datetime) -> str:
    return _utc(value).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return _utc(parsed)


def _is_owner_stale(account: Account, now: datetime, local_instance_id: str) -> bool:
    if not account.owner_instance or account.owner_instance == local_instance_id or account.access_expires_at is None:
        return False
    return now - _utc(account.access_expires_at) > OWNER_STALE_AFTER


def _cooldown_elapsed(record: object, now: datetime, cooldown_seconds: int) -> bool:
    if not isinstance(record, dict):
        return True
    prev_at = _parse_utc(record.get("at"))
    if prev_at is None:
        return True
    return (now - prev_at).total_seconds() >= cooldown_seconds


def load_alert_state(path: Path) -> dict[str, Any]:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"first_seen": {}, "last_alerted": {}}
    if not isinstance(loaded, dict):
        return {"first_seen": {}, "last_alerted": {}}
    first_seen = loaded.get("first_seen")
    last_alerted = loaded.get("last_alerted")
    return {
        "first_seen": dict(first_seen) if isinstance(first_seen, dict) else {},
        "last_alerted": dict(last_alerted) if isinstance(last_alerted, dict) else {},
    }


def save_alert_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.tmp")
    temp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, path)


def evaluate_stale_auth_alerts(
    accounts: Sequence[Account],
    *,
    now: datetime,
    local_instance_id: str,
    state: dict[str, Any],
    stale_threshold_seconds: int = 86400,
    cooldown_seconds: int = 86400,
    sources_path: Path | None = None,
) -> tuple[list[str], dict[str, Any], dict[str, Any]]:
    now_utc = _utc(now)
    push_sources_path = sources_path or get_settings().federation_push_sources_path
    prev_first_seen = state.get("first_seen") if isinstance(state.get("first_seen"), dict) else {}
    prev_last_alerted = state.get("last_alerted") if isinstance(state.get("last_alerted"), dict) else {}
    next_first_seen: dict[str, str] = {}
    preserved_last_alerted: dict[str, dict[str, Any]] = {}
    updated_last_alerted: dict[str, dict[str, Any]] = {}
    alerts: list[str] = []

    pools: dict[str, list[Account]] = {}
    for account in accounts:
        if account.status in _EXCLUDED_POOL_STATUSES or not is_subscription_usable(account):
            continue
        provider = normalize_provider_name(account.provider)
        pools.setdefault(provider, []).append(account)

    for provider, pool_accounts in sorted(pools.items()):
        usable_count = 0
        non_usable_counts: Counter[str] = Counter()
        for account in sorted(pool_accounts, key=lambda item: (item.email.lower(), item.id)):
            owner_stale = _is_owner_stale(account, now_utc, local_instance_id)
            rejection = (
                recent_push_rejection(push_sources_path, owner_instance=account.owner_instance) if owner_stale else None
            )
            stale_kind = "owner_push_rejected" if rejection is not None else "owner_stale"
            reauth_required = account.status == AccountStatus.REAUTH_REQUIRED
            if account.status == AccountStatus.ACTIVE and not owner_stale:
                usable_count += 1
            elif owner_stale and account.status == AccountStatus.ACTIVE:
                non_usable_counts[stale_kind] += 1
            else:
                non_usable_counts[account.status.value] += 1

            if owner_stale and account.access_expires_at is not None:
                stale_key = f"stale:{stale_kind}:{account.id}"
                since = _utc(account.access_expires_at)
                next_first_seen[stale_key] = _iso_utc(since)
                prev_record = prev_last_alerted.get(stale_key)
                if isinstance(prev_record, dict):
                    preserved_last_alerted[stale_key] = prev_record
                age_seconds = (now_utc - since).total_seconds()
                if age_seconds >= stale_threshold_seconds and _cooldown_elapsed(
                    prev_record, now_utc, cooldown_seconds
                ):
                    if rejection is not None:
                        alerts.append(
                            f"{provider} {account.email} owner_push_rejected for {age_seconds / 3600:.1f}h "
                            f"(owner {account.owner_instance}; HTTP {rejection.status_code} {rejection.reason}; "
                            f"expired {format_reset_time(since)})"
                        )
                    else:
                        alerts.append(
                            f"{provider} {account.email} owner_stale (no push updates) for {age_seconds / 3600:.1f}h "
                            f"(owner {account.owner_instance}; expired {format_reset_time(since)})"
                        )
                    updated_last_alerted[stale_key] = {"at": _iso_utc(now_utc), "kind": stale_kind}

            if reauth_required:
                reauth_key = f"stale:reauth_required:{account.id}"
                candidates: list[datetime] = []
                if seen := _parse_utc(prev_first_seen.get(reauth_key)):
                    candidates.append(seen)
                if account.blocked_at is not None:
                    candidates.append(datetime.fromtimestamp(account.blocked_at, tz=timezone.utc))
                since = min(candidates) if candidates else now_utc
                next_first_seen[reauth_key] = _iso_utc(since)
                prev_record = prev_last_alerted.get(reauth_key)
                if isinstance(prev_record, dict):
                    preserved_last_alerted[reauth_key] = prev_record
                age_seconds = (now_utc - since).total_seconds()
                if age_seconds >= stale_threshold_seconds and _cooldown_elapsed(
                    prev_record, now_utc, cooldown_seconds
                ):
                    reason = (account.deactivation_reason or "reauth required").strip()
                    alerts.append(
                        f"{provider} {account.email} reauth_required for {age_seconds / 3600:.1f}h ({reason[:120]})"
                    )
                    updated_last_alerted[reauth_key] = {"at": _iso_utc(now_utc), "kind": "reauth_required"}

        total = len(pool_accounts)
        pool_low = usable_count == 0 or (total >= 2 and usable_count <= 1)
        if pool_low:
            pool_key = f"pool:{provider}"
            prev_record = prev_last_alerted.get(pool_key)
            if isinstance(prev_record, dict):
                preserved_last_alerted[pool_key] = prev_record
            escalated = (
                usable_count == 0
                and isinstance(prev_record, dict)
                and isinstance(prev_record.get("usable"), int)
                and prev_record["usable"] > 0
            )
            if escalated or _cooldown_elapsed(prev_record, now_utc, cooldown_seconds):
                breakdown = ", ".join(f"{count} {label}" for label, count in sorted(non_usable_counts.items()))
                alerts.append(f"{provider} pool low: {usable_count}/{total} usable ({breakdown or 'none active'})")
                updated_last_alerted[pool_key] = {"at": _iso_utc(now_utc), "usable": usable_count, "total": total}

    tracking_state = {"first_seen": next_first_seen, "last_alerted": preserved_last_alerted}
    committed_state = {
        "first_seen": next_first_seen,
        "last_alerted": {**preserved_last_alerted, **updated_last_alerted},
    }
    return alerts, tracking_state, committed_state


def format_alert_message(alerts: Sequence[str], *, now: datetime) -> str:
    lines = [f"agent-lb auth/pool alert ({format_reset_time(now)}):"]
    lines.extend(f"- {alert}" for alert in alerts)
    return "\n".join(lines)


def _default_deliver(target: str, message: str) -> bool:
    result = send_thread_message(target, message, timeout=30, mode="queue")
    if result.returncode != 0:
        reason = (result.stderr or result.stdout).strip().splitlines()
        logger.warning(
            "Stale auth alert delivery failed target=%s rc=%s detail=%s",
            target,
            result.returncode,
            (reason[-1] if reason else "")[:200],
        )
        return False
    return True


@dataclass(slots=True)
class StaleAuthAlertScheduler:
    interval_seconds: int
    stale_threshold_seconds: int
    cooldown_seconds: int
    target: str
    state_path: Path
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
                logger.exception("Stale auth alert pass failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                continue

    async def check_once(self) -> list[str]:
        if not await _get_leader_election().try_acquire():
            return []
        now_utc = _utc(self.now())
        state = load_alert_state(self.state_path)
        async with get_background_session() as session:
            accounts = await AccountsRepository(session).list_accounts()
            alerts, tracking_state, committed_state = evaluate_stale_auth_alerts(
                accounts,
                now=now_utc,
                local_instance_id=get_settings().local_instance_id,
                state=state,
                stale_threshold_seconds=self.stale_threshold_seconds,
                cooldown_seconds=self.cooldown_seconds,
            )
        if not alerts:
            if tracking_state != state:
                save_alert_state(self.state_path, tracking_state)
            return []
        message = format_alert_message(alerts, now=now_utc)
        logger.warning("stale_auth_alert count=%d target=%s message=%s", len(alerts), self.target or "-", message)
        delivered = True
        if self.target:
            try:
                delivered = await asyncio.to_thread(self.deliver, self.target, message)
            except Exception:
                logger.exception("Stale auth alert delivery raised target=%s", self.target)
                delivered = False
        save_alert_state(self.state_path, committed_state if delivered else tracking_state)
        return alerts


def build_stale_auth_alert_scheduler() -> StaleAuthAlertScheduler:
    settings = get_settings()
    is_mirror = bool(settings.federation_peer_url)
    return StaleAuthAlertScheduler(
        interval_seconds=settings.stale_auth_alert_interval_seconds,
        stale_threshold_seconds=settings.stale_auth_alert_threshold_hours * 3600,
        cooldown_seconds=settings.stale_auth_alert_cooldown_seconds,
        target=settings.stale_auth_alert_target.strip(),
        state_path=settings.stale_auth_alert_state_path,
        enabled=settings.stale_auth_alert_enabled and not is_mirror,
    )
