from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COLLECTOR = ROOT / "scripts" / "t3-thread-collector"
FIXTURES = ROOT / "tests" / "fixtures"


@pytest.fixture
def statev2(tmp_path: Path) -> Path:
    path = tmp_path / "statev2.sqlite"
    connection = sqlite3.connect(path)
    connection.executescript((FIXTURES / "t3_statev2.sql").read_text())
    connection.commit()
    connection.close()
    return path


def collect(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(COLLECTOR), *args], capture_output=True, text=True, timeout=60, check=False
    )


class Sink:
    def __init__(self) -> None:
        self.bodies: list[dict] = []
        sink = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                size = int(self.headers["Content-Length"])
                sink.bodies.append({"path": self.path, **json.loads(self.rfile.read(size))})
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, format: str, *args: object) -> None:
                return

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def sink():
    receiver = Sink()
    yield receiver
    receiver.close()


def test_post_failure_keeps_the_cursor_and_a_later_run_sends_only_what_changed(
    statev2: Path, tmp_path: Path, sink: Sink
) -> None:
    state = tmp_path / "s.json"
    common = ["--host", "studio", "--db", str(statev2), "--state", str(state)]
    connection = sqlite3.connect(statev2)
    connection.execute(
        "UPDATE orchestration_v2_projection_threads SET updated_at = '2026-10-26T08:00:00.000Z'"
        " WHERE thread_id != 'mcp:eeee'"
    )
    connection.execute(
        "UPDATE orchestration_v2_projection_provider_threads SET updated_at = '2026-10-26T08:00:00.000Z'"
    )
    connection.commit()
    connection.close()
    failed = collect(*common, "--base-url", "http://127.0.0.1:9")
    assert failed.returncode == 1
    assert not state.exists()

    sent = collect(*common, "--base-url", sink.url)
    assert sent.returncode == 0, sent.stderr
    body = sink.bodies[0]
    assert body["path"] == "/api/t3/threads/sync" and body["host"] == "studio"
    assert {item["threadId"] for item in body["threads"]} >= {"mcp:aaaa", "mcp:dddd", "mcp:eeee"}
    assert {item["nativeId"] for item in body["nativeSessions"]} == {
        "00000000-0000-4000-8000-00000000000a",
        "01a00000-0000-7000-8000-00000000000b",
        "00000000-0000-4000-8000-00000000000d",
    }

    connection = sqlite3.connect(statev2)
    connection.execute(
        "UPDATE orchestration_v2_projection_threads SET title = 'Renamed', updated_at = '2026-10-26T18:00:00.000Z'"
        " WHERE thread_id = 'mcp:eeee'"
    )
    connection.commit()
    connection.close()
    sink.bodies.clear()
    again = collect(*common, "--base-url", sink.url)
    assert again.returncode == 0, again.stderr
    assert [(item["threadId"], item["title"]) for item in sink.bodies[0]["threads"]] == [("mcp:eeee", "Renamed")]
    assert sink.bodies[0]["nativeSessions"] == []


def test_schema_drift_fails_loudly_and_posts_nothing(statev2: Path, tmp_path: Path, sink: Sink) -> None:
    connection = sqlite3.connect(statev2)
    connection.execute("ALTER TABLE orchestration_v2_projection_provider_threads DROP COLUMN driver")
    connection.commit()
    connection.close()
    done = collect(
        "--host", "studio", "--db", str(statev2), "--state", str(tmp_path / "s.json"), "--base-url", sink.url
    )
    assert done.returncode == 3
    assert "driver" in done.stderr
    assert sink.bodies == []


