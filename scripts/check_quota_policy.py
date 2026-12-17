#!/usr/bin/env python3

from __future__ import annotations

import asyncio
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app.main
from app.core.config.settings_gemini_fields import GeminiSettingsFields
from app.core.providers.gemini_models import GEMINI_MODEL_REGISTRY, GEMINI_NEON_MODEL
from app.modules.accounts.schemas import AccountSummary, AccountUsage
from app.modules.pools import quota_warning_alert
from app.modules.pools.headroom import _gemini_headroom, provider_headroom
from app.modules.pools.quota_warning_alert import (
    QuotaWarningAlertScheduler,
    build_quota_warning_alert_scheduler,
    compute_account_burn_rate_pct_per_hour,
    compute_pool_burn_rate_pct_per_hour,
    estimate_eta_to_floor_seconds,
    evaluate_quota_warning_alerts,
)
from app.modules.pools.schemas import PoolSummary
from app.modules.proxy.gemini_background_policy import apply_gemini_background_breaker
from app.modules.proxy.gemini_errors import GeminiGatewayError
from app.modules.usage.repository import UsageHistorySnapshot
from scripts.check_codex_pace import check_codex_pace

_RAW_JARGON_RE = re.compile(r"(/[a-z]+/[a-z0-9._-]+/|gemini-\d|acct_|uuid|[0-9a-f]{12,})", re.IGNORECASE)


def _summary(account_id: str, weekly_remaining_pct: float) -> AccountSummary:
    return AccountSummary(
        account_id=account_id,
        provider="gemini",
        email=f"{account_id}@example.test",
        display_name=account_id,
        plan_type="pro",
        status="active",
        usage=AccountUsage(
            primary_remaining_percent=80.0,
            secondary_remaining_percent=weekly_remaining_pct,
        ),
        window_minutes_primary=300,
        window_minutes_secondary=10080,
    )


def _pool_summary(weekly_remaining_pct: float) -> PoolSummary:
    return PoolSummary(
        id="gemini",
        provider="gemini",
        kind="weekly",
        accounts=2,
        eligible_accounts=2,
        headroom_percent=weekly_remaining_pct,
        weekly_remaining_percent=weekly_remaining_pct,
        five_hour_remaining_percent=80.0,
        status="ok" if weekly_remaining_pct > 0 else "exhausted",
    )


def _assert_plain_english(message: str) -> None:
    assert not _RAW_JARGON_RE.search(message), f"Alert message contains raw ID/path/slug: {message}"
    assert len(message) <= 400, f"Alert message too long ({len(message)} chars): {message}"


