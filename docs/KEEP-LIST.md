# Compatibility Keep-List

Every pull request and refactor must preserve the public wire contracts, CLI interfaces, and operational invariants listed below. Breaking any item requires an explicit versioned migration and maintainer approval.

## Listening Ports

| Port | Default Role |
| :--- | :--- |
| `:2455` | Primary proxy, API, and web dashboard |
| `:2458` | Edge / federation mirror instance |
| `:2477` | Auxiliary model-door / gateway listener |

## Wire Envelopes

All proxy endpoints must remain wire-compatible with upstream clients:

- `/v1/messages` (Anthropic Messages API, including streaming & token counting)
- `/v1/chat/completions` (OpenAI Chat Completions)
- `/v1/responses` (OpenAI Responses API, HTTP and WebSocket)
- `/backend-api/codex` (Codex backend proxy surface)
- `/v1beta/models*` (Google Gemini REST/SSE API)
- `/v1/models` (Unified model catalog)

A Claude limit error with a known reset ends its message with `(reset after 1h 2m 3s)`. For sessions behind a gateway, T3 Code reads the reset only from that text and resumes the waiting thread at that time.

## Health, Pool & Routing Endpoints

- `GET /health` — liveness probe (`200 OK`)
- `GET /health/ready` — readiness probe (database + schema ready)
- `GET /api/pools/headroom` — real-time pool capacity and headroom summary
- `GET /api/pools/neon-pick` — pool selection advisory endpoint

## Routing & Session Headers

- `x-agent-lb-room` — room / workspace routing affinity
- `x-agent-lb-seat` — explicit seat selection or pin
- `x-claude-session-id` — sticky session correlation for prompt-cache locality

## CLI Contracts

- `agent-lb status --json` — machine-readable pool and service status
- `agent-lb audit tokens` — token health and credential audit

## Operational & Safety Invariants

- **Env-driven services**: Background collectors and gateways (`app.modules.pools.gemini_quota_collect`, `app.modules.model_door`) must default to `127.0.0.1` / standard env vars — never hardcoded hostnames, personal paths, or private domains.
- **Single-probe safety (S-11)**: A single failed upstream probe must never flip durable account state without a confirming auth-only check.
- **Dual-database migrations**: Alembic migrations must upgrade cleanly from scratch on both SQLite and PostgreSQL (`make migration-check`, `make migration-check-postgres`).
- **Zero private leaks**: Core OSS paths (`app/`, `frontend/`, `clients/macos-menubar/`, `docs/`, `.github/`, root docs/configs) must remain free of private hostnames, personal usernames, or local volume paths (`python3 scripts/check_oss_hygiene.py`).
