from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from app.core.config.settings import get_settings


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _write_gemini_reading(
    path: Path, now: datetime, *, usable_now: bool, five_hour_used: float, hold: str | None
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "account": "gemini",
        "observed_at": now.isoformat().replace("+00:00", "Z"),
        "usable_now": usable_now,
        "five_hour": {
            "used_percent": five_hour_used,
            "resets_at": (now + timedelta(hours=3)).isoformat().replace("+00:00", "Z"),
        },
        "weekly": {
            "used_percent": 40.0 if usable_now else 100.0,
            "resets_at": (now + timedelta(days=4)).isoformat().replace("+00:00", "Z"),
        },
    }
    if hold is not None:
        payload["hold"] = hold
    path.write_text(json.dumps(payload), encoding="utf-8")


def _seed_sqlite(
    db_path: Path,
    now: datetime,
    *,
    gemini_status: str,
    gemini_5h_used: float,
    anth_weekly_used: float = 20.0,
) -> None:
    now_s = now.strftime("%Y-%m-%d %H:%M:%S")
    reset_5h = int((now + timedelta(hours=4)).timestamp())
    reset_wk = int((now + timedelta(days=5)).timestamp())
    with sqlite3.connect(db_path) as db:
        db.execute("DELETE FROM usage_history")
        db.execute("DELETE FROM accounts")
        accounts = [
            ("gem01", "gem01@example.invalid", "gemini", "ultra", gemini_status),
            ("anth01", "anth01@example.invalid", "anthropic", "max", "active"),
            ("anth02", "anth02@example.invalid", "anthropic", "max", "active"),
            ("oai01", "oai01@example.invalid", "openai", "pro", "reauth_required"),
        ]
        for account_id, email, provider, plan_type, status in accounts:
            db.execute(
                """INSERT INTO accounts
                   (id, email, provider, plan_type, access_token_encrypted,
                    refresh_token_encrypted, last_refresh, status)
                   VALUES (?, ?, ?, ?, X'', X'', ?, ?)""",
                (account_id, email, provider, plan_type, now_s, status),
            )
        readings = [
            ("gem01", "primary", gemini_5h_used, 300, reset_5h),
            ("gem01", "secondary", 40.0 if gemini_status == "active" else 100.0, 10080, reset_wk),
            ("anth01", "primary", 20.0, 300, reset_5h),
            ("anth01", "secondary", anth_weekly_used, 10080, reset_wk),
            ("anth02", "primary", 20.0, 300, reset_5h),
            ("anth02", "secondary", anth_weekly_used, 10080, reset_wk),
        ]
        for account_id, window, used_pct, minutes, reset_at in readings:
            db.execute(
                """INSERT INTO usage_history
                   (account_id, recorded_at, window, used_percent, window_minutes, reset_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (account_id, now_s, window, used_pct, minutes, reset_at),
            )
        db.commit()


@pytest.mark.e2e
def test_configured_model_exclusions_and_neon_pick_nonvisual_restrictions_live_http(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    db_path = tmp_path / "store.db"
    gemini_usage = tmp_path / "seats" / "gemini.json"
    _write_gemini_reading(gemini_usage, now, usable_now=True, five_hour_used=90.0, hold=None)

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "AGENT_LB_DATA_DIR": str(tmp_path),
        "AGENT_LB_ENCRYPTION_KEY_FILE": str(tmp_path / "key"),
        "AGENT_LB_DATABASE_URL": f"sqlite+aiosqlite:///{db_path}",
        "AGENT_LB_BASE_URL": base_url,
        "AGENT_LB_USAGE_REFRESH_ENABLED": "false",
        "AGENT_LB_SEAT_QUOTA_SCHEDULER_ENABLED": "false",
        "AGENT_LB_GEMINI_USAGE": str(gemini_usage),
        "AGENT_LB_MODEL_ALIASES": '{"sol": "gpt-6.1-sol"}',
        "AGENT_LB_EXCLUDED_MODEL_PATTERNS": '["gpt-6.1-sol", "gpt-6.1-sol-*"]',
    }

    with (tmp_path / "agent-lb.log").open("w") as log:
        with subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
            env=env,
            stdout=log,
            stderr=log,
        ) as server:
            try:
                with httpx.Client(base_url=base_url, timeout=10, trust_env=False) as client:
                    for _ in range(300):
                        if server.poll() is not None:
                            pytest.fail((tmp_path / "agent-lb.log").read_text()[-4000:])
                        try:
                            if client.get("/health/ready").is_success:
                                break
                        except httpx.ConnectError:
                            pass
                        time.sleep(0.1)
                    else:
                        pytest.fail("Isolated agent-lb server never became ready")

                    models_resp = client.get("/v1/models")
                    assert models_resp.status_code == 200, models_resp.text
                    model_ids = {item["id"] for item in models_resp.json()["data"]}
                    assert "gpt-6.1-sol" not in model_ids
                    assert "sol" not in model_ids

                    for path in ("/v1/responses", "/v1/chat/completions"):
                        for model in ("gpt-6.1-sol", "sol", "gpt-6.1-sol-high", "GPT-6.1-SOL", " GpT-6.1-Sol-high "):
                            res = client.post(path, json={"model": model})
                            assert res.status_code == 400, (path, model, res.text)
                            err = res.json()["error"]
                            assert err["code"] == "model_not_allowed"
                            assert err["message"] == f"Model '{model}' is excluded by operator policy"

                    msg_res = client.post(
                        "/v1/messages",
                        json={
                            "model": "gpt-6.1-sol",
                            "max_tokens": 16,
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                    )
                    assert msg_res.status_code == 400, msg_res.text
                    msg_body = msg_res.json()
                    assert msg_body["type"] == "error"
                    assert msg_body["error"]["message"] == "Model 'gpt-6.1-sol' is excluded by operator policy"

                    _seed_sqlite(db_path, now, gemini_status="active", gemini_5h_used=90.0)
                    unqualified = client.get("/api/pools/neon-pick")
                    assert unqualified.status_code == 200, unqualified.text
                    assert unqualified.json()["pick"]["model"] == "claude-opus-5-5"

                    for params in ({"task_class": "e2e_browser_cua"}, {"task_class": "e2e"}, {"allow_opus": "false"}):
                        cua = client.get("/api/pools/neon-pick", params=params)
                        assert cua.status_code == 200, cua.text
                        body = cua.json()
                        assert body["pick"]["providerInstanceId"] == "gemini"
                        assert body["pick"]["model"] == "gemini-4-neon-medium"
                        assert body["neon"]["usable_now"] is True
                        assert all(item["model"] != "claude-opus-5-5" for item in body["fallback_order"])

                    _write_gemini_reading(gemini_usage, now, usable_now=False, five_hour_used=100.0, hold="vendor_cap")
                    _seed_sqlite(
                        db_path,
                        now,
                        gemini_status="quota_exceeded",
                        gemini_5h_used=100.0,
                        anth_weekly_used=70.0,
                    )

                    ex_default = client.get("/api/pools/neon-pick")
                    assert ex_default.status_code == 200, ex_default.text
                    assert ex_default.json()["pick"]["model"] == "claude-opus-5-5"

                    ex_cua = client.get("/api/pools/neon-pick", params={"task_class": "e2e_browser_cua"})
                    assert ex_cua.status_code == 200, ex_cua.text
                    ex_body = ex_cua.json()
                    assert ex_body["pick"]["providerInstanceId"] == "claudeAgent"
                    assert ex_body["pick"]["model"] == "claude-fable-5-2"
                    assert ex_body["neon"]["usable_now"] is False
                    assert ex_body["codex"]["health"]["fallback_eligible"] is False
                    assert "Opus 5.5 restricted" in ex_body["why"]
                    assert all(item["model"] != "claude-opus-5-5" for item in ex_body["fallback_order"])

                    ex_headroom = client.get(
                        "/api/pools/headroom", params={"include": "neon", "task_class": "e2e_browser_cua"}
                    )
                    assert ex_headroom.status_code == 200, ex_headroom.text
                    assert ex_headroom.json()["neon_pick"]["pick"]["model"] == "claude-fable-5-2"

                    ex_visual = client.get("/api/pools/neon-pick", params={"task_class": "visual_docs_ui"})
                    assert ex_visual.status_code == 200, ex_visual.text
                    assert ex_visual.json()["pick"]["model"] == "claude-opus-5-5"
            finally:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()


@pytest.mark.e2e
@pytest.mark.parametrize("patterns", ["[]", '["gpt-6.1-sol"]'])
async def test_proxy_body_limit_is_independent_of_model_policy(
    e2e_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, patterns: str
) -> None:
    monkeypatch.setenv("AGENT_LB_MODEL_ALIASES", "{}")
    monkeypatch.setenv("AGENT_LB_EXCLUDED_MODEL_PATTERNS", patterns)
    monkeypatch.setenv("AGENT_LB_MAX_DECOMPRESSED_BODY_BYTES", "128")
    monkeypatch.setenv("AGENT_LB_MAX_DECOMPRESSED_RESPONSES_BODY_BYTES", "256")
    get_settings.cache_clear()
    try:
        response = await e2e_client.post("/v1/responses", json={"model": "gpt-6.2-sol", "input": "x" * 300})
        assert response.status_code == 413, response.text
        assert response.json()["error"] == {"type": "invalid_request_error", "message": "Request body too large"}
    finally:
        get_settings.cache_clear()
