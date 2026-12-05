#!/usr/bin/env bash















set -euo pipefail
BASE_URL="${BASE_URL:-http://127.0.0.1:2455}"
cmd="${1:-}"
pp() { python3 -m json.tool 2>/dev/null || cat; }

case "$cmd" in
  start)
    curl -sS -X POST "$BASE_URL/api/oauth/start" \
      -H 'Content-Type: application/json' \
      -d '{"provider":"openai","forceMethod":"browser"}' | pp
    echo >&2
    echo "Open the authorizationUrl above in a browser logged into the target ChatGPT account." >&2
    echo "The flow completes automatically once you approve; check with:" >&2
    echo "  scripts/openai-auth.sh status <flowId>" >&2
    echo "Note: the callback lands on localhost:1455, so the browser must run on the same machine as the server." >&2
    ;;
  status)
    flow="${2:?flowId required}"
    curl -sS "$BASE_URL/api/oauth/status?flowId=$flow" | pp
    ;;
  accounts|list)
    curl -sS "$BASE_URL/api/accounts" | python3 -c '
import sys, json
d = json.load(sys.stdin)
rows = d if isinstance(d, list) else d.get("accounts", d.get("data", []))
for a in rows:
    provider = a.get("provider")
    if provider in (None, "", "openai"):
        sub = (a.get("subscription") or {}).get("status") or "-"
        state = a.get("status", "?")
        if state == "active" and sub == "canceled":
            state = "unsubscribed"
        print(state, "|", "sub:" + sub, "|", a.get("email") or a.get("accountId") or a.get("account_id"), "|", a.get("accountId") or a.get("account_id"))
'
    ;;
  *)
    echo "usage: $0 {start | status <flowId> | accounts}" >&2
    exit 2
    ;;
esac
