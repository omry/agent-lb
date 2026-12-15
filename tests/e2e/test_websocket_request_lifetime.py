from __future__ import annotations

import asyncio
import gc
import json
import socket
import tracemalloc
from pathlib import Path

import pytest
import uvicorn
import websockets
import wsproto
from aiohttp import web
from aiohttp.test_utils import TestServer
from websockets.asyncio.client import connect

from app.core.config.settings import get_settings
from app.core.startup import WEBSOCKET_BACKEND
from app.modules.proxy._service import websocket
from app.modules.proxy._service.support import _PreparedWebSocketRequest

pytestmark = pytest.mark.e2e


def _retained_payloads(min_size):
    filters = [
        tracemalloc.Filter(True, str(Path(module.__file__).parent / "*"))
        for module in (uvicorn, websockets, wsproto, websocket)
    ]
    snapshot = tracemalloc.take_snapshot().filter_traces(filters)
    return [trace for trace in snapshot.traces if trace.size >= min_size]


@pytest.mark.parametrize("mode", ["text", "binary"])
async def test_idle_websocket_releases_request_and_frame(
    mode, app_instance, async_client, import_test_account, enable_api_key_auth, create_api_key, monkeypatch
):
    await import_test_account(async_client, account_id="ws-retention", email="ws-retention@example.invalid")
    await enable_api_key_auth(async_client)
    key = await create_api_key(async_client, name="ws-retention")
    headers = {"Authorization": f"Bearer {key['key']}"}
    marker = f"idle-request-{mode}"
    received = []

    async def respond(request):
        upstream = web.WebSocketResponse()
        await upstream.prepare(request)
        async for message in upstream:
            assert message.json()["type"] == "response.create"
            received.append(marker in message.data)
            response = {"id": f"resp_lifetime_{len(received)}"}
            for event in ("response.created", "response.completed"):
                await upstream.send_json({"type": event, "response": response})
        return upstream

    async def exchange(port):
        url = f"ws://127.0.0.1:{port}/backend-api/codex/responses"
        async with connect(url, additional_headers=headers, proxy=None) as ws:
            if mode == "binary":
                missing_model = json.dumps({"type": "response.create", "input": "x" * (512 * 1024)}).encode()
                await ws.send(missing_model)
                rejected = json.loads(await ws.recv())
                assert rejected["type"] == "error"
                assert rejected["status"] == 400
                assert not _retained_payloads(len(missing_model))
            for turn, content in enumerate((marker + "x" * (512 * 1024), "follow-up"), start=1):
                payload = json.dumps({"type": "response.create", "model": "gpt-5.2", "input": content, "stream": True})
                data = payload if mode == "text" else payload.encode()
                await ws.send([data[:12], data[12:]] if turn == 1 else data)
                assert json.loads(await ws.recv())["type"] == "response.created"
                completed = json.loads(await ws.recv())
                assert completed["type"] == "response.completed"
                assert completed["response"]["id"] == f"resp_lifetime_{turn}"
                assert not any(
                    type(obj) is _PreparedWebSocketRequest and marker in obj.text_data for obj in gc.get_objects()
                )
                if turn == 1:
                    assert not _retained_payloads(len(payload))

    upstream = web.Application()
    upstream.router.add_get("/backend-api/codex/responses", respond)
    async with TestServer(upstream) as server:
        monkeypatch.setenv("AGENT_LB_UPSTREAM_BASE_URL", str(server.make_url("/backend-api")))
        get_settings.cache_clear()
        config = uvicorn.Config(
            app_instance,
            ws=WEBSOCKET_BACKEND,
            ws_per_message_deflate=False,
            lifespan="off",
            log_config=None,
            proxy_headers=False,
        )
        proxy = uvicorn.Server(config)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            task = asyncio.create_task(proxy.serve(sockets=[listener]))
            tracing = tracemalloc.is_tracing()
            try:
                async with asyncio.timeout(10):
                    while not proxy.started:
                        if task.done():
                            await task
                            pytest.fail("Proxy exited before startup")
                        await asyncio.sleep(0.01)
                    if not tracing:
                        tracemalloc.start()
                    await exchange(listener.getsockname()[1])
            finally:
                if not tracing:
                    tracemalloc.stop()
                get_settings.cache_clear()
                proxy.should_exit = True
                await task
    assert received == [True, False]
