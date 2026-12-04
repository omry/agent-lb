from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.core.providers import normalize_provider_name
from app.db.models import AccountStatus
from app.modules.accounts.schemas import AccountSummary
from app.modules.pools.account_rows import account_label, safe_id
from app.modules.pools.gemini_quota import GeminiLogins, gemini_logins, gemini_view, load_reading
from app.modules.pools.service import is_pool_usable

DEFAULT_SEED_CEILING: dict[str, Any] = {
    "schema": "neon-ceiling/1",
    "tokens_5h": 880_000_000,
    "requests_5h": 3900,
    "observed_at": "2026-11-25T17:55:00Z",
    "source": "Historical Gemini 4 Neon observation (reference only; fallback triggers on actual quota exhaustion)",
}

FALLBACK_ORDER: list[dict[str, Any]] = [
    {
        "providerInstanceId": "gemini",
        "model": "gemini-4-neon-medium",
        "options": [{"id": "thought_level", "value": "medium"}],
    },
    {
        "providerInstanceId": "codex",
        "model": "sol-latest",
        "options": [{"id": "reasoningEffort", "value": "high"}],
    },
    {
        "providerInstanceId": "claudeAgent",
        "model": "claude-fable-5-2",
        "options": [{"id": "effort", "value": "medium"}, {"id": "fastMode", "value": False}],
    },
    {
        "providerInstanceId": "claudeAgent",
        "model": "claude-opus-5-5",
        "options": [{"id": "effort", "value": "medium"}, {"id": "fastMode", "value": False}],
    },
]

_FIVE_HOURS = 300
_CODEX_SIGNED_OUT = frozenset({"reauth_required", "paused", "deactivated"})
_CODEX_LIMITED = frozenset({"quota_exceeded", "rate_limited"})


def _iso_z(value: datetime | None) -> str | None:
    if value is None:
        return None
    utc = value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def _used_percent(summary: AccountSummary, window: str) -> float | None:
    usage = summary.usage
    if usage is None:
        return None
    remaining = getattr(usage, f"{window}_remaining_percent", None)
    if remaining is None:
        return None
    return round(max(0.0, min(100.0, 100.0 - float(remaining))), 2)


def _codex_plans(summaries: list[AccountSummary]) -> list[dict[str, Any]]:
    plans: list[dict[str, Any]] = []
    for summary in summaries:
        if normalize_provider_name(summary.provider) != "openai":
            continue
        if summary.status != AccountStatus.ACTIVE.value or not is_pool_usable(summary):
            continue
        five_hour_used = (
            _used_percent(summary, "primary")
            if summary.window_minutes_primary == _FIVE_HOURS
            else _used_percent(summary, "secondary")
            if summary.window_minutes_secondary == _FIVE_HOURS
            else None
        )
        weekly_used = (
            _used_percent(summary, "secondary")
            if summary.window_minutes_secondary is not None and summary.window_minutes_secondary != _FIVE_HOURS
            else _used_percent(summary, "primary")
            if summary.window_minutes_primary is not None and summary.window_minutes_primary != _FIVE_HOURS
            else None
        )
        if weekly_used is None or not (0.0 <= weekly_used < 90.0):
            continue
        plan = (summary.plan_type or "").lower()
        if plan == "plus" and (five_hour_used is None or not (0.0 <= five_hour_used < 80.0)):
            continue
        plans.append(
            {
                "account": account_label(summary),
                "plan": summary.plan_type,
                "status": summary.status,
                "state": "fresh",
                "weekly_used_pct": weekly_used,
                "five_hour_used_pct": five_hour_used,
            }
        )
    return plans


def _codex_out(summary: AccountSummary, at: datetime) -> str | None:
    status = str(summary.status)
    if status in _CODEX_SIGNED_OUT:
        return status
    windows: list[tuple[bool, datetime]] = []
    for window, minutes, reset in (
        ("primary", summary.window_minutes_primary, summary.reset_at_primary),
        ("secondary", summary.window_minutes_secondary, summary.reset_at_secondary),
    ):
        if minutes is None or reset is None:
            continue
        stamp = reset.astimezone(timezone.utc) if reset.tzinfo else reset.replace(tzinfo=timezone.utc)
        used = _used_percent(summary, window)
        if stamp > at:
            windows.append((used is not None and used >= 100.0, stamp))
    full = [stamp for is_full, stamp in windows if is_full]
    until = max(full) if full else min((stamp for _, stamp in windows), default=None)
    if until is None or (status not in _CODEX_LIMITED and not full):
        return None
    return f"{status if status in _CODEX_LIMITED else 'window full'} until {_iso_z(until)}"


