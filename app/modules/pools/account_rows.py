from __future__ import annotations

from datetime import datetime, timezone

from app.core.providers import normalize_provider_name
from app.modules.accounts.schemas import AccountSummary

_FIVE_HOURS = 300


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    value = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


def _percent(value: float | None) -> float | None:
    return None if value is None else round(max(0.0, min(100.0, float(value))), 1)


def _label(summary: AccountSummary, provider: str) -> str:
    alias = (summary.alias or "").strip()
    if alias and "@" not in alias:
        return alias
    return f"{provider} {summary.account_id[-6:]}"


def _windows(summary: AccountSummary) -> dict[str, dict]:
    windows: dict[str, dict] = {}
    usage = summary.usage
    for slot, minutes, reset in (
        ("primary", summary.window_minutes_primary, summary.reset_at_primary),
        ("secondary", summary.window_minutes_secondary, summary.reset_at_secondary),
    ):
        if minutes is None:
            continue
        remaining = _percent(None if usage is None else getattr(usage, f"{slot}_remaining_percent"))
        windows["five_hour" if minutes == _FIVE_HOURS else "weekly"] = {
            "remaining_percent": remaining,
            "used_percent": None if remaining is None else round(100.0 - remaining, 1),
            "resets_at": _iso(reset),
        }
    return windows


def account_row(summary: AccountSummary) -> dict:
    provider = normalize_provider_name(summary.provider)
    windows = _windows(summary)
    return {
        "id": summary.account_id,
        "label": _label(summary, provider),
        "provider": provider,
        "status": summary.status,
        "five_hour": windows.get("five_hour"),
        "weekly": windows.get("weekly"),
        "rate_limit_resets_at": _iso(summary.rate_limit_reset_at),
    }


def build_account_rows(summaries: list[AccountSummary], *, now: datetime) -> dict:
    rows = sorted((account_row(summary) for summary in summaries), key=lambda row: (row["provider"], row["label"]))
    return {"generated_at": _iso(now), "accounts": rows}
