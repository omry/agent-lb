#!/usr/bin/env bash
set -euo pipefail

OS_NAME="$(uname -s)"
LABEL="${AGENT_LB_SERVICE_LABEL:-agent-lb}"
PORT="${AGENT_LB_PORT:-2455}"
HOST="${AGENT_LB_HOST:-127.0.0.1}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_DIR="$(realpath "$REPO_DIR")"
BIN="$REPO_DIR/.venv/bin/agent-lb"
LOG_DIR="${AGENT_LB_DATA_DIR:-$HOME/.agent-lb}"
WORK_DIR="${AGENT_LB_RUNTIME_DIR:-$REPO_DIR}"
PYTHON_BIN="${PYTHON_BIN:-$REPO_DIR/.venv/bin/python}"
READY_TIMEOUT_SECONDS="${AGENT_LB_INSTALL_READY_TIMEOUT_SECONDS:-120}"
PORT_FREE_TIMEOUT_SECONDS="${AGENT_LB_INSTALL_PORT_FREE_TIMEOUT_SECONDS:-30}"

if [[ ! "$READY_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]]; then
  echo "error: AGENT_LB_INSTALL_READY_TIMEOUT_SECONDS must be a positive integer" >&2
  exit 2
fi

if [[ ! "$PORT_FREE_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]]; then
  echo "error: AGENT_LB_INSTALL_PORT_FREE_TIMEOUT_SECONDS must be a positive integer" >&2
  exit 2
fi

if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3 || command -v python || true)"
fi

now_ms() {
  if [[ -n "$PYTHON_BIN" ]]; then
    "$PYTHON_BIN" -c 'import time; print(int(time.time() * 1000))'
  else
    printf '%s000\n' "$(date +%s)"
  fi
}

wait_for_ready() {
  local started_ms="$1"
  local startup_elapsed_ms=-1
  local deadline=$(($(date +%s) + READY_TIMEOUT_SECONDS))
  while (($(date +%s) < deadline)); do
    if ((startup_elapsed_ms < 0)) && curl -fsS "http://127.0.0.1:$PORT/health/startup" >/dev/null 2>&1; then
      startup_elapsed_ms=$(($(now_ms) - started_ms))
    fi
    if health="$(curl -fsS "http://127.0.0.1:$PORT/health/ready" 2>/dev/null)"; then
      local ready_elapsed_ms=$(($(now_ms) - started_ms))
      echo "agent-lb is ready: $health"
      echo "startup_timing_ms startup=$startup_elapsed_ms ready=$ready_elapsed_ms"
      return 0
    fi
    sleep 0.1
  done
  echo "error: agent-lb did not become ready within ${READY_TIMEOUT_SECONDS}s" >&2
  return 1
}

gen_systemd_unit() {
  cat <<UNIT
[Unit]
Description=agent-lb local load balancer and proxy
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$WORK_DIR
Environment=AGENT_LB_METRICS_ENABLED=true
Environment=AGENT_LB_METRICS_HOST=127.0.0.1
Environment=AGENT_LB_METRICS_PORT=9090
ExecStart=$BIN --host $HOST --port $PORT
Restart=always
RestartSec=3
LimitNOFILE=8192

[Install]
WantedBy=default.target
UNIT
}

install_linux() {
  local unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  local unit_file="${AGENT_LB_SYSTEMD_UNIT:-$unit_dir/$LABEL.service}"
  case "${1:-}" in
    --print)
      gen_systemd_unit
      exit 0
      ;;
    --uninstall)
      systemctl --user disable --now "$LABEL.service" 2>/dev/null || true
      rm -f "$unit_file"
      systemctl --user daemon-reload 2>/dev/null || true
      echo "Uninstalled systemd user service $LABEL.service"
      exit 0
      ;;
    "")
      ;;
    *)
      echo "usage: $0 [--print | --uninstall]" >&2
      exit 2
      ;;
  esac

  if [[ ! -x "$BIN" ]]; then
    echo "error: $BIN not found — run \`uv sync\` first" >&2
    exit 1
  fi

  mkdir -p "$unit_dir" "$LOG_DIR"
  local tmp_unit
  tmp_unit="$(mktemp "$unit_file.XXXXXX")"
  gen_systemd_unit >"$tmp_unit"
  mv "$tmp_unit" "$unit_file"

  systemctl --user daemon-reload
  local started_ms
  started_ms="$(now_ms)"
  systemctl --user enable --now "$LABEL.service"
  systemctl --user restart "$LABEL.service"
  wait_for_ready "$started_ms"
}

