# Getting Started

This guide gets `agent-lb` running on **Linux** or **macOS** — via `uv` from source or Docker — and walks through verifying the service, connecting accounts, and wiring clients.

## Quick Start (Linux & macOS)

### Option A — Source checkout with `uv` (recommended)

**1. Prerequisites**

Install [`uv`](https://docs.astral.sh/uv/) (manages Python 3.13 automatically):

```bash
command -v uv || curl -LsSf https://astral.sh/uv/install.sh | sh
```

Install [`bun`](https://bun.sh/) if you also want to build the optional web dashboard.

**2. Clone and install**

```bash
git clone https://github.com/rails-so/agent-lb.git
cd agent-lb
uv sync
```

`uv sync` creates `.venv` with the `agent-lb` and `agent-lb-db` CLIs.

**3. Install and start the background service**

`scripts/install-service.sh` automatically selects **`systemd --user`** on Linux or **`launchd`** on macOS and waits for `/health/ready`:

```bash
scripts/install-service.sh
```

- **Linux (`systemd --user`)**: writes `~/.config/systemd/user/agent-lb.service`, enables and starts it. Inspect logs with `journalctl --user -u agent-lb -f`.
- **macOS (`launchd`)**: writes `~/Library/LaunchAgents/agent-lb.plist` (KeepAlive, logs in `~/.agent-lb/agent-lb.{out,err}.log`).
- Use `scripts/install-service.sh --print` to preview the generated unit/plist without installing, or `--uninstall` to remove it.

On first boot, `agent-lb` creates `~/.agent-lb/store.db`, runs Alembic migrations automatically, and binds `http://127.0.0.1:2455`.

### Option B — Docker

```bash
docker run -d --name agent-lb \
  -p 2455:2455 -p 1455:1455 \
  -v agent-lb-data:/var/lib/agent-lb \
  ghcr.io/rails-so/agent-lb:latest
```

For Docker Compose (including optional PostgreSQL 18):

```bash
docker compose up -d
```

## Quick Verify

Confirm the server is healthy and inspect pool status without making a model call:

```bash
curl -fsS http://127.0.0.1:2455/health/ready
.venv/bin/agent-lb status --json
```

`agent-lb status` reads the running service without starting a server or consuming inference quota. Set `AGENT_LB_BASE_URL` or pass `--base-url` when targeting a non-default URL.

## Optional: Build the Web Dashboard

A fresh git clone runs the API and CLI immediately. To enable the web dashboard at `http://127.0.0.1:2455`:

```bash
cd frontend && bun install --frozen-lockfile && bun run build
cd ..
scripts/install-service.sh
```

## Connect Accounts (One at a Time)

Connect one provider account at a time and verify each one before moving on. When pooling multiple accounts from the same provider, use a separate browser profile or private window per account.

### Claude (Anthropic)

```bash
scripts/anthropic-auth.sh start
# Open the printed URL, approve access, then complete with the returned code#state:
scripts/anthropic-auth.sh complete <flowId> '<code#state>'
```

Or use browser-profile management via the CLI:

```bash
.venv/bin/agent-lb profiles list --json
.venv/bin/agent-lb profiles add EMAIL --provider anthropic
.venv/bin/agent-lb reauth EMAIL --provider anthropic --timeout 180 --json
```

### ChatGPT / Codex (OpenAI)

```bash
scripts/openai-auth.sh start
```

Open the printed URL in a browser on the same machine as the server; the callback completes automatically on `http://localhost:1455`.

For a local container deployment, publish callback port 1455 to the host, for
example `-p 127.0.0.1:1455:1455`. Leave `AGENT_LB_OAUTH_CALLBACK_HOST` unset to
use the container default (`0.0.0.0`), or set it explicitly to that value. A
listener bound to `127.0.0.1` inside the container cannot receive published-port
traffic. Host port 1455 must be free; publishing only the dashboard port does
not make the callback reachable.

If the browser runs on a different machine from the server, its `localhost`
points to the browser's machine. Use the dashboard's manual callback field to
submit the full redirected URL when automatic completion is unavailable.

For OpenAI browser login, expand **Advanced** to change the optional callback
URL for that sign-in. It is prefilled with the server's configured URL; clearing
it uses the server default. Non-loopback callback URLs must use HTTPS. A custom
URL must be accepted by OpenAI for the configured OAuth client and route to the
existing callback listener. It does not change the listener's address or port.

### Probe Connected Accounts

Verify both credentials and subscription access with a live probe:

```bash
curl -fsS http://127.0.0.1:2455/api/accounts
curl -fsS -X POST http://127.0.0.1:2455/api/accounts/<accountId>/probe \
  -H 'content-type: application/json' -d '{}'
```

See [docs/account-health.md](docs/account-health.md) for interpreting `usable`, `unsubscribed`, and `disconnected` states.

## Wire Up Clients

### Claude Code

Set the base URL only — **never** export `ANTHROPIC_AUTH_TOKEN` or `ANTHROPIC_API_KEY` when routing subscription accounts through `agent-lb`:

```bash
ANTHROPIC_BASE_URL=http://127.0.0.1:2455 claude -p 'reply with OK'
```

### Codex CLI

Add a provider entry to `~/.codex/config.toml`:

```toml
model_provider = "agent-lb"

[model_providers.agent-lb]
name = "openai"
base_url = "http://127.0.0.1:2455/backend-api/codex"
wire_api = "responses"
supports_websockets = true
requires_openai_auth = true
```

### OpenAI- & Anthropic-Compatible SDKs

- **OpenAI SDK / OpenCode / OpenClaw**: set base URL to `http://127.0.0.1:2455/v1`
- **Anthropic SDK**: set base URL to `http://127.0.0.1:2455` (root, without `/v1`)
- See [CLIENT-SETUP.md](CLIENT-SETUP.md) for full client recipes.

### macOS Menu Bar Companion (Optional, macOS Only)

```bash
cd clients/macos-menubar && make install
```

`make install` builds `AgentLB.app`, copies it to `~/Applications/AgentLB.app`, and registers the `so.rails.agent-lb.menubar` LaunchAgent. Base URL defaults to `http://127.0.0.1:2455`; point it at a remote server with:

```bash
defaults write so.rails.agent-lb.menubar baseURL "https://<your-host>:2455"
```

## Federation Follower (Optional)

To consume pooled tokens from an existing `agent-lb` primary without storing OAuth refresh credentials locally:

```bash
export AGENT_LB_FEDERATION_TOKEN='<shared-token>'
scripts/install-federation-follower.sh \
  --peer-url https://<primary-host>:2455 \
  --instance-id my-workstation
./clients/agent-lb-federation status
```

## Next Steps

- [CLIENT-SETUP.md](CLIENT-SETUP.md) — Detailed configuration for CLI tools and SDKs
- [docs/KEEP-LIST.md](docs/KEEP-LIST.md) — Supported ports, endpoints, and wire contracts
- [CONTRIBUTING.md](CONTRIBUTING.md) — Development workflow, `./check`, and PR standards