def codex_exhausted(summaries: list[AccountSummary], at: datetime) -> dict[str, str] | None:
    rows = [summary for summary in summaries if normalize_provider_name(summary.provider) == "openai"]
    if not rows:
        return None
    out = {safe_id(summary.account_id, "acct")[:8]: _codex_out(summary, at) for summary in rows}
    return {name: state for name, state in out.items() if state} if all(out.values()) else None


def _codex_health(summaries: list[AccountSummary], codex: list[dict[str, Any]]) -> dict[str, Any]:
    rows = [summary for summary in summaries if normalize_provider_name(summary.provider) == "openai"]
    reauth = sum(1 for summary in rows if str(summary.status) == AccountStatus.REAUTH_REQUIRED.value)
    limited = sum(1 for summary in rows if str(summary.status) in _CODEX_LIMITED)
    five_hour_vals = [plan["five_hour_used_pct"] for plan in codex if plan.get("five_hour_used_pct") is not None]
    five_hour_avg = round(sum(five_hour_vals) / len(five_hour_vals), 2) if five_hour_vals else None
    usable = len(codex)
    fallback_eligible = usable >= 2 and (five_hour_avg is None or five_hour_avg < 85.0)
    if usable == 0 and reauth > 0:
        reason = "reauth_required"
    elif usable == 0 and limited > 0:
        reason = "rate_limited"
    elif usable == 0:
        reason = "no_usable_seats"
    elif usable < 2:
        reason = "below_min_usable_seats"
    elif five_hour_avg is not None and five_hour_avg >= 85.0:
        reason = "five_hour_above_85_pct"
    else:
        reason = None
    return {
        "total_seats": len(rows),
        "usable_seats": usable,
        "reauth_required_seats": reauth,
        "rate_limited_seats": limited,
        "auth_healthy": len(rows) > 0 and reauth == 0,
        "fallback_eligible": fallback_eligible,
        "unhealthy_reason": reason,
    }


def _blocking_resets(summary: AccountSummary) -> list[datetime | None]:
    blocking: list[datetime | None] = []
    for window, reset in (("primary", summary.reset_at_primary), ("secondary", summary.reset_at_secondary)):
        remaining = None if summary.usage is None else getattr(summary.usage, f"{window}_remaining_percent", None)
        if remaining is not None and float(remaining) <= 0:
            blocking.append(reset)
    if summary.rate_limit_reset_at is not None:
        blocking.append(summary.rate_limit_reset_at)
    return [
        (at.astimezone(timezone.utc) if at.tzinfo else at.replace(tzinfo=timezone.utc)) if at else None
        for at in blocking
    ]


def _gemini_account(raw: dict[str, Any] | None) -> str:
    account = (raw or {}).get("account")
    return account if isinstance(account, str) and account and "@" not in account else "gemini"


def neon_logins(summaries: list[AccountSummary]) -> GeminiLogins:
    return gemini_logins(
        (str(summary.status), _blocking_resets(summary))
        for summary in summaries
        if normalize_provider_name(summary.provider) == "gemini"
    )


