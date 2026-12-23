from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from aiohttp import web

from tests.e2e.test_http_bridge_receipts import _bridge_fixture, _event, _read_post, _receipts

pytestmark = [pytest.mark.e2e, pytest.mark.asyncio]

_TIMER_SECONDS = 4
_NOTICES: list[dict] = [
    {"type": "codex.rate_limits", "plan_type": "plus", "rate_limits": {"allowed": True}},
    {"type": "fixture.unknown_notice"},
]


async def _start(client: httpx.AsyncClient, creates: asyncio.Queue, tasks: asyncio.TaskGroup, *notices: dict):
    post = tasks.create_task(_read_post(client))
    upstream, closed = await asyncio.wait_for(creates.get(), timeout=6)
    for notice in notices:
        await upstream.send_json(notice)
    return post, upstream, closed


async def _delta(upstream: web.WebSocketResponse, response_id: str, kind: str) -> None:
    await upstream.send_json({"type": f"response.{kind}.delta", "response_id": response_id, "delta": "fixture"})


@pytest.mark.parametrize("notice", _NOTICES, ids=lambda notice: notice["type"])
async def test_notice_without_an_answer_still_times_out(tmp_path: Path, notice: dict) -> None:
    async with _bridge_fixture(tmp_path) as (client, creates), asyncio.TaskGroup() as tasks:
        post, _, closed = await _start(client, creates, tasks, notice)
        assert "bridge_first_event_timeout" in await post
        await asyncio.wait_for(closed.wait(), timeout=3)
        rows = await _receipts(client, "stream_incomplete")
        assert "first-event window" in rows["stream_incomplete"]["errorMessage"]


async def test_long_thinking_after_a_notice_is_not_cut_off(tmp_path: Path) -> None:
    async with _bridge_fixture(tmp_path) as (client, creates), asyncio.TaskGroup() as tasks:
        post, upstream, _ = await _start(client, creates, tasks, *_NOTICES)
        await _event(upstream, "resp_thinking", "in_progress")
        await asyncio.sleep(_TIMER_SECONDS + 2)
        await _delta(upstream, "resp_thinking", "reasoning_summary_text")
        await asyncio.sleep(_TIMER_SECONDS)
        await _event(upstream, "resp_thinking", "completed")
        body = await post
        assert "response.completed" in body and "bridge_first_event_timeout" not in body
        await _receipts(client, None)


async def test_turn_queued_behind_a_long_thinking_turn_is_not_cut_off(tmp_path: Path) -> None:
    async with _bridge_fixture(tmp_path) as (client, creates), asyncio.TaskGroup() as tasks:
        first, upstream, _ = await _start(client, creates, tasks)
        await _event(upstream, "resp_first", "in_progress")
        second, second_socket, _ = await _start(client, creates, tasks, _NOTICES[0])
        assert second_socket is upstream
        await asyncio.sleep(_TIMER_SECONDS + 2)
        await _event(upstream, "resp_first", "completed")
        assert "response.completed" in await first
        await asyncio.sleep(_TIMER_SECONDS - 2)
        await _event(upstream, "resp_second", "in_progress")
        await _event(upstream, "resp_second", "completed")
        assert "response.completed" in await second
        await _receipts(client, None, None)


async def test_queued_turn_times_out_once_its_lane_is_free(tmp_path: Path) -> None:
    async with _bridge_fixture(tmp_path) as (client, creates), asyncio.TaskGroup() as tasks:
        first, upstream, _ = await _start(client, creates, tasks)
        await _event(upstream, "resp_first", "in_progress")
        second, _, _ = await _start(client, creates, tasks, _NOTICES[0])
        await _event(upstream, "resp_first", "completed")
        assert "response.completed" in await first
        assert "bridge_first_event_timeout" in await second
