from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI, Request
from sqlalchemy import event

from app.db.session import engine
from app.modules.shared.dashboard_reads import DashboardRead
from app.modules.shared.schemas import DashboardModel

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]


@pytest.mark.parametrize(
    ("path", "statement_start"),
    [
        ("/api/receipts?limit=7", "SELECT count(*) AS count_1 FROM request_logs"),
        ("/api/receipts/summary?bucket=hour", "SELECT count(*) AS requests,"),
        ("/api/usage/summary?provider=example", "SELECT accounts.id,"),
    ],
)
async def test_dashboard_overlapping_requests_share_one_read(client, path, statement_start):
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if " ".join(statement.split()).startswith(statement_start):
            statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        responses = await asyncio.gather(*(client.get(path) for _ in range(3)))
        assert all(response.status_code == 200 for response in responses)
        assert all(response.json() == responses[0].json() for response in responses)
        assert len(statements) == 1
        assert (await client.get(path)).status_code == 200
        assert len(statements) == 2
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)


@pytest.mark.parametrize("path", ["/api/accounts?fresh=1", "/api/pools"])
async def test_get_after_mutation_does_not_join_an_older_read(client, import_test_account, path):
    await import_test_account(client, account_id="before", email="before@example.com")
    entered = asyncio.Event()
    release = asyncio.Event()

    def pause_first_read(conn, cursor, statement, parameters, context, executemany):
        if not entered.is_set() and statement.startswith("SELECT accounts.id,"):
            entered.set()
            conn.connection.dbapi_connection.run_async(lambda _: release.wait())

    event.listen(engine.sync_engine, "after_cursor_execute", pause_first_read)
    first_task = asyncio.create_task(client.get(path))
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            await import_test_account(client, account_id="after", email="after@example.com")
            second = await client.get(path)
    finally:
        release.set()
        try:
            first = await first_task
        finally:
            event.remove(engine.sync_engine, "after_cursor_execute", pause_first_read)

    assert first.status_code == second.status_code == 200
    if path == "/api/pools":

        def codex_count(response):
            return next(pool["accounts"] for pool in response.json()["pools"] if pool["id"] == "openai-codex")

        assert codex_count(first) == 1
        assert codex_count(second) == 2
    else:
        assert {item["email"] for item in first.json()["accounts"]} == {"before@example.com"}
        assert {item["email"] for item in second.json()["accounts"]} == {"before@example.com", "after@example.com"}


async def test_dashboard_reads_isolate_queries_and_applications():
    reads = DashboardRead[DashboardModel]()
    app = FastAPI()
    release = asyncio.Event()
    entered = asyncio.Event()

    async def blocked():
        entered.set()
        await release.wait()
        return DashboardModel()

    def request(application, query):
        return Request({"type": "http", "app": application, "query_string": query})

    async def independent():
        return DashboardModel()

    first = asyncio.create_task(reads.run(request(app, b"model=a&model=b"), blocked))
    await entered.wait()
    try:
        async with asyncio.timeout(2):
            other_filter = await reads.run(request(app, b"model=b"), independent)
            other_app = await reads.run(request(FastAPI(), b"model=a&model=b"), independent)
    finally:
        release.set()
        result = await first
    assert other_filter is not result
    assert other_app is not result


@pytest.mark.parametrize("outcome", ["cancel", "fail", "success"])
async def test_dashboard_read_cancellation_and_failure(outcome):
    reads = DashboardRead[DashboardModel]()
    request = Request({"type": "http", "app": FastAPI(), "query_string": b""})
    release = asyncio.Event()
    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        if calls == 1:
            await release.wait()
            if outcome == "fail":
                raise ValueError("read failed")
        return DashboardModel()

    async with asyncio.timeout(2):
        owner, cancelled, waiter = [asyncio.create_task(reads.run(request, load)) for _ in range(3)]
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        if outcome == "cancel":
            owner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await owner
            assert await waiter == DashboardModel()
            assert calls == 2
        elif outcome == "fail":
            release.set()
            for task in (owner, waiter):
                with pytest.raises(ValueError, match="read failed"):
                    await task
            assert calls == 1
        else:
            release.set()
            assert await owner is await waiter
            assert calls == 1
        before = calls
        assert await reads.run(request, load) == DashboardModel()
        assert calls == before + 1