def check_thresholds() -> None:
    fields = GeminiSettingsFields()
    assert fields.gemini_background_weekly_floor_share == 0.05, (
        f"Expected default gemini_background_weekly_floor_share=0.05, got {fields.gemini_background_weekly_floor_share}"
    )

    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
    choice = GEMINI_MODEL_REGISTRY.get(GEMINI_NEON_MODEL)
    assert choice is not None, f"Missing {GEMINI_NEON_MODEL} in GEMINI_MODEL_REGISTRY"
    bg_headers = {"x-agent-lb-priority": "background"}
    interactive_headers = {"x-agent-lb-priority": "interactive"}

    for pct in (6.0, 10.0, 15.0, 25.0, 29.0, 50.0, 100.0):
        share = pct / 100.0
        hr = provider_headroom([_summary("seat-1", pct)], now=now, workers_per_account=2, provider="gemini")
        assert hr["background_downgrade"] is False, f"provider_headroom downgraded at {pct}%: {hr}"
        ghr = _gemini_headroom(_pool_summary(pct), now=now, workers_per_account=2)
        assert ghr["background_downgrade"] is False, f"_gemini_headroom downgraded at {pct}%: {ghr}"
        resolved, downgraded = apply_gemini_background_breaker(
            api_key=None,
            choice=choice,
            headers=bg_headers,
            weekly_remaining_share=share,
        )
        assert downgraded is False and resolved.canonical_model == choice.canonical_model, (
            f"apply_gemini_background_breaker downgraded at {pct}% to {resolved.canonical_model}"
        )

    for pct in (5.0, 3.0, 1.0, 0.0):
        share = pct / 100.0
        hr = provider_headroom([_summary("seat-1", pct)], now=now, workers_per_account=2, provider="gemini")
        assert hr["background_downgrade"] is True, f"provider_headroom failed to downgrade at {pct}%: {hr}"
        ghr = _gemini_headroom(_pool_summary(pct), now=now, workers_per_account=2)
        assert ghr["background_downgrade"] is True, f"_gemini_headroom failed to downgrade at {pct}%: {ghr}"

        inter_model, inter_down = apply_gemini_background_breaker(
            api_key=None,
            choice=choice,
            headers=interactive_headers,
            weekly_remaining_share=share,
        )
        assert inter_down is False and inter_model.canonical_model == choice.canonical_model, (
            f"Interactive request downgraded at {pct}%"
        )

        if pct > 0.0:
            resolved, downgraded = apply_gemini_background_breaker(
                api_key=None,
                choice=choice,
                headers=bg_headers,
                weekly_remaining_share=share,
            )
            assert downgraded is True and resolved.canonical_model != choice.canonical_model, (
                f"Background request failed to downgrade at {pct}%"
            )
        else:
            try:
                apply_gemini_background_breaker(
                    api_key=None,
                    choice=choice,
                    headers=bg_headers,
                    weekly_remaining_share=0.0,
                )
            except GeminiGatewayError as exc:
                assert exc.code == "gemini_background_weekly_breaker"
            else:
                raise AssertionError("Expected 0% background request to shed with GeminiGatewayError")


def check_burn_rate_and_eta() -> None:
    t0 = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(hours=2)
    history = {
        "seat-a": [
            UsageHistorySnapshot(id=1, account_id="seat-a", used_percent=60.0, recorded_at=t0, reset_at=1800000000.0, window_minutes=10080),
            UsageHistorySnapshot(id=2, account_id="seat-a", used_percent=72.0, recorded_at=t1, reset_at=1800000000.0, window_minutes=10080),
        ],
        "seat-b": [
            UsageHistorySnapshot(id=3, account_id="seat-b", used_percent=100.0, recorded_at=t0, reset_at=1800000000.0, window_minutes=10080),
            UsageHistorySnapshot(id=4, account_id="seat-b", used_percent=100.0, recorded_at=t1, reset_at=1800000000.0, window_minutes=10080),
        ],
    }
    rate = compute_pool_burn_rate_pct_per_hour(history, ["seat-a", "seat-b"])
    assert rate == 3.0, f"Expected pool burn rate 3.0%/hr, got {rate}"
    eta = estimate_eta_to_floor_seconds(20.0, floor_pct=5.0, burn_rate_pct_per_hour=rate)
    assert eta == 5.0 * 3600.0, f"Expected ETA 5h (18000s), got {eta}"


