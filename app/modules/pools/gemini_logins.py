from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.core.balancer.state import DRAIN_PRIMARY_THRESHOLD_PCT, DRAIN_SECONDARY_THRESHOLD_PCT
from app.core.providers import normalize_provider_name
from app.modules.accounts.schemas import AccountSummary
from app.modules.pools.account_rows import account_labels
from app.modules.pools.gemini_quota import LOW_HEADROOM, GeminiLogins, GeminiSeatQuota, VendorWindow
from app.modules.pools.service import is_pool_usable

_LIMITED_STATUSES = frozenset({"quota_exceeded", "rate_limited"})


def utc_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def iso_z(value: datetime | None) -> str | None:
    utc = utc_datetime(value)
    return None if utc is None else utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def _window_remaining(
    summary: AccountSummary, window: str, reset: datetime | None, at: datetime
) -> tuple[float | None, datetime | None]:
    stamp = utc_datetime(reset)
    raw = None if summary.usage is None else getattr(summary.usage, f"{window}_remaining_percent", None)
    if raw is None:
        return None, stamp if stamp is not None and stamp > at else None
    if stamp is not None and stamp <= at:
        return 100.0, None
    return round(max(0.0, min(100.0, float(raw))), 2), stamp


def neon_logins(summaries: list[AccountSummary], *, now: datetime | None = None) -> GeminiLogins:
    at = utc_datetime(now) or datetime.now(timezone.utc)
    count = 0
    routable = 0
    healthy = 0
    draining = 0
    exhausted = 0
    recoveries: list[datetime | None] = []
    short_used_values: list[float] = []
    weekly_used_values: list[float] = []
    short_resets: list[datetime] = []
    weekly_resets: list[datetime] = []
    usable_short_remaining: list[float] = []
    usable_weekly_remaining: list[float] = []
    labels = account_labels(summaries)
    seats: list[GeminiSeatQuota] = []

    for summary in summaries:
        if normalize_provider_name(summary.provider) != "gemini":
            continue
        count += 1
        status = str(summary.status)
        can_route = is_pool_usable(summary)
        short_rem, short_reset = _window_remaining(summary, "primary", summary.reset_at_primary, at)
        weekly_rem, weekly_reset = _window_remaining(summary, "secondary", summary.reset_at_secondary, at)
        rate_reset = utc_datetime(summary.rate_limit_reset_at)
        blocking: list[datetime | None] = []
        if short_rem is not None and short_rem <= 0.0:
            blocking.append(short_reset)
        if weekly_rem is not None and weekly_rem <= 0.0:
            blocking.append(weekly_reset)
        if status in _LIMITED_STATUSES and (rate_reset is None or rate_reset > at or not blocking):
            blocking.append(rate_reset)
        status_limited = status in _LIMITED_STATUSES and (
            not blocking or any(stamp is None or stamp > at for stamp in blocking)
        )
        seat_exhausted = can_route and (
            status_limited
            or (short_rem is not None and short_rem <= 0.0)
            or (weekly_rem is not None and weekly_rem <= 0.0)
        )
        short_used = None if short_rem is None else round(100.0 - short_rem, 2)
        weekly_used = None if weekly_rem is None else round(100.0 - weekly_rem, 2)
        seat_draining = (
            can_route
            and not seat_exhausted
            and (
                (weekly_used is not None and weekly_used >= DRAIN_SECONDARY_THRESHOLD_PCT)
                or (short_used is not None and short_used >= DRAIN_PRIMARY_THRESHOLD_PCT)
            )
        )
        if can_route:
            routable += 1
            if seat_exhausted:
                exhausted += 1
                known = [stamp for stamp in blocking if stamp is not None and stamp > at]
                recoveries.append(max(known) if known and len(known) == len(blocking) else None)
            elif seat_draining:
                draining += 1
            else:
                healthy += 1
            if short_used is not None:
                short_used_values.append(
                    100.0 if seat_exhausted and short_rem is not None and short_rem <= 0.0 else short_used
                )
                if short_reset is not None:
                    short_resets.append(short_reset)
                if not seat_exhausted and short_rem is not None:
                    usable_short_remaining.append(short_rem)
            elif seat_exhausted:
                short_used_values.append(100.0)
            if weekly_used is not None:
                weekly_used_values.append(
                    100.0 if seat_exhausted and weekly_rem is not None and weekly_rem <= 0.0 else weekly_used
                )
                if weekly_reset is not None:
                    weekly_resets.append(weekly_reset)
                if not seat_exhausted and weekly_rem is not None:
                    usable_weekly_remaining.append(weekly_rem)
            elif seat_exhausted:
                weekly_used_values.append(100.0)
        seats.append(
            GeminiSeatQuota(
                account=labels[summary.account_id],
                status=status,
                usable=can_route and not seat_exhausted,
                draining=seat_draining,
                exhausted=seat_exhausted,
                five_hour_remaining_pct=short_rem,
                weekly_remaining_pct=weekly_rem,
                five_hour_resets_at=short_reset,
                weekly_resets_at=weekly_reset,
            )
        )

    known_recoveries = [stamp for stamp in recoveries if stamp is not None]
    short_window = (
        VendorWindow(
            "session",
            round(sum(short_used_values) / len(short_used_values), 2),
            min(short_resets, default=None),
        )
        if short_used_values
        else None
    )
    weekly_window = (
        VendorWindow(
            "weekly",
            round(sum(weekly_used_values) / len(weekly_used_values), 2),
            min(weekly_resets, default=None),
        )
        if weekly_used_values
        else None
    )
    max_short = (
        max(usable_short_remaining)
        if usable_short_remaining
        else (0.0 if routable > 0 and exhausted >= routable else None)
    )
    max_weekly = (
        max(usable_weekly_remaining)
        if usable_weekly_remaining
        else (0.0 if routable > 0 and exhausted >= routable else None)
    )
    return GeminiLogins(
        count=count,
        exhausted=exhausted,
        resets_at=min(known_recoveries, default=None),
        routable=routable,
        healthy=healthy,
        draining=draining,
        short=short_window,
        weekly=weekly_window,
        max_five_hour_remaining_pct=max_short,
        max_weekly_remaining_pct=max_weekly,
        seats=tuple(seats),
    )


