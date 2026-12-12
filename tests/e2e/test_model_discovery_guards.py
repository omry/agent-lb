from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta

import pytest
from aiohttp import web
from httpx import AsyncClient

from app.core.anthropic.model_discovery import reset_anthropic_model_discovery_state
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.openai.model_refresh_scheduler import ModelRefreshScheduler
from app.core.providers import ANTHROPIC_PROVIDER_NAME, GEMINI_PROVIDER_NAME
from app.core.providers.gemini_discovery import reset_gemini_model_discovery_state
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal

pytestmark = pytest.mark.e2e


async def _start_stub_server(
    routes: list[tuple[str, str, Callable[[web.Request], Awaitable[web.StreamResponse]]]],
) -> tuple[str, web.AppRunner]:
    app = web.Application()
    for method, path, handler in routes:
        app.router.add_route(method, path, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    sockets = site._server.sockets  # noqa: SLF001
    port = sockets[0].getsockname()[1]
    return f"http://127.0.0.1:{port}", runner


async def _insert_account(
    *,
    account_id: str,
    email: str,
    provider: str,
    plan_type: str,
    access_token: str,
    workspace_id: str | None = None,
) -> None:
    encryptor = TokenEncryptor()
    async with SessionLocal() as session:
        account = Account(
            id=account_id,
            workspace_id=workspace_id,
            email=email,
            provider=provider,
            plan_type=plan_type,
            access_token_encrypted=encryptor.encrypt(access_token),
            refresh_token_encrypted=encryptor.encrypt(f"refresh-{account_id}"),
            id_token_encrypted=encryptor.encrypt(f"id-{account_id}"),
            last_refresh=utcnow() + timedelta(hours=1),
            status=AccountStatus.ACTIVE,
        )
        session.add(account)
        await session.commit()


def _anthropic_ok_payload(model: str, text: str) -> dict[str, object]:
    return {
        "id": "msg_test_ok",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 5, "output_tokens": 3},
    }


