# agent-lb

Multi-provider AI account load balancer and proxy (Claude, Codex/ChatGPT, Gemini) with usage tracking, API keys, and a React dashboard.

## Bootstrap
- Backend (Python 3.13): `uv sync --dev --frozen` (run with `.venv/bin/python` or `uv run --no-sync`)
- Frontend (Bun): `cd frontend && bun install --frozen-lockfile`
- Service (Linux `systemd --user` or macOS `launchd`): `scripts/install-service.sh` (see `GETTING-STARTED.md`)

## Checks
- `./check` — diff-aware fast loop (ruff, oxlint, typecheck, OSS hygiene, 20 KB file-size cap, test policy, no-comments, gitleaks)
- `./check --staged` — pre-commit hook; `./check --all` — full repo checks; `./check --full` — adds `make test-floor`
- `make ci-fast` — lint, guards, `tests/floor`, and wheel packaging
- `make architecture-check` — proxy architecture boundary ratchets
- `make migration-check` — SQLite Alembic upgrade/check (`make migration-check-postgres` for PostgreSQL)
- `make test-e2e` — end-to-end suite with built frontend

## News fragments
- Add a [Towncrier fragment](CONTRIBUTING.md#news-fragments) for each non-trivial user-facing change. Include migration steps when needed.
- Check this during review. Run `python3 scripts/news.py check`. Only release preparation updates `NEWS.md`.

## Packaging and publishing
- Run `make package` to build and test the wheel locally.
- Follow [Publishing Agent LB](docs/publishing.md) for GitHub Actions dry runs, releases and recovery.
- For a dry run, leave `publish` unchecked and report the run URL, version, commit and SHA-256 hashes. Only request a live release when explicitly authorized.

## Architecture
- `app/main.py` — FastAPI entrypoint, lifespan, middleware, static dashboard mount
- `app/core/` — load balancer (`balancer/`), upstream clients (`clients/`), auth, config, errors
- `app/modules/` — domain modules (`accounts/`, `api_keys/`, `oauth/`, `pools/`, `proxy/`, `runtime/`, `settings/`, `usage/`, `model_door/`)
- `app/db/` — SQLAlchemy async models and Alembic migrations (`alembic/versions/`)
- `frontend/src/` — React + TypeScript + Vite dashboard (builds into `app/static/`)
- `clients/macos-menubar/` — optional SwiftUI macOS menu bar companion (macOS-only)

## Rules & Invariants
- Preserve every public port, wire envelope, header, and CLI contract in `docs/KEEP-LIST.md`.
- Follow `CODING_STANDARDS.md` (including S-11: one failed probe never flips durable account state).
- Keep Python/TS/TSX source files under 20,000 bytes (`scripts/check_file_size.py`); never add explanatory inline code comments (`scripts/check_no_comments.py`).
- Never hardcode private hostnames, personal usernames, or local volume paths (`scripts/check_oss_hygiene.py`).
- Prefer live HTTP/CLI/e2e verification over mock-heavy unit tests (`scripts/check_test_policy.py`).
- Full contributor guide: `CONTRIBUTING.md`.
