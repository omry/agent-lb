from __future__ import annotations

import asyncio
import subprocess
import sys
from contextlib import AsyncExitStack

import pytest
from sqlalchemy import event
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import create_async_engine

from app.db import sqlite_pool
from app.db.sqlite_pool import SQLiteBurstPool

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]


@pytest.mark.parametrize("overflow", [0, 2])
async def test_sqlite_burst_reuses_then_retires_only_idle_connections(tmp_path, overflow):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'burst.db'}",
        poolclass=SQLiteBurstPool,
        pool_use_lifo=True,
        pool_size=2,
        max_overflow=overflow,
        pool_timeout=0.05,
    )
    pool = engine.pool
    pool.idle_seconds = 0.3
    opened = []
    closed = []
    event.listen(pool, "connect", lambda db, record: opened.append(db))
    event.listen(pool, "close", lambda db, record: closed.append(db))
    try:
        async with engine.connect() as held:
            for _ in range(2):
                async with AsyncExitStack() as stack:
                    for _ in range(1 + overflow):
                        await stack.enter_async_context(engine.connect())
                    with pytest.raises(PoolTimeout):
                        await engine.connect()
                assert pool.checkedin() == 1 + overflow
                assert len(opened) == 2 + overflow
                assert not closed
            async with asyncio.timeout(3):
                while pool.checkedin() > 2:
                    await asyncio.sleep(0.02)
            assert pool.checkedout() == 1
            assert (await held.exec_driver_sql("select 42")).scalar_one() == 42
        async with asyncio.timeout(3):
            while pool.overflow() > 0:
                await asyncio.sleep(0.02)
        assert pool.checkedin() == 2
        assert len(closed) == overflow
        async with AsyncExitStack() as stack:
            for _ in range(2 + overflow):
                await stack.enter_async_context(engine.connect())
        assert len(opened) == 2 + 2 * overflow
    finally:
        await engine.dispose()
    assert set(opened) == set(closed)
    assert pool.checkedin() == pool.checkedout() == 0
    assert isinstance(engine.pool, SQLiteBurstPool)
    assert engine.pool.size() == 2


async def test_sqlite_burst_waiters_reuse_returns_and_survive_cancellation(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'wait.db'}",
        poolclass=SQLiteBurstPool,
        pool_use_lifo=True,
        pool_size=1,
        max_overflow=2,
        pool_timeout=2,
    )
    pool = engine.pool
    pool.idle_seconds = 0.1
    opened = []
    event.listen(pool, "connect", lambda db, record: opened.append(db))

    async def query():
        async with engine.connect() as conn:
            return (await conn.exec_driver_sql("select 1")).scalar_one()

    try:
        async with AsyncExitStack() as stack:
            for _ in range(3):
                await stack.enter_async_context(engine.connect())
            waiting = [asyncio.create_task(query()) for _ in range(4)]
            await asyncio.sleep(0)
            waiting[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting[0]
            assert pool.checkedout() == 3
        assert await asyncio.gather(*waiting[1:]) == [1, 1, 1]
        assert len(opened) == 3
        async with asyncio.timeout(3):
            while pool.checkedin() != 1:
                await asyncio.sleep(0.02)
        assert pool.overflow() == pool.checkedout() == 0
        assert await query() == 1
        assert len(opened) == 3
    finally:
        await engine.dispose()


async def test_sqlite_burst_return_without_loop_skips_retirement(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'off-loop.db'}",
        poolclass=SQLiteBurstPool,
        pool_size=1,
        max_overflow=1,
    )
    pool = engine.pool
    record = type("Record", (), {"close": lambda self: None})()
    pool._overflow = 1
    try:
        await asyncio.to_thread(pool._do_return_conn, record)
        assert pool.checkedin() == 1
        assert pool._retirement is None
    finally:
        if pool.checkedin():
            pool._pool.get(False)
            pool._dec_overflow()
        await engine.dispose()


@pytest.mark.skipif(sqlite_pool._trim is None, reason="Requires glibc malloc_trim")
async def test_sqlite_trims_in_worker_only_after_both_pools_are_idle(tmp_path):
    probe = """
import asyncio
import sys
import threading
from pathlib import Path

from sqlalchemy.ext.asyncio import create_async_engine

from app.db import sqlite_pool
from app.db.sqlite_pool import SQLiteBurstPool

trim_threads = []
real_trim = sqlite_pool._trim

def record_trim(size):
    result = real_trim(size)
    trim_threads.append(threading.get_ident())
    return result

sqlite_pool._trim = record_trim

def pool_engine(name):
    db = create_async_engine(
        f"sqlite+aiosqlite:///{Path(sys.argv[1]) / name}",
        poolclass=SQLiteBurstPool,
        pool_size=1,
        max_overflow=1,
    )
    db.pool.idle_seconds = 0.05
    return db

async def burst(db):
    async with db.connect(), db.connect():
        assert db.pool.checkedout() == 2
    async with asyncio.timeout(3):
        await db.pool._retirement
    assert db.pool.checkedin() == 1

async def main():
    main_thread = threading.get_ident()
    first, second = pool_engine("first.db"), pool_engine("second.db")
    try:
        async with second.connect() as held:
            await burst(first)
            assert not trim_threads
            assert (await held.exec_driver_sql("select 1")).scalar_one() == 1
        await burst(second)
        assert len(trim_threads) == 1
        assert trim_threads[0] != main_thread
    finally:
        await first.dispose()
        await second.dispose()

asyncio.run(main())
"""
    result = subprocess.run([sys.executable, "-c", probe, str(tmp_path)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