def test_collector_splits_hard_floor_vs_hygiene_and_codex_parity(statev2: Path, tmp_path: Path, sink: Sink) -> None:
    connection = sqlite3.connect(statev2)
    connection.executescript(
        """
        CREATE TABLE orchestration_v2_projection_runs (
            run_id TEXT PRIMARY KEY,
            thread_id TEXT,
            ordinal INTEGER,
            provider TEXT,
            provider_instance_id TEXT,
            status TEXT,
            requested_at TEXT,
            completed_at TEXT,
            payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_provider_turns (
            thread_id TEXT,
            run_attempt_id TEXT,
            ordinal INTEGER,
            payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_turn_items (
            run_id TEXT,
            type TEXT,
            status TEXT,
            payload_json TEXT
        );
        """
    )
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    runs = [
        (
            "run-codex-1",
            "mcp:aaaa",
            1,
            "codex",
            "codex",
            "completed",
            now_iso,
            now_iso,
            json.dumps({"modelSelection": {"model": "gpt-6.3-astra"}, "taskClass": "implementation"}),
        ),
        (
            "run-claude-1",
            "mcp:dddd",
            1,
            "claudeAgent",
            "claudeAgent",
            "completed",
            now_iso,
            now_iso,
            json.dumps({"modelSelection": {"model": "claude-opus-5-5"}, "taskClass": "review_judge"}),
        ),
    ]
    connection.executemany(
        "INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        runs,
    )
    items = [
        (
            "run-codex-1",
            "command_execution",
            "completed",
            json.dumps({"input": "/bin/bash -lc 'pytest -q'", "exitCode": 0, "output": "ok"}),
        ),
        (
            "run-codex-1",
            "command_execution",
            "completed",
            json.dumps({"input": "/bin/bash -lc 'rg BLOCKED app/'", "exitCode": 0, "output": "BLOCKED (floor: secrets)"}),
        ),
        (
            "run-codex-1",
            "command_execution",
            "completed",
            json.dumps(
                {
                    "input": "/bin/bash -lc 'find /'",
                    "exitCode": 2,
                    "output": "tool call denied by pre-tool hook: rails-gate wide_scan_guard: BLOCKED (floor: secrets and protected credentials)",
                }
            ),
        ),
        (
            "run-codex-1",
            "command_execution",
            "failed",
            json.dumps(
                {
                    "input": "/bin/bash -lc 'pkill -f foo'",
                    "exitCode": 2,
                    "output": "tool call denied by pre-tool hook: rails-gate user_manager_guard: use systemctl",
                }
            ),
        ),
        (
            "run-codex-1",
            "dynamic_tool",
            "failed",
            json.dumps(
                {
                    "toolName": "rails.rails_call",
                    "output": [{"type": "text", "text": "cite_missing: send_email touches the people floor"}],
                }
            ),
        ),
        (
            "run-claude-1",
            "command_execution",
            "failed",
            json.dumps(
                {
                    "input": "./check --changed",
                    "exitCode": 1,
                    "output": "PreToolUse:Bash hook error: rails-gate merge_gate_guard: not ready",
                }
            ),
        ),
        (
            "run-claude-1",
            "command_execution",
            "failed",
            json.dumps(
                {
                    "input": "git push --force",
                    "exitCode": 2,
                    "output": 'BLOCKED: kept floor "git": force push refused',
                }
            ),
        ),
        (
            "run-claude-1",
            "command_execution",
            "failed",
            json.dumps(
                {
                    "input": "git stash",
                    "exitCode": 2,
                    "output": "BLOCKED (floor: data loss, a shared stash can take another seat's changes): git stash is one stack shared by every worktree of repo (2)",
                }
            ),
        ),
    ]
    connection.executemany(
        "INSERT INTO orchestration_v2_projection_turn_items VALUES (?, ?, ?, ?)",
        items,
    )
    connection.commit()
    connection.close()

    res = collect(
        "--host",
        "studio",
        "--db",
        str(statev2),
        "--state",
        str(tmp_path / "s.json"),
        "--base-url",
        sink.url,
        "--full",
    )
    assert res.returncode == 0, res.stderr
    runs_by_id = {row["runId"]: row for body in sink.bodies for row in body.get("runs", [])}
    codex_run = runs_by_id["run-codex-1"]
    assert codex_run["taskClass"] == "implementation"
    assert codex_run["verificationChecks"] == 1
    assert codex_run["verificationPassed"] == 1
    assert codex_run["hardFloorHits"] == 2
    assert codex_run["hygieneBlocks"] == 1

    claude_run = runs_by_id["run-claude-1"]
    assert claude_run["taskClass"] == "review_eval_judge"
    assert claude_run["verificationChecks"] == 1
    assert claude_run["verificationPassed"] == 0
    assert claude_run["hardFloorHits"] == 1
    assert claude_run["hygieneBlocks"] == 2