gen_plist() {
  if [[ -z "$PYTHON_BIN" ]]; then
    echo "error: python3 is required to generate the LaunchAgent plist" >&2
    exit 1
  fi

  INSTALL_AGENT_LB_LABEL="$LABEL" \
    INSTALL_AGENT_LB_BIN="$BIN" \
    INSTALL_AGENT_LB_REPO_DIR="$REPO_DIR" \
    INSTALL_AGENT_LB_WORK_DIR="$WORK_DIR" \
    INSTALL_AGENT_LB_PLIST="$PLIST" \
    INSTALL_AGENT_LB_LOG_DIR="$LOG_DIR" \
    "$PYTHON_BIN" <<'PY'
from __future__ import annotations

import os
import plistlib
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, os.environ["INSTALL_AGENT_LB_REPO_DIR"])
from app.core.shutdown_budget import minimum_exit_timeout


def _str_dict(value: Any, *, key: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TypeError(f"{key} must be a dictionary")
    return {str(k): str(v) for k, v in value.items()}


def _program_args(value: Any, *, bin_path: str) -> list[str]:
    if not isinstance(value, list) or not value:
        return [bin_path]
    if Path(value[0]).name != "agent-lb":
        return [str(arg) for arg in value]
    return [bin_path, *(str(arg) for arg in value[1:])]


label = os.environ["INSTALL_AGENT_LB_LABEL"]
bin_path = os.environ["INSTALL_AGENT_LB_BIN"]
plist_path = Path(os.environ["INSTALL_AGENT_LB_PLIST"])
log_dir = os.environ["INSTALL_AGENT_LB_LOG_DIR"]

existing: dict[str, Any] = {}
if plist_path.exists():
    try:
        loaded = plistlib.loads(plist_path.read_bytes())
    except Exception as exc:  # pragma: no cover
        print(f"error: unable to read existing LaunchAgent plist {plist_path}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if not isinstance(loaded, dict):
        print(f"error: existing LaunchAgent plist {plist_path} is not a dictionary", file=sys.stderr)
        raise SystemExit(1)
    existing = loaded

try:
    env = _str_dict(existing.get("EnvironmentVariables"), key="EnvironmentVariables")
except TypeError as exc:
    print(f"error: invalid existing LaunchAgent plist {plist_path}: {exc}", file=sys.stderr)
    raise SystemExit(1) from exc

env.setdefault("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
env.setdefault("AGENT_LB_METRICS_ENABLED", "true")
env.setdefault("AGENT_LB_METRICS_HOST", "127.0.0.1")
env.setdefault("AGENT_LB_METRICS_PORT", "9090")

plist: dict[str, Any] = {
    "Label": label,
    "ProgramArguments": _program_args(existing.get("ProgramArguments"), bin_path=bin_path),
    "WorkingDirectory": os.environ["INSTALL_AGENT_LB_WORK_DIR"],
    "RunAtLoad": True,
    "KeepAlive": True,
    "ProcessType": "Interactive",
    "Nice": existing.get("Nice") if type(existing.get("Nice")) is int else -10,
    "ExitTimeOut": max(int(existing.get("ExitTimeOut", 0)), minimum_exit_timeout(env)),
    "StandardOutPath": f"{log_dir}/agent-lb.out.log",
    "StandardErrorPath": f"{log_dir}/agent-lb.err.log",
    "EnvironmentVariables": env,
}

DEFAULT_FILE_LIMITS = {"SoftResourceLimits": 4096, "HardResourceLimits": 8192}
for key, default_files in DEFAULT_FILE_LIMITS.items():
    limits = existing.get(key)
    limits = dict(limits) if isinstance(limits, dict) else {}
    limits.setdefault("NumberOfFiles", default_files)
    plist[key] = limits

plistlib.dump(plist, sys.stdout.buffer, sort_keys=True)
PY
}

label_loaded() {
  launchctl print "gui/$UID/$LABEL" >/dev/null 2>&1
}

localhost_port_busy() {
  local listeners
  listeners="$(lsof -nP -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true)"
  [[ -n "$listeners" ]] && grep -Eq "(127\.0\.0\.1|localhost|0\.0\.0\.0|\*):$PORT([[:space:]]|$)" <<<"$listeners"
}

write_plist() {
  local tmp_plist
  tmp_plist="$(mktemp "$PLIST.XXXXXX")"
  gen_plist >"$tmp_plist"
  mv "$tmp_plist" "$PLIST"
}

install_macos() {
  PLIST="${AGENT_LB_INSTALL_PLIST:-$HOME/Library/LaunchAgents/$LABEL.plist}"
  case "${1:-}" in
    --print)
      gen_plist
      exit 0
      ;;
    --uninstall)
      launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true
      rm -f "$PLIST"
      echo "Uninstalled $LABEL"
      exit 0
      ;;
    "")
      ;;
    *)
      echo "usage: $0 [--print | --uninstall]" >&2
      exit 2
      ;;
  esac

  if [[ ! -x "$BIN" ]]; then
    echo "error: $BIN not found — run \`uv sync\` first" >&2
    exit 1
  fi

  if localhost_port_busy && ! label_loaded; then
    echo "error: localhost port $PORT is in use by another process — is agent-lb already running under a different service name?" >&2
    exit 1
  fi

  mkdir -p "$LOG_DIR"
  mkdir -p "$(dirname "$PLIST")"

  if label_loaded; then
    echo "Booting out existing $LABEL..."
    launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true
    local port_free_deadline=$(($(date +%s) + PORT_FREE_TIMEOUT_SECONDS))
    while (($(date +%s) < port_free_deadline)) && localhost_port_busy; do
      sleep 0.1
    done
    if localhost_port_busy; then
      echo "warning: localhost port $PORT still in use ${PORT_FREE_TIMEOUT_SECONDS}s after bootout — bootstrapping anyway; launchd will retry the bind" >&2
    fi
  fi

  write_plist

  local bootstrap_ok=false
  for attempt in 1 2 3; do
    if launchctl bootstrap "gui/$UID" "$PLIST" 2>/dev/null; then
      bootstrap_ok=true
      break
    fi
    case "$attempt" in
      1) sleep 0.1 ;;
      2) sleep 0.25 ;;
      *) sleep 0.5 ;;
    esac
    if label_loaded; then
      echo "Bootstrap command returned nonzero, but $LABEL is loaded; continuing."
      bootstrap_ok=true
      break
    fi
  done
  if [[ "$bootstrap_ok" != true ]]; then
    echo "error: launchctl bootstrap failed after 3 attempts" >&2
    exit 1
  fi

  launchctl kickstart -k "gui/$UID/$LABEL" >/dev/null 2>&1 || true
  local started_ms
  started_ms="$(now_ms)"
  wait_for_ready "$started_ms"
}

case "$OS_NAME" in
  Linux)
    install_linux "${1:-}"
    ;;
  Darwin)
    install_macos "${1:-}"
    ;;
  *)
    echo "error: unsupported OS: $OS_NAME (expected Linux or Darwin)" >&2
    exit 1
    ;;
esac
