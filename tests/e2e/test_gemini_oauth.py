from __future__ import annotations

import socket
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
import pytest_asyncio
from aiohttp import web
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.clients.google_oauth import _agent_secret, google_client_credentials
from app.core.clients.oauth import pkce_challenge
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.providers import get_provider
from app.db.models import Account
from app.db.session import SessionLocal
from app.modules.oauth.service import stop_oauth_flows
from tests.floor.oauth_flow_support import encode_jwt

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def google_configuration(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("AGENT_LB_GEMINI_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("AGENT_LB_GEMINI_OAUTH_CLIENT_SECRET", raising=False)
    _agent_secret.cache_clear()
    get_settings.cache_clear()
    yield
    _agent_secret.cache_clear()
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_gemini_default_login_needs_no_config_or_helper(async_client):
    response = await async_client.post("/api/oauth/start", json={"provider": "gemini", "forceMethod": "browser"})
    assert response.status_code == 200
    flow = response.json()
    params = parse_qs(urlsplit(flow["authorizationUrl"]).query)
    assert params["client_id"][0].endswith(".apps.googleusercontent.com")
    assert params["code_challenge_method"] == ["S256"]
    assert "client_secret" not in params
    assert google_client_credentials().client_secret not in response.text


@pytest.mark.asyncio
async def test_gemini_callback_config_does_not_require_credentials(async_client):
    response = await async_client.get("/api/oauth/config", params={"provider": "gemini"})
    assert response.status_code == 200
    assert response.json() == {"callbackUrl": "https://antigravity.google/oauth-callback"}


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["CLIENT_ID", "CLIENT_SECRET"])
async def test_gemini_partial_credentials_fail_before_authorization(async_client, monkeypatch, field):
    monkeypatch.setenv(f"AGENT_LB_GEMINI_OAUTH_{field}", "configured-value")
    get_settings.cache_clear()
    response = await async_client.post("/api/oauth/start", json={"provider": "gemini", "forceMethod": "browser"})
    assert response.status_code == 502
    assert "Configure both" in response.json()["error"]["message"]
    assert "configured-value" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client_id", "client_secret"),
    [("configured-value", ""), ("", "configured-value"), ("configured-value", " "), (" ", "configured-value")],
)
async def test_gemini_empty_or_whitespace_override_fails_before_authorization(
    async_client, monkeypatch, client_id, client_secret
):
    monkeypatch.setenv("AGENT_LB_GEMINI_OAUTH_CLIENT_ID", client_id)
    monkeypatch.setenv("AGENT_LB_GEMINI_OAUTH_CLIENT_SECRET", client_secret)
    get_settings.cache_clear()
    response = await async_client.post("/api/oauth/start", json={"provider": "gemini", "forceMethod": "browser"})
    assert response.status_code == 502
    assert "non-empty" in response.json()["error"]["message"]
    assert "authorizationUrl" not in response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("helper_output", ["", "printf failed >&2; exit 1"])
async def test_gemini_broken_existing_helper_does_not_switch_clients(async_client, tmp_path, helper_output):
    helper = tmp_path / "agent-secret"
    helper.write_text(f"#!/bin/sh\n{helper_output}\n")
    helper.chmod(0o700)
    response = await async_client.post("/api/oauth/start", json={"provider": "gemini", "forceMethod": "browser"})
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "gemini_client_unavailable"


