from datetime import UTC, datetime, timedelta

from app.modules.accounts.schemas import AccountSummary, AccountUsage
from app.modules.pools.headroom import provider_headroom
from app.modules.pools.pace_curve import CODEX_WEEKLY_FLOOR, account_input, plan_factor, pool_pace
from app.modules.pools.quota_warning_eval import evaluate_quota_warning_alerts


def check_codex_pace() -> None:
    now = datetime.now(UTC)
    assert plan_factor("openai", "ProMax") == plan_factor("openai", "pro") == 1
    assert plan_factor("openai", "unknown") is None

    def summary(key: str, plan: str, remaining: float, status: str) -> AccountSummary:
        return AccountSummary(
            provider="openai",
            account_id=key,
            email="",
            display_name="",
            plan_type=plan,
            status=status,
            quota_observed_at=now,
            usage=AccountUsage(secondary_remaining_percent=remaining),
            window_minutes_secondary=10080,
            reset_at_secondary=now + timedelta(days=5),
        )

    blocked = summary("blocked", "promax", 0, "quota_exceeded")
    expired = summary("expired", "pro", 95, "active")
    expired.quota_observed_at = now - timedelta(hours=2)
    for pct in (93.0, 15.0, 14.9):
        active = summary("active", "pro", pct, "active")
        for peer in (blocked, expired):
            rows = [active, peer]
            pool = provider_headroom(rows, now=now, workers_per_account=4, provider="openai")
            unknown = peer is expired and pct < 15
            assert pool["best_usable_weekly_remaining_share"] == (None if unknown else pct / 100)
            assert pool["fallback_eligible"] == (pct >= 15)
            events, _, _ = evaluate_quota_warning_alerts({"openai": pool}, now=now, state={})
            assert bool(events) == (pct < 15 and not unknown)
            accounts = [account_input(row) for row in rows]
            assert all(accounts)
            result = pool_pace(
                accounts, now, fast=2, slow=2, previous={"tier": "critical"}, weekly_floor=CODEX_WEEKLY_FLOOR
            )
            assert result["stale"] == (peer is expired)
            assert result["balance"] == pct - 10
            assert result["runway_shortfall"]
            assert result["critical"] == (result["tier"] == "critical") == (pct < 15 and not unknown)