def build_neon_pick(
    summaries: list[AccountSummary],
    *,
    now: datetime | None = None,
    reading: dict[str, Any] | None = None,
) -> dict[str, Any]:
    at = now or datetime.now(timezone.utc)
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    raw = reading if reading is not None else load_reading()
    codex = _codex_plans(summaries)
    codex_health = _codex_health(summaries, codex)
    logins = neon_logins(summaries)
    seats = max(logins.count, 1)
    limit = {
        **DEFAULT_SEED_CEILING,
        "seats": seats,
        "tokens_5h": DEFAULT_SEED_CEILING["tokens_5h"] * seats,
        "requests_5h": DEFAULT_SEED_CEILING["requests_5h"] * seats,
    }
    rows: list[dict[str, Any]] = []
    if raw is not None or logins.count:
        view = gemini_view(raw, at, logins)
        counts_5h = view.counts.get("5h")
        tokens_5h = counts_5h.tokens if counts_5h is not None else None
        requests_5h = counts_5h.requests if counts_5h is not None else None
        quota_errors_5h = counts_5h.quota_errors if counts_5h is not None else None
        runaway_breaker_errors_5h = counts_5h.runaway_breaker_errors if counts_5h is not None else None
        pace = (
            max(tokens_5h / limit["tokens_5h"], requests_5h / limit["requests_5h"])
            if tokens_5h is not None and requests_5h is not None
            else None
        )
        fresh = view.state == "fresh"
        vendor_exhausted = view.hold == "vendor_cap"
        signed_out = view.state == "signed_out"
        logins_exhausted = view.hold == "logins_exhausted"
        recent_error = view.hold == "quota_error"
        usable_now = view.usable_now
        exhausted = (fresh and not usable_now) or view.hold is not None or signed_out
        rows.append(
            {
                "account": _gemini_account(raw),
                "fresh": fresh,
                "usable_now": usable_now,
                "exhausted": exhausted,
                "vendor_exhausted": vendor_exhausted,
                "logins_exhausted": logins_exhausted,
                "hold": view.hold,
                "signed_out": signed_out,
                "recent_quota_error": recent_error,
                "pace": pace,
                "tokens_5h": tokens_5h,
                "requests_5h": requests_5h,
                "quota_errors_5h": quota_errors_5h,
                "runaway_breaker_errors_5h": runaway_breaker_errors_5h,
                "last_quota_error_at": _iso_z(view.last_quota_error_at),
                "last_request_at": _iso_z(view.last_request_at),
                "weekly_resets_at": _iso_z(view.weekly_resets_at),
                "logins": logins.count,
                "logins_exhausted_count": logins.exhausted,
            }
        )

    sol_out: dict[str, str] | None = None
    usable = [row for row in rows if row["usable_now"]]
    lead = usable[0] if usable else (rows[0] if rows else {})
    if usable:
        chosen = FALLBACK_ORDER[0]
        if lead["pace"] is not None:
            why = f"Neon is usable (5-hour usage at {lead['pace']:.1%} of reference ceiling; no quota exhaustion)."
        else:
            why = "Neon is usable (5-hour counts unavailable; no quota exhaustion)."
    elif rows and (any(row["fresh"] for row in rows) or all(row["exhausted"] for row in rows)):
        if any(row["vendor_exhausted"] for row in rows):
            reason = "Neon vendor quota is exhausted"
        elif any(row["logins_exhausted"] for row in rows):
            reason = "every Neon login is quota_exceeded" + (
                f" until {lead['weekly_resets_at']}" if lead.get("weekly_resets_at") else ""
            )
        elif any(row["signed_out"] for row in rows):
            reason = "Neon login is signed out"
        elif any(row["recent_quota_error"] for row in rows):
            reason = "Neon has had no request served since its last quota error"
        else:
            reason = "Neon is not usable now"
        sol_out = None if codex else codex_exhausted(summaries, at)
        if codex_health["fallback_eligible"]:
            chosen = FALLBACK_ORDER[1]
            count_label = "plan" if len(codex) == 1 else "plans"
            why = f"{reason}; using Codex Sol at high effort ({len(codex)} Codex {count_label} below the limits)."
        else:
            chosen = FALLBACK_ORDER[2]
            detail = (
                f"Codex Sol unhealthy ({codex_health['usable_seats']}/{codex_health['total_seats']} usable, "
                f"{codex_health['reauth_required_seats']} reauth_required, reason={codex_health['unhealthy_reason']})"
            )
            why = f"{reason}; {detail}; using Claude Fable 5.2 at medium effort."
    else:
        chosen = FALLBACK_ORDER[0]
        why = "Neon has no fresh reading; staying on Neon until quota exhaustion is observed."

    public_rows = [
        {
            key: row[key]
            for key in (
                "account",
                "fresh",
                "usable_now",
                "pace",
                "tokens_5h",
                "requests_5h",
                "quota_errors_5h",
                "runaway_breaker_errors_5h",
                "last_quota_error_at",
                "last_request_at",
                "hold",
                "weekly_resets_at",
                "logins",
                "logins_exhausted_count",
            )
        }
        for row in rows
    ]
    return {
        "schema": "neon-pick/1",
        "at": _iso_z(at),
        "pick": chosen,
        "why": why,
        "neon": {
            "usable_now": lead.get("usable_now", False),
            "pace": lead.get("pace"),
            "tokens_5h": lead.get("tokens_5h"),
            "requests_5h": lead.get("requests_5h"),
            "quota_errors_5h": lead.get("quota_errors_5h"),
            "runaway_breaker_errors_5h": lead.get("runaway_breaker_errors_5h"),
            "last_quota_error_at": lead.get("last_quota_error_at"),
            "last_request_at": lead.get("last_request_at"),
            "hold": lead.get("hold"),
            "weekly_resets_at": lead.get("weekly_resets_at"),
            "ceiling": limit,
            "plans": public_rows,
        },
        "fallback_order": FALLBACK_ORDER,
        "codex": {"plans": codex, "out_of_quota": sol_out, "health": codex_health},
    }
