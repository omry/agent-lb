from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from app.modules.pools.quota_warning_eval import (
    _MAX_SAMPLE_AGE_SECONDS,
    _MAX_SAMPLES_PER_POOL,
    _MIN_BURN_RATE_PCT_PER_HOUR,
    _PROVIDER_LABELS,
    _RESET_JUMP_PCT,
    _RESET_ROLLOVER_TOLERANCE_SECONDS,
    EARLY_WARNING_TIERS_PCT,
    QuotaWarningEvent,
    compute_sample_burn_rate_pct_per_hour,
    estimate_eta_to_floor_seconds,
    format_quota_warning_message,
    iso_utc,
    parse_utc,
    utc_dt,
)

_MONITORED_STATUSES = frozenset({"active", "rate_limited", "quota_exceeded"})
_DUAL_WINDOW_PROVIDERS = frozenset({"openai", "anthropic", "gemini"})
_MONITORED_WINDOWS: tuple[str, ...] = ("5h", "weekly")
_FIVE_HOUR_ROLLOVER_TOLERANCE_SECONDS = 900
_LONG_HEX_RE = re.compile(r"[0-9a-f]{12,}", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[^\s@<>\"']+@[^\s@<>\"']+")


def _safe_subject_label(provider: str, raw_label: object, account_id: str) -> str:
    text = str(raw_label or "").strip()
    if text and not _EMAIL_RE.search(text) and not _LONG_HEX_RE.search(text) and "acct_" not in text.lower():
        return text[:60]
    suffix = re.sub(r"[^a-zA-Z0-9]", "", account_id)[-6:] or "seat"
    return f"{provider} {suffix}"


def _window_label(window: str) -> str:
    return "5-hour" if window == "5h" else window


def _provider_label(provider: str) -> str:
    return _PROVIDER_LABELS.get(provider, provider.capitalize())


def format_missing_data_warning_message(
    *,
    provider: str,
    subject_label: str,
    window: str,
    reason: str,
) -> str:
    label = _provider_label(provider)
    win_label = _window_label(window)
    if reason == "stale":
        return (
            f"{label} ({subject_label}) {win_label} quota telemetry is stale; "
            f"cannot verify {win_label} headroom until usage refreshes."
        )
    return (
        f"{label} ({subject_label}) has no {win_label} quota reading; "
        f"cannot verify {win_label} headroom."
    )


def _expected_windows(provider: str, windows_by_kind: Mapping[str, Mapping[str, Any]]) -> list[str]:
    if provider in _DUAL_WINDOW_PROVIDERS:
        return list(_MONITORED_WINDOWS)
    return [kind for kind in _MONITORED_WINDOWS if kind in windows_by_kind]


def _resolve_window_reset(
    window: Mapping[str, Any] | None,
    *,
    window_kind: str,
    pool: Mapping[str, Any] | None,
    now_utc: datetime,
) -> tuple[datetime | None, int | None, bool]:
    resets_at = parse_utc(window.get("resets_at")) if window is not None else None
    estimated = False
    if resets_at is None and pool is not None:
        pool_key = "five_hour_resets_at" if window_kind == "5h" else "weekly_resets_at"
        resets_at = parse_utc(pool.get(pool_key))
        if resets_at is None and window_kind == "weekly":
            resets_at = parse_utc(pool.get("resets_at"))
        if resets_at is not None:
            estimated = True
    if resets_at is None:
        return None, None, False
    resets_in = max(0, int(round((resets_at - now_utc).total_seconds())))
    return resets_at, resets_in, estimated


def evaluate_account_quota_warnings(
    accounts: Sequence[Mapping[str, Any]],
    *,
    pools: Mapping[str, Mapping[str, Any]],
    now: datetime,
    state: dict[str, Any],
    burn_rates_by_account: Mapping[tuple[str, str], float | None] | None = None,
    floor_share: float = 0.05,
    early_tiers_pct: Sequence[int] = EARLY_WARNING_TIERS_PCT,
    hysteresis_pct: float = 3.0,
    providers: Sequence[str] | None = None,
) -> tuple[list[QuotaWarningEvent], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    now_utc = utc_dt(now)
    floor_pct = round(max(0.0, min(1.0, floor_share)) * 100.0, 2)
    downgrade_tier_int = int(round(floor_pct))
    downgrade_key = str(downgrade_tier_int)
    sorted_early = sorted({int(tier) for tier in early_tiers_pct if float(tier) > floor_pct}, reverse=True)
    allowed_providers = {str(p).strip().lower() for p in providers} if providers is not None else None
    prev_accounts = state.get("accounts") if isinstance(state.get("accounts"), dict) else {}
    tracking_accounts: dict[str, dict[str, Any]] = {}
    committed_accounts: dict[str, dict[str, Any]] = {}
    events: list[QuotaWarningEvent] = []

    ordered_accounts = sorted(
        accounts,
        key=lambda row: (str(row.get("provider") or ""), str(row.get("id") or "")),
    )

    for account in ordered_accounts:
        account_id = str(account.get("id") or "").strip()
        provider = str(account.get("provider") or "").strip().lower()
        status = str(account.get("status") or "").strip().lower()
        if not account_id or not provider or status not in _MONITORED_STATUSES:
            continue
        if allowed_providers is not None and provider not in allowed_providers:
            continue

        subject_label = _safe_subject_label(provider, account.get("label"), account_id)
        stale = bool(account.get("stale"))
        raw_windows = account.get("windows") if isinstance(account.get("windows"), list) else []
        windows_by_kind: dict[str, Mapping[str, Any]] = {}
        for item in raw_windows:
            if isinstance(item, Mapping):
                kind = str(item.get("kind") or "").strip()
                if kind and kind not in windows_by_kind:
                    windows_by_kind[kind] = item

        expected = _expected_windows(provider, windows_by_kind)
        if (
            provider == "openai"
            and status == "active"
            and account.get("usable", True)
            and not stale
            and "5h" not in windows_by_kind
            and isinstance(windows_by_kind.get("weekly", {}).get("remaining_pct"), (int, float))
        ):
            expected = ["weekly"]
        if not expected:
            continue

        prev_acct = prev_accounts.get(account_id) if isinstance(prev_accounts.get(account_id), dict) else {}
        tracking_acct: dict[str, Any] = {}
        committed_acct: dict[str, Any] = {}
        pool = pools.get(provider)

        for win_kind in expected:
            prev_win = prev_acct.get(win_kind) if isinstance(prev_acct.get(win_kind), dict) else {}
            win_data = windows_by_kind.get(win_kind)
            raw_rem = win_data.get("remaining_pct") if win_data is not None else None

            missing_reason: str | None = None
            if stale:
                missing_reason = "stale"
            elif win_data is None or not isinstance(raw_rem, (int, float)):
                missing_reason = "missing_window"

            if missing_reason is not None:
                prev_reason = prev_win.get("missing_reason")
                base_missing = {
                    "window_reset_epoch": prev_win.get("window_reset_epoch"),
                    "last_remaining_pct": prev_win.get("last_remaining_pct"),
                    "samples": list(prev_win.get("samples")) if isinstance(prev_win.get("samples"), list) else [],
                    "fired_tiers": dict(prev_win.get("fired_tiers")) if isinstance(prev_win.get("fired_tiers"), dict) else {},
                }
                if prev_reason == missing_reason:
                    entry = {
                        **base_missing,
                        "missing_reason": prev_reason,
                        "missing_alerted_at": prev_win.get("missing_alerted_at"),
                    }
                    tracking_acct[win_kind] = entry
                    committed_acct[win_kind] = dict(entry)
                else:
                    msg = format_missing_data_warning_message(
                        provider=provider,
                        subject_label=subject_label,
                        window=win_kind,
                        reason=missing_reason,
                    )
                    events.append(
                        QuotaWarningEvent(
                            provider=provider,
                            tier_pct=0,
                            is_downgrade=False,
                            remaining_pct=None,
                            burn_rate_pct_per_hour=None,
                            eta_to_floor_seconds=None,
                            resets_at=None,
                            message=msg,
                            scope="account",
                            account_id=account_id,
                            account_label=subject_label,
                            window=win_kind,
                            kind="missing_data",
                        )
                    )
                    tracking_acct[win_kind] = {
                        **base_missing,
                        "missing_reason": prev_reason,
                        "missing_alerted_at": prev_win.get("missing_alerted_at"),
                    }
                    committed_acct[win_kind] = {
                        **base_missing,
                        "missing_reason": missing_reason,
                        "missing_alerted_at": iso_utc(now_utc),
                    }
                continue

            remaining_pct = round(max(0.0, min(100.0, float(raw_rem))), 2)
            resets_at, resets_in_seconds, reset_estimated = _resolve_window_reset(
                win_data,
                window_kind=win_kind,
                pool=pool,
                now_utc=now_utc,
            )
            resets_epoch = int(resets_at.timestamp()) if resets_at is not None else None

            prev_reset_epoch = prev_win.get("window_reset_epoch")
            prev_remaining = prev_win.get("last_remaining_pct")
            rollover_tol = _FIVE_HOUR_ROLLOVER_TOLERANCE_SECONDS if win_kind == "5h" else _RESET_ROLLOVER_TOLERANCE_SECONDS
            reset_rolled = (
                resets_epoch is not None
                and isinstance(prev_reset_epoch, int)
                and abs(resets_epoch - prev_reset_epoch) > rollover_tol
            )
            big_jump = isinstance(prev_remaining, (int, float)) and (remaining_pct - float(prev_remaining)) >= _RESET_JUMP_PCT

            if reset_rolled or big_jump:
                fired: dict[str, dict[str, Any]] = {}
                samples: list[dict[str, Any]] = []
            else:
                prev_fired = prev_win.get("fired_tiers")
                fired = {k: dict(v) for k, v in prev_fired.items() if isinstance(v, dict)} if isinstance(prev_fired, dict) else {}
                prev_samples = prev_win.get("samples")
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

            db_rate = burn_rates_by_account.get((account_id, win_kind)) if burn_rates_by_account else None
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
            at_downgrade = remaining_pct <= floor_pct
            if at_downgrade:
                if downgrade_key not in fired:
                    msg = format_quota_warning_message(
                        provider=provider,
                        tier_pct=downgrade_tier_int,
                        is_downgrade=True,
                        remaining_pct=remaining_pct,
                        floor_pct=floor_pct,
                        burn_rate_pct_per_hour=burn_rate,
                        eta_to_floor_seconds=0.0,
                        resets_at=resets_at,
                        resets_in_seconds=resets_in_seconds,
                        window=win_kind,
                        subject_label=subject_label,
                        reset_estimated=reset_estimated,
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
                            message=msg,
                            scope="account",
                            account_id=account_id,
                            account_label=subject_label,
                            window=win_kind,
                            kind="threshold",
                        )
                    )
                    stamp = {"at": iso_utc(now_utc), "remaining_pct": remaining_pct}
                    for early_tier in sorted_early:
                        committed_fired.setdefault(str(early_tier), stamp)
                    committed_fired[downgrade_key] = stamp
            else:
                crossed = [tier for tier in sorted_early if remaining_pct <= float(tier)]
                unfired = [tier for tier in crossed if str(tier) not in fired]
                if unfired:
                    chosen_tier = min(unfired)
                    msg = format_quota_warning_message(
                        provider=provider,
                        tier_pct=chosen_tier,
                        is_downgrade=False,
                        remaining_pct=remaining_pct,
                        floor_pct=floor_pct,
                        burn_rate_pct_per_hour=burn_rate,
                        eta_to_floor_seconds=eta_seconds,
                        resets_at=resets_at,
                        resets_in_seconds=resets_in_seconds,
                        window=win_kind,
                        subject_label=subject_label,
                        reset_estimated=reset_estimated,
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
                            message=msg,
                            scope="account",
                            account_id=account_id,
                            account_label=subject_label,
                            window=win_kind,
                            kind="threshold",
                        )
                    )
                    stamp = {"at": iso_utc(now_utc), "remaining_pct": remaining_pct}
                    for tier in crossed:
                        committed_fired[str(tier)] = stamp

            base_entry = {
                "window_reset_epoch": resets_epoch if resets_epoch is not None else prev_reset_epoch,
                "last_remaining_pct": remaining_pct,
                "samples": samples,
                "missing_reason": None,
                "missing_alerted_at": None,
            }
            tracking_acct[win_kind] = {**base_entry, "fired_tiers": fired}
            committed_acct[win_kind] = {**base_entry, "fired_tiers": committed_fired}

        if tracking_acct:
            tracking_accounts[account_id] = tracking_acct
            committed_accounts[account_id] = committed_acct

    return events, tracking_accounts, committed_accounts
