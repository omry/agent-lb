from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

EASTERN_TZ = ZoneInfo("America/New_York")


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_utc_naive(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def naive_utc_to_epoch(dt: datetime) -> int:
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


def from_epoch_seconds(value: int | float | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromtimestamp(value, tz=timezone.utc)


def format_reset_time(value: int | float | datetime | str | None) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return "unknown"
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return raw
        utc_dt = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    elif isinstance(value, datetime):
        utc_dt = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    else:
        utc_dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
    et_dt = utc_dt.astimezone(EASTERN_TZ)
    return f"{et_dt.strftime('%b %-d %-I:%M %p ET')} ({utc_dt.strftime('%Y-%m-%d %H:%M UTC')})"
