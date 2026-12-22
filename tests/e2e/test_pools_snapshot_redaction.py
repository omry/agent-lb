from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
import pytest

ROW_KEYS = {
    "id",
    "label",
    "provider",
    "pool",
    "status",
    "usable",
    "hold_reason",
    "subscription_status",
    "plan_type",
    "observed_at",
    "stale",
    "windows",
}


@pytest.mark.e2e
def test_keyless_snapshot_is_redacted_and_agrees_with_headroom(tmp_path):
    if not os.environ.get("PG_CLUSTER_CONF_ROOT"):
        pytest.skip("Run with pg_virtualenv for a disposable PostgreSQL database")

    now = datetime.now(timezone.utc)
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "AGENT_LB_DATA_DIR": str(tmp_path),
        "AGENT_LB_ENCRYPTION_KEY_FILE": str(tmp_path / "key"),
        "AGENT_LB_DATABASE_URL": (
            f"postgresql+asyncpg://{os.environ['PGUSER']}:{os.environ['PGPASSWORD']}"
            f"@127.0.0.1:{os.environ['PGPORT']}/{os.environ['PGDATABASE']}"
        ),
        "AGENT_LB_USAGE_REFRESH_ENABLED": "false",
    }
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    env["AGENT_LB_BASE_URL"] = base_url

    with (tmp_path / "agent-lb.log").open("w") as log:
        with subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)],
            env=env,
            stdout=log,
            stderr=log,
        ) as server:
            try:
                with httpx.Client(base_url=base_url, timeout=10, trust_env=False) as client:
                    for _ in range(300):
                        if server.poll() is not None:
                            pytest.fail("Fixture service exited before it was ready")
                        try:
                            if client.get("/health/ready").is_success:
                                break
                        except httpx.ConnectError:
                            pass
                        time.sleep(0.1)
                    else:
                        pytest.fail("Fixture service never became ready")

                    with psycopg.connect(autocommit=True) as db:
                        now_naive = now.replace(tzinfo=None)
                        for account, email, provider, status, alias, reason in (
                            ("ok01", "ok01@example.invalid", "anthropic", "active", "who@example.invalid", None),
                            ("full01", "full01@example.invalid", "anthropic", "active", None, None),
                            ("aliased01", "aliased01@example.invalid", "anthropic", "active", "Primary Seat", None),
                            ("blank01", "", "anthropic", "active", "   ", None),
                            ("dup_a1", "shared.name@alpha.invalid", "openai", "active", None, None),
                            ("dup_b1", "shared.name@beta.invalid", "openai", "active", None, None),
                            ("same01", "same.user@gamma.invalid", "openai", "active", None, None),
                            ("same02", "same.user@gamma.invalid", "openai", "active", None, None),
                            (
                                "held01",
                                "held01@example.invalid",
                                "openai",
                                "paused",
                                None,
                                "owner held@example.invalid paused it",
                            ),
                            ("codex01", "codex01@example.invalid", "openai", "active", None, None),
                        ):
                            db.execute(
                                """INSERT INTO accounts
                                   (id, email, alias, provider, plan_type, access_token_encrypted,
                                    refresh_token_encrypted, last_refresh, status, deactivation_reason)
                                   VALUES (%s, %s, %s, %s, 'pro', '', '', %s, %s, %s)""",
                                (account, email, alias, provider, now_naive, status, reason),
                            )
                        _reading(db, "ok01", "anthropic", "primary", 10, now_naive, now - timedelta(days=30))
                        _reading(db, "ok01", "anthropic", "secondary", 40, now_naive, now + timedelta(days=3))
                        _reading(db, "full01", "anthropic", "secondary", 100, now_naive, now + timedelta(days=2))
                        _reading(db, "codex01", "openai", "primary", 5, now_naive, now + timedelta(hours=4))
                        _reading(db, "codex01", "openai", "secondary", 20, now_naive, now + timedelta(days=5))

                    snapshot = client.get("/api/pools/headroom", params={"include": "accounts,neon"})
                    assert snapshot.status_code == 200, snapshot.text
                    for path in ("/api/pools/headroom", "/api/pools/accounts", "/api/pools/neon-pick"):
                        response = client.get(path)
                        assert response.status_code == 200, response.text
                        assert "@" not in response.text, path
                    assert "@" not in snapshot.text

                    body = snapshot.json()
                    assert "neon_pick" in body
                    rows = body["accounts"]
                    for row in rows:
                        assert set(row) == ROW_KEYS
                        for window in row["windows"]:
                            assert set(window) == {"kind", "used_pct", "remaining_pct", "resets_at"}
                            assert window["kind"] in {"5h", "daily", "weekly", "monthly", "credits"}
                            assert window["resets_at"] is None or window["resets_at"] > now.isoformat()[:19]
                    for pool, figures in body["pools"].items():
                        assert figures["usable"] == sum(1 for row in rows if row["pool"] == pool and row["usable"])
                    by_id = {row["id"]: row for row in rows}
                    assert by_id["ok01"]["usable"] is True
                    assert by_id["ok01"]["label"] == "ok01"
                    assert by_id["full01"]["usable"] is False
                    assert by_id["full01"]["label"] == "full01"
                    assert by_id["aliased01"]["label"] == "Primary Seat"
                    assert by_id["blank01"]["label"] == "anthropic lank01"
                    assert by_id["dup_a1"]["label"] == "shared.name (alpha)"
                    assert by_id["dup_b1"]["label"] == "shared.name (beta)"
                    assert by_id["same01"]["label"] == "same.user (same01)"
                    assert by_id["same02"]["label"] == "same.user (same02)"
                    assert by_id["held01"]["hold_reason"] == "owner [email] paused it"
                    assert by_id["codex01"]["label"] == "codex01"
                    assert [plan["account"] for plan in body["neon_pick"]["codex"]["plans"]] == ["codex01"]
                    assert by_id["ok01"]["windows"][0] == {
                        "kind": "5h",
                        "used_pct": 10.0,
                        "remaining_pct": 90.0,
                        "resets_at": None,
                    }
            finally:
                server.terminate()
                server.wait(timeout=15)


def _reading(db, account, provider, window, percent, recorded_at, reset_at):
    db.execute(
        """INSERT INTO usage_history (account_id, provider, "window", used_percent, recorded_at, reset_at, window_minutes)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (
            account,
            provider,
            window,
            percent,
            recorded_at,
            int(reset_at.timestamp()),
            300 if window == "primary" else 10080,
        ),
    )
