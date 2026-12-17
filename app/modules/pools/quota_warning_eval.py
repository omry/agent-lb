from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.utils.time import EASTERN_TZ
from app.modules.pools.pace_curve import CODEX_WEEKLY_FLOOR
from app.modules.usage.repository import UsageHistorySnapshot

EARLY_WARNING_TIERS_PCT: tuple[int, ...] = (25, 15, 10)
_PROVIDER_LABELS: dict[str, str] = {
    "gemini": "Gemini",
    "anthropic": "Claude",
    "openai": "Codex",
    "kimi": "Kimi",
}
_RESET_ROLLOVER_TOLERANCE_SECONDS = 7200
_RESET_JUMP_PCT = 15.0
_MIN_BURN_RATE_PCT_PER_HOUR = 0.05
_MAX_SAMPLE_AGE_SECONDS = 8 * 3600
_MAX_SAMPLES_PER_POOL = 48


def utc_dt(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def iso_utc(value: datetime) -> str:
    return utc_dt(value).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return utc_dt(parsed)


def _provider_label(provider: str) -> str:
    return _PROVIDER_LABELS.get(provider, provider.capitalize())


def _format_et_reset(value: datetime) -> str:
    et_dt = utc_dt(value).astimezone(EASTERN_TZ)
    return et_dt.strftime("%b %-d at %-I:%M %p ET")


def format_duration_plain(seconds: float) -> str:
    total_minutes = max(0, int(round(seconds / 60.0)))
    if total_minutes < 1:
        return "under a minute"
    if total_minutes < 60:
        return f"{total_minutes}m"
    hours, minutes = divmod(total_minutes, 60)
    if hours < 48:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    days, rem_hours = divmod(hours, 24)
    return f"{days}d {rem_hours}h" if rem_hours else f"{days}d"


def compute_account_burn_rate_pct_per_hour(
    rows: Sequence[UsageHistorySnapshot] | None,
    *,
    min_span_seconds: float = 300.0,
) -> float | None:
    if not rows or len(rows) < 2:
        return None
    ordered = sorted(rows, key=lambda item: (item.recorded_at, item.id))
    segment: list[UsageHistorySnapshot] = [ordered[0]]
    for row in ordered[1:]:
        prev = segment[-1]
        reset_changed = (
            row.reset_at is not None
            and prev.reset_at is not None
            and abs(float(row.reset_at) - float(prev.reset_at)) > 300.0
        )
        if reset_changed or row.used_percent < prev.used_percent - 0.5:
            segment = [row]
        else:
            segment.append(row)
    if len(segment) < 2:
        return None
    span = (utc_dt(segment[-1].recorded_at) - utc_dt(segment[0].recorded_at)).total_seconds()
    if span < min_span_seconds:
        return None
    delta_used = max(0.0, float(segment[-1].used_percent) - float(segment[0].used_percent))
    return round((delta_used / span) * 3600.0, 2)


def compute_pool_burn_rate_pct_per_hour(
    snapshots_by_account: Mapping[str, Sequence[UsageHistorySnapshot]],
    routable_account_ids: Sequence[str],
    *,
    min_span_seconds: float = 300.0,
) -> float | None:
    if not routable_account_ids:
        return None
    seat_rates: list[float] = []
    for account_id in routable_account_ids:
        rate = compute_account_burn_rate_pct_per_hour(
            snapshots_by_account.get(account_id),
            min_span_seconds=min_span_seconds,
        )
        if rate is not None:
            seat_rates.append(rate)
    if not seat_rates:
        return None
    return round(sum(seat_rates) / len(routable_account_ids), 2)


def compute_sample_burn_rate_pct_per_hour(
    samples: Sequence[Mapping[str, Any]],
    *,
    min_span_seconds: float = 300.0,
) -> float | None:
    parsed: list[tuple[datetime, float]] = []
    for item in samples:
        at = parse_utc(item.get("at"))
        rem = item.get("remaining_pct")
        if at is not None and isinstance(rem, (int, float)):
            parsed.append((at, float(rem)))
    if len(parsed) < 2:
        return None
    parsed.sort(key=lambda pair: pair[0])
    segment: list[tuple[datetime, float]] = [parsed[0]]
    for at, rem in parsed[1:]:
        if rem > segment[-1][1] + 0.5:
            segment = [(at, rem)]
        else:
            segment.append((at, rem))
    if len(segment) < 2:
        return None
    span = (segment[-1][0] - segment[0][0]).total_seconds()
    if span < min_span_seconds:
        return None
    delta_drop = max(0.0, segment[0][1] - segment[-1][1])
    return round((delta_drop / span) * 3600.0, 2)


def estimate_eta_to_floor_seconds(
    remaining_pct: float,
    *,
    floor_pct: float,
    burn_rate_pct_per_hour: float | None,
) -> float | None:
    if remaining_pct <= floor_pct:
        return 0.0
    if burn_rate_pct_per_hour is None or burn_rate_pct_per_hour < _MIN_BURN_RATE_PCT_PER_HOUR:
        return None
    return max(0.0, ((remaining_pct - floor_pct) / burn_rate_pct_per_hour) * 3600.0)


def format_quota_warning_message(
    *,
    provider: str,
    tier_pct: int,
    is_downgrade: bool,
    remaining_pct: float,
    floor_pct: float,
    burn_rate_pct_per_hour: float | None,
    eta_to_floor_seconds: float | None,
    resets_at: datetime | None,
    resets_in_seconds: int | None,
    window: str = "weekly",
    subject_label: str | None = None,
    reset_estimated: bool = False,
) -> str:
    label = _provider_label(provider)
    subject = f"{label} ({subject_label})" if subject_label else label
    window_label = "5-hour" if window == "5h" else window
    floor_int = int(round(floor_pct))
    if resets_at is not None:
        reset_prefix = "est. resets" if reset_estimated else "resets"
        reset_text = f"{reset_prefix} {_format_et_reset(resets_at)}"
    else:
        reset_text = "reset time unavailable"
    has_pace = burn_rate_pct_per_hour is not None and burn_rate_pct_per_hour >= _MIN_BURN_RATE_PCT_PER_HOUR
    pace_text = f"burning {burn_rate_pct_per_hour:.1f}%/hr" if has_pace and burn_rate_pct_per_hour is not None else None

    if is_downgrade:
        parts = [f"at or below {floor_int}%"]
        if pace_text:
            parts.append(pace_text)
        parts.append(reset_text)
        detail = "; ".join(parts)
        if provider == "gemini" and subject_label is None and window == "weekly":
            return (
                f"{subject} {window_label} quota hit {remaining_pct:.1f}% remaining ({detail}). "
                "Background jobs are now auto-downgrading while interactive chats stay at full quality."
            )
        return (
            f"{subject} {window_label} quota hit {remaining_pct:.1f}% remaining ({detail}). "
            "Quota reached the reserve floor; consider adding a seat or pausing low-priority jobs."
        )

    if pace_text and eta_to_floor_seconds is not None:
        eta_text = f"about {format_duration_plain(eta_to_floor_seconds)} until the {floor_int}% downgrade threshold"
        if resets_at is not None and resets_in_seconds is not None and resets_in_seconds < eta_to_floor_seconds:
            detail = f"{pace_text}, {eta_text}, {reset_text} sooner"
        else:
            detail = f"{pace_text}, {eta_text}; {reset_text}"
    else:
        base_pace = f"burn pace steady (<0.1%/hr, no imminent drop to {floor_int}%)"
        detail = f"{base_pace}; {reset_text}"

    return (
        f"{subject} {window_label} quota is at {remaining_pct:.1f}% remaining ({detail}). "
        "Good time to add a seat or pause low-priority jobs."
    )


@dataclass(frozen=True, slots=True)
class QuotaWarningEvent:
    provider: str
    tier_pct: int
    is_downgrade: bool
    remaining_pct: float | None
    burn_rate_pct_per_hour: float | None
    eta_to_floor_seconds: float | None
    resets_at: str | None
    message: str
    scope: str = "pool"
    account_id: str | None = None
    account_label: str | None = None
    window: str = "weekly"
    kind: str = "threshold"


def evaluate_quota_warning_alerts(
    pools: Mapping[str, Mapping[str, Any]],
    *,
    now: datetime,
    state: dict[str, Any],
    burn_rates_pct_per_hour: Mapping[str, float | None] | None = None,
    floor_share: float = 0.05,
    early_tiers_pct: Sequence[int] = EARLY_WARNING_TIERS_PCT,
    hysteresis_pct: float = 3.0,
    accounts: Sequence[Mapping[str, Any]] | None = None,
    account_burn_rates_pct_per_hour: Mapping[tuple[str, str], float | None] | None = None,
    per_account_providers: Sequence[str] | None = None,
) -> tuple[list[QuotaWarningEvent], dict[str, Any], dict[str, Any]]:
    now_utc = utc_dt(now)
    floor_pct = round(max(0.0, min(1.0, floor_share)) * 100.0, 2)
    downgrade_tier_int = int(round(floor_pct))
    downgrade_key = str(downgrade_tier_int)
    sorted_early = sorted({int(tier) for tier in early_tiers_pct if float(tier) > floor_pct}, reverse=True)
    prev_pools = state.get("pools") if isinstance(state.get("pools"), dict) else {}
    tracking_pools: dict[str, dict[str, Any]] = {}
    committed_pools: dict[str, dict[str, Any]] = {}
    events: list[QuotaWarningEvent] = []

    for provider, pool in sorted(pools.items()):
        accounts_count = pool.get("accounts")
        if isinstance(accounts_count, int) and accounts_count <= 0:
            continue
        codex = provider == "openai"
        weekly_share = pool.get("best_usable_weekly_remaining_share" if codex else "weekly_remaining_share")
        exhausted = bool(pool.get("exhausted"))
        if not isinstance(weekly_share, (int, float)):
            if exhausted and (provider == "gemini" or (codex and pool.get("usable") == 0)):
                remaining_pct = 0.0
            else:
                if provider in prev_pools and isinstance(prev_pools[provider], dict):
                    tracking_pools[provider] = dict(prev_pools[provider])
                    committed_pools[provider] = dict(prev_pools[provider])
                continue
        else:
            remaining_pct = round(max(0.0, min(100.0, float(weekly_share) * 100.0)), 2)

        resets_at = (
            parse_utc(pool.get("best_usable_weekly_resets_at"))
            if codex and not exhausted
            else parse_utc(pool.get("resets_at")) or parse_utc(pool.get("weekly_resets_at"))
        )
        resets_epoch = int(resets_at.timestamp()) if resets_at is not None else None
        resets_in = None if codex else pool.get("resets_in_seconds")
        if isinstance(resets_in, (int, float)):
            resets_in_seconds = int(resets_in)
        elif resets_at is not None:
            resets_in_seconds = max(0, int(round((resets_at - now_utc).total_seconds())))
        else:
            resets_in_seconds = None

        prev = prev_pools.get(provider) if isinstance(prev_pools.get(provider), dict) else {}
        prev_reset_epoch = prev.get("window_reset_epoch")
        prev_remaining = prev.get("last_remaining_pct")
        reset_rolled = (
            resets_epoch is not None
            and isinstance(prev_reset_epoch, int)
            and abs(resets_epoch - prev_reset_epoch) > _RESET_ROLLOVER_TOLERANCE_SECONDS
        )
        big_jump = isinstance(prev_remaining, (int, float)) and (remaining_pct - float(prev_remaining)) >= _RESET_JUMP_PCT

        if reset_rolled or big_jump:
            fired: dict[str, dict[str, Any]] = {}
            samples: list[dict[str, Any]] = []
        else:
            prev_fired = prev.get("fired_tiers")
            fired = {k: dict(v) for k, v in prev_fired.items() if isinstance(v, dict)} if isinstance(prev_fired, dict) else {}
            prev_samples = prev.get("samples")
            samples = [dict(item) for item in prev_samples if isinstance(item, dict)] if isinstance(prev_samples, list) else []

        cutoff = now_utc - timedelta(seconds=_MAX_SAMPLE_AGE_SECONDS)
        samples = [
            item
            for item in samples
            if (sample_at := parse_utc(item.get("at"))) is not None and sample_at >= cutoff
        ]
        samples.append({"at": iso_utc(now_utc), "remaining_pct": remaining_pct})
        if len(samples) > _MAX_SAMPLES_PER_POOL:
            samples = samples[-_MAX_SAMPLES_PER_POOL:]

        for tier_key in list(fired.keys()):
            try:
                tier_val = float(tier_key)
            except ValueError:
                continue
            if remaining_pct > tier_val + hysteresis_pct:
                del fired[tier_key]

        db_rate = burn_rates_pct_per_hour.get(provider) if burn_rates_pct_per_hour and not codex else None
        if db_rate is not None and db_rate >= _MIN_BURN_RATE_PCT_PER_HOUR:
            burn_rate = round(float(db_rate), 2)
        else:
            sample_rate = compute_sample_burn_rate_pct_per_hour(samples)
            burn_rate = sample_rate if sample_rate is not None and sample_rate >= _MIN_BURN_RATE_PCT_PER_HOUR else db_rate

        eta_seconds = estimate_eta_to_floor_seconds(
            remaining_pct,
            floor_pct=floor_pct,
            burn_rate_pct_per_hour=burn_rate,
        )

        committed_fired = dict(fired)
        at_downgrade = remaining_pct <= floor_pct or (provider == "gemini" and exhausted)
        if at_downgrade:
            if downgrade_key not in fired:
                message = format_quota_warning_message(
                    provider=provider,
                    tier_pct=downgrade_tier_int,
                    is_downgrade=True,
                    remaining_pct=remaining_pct,
                    floor_pct=floor_pct,
                    burn_rate_pct_per_hour=burn_rate,
                    eta_to_floor_seconds=0.0,
                    resets_at=resets_at,
                    resets_in_seconds=resets_in_seconds,
                )
                events.append(
                    QuotaWarningEvent(
                        provider=provider,
                        tier_pct=downgrade_tier_int,
                        is_downgrade=True,
                        remaining_pct=remaining_pct,
                        burn_rate_pct_per_hour=burn_rate,
                        eta_to_floor_seconds=0.0,
                        resets_at=iso_utc(resets_at) if resets_at is not None else None,
                        message=message,
                    )
                )
                stamp = {"at": iso_utc(now_utc), "remaining_pct": remaining_pct}
                for early_tier in sorted_early:
                    committed_fired.setdefault(str(early_tier), stamp)
                committed_fired[downgrade_key] = stamp
        else:
            crossed = [
                tier for tier in sorted_early
                if remaining_pct <= float(tier) and (not codex or remaining_pct < CODEX_WEEKLY_FLOOR)
            ]
            unfired = [tier for tier in crossed if str(tier) not in fired]
            if unfired:
                chosen_tier = min(unfired)
                message = format_quota_warning_message(
                    provider=provider,
                    tier_pct=chosen_tier,
                    is_downgrade=False,
                    remaining_pct=remaining_pct,
                    floor_pct=floor_pct,
                    burn_rate_pct_per_hour=burn_rate,
                    eta_to_floor_seconds=eta_seconds,
                    resets_at=resets_at,
                    resets_in_seconds=resets_in_seconds,
                )
                events.append(
                    QuotaWarningEvent(
                        provider=provider,
                        tier_pct=chosen_tier,
                        is_downgrade=False,
                        remaining_pct=remaining_pct,
                        burn_rate_pct_per_hour=burn_rate,
                        eta_to_floor_seconds=eta_seconds,
                        resets_at=iso_utc(resets_at) if resets_at is not None else None,
                        message=message,
                    )
                )
                stamp = {"at": iso_utc(now_utc), "remaining_pct": remaining_pct}
                for tier in crossed:
                    committed_fired[str(tier)] = stamp

        base_entry = {
            "window_reset_epoch": resets_epoch if resets_epoch is not None else prev_reset_epoch,
            "last_remaining_pct": remaining_pct,
            "samples": samples,
        }
        tracking_pools[provider] = {**base_entry, "fired_tiers": fired}
        committed_pools[provider] = {**base_entry, "fired_tiers": committed_fired}

    if accounts is None:
        return events, {"pools": tracking_pools}, {"pools": committed_pools}

    from app.modules.pools.quota_warning_accounts import evaluate_account_quota_warnings

    acct_events, tracking_accounts, committed_accounts = evaluate_account_quota_warnings(
        accounts,
        pools=pools,
        now=now_utc,
        state=state,
        burn_rates_by_account=account_burn_rates_pct_per_hour,
        floor_share=floor_share,
        early_tiers_pct=early_tiers_pct,
        hysteresis_pct=hysteresis_pct,
        providers=per_account_providers,
    )
    events.extend(acct_events)
    return (
        events,
        {"pools": tracking_pools, "accounts": tracking_accounts},
        {"pools": committed_pools, "accounts": committed_accounts},
    )
