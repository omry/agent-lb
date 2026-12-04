#!/bin/bash
set -euo pipefail
RUNTIME="${AGENT_LB_RUNTIME_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
TARGET_HOST="${AGENT_LB_USAGE_EXPORT_HOST:-ax102}"
TARGET_DIR="${AGENT_LB_USAGE_EXPORT_DIR:-/home/jobs/.agent-rails/factory/agent-lb-export}"
LOGS="$HOME/.agent-lb"
mkdir -p "$LOGS"

if [[ "$(hostname -s)" == "$TARGET_HOST" ]]; then
  ARGS=(--out "$TARGET_DIR")
else
  ARGS=(--out "$LOGS/usage-export" --push "$TARGET_HOST:$TARGET_DIR")
fi
SEND_PATH="$HOME/.local/bin:$HOME/.agent-rails/factory-runtime/bin"

if [[ "$(uname)" == Darwin ]]; then
  LABEL=com.agentlb.routing-telemetry-export
  PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
  python3 - "$PLIST" "$RUNTIME" "$LOGS" "$SEND_PATH" "${ARGS[@]}" <<'PY'
import plistlib
import sys
from pathlib import Path

path, runtime, logs, send_path, *args = sys.argv[1:]
plist = {
    "Label": "com.agentlb.routing-telemetry-export",
    "ProgramArguments": [runtime + "/.venv/bin/python", "-m", "app.usage_export_routing_telemetry", *args],
    "WorkingDirectory": runtime,
    "EnvironmentVariables": {"PATH": send_path + ":/opt/homebrew/bin:/usr/bin:/bin"},
    "StartInterval": 300,
    "RunAtLoad": True,
    "Nice": 15,
    "StandardOutPath": logs + "/routing-telemetry-export.log",
    "StandardErrorPath": logs + "/routing-telemetry-export.log",
}
Path(path).write_bytes(plistlib.dumps(plist))
PY
  plutil -lint "$PLIST" >/dev/null
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  echo "installed $LABEL every 5 min: ${ARGS[*]}"
  exit 0
fi

UNITS="$HOME/.config/systemd/user"
mkdir -p "$UNITS"
cat > "$UNITS/agent-lb-routing-telemetry.service" <<UNIT
[Unit]
Description=agent-lb 7d closed-loop routing telemetry export for $TARGET_HOST:$TARGET_DIR

[Service]
Type=oneshot
WorkingDirectory=$RUNTIME
Environment=PATH=$SEND_PATH:/usr/local/bin:/usr/bin:/bin
ExecStart=$RUNTIME/.venv/bin/python -m app.usage_export_routing_telemetry ${ARGS[*]}
StandardOutput=append:$LOGS/routing-telemetry-export.log
StandardError=append:$LOGS/routing-telemetry-export.log
Nice=15
TimeoutStartSec=180
UNIT
cat > "$UNITS/agent-lb-routing-telemetry.timer" <<UNIT
[Unit]
Description=Run the agent-lb 7d routing telemetry export every 5 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now agent-lb-routing-telemetry.timer
echo "installed agent-lb-routing-telemetry.timer every 5 min: ${ARGS[*]}"