@pytest_asyncio.fixture
async def google_vendor(monkeypatch):
    await stop_oauth_flows()
    observed = {"expected_client_id": "test-google-client", "expected_client_secret": "test-google-secret"}

    async def authorize(request):
        observed["authorization"] = dict(request.query)
        return web.HTTPFound(
            request.query["redirect_uri"] + "?" + urlencode({"code": "google-code", "state": request.query["state"]})
        )

    async def token(request):
        form = dict(await request.post())
        assert form["client_id"] == observed["expected_client_id"]
        assert form["client_secret"] == observed["expected_client_secret"]
        if form["grant_type"] == "refresh_token":
            assert form["refresh_token"] == "google-refresh"
            observed["refresh"] = form
            return web.json_response({"access_token": "refreshed-google-access", "expires_in": 3600})
        observed["token"] = form
        authorization = observed["authorization"]
        assert form["redirect_uri"] == authorization["redirect_uri"]
        assert pkce_challenge(form["code_verifier"]) == authorization["code_challenge"]
        return web.json_response(
            {
                "access_token": "google-access",
                "refresh_token": "google-refresh",
                "id_token": encode_jwt({"sub": "google-subject", "email": "google@example.invalid"}),
                "expires_in": 3600,
            }
        )

    upstream = web.Application()
    upstream.add_routes([web.get("/authorize", authorize), web.post("/token", token)])
    runner = web.AppRunner(upstream)
    await runner.setup()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    await web.SockSite(runner, listener).start()
    with socket.socket() as callback:
        callback.bind(("127.0.0.1", 0))
        callback_port = callback.getsockname()[1]
    for name, value in {
        "GEMINI_OAUTH_CLIENT_ID": "test-google-client",
        "GEMINI_OAUTH_CLIENT_SECRET": "test-google-secret",
        "GEMINI_OAUTH_AUTHORIZE_URL": f"http://127.0.0.1:{port}/authorize",
        "GEMINI_OAUTH_TOKEN_URL": f"http://127.0.0.1:{port}/token",
        "OAUTH_CALLBACK_HOST": "127.0.0.1",
        "OAUTH_CALLBACK_PORT": str(callback_port),
    }.items():
        monkeypatch.setenv(f"AGENT_LB_{name}", value)
    get_settings.cache_clear()
    try:
        yield observed, callback_port
    finally:
        await stop_oauth_flows()
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("source", ["configured", "bundled"])
async def test_gemini_login_preserves_callback(google_vendor, async_client, automatic, source, monkeypatch):
    observed, port = google_vendor
    if source == "bundled":
        monkeypatch.delenv("AGENT_LB_GEMINI_OAUTH_CLIENT_ID")
        monkeypatch.delenv("AGENT_LB_GEMINI_OAUTH_CLIENT_SECRET")
        get_settings.cache_clear()
    credentials = google_client_credentials()
    if source == "configured":
        assert credentials.client_id == "test-google-client"
        assert credentials.client_secret == "test-google-secret"
    observed["expected_client_id"] = credentials.client_id
    observed["expected_client_secret"] = credentials.client_secret
    assert credentials.client_secret not in repr(credentials)
    callback_url = f"http://localhost:{port}/callback" if automatic else None
    response = await async_client.post(
        "/api/oauth/start", json={"provider": "gemini", "forceMethod": "browser", "callbackUrl": callback_url}
    )
    response.raise_for_status()
    flow = response.json()
    assert credentials.client_secret not in response.text
    expected = callback_url or "https://antigravity.google/oauth-callback"
    assert flow["callbackUrl"] == expected
    assert parse_qs(urlsplit(flow["authorizationUrl"]).query)["redirect_uri"] == [expected]
    assert flow["intervalSeconds"] == 2
    async with AsyncClient() as browser:
        authorization = await browser.get(flow["authorizationUrl"])
        assert authorization.status_code == 302
        redirected = authorization.headers["location"]
        if automatic:
            completed = await browser.get(redirected)
        else:
            completed = await async_client.post(
                "/api/oauth/manual-callback", json={"flowId": flow["flowId"], "callbackUrl": redirected}
            )
        completed.raise_for_status()
    status = await async_client.get("/api/oauth/status", params={"flowId": flow["flowId"]})
    assert status.json()["status"] == "success"
    assert observed["token"]["redirect_uri"] == expected
    assert observed["authorization"]["access_type"] == "offline"
    async with SessionLocal() as session:
        account = (await session.execute(select(Account).where(Account.provider == "gemini"))).scalar_one()
        assert account.email == "google@example.invalid"
        assert TokenEncryptor().decrypt(account.refresh_token_encrypted) == "google-refresh"
    refreshed = await get_provider("gemini").refresh_access_token("google-refresh")
    assert refreshed.access_token == "refreshed-google-access"
    assert refreshed.refresh_token == "google-refresh"
    assert observed["refresh"]["client_id"] == credentials.client_id


