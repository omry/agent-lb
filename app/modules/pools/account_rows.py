from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone

from app.core.providers import normalize_provider_name
from app.db.models import AccountStatus
from app.modules.accounts.schemas import AccountSummary
from app.modules.pools.cli_seats import read_seat_accounts
from app.modules.pools.grok_weekly import grok_pool
from app.modules.pools.pace_curve import CODEX_WEEKLY_FLOOR, excluded
from app.modules.pools.schemas import PoolSummary
from app.modules.pools.seat_schemas import SeatAccount, SeatAccountsResponse
from app.modules.pools.service import is_pool_usable

STALE_AFTER = timedelta(minutes=30)
_EMAIL = re.compile(r"[^\s@<>\"']+@[^\s@<>\"']+")
_SEAT_KINDS = {
    "session": "5h",
    "five_hour": "5h",
    "5h": "5h",
    "daily": "daily",
    "weekly": "weekly",
    "monthly": "monthly",
}


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _iso(value: datetime | None) -> str | None:
    value = _utc(value)
    return None if value is None else value.isoformat().replace("+00:00", "Z")


def _pct(value: float | None) -> float | None:
    return None if value is None else round(max(0.0, min(100.0, float(value))), 1)


def redact(text: str | None) -> str | None:
    if text is None:
        return None
    return _EMAIL.sub("[email]", text)[:200]


def safe_id(raw: str, prefix: str) -> str:
    return raw if "@" not in raw else f"{prefix}-{hashlib.sha256(raw.encode()).hexdigest()[:12]}"


def account_label(summary: AccountSummary) -> str:
    alias = (summary.alias or "").strip()
    if alias and "@" not in alias:
        return alias
    return f"{normalize_provider_name(summary.provider)} {safe_id(summary.account_id, 'acct')[-6:]}"


def window_kind(minutes: int) -> str:
    if minutes == 300:
        return "5h"
    if minutes == 24 * 60:
        return "daily"
    if minutes == 7 * 24 * 60:
        return "weekly"
    if minutes >= 28 * 24 * 60:
        return "monthly"
    return f"{minutes}m"


def quota_windows(summary: AccountSummary) -> list[tuple[str, float | None, datetime | None]]:
    usage = summary.usage
    out: list[tuple[str, float | None, datetime | None]] = []
    for slot, minutes, reset in (
        ("primary", summary.window_minutes_primary, summary.reset_at_primary),
        ("secondary", summary.window_minutes_secondary, summary.reset_at_secondary),
    ):
        if minutes is None:
            continue
        remaining = None if usage is None else getattr(usage, f"{slot}_remaining_percent")
        out.append((window_kind(minutes), _pct(remaining), _utc(reset)))
    return out


def headroom_usable(summary: AccountSummary) -> bool:
    if summary.status != AccountStatus.ACTIVE.value or not is_pool_usable(summary):
        return False
    return all(remaining is None or remaining > 0 for _, remaining, _ in quota_windows(summary))


def codex_windows(summary: AccountSummary, now: datetime) -> tuple[float, datetime, float | None] | None:
    observed = _utc(summary.quota_observed_at)
    if observed is None or not timedelta() <= now - observed < STALE_AFTER:
        return None
    if not headroom_usable(summary) or excluded(summary):
        return None
    windows = {name: (value, reset) for name, value, reset in quota_windows(summary)}
    weekly, reset = windows.get("weekly", (None, None))
    if weekly is None or reset is None or reset <= now:
        return None
    return weekly, reset, windows.get("5h", (None, None))[0]


def codex_fallback_eligible(weekly: float, five_hour: float | None) -> bool:
    return weekly >= CODEX_WEEKLY_FLOOR and (five_hour is None or five_hour > 15.0)


def _window(kind: str, remaining: float | None, reset: datetime | None, now: datetime) -> dict:
    reset = _utc(reset)
    return {
        "kind": kind,
        "used_pct": None if remaining is None else round(100.0 - remaining, 1),
        "remaining_pct": remaining,
        "resets_at": _iso(reset) if reset is not None and reset > now else None,
    }


def _summary_windows(summary: AccountSummary, now: datetime) -> list[dict]:
    windows = [_window(kind, remaining, reset, now) for kind, remaining, reset in quota_windows(summary)]
    if summary.window_minutes_monthly is not None:
        monthly = None if summary.usage is None else summary.usage.monthly_remaining_percent
        windows.append(_window("monthly", _pct(monthly), summary.reset_at_monthly, now))
    credits = summary.credits
    if credits is not None and credits.cap:
        windows.append(_window("credits", _pct(credits.balance / credits.cap * 100.0), None, now))
    return windows


def account_row(summary: AccountSummary, now: datetime) -> dict:
    provider = normalize_provider_name(summary.provider)
    observed = _utc(summary.quota_observed_at or summary.last_refresh_at)
    return {
        "id": safe_id(summary.account_id, "acct"),
        "label": account_label(summary),
        "provider": provider,
        "pool": provider,
        "status": summary.status,
        "usable": headroom_usable(summary),
        "hold_reason": redact(summary.deactivation_reason),
        "subscription_status": summary.subscription.status if summary.subscription else None,
        "plan_type": summary.plan_type,
        "observed_at": _iso(observed),
        "stale": observed is None or now - observed > STALE_AFTER,
        "windows": _summary_windows(summary, now),
    }


def _seat_row(account: SeatAccount, now: datetime) -> dict:
    observed = _utc(account.quota.observed_at)
    safe = safe_id(account.id, account.vendor)
    plan = account.plan_label if account.plan_label and "@" not in account.plan_label else None
    return {
        "id": safe,
        "label": f"{account.vendor} {plan or safe[-6:]}",
        "provider": account.vendor,
        "pool": account.vendor,
        "status": account.status,
        "usable": account.ready,
        "hold_reason": redact(account.last_error_kind) if account.status != "active" else None,
        "subscription_status": None,
        "plan_type": redact(account.plan),
        "observed_at": _iso(observed),
        "stale": account.quota.stale or observed is None,
        "windows": [
            _window(
                _SEAT_KINDS.get(window.kind)
                or (window_kind(window.duration_mins) if window.duration_mins else window.kind),
                _pct(window.remaining_percent),
                window.resets_at,
                now,
            )
            for window in account.quota.windows
        ],
    }


def _grok_row(pool: PoolSummary, now: datetime) -> dict:
    return {
        "id": "grok",
        "label": "grok",
        "provider": "grok",
        "pool": "grok",
        "status": pool.status,
        "usable": pool.eligible_accounts > 0,
        "hold_reason": None if pool.eligible_accounts > 0 else pool.unavailable_reason,
        "subscription_status": None,
        "plan_type": None,
        "observed_at": None,
        "stale": pool.source is not None and pool.source.endswith("stale"),
        "windows": [
            _window(_SEAT_KINDS.get(window.kind, window.kind), _pct(window.remaining_percent), window.resets_at, now)
            for window in pool.windows or []
        ],
    }


def build_rows(
    summaries: list[AccountSummary],
    *,
    now: datetime,
    seats: SeatAccountsResponse | None = None,
    grok: PoolSummary | None = None,
) -> list[dict]:
    rows = [account_row(summary, now) for summary in summaries]
    rows.extend(_seat_row(account, now) for account in (seats or read_seat_accounts(now=now)).accounts)
    grok = grok if grok is not None else grok_pool(now=now)
    if grok is not None:
        rows.append(_grok_row(grok, now))
    return sorted(rows, key=lambda row: (row["pool"], row["label"]))
