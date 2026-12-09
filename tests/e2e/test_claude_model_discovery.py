from __future__ import annotations

import json
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from scripts.proxy_bench import environment

MYTHOS = "claude-mythos-5-2"
MODELS = [
    {
        "id": model,
        "type": "model",
        "display_name": name,
        "created_at": "2026-10-01T00:00:00Z",
    }
    for model, name in (
        (MYTHOS, "Mythos 5.2"),
        ("claude-mythos-5-1", "Mythos 5.1"),
        ("claude-opus-5-5", "Claude Opus 5.5"),
    )
]


@pytest.fixture
def catalog_server(tmp_path, request):
    state = SimpleNamespace(status=getattr(request, "param", 200), calls=[])

    class Upstream(BaseHTTPRequestHandler):
        def do_GET(self):
            state.calls.append((self.path, dict(self.headers)))
            if state.status == "slow":
                time.sleep(5)
            payload = {"data": MODELS, "has_more": False}
            if state.status == "malformed":
                payload = {"data": [{"id": MYTHOS}]}
            body = json.dumps(payload).encode()
            self.send_response(state.status if isinstance(state.status, int) else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    worker = threading.Thread(target=upstream.serve_forever, daemon=True)
    worker.start()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env = environment(tmp_path, f"http://127.0.0.1:{upstream.server_port}")
    env["AGENT_LB_MODEL_ALIASES"] = json.dumps({"research": MYTHOS})
    env["AGENT_LB_EXCLUDED_MODEL_PATTERNS"] = '["claude-opus-*"]'
    env["AGENT_LB_SEAT_QUOTA_SCHEDULER_ENABLED"] = "false"
    root = Path(__file__).resolve().parents[2]
    log_path = tmp_path / "server.log"
    try:
        with log_path.open("w") as log:
            process = subprocess.Popen(
                [sys.executable, "scripts/proxy_bench.py", "--serve", str(port)],
                cwd=root,
                env=env,
                stdout=log,
                stderr=log,
            )
            try:
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=15, trust_env=False) as client:
                    for _ in range(200):
                        if process.poll() is not None:
                            pytest.fail(log_path.read_text()[-6000:])
                        try:
                            if client.get("/health/ready").status_code == 200:
                                break
                        except httpx.ConnectError:
                            pass
                        time.sleep(0.1)
                    else:
                        pytest.fail(log_path.read_text()[-6000:])
                    yield client, state, tmp_path / "store.db"
            finally:
                process.terminate()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
    finally:
        upstream.shutdown()
        upstream.server_close()
        worker.join(timeout=5)


@pytest.mark.e2e
def test_claude_catalog_listing_lookup_and_shared_cache(catalog_server):
    client, state, _ = catalog_server
    response = client.get("/v1/models")
    assert response.status_code == 200, response.text
    catalog = response.json()
    listed = {entry["id"]: entry for entry in catalog["data"]}
    assert MYTHOS in listed
    assert "claude-mythos-5-1" in listed
    assert "claude-opus-5-5" not in listed
    assert "gpt-5.4" in listed
    assert all(not entry["slug"].startswith("claude-") for entry in catalog["models"])
    assert listed[MYTHOS]["owned_by"] == "anthropic"
    assert listed[MYTHOS]["display_name"] == "Mythos 5.2"
    assert listed[MYTHOS]["created_at"] == MODELS[0]["created_at"]
    assert listed[MYTHOS]["type"] == "model"
    assert listed[MYTHOS]["api_types"] == ["messages"]
    assert listed["research"]["target_model"] == MYTHOS
    assert listed["research"]["display_name"] == "Mythos 5.2"
    for model in (MYTHOS, "research"):
        lookup = client.get(f"/v1/models/{model}")
        assert lookup.status_code == 200, lookup.text
        assert lookup.json()["display_name"] == listed[model]["display_name"]
    assert client.get("/v1/models/claude-opus-5-5").status_code == 404
    dashboard = client.get("/api/models/anthropic")
    assert dashboard.status_code == 200, dashboard.text
    assert dashboard.json()["models"] == [entry["id"] for entry in MODELS]
    assert dashboard.json()["stale"] is False
    assert len(state.calls) == 1
    path, headers = state.calls[0]
    assert path == "/v1/models?limit=1000"
    assert headers["Authorization"] == "Bearer bench-access"
    assert "anthropic-beta" in {key.lower() for key in headers}


@pytest.mark.e2e
def test_claude_catalog_respects_api_key_scope(catalog_server):
    client, _, _ = catalog_server
    settings = client.put(
        "/api/settings",
        json={
            "stickyThreadsEnabled": False,
            "preferEarlierResetAccounts": False,
            "totpRequiredOnLogin": False,
            "apiKeyAuthEnabled": True,
        },
    )
    assert settings.status_code == 200, settings.text
    for policy in ({"allowedModels": [MYTHOS]}, {"enforcedModel": MYTHOS}):
        created = client.post("/api/api-keys/", json={"name": "catalog-key", **policy})
        assert created.status_code == 200, created.text
        headers = {"Authorization": f"Bearer {created.json()['key']}"}
        response = client.get("/v1/models", headers=headers)
        assert response.status_code == 200, response.text
        assert {item["id"] for item in response.json()["data"]} == {MYTHOS, "research"}
        assert client.get(f"/v1/models/{MYTHOS}", headers=headers).status_code == 200
        hidden = client.get("/v1/models/claude-mythos-5-1", headers=headers)
        assert hidden.status_code == 404
        assert hidden.json()["error"]["code"] == "model_not_found"
    assert client.get("/v1/models").status_code == 401
    assert client.get(f"/v1/models/{MYTHOS}").status_code == 401


@pytest.mark.e2e
def test_catalog_without_claude_account_preserves_other_models(catalog_server):
    client, state, _ = catalog_server
    removed = client.delete("/api/accounts/bench-anthropic")
    assert removed.status_code == 200, removed.text
    response = client.get("/v1/models")
    assert response.status_code == 200, response.text
    assert "gpt-5.4" in {entry["id"] for entry in response.json()["data"]}
    assert not state.calls


@pytest.mark.e2e
@pytest.mark.parametrize("catalog_server", [401, 503, "malformed"], indirect=True)
def test_claude_discovery_failure_preserves_other_models_and_account(catalog_server):
    client, state, database = catalog_server
    response = client.get("/v1/models")
    assert response.status_code == 200, response.text
    ids = {item["id"] for item in response.json()["data"]}
    assert "gpt-5.4" in ids
    assert MYTHOS not in ids
    assert len(state.calls) == 1
    assert client.get("/v1/models").status_code == 200
    assert len(state.calls) == 1
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT status FROM accounts WHERE provider='anthropic'").fetchone() == ("active",)


@pytest.mark.e2e
@pytest.mark.parametrize("catalog_server", ["slow"], indirect=True)
def test_slow_claude_discovery_does_not_block_other_provider_catalogs(catalog_server):
    client, state, _ = catalog_server
    started = time.monotonic()
    response = client.get("/v1/models")
    assert response.status_code == 200, response.text
    assert time.monotonic() - started < 4.5
    assert "gpt-5.4" in {item["id"] for item in response.json()["data"]}
    started = time.monotonic()
    assert client.get("/v1/models").status_code == 200
    assert time.monotonic() - started < 1.5
    assert len(state.calls) == 1
