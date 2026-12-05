#!/usr/bin/env python3


from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from local_ci_receipts import (
    IMAGE_TARGETS,
    PG_TARGETS,
    SCHEMA_VERSION,
    baseline_targets,
    compute_passed,
    latest_receipt,
    sha256,
    successful,
    valid_sha,
    validate_receipt,
    write_receipt,
)

REQUIRED_TOOLS_COMMON = (
    "git",
    "uv",
    "bun",
    "docker",
    "make",
)
MACOS_ONLY_TOOLS = (
    "swift",
    "codesign",
    "plutil",
)
OPTIONAL_TOOLS = ("trivy",)


def now() -> str:
    return datetime.now(UTC).isoformat()


def command(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
    timeout: int = 300,
) -> str:
    result = subprocess.run(
        args,
        cwd=cwd,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )
    if check and result.returncode:
        raise RuntimeError(f"{' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def repo_root() -> Path:
    return Path(command(["git", "rev-parse", "--show-toplevel"]))


def resolve_ref(root: Path, ref: str) -> str:
    if ref == "main":
        command(["git", "fetch", "origin", "main"], cwd=root)
        ref = "origin/main"
    elif ref.isdigit():
        ref = command(["gh", "pr", "view", ref, "--json", "headRefOid", "-q", ".headRefOid"], cwd=root)
        command(["git", "fetch", "origin", ref], cwd=root)
    exact_sha = command(["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=root)
    if not valid_sha(exact_sha):
        raise RuntimeError("resolved ref is not an exact 40-character commit SHA")
    return exact_sha


def pr_event(root: Path, number: str, event_path: Path) -> None:
    repository = command(["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"], cwd=root)
    payload = json.loads(command(["gh", "api", f"repos/{repository}/pulls/{number}"], cwd=root))
    event_path.write_text(json.dumps({"pull_request": payload}, indent=2) + "\n", encoding="utf-8")


def ci_targets(worktree: Path, env: dict[str, str] | None = None) -> list[str]:
    output = command(["make", "-s", "ci-targets"], cwd=worktree, env=env)
    targets = [line.strip() for line in output.splitlines() if line.strip()]
    if not targets or len(targets) != len(set(targets)) or set(targets) != baseline_targets():
        raise RuntimeError("make ci-targets must emit the exact, nonempty, duplicate-free gate target list")
    return targets


def clean(worktree: Path) -> bool:
    return not command(["git", "status", "--porcelain"], cwd=worktree)


def worktree_at(worktree: Path, sha: str) -> bool:
    return command(["git", "rev-parse", "HEAD"], cwd=worktree) == sha


def scrubbed_env(run_dir: Path, run_id: str) -> dict[str, str]:
    rejected = {
        "DATABASE_URL",
        "POSTGRES_TEST_DATABASE_URL",
        "PYTHON",
        "PYTEST_ARGS",
        "PYTHONPATH",
        "PYTHONHOME",
        "UV_PROJECT_ENVIRONMENT",
        "VIRTUAL_ENV",
        "MAKEFLAGS",
        "MAKEFILES",
        "MAKEOVERRIDES",
        "CI_IMAGE",
        "KUBECONFIG",
    }
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("AGENT_LB_", "PYTEST_", "CI_")) and key not in rejected
    }
    tool_dir = Path.home() / "agent-lb-ci" / "tools"
    if tool_dir.is_dir():
        env["PATH"] = f"{tool_dir}{os.pathsep}{env.get('PATH', '')}"
    env.update(
        {
            "AGENT_LB_DATA_DIR": str(run_dir / "data"),
            "AGENT_LB_TEST_DATABASE_URL": f"sqlite+aiosqlite:///{run_dir / 'test.db'}",
            "CI_IMAGE": f"ghcr.io/rails-so/agent-lb-ci:{run_id}",
            "KUBECONFIG": str(run_dir / "kubeconfig"),
        }
    )
    return env


def run_logged(args: list[str], cwd: Path, env: dict[str, str], log: Path, timeout: int = 1800) -> dict[str, Any]:
    started = time.monotonic()
    timed_out = False
    exit_code = 127
    error: str | None = None
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("w", encoding="utf-8") as output:
        try:
            process = subprocess.Popen(
                args,
                cwd=cwd,
                env=env,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            error = f"{type(exc).__name__}: {exc}"
            output.write(error + "\n")
        else:
            try:
                exit_code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    exit_code = process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    exit_code = process.wait()
            except BaseException:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                raise
    entry: dict[str, Any] = {
        "command": args,
        "exit_code": exit_code,
        "status": "passed" if exit_code == 0 and not timed_out else "failed",
        "timed_out": timed_out,
        "duration_seconds": round(time.monotonic() - started, 3),
        "log_path": str(log),
        "log_sha256": sha256(log),
    }
    if error:
        entry["error"] = error
    return entry


def blocked_leg(target: str, log: Path, reason: str) -> dict[str, Any]:
    log.write_text(reason + "\n", encoding="utf-8")
    return {
        "target": target,
        "command": ["make", target],
        "exit_code": 125,
        "status": "failed",
        "timed_out": False,
        "duration_seconds": 0.0,
        "log_path": str(log),
        "log_sha256": sha256(log),
        "not_run_reason": reason,
    }


def record_command(
    receipt: dict[str, Any],
    receipt_path: Path,
    section: str,
    label: str,
    args: list[str],
    cwd: Path,
    env: dict[str, str],
    log: Path,
    timeout: int,
) -> dict[str, Any]:
    print(f"[{section}] START {label}: {' '.join(args)}", flush=True)
    entry = run_logged(args, cwd, env, log, timeout)
    entry["label"] = label
    receipt[section].append(entry)
    write_receipt(receipt_path, receipt)
    outcome = f"exit={entry['exit_code']} timeout={entry['timed_out']} duration={entry['duration_seconds']}s"
    print(f"[{section}] {entry['status'].upper()} {label} {outcome}", flush=True)
    return entry


def run(ref: str) -> int:
    root = repo_root()
    exact_sha = resolve_ref(root, ref)
    run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
    home = Path(os.environ.get("AGENT_LB_CI_HOME", str(Path.home() / "agent-lb-ci"))).expanduser()
    run_dir = home / "runs" / exact_sha / run_id
    receipt_path = home / "receipts" / exact_sha / run_id / "receipt.json"
    worktree, logs = run_dir / "worktree", run_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    env = scrubbed_env(run_dir, run_id)
    (run_dir / "data").mkdir()
    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "exact_sha": exact_sha,
        "run_id": run_id,
        "runner": {
            "hostname": socket.gethostname(),
            "user": os.environ.get("USER", "unknown"),
            "system": platform.system(),
        },
        "started_at": now(),
        "required_targets": [],
        "bootstrap": None,
        "legs": [],
        "postgres_setup": [],
        "cleanup": [],
        "worktree_clean_before": False,
        "worktree_clean_after": False,
        "passed": False,
    }
    targets: list[str] = []
    pg_name = f"agent-lb-local-ci-pg-{run_id}"
    pg_url: str | None = None
    previous_sigterm = signal.getsignal(signal.SIGTERM)

    def interrupt_on_sigterm(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt("received SIGTERM")

    signal.signal(signal.SIGTERM, interrupt_on_sigterm)
    write_receipt(receipt_path, receipt)
    print(f"[receipt] {receipt_path}", flush=True)
    try:
        command(["git", "worktree", "add", "--detach", str(worktree), exact_sha], cwd=root)
        receipt["worktree_clean_before"] = clean(worktree) and worktree_at(worktree, exact_sha)
        targets = ci_targets(worktree, env)
        receipt["required_targets"] = targets
        env["CI_BASE_REF"] = "origin/main"
        if ref.isdigit():
            event_path = run_dir / "pr-event.json"
            pr_event(root, ref, event_path)
            event = json.loads(event_path.read_text(encoding="utf-8"))["pull_request"]
            env["CI_EVENT_PATH"] = str(event_path)
            env["CI_HEAD_REF"] = str(event.get("head", {}).get("ref", ""))
        write_receipt(receipt_path, receipt)
        print("[bootstrap] START uv sync --dev --frozen", flush=True)
        receipt["bootstrap"] = run_logged(
            ["uv", "sync", "--dev", "--frozen"], worktree, env, logs / "bootstrap.log"
        )
        write_receipt(receipt_path, receipt)
        print(
            f"[bootstrap] {receipt['bootstrap']['status'].upper()} exit={receipt['bootstrap']['exit_code']}", flush=True
        )

        pg_ready = migration_ready = False
        if PG_TARGETS & set(targets):
            pg_run = record_command(
                receipt,
                receipt_path,
                "postgres_setup",
                "postgres-run",
                [
                    "docker",
                    "run",
                    "-d",
                    "--rm",
                    "--name",
                    pg_name,
                    "-e",
                    "POSTGRES_USER=agent_lb",
                    "-e",
                    "POSTGRES_PASSWORD=agent_lb",
                    "-e",
                    "POSTGRES_DB=agent_lb",
                    "-p",
                    "127.0.0.1::5432",
                    "postgres:16",
                ],
                worktree,
                env,
                logs / "postgres-run.log",
                120,
            )
            pg_port = record_command(
                receipt,
                receipt_path,
                "postgres_setup",
                "postgres-port",
                ["docker", "port", pg_name, "5432/tcp"],
                worktree,
                env,
                logs / "postgres-port.log",
                30,
            )
            pg_ready_entry = record_command(
                receipt,
                receipt_path,
                "postgres_setup",
                "postgres-ready",
                ["docker", "exec", pg_name, "sh", "-c", "until pg_isready -h 127.0.0.1 -U agent_lb; do sleep 1; done"],
                worktree,
                env,
                logs / "postgres-ready.log",
                45,
            )
            if successful(pg_run) and successful(pg_port) and successful(pg_ready_entry):
                port = Path(pg_port["log_path"]).read_text(encoding="utf-8").strip().rsplit(":", 1)[-1]
                if port.isdigit():
                    pg_url = f"postgresql+asyncpg://agent_lb:agent_lb@127.0.0.1:{port}/agent_lb"
                    pg_ready = True
                else:
                    pg_port.update(status="failed", error="docker port output did not contain a numeric port")
                    write_receipt(receipt_path, receipt)
            createdb = record_command(
                receipt,
                receipt_path,
                "postgres_setup",
                "postgres-migration-createdb",
                ["docker", "exec", pg_name, "createdb", "-U", "agent_lb", "agent_lb_migration"],
                worktree,
                env,
                logs / "postgres-migration-createdb.log",
                60,
            )
            migration_ready = pg_ready and successful(createdb)

        for index, target in enumerate(targets):
            log, leg_env, blocked = logs / f"{index:02d}-{target}.log", env.copy(), None
            if target in PG_TARGETS:
                if not pg_ready or pg_url is None:
                    blocked = "disposable PostgreSQL setup failed"
                else:
                    leg_env.update(POSTGRES_TEST_DATABASE_URL=pg_url, AGENT_LB_TEST_DATABASE_URL=pg_url)
            if target == "migration-check-postgres":
                if not migration_ready or pg_url is None:
                    blocked = "disposable PostgreSQL migration database setup failed"
                else:
                    migration_url = pg_url.rsplit("/", 1)[0] + "/agent_lb_migration"
                    leg_env.update(POSTGRES_TEST_DATABASE_URL=migration_url, AGENT_LB_TEST_DATABASE_URL=migration_url)
            print(f"[leg {index + 1}/{len(targets)}] START {target}", flush=True)
            entry = (
                blocked_leg(target, log, blocked) if blocked else run_logged(["make", target], worktree, leg_env, log)
            )
            entry["target"] = target
            receipt["legs"].append(entry)
            write_receipt(receipt_path, receipt)
            outcome = f"exit={entry['exit_code']} timeout={entry['timed_out']} duration={entry['duration_seconds']}s"
            print(f"[leg {index + 1}/{len(targets)}] {entry['status'].upper()} {target} {outcome}", flush=True)
        receipt["worktree_clean_after"] = clean(worktree) and worktree_at(worktree, exact_sha)
    except BaseException as exc:
        receipt["error"] = f"{type(exc).__name__}: {exc}"
        print(f"[runner] FAILED {receipt['error']}", file=sys.stderr, flush=True)
    finally:
        if PG_TARGETS & set(targets):
            record_command(
                receipt,
                receipt_path,
                "cleanup",
                "postgres",
                ["docker", "rm", "-f", pg_name],
                root,
                env,
                logs / "cleanup-postgres.log",
                60,
            )
        if IMAGE_TARGETS & set(targets):
            record_command(
                receipt,
                receipt_path,
                "cleanup",
                "image",
                ["docker", "image", "rm", "-f", env["CI_IMAGE"]],
                root,
                env,
                logs / "cleanup-image.log",
                120,
            )
        if worktree.exists():
            record_command(
                receipt,
                receipt_path,
                "cleanup",
                "worktree",
                ["git", "worktree", "remove", "--force", str(worktree)],
                root,
                env,
                logs / "cleanup-worktree.log",
                60,
            )
        else:
            receipt["cleanup"].append(blocked_cleanup(worktree, logs / "cleanup-worktree.log"))
        receipt["passed"] = compute_passed(receipt, targets)
        receipt["ended_at"] = now()
        write_receipt(receipt_path, receipt)
        signal.signal(signal.SIGTERM, previous_sigterm)
    print(receipt_path, flush=True)
    return 0 if receipt["passed"] else 1


def blocked_cleanup(worktree: Path, log: Path) -> dict[str, Any]:
    log.write_text("worktree was not created\n", encoding="utf-8")
    return {
        "label": "worktree",
        "command": ["git", "worktree", "remove", "--force", str(worktree)],
        "exit_code": 125,
        "status": "failed",
        "timed_out": False,
        "duration_seconds": 0.0,
        "log_path": str(log),
        "log_sha256": sha256(log),
        "not_run_reason": "worktree was not created",
    }


def status(sha: str) -> int:
    if not valid_sha(sha):
        print("SHA must be exactly 40 lowercase hexadecimal characters", file=sys.stderr)
        return 2
    home = Path(os.environ.get("AGENT_LB_CI_HOME", str(Path.home() / "agent-lb-ci"))).expanduser()
    receipt = latest_receipt(home, sha)
    if not receipt:
        print("no local receipt", file=sys.stderr)
        return 1
    ok, message = validate_receipt(receipt, sha)
    print(f"{receipt}: {message}")
    return 0 if ok else 1


def doctor() -> int:
    env = scrubbed_env(Path("/tmp/agent-lb-ci-doctor"), "doctor")
    is_macos = platform.system() == "Darwin"
    required_tools = REQUIRED_TOOLS_COMMON + (MACOS_ONLY_TOOLS if is_macos else ())
    missing = [tool for tool in required_tools if shutil.which(tool, path=env.get("PATH")) is None]
    try:
        docker_ok = (
            subprocess.run(
                ["docker", "info"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30
            ).returncode
            == 0
            if "docker" not in missing
            else False
        )
    except (OSError, subprocess.TimeoutExpired):
        docker_ok = False
    for tool in required_tools:
        print(f"{tool}: {'ok' if tool not in missing else 'missing'}")
    if not is_macos:
        for tool in MACOS_ONLY_TOOLS:
            print(f"{tool}: skipped (macOS-only)")
    for tool in OPTIONAL_TOOLS:
        present = shutil.which(tool, path=env.get("PATH")) is not None
        print(f"{tool}: {'ok' if present else 'missing (optional; docker scan skipped)'}")
    print(f"docker-daemon: {'ok' if docker_ok else 'unavailable'}")
    return 0 if not missing and docker_ok else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("doctor")
    run_parser = sub.add_parser("run")
    run_parser.add_argument("ref", nargs="?", default="HEAD")
    for action in ("status", "show"):
        child = sub.add_parser(action)
        child.add_argument("sha")
    args = parser.parse_args()
    if args.action == "doctor":
        return doctor()
    if args.action == "run":
        return run(args.ref)
    if not valid_sha(args.sha):
        print("SHA must be exactly 40 lowercase hexadecimal characters", file=sys.stderr)
        return 2
    home = Path(os.environ.get("AGENT_LB_CI_HOME", str(Path.home() / "agent-lb-ci"))).expanduser()
    receipt = latest_receipt(home, args.sha)
    if args.action == "show":
        if not receipt:
            return 1
        print(receipt.read_text(encoding="utf-8"), end="")
        return 0
    return status(args.sha)


if __name__ == "__main__":
    raise SystemExit(main())
