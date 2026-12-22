from __future__ import annotations

import asyncio
import time

import pytest
from aiohttp import web
from httpx import AsyncClient

from app.core.anthropic.model_discovery import reset_anthropic_model_discovery_state
from app.core.anthropic.model_registry import get_anthropic_model_registry
from app.core.config.settings import get_settings
from app.core.openai.model_refresh_scheduler import ModelRefreshScheduler
from app.core.providers import ANTHROPIC_PROVIDER_NAME, GEMINI_PROVIDER_NAME
from app.core.providers.gemini_discovery import reset_gemini_model_discovery_state
from app.core.providers.gemini_models import get_gemini_model_registry
from tests.e2e.test_model_discovery_guards import (
    _anthropic_ok_payload,
    _gemini_sse_chunk,
    _insert_account,
    _start_stub_server,
)

pytestmark = pytest.mark.e2e


@pytest.fixture(autouse=True)
def _disable_account_pulse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_LB_ACCOUNT_PULSE_ENABLED", "false")
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_gemini_invalid_key_skips_discovery_while_valid_key_discovers_and_generates(
    e2e_client: AsyncClient,
    setup_dashboard_password,
    enable_api_key_auth,
    create_api_key,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discovery_calls = 0

    async def handle_fetch_models(request: web.Request) -> web.Response:
        nonlocal discovery_calls
        del request
        discovery_calls += 1
        return web.json_response({"models": {"gemini-2.5-pro": {"displayName": "Gemini 2.5 Pro"}}})

    async def handle_stream(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(_gemini_sse_chunk("discovered-ok"))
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
            account_id="acc_gem_auth_order",
            workspace_id="proj-auth-order",
            email="gem-auth-order@example.com",
            provider=GEMINI_PROVIDER_NAME,
            plan_type="gemini",
            access_token="tok-gem-auth-order",
        )
        await setup_dashboard_password(e2e_client)
        await enable_api_key_auth(e2e_client)
        key = await create_api_key(e2e_client, name="gem-auth-order")

        bad_bearer = await e2e_client.post(
            "/v1beta/models/gemini-2.5-pro:generateContent",
            headers={"Authorization": "Bearer wrong-key"},
            json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )
        assert bad_bearer.status_code == 401
        assert discovery_calls == 0

        bad_goog = await e2e_client.post(
            "/v1beta/models/gemini-2.5-pro:generateContent",
            headers={"x-goog-api-key": "wrong-key"},
            json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )
        assert bad_goog.status_code == 401
        assert discovery_calls == 0

        good = await e2e_client.post(
            "/v1beta/models/gemini-2.5-pro:generateContent",
            headers={"Authorization": f"Bearer {key['key']}"},
            json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )
        assert good.status_code == 200, good.text
        assert good.json()["candidates"][0]["content"]["parts"][0]["text"] == "discovered-ok"
        assert discovery_calls == 1
    finally:
        reset_gemini_model_discovery_state()
        await runner.cleanup()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_catalog_concurrent_single_flight_and_stale_while_revalidate(
    e2e_client: AsyncClient,
    setup_dashboard_password,
    enable_api_key_auth,
    create_api_key,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anth_calls = 0
    gem_calls = 0
    phase = 1
    release_phase1 = asyncio.Event()
    release_phase2 = asyncio.Event()
    phase2_started = asyncio.Event()

    async def handle_anthropic_models(request: web.Request) -> web.Response:
        nonlocal anth_calls
        del request
        anth_calls += 1
        if phase == 1:
            await release_phase1.wait()
            model_id = "claude-mythos-v1"
        else:
            phase2_started.set()
            await release_phase2.wait()
            model_id = "claude-mythos-v2"
        return web.json_response(
            {"data": [{"id": model_id, "type": "model", "display_name": model_id, "created_at": "2026-02-01T00:00:00Z"}]}
        )

    async def handle_gemini_models(request: web.Request) -> web.Response:
        nonlocal gem_calls
        del request
        gem_calls += 1
        if phase == 1:
            await release_phase1.wait()
            return web.json_response({"models": {"gemini-2.5-pro": {"displayName": "Gemini 2.5 Pro"}}})
        await release_phase2.wait()
        return web.json_response({"models": {"gemini-2.5-flash": {"displayName": "Gemini 2.5 Flash"}}})

    base_url, runner = await _start_stub_server(
        [
            ("GET", "/v1/models", handle_anthropic_models),
            ("POST", "/v1internal:fetchAvailableModels", handle_gemini_models),
        ]
    )
    try:
        monkeypatch.setenv("AGENT_LB_ANTHROPIC_UPSTREAM_BASE_URL", base_url)
        monkeypatch.setenv("AGENT_LB_GEMINI_CODE_ASSIST_BASE_URL", base_url)
        monkeypatch.setenv("AGENT_LB_MODEL_CATALOG_DISCOVERY_TIMEOUT_SECONDS", "0.25")
        monkeypatch.setenv("AGENT_LB_MODEL_REGISTRY_REFRESH_INTERVAL_SECONDS", "1")
        get_settings.cache_clear()
        reset_anthropic_model_discovery_state()
        reset_gemini_model_discovery_state()

        await _insert_account(
            account_id="acc_anth_swr",
            email="anth-swr@example.com",
            provider=ANTHROPIC_PROVIDER_NAME,
            plan_type="claude",
            access_token="tok-anth-swr",
        )
        await _insert_account(
            account_id="acc_gem_swr",
            workspace_id="proj-swr",
            email="gem-swr@example.com",
            provider=GEMINI_PROVIDER_NAME,
            plan_type="gemini",
            access_token="tok-gem-swr",
        )

        await setup_dashboard_password(e2e_client)
        await enable_api_key_auth(e2e_client)
        key = await create_api_key(e2e_client, name="swr-test")
        headers = {"Authorization": f"Bearer {key['key']}"}

        started = time.monotonic()
        responses = await asyncio.gather(*(e2e_client.get("/v1/models", headers=headers) for _ in range(4)))
        elapsed = time.monotonic() - started
        assert all(resp.status_code == 200 for resp in responses)
        assert elapsed < 1.5
        assert anth_calls == 1
        assert gem_calls == 1

        release_phase1.set()
        await asyncio.sleep(0.1)

        warm = await e2e_client.get("/v1/models", headers=headers)
        assert warm.status_code == 200
        warm_ids = {item["id"] for item in warm.json()["data"]}
        assert "claude-mythos-v1" in warm_ids
        assert "gemini-2.5-pro" in warm_ids

        phase = 2
        await asyncio.sleep(1.05)

        stale_started = time.monotonic()
        stale_resp = await e2e_client.get("/v1/models", headers=headers)
        stale_elapsed = time.monotonic() - stale_started
        assert stale_resp.status_code == 200
        assert stale_elapsed < 0.2
        stale_ids = {item["id"] for item in stale_resp.json()["data"]}
        assert "claude-mythos-v1" in stale_ids
        assert "gemini-2.5-pro" in stale_ids

        await asyncio.wait_for(phase2_started.wait(), timeout=2.0)
        release_phase2.set()
        await asyncio.sleep(0.1)

        refreshed = await e2e_client.get("/v1/models/claude-mythos-v2", headers=headers)
        assert refreshed.status_code == 200
        assert refreshed.json()["id"] == "claude-mythos-v2"
        assert anth_calls == 2
        assert gem_calls == 2
    finally:
        release_phase1.set()
        release_phase2.set()
        reset_anthropic_model_discovery_state()
        reset_gemini_model_discovery_state()
        await runner.cleanup()
        get_settings.cache_clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(("primary", "reserve"), [("a", "b"), ("b", "a")])
async def test_session_route_api_key_scope_and_non_model_403_404_guards(
    primary: str,
    reserve: str,
    e2e_client: AsyncClient,
    setup_dashboard_password,
    enable_api_key_auth,
    create_api_key,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    anth_routed: list[tuple[str, str]] = []
    gem_routed: list[tuple[str, str]] = []
    anth_mode = "ok"
    gem_mode = "ok"

    async def handle_anth_models(request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "")
        if auth == "Bearer tok-anth-a":
            return web.json_response(
                {"data": [{"id": "claude-sonnet-5-5", "type": "model", "display_name": "Sonnet 5.5"}]}
            )
        return web.json_response(
            {
                "data": [
                    {"id": "claude-sonnet-5-5", "type": "model", "display_name": "Sonnet 5.5"},
                    {"id": "claude-mythos-5-preview", "type": "model", "display_name": "Mythos 5"},
                ]
            }
        )

    async def handle_anth_messages(request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "")
        body = await request.json()
        model = str(body.get("model", ""))
        anth_routed.append((auth, model))
        if anth_mode == "non_model_404":
            return web.json_response(
                {"type": "error", "error": {"type": "not_found_error", "message": "The requested resource was not found."}},
                status=404,
            )
        if anth_mode == "non_model_403":
            return web.json_response(
                {"type": "error", "error": {"type": "permission_error", "message": "Beta feature not permitted."}},
                status=403,
            )
        if anth_mode == "all_model_404":
            return web.json_response(
                {"type": "error", "error": {"type": "not_found_error", "message": f"model: {model}"}},
                status=404,
            )
        return web.json_response(_anthropic_ok_payload(model, f"ok:{auth}"))

    async def handle_gem_models(request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "")
        if auth == "Bearer tok-gem-a":
            return web.json_response({"models": {"gemini-4-neon": {"displayName": "Gemini 4 Neon"}}})
        return web.json_response(
            {
                "models": {
                    "gemini-4-neon": {"displayName": "Gemini 4 Neon"},
                    "gemini-2.5-pro": {"displayName": "Gemini 2.5 Pro"},
                }
            }
        )

    async def handle_gem_stream(request: web.Request) -> web.StreamResponse:
        auth = request.headers.get("Authorization", "")
        body = await request.json()
        model = str(body.get("model", ""))
        gem_routed.append((auth, model))
        if gem_mode == "generic_403":
            return web.json_response(
                {"error": {"code": 403, "message": "The caller does not have permission.", "status": "PERMISSION_DENIED"}},
                status=403,
            )
        if gem_mode == "model_404" and auth == f"Bearer tok-gem-{primary}":
            return web.json_response(
                {"error": {"code": 404, "message": f"models/{model} is not found.", "status": "NOT_FOUND"}},
                status=404,
            )
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(_gemini_sse_chunk(f"ok:{auth}"))
        await resp.write_eof()
        return resp

    base_url, runner = await _start_stub_server(
        [
            ("GET", "/v1/models", handle_anth_models),
            ("POST", "/v1/messages", handle_anth_messages),
            ("POST", "/v1internal:fetchAvailableModels", handle_gem_models),
            ("POST", "/v1internal:streamGenerateContent", handle_gem_stream),
        ]
    )
    try:
        monkeypatch.setenv("AGENT_LB_ANTHROPIC_UPSTREAM_BASE_URL", base_url)
        monkeypatch.setenv("AGENT_LB_GEMINI_CODE_ASSIST_BASE_URL", base_url)
        monkeypatch.setenv("AGENT_LB_POOL_RESERVE_ACCOUNT_IDS", f"acc_gem_{reserve}")
        get_settings.cache_clear()
        reset_anthropic_model_discovery_state()
        reset_gemini_model_discovery_state()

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
        full_key = await create_api_key(e2e_client, name="edge-full")
        scoped_resp = await e2e_client.post(
            "/api/api-keys/",
            json={"name": "edge-scoped-a", "assignedAccountIds": ["acc_anth_a", "acc_gem_a"]},
        )
        assert scoped_resp.status_code == 200, scoped_resp.text
        assert scoped_resp.json()["accountAssignmentScopeEnabled"] is True
        scoped_key = scoped_resp.json()["key"]

        session_route = await e2e_client.post(
            "/api/anthropic/session-route",
            json={"sessionId": "sess-mythos-1", "model": "claude-mythos-5-preview"},
        )
        assert session_route.status_code == 200, session_route.text
        assert session_route.json()["accountId"] == "acc_anth_b"

        scoped_anth = await e2e_client.post(
            "/v1/messages",
            headers={
                "Authorization": f"Bearer {scoped_key}",
                "anthropic-version": "2023-06-01",
                "User-Agent": "claude-cli/2.1.12",
            },
            json={
                "model": "claude-mythos-5-preview",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert scoped_anth.status_code in {404, 503}
        assert anth_routed == []

        scoped_gem = await e2e_client.post(
            "/v1beta/models/gemini-2.5-pro:generateContent",
            headers={"Authorization": f"Bearer {scoped_key}"},
            json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )
        assert scoped_gem.status_code == 503
        assert gem_routed == []

        full_anth_headers = {
            "Authorization": f"Bearer {full_key['key']}",
            "anthropic-version": "2023-06-01",
            "User-Agent": "claude-cli/2.1.12",
        }
        full_gem_headers = {"Authorization": f"Bearer {full_key['key']}"}

        gem_mode = "generic_403"
        gem_routed.clear()
        resp_generic_403 = await e2e_client.post(
            "/v1beta/models/gemini-4-neon:generateContent",
            headers=full_gem_headers,
            json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )
        assert resp_generic_403.status_code == 403
        assert len(gem_routed) == 1
        assert get_gemini_model_registry().is_account_eligible_for_model("acc_gem_a", "gemini-4-neon")
        assert get_gemini_model_registry().is_account_eligible_for_model("acc_gem_b", "gemini-4-neon")

        gem_mode = "model_404"
        gem_routed.clear()
        reset_gemini_model_discovery_state()
        resp_gem_404 = await e2e_client.post(
            "/v1beta/models/gemini-4-neon:generateContent",
            headers=full_gem_headers,
            json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        )
        assert resp_gem_404.status_code == 200, resp_gem_404.text
        assert [auth for auth, _ in gem_routed] == [f"Bearer tok-gem-{primary}", f"Bearer tok-gem-{reserve}"]
        assert resp_gem_404.json()["candidates"][0]["content"]["parts"][0]["text"] == f"ok:Bearer tok-gem-{reserve}"
        assert not get_gemini_model_registry().is_account_eligible_for_model(f"acc_gem_{primary}", "gemini-4-neon")
        assert get_gemini_model_registry().is_account_eligible_for_model(f"acc_gem_{reserve}", "gemini-4-neon")

        anth_mode = "non_model_404"
        anth_routed.clear()
        resp_non_model_404 = await e2e_client.post(
            "/v1/messages",
            headers=full_anth_headers,
            json={
                "model": "claude-sonnet-5-5",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert resp_non_model_404.status_code == 404
        assert len(anth_routed) == 1
        assert get_anthropic_model_registry().is_account_eligible_for_model("acc_anth_a", "claude-sonnet-5-5")
        assert get_anthropic_model_registry().is_account_eligible_for_model("acc_anth_b", "claude-sonnet-5-5")

        anth_mode = "non_model_403"
        anth_routed.clear()
        resp_non_model_403 = await e2e_client.post(
            "/v1/messages",
            headers=full_anth_headers,
            json={
                "model": "claude-sonnet-5-5",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert resp_non_model_403.status_code == 403
        assert get_anthropic_model_registry().is_account_eligible_for_model("acc_anth_a", "claude-sonnet-5-5")
        assert get_anthropic_model_registry().is_account_eligible_for_model("acc_anth_b", "claude-sonnet-5-5")

        anth_mode = "all_model_404"
        reset_anthropic_model_discovery_state()
        first_missing = await e2e_client.post(
            "/v1/messages",
            headers=full_anth_headers,
            json={
                "model": "claude-missing-everywhere",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert first_missing.status_code == 404
        second_missing = await e2e_client.post(
            "/v1/messages",
            headers=full_anth_headers,
            json={
                "model": "claude-missing-everywhere",
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert second_missing.status_code == 404
    finally:
        reset_anthropic_model_discovery_state()
        reset_gemini_model_discovery_state()
        await runner.cleanup()
        get_settings.cache_clear()