def check_early_warnings_and_dedupe() -> None:
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
    reset_iso = "2026-12-13T18:00:00Z"
    burn_rates = {"gemini": 2.5}
    state: dict = {"pools": {}}

    def run_step(remaining_pct: float, *, offset_min: int, resets_at: str = reset_iso) -> list:
        nonlocal state
        step_now = now + timedelta(minutes=offset_min)
        pools = {
            "gemini": {
                "accounts": 4,
                "usable": 2 if remaining_pct > 0 else 0,
                "exhausted": remaining_pct <= 0,
                "weekly_remaining_share": remaining_pct / 100.0,
                "resets_at": resets_at,
                "resets_in_seconds": int((datetime.fromisoformat(resets_at.replace("Z", "+00:00")) - step_now).total_seconds()),
            }
        }
        events, _tracking, committed = evaluate_quota_warning_alerts(
            pools,
            now=step_now,
            state=state,
            burn_rates_pct_per_hour=burn_rates,
            floor_share=0.05,
        )
        state = committed
        return events

    assert run_step(30.0, offset_min=0) == []
    assert run_step(26.0, offset_min=5) == []

    ev_25 = run_step(25.0, offset_min=10)
    assert len(ev_25) == 1 and ev_25[0].tier_pct == 25 and ev_25[0].is_downgrade is False
    assert "25.0%" in ev_25[0].message and "2.5%/hr" in ev_25[0].message and "8h" in ev_25[0].message and "5%" in ev_25[0].message
    _assert_plain_english(ev_25[0].message)

    assert run_step(24.0, offset_min=15) == []
    assert run_step(27.0, offset_min=20) == []
    assert run_step(24.5, offset_min=25) == []

    ev_15 = run_step(15.0, offset_min=30)
    assert len(ev_15) == 1 and ev_15[0].tier_pct == 15 and ev_15[0].is_downgrade is False
    assert "15.0%" in ev_15[0].message and "2.5%/hr" in ev_15[0].message and "4h" in ev_15[0].message
    _assert_plain_english(ev_15[0].message)
    assert run_step(14.0, offset_min=35) == []

    ev_10 = run_step(10.0, offset_min=40)
    assert len(ev_10) == 1 and ev_10[0].tier_pct == 10 and ev_10[0].is_downgrade is False
    assert "10.0%" in ev_10[0].message and "2.5%/hr" in ev_10[0].message and "2h" in ev_10[0].message
    _assert_plain_english(ev_10[0].message)
    assert run_step(9.0, offset_min=45) == []

    ev_5 = run_step(5.0, offset_min=50)
    assert len(ev_5) == 1 and ev_5[0].tier_pct == 5 and ev_5[0].is_downgrade is True
    assert "5.0%" in ev_5[0].message and "auto-downgrading" in ev_5[0].message
    _assert_plain_english(ev_5[0].message)
    assert run_step(3.0, offset_min=55) == []
    assert run_step(0.0, offset_min=60) == []

    next_reset_iso = "2026-12-20T18:00:00Z"
    assert run_step(100.0, offset_min=120, resets_at=next_reset_iso) == []
    ev_25_again = run_step(24.0, offset_min=180, resets_at=next_reset_iso)
    assert len(ev_25_again) == 1 and ev_25_again[0].tier_pct == 25 and ev_25_again[0].is_downgrade is False

    state = {"pools": {}}
    ev_jump = run_step(14.0, offset_min=200, resets_at=next_reset_iso)
    assert len(ev_jump) == 1 and ev_jump[0].tier_pct == 15 and ev_jump[0].is_downgrade is False
    assert run_step(16.0, offset_min=205, resets_at=next_reset_iso) == []


