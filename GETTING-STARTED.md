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

For OpenAI or Gemini browser login, expand **Advanced** to change the optional callback
URL for that sign-in. It is prefilled with the server's configured URL; clearing
it uses the server default. Non-loopback callback URLs must use HTTPS.
A custom URL must be accepted by the provider for
the configured OAuth client. Automatic completion requires it to route to the
existing callback listener; the override does not change that listener's address or port.

### Configure Gemini sign-in

Gemini sign-in uses the bundled Antigravity application client pair. You do not
need to register a Google application or provide client credentials to attempt
sign-in. Choose **Gemini** in **Add Account**, then sign in with the Google
account that has Antigravity access. Your account's access and refresh tokens
remain private and are stored encrypted.

The bundled pair identifies Google's Antigravity application; it is published
application configuration, not your account credentials. This is the approach used
by other Antigravity clients, but that comparison covers the client pair only.
CLIProxyAPI and OpenCode use `http://localhost:51121/oauth-callback`, and
Antigravity Manager accepts a caller-supplied redirect. None verifies this
project's hosted callback with Google. It depends on Google's application
registration and backend behavior and is not a Google-supported third-party
subscription API. Google can change or revoke access. Google's
[Antigravity terms](https://antigravity.google/terms) prohibit
using Antigravity tokens outside its official runtime and repurposing its harness
as a raw model proxy. A successful sign-in does not establish Google's approval
of this proxy integration. See [the implementation tradeoffs](docs/gemini-sign-in.md).

Optional overrides: set both `AGENT_LB_GEMINI_OAUTH_CLIENT_ID` and
`AGENT_LB_GEMINI_OAUTH_CLIENT_SECRET` in the server environment or `.env`, then
restart. Use a matching client pair authorized for the requested scopes and callback.
Supplying only one value or an empty value is an error. Custom client secrets
must remain private. An arbitrary Google OAuth client does not guarantee
Antigravity subscription access.

Without overrides, an installed `agent-secret` helper still takes precedence
over the bundled pair, preserving existing installations. The helper uses
`AGENT_LB_GEMINI_OAUTH_CLIENT_ID_SECRET_NAME` and
`AGENT_LB_GEMINI_OAUTH_CLIENT_SECRET_NAME`. If the helper fails, sign-in fails
with setup guidance instead of silently changing applications. Installations
with `agent-secret` anywhere on the server's `PATH` use it, even if it is
installed for another purpose. To choose the bundled application explicitly on
such a host, set both overrides to the public `ANTIGRAVITY_CLIENT_ID` and
`ANTIGRAVITY_CLIENT_SECRET` values in `app/core/clients/google_oauth.py`.
Changing to a different OAuth application also changes the client used for
refresh. Google refresh tokens are client-bound, so existing Gemini accounts
must sign in again after switching applications.

Gemini defaults to `https://antigravity.google/oauth-callback`, a hosted callback.
A human completed Google sign-in with this default on 2026-12-10, and the local
dashboard showed an active Gemini account. This verifies sign-in for that run;
live inference and token refresh were not tested. If Google rejects the default,
`http://localhost:51121/oauth-callback` is the loopback redirect used by
CLIProxyAPI and OpenCode with this pair. The agent-lb listener does not serve
`/oauth-callback` on port 51121, so it cannot complete automatically. If Google
accepts that URI and the browser shows the returned URL or code, paste it into
the dashboard. For automatic completion, use the configured callback listener's
host and port with `/callback` or `/auth/callback`; Google must accept that
complete URI for the selected client. Set
`AGENT_LB_GEMINI_OAUTH_REDIRECT_URI` or change **Advanced → Callback URL** for
that sign-in. The sign-in pane displays the actual requested callback URL.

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