def headroom_status(
    *,
    usable_now: bool,
    exhausted: bool,
    logins: GeminiLogins,
    five_hour_remaining_pct: float | None,
    weekly_remaining_pct: float | None,
) -> str:
    if not usable_now:
        return "exhausted" if exhausted else "unknown"
    if logins.routable and logins.healthy == 0:
        return "critical"
    if (
        logins.draining > 0
        or logins.exhausted > 0
        or (weekly_remaining_pct is not None and weekly_remaining_pct < LOW_HEADROOM)
        or (five_hour_remaining_pct is not None and five_hour_remaining_pct < LOW_HEADROOM)
    ):
        return "low"
    return "ok"


def usable_why(
    *,
    status: str,
    pace: float | None,
    logins: GeminiLogins,
    five_hour_remaining_pct: float | None,
    weekly_remaining_pct: float | None,
) -> str:
    details: list[str] = []
    if logins.routable:
        seat_parts = [f"{logins.healthy}/{logins.routable} seats healthy"]
        if logins.draining:
            seat_parts.append(f"{logins.draining} draining")
        if logins.exhausted:
            seat_parts.append(f"{logins.exhausted} exhausted")
        details.append(", ".join(seat_parts))
    if weekly_remaining_pct is not None:
        weekly_text = f"weekly {weekly_remaining_pct:.1f}% remaining"
        if logins.max_weekly_remaining_pct is not None and logins.routable and logins.routable > 1:
            weekly_text += f" (best seat {logins.max_weekly_remaining_pct:.1f}%)"
        details.append(weekly_text)
    if five_hour_remaining_pct is not None:
        details.append(f"5h {five_hour_remaining_pct:.1f}% remaining")
    if pace is not None:
        details.append(f"5-hour usage at {pace:.1%} of reference ceiling")
    if status == "critical":
        return f"Neon is usable with critical quota headroom ({'; '.join(details)})."
    if status == "low":
        return f"Neon is usable with low quota headroom ({'; '.join(details)})."
    if details:
        return f"Neon is usable ({'; '.join(details)}; no quota exhaustion)."
    return "Neon is usable (5-hour counts unavailable; no quota exhaustion)."


def serialize_seats(logins: GeminiLogins) -> list[dict[str, Any]]:
    return [
        {
            "account": seat.account,
            "status": seat.status,
            "usable": seat.usable,
            "draining": seat.draining,
            "exhausted": seat.exhausted,
            "five_hour_remaining_pct": seat.five_hour_remaining_pct,
            "weekly_remaining_pct": seat.weekly_remaining_pct,
            "five_hour_resets_at": iso_z(seat.five_hour_resets_at),
            "weekly_resets_at": iso_z(seat.weekly_resets_at),
        }
        for seat in logins.seats
    ]