def check_per_account_missing_resets_and_mirror() -> None:
    now = datetime(2026, 12, 11, 18, 0, tzinfo=timezone.utc)
    five_h_reset = now + timedelta(hours=3)
    weekly_reset = now + timedelta(days=5)

    usable_seat = AccountSummary(
        account_id="seat-astra-personal",
        provider="openai",
        email="personal@example.test",
        display_name="Dot reserve",
        alias="Dot reserve",
        plan_type="plus",
        status="active",
        usage=AccountUsage(primary_remaining_percent=22.0, secondary_remaining_percent=20.0),
        window_minutes_primary=300,
        window_minutes_secondary=10080,
        reset_at_primary=five_h_reset,
        reset_at_secondary=weekly_reset,
    )
    hr = provider_headroom([usable_seat], now=now, workers_per_account=2, provider="openai")
    assert hr["resets_at"] is not None and hr["weekly_resets_at"] is not None and hr["five_hour_resets_at"] is not None, (
        f"Expected non-null reset estimates on early warning headroom: {hr}"
    )

    pools = {
        "openai": {
            "accounts": 2,
            "usable": 2,
            "exhausted": False,
            "weekly_remaining_share": 0.65,
            "five_hour_remaining_share": 0.62,
            "resets_at": weekly_reset.isoformat().replace("+00:00", "Z"),
            "weekly_resets_at": weekly_reset.isoformat().replace("+00:00", "Z"),
            "five_hour_resets_at": five_h_reset.isoformat().replace("+00:00", "Z"),
        }
    }
    state: dict = {"pools": {}, "accounts": {}}
    burn_rates = {("seat-personal", "5h"): 10.0, ("seat-personal", "weekly"): 2.0}

    accounts_step1 = [
        {
            "id": "seat-pro",
            "label": "openai 267eba",
            "provider": "openai",
            "status": "active",
            "stale": False,
            "windows": [
                {"kind": "weekly", "remaining_pct": 90.0, "resets_at": weekly_reset.isoformat().replace("+00:00", "Z")},
            ],
        },
        {
            "id": "seat-personal",
            "label": "Dot reserve",
            "provider": "openai",
            "status": "active",
            "stale": False,
            "windows": [
                {"kind": "5h", "remaining_pct": 24.0, "resets_at": five_h_reset.isoformat().replace("+00:00", "Z")},
                {"kind": "weekly", "remaining_pct": 14.0, "resets_at": None},
            ],
        },
    ]
    weekly = accounts_step1[0]
    accounts_step1.extend([
        {**weekly, "id": "empty", "windows": []},
        {**weekly, "id": "limited", "status": "rate_limited"},
        {**weekly, "id": "low", "windows": [{"kind": "weekly", "remaining_pct": 4.0}]},
    ])
    ev1, _trk1, state = evaluate_quota_warning_alerts(
        pools,
        now=now,
        state=state,
        accounts=accounts_step1,
        account_burn_rates_pct_per_hour=burn_rates,
        per_account_providers=("openai",),
    )
    by_key1 = {(e.account_id, e.window, e.kind): e for e in ev1}
    assert not any(e.account_id == "seat-pro" for e in ev1)
    assert ("empty", "5h", "missing_data") in by_key1
    assert ("empty", "weekly", "missing_data") in by_key1
    assert ("limited", "5h", "missing_data") in by_key1
    assert by_key1[("low", "weekly", "threshold")].is_downgrade
    assert ("seat-personal", "5h", "threshold") in by_key1, f"Expected 5h alert for seat-personal, got {ev1}"
    assert ("seat-personal", "weekly", "threshold") in by_key1, f"Expected weekly alert for seat-personal, got {ev1}"
    assert by_key1[("seat-personal", "5h", "threshold")].tier_pct == 25
    assert "5-hour" in by_key1[("seat-personal", "5h", "threshold")].message
    assert "resets" in by_key1[("seat-personal", "5h", "threshold")].message
    assert by_key1[("seat-personal", "weekly", "threshold")].tier_pct == 15
    assert "est. resets" in by_key1[("seat-personal", "weekly", "threshold")].message
    for event in ev1:
        _assert_plain_english(event.message)

    ev2, _trk2, state = evaluate_quota_warning_alerts(
        pools,
        now=now + timedelta(minutes=5),
        state=state,
        accounts=accounts_step1,
        account_burn_rates_pct_per_hour=burn_rates,
        per_account_providers=("openai",),
    )
    assert ev2 == [], f"Expected full deduplication on repeat poll, got {ev2}"

    stale_accounts = [
        {
            "id": "seat-stale",
            "label": "openai a1b2c3",
            "provider": "openai",
            "status": "active",
            "stale": True,
            "windows": [
                {"kind": "5h", "remaining_pct": 5.0, "resets_at": None},
                {"kind": "weekly", "remaining_pct": 10.0, "resets_at": None},
            ],
        }
    ]
    ev_stale, _trk_s, stale_state = evaluate_quota_warning_alerts(
        pools,
        now=now + timedelta(minutes=10),
        state={"pools": {}, "accounts": {}},
        accounts=stale_accounts,
        per_account_providers=("openai",),
    )
    assert len(ev_stale) == 2 and all(e.kind == "missing_data" and "stale" in e.message for e in ev_stale), (
        f"Expected stale missing_data alerts instead of false threshold alerts, got {ev_stale}"
    )
    ev_stale_repeat, _trk_s2, _st2 = evaluate_quota_warning_alerts(
        pools,
        now=now + timedelta(minutes=15),
        state=stale_state,
        accounts=stale_accounts,
        per_account_providers=("openai",),
    )
    assert ev_stale_repeat == [], f"Expected stale missing_data alert to deduplicate, got {ev_stale_repeat}"

    next_5h = five_h_reset + timedelta(hours=5)
    recovered_pro_and_rolled_5h = [
        {
            "id": "seat-pro",
            "label": "openai 267eba",
            "provider": "openai",
            "status": "active",
            "stale": False,
            "windows": [
                {"kind": "5h", "remaining_pct": 80.0, "resets_at": next_5h.isoformat().replace("+00:00", "Z")},
                {"kind": "weekly", "remaining_pct": 90.0, "resets_at": weekly_reset.isoformat().replace("+00:00", "Z")},
            ],
        },
        {
            "id": "seat-personal",
            "label": "Dot reserve",
            "provider": "openai",
            "status": "active",
            "stale": False,
            "windows": [
                {"kind": "5h", "remaining_pct": 23.0, "resets_at": next_5h.isoformat().replace("+00:00", "Z")},
                {"kind": "weekly", "remaining_pct": 14.0, "resets_at": weekly_reset.isoformat().replace("+00:00", "Z")},
            ],
        },
    ]
    ev_roll, _trk_r, state = evaluate_quota_warning_alerts(
        pools,
        now=now + timedelta(hours=4),
        state=state,
        accounts=recovered_pro_and_rolled_5h,
        account_burn_rates_pct_per_hour=burn_rates,
        per_account_providers=("openai",),
    )
    assert len(ev_roll) == 1 and ev_roll[0].account_id == "seat-personal" and ev_roll[0].window == "5h" and ev_roll[0].tier_pct == 25, (
        f"Expected rolled 5h window to re-arm while weekly stays deduped, got {ev_roll}"
    )

    t0 = now - timedelta(hours=1)
    acct_rate = compute_account_burn_rate_pct_per_hour(
        [
            UsageHistorySnapshot(id=1, account_id="seat-personal", used_percent=50.0, recorded_at=t0, reset_at=1800000000.0, window_minutes=300),
            UsageHistorySnapshot(id=2, account_id="seat-personal", used_percent=65.0, recorded_at=now, reset_at=1800000000.0, window_minutes=300),
        ]
    )
    assert acct_rate == 15.0, f"Expected per-account 5h burn rate 15.0%/hr, got {acct_rate}"

    mirror_settings = SimpleNamespace(
        quota_warning_alert_interval_seconds=300,
        quota_warning_alert_target="bot",
        quota_warning_alert_state_path=Path("/tmp/unused-mirror-state.json"),
        quota_warning_alert_hysteresis_pct=3.0,
        quota_warning_alert_burn_window_hours=6,
        quota_warning_alert_enabled=True,
        federation_peer_url="https://primary.example.test",
    )
    primary_settings = SimpleNamespace(**{**mirror_settings.__dict__, "federation_peer_url": None})
    with patch.object(quota_warning_alert, "get_settings", return_value=mirror_settings):
        mirror_sched = build_quota_warning_alert_scheduler()
    with patch.object(quota_warning_alert, "get_settings", return_value=primary_settings):
        primary_sched = build_quota_warning_alert_scheduler()
    assert mirror_sched.enabled is False, "Federation mirror scheduler must be disabled to prevent duplicate host alerts"
    assert primary_sched.enabled is True, "Primary scheduler must remain enabled"

    delivered: list[tuple[str, str]] = []
    disabled_sched = QuotaWarningAlertScheduler(
        interval_seconds=300,
        target="bot",
        state_path=Path("/tmp/unused-mirror-state.json"),
        hysteresis_pct=3.0,
        burn_window_hours=6,
        enabled=False,
        deliver=lambda target, msg: (delivered.append((target, msg)) or True),
    )
    assert asyncio.run(disabled_sched.check_once()) == [] and delivered == []


def main() -> int:
    assert hasattr(app.main, "build_quota_warning_alert_scheduler"), "app.main must wire build_quota_warning_alert_scheduler"
    check_thresholds()
    check_codex_pace()
    check_burn_rate_and_eta()
    check_early_warnings_and_dedupe()
    check_per_account_missing_resets_and_mirror()
    print(
        "quota policy: ok (floor=5%, early_tiers=25/15/10%, per-account 5h+weekly, missing-data, reset estimates, mirror suppression verified)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
