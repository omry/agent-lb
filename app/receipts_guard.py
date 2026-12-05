from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from app.core.config.service_database import LOCAL_DATABASE_URL, primary_database_url
from app.core.thread_delivery import send


def receipt_count(url: str, minutes: int) -> int:
    import psycopg

    url = url.replace("postgresql+asyncpg://", "postgresql://").replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(
        url, connect_timeout=10, options="-c default_transaction_read_only=on -c statement_timeout=30000"
    ) as connection:
        row = connection.execute(
            "SELECT count(*) FROM request_logs WHERE requested_at >= (now() AT TIME ZONE 'UTC') - make_interval(mins => %s)",
            (minutes,),
        ).fetchone()
    return int(row[0]) if row else 0


def read_count(url: str, minutes: int, attempts: int = 3, pause: float = 30.0) -> int:
    for _ in range(attempts - 1):
        try:
            return receipt_count(url, minutes)
        except Exception:
            time.sleep(pause)
    return receipt_count(url, minutes)


def alert(target: str, sender: str, host: str, problem: str) -> int:
    text = (
        f"agent-lb receipts guard on {host}: {problem}. Token and efficiency audits read empty until this clears. "
        "Check the primary request_logs writer and this host's primary-database.url path."
    )
    try:
        result = send("factory-office" if target == "factory" else target, text, timeout=60)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"receipts guard: T3 delivery failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    if result.returncode != 0:
        print(f"receipts guard: T3 send exited {result.returncode}: {result.stderr.strip()}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Post to a lane when agent-lb receipts stop arriving.")
    parser.add_argument("--minutes", type=int, default=60)
    parser.add_argument("--to", default="factory-office")
    parser.add_argument("--from", dest="sender", default="agentlb-receipts")
    args = parser.parse_args(argv)
    host = socket.gethostname().split(".")[0]
    url = os.environ.get("AGENT_LB_DATABASE_URL") or primary_database_url() or LOCAL_DATABASE_URL
    state_path = Path.home() / ".agent-lb/receipts-guard-alert.json"
    try:
        previous = json.loads(state_path.read_text())
    except (OSError, ValueError):
        previous = None
    try:
        count = read_count(url, args.minutes)
    except Exception as exc:
        problem = f"cannot read the primary receipts database ({type(exc).__name__})"
        fingerprint = "database-unreadable"
    else:
        print(f"receipts guard: {count} receipts in the last {args.minutes} min on {host}")
        if count:
            state_path.unlink(missing_ok=True)
            return
        problem = f"0 receipts in the last {args.minutes} min"
        fingerprint = "no-receipts"
    print(f"receipts guard: {problem}", file=sys.stderr)
    if previous != fingerprint:
        if alert(args.to, args.sender, host, problem):
            raise SystemExit(1)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        temp = state_path.with_suffix(".tmp")
        temp.write_text(json.dumps(fingerprint))
        os.replace(temp, state_path)
    raise SystemExit(3)


if __name__ == "__main__":
    main()
