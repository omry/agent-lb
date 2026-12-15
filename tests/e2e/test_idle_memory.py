"""Catch memory the server keeps after ordinary chat and dashboard activity.

On small hosts, memory retained between requests can leave too little room
for the next deployment. This Linux test samples the whole server's anonymous
resident memory after warmup and again with a populated dashboard and an idle
WebSocket. The 32 MiB budget applies to growth across those two measurements.
The fixture leaves recent history in SQLite's write-ahead log so the first
refresh exercises the page cache even when the database uses memory mapping.

A failure can come from any code on these paths, including a dependency update.
Rerun this file with pytest -s on the same host and compare the warm and idle
readings with the base revision. Check for retained query results, oversized
SQLite caches and live request buffers before considering a budget change.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from statistics import median

import httpx
import pytest
from websockets.asyncio.client import connect

from tests.e2e.test_http_bridge_receipts import _MODEL, _bridge_server, _event, _read_post

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]

_MONTH_OF_RECEIPTS = 30 * 24 * 60
_MAX_GROWTH_MIB = 32


def _seed_recent_history_in_wal(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA wal_autocheckpoint=0")
        ((account,),) = db.execute("SELECT id FROM accounts")
        db.executemany(
            "INSERT INTO request_logs(account_id, request_id, requested_at, model, session_id, transport, "
            "status, input_tokens, output_tokens, latency_ms, reasoning_effort) "
            "VALUES (?, ?, datetime('now', ?), ?, ?, 'http', 'success', 1024, 128, 500, 'high')",
            (
                (account, f"resp_{i:032x}", f"-{i} minutes", _MODEL, f"session_{i // 20:032x}")
                for i in range(1, _MONTH_OF_RECEIPTS + 1)
            ),
        )
        db.executemany(
            "INSERT INTO usage_history(account_id, recorded_at, window, used_percent, window_minutes) "
            "VALUES (?, datetime('now', ?), ?, 25, ?)",
            (
                (account, f"-{i * 5} minutes", window, minutes)
                for window, minutes in (("primary", 300), ("secondary", 10080))
                for i in range(7 * 24 * 12)
            ),
        )
        db.commit()


async def _dashboard(client: httpx.AsyncClient, expected: int) -> None:
    async with asyncio.timeout(5):
        while (await client.get("/api/receipts?limit=1")).raise_for_status().json()["total"] < expected:
            await asyncio.sleep(0.05)
    paths = [
        "/api/receipts/summary",
        "/api/receipts",
        "/api/usage/summary",
        "/api/usage/history",
        "/api/accounts?fresh=1",
        "/api/dashboard/overview?timeframe=30d",
    ]
    responses = await asyncio.gather(*(client.get(path) for path in paths))
    summary, receipts, usage, history, accounts, overview = [
        response.raise_for_status().json() for response in responses
    ]
    assert summary["totals"]["errors"] == 0
    assert receipts["total"] == summary["totals"]["requests"]
    assert len(accounts["accounts"]) == len(overview["accounts"]) == 1
    assert receipts["total"] == expected
    if expected >= _MONTH_OF_RECEIPTS:
        assert usage["secondaryWindow"]["remainingPercent"] == 75
        assert history["accounts"][0]["remainingPercentAvg"] == 75


async def _idle_mib(pid: int) -> float:
    status = Path(f"/proc/{pid}/status")
    samples = []
    for _ in range(3):
        await asyncio.sleep(0.2)
        lines = status.read_text().splitlines()
        samples.append(int(next(line for line in lines if line.startswith("RssAnon:")).split()[1]) / 1024)
    return median(samples)


async def test_server_idle_memory_after_normal_traffic(tmp_path: Path) -> None:
    status = Path("/proc/self/status")
    if sys.platform != "linux" or not status.is_file() or "RssAnon:" not in status.read_text():
        pytest.skip("Requires Linux per-process anonymous RSS")
    turns = 0

    async def reply(upstream, request):
        nonlocal turns
        turns += 1
        response_id = f"resp_memory_{turns}"
        await _event(upstream, response_id, "in_progress")
        await upstream.send_json({"type": "response.output_text.delta", "response_id": response_id, "delta": "ok"})
        await _event(upstream, response_id, "completed")

    async with _bridge_server(tmp_path, reply) as (client, _, pid):
        uri = f"ws://127.0.0.1:{client.base_url.port}/backend-api/codex/responses"
        async with connect(uri, proxy=None, additional_headers={"session_id": "memory-ws"}) as ws:

            async def conversation(binary: bool) -> None:
                assert "response.completed" in await _read_post(client)
                payload = json.dumps({"type": "response.create", "model": _MODEL, "input": "context " * 1024})
                await ws.send(payload.encode() if binary else payload)
                async with asyncio.timeout(10):
                    for expected in ("response.created", "response.output_text.delta", "response.completed"):
                        event = json.loads(await ws.recv())
                        assert event["type"] == expected

            await conversation(False)
            await _dashboard(client, 2)
            warm = await _idle_mib(pid)
            await asyncio.to_thread(_seed_recent_history_in_wal, tmp_path / "store.db")
            await _dashboard(client, _MONTH_OF_RECEIPTS + 2)
            await conversation(False)
            await _dashboard(client, _MONTH_OF_RECEIPTS + 4)
            await conversation(True)
            await _dashboard(client, _MONTH_OF_RECEIPTS + 6)
            assert turns == 6
            idle = await _idle_mib(pid)
            growth = idle - warm
            print(f"Server anonymous memory: warm={warm:.1f}, idle={idle:.1f}, growth={growth:.1f} MiB")
            assert growth < _MAX_GROWTH_MIB, f"Server anonymous memory grew {growth:.1f} MiB ({warm:.1f} to {idle:.1f})"
