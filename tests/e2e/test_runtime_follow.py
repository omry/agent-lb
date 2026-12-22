from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from scripts import runtime_plan, systemd_handoff
from scripts.runtime_tree import Paths

FOLLOW = Path(__file__).resolve().parents[2] / "scripts/runtime_follow.py"


def test_verified_burst_has_fixed_ceiling_and_no_restart_gap() -> None:
    stamp = "2026-01-01T00:00:00Z"
    start = runtime_plan.epoch(stamp)
    state = {"restart_pending_since": stamp, "restarted_at": stamp}
    runtime_plan.record_candidate(state, "one", start)
    assert runtime_plan.restart_due(state, start) == (True, start, "isolated")
    runtime_plan.record_candidate(state, "two", start + 1)
    runtime_plan.record_candidate(state, "two", start + 4)
    assert runtime_plan.restart_due(state, start + 5) == (False, start + 6, "burst")
    assert runtime_plan.restart_due(state, start + 6) == (True, start + 6, "burst")
    runtime_plan.record_candidate(state, "three", start + 5)
    runtime_plan.record_candidate(state, "four", start + 9)
    assert runtime_plan.restart_due(state, start + 9) == (False, start + 10, "ceiling")
    assert runtime_plan.restart_due(state, start + 10) == (True, start + 10, "ceiling")


def test_runtime_follow_admission_and_rollback(tmp_path: Path) -> None:
    src = tmp_path / "source"
    src.mkdir()
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    bins = tmp_path / "bin"
    bins.mkdir()
    root = tmp_path / "follow"
    receipt = tmp_path / "checked"
    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ["HOME"],
        "AGENT_LB_REPO_MIRROR": str(tmp_path / "no-mirror"),
        "AGENT_LB_FOLLOW_ROOT": str(root),
        "AGENT_LB_RUNTIME_DIR": str(runtime),
        "AGENT_LB_SYNC_SRC": str(src),
        "AGENT_LB_BIN_DIR": str(bins),
        "AGENT_LB_FOLLOW_CHECKED_REV": str(receipt),
    }

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], env=env, cwd=src, text=True, timeout=10).strip()

    def commit(file: str, text: str) -> str:
        (src / file).write_text(text)
        git("add", ".")
        git("commit", "-qm", text)
        return git("rev-parse", "HEAD")

    def follow(*args: str, rc: int = 0) -> str:
        result = subprocess.run(
            [sys.executable, str(FOLLOW), *args], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=15
        )
        assert result.returncode == rc, (result.stderr, state())
        return result.stdout

    state_file = root / "follow-state.json"

    def state() -> dict:
        return json.loads(state_file.read_text())

    git("init", "-q", "--initial-branch=main")
    git("config", "user.name", "Follower Test")
    git("config", "user.email", "follower@example.invalid")
    git("remote", "add", "origin", str(src))
    for directory in (src, runtime):
        (directory / "pyproject.toml").touch()
        (directory / "app").mkdir()
        (directory / "app/service.py").write_text("initial")
    (runtime / ".venv/bin").mkdir(parents=True)
    (runtime / ".venv/bin/agent-lb").touch()
    restart = bins / "lb-restart"
    restart.write_text('#!/bin/sh\ntest -d "$4/runtime" && test ! -f fail\n')
    restart.chmod(0o755)
    docs = commit("README.md", "live")
    follow("tick")
    assert not (runtime / "README.md").exists()
    assert "awaiting successful main checks" in follow("status")
    receipt.write_text(docs)
    follow("tick")
    assert (runtime / "README.md").read_text() == "live"
    assert "restarted_at" not in state()
    env["AGENT_LB_FOLLOW_SCAN_S"] = "600"
    follow("tick")
    assert set(state()["stage_ms"]) == {"fetch", "tick"}
    code = "app/service.py"
    first = commit(code, "first")
    follow("tick", "--force")
    assert (runtime / code).read_text() == "initial"
    receipt.write_text(first)
    git("remote", "set-url", "origin", str(tmp_path / "absent"))
    follow("tick", rc=1)
    assert (runtime / code).read_text() == "initial"
    assert "fetch failed" in follow("status")
    git("remote", "set-url", "origin", str(src))
    follow("tick")
    assert state()["deployed"] == first
    env.pop("AGENT_LB_FOLLOW_SCAN_S")
    assert (runtime / code).read_text() == "first"
    assert {"fetch", "checks", "stage", "plan", "backup", "install", "restart_and_health", "tick"} <= set(
        state()["last_attempt_ms"]
    )
    second = commit(code, "second")
    receipt.write_text(second)
    recent = state()
    recent["restart_candidate_at"] = time.time()
    state_file.write_text(json.dumps(recent))
    follow("tick")
    assert state()["restart_wait_reason"] == "burst"
    assert (runtime / code).read_text() == "first"
    latest = commit(code, "latest")
    receipt.write_text(latest)
    pending = state()
    pending["restart_pending_since"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 11))
    state_file.write_text(json.dumps(pending))
    with (root / "lb-restart.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        follow("tick")
        assert state()["restart_wait_reason"] == "lock"
        assert "held (lock)" in follow("status")
        assert (runtime / code).read_text() == "first"
    (tmp_path / "fail").touch()
    follow("tick", rc=1)
    assert (runtime / code).read_text() == "first"
    assert "restore" in state()["last_attempt_ms"]
    assert state()["deployed"] == first
    (tmp_path / "fail").unlink()
    follow("tick")
    assert state()["attempts"][latest]["count"] == 1
    assert (runtime / code).read_text() == "first"
    follow("tick", "--force")
    assert state()["deployed"] == latest
    assert (runtime / code).read_text() == "latest"
    assert "restart_pending_since" not in state()
    (runtime / code).write_text("hand")
    follow("tick")
    assert (runtime / code).read_text() == "hand"


def test_active_standby_holds_primary_only_while_draining(tmp_path: Path) -> None:
    paths = Paths(tmp_path, tmp_path / "follow", tmp_path, tmp_path, "uv", "bun")
    front = tmp_path / "state/front.json"
    front.parent.mkdir()
    front.write_text(json.dumps({"open_by_port": {"2459": 1}}))
    assert systemd_handoff.standby_busy(["agent-lb.service"], paths)
    assert not systemd_handoff.standby_busy(["agent-lb-edge"], paths)
    front.write_text(json.dumps({"preferred": 2459}))
    assert systemd_handoff.standby_busy(["agent-lb"], paths)
    front.write_text(json.dumps({"preferred": 2477, "open_by_port": {"2459": 0, "2477": 1}}))
    assert not systemd_handoff.standby_busy(["agent-lb"], paths)
