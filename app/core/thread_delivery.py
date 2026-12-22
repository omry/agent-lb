from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path


def _local_host() -> str:
    return "studio" if sys.platform == "darwin" else socket.gethostname().split(".")[0]


def _remote_record(host: str, agent: str) -> dict | None:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", host):
        return None
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", agent):
        return None
    result = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host,
         f"cat ~/.agent-rails/agents/{agent}/agent.json"],
        capture_output=True, text=True, timeout=15,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        parsed = json.loads(result.stdout)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _record(target: str) -> dict | None:
    path = Path.home() / ".agent-rails/agents" / ("factory" if target == "factory-office" else target) / "agent.json"
    record = json.loads(path.read_text()) if path.is_file() else None
    if target == "factory-office":
        binding = (record or {}).get("t3") or {}
        host = binding.get("host", "")
        if host and host != _local_host():
            remote = _remote_record(host, "factory")
            if isinstance(remote, dict) and isinstance(remote.get("t3"), dict):
                binding = remote["t3"]
        office = binding.get("office") or {}
        thread = office.get("thread_id") or office.get("threadId")
        if not thread or not office.get("host") or thread == binding.get("thread_id"):
            raise ValueError("factory has no valid office binding")
        return {"t3": office}
    return record


def _binding(record: dict | None) -> dict:
    if not isinstance(record, dict):
        return {}
    t3 = record.get("t3")
    if isinstance(t3, dict) and (t3.get("thread_id") or t3.get("threadId") or t3.get("host")):
        return t3
    successor = record.get("successor")
    if isinstance(successor, dict) and (successor.get("thread_id") or successor.get("threadId") or successor.get("host")):
        return successor
    return {}


def _thread_id(target: str, record: dict | None) -> str:
    if record is not None:
        binding = _binding(record)
        ident = binding.get("thread_id") or binding.get("threadId")
        if not ident:
            raise ValueError(f"{target} has no T3 thread binding")
        return ident
    if target.startswith("w5H:"):
        raise ValueError("Use a T3 thread id or a bound agent handle")
    return target


def thread_id(target: str) -> str:
    return _thread_id(target, _record(target))


def _resolve_local_executable(executable: str) -> str:
    if os.path.sep in executable or (os.path.altsep and os.path.altsep in executable):
        return executable
    found = shutil.which(executable)
    if found:
        return found
    candidate = Path.home() / ".local/bin" / executable
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return executable


def _on_agent_host(record: dict | None, command: list[str]) -> list[str]:
    host = _binding(record).get("host")
    if host and host != _local_host():
        return [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            host,
            f'PATH="$HOME/.local/bin:$PATH" {shlex.join(command)}',
        ]
    if command:
        return [_resolve_local_executable(command[0]), *command[1:]]
    return command


def on_agent_host(target: str, command: list[str]) -> list[str]:
    return _on_agent_host(_record(target), command)


def send(target: str, message: str, timeout: int = 30, *, mode: str = "queue") -> subprocess.CompletedProcess:
    _ = mode
    record = _record(target)
    command = _on_agent_host(record, ["t3", "thread", "send", _thread_id(target, record), message])
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout)
