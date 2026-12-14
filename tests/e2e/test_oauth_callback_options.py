from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest

from app.core.config.settings import get_settings
from tests.floor.test_oauth_callback_errors import oauth_vendor as oauth_vendor

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "callback_url",
    [
        None,
        "",
        "  ",
        "http://127.0.0.1:1455/auth/callback",
        "http://[::1]:1455/auth/callback",
        "https://callback.example.invalid/auth/callback?source=browser",
    ],
)
async def test_callback_default_and_override(oauth_vendor, async_client, monkeypatch, callback_url):
    default = "http://localhost:1455/callback"
    monkeypatch.setenv("AGENT_LB_OAUTH_REDIRECT_URI", default)
    get_settings.cache_clear()
    config = await async_client.get("/api/oauth/config")
    assert config.status_code == 200
    assert config.json() == {"callbackUrl": default}
    response = await async_client.post(
        "/api/oauth/start", json={"forceMethod": "browser", "provider": "openai", "callbackUrl": callback_url}
    )
    assert response.status_code == 200
    flow = response.json()
    expected = callback_url if callback_url and callback_url.strip() else default
    assert flow["callbackUrl"] == expected
    assert parse_qs(urlsplit(flow["authorizationUrl"]).query)["redirect_uri"] == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("callback_url", "expected_fragment"),
    [
        ("/auth/callback", "HTTP(S)"),
        ("javascript:alert(1)", "HTTP(S)"),
        ("ftp://localhost/callback", "HTTP(S)"),
        ("http:///callback", "HTTP(S)"),
        ("https://user:password@example.invalid/callback", "HTTP(S)"),
        ("http://localhost/callback#fragment", "HTTP(S)"),
        ("http://localhost:0/callback", "1 and 65535"),
        ("https://callback.example.invalid:0/callback", "1 and 65535"),
        ("http://localhost:99999/callback", "1 and 65535"),
        ("http://local host/callback", "HTTP(S)"),
        ("http://localhost/\ncallback", "HTTP(S)"),
        ("http://localhost/\x7fcallback", "HTTP(S)"),
        ("http://callback.example.invalid/auth/callback", "HTTPS"),
    ],
)
async def test_invalid_callback_url_is_rejected(async_client, callback_url, expected_fragment):
    response = await async_client.post(
        "/api/oauth/start", json={"forceMethod": "browser", "provider": "openai", "callbackUrl": callback_url}
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert expected_fragment in error["message"]
    assert not error["message"].startswith("Value error, ")


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,method", [("openai", "device"), ("anthropic", "browser"), ("gemini", "device")])
async def test_callback_override_requires_supported_browser(async_client, provider, method):
    response = await async_client.post(
        "/api/oauth/start",
        json={"forceMethod": method, "provider": provider, "callbackUrl": "http://localhost:1455/auth/callback"},
    )
    assert response.status_code == 400
