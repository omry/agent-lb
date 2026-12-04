---
id: operator-tools
product: agent-lb
owner: weekend-finish
status: live
covers: ["cli:agent-lb", "cli:agent-lb-db", "cli:agent-lb-startup"]
paths: ["app/cli.py", "app/audit_*.py", "app/latency_cli.py", "app/db/migrate.py", "app/startup_benchmark.py", "app/recard_cli.py", "app/recard_*.py", "app/core/rails_ask.py", "app/core/thread_delivery.py", "app/core/recards.py", "app/core/link_spend.py", "app/core/claude_billing.py", "app/core/cdp_page.py", "scripts/install-recard-watch.sh", "app/usage_export.py", "app/usage_export_hourly.py", "app/usage_export_headroom.py", "app/usage_export_burn.py", "app/usage_export_points.py", "app/usage_export_alert.py", "app/usage_export_sql.py", "app/usage_export_resets.py", "app/usage_export_owners.py", "app/usage_export_codex.py", "app/usage_export_gemini.py", "app/usage_export_routing_sql.py", "app/usage_export_routing_telemetry.py", "scripts/install-gemini-quota.sh", "scripts/install-usage-export.sh", "scripts/install-routing-telemetry-export.sh", "docs/usage-export.md", "app/pool_reset_rule.py", "app/core/claude_reset_week.py", "app/pool_reset_readings.py", "app/pool_reset_call.py", "app/pool_reset_auto.py", "app/pool_reset_lanes.py", "scripts/install-pool-reset-auto.sh", "docs/pool-reset-auto.md", "features/agent-lb/operator-tools.md"]
proofs: []
---
# Operator tools

## Sub-features
The installed agent-lb commands provide service operations, database migration, startup measurement, read-only audits, and recard: from 3 days before a single-use subscription renews, `agent-lb recard run` (launchd, every 15 minutes, reading the server's subscription ledger over ssh) creates the Link request at once, opens the billing window on the main display, files an owner ask in Rails with the approval link, watches the request every few seconds and then puts it on the claude.ai billing page. `python -m app.pool_reset_auto` (systemd timer on the primary, every 5 minutes) redeems a banked Claude reset when our own accounts are about to run dry and a lane on the ordered list would pause; see `docs/pool-reset-auto.md`.

## How to get to it
Install the project with uv and run `agent-lb --help`.

## Driving it
Use each command's help output to inspect supported operations and flags.

## Gotchas
Service-facing operations need the configured local service; database-changing operations affect the selected database.
