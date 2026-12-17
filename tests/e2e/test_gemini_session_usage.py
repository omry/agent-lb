from __future__ import annotations

import time
from datetime import timedelta

import pytest
from httpx import AsyncClient

from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.providers.gemini import GEMINI_PROVIDER_NAME
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, UsageHistory
from app.db.session import SessionLocal
from app.modules.proxy.gemini_auxiliary_pool import GeminiAuxiliaryPool
from app.modules.proxy.gemini_background_policy import compute_gemini_weekly_remaining_share

pytestmark = pytest.mark.e2e


async def _seed_gemini_account(
    *,
    account_id: str,
    email: str,
    primary_used: float,
    secondary_used: float,
) -> None:
    encryptor = TokenEncryptor()
    now_epoch = int(time.time())
    async with SessionLocal() as session:
        session.add(
            Account(
                id=account_id,
                workspace_id=f"proj-{account_id}",
                email=email,
                provider=GEMINI_PROVIDER_NAME,
                plan_type="gemini",
                access_token_encrypted=encryptor.encrypt(f"tok-{account_id}"),
                refresh_token_encrypted=encryptor.encrypt(f"ref-{account_id}"),
                id_token_encrypted=encryptor.encrypt(f"id-{account_id}"),
                last_refresh=utcnow() + timedelta(hours=1),
                status=AccountStatus.ACTIVE,
            )
        )
        await session.flush()
        session.add(
            UsageHistory(
                account_id=account_id,
                provider=GEMINI_PROVIDER_NAME,
                window="primary",
                used_percent=primary_used,
                reset_at=now_epoch + 3600,
            )
        )
        session.add(
            UsageHistory(
                account_id=account_id,
                provider=GEMINI_PROVIDER_NAME,
                window="secondary",
                used_percent=secondary_used,
                reset_at=now_epoch + 86400,
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_gemini_auxiliary_and_background_usage_attached_session(
    e2e_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_LB_GEMINI_UPSTREAM", "fake")
    monkeypatch.setenv("AGENT_LB_DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    get_settings.cache_clear()
    try:
        await _seed_gemini_account(
            account_id="acc_gem_hot",
            email="gem-hot@example.invalid",
            primary_used=95.0,
            secondary_used=92.0,
        )
        await _seed_gemini_account(
            account_id="acc_gem_cool",
            email="gem-cool@example.invalid",
            primary_used=10.0,
            secondary_used=20.0,
        )

        pool = GeminiAuxiliaryPool()
        selected = await pool.select(None, "gemini-3.5-flash-lite", set(), None)
        assert selected.id == "acc_gem_cool"

        weekly_share = await compute_gemini_weekly_remaining_share()
        assert weekly_share == pytest.approx(0.44)

        aux_response = await e2e_client.post(
            "/v1beta/models/gemini-3.5-flash-lite:generateContent",
            json={"contents": [{"role": "user", "parts": [{"text": "hello"}]}]},
        )
        assert aux_response.status_code == 200, aux_response.text

        bg_response = await e2e_client.post(
            "/v1beta/models/gemini-4-neon:generateContent",
            headers={"x-agent-lb-priority": "background"},
            json={"contents": [{"role": "user", "parts": [{"text": "hello"}]}]},
        )
        assert bg_response.status_code == 200, bg_response.text
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_auxiliary_reserve_returns_to_healthy_pool(db_setup, monkeypatch):
    monkeypatch.setenv("AGENT_LB_POOL_RESERVE_ACCOUNT_IDS", "seat-reserve")
    get_settings.cache_clear()
    try:
        for name, usage in (("seat-normal-a", 40), ("seat-normal-b", 95), ("seat-reserve", 0)):
            await _seed_gemini_account(
                account_id=name, email=f"{name}@example.invalid", primary_used=usage, secondary_used=0
            )
        pool = GeminiAuxiliaryPool()
        model = "gemini-3.5-flash-lite"
        assert (await pool.select(None, model, {"seat-normal-a"}, None, "thread")).id == "seat-reserve"
        assert (await pool.select(None, model, set(), None, "thread")).id == "seat-normal-a"
    finally:
        get_settings.cache_clear()
