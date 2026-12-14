from __future__ import annotations

import json
from uuid import uuid4

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.core.config.settings import get_settings
from app.core.resilience.circuit_breaker import get_circuit_breaker_for_account

pytestmark = pytest.mark.e2e
ROOT = "/backend-api/codex"
FAILURE = {
    "type": "response.failed",
    "response": {
        "id": "resp_failure",
        "object": "response",
        "status": "failed",
        "output": [],
        "error": {
            "type": "server_error",
            "code": "upstream_unavailable",
            "message": "Upstream circuit breaker is open",
        },
    },
}


@pytest.fixture
async def upstream(monkeypatch):
    calls = []
    events = []

    async def respond(request):
        calls.append((request.path, request.headers["ChatGPT-Account-ID"]))
        if request.path.endswith("/search"):
            return web.json_response({"error": {"code": "server_error", "message": "search failed"}}, status=500)
        return web.Response(
            content_type="text/event-stream", text="".join(f"data: {json.dumps(e)}\n\n" for e in events)
        )

    app = web.Application()
    app.router.add_post(f"{ROOT}/alpha/search", respond)
    app.router.add_post(f"{ROOT}/responses", respond)
    async with TestServer(app) as server:
        monkeypatch.setenv("AGENT_LB_UPSTREAM_BASE_URL", str(server.make_url("/backend-api")))
        monkeypatch.setenv("AGENT_LB_UPSTREAM_STREAM_TRANSPORT", "http")
        get_settings.cache_clear()
        yield calls, events


async def add_account(client, import_test_account):
    account = f"fixture_{uuid4().hex}"
    await import_test_account(client, account_id=account, email=f"{account}@example.invalid")
    return account


async def open_breaker(account):
    breaker = get_circuit_breaker_for_account(account, get_settings())
    assert breaker is not None
    for _ in range(breaker.failure_threshold):
        await breaker.record_failure(TimeoutError())


async def stream(client, sdk=True, **extra):
    response = await client.post(
        f"{ROOT}/responses",
        headers={"User-Agent": "OpenAI/Python" if sdk else "codex_cli_rs"},
        json={
            "model": "gpt-5.2",
            "input": [{"role": "user", "content": "hi"}],
            "stream": True,
            "store": False,
            "prompt_cache_key": "breaker-fixture",
            **extra,
        },
    )
    assert response.status_code == 200
    assert "upstream_stream_truncated" not in response.text
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]


def complete():
    return {
        "type": "response.completed",
        "response": {"id": "resp_ok", "object": "response", "status": "completed", "output": []},
    }


async def test_search_does_not_break_responses(upstream, client, import_test_account):
    calls, events = upstream
    account = await add_account(client, import_test_account)
    events.append(complete())
    for _ in range(5):
        response = await client.post(f"{ROOT}/alpha/search", json={"query": "hello"})
        assert response.status_code == 500
    assert (await client.post(f"{ROOT}/alpha/search", json={})).status_code == 503
    result = await stream(client)
    assert result[-1]["type"] == "response.completed"
    assert calls == [(f"{ROOT}/alpha/search", account)] * 5 + [(f"{ROOT}/responses", account)]


async def test_breaker_terminal_error_once(upstream, client, import_test_account):
    calls, _ = upstream
    await open_breaker(await add_account(client, import_test_account))
    result = await stream(client)
    assert [event["response"]["error"] for event in result if event["type"] == "response.failed"] == [
        FAILURE["response"]["error"]
    ]
    assert not calls


async def test_buffered_terminal_preserves_original_event(upstream, client, import_test_account):
    calls, events = upstream
    await add_account(client, import_test_account)
    error = {"type": "invalid_request_error", "message": "invalid input", "code": "invalid_input"}
    events.append({"type": "response.failed", "response": {**FAILURE["response"], "error": error}})
    result = await stream(client)
    failures = [event["response"] for event in result if event["type"] == "response.failed"]
    assert len(failures) == 1
    assert failures[0]["id"] == "resp_failure"
    assert failures[0]["error"] == error
    assert len(calls) == 1


async def test_previous_response_never_moves_to_another_account(upstream, client, import_test_account):
    calls, events = upstream
    first = await add_account(client, import_test_account)
    events.append(complete())
    await stream(client)
    await add_account(client, import_test_account)
    await open_breaker(first)
    result = await stream(client, previous_response_id="resp_ok")
    assert result[-1]["type"] == "response.failed"
    assert calls == [(f"{ROOT}/responses", first)]


@pytest.mark.parametrize("sdk", [True, False])
async def test_breaker_fails_over_before_output(upstream, client, import_test_account, sdk):
    calls, events = upstream
    events.append(complete())
    first = await add_account(client, import_test_account)
    await stream(client, sdk)
    assert calls == [(f"{ROOT}/responses", first)]
    await add_account(client, import_test_account)
    await open_breaker(first)
    result = await stream(client, sdk)
    assert result[-1]["type"] == "response.completed"
    assert all(event["type"] != "response.failed" for event in result)
    assert len(calls) == 2 and calls[-1][1] != first


@pytest.mark.parametrize(
    "output",
    [
        {
            "type": "response.output_text.delta",
            "delta": "hi",
            "item_id": "msg_1",
            "output_index": 0,
            "content_index": 0,
        },
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {"type": "function_call", "name": "lookup", "call_id": "call_1", "id": "fc_1", "arguments": "{}"},
        },
    ],
)
async def test_no_replay_after_output(upstream, client, import_test_account, output):
    calls, events = upstream
    await add_account(client, import_test_account)
    await add_account(client, import_test_account)
    events.extend(
        [
            {"type": "response.created", "response": {"id": "resp_failure", "status": "in_progress", "output": []}},
            output,
            FAILURE,
        ]
    )
    result = await stream(client)
    assert output["type"] in [event["type"] for event in result]
    assert result[-1]["type"] == "response.failed"
    assert len(calls) == 1
