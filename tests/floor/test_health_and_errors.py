from __future__ import annotations

import pytest

from app import __version__
from app.static_routes import resolve_static_asset_path

pytestmark = pytest.mark.integration


def test_resolve_static_asset_rejects_parent_traversal(tmp_path):
    static_root = tmp_path / "static"
    static_root.mkdir()
    (tmp_path / "secret.txt").write_text("secret")

    assert resolve_static_asset_path(static_root.resolve(), "../secret.txt") is None


def test_resolve_static_asset_rejects_symlink_escape(tmp_path):
    static_root = tmp_path / "static"
    static_root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (static_root / "outside.txt").symlink_to(outside)

    assert resolve_static_asset_path(static_root.resolve(), "outside.txt") is None


@pytest.mark.asyncio
async def test_health_endpoint_ok(async_client):
    response = await async_client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["X-App-Version"] == __version__


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/health", "/api/health", "/api/hello"])
async def test_health_probes_allow_get_and_head(async_client, path):
    get_response = await async_client.get(path)
    assert get_response.status_code == 200
    assert get_response.json() == {"status": "ok"}
    head_response = await async_client.head(path)
    assert head_response.status_code == 200
    assert head_response.content == b""
