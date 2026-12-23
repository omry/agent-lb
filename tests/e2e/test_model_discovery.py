from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import timedelta

import pytest
from aiohttp import web
from httpx import AsyncClient

from app.core.anthropic.model_discovery import reset_anthropic_model_discovery_state
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.openai.model_refresh_scheduler import ModelRefreshScheduler
from app.core.providers import ANTHROPIC_PROVIDER_NAME, GEMINI_PROVIDER_NAME, OPENAI_PROVIDER_NAME
from app.core.providers.gemini_discovery import reset_gemini_model_discovery_state
from app.core.scheduling.leader_election import get_leader_election
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal
from tests.e2e.sdk_response_events import (
    codex_rate_limits_event,
    message_output_block,
    response_completed_empty,
    response_created,
)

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
    chatgpt_account_id: str | None = None,
    workspace_id: str | None = None,
) -> None:
    encryptor = TokenEncryptor()
    async with SessionLocal() as session:
        account = Account(
            id=account_id,
            chatgpt_account_id=chatgpt_account_id,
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


@pytest.mark.asyncio
async def test_public_v1_models_lists_anthropic_models_with_auth_and_cache(
    e2e_client: AsyncClient,
    setup_dashboard_password,
    enable_api_key_auth,
    create_api_key,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def handle_models(request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "")
        calls.append(auth)
        if auth == "Bearer tok-anth-a":
            return web.json_response(
                {
                    "data": [
                        {
                            "id": "claude-sonnet-5-5",
                            "type": "model",
                            "display_name": "Claude Sonnet 5.5",
                            "created_at": "2026-01-10T00:00:00Z",
                        },
                        {
                            "id": "claude-haiku-5-5",
                            "type": "model",
                            "display_name": "Claude Haiku 5.5",
                            "created_at": "2026-01-10T00:00:00Z",
                        },
                    ]
                }
            )
        if auth == "Bearer tok-anth-b":
            return web.json_response(
                {
                    "data": [
                        {
                            "id": "claude-sonnet-5-5",
                            "type": "model",
                            "display_name": "Claude Sonnet 5.5",
                            "created_at": "2026-01-10T00:00:00Z",
                        },
                        {
                            "id": "claude-mythos-5-preview",
                            "type": "model",
                            "display_name": "Claude Mythos 5 Preview",
                            "created_at": "2026-02-01T00:00:00Z",
                        },
                    ]
                }
            )
        return web.json_response({"error": {"message": "unauthorized"}}, status=401)

    base_url, runner = await _start_stub_server([("GET", "/v1/models", handle_models)])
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
        key_all = await create_api_key(e2e_client, name="all-models")
        key_restricted = await create_api_key(
            e2e_client,
            name="mythos-only",
            allowed_models=["claude-mythos-5-preview"],
        )

        unauth = await e2e_client.get("/v1/models")
        assert unauth.status_code == 401

        first = await e2e_client.get("/v1/models", headers={"Authorization": f"Bearer {key_all['key']}"})
        assert first.status_code == 200
        items = {item["id"]: item for item in first.json()["data"]}
        assert "claude-sonnet-5-5" in items
        assert "claude-haiku-5-5" in items
        assert "claude-mythos-5-preview" in items
        assert items["claude-mythos-5-preview"]["owned_by"] == "anthropic"
        assert len(calls) == 2

        second = await e2e_client.get("/v1/models", headers={"Authorization": f"Bearer {key_all['key']}"})
        assert second.status_code == 200
        assert len(calls) == 2

        single = await e2e_client.get(
            "/v1/models/claude-mythos-5-preview",
            headers={"Authorization": f"Bearer {key_all['key']}"},
        )
        assert single.status_code == 200
        assert single.json()["id"] == "claude-mythos-5-preview"

        restricted = await e2e_client.get("/v1/models", headers={"Authorization": f"Bearer {key_restricted['key']}"})
        assert restricted.status_code == 200
        restricted_ids = {item["id"] for item in restricted.json()["data"]}
        assert "claude-mythos-5-preview" in restricted_ids
        assert "claude-haiku-5-5" not in restricted_ids

        dashboard = await e2e_client.get("/api/models/anthropic")
        assert dashboard.status_code == 200
        assert "claude-mythos-5-preview" in dashboard.json()["models"]
        assert len(calls) == 2
    finally:
        await runner.cleanup()
        get_settings.cache_clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("follower", [False, True])
async def test_codex_discovers_every_account_and_routes_by_account_eligibility(
    follower: bool,
    e2e_client: AsyncClient,
    setup_dashboard_password,
    enable_api_key_auth,
    create_api_key,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if follower:

        async def decline_leadership() -> bool:
            return False

        monkeypatch.setattr(get_leader_election(), "try_acquire", decline_leadership)

    discovery_tokens: list[str] = []
    routed_tokens: list[str] = []

    def _model_entry(slug: str) -> dict[str, object]:
        return {
            "slug": slug,
            "display_name": slug,
            "description": f"Model {slug}",
            "context_window": 272000,
            "input_modalities": ["text"],
            "supported_reasoning_levels": [{"effort": "medium", "description": "Medium"}],
            "default_reasoning_level": "medium",
            "supports_reasoning_summaries": False,
            "support_verbosity": False,
            "default_verbosity": None,
            "prefer_websockets": False,
            "supports_parallel_tool_calls": True,
            "supported_in_api": True,
            "minimal_client_version": None,
            "priority": 0,
            "available_in_plans": ["plus"],
        }

    async def handle_codex_models(request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "")
        discovery_tokens.append(auth)
        if auth == "Bearer tok-codex-a":
            return web.json_response({"models": [_model_entry("gpt-5.4")]})
        if auth == "Bearer tok-codex-b":
            return web.json_response(
                {"models": [_model_entry("gpt-5.4"), _model_entry("gpt-5.6-exclusive"), _model_entry("gpt-6.1-sol")]}
            )
        return web.json_response({"error": {"message": "unauthorized"}}, status=401)

    async def handle_codex_responses(request: web.Request) -> web.StreamResponse:
        auth = request.headers.get("Authorization", "")
        routed_tokens.append(auth)
        body = await request.json()
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        blocks = [
            codex_rate_limits_event(),
            response_created("resp_exclusive", 0),
            *message_output_block("msg_exclusive", f"ok:{body['model']}", 0, 1),
            response_completed_empty("resp_exclusive", 5),
        ]
        for block in blocks:
            await resp.write(block.encode("utf-8"))
        await resp.write_eof()
        return resp

    base_url, runner = await _start_stub_server(
        [
            ("GET", "/backend-api/codex/models", handle_codex_models),
            ("POST", "/backend-api/codex/responses", handle_codex_responses),
        ]
    )
    try:
        monkeypatch.setenv("AGENT_LB_UPSTREAM_BASE_URL", f"{base_url}/backend-api")
        get_settings.cache_clear()

        await _insert_account(
            account_id="acc_codex_a",
            chatgpt_account_id="cgpt-a",
            email="codex-a@example.com",
            provider=OPENAI_PROVIDER_NAME,
            plan_type="plus",
            access_token="tok-codex-a",
        )
        await _insert_account(
            account_id="acc_codex_b",
            chatgpt_account_id="cgpt-b",
            email="codex-b@example.com",
            provider=OPENAI_PROVIDER_NAME,
            plan_type="plus",
            access_token="tok-codex-b",
        )

        scheduler = ModelRefreshScheduler(interval_seconds=300, enabled=True)
        await scheduler._refresh_once()  # noqa: SLF001

        assert sorted(discovery_tokens) == ["Bearer tok-codex-a", "Bearer tok-codex-b"]

        await setup_dashboard_password(e2e_client)
        await enable_api_key_auth(e2e_client)
        key = await create_api_key(e2e_client, name="codex-routing")
        headers = {"Authorization": f"Bearer {key['key']}"}

        listed = await e2e_client.get("/v1/models", headers=headers)
        assert listed.status_code == 200
        model_ids = {item["id"] for item in listed.json()["data"]}
        assert "gpt-5.4" in model_ids
        assert "gpt-5.6-exclusive" in model_ids
        assert "gpt-6.1-sol" in model_ids

        for model in ("gpt-5.6-exclusive", "gpt-5.6-exclusive", "gpt-6.1-sol", "gpt-6.1-sol-high"):
            resp = await e2e_client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "ping"}],
                    "stream": False,
                },
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["choices"][0]["message"]["content"] == f"ok:{model.removesuffix('-high')}"

        restricted = await create_api_key(e2e_client, name="restricted", allowed_models=["gpt-5.4"])
        denied = await e2e_client.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {restricted['key']}"},
            json={"model": "gpt-6.1-sol", "input": "ping"},
        )
        assert denied.status_code == 403, denied.text
        assert denied.json()["error"]["code"] == "model_not_allowed"

        monkeypatch.setenv("AGENT_LB_EXCLUDED_MODEL_PATTERNS", '["gpt-6.1-sol", "gpt-6.1-sol-*"]')
        get_settings.cache_clear()
        filtered = await e2e_client.get("/v1/models", headers=headers)
        assert filtered.status_code == 200, filtered.text
        assert "gpt-6.1-sol" not in {item["id"] for item in filtered.json()["data"]}
        excluded = await e2e_client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": "GPT-6.1-SOL", "messages": [{"role": "user", "content": "ping"}]},
        )
        assert excluded.status_code == 400, excluded.text
        assert excluded.json()["error"]["code"] == "model_not_allowed"
        assert routed_tokens == ["Bearer tok-codex-b"] * 4
    finally:
        await runner.cleanup()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_gemini_merges_antigravity_models_with_static_fallback(
    e2e_client: AsyncClient,
    setup_dashboard_password,
    enable_api_key_auth,
    create_api_key,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fail_upstream = False

    async def handle_fetch_models(request: web.Request) -> web.Response:
        del request
        if fail_upstream:
            return web.json_response({"error": {"message": "upstream down"}}, status=500)
        return web.json_response(
            {
                "models": {
                    "gemini-4-neon": {"displayName": "Gemini 4 Neon"},
                    "gemini-2.5-pro": {
                        "displayName": "Gemini 2.5 Pro",
                        "description": "Gemini 2.5 Pro preview",
                        "maxTokens": 2_000_000,
                        "maxOutputTokens": 65_536,
                        "supportsThinking": True,
                    },
                    "gemini-2.5-flash": {
                        "displayName": "Gemini 2.5 Flash",
                        "supportsThinking": False,
                    },
                    "gemini-internal-hidden": {
                        "displayName": "Internal Hidden",
                        "isInternal": True,
                    },
                    "claude-3p-ignored": {
                        "displayName": "Ignored 3P",
                    },
                }
            }
        )

    base_url, runner = await _start_stub_server([("POST", "/v1internal:fetchAvailableModels", handle_fetch_models)])
    try:
        monkeypatch.setenv("AGENT_LB_GEMINI_CODE_ASSIST_BASE_URL", base_url)
        get_settings.cache_clear()
        reset_gemini_model_discovery_state()

        await setup_dashboard_password(e2e_client)
        await enable_api_key_auth(e2e_client)
        key = await create_api_key(e2e_client, name="gemini-discovery")
        headers = {"Authorization": f"Bearer {key['key']}"}

        fallback_v1 = await e2e_client.get("/v1/models", headers=headers)
        assert fallback_v1.status_code == 200
        fallback_ids = {item["id"] for item in fallback_v1.json()["data"]}
        assert "gemini-4-neon" in fallback_ids
        assert "gemini-4-hydrogen" in fallback_ids
        assert "gemini-2.5-pro" not in fallback_ids

        await _insert_account(
            account_id="acc_gemini_a",
            workspace_id="proj-gemini-a",
            email="gemini-a@example.com",
            provider=GEMINI_PROVIDER_NAME,
            plan_type="gemini",
            access_token="tok-gemini-a",
        )

        scheduler = ModelRefreshScheduler(interval_seconds=300, enabled=True)
        await scheduler._refresh_once()  # noqa: SLF001

        merged_v1 = await e2e_client.get("/v1/models", headers=headers)
        assert merged_v1.status_code == 200
        v1_items = {item["id"]: item for item in merged_v1.json()["data"]}
        assert "gemini-4-neon" in v1_items
        assert "gemini-2.5-pro" in v1_items
        assert "gemini-2.5-flash" in v1_items
        assert "gemini-internal-hidden" not in v1_items
        assert "claude-3p-ignored" not in v1_items
        assert v1_items["gemini-2.5-pro"]["owned_by"] == "gemini"
        assert v1_items["gemini-2.5-pro"]["context_length"] == 2_000_000
        assert v1_items["gemini-2.5-flash"]["supports_reasoning"] is False

        v1beta_list = await e2e_client.get("/v1beta/models", headers=headers)
        assert v1beta_list.status_code == 200
        beta_by_name = {entry["name"]: entry for entry in v1beta_list.json()["models"]}
        assert "models/gemini-4-neon" in beta_by_name
        assert "models/gemini-2.5-pro" in beta_by_name
        assert beta_by_name["models/gemini-2.5-pro"]["displayName"] == "Gemini 2.5 Pro"
        assert beta_by_name["models/gemini-2.5-pro"]["inputTokenLimit"] == 2_000_000
        assert beta_by_name["models/gemini-2.5-flash"]["thinking"] is False

        v1beta_single = await e2e_client.get("/v1beta/models/gemini-2.5-pro", headers=headers)
        assert v1beta_single.status_code == 200
        assert v1beta_single.json()["displayName"] == "Gemini 2.5 Pro"

        antigravity_list = await e2e_client.get(
            "/v1beta/models",
            headers={**headers, "User-Agent": "antigravity/cli/1.5.12"},
        )
        assert antigravity_list.status_code == 200
        agy_names = [entry["name"] for entry in antigravity_list.json()["models"]]
        assert "models/gemini-4-neon" not in agy_names
        assert "models/gemini-4-neon-medium" in agy_names
        assert "models/gemini-2.5-pro" in agy_names
        assert "models/gemini-2.5-flash" in agy_names

        fail_upstream = True
        await scheduler._refresh_once()  # noqa: SLF001
        preserved = await e2e_client.get("/v1beta/models/gemini-2.5-pro", headers=headers)
        assert preserved.status_code == 200
        assert json.loads(preserved.text)["name"] == "models/gemini-2.5-pro"
    finally:
        await runner.cleanup()
        get_settings.cache_clear()