def _gemini_sse_chunk(text: str) -> bytes:
    payload = {
        "response": {
            "candidates": [
                {
                    "content": {"role": "model", "parts": [{"text": text}]},
                    "finishReason": "STOP",
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 4,
                "candidatesTokenCount": 2,
                "totalTokenCount": 6,
            },
        }
    }
    return f"data: {json.dumps(payload)}\n\n".encode()


@pytest.mark.asyncio
async def test_unauthenticated_gemini_generate_returns_401_before_discovery_or_body(
    e2e_client: AsyncClient,
    setup_dashboard_password,
    enable_api_key_auth,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discovery_calls = 0

    async def handle_fetch_models(request: web.Request) -> web.Response:
        nonlocal discovery_calls
        del request
        discovery_calls += 1
        return web.json_response({"models": {"gemini-2.5-pro": {"displayName": "Gemini 2.5 Pro"}}})

    base_url, runner = await _start_stub_server([("POST", "/v1internal:fetchAvailableModels", handle_fetch_models)])
    try:
        monkeypatch.setenv("AGENT_LB_GEMINI_CODE_ASSIST_BASE_URL", base_url)
        get_settings.cache_clear()
        reset_gemini_model_discovery_state()

        await _insert_account(
            account_id="acc_gem_unauth",
            workspace_id="proj-unauth",
            email="gem-unauth@example.com",
            provider=GEMINI_PROVIDER_NAME,
            plan_type="gemini",
            access_token="tok-gem-unauth",
        )
        await setup_dashboard_password(e2e_client)
        await enable_api_key_auth(e2e_client)

        resp_model = await e2e_client.post(
            "/v1beta/models/nonexistent:generateContent",
            content=b"{not-valid-json",
            headers={"Content-Type": "application/json"},
        )
        assert resp_model.status_code == 401
        assert discovery_calls == 0

        resp_method = await e2e_client.post(
            "/v1beta/models/nonexistent:unknownMethod",
            content=b"{not-valid-json",
            headers={"Content-Type": "application/json"},
        )
        assert resp_method.status_code == 401
        assert discovery_calls == 0
    finally:
        await runner.cleanup()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_v1_models_returns_within_deadline_and_populates_cache_in_background(
    e2e_client: AsyncClient,
    setup_dashboard_password,
    enable_api_key_auth,
    create_api_key,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release_upstreams = asyncio.Event()
    anth_started = asyncio.Event()
    gem_started = asyncio.Event()
    anth_done = asyncio.Event()
    gem_done = asyncio.Event()

    async def handle_anthropic_models(request: web.Request) -> web.Response:
        del request
        anth_started.set()
        await release_upstreams.wait()
        anth_done.set()
        return web.json_response(
            {
                "data": [
                    {
                        "id": "claude-mythos-5-preview",
                        "type": "model",
                        "display_name": "Claude Mythos 5 Preview",
                        "created_at": "2026-02-01T00:00:00Z",
                    }
                ]
            }
        )

    async def handle_gemini_models(request: web.Request) -> web.Response:
        del request
        gem_started.set()
        await release_upstreams.wait()
        gem_done.set()
        return web.json_response(
            {
                "models": {
                    "gemini-2.5-pro": {"displayName": "Gemini 2.5 Pro"},
                }
            }
        )

    base_url, runner = await _start_stub_server(
        [
            ("GET", "/v1/models", handle_anthropic_models),
            ("POST", "/v1internal:fetchAvailableModels", handle_gemini_models),
        ]
    )
    try:
        monkeypatch.setenv("AGENT_LB_ANTHROPIC_UPSTREAM_BASE_URL", base_url)
        monkeypatch.setenv("AGENT_LB_GEMINI_CODE_ASSIST_BASE_URL", base_url)
        get_settings.cache_clear()
        reset_anthropic_model_discovery_state()
        reset_gemini_model_discovery_state()

        await _insert_account(
            account_id="acc_anth_slow",
            email="anth-slow@example.com",
            provider=ANTHROPIC_PROVIDER_NAME,
            plan_type="claude",
            access_token="tok-anth-slow",
        )
        await _insert_account(
            account_id="acc_gem_slow",
            workspace_id="proj-slow",
            email="gem-slow@example.com",
            provider=GEMINI_PROVIDER_NAME,
            plan_type="gemini",
            access_token="tok-gem-slow",
        )

        await setup_dashboard_password(e2e_client)
        await enable_api_key_auth(e2e_client)
        key = await create_api_key(e2e_client, name="deadline-test")
        headers = {"Authorization": f"Bearer {key['key']}"}

        started = time.monotonic()
        first = await e2e_client.get("/v1/models", headers=headers)
        elapsed = time.monotonic() - started
        assert first.status_code == 200
        assert anth_started.is_set()
        assert gem_started.is_set()
        assert not anth_done.is_set()
        assert not gem_done.is_set()
        assert elapsed < 5.0
        first_ids = {item["id"] for item in first.json()["data"]}
        assert "gemini-4-neon" in first_ids
        assert "claude-mythos-5-preview" not in first_ids

        release_upstreams.set()
        await asyncio.wait_for(asyncio.gather(anth_done.wait(), gem_done.wait()), timeout=3.0)
        await asyncio.sleep(0.05)

        second = await e2e_client.get("/v1/models", headers=headers)
        assert second.status_code == 200
        second_ids = {item["id"] for item in second.json()["data"]}
        assert "claude-mythos-5-preview" in second_ids
        assert "gemini-2.5-pro" in second_ids
    finally:
        release_upstreams.set()
        reset_anthropic_model_discovery_state()
        reset_gemini_model_discovery_state()
        await runner.cleanup()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_anthropic_per_account_eligibility_and_404_403_failover(
    e2e_client: AsyncClient,
    setup_dashboard_password,
    enable_api_key_auth,
    create_api_key,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routed: list[tuple[str, str]] = []
    fail_all_404 = False

    async def handle_models(request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "")
        if auth == "Bearer tok-anth-a":
            return web.json_response(
                {"data": [{"id": "claude-sonnet-5-5", "type": "model", "display_name": "Sonnet 5.5"}]}
            )
        if auth == "Bearer tok-anth-b":
            return web.json_response(
                {
                    "data": [
                        {"id": "claude-sonnet-5-5", "type": "model", "display_name": "Sonnet 5.5"},
                        {"id": "claude-mythos-5-preview", "type": "model", "display_name": "Mythos 5"},
                    ]
                }
            )
        return web.json_response({"error": {"message": "unauthorized"}}, status=401)

    async def handle_messages(request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "")
        body = await request.json()
        model = str(body.get("model", ""))
        routed.append((auth, model))
        if fail_all_404:
            return web.json_response(
                {"type": "error", "error": {"type": "not_found_error", "message": f"model: {model}"}},
                status=404,
            )
        if auth == "Bearer tok-anth-a" and model == "claude-mythos-5-preview":
            return web.json_response(
                {"type": "error", "error": {"type": "not_found_error", "message": f"model: {model}"}},
                status=404,
            )
        if auth == "Bearer tok-anth-a" and model == "claude-restricted-5":
            return web.json_response(
                {"type": "error", "error": {"type": "permission_error", "message": "model not enabled"}},
                status=403,
            )
        return web.json_response(_anthropic_ok_payload(model, f"ok:{auth}"))

    base_url, runner = await _start_stub_server(
        [
            ("GET", "/v1/models", handle_models),
            ("POST", "/v1/messages", handle_messages),
        ]
    )
    try:
        monkeypatch.setenv("AGENT_LB_ANTHROPIC_UPSTREAM_BASE_URL", base_url)
        get_settings.cache_clear()
        reset_anthropic_model_discovery_state()

        await _insert_account(
            account_id="acc_anth_a",
            email="anth-a@example.com",
            provider=ANTHROPIC_PROVIDER_NAME,
            plan_type="claude",
            access_token="tok-anth-a",
        )
        await _insert_account(
            account_id="acc_anth_b",
            email="anth-b@example.com",
            provider=ANTHROPIC_PROVIDER_NAME,
            plan_type="claude",
            access_token="tok-anth-b",
        )

        await setup_dashboard_password(e2e_client)
        await enable_api_key_auth(e2e_client)
        key = await create_api_key(e2e_client, name="anth-elig")
        headers = {
            "Authorization": f"Bearer {key['key']}",
            "anthropic-version": "2023-06-01",
            "User-Agent": "claude-cli/2.1.12",
        }

        listed = await e2e_client.get("/v1/models", headers=headers)
        assert listed.status_code == 200

        for _ in range(3):
            resp = await e2e_client.post(
                "/v1/messages",
                headers=headers,
                json={
                    "model": "claude-mythos-5-preview",
                    "max_tokens": 16,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert resp.status_code == 200, resp.text
        assert routed == [("Bearer tok-anth-b", "claude-mythos-5-preview")] * 3

        routed.clear()
        reset_anthropic_model_discovery_state()

        resp_404 = await e2e_client.post(
            "/v1/messages",
            headers=headers,
            json={
                "model": "claude-mythos-5-preview",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert resp_404.status_code == 200, resp_404.text
        assert resp_404.json()["content"][0]["text"] == "ok:Bearer tok-anth-b"

        routed.clear()
        for _ in range(2):
            resp_after = await e2e_client.post(
                "/v1/messages",
                headers=headers,
                json={
                    "model": "claude-mythos-5-preview",
                    "max_tokens": 16,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert resp_after.status_code == 200, resp_after.text
        assert all(auth == "Bearer tok-anth-b" for auth, _ in routed)

        resp_403 = await e2e_client.post(
            "/v1/messages",
            headers=headers,
            json={
                "model": "claude-restricted-5",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert resp_403.status_code == 200, resp_403.text
        assert resp_403.json()["content"][0]["text"] == "ok:Bearer tok-anth-b"

        reset_anthropic_model_discovery_state()
        fail_all_404 = True
        resp_all_404 = await e2e_client.post(
            "/v1/messages",
            headers=headers,
            json={
                "model": "claude-missing-everywhere",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert resp_all_404.status_code == 404
    finally:
        reset_anthropic_model_discovery_state()
        await runner.cleanup()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_gemini_per_account_eligibility_and_403_failover(
    e2e_client: AsyncClient,
    setup_dashboard_password,
    enable_api_key_auth,
    create_api_key,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routed: list[tuple[str, str]] = []
    fail_all_403 = False

    async def handle_fetch_models(request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "")
        if auth == "Bearer tok-gem-a":
            return web.json_response({"models": {"gemini-4-neon": {"displayName": "Gemini 4 Neon"}}})
        if auth == "Bearer tok-gem-b":
            return web.json_response(
                {
                    "models": {
                        "gemini-4-neon": {"displayName": "Gemini 4 Neon"},
                        "gemini-2.5-pro": {"displayName": "Gemini 2.5 Pro"},
                    }
                }
            )
        return web.json_response({"error": {"message": "unauthorized"}}, status=401)

    async def handle_stream(request: web.Request) -> web.StreamResponse:
        auth = request.headers.get("Authorization", "")
        body = await request.json()
        model = str(body.get("model", ""))
        routed.append((auth, model))
        if fail_all_403 or (auth == "Bearer tok-gem-a" and model.startswith("gemini-4-neon")):
            return web.json_response(
                {"error": {"code": 403, "message": "Model not enabled for this account.", "status": "PERMISSION_DENIED"}},
                status=403,
            )
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(_gemini_sse_chunk(f"ok:{auth}"))
        await resp.write_eof()
        return resp

    base_url, runner = await _start_stub_server(
        [
            ("POST", "/v1internal:fetchAvailableModels", handle_fetch_models),
            ("POST", "/v1internal:streamGenerateContent", handle_stream),
        ]
    )
    try:
        monkeypatch.setenv("AGENT_LB_GEMINI_CODE_ASSIST_BASE_URL", base_url)
        get_settings.cache_clear()
        reset_gemini_model_discovery_state()

        await _insert_account(
            account_id="acc_gem_a",
            workspace_id="proj-gem-a",
            email="gem-a@example.com",
            provider=GEMINI_PROVIDER_NAME,
            plan_type="gemini",
            access_token="tok-gem-a",
        )
        await _insert_account(
            account_id="acc_gem_b",
            workspace_id="proj-gem-b",
            email="gem-b@example.com",
            provider=GEMINI_PROVIDER_NAME,
            plan_type="gemini",
            access_token="tok-gem-b",
        )

        scheduler = ModelRefreshScheduler(interval_seconds=300, enabled=True)
        await scheduler._refresh_once()  # noqa: SLF001

        await setup_dashboard_password(e2e_client)
        await enable_api_key_auth(e2e_client)
        key = await create_api_key(e2e_client, name="gem-elig")
        headers = {"Authorization": f"Bearer {key['key']}"}

        for _ in range(3):
            resp = await e2e_client.post(
                "/v1beta/models/gemini-2.5-pro:generateContent",
                headers=headers,
                json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            )
            assert resp.status_code == 200, resp.text
        assert routed == [("Bearer tok-gem-b", "gemini-2.5-pro")] * 3

        routed.clear()
        reset_gemini_model_discovery_state()

        resp_failover = await e2e_client.post(
            "/v1beta/models/gemini-4-neon:generateContent",
            headers=headers,
            json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )
        assert resp_failover.status_code == 200, resp_failover.text
        assert resp_failover.json()["candidates"][0]["content"]["parts"][0]["text"] == "ok:Bearer tok-gem-b"

        routed.clear()
        for _ in range(2):
            resp_after = await e2e_client.post(
                "/v1beta/models/gemini-4-neon:generateContent",
                headers=headers,
                json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            )
            assert resp_after.status_code == 200, resp_after.text
        assert all(auth == "Bearer tok-gem-b" for auth, _ in routed)

        reset_gemini_model_discovery_state()
        fail_all_403 = True
        resp_all_403 = await e2e_client.post(
            "/v1beta/models/gemini-4-neon:generateContent",
            headers=headers,
            json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )
        assert resp_all_403.status_code == 403
    finally:
        reset_gemini_model_discovery_state()
        await runner.cleanup()
        get_settings.cache_clear()
