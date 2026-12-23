from __future__ import annotations

import time

import pytest

from app.core.balancer import AccountState, select_account
from app.core.config.settings import get_settings
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, StickySessionKind
from app.modules.proxy.gemini_usage_log import gemini_repo_factory
from app.modules.proxy.load_balancer import LoadBalancer

NORMAL = ("seat-normal-a", "seat-normal-b")
RESERVE = "seat-reserve"


@pytest.fixture(autouse=True)
def reserve_config(monkeypatch):
    monkeypatch.setenv("AGENT_LB_POOL_RESERVE_ACCOUNT_IDS", f" {RESERVE}, ")
    monkeypatch.setenv("AGENT_LB_POOL_PERSONAL_ACCOUNT_IDS", f"{NORMAL[1]},{RESERVE}")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize(
    "strategy",
    [
        "capacity_weighted",
        "usage_weighted",
        "round_robin",
        "reset_drain",
        "sequential_drain",
        "relative_availability",
        "fill_first",
    ],
)
def test_reserve_order_and_recovery(strategy):
    first, second = [AccountState(name, AccountStatus.ACTIVE, used_percent=30) for name in NORMAL]
    reserve = AccountState(RESERVE, AccountStatus.ACTIVE, used_percent=0, routing_policy="burn_first")

    def choose(now=10, allow_personal=True):
        result = select_account(
            [reserve, first, second],
            now=now,
            routing_strategy=strategy,
            allow_personal_fallback=allow_personal,
            deterministic_probe=True,
        )
        assert result.error_message is None
        return result.account

    assert choose() is first
    first.status = AccountStatus.RATE_LIMITED
    first.reset_at = 100
    assert choose() is second
    second.used_percent = 85
    assert choose() is reserve
    second.used_percent = 0
    second.secondary_used_percent = 90
    assert choose() is reserve
    second.status = AccountStatus.QUOTA_EXCEEDED
    assert choose() is reserve
    assert choose(now=101) is first
    first.used_percent = 89
    assert choose(allow_personal=False) is first
    reserve.cooldown_until = 100
    assert choose() is first


@pytest.mark.e2e
@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "anthropic"])
async def test_reserve_sticky_spillover_and_return(db_setup, provider):
    async with gemini_repo_factory() as repos:
        for name in (*NORMAL, RESERVE):
            repos.accounts.session.add(
                Account(
                    id=name,
                    provider=provider,
                    email=f"{name}@example.invalid",
                    plan_type="pro" if provider == "openai" else "claude",
                    status=AccountStatus.ACTIVE,
                    access_token_encrypted=b"fixture",
                    refresh_token_encrypted=b"fixture",
                    last_refresh=utcnow(),
                )
            )
        await repos.accounts.session.commit()

    balancer = LoadBalancer(gemini_repo_factory)

    async def pick(key, excluded=()):
        selection = await balancer.select_account(
            sticky_key=key,
            sticky_kind=StickySessionKind.CODEX_SESSION,
            hold_sticky_until_exhausted=True,
            provider=provider,
            exclude_account_ids=excluded,
            burn_first_account_ids={RESERVE},
        )
        assert selection.error_message is None
        assert selection.account is not None
        return selection.account.id

    assert await pick("thread") == NORMAL[0]
    assert await pick("thread", NORMAL) == RESERVE
    assert await pick("thread", NORMAL[:1]) == NORMAL[1]
    async with gemini_repo_factory() as repos:
        await repos.accounts.update_status(
            NORMAL[0], AccountStatus.RATE_LIMITED, reset_at=int(time.time()) + 600, blocked_at=int(time.time())
        )
        await repos.usage.add_entry(
            NORMAL[1], 92, provider=provider, window="secondary", reset_at=int(time.time()) + 3600
        )
    assert await pick("thread") == RESERVE
    assert await pick(None) == RESERVE
    async with gemini_repo_factory() as repos:
        await repos.accounts.update_status(NORMAL[0], AccountStatus.ACTIVE, blocked_at=None)
    assert await pick("thread") == NORMAL[0]
