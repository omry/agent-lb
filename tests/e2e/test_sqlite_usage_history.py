from __future__ import annotations

import gc
import os
import subprocess
import sys
from datetime import datetime, timedelta

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config.settings import Settings
from app.core.utils.time import utcnow
from app.db.models import Account, UsageHistory
from app.db.session import SessionLocal, background_engine, engine, get_background_session
from app.dependencies import _proxy_repo_context
from app.modules.proxy._service.rate_limit import _RateLimitMixin
from app.modules.usage.repository import UsageRepository
from app.modules.usage.sqlite_history import UsageHistorySnapshot

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(engine.dialect.name != "sqlite", reason="SQLite connection and history behavior"),
]


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, ["8 6 -1024", "4 8 -1024"]),
        ({"MAX_OVERFLOW": "0"}, ["8 0 -1024", "4 0 -1024"]),
        ({"BACKGROUND_MAX_OVERFLOW": "0"}, ["8 6 -1024", "4 0 -1024"]),
        ({"MAX_OVERFLOW": "3", "BACKGROUND_MAX_OVERFLOW": "1"}, ["8 3 -1024", "4 1 -1024"]),
        ({"POOL_SIZE": "7"}, ["7 6 -1024", "7 8 -1024"]),
        ({"POOL_SIZE": "4"}, ["4 6 -1024", "4 8 -1024"]),
        ({"BACKGROUND_POOL_SIZE": "5"}, ["8 6 -1024", "5 8 -1024"]),
        ({"SQLITE_CACHE_MIB": "8"}, ["8 6 -8192", "4 8 -8192"]),
        ({"POOL_SIZE": "9", "BACKGROUND_POOL_SIZE": "3", "SQLITE_CACHE_MIB": "64"}, ["9 6 -65536", "3 8 -65536"]),
    ],
)
def test_sqlite_pool_sizes_and_cache(tmp_path, overrides, expected):
    env = {key: value for key, value in os.environ.items() if not key.startswith("AGENT_LB_DATABASE_")}
    env["AGENT_LB_DATABASE_URL"] = f"sqlite+aiosqlite:///{tmp_path / 'usage.db'}"
    env["AGENT_LB_DATABASE_POOL_TIMEOUT_SECONDS"] = "0.05"
    env.update({f"AGENT_LB_DATABASE_{key}": value for key, value in overrides.items()})
    probe = """
import asyncio
from contextlib import AsyncExitStack
from sqlalchemy import event
from sqlalchemy.exc import TimeoutError as PoolTimeout
from app.db.session import background_engine, close_db, engine, init_background_db

def check_before_dialect_hooks(dbapi, record):
    cursor = dbapi.cursor()
    try:
        cursor.execute("SELECT floor(-1.5), 'abc' REGEXP '^a', NULL REGEXP 'a'")
        assert cursor.fetchone() == (-2, 1, None)
    finally:
        cursor.close()

async def main():
    init_background_db()
    try:
        for db in (engine, background_engine()):
            event.listen(db.sync_engine, "connect", check_before_dialect_hooks, insert=True)
            async with AsyncExitStack() as stack:
                connections = []
                for _ in range(32):
                    try:
                        connections.append(await stack.enter_async_context(db.connect()))
                    except PoolTimeout:
                        break
                else:
                    raise AssertionError("Pool exceeded the expected burst capacity")
                for conn in (connections[0], connections[-1]):
                    assert await conn.get_isolation_level() == "SERIALIZABLE"
                    for name, value in {
                        "journal_mode": "wal",
                        "synchronous": 1,
                        "foreign_keys": 1,
                        "busy_timeout": 30000,
                        "temp_store": 2,
                        "mmap_size": 268435456,
                    }.items():
                        assert (await conn.exec_driver_sql(f"PRAGMA {name}")).scalar_one() == value, name
                    cache = (await conn.exec_driver_sql("PRAGMA cache_size")).scalar_one()
                    print(db.pool.size(), len(connections) - db.pool.size(), cache)
    finally:
        await close_db()

asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", probe], env=env, capture_output=True, text=True, check=True, timeout=30
    )
    assert result.stdout.splitlines() == [line for line in expected for _ in range(2)]


def test_postgres_keeps_shared_pool_defaults(monkeypatch):
    monkeypatch.delenv("AGENT_LB_DATABASE_POOL_SIZE", raising=False)
    monkeypatch.delenv("AGENT_LB_DATABASE_BACKGROUND_POOL_SIZE", raising=False)
    monkeypatch.delenv("AGENT_LB_DATABASE_MAX_OVERFLOW", raising=False)
    monkeypatch.delenv("AGENT_LB_DATABASE_BACKGROUND_MAX_OVERFLOW", raising=False)
    settings = Settings(_env_file=None, database_url="postgresql+asyncpg://localhost/agent_lb")
    assert settings.database_pool_size == 15
    assert settings.database_background_pool_size is None
    assert settings.database_max_overflow == 10
    assert settings.database_background_max_overflow is None


async def test_sliding_history_releases_expired_snapshots(client, import_test_account):
    await import_test_account(client, account_id="rolling-usage", email="rolling@example.com")
    account_id = (await client.get("/api/accounts")).json()["accounts"][0]["accountId"]
    start = datetime(2026, 1, 1)
    cutoff = start + timedelta(hours=6)
    async with SessionLocal() as session:
        usage = UsageRepository(session)

        async def percentages(since: datetime, window: str = "primary") -> list[float]:
            history = await usage.bulk_history_since([account_id], window, since)
            return [row.used_percent for row in history.get(account_id, [])]

        await usage.add_entry(account_id, 10, recorded_at=start, window=None)
        assert await percentages(start) == [10]
        await usage.add_entry(account_id, 20, recorded_at=cutoff, window="primary")
        await usage.add_entry(account_id, 30, recorded_at=cutoff, window="primary")
        await usage.add_entry(account_id, 40, recorded_at=cutoff, window="secondary")
        assert await percentages(cutoff) == [20, 30]
        assert await percentages(cutoff, "secondary") == [40]

        gc.collect()
        assert not any(
            type(row) is UsageHistorySnapshot and row.account_id == account_id and row.recorded_at < cutoff
            for row in gc.get_objects()
        )
        assert await percentages(start) == [10, 20, 30]


async def test_sqlite_bulk_history_keeps_over_720_rows_and_exact_cutoff(client, import_test_account):
    await import_test_account(client, account_id="history-overflow", email="history-overflow@example.com")
    account_id = (await client.get("/api/accounts")).json()["accounts"][0]["accountId"]
    cutoff = datetime(2025, 12, 31, 23, 29)
    entries = [
        {
            "account_id": account_id,
            "provider": "provider-check" if index == 720 else "openai",
            "used_percent": float(index),
            "recorded_at": (cutoff if index < 32 else cutoff + timedelta(seconds=index - 31)).isoformat(sep=" "),
            "window": "primary",
        }
        for index in range(721)
    ]
    async with SessionLocal() as session:
        await session.execute(
            text(
                "insert into usage_history (account_id, provider, used_percent, recorded_at, window) "
                "values (:account_id, :provider, :used_percent, :recorded_at, :window)"
            ),
            entries,
        )
        await session.commit()
        usage = UsageRepository(session)
        history = await usage.bulk_history_since([account_id], "primary", cutoff)
        latest = await usage.latest_by_account(window="primary")
    assert len(history[account_id]) == 721
    assert sum(row.recorded_at == cutoff for row in history[account_id]) == 32
    assert [row.id for row in history[account_id]] == sorted(row.id for row in history[account_id])
    assert latest[account_id].provider == "provider-check"


async def test_latest_windows_keep_account_scope_and_read_new_entries(client, import_test_account):
    for name in ("first", "second"):
        await import_test_account(client, account_id=name, email=f"{name}@example.com")
    first, second = [row["accountId"] for row in (await client.get("/api/accounts")).json()["accounts"]]
    at = datetime(2026, 1, 1)
    windows = ("primary", "secondary", "monthly", "credits")
    async with SessionLocal() as session:
        usage = UsageRepository(session)
        await usage.add_entry(first, 20, recorded_at=at, window="primary")
        await usage.add_entry(first, 30, recorded_at=at, window=None)
        await usage.add_entry(first, 25, recorded_at=at - timedelta(minutes=1), window="primary")
        await usage.add_entry(first, 40, recorded_at=at, window="secondary")
        await usage.add_entry(second, 50, recorded_at=at, window="monthly")
        await usage.add_entry(second, 60, recorded_at=at, window="credits", credits_balance=12.5)
        result = await usage.latest_by_window(windows)
        assert result["primary"][first].used_percent == 30
        assert result["primary"][first].window is None
        assert result["secondary"][first].used_percent == 40
        assert result["monthly"][second].used_percent == 50
        assert result["credits"][second].credits_balance == 12.5
        assert (await usage.latest_by_account())[first].id == result["primary"][first].id
        assert await usage.latest_by_window(windows, account_ids=[]) == {window: {} for window in windows}
        await usage.add_entry(first, 70, recorded_at=at, window="primary")
        scoped = await usage.latest_by_window(windows, account_ids=[first])
        assert scoped["primary"][first].used_percent == 70
        assert scoped["monthly"] == scoped["credits"] == {}


async def test_sqlite_latest_result_survives_rollback_without_changing_caller_state(client, import_test_account):
    await import_test_account(client, account_id="rollback-latest", email="rollback-latest@example.com")
    account_id = (await client.get("/api/accounts")).json()["accounts"][0]["accountId"]
    async with SessionLocal() as seed:
        seed.add(
            UsageHistory(
                account_id=account_id,
                provider="provider-check",
                used_percent=10,
                recorded_at=datetime(2026, 12, 1),
                window="primary",
                reset_at=1234,
            )
        )
        await seed.commit()

    async with SessionLocal() as session:
        caller_account = await session.get(Account, account_id)
        latest = (await UsageRepository(session).latest_by_account(window="primary"))[account_id]
        assert inspect(latest).transient
        assert latest not in session
        assert latest.provider == "provider-check"
        await session.rollback()
        assert latest.reset_at == 1234
        assert latest.provider == "provider-check"
        assert caller_account in session


async def test_history_reuses_the_session_transaction_in_a_one_slot_pool(client, import_test_account):
    await import_test_account(client, account_id="pooled", email="pooled@example.com")
    account_id = (await client.get("/api/accounts")).json()["accounts"][0]["accountId"]
    at = datetime(2026, 1, 1)
    limited = create_async_engine(engine.url, pool_size=1, max_overflow=0, pool_timeout=0.1)
    try:
        async with AsyncSession(limited) as session:
            usage = UsageRepository(session)
            row = UsageHistory(account_id=account_id, used_percent=33, recorded_at=at)
            session.add(row)
            await session.flush()
            assert (await usage.latest_by_account())[account_id].id == row.id
            assert (await usage.bulk_history_since([account_id], "primary", at))[account_id][0].id == row.id
            await session.rollback()
            assert account_id not in await usage.latest_by_account()
            assert await usage.bulk_history_since([account_id], "primary", at) == {}
    finally:
        await limited.dispose()


async def test_rate_limit_payload_batches_history_after_empty_pool(client, import_test_account):
    await import_test_account(client, account_id="cold-rate-limit", email="cold-rate-limit@example.com")
    account_id = (await client.get("/api/accounts")).json()["accounts"][0]["accountId"]
    async with get_background_session() as session:
        await UsageRepository(session).add_entry(
            account_id,
            37.0,
            window="primary",
            reset_at=int(utcnow().timestamp()) + 3600,
            window_minutes=300,
        )

    class ColdPoolRateLimit(_RateLimitMixin):
        def __init__(self) -> None:
            self._repo_factory = _proxy_repo_context

        async def _refresh_usage(self, repos, accounts) -> None:
            await repos.accounts.session.commit()
            await background_engine().dispose()
            assert not repos.accounts.session.in_transaction()
            assert background_engine().pool.checkedout() == 0
            assert background_engine().pool.checkedin() == 0

    payload = await ColdPoolRateLimit().get_rate_limit_payload()
    assert payload.rate_limit is not None
    assert payload.rate_limit.primary_window is not None
    assert payload.rate_limit.primary_window.used_percent == 37
