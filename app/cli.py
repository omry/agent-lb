from __future__ import annotations

import argparse
import math
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

_PROCESS_STARTED_NS = time.perf_counter_ns()

if TYPE_CHECKING:
    from app.codex_sessions_retag import RetagResult
    from app.core.runtime_logging import LogConfig


class _CliHelpFormatter(argparse.HelpFormatter):
    def __init__(self, prog: str) -> None:
        super().__init__(prog, max_help_position=36, width=120)


_SERVER_VALUE_FLAGS = frozenset(
    {"--host", "--port", "--ssl-certfile", "--ssl-keyfile", "--timeout-keep-alive", "--timeout-graceful-shutdown"}
)
_INLINE_COMMANDS = frozenset({"pace", "threads", "status", "accounts", "resets", "throttle", "codex-sessions"})
_EXTERNAL_COMMAND_MODULES = {
    "latency": "app.latency_cli",
    "retention": "app.retention_cli",
    "profiles": "app.profiles_cli",
    "reauth": "app.profiles_cli",
    "add-account": "app.add_account_cli",
    "subscriptions": "app.subscriptions_cli",
    "reauth-auto": "app.reauth_auto_cli",
    "recard": "app.recard_cli",
    "solo": "app.solo_cli",
}


def _leading_command_hint(raw_argv: Sequence[str]) -> tuple[str | None, bool]:
    i = 0
    while i < len(raw_argv):
        tok = raw_argv[i]
        if tok in {"-h", "--help"}:
            return None, True
        if tok in _SERVER_VALUE_FLAGS:
            i += 2
        elif tok.startswith("-"):
            i += 1
        else:
            return tok, False
    return None, False


def _add_audit_parser(subparsers) -> None:
    audit = subparsers.add_parser("audit", help="Read-only receipt audits.")
    commands = audit.add_subparsers(dest="audit_command", required=True)
    for mod in ("app.audit_routing", "app.audit_forwarded"):
        __import__(mod, fromlist=["add_parser"]).add_parser(commands)
    tokens = commands.add_parser("tokens", help="Account for tokens and list-price dollars.")
    tokens.add_argument("--window", default="7d")
    tokens.add_argument("--since")
    tokens.add_argument("--until")
    tokens.add_argument("--by", default="provider,account,purpose,lane,seat,model")
    output = tokens.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true")
    output.add_argument("--html", action="store_true")
    tokens.add_argument("--out", type=Path)
    tokens.add_argument("--db")
    tokens.add_argument("--top", type=int, default=30)
    tokens.add_argument("--snapshot-panes-only", action="store_true")
    for mod in ("app.audit_tabs", "app.audit_jobs"):
        __import__(mod, fromlist=["add_parser"]).add_parser(commands)


