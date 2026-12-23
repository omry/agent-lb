# Contributing to agent-lb

Thank you for contributing to `agent-lb`! This guide covers local setup on Linux and macOS, repo checks, platform scope, and pull request standards.

## Local Setup

### Prerequisites
- **Python 3.13** via [`uv`](https://docs.astral.sh/uv/)
- **Bun** (for the web dashboard in `frontend/`)
- **Docker** (optional — required only for `make docker` and `make migration-check-postgres`)
- **macOS + Xcode CLT** (optional — required only when editing `clients/macos-menubar/`)

### Install dependencies

```bash
git clone https://github.com/rails-so/agent-lb.git
cd agent-lb
uv sync --dev --frozen
cd frontend && bun install --frozen-lockfile && cd ..
```

Configure git hooks so pre-commit checks run automatically:

```bash
git config core.hooksPath .githooks
```

### Run locally

```bash
uv run fastapi run app/main.py --reload --host 127.0.0.1 --port 2455
cd frontend && bun run dev
```

Or install as a background service (supports Linux `systemd --user` and macOS `launchd`):

```bash
scripts/install-service.sh
curl -fsS http://127.0.0.1:2455/health/ready
.venv/bin/agent-lb status --json
```

## Verification & Checks

Run the self-contained fast loop before committing:

```bash
./check            # diff-aware lint, typecheck, and repo guards
./check --all      # full-repo lint, architecture check, and guards
make ci-fast       # lint + guards + tests/floor + wheel build
```

Individual targets:

| Command | Purpose |
| :--- | :--- |
| `make lint` | `ruff check`, proxy architecture check, frontend `oxlint` + `bun run typecheck` |
| `make guards` | OSS hygiene scan, 20 KB file-size cap, test policy and news fragments |
| `make architecture-check` | Proxy `_service/` module boundary ratchets |
| `make migration-check` | Clean-room SQLite Alembic `upgrade head` and drift check |
| `make test-floor` | Floor test suite (`tests/floor`) |
| `make test-e2e` | Frontend build + end-to-end tests (`tests/e2e`) |
| `make package` | Build the dashboard, sdist and wheel, then test a clean wheel installation |
| `make ci-doctor` | Verify local CI prerequisites (Linux- and macOS-aware) |

## News fragments

Add a [Towncrier](https://towncrier.readthedocs.io/) fragment for each
**non-trivial user-facing change**. Include changes that affect operators,
such as new defaults or removed settings. Skip internal refactors, CI changes,
test-only changes and typo fixes. Reviewers decide whether a note is needed.
CI checks the files that are present.

1. Create `news/<number>.<category>` using the issue or PR number. Use
   `+short-name` in place of the number if neither exists. For another note
   with the same number and category, append `.1`, then `.2`, and so on.
2. Choose `api_change` for breaking changes or deprecations, `config` for
   settings, or `feature`, `bugfix`, `performance` or `docs`.
3. Write one line of Markdown describing the effect on users and any action
   they need to take. Towncrier adds the bullet and issue link.

For example, `news/123.bugfix` could contain the following line.

> Show completed browser sign-ins in the dashboard without a manual refresh.

Validate the fragments and preview the next entry without changing files.

```sh
python3 scripts/news.py check
uv run --frozen towncrier build --draft --version Unreleased
```

Commit the fragment with the change. [Release preparation](docs/publishing.md#prepare-the-version)
updates [NEWS.md](NEWS.md). Until the stable release, keep each fragment
accurate about the net change since the previous stable version.

## Packaging

See [Publishing Agent LB](docs/publishing.md) for dry runs, approval and release recovery.

Run `make package` to produce the source distribution and wheel in `dist/`.
The build creates the wheel from the source distribution and checks the bundled
dashboard and configuration files in the wheel archive. The install check uses a
fresh Python 3.13 environment outside the checkout. It resolves dependencies
from the wheel metadata without the development environment or lockfile, so it
needs access to a package index or a populated uv cache.

The check runs `agent-lb --help`, upgrades and checks a temporary SQLite
database with `agent-lb-db`, and uses `agent-lb-startup` to check readiness
through HTTP on a temporary loopback service. It does not fetch `/` or exercise
the dashboard UI. It needs no provider accounts.

## Linux vs. macOS Scope

- **Core backend, CLI, frontend dashboard, Docker, and migrations** are first-class on both **Linux and macOS**.
- **`clients/macos-menubar/`** is a macOS-only SwiftUI companion app. Linux contributors do not need Swift or Xcode; CI runs the `macos-menubar` job only when files under `clients/macos-menubar/` change.

## Pull Request Standards

1. **Preserve the Keep-List**: Never break the ports, wire envelopes, headers, or CLI contracts documented in [docs/KEEP-LIST.md](docs/KEEP-LIST.md).
2. **Code hygiene**:
   - Keep new or edited Python/TS/TSX source files under **20,000 bytes** (`scripts/check_file_size.py`).
   - Avoid explanatory inline comments; keep code self-evident and encode invariants in types or checks (`scripts/check_no_comments.py`).
   - Never commit private hostnames, personal usernames, or local machine paths (`scripts/check_oss_hygiene.py`).
3. **Testing discipline**: Prove behavior against the real app, CLI, HTTP endpoints, or `tests/e2e` rather than adding mock-heavy unit tests (`scripts/check_test_policy.py`).
4. **Database migrations**: Every schema change must ship with an Alembic migration that passes `make migration-check` cleanly from scratch.
5. **CI gate**: Every PR must pass the single `CI passed` check in `.github/workflows/ci.yml`.