@pytest.mark.asyncio
async def test_gemini_existing_secret_helper_supports_authorization_exchange_and_refresh(
    google_vendor, async_client, monkeypatch, tmp_path
):
    observed, _ = google_vendor
    helper = tmp_path / "agent-secret"
    helper.write_text(
        '#!/bin/sh\ncase "$2" in\n'
        "  *client-id) printf test-google-client ;;\n"
        "  *client-secret) printf test-google-secret ;;\n"
        "  *) exit 1 ;;\nesac\n"
    )
    helper.chmod(0o700)
    monkeypatch.delenv("AGENT_LB_GEMINI_OAUTH_CLIENT_ID")
    monkeypatch.delenv("AGENT_LB_GEMINI_OAUTH_CLIENT_SECRET")
    get_settings.cache_clear()
    credentials = google_client_credentials()
    assert credentials.client_id == "test-google-client"
    assert credentials.client_secret == "test-google-secret"
    assert "test-google-secret" not in repr(credentials)
    observed["expected_client_id"] = credentials.client_id
    observed["expected_client_secret"] = credentials.client_secret
    response = await async_client.post("/api/oauth/start", json={"provider": "gemini", "forceMethod": "browser"})
    response.raise_for_status()
    flow = response.json()
    assert parse_qs(urlsplit(flow["authorizationUrl"]).query)["client_id"] == [credentials.client_id]
    async with AsyncClient() as browser:
        authorization = await browser.get(flow["authorizationUrl"])
        assert authorization.status_code == 302
        redirected = authorization.headers["location"]
    completed = await async_client.post(
        "/api/oauth/manual-callback", json={"flowId": flow["flowId"], "callbackUrl": redirected}
    )
    completed.raise_for_status()
    status = await async_client.get("/api/oauth/status", params={"flowId": flow["flowId"]})
    assert status.json()["status"] == "success"
    assert observed["token"]["client_id"] == credentials.client_id
    assert observed["token"]["client_secret"] == credentials.client_secret
    refreshed = await get_provider("gemini").refresh_access_token("google-refresh")
    assert refreshed.access_token == "refreshed-google-access"
    assert observed["refresh"]["client_id"] == credentials.client_id
    assert observed["refresh"]["client_secret"] == credentials.client_secret


@pytest.mark.asyncio
async def test_gemini_custom_callback_survives_restart_and_config_change(google_vendor, app_instance, monkeypatch):
    _, port = google_vendor
    callback_url = f"http://localhost:{port}/callback"
    async with AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as client:
        async with app_instance.router.lifespan_context(app_instance):
            response = await client.post(
                "/api/oauth/start",
                json={"provider": "gemini", "forceMethod": "browser", "callbackUrl": callback_url},
            )
            response.raise_for_status()
            flow = response.json()
            async with AsyncClient() as browser:
                authorization = await browser.get(flow["authorizationUrl"])
                redirected = authorization.headers["location"]
        monkeypatch.setenv("AGENT_LB_GEMINI_OAUTH_REDIRECT_URI", "https://changed.example.invalid/callback")
        get_settings.cache_clear()
        async with app_instance.router.lifespan_context(app_instance):
            completed = await client.post(
                "/api/oauth/manual-callback", json={"flowId": flow["flowId"], "callbackUrl": redirected}
            )
            completed.raise_for_status()
            assert completed.json()["status"] == "success"