def _add_external_parsers(subparsers, command_hint: str | None, *, load_all: bool) -> None:
    if load_all or command_hint == "audit":
        _add_audit_parser(subparsers)
    modules = (
        dict.fromkeys(_EXTERNAL_COMMAND_MODULES.values())
        if load_all
        else ((_EXTERNAL_COMMAND_MODULES[command_hint],) if command_hint in _EXTERNAL_COMMAND_MODULES else ())
    )
    for mod in modules:
        __import__(mod, fromlist=["add_parser"]).add_parser(subparsers)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    command_hint, wants_top_help = _leading_command_hint(raw_argv)
    load_all = wants_top_help or (
        command_hint is not None
        and command_hint not in _INLINE_COMMANDS
        and command_hint != "audit"
        and command_hint not in _EXTERNAL_COMMAND_MODULES
    )
    parser = argparse.ArgumentParser(
        description="Run the agent-lb API server.",
        formatter_class=_CliHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command")

    pace = subparsers.add_parser("pace", help="Read shadow sustainable pace.")
    pace.add_argument("--json", action="store_true")
    pace.add_argument("--base-url", default=None)
    pace.add_argument("--timeout", type=float, default=15.0)

    threads = subparsers.add_parser("threads", help="Burn by T3 thread, as a share of each pool's weekly quota.")
    threads.add_argument("--range", choices=("24h", "7d"), default="24h")
    threads.add_argument("--host")
    threads.add_argument("--pool", choices=("anthropic", "openai"))
    threads.add_argument("--limit", type=int, default=20)
    threads.add_argument("--json", action="store_true")
    threads.add_argument("--base-url", default=None)
    threads.add_argument("--timeout", type=float, default=60.0)

    _add_external_parsers(subparsers, command_hint, load_all=load_all)

    status = subparsers.add_parser(
        "status",
        help="Read a safe status snapshot from a running local agent-lb service.",
        formatter_class=_CliHelpFormatter,
    )
    status.add_argument("--json", action="store_true", help="Emit stable JSON (schema_version 1).")
    status.add_argument("--provider", metavar="PROVIDER", help="Only include this provider.")
    status.add_argument("--model", metavar="NAME", help="Assess this model from observed telemetry.")
    status.add_argument("--thinking", action="store_true", help="Assess the model's thinking quota.")
    status.add_argument(
        "--base-url", metavar="URL", default=None, help="Service URL (default: AGENT_LB_BASE_URL or localhost)."
    )
    status.add_argument(
        "--timeout", type=float, default=15.0, metavar="SECONDS", help="Per-request timeout (default: 15)."
    )

    accounts = subparsers.add_parser("accounts", help="Alias for `status`.", formatter_class=_CliHelpFormatter)
    accounts.add_argument("--json", action="store_true", help="Emit stable JSON (schema_version 1).")
    accounts.add_argument("--provider", metavar="PROVIDER", help="Only include this provider.")
    accounts.add_argument("--model", metavar="NAME", help="Assess this model from observed telemetry.")
    accounts.add_argument("--thinking", action="store_true", help="Assess the model's thinking quota.")
    accounts.add_argument(
        "--base-url", metavar="URL", default=None, help="Service URL (default: AGENT_LB_BASE_URL or localhost)."
    )
    accounts.add_argument(
        "--timeout", type=float, default=15.0, metavar="SECONDS", help="Per-request timeout (default: 15)."
    )

    resets = subparsers.add_parser("resets", help="Inspect or redeem account reset credits.")
    resets_commands = resets.add_subparsers(dest="resets_command", required=True)
    for name in ("list", "redeem"):
        reset_command = resets_commands.add_parser(name, formatter_class=_CliHelpFormatter)
        reset_command.add_argument("--account", required=True, metavar="EMAIL-OR-ID")
        reset_command.add_argument("--base-url", default=None, metavar="URL")
        reset_command.add_argument("--timeout", type=float, default=30.0, metavar="SECONDS")
        if name == "redeem":
            reset_command.add_argument("--credit-id", metavar="ID")
            reset_command.add_argument("--yes", action="store_true", help="Confirm redemption without a prompt.")

    throttle = subparsers.add_parser(
        "throttle",
        help=(
            "Upstream upload cap for bulk transfers (never model API traffic): on, off or status. "
            "Takes effect within a second, no restart."
        ),
        formatter_class=_CliHelpFormatter,
    )
    throttle.add_argument("mode", choices=("on", "off", "status"), nargs="?", default="status")
    throttle.add_argument(
        "--rate-mbps", type=float, default=None, help="Cap in megabytes per second when turning it on (default 1.5)."
    )

    throttle.add_argument("--owner", default="manual")
    throttle.add_argument("--reason", default="")
    throttle.add_argument(
        "--yields-to",
        default=None,
        metavar="OWNER",
        help="Skip this hold while OWNER's hold is fresh (its since is within 90s).",
    )
    throttle.add_argument("--all", action="store_true", help="Release every hold (off only).")

    codex_sessions = subparsers.add_parser(
        "codex-sessions",
        help="Manage local Codex session metadata.",
        formatter_class=_CliHelpFormatter,
    )
    codex_sessions_subparsers = codex_sessions.add_subparsers(dest="codex_sessions_command")
    retag = codex_sessions_subparsers.add_parser(
        "retag",
        help="Re-tag Codex threads between the openai and agent-lb model providers.",
        formatter_class=_CliHelpFormatter,
    )
    retag.add_argument(
        "--from", dest="source_provider", metavar="PROVIDER", required=True, help="Provider tag to replace."
    )
    retag.add_argument("--to", dest="target_provider", metavar="PROVIDER", required=True, help="Provider tag to write.")
    retag.add_argument(
        "--codex-home",
        type=Path,
        metavar="PATH",
        default=None,
        help="Codex data directory. Defaults to CODEX_HOME, /codex-home in Docker, or ~/.codex.",
    )
    retag.add_argument("--dry-run", action="store_true", help="Show what would change without writing files.")
    retag.add_argument(
        "--yes",
        action="store_true",
        help="Confirm that Codex/Codex CLI is closed and allow a non-interactive write.",
    )

    parser.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    parser.add_argument("--port", default=os.getenv("PORT", "2455"))
    parser.add_argument("--ssl-certfile", default=os.getenv("SSL_CERTFILE"))
    parser.add_argument("--ssl-keyfile", default=os.getenv("SSL_KEYFILE"))
    parser.add_argument(
        "--timeout-keep-alive",
        default=os.getenv("UVICORN_TIMEOUT_KEEP_ALIVE", "7200"),
        help=(
            "Seconds to keep idle HTTP connections open. Codex CLI reuses local "
            "connections for large compact POSTs; short keepalive windows can leave the "
            "client writing to a stale socket before the request reaches the app."
        ),
    )
    parser.add_argument(
        "--timeout-graceful-shutdown",
        default=os.getenv("UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN", "75"),
        help=(
            "Seconds to let in-flight requests finish after SIGTERM before forcing "
            "connections closed. Restarts that skip a drain sever active streams "
            "mid-response (observed 2026-08-18); keep this below the launchd "
            "ExitTimeOut so launchd's SIGKILL never races the drain."
        ),
    )

    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    os.environ.setdefault("AGENT_LB_PROCESS_STARTED_NS", str(_PROCESS_STARTED_NS))
    args = _parse_args(argv)

    if args.command == "threads":
        from app.t3_threads_cli import run as run_threads

        run_threads(args)
        return
    if args.command == "pace":
        from app.pace_cli import run

        run(args)
        return

    if args.command == "audit":
        if args.audit_command == "routing":
            from app.audit_routing import run
        elif args.audit_command == "tabs":
            from app.audit_tabs import run
        elif args.audit_command == "jobs":
            from app.audit_jobs import run
        elif args.audit_command == "forwarded":
            from app.audit_forwarded import run
        else:
            from app.audit_tokens import run

        run(args)
        return

    if args.command == "recard":
        from app.recard_cli import run as run_recard

        run_recard(args)
        return
    if args.command == "subscriptions":
        from app.subscriptions_cli import run as run_subscriptions

        run_subscriptions(args)
        return

    if args.command == "reauth-auto" or (args.command == "reauth" and args.auto):
        from app.reauth_auto_cli import run as run_auto
        from app.reauth_auto_cli import run_reauth_auto

        (run_auto if args.command == "reauth-auto" else run_reauth_auto)(args)
        return
    if args.command in {"profiles", "reauth"}:
        from app.profiles_cli import run_profiles, run_reauth

        (run_profiles if args.command == "profiles" else run_reauth)(args)
        return

    if args.command == "add-account":
        from app.add_account_cli import run as run_add_account

        run_add_account(args)
        return
    if args.command == "solo":
        from app.solo_cli import run as run_solo

        run_solo(args)
        return
    if args.command == "retention":
        from app.retention_cli import run as run_retention

        run_retention(args)
        return
    if args.command == "latency":
        from app.latency_cli import run as run_latency

        run_latency(args)
        return

    if args.command == "throttle":
        _run_throttle(args)
        return

    if args.command == "codex-sessions":
        if args.codex_sessions_command == "retag":
            _run_codex_sessions_retag(args)
            return
        raise SystemExit("codex-sessions requires a subcommand")

    if args.command in {"status", "accounts"}:
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            raise SystemExit("--timeout must be finite and greater than zero.")
        from app.status_cli import run

        run(args)
        return

    if args.command == "resets":
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            raise SystemExit("--timeout must be finite and greater than zero.")
        from app.reset_cli import run

        run(args)
        return

    if bool(args.ssl_certfile) ^ bool(args.ssl_keyfile):
        raise SystemExit("Both --ssl-certfile and --ssl-keyfile must be provided together.")

    from app.core.startup import WEBSOCKET_BACKEND

    port = _parse_server_port(args.port)
    timeout_keep_alive = _parse_server_timeout_keep_alive(args.timeout_keep_alive)
    timeout_graceful_shutdown = _parse_server_timeout_graceful_shutdown(args.timeout_graceful_shutdown)
    os.environ["PORT"] = str(port)

    _configure_logging()
    _load_uvicorn().run(
        "app.main:app",
        host=args.host,
        port=port,
        ssl_certfile=args.ssl_certfile,
        ssl_keyfile=args.ssl_keyfile,
        timeout_keep_alive=timeout_keep_alive,
        timeout_graceful_shutdown=timeout_graceful_shutdown,
        ws_ping_interval=20.0,
        ws_ping_timeout=None,
        ws_per_message_deflate=False,
        ws=WEBSOCKET_BACKEND,
        log_config=None,
        proxy_headers=False,
    )


def _load_uvicorn():
    import uvicorn

    return uvicorn


def _configure_logging() -> "LogConfig":
    from app.core.runtime_logging import configure_runtime_logging

    return configure_runtime_logging()


def _parse_server_port(raw_port: str) -> int:
    try:
        return int(raw_port)
    except ValueError as exc:
        raise SystemExit(f"--port/PORT must be an integer, got {raw_port!r}.") from exc


def _parse_server_timeout_keep_alive(raw_timeout: str) -> int:
    try:
        return int(raw_timeout)
    except ValueError as exc:
        message = f"--timeout-keep-alive/UVICORN_TIMEOUT_KEEP_ALIVE must be an integer, got {raw_timeout!r}."
        raise SystemExit(message) from exc


def _parse_server_timeout_graceful_shutdown(raw_timeout: str) -> int:
    try:
        return int(raw_timeout)
    except ValueError as exc:
        message = (
            f"--timeout-graceful-shutdown/UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN must be an integer, got {raw_timeout!r}."
        )
        raise SystemExit(message) from exc


def _run_throttle(args: argparse.Namespace) -> None:
    from app.core import upload_throttle

    if args.all and args.mode != "off":
        raise SystemExit("--all requires throttle off")
    if args.mode in {"on", "off"}:
        rate = None
        if args.rate_mbps is not None:
            rate = args.rate_mbps * 1_000_000
            if not upload_throttle.valid_rate(rate):
                raise SystemExit("--rate-mbps must be between 0.065 and 1000.")
        upload_throttle.write_state(
            enabled=args.mode == "on",
            bytes_per_sec=rate,
            owner=args.owner,
            reason=args.reason,
            clear_all=args.all,
            yields_to=args.yields_to,
        )
    enabled, rate = upload_throttle.read_state()
    state = "on" if enabled else "off"
    print(f"upload throttle {state}: {rate / 1_000_000:.2f} MB/s ({rate * 8 / 1_000_000:.1f} Mbps) cap")
    print(f"state file {upload_throttle.state_path()} (the running service re-reads it within a second)")
    print("applies to bulk transfers only; model API traffic is never paced")
    for owner, hold in upload_throttle.read_policy()["holds"].items():
        line = f"  hold {owner}: {hold['bytes_per_sec'] / 1_000_000:.2f} MB/s since {hold['since']} {hold['reason']}"
        yields_to = hold.get("yields_to")
        if isinstance(yields_to, str) and yields_to:
            line += f" (yields to {yields_to})"
        print(line)


def _run_codex_sessions_retag(args: argparse.Namespace) -> None:
    import sqlite3

    from app.codex_sessions_retag import default_codex_home

    codex_home = args.codex_home or default_codex_home()
    if not args.dry_run:
        _confirm_retag_write(args.yes)

    try:
        result = retag_codex_sessions(
            codex_home=codex_home,
            source_provider=args.source_provider,
            target_provider=args.target_provider,
            dry_run=args.dry_run,
            progress_logger=lambda message: print(message, flush=True),
        )
    except sqlite3.OperationalError as exc:
        message = str(exc)
        if "locked" in message.casefold():
            message = (
                f"{message}\n"
                "Close Codex/Codex CLI and retry. The state_*.sqlite database can be locked while Codex is running."
            )
        raise SystemExit(message) from exc
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    except OSError as exc:
        raise SystemExit(f"Unable to read or write Codex session files: {exc}") from exc

    _print_retag_summary(result)


def retag_codex_sessions(**kwargs) -> "RetagResult":

    from app.codex_sessions_retag import retag_codex_sessions as implementation

    return implementation(**kwargs)


def _confirm_retag_write(yes: bool) -> None:
    warning = (
        "This command rewrites Codex session metadata, including state_*.sqlite when present.\n"
        "Close Codex/Codex CLI before continuing to avoid SQLite locks or stale writes."
    )
    print(warning, file=sys.stderr)
    if yes:
        return
    if not sys.stdin.isatty():
        raise SystemExit("Refusing to write without --yes in a non-interactive shell.")
    answer = input("Continue? [y/N] ").strip().casefold()
    if answer not in {"y", "yes"}:
        raise SystemExit("Aborted.")


def _print_retag_summary(result: "RetagResult") -> None:
    action = "Would update" if result.dry_run else "Updated"
    methods = ", ".join(result.methods_used) if result.methods_used else "none"
    print("")
    print("Codex session retag summary")
    print(f"- Codex home: {result.codex_home}")
    print(f"- Methods used: {methods}")
    print(f"- JSONL files scanned: {result.jsonl_files_scanned}")
    print(f"- JSONL files matched: {result.jsonl_files_matched}")
    print(f"- SQLite DBs scanned: {result.sqlite_dbs_scanned}")
    print(f"- SQLite DBs matched: {result.sqlite_dbs_matched}")
    print(f"- {action} JSONL files: {result.jsonl_files_matched if result.dry_run else result.jsonl_files_updated}")
    print(f"- {action} SQLite rows: {result.sqlite_rows_matched if result.dry_run else result.sqlite_rows_updated}")
    if result.backup_path is not None:
        print(f"- Backup: {result.backup_path}")


if __name__ == "__main__":
    main()
