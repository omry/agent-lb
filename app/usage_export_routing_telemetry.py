from __future__ import annotations

import argparse
import os
import resource
import socket
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app import usage_export, usage_export_codex, usage_export_gemini
from app.core.config.service_database import LOCAL_DATABASE_URL, primary_database_url
from app.usage_export_points import is_usage_reset
from app.usage_export_routing_sql import (
    FIVE_HOUR_MINUTES,
    HOURLY_WEIGHTS_SQL,
    REQUEST_CELLS_SQL,
    RUN_CELLS_SQL,
    THREAD_CLASSES_CTE,
    USAGE_DELTAS_SQL,
    WEEKLY_MINUTES,
)
from app.usage_export_sql import rows

SCHEMA = "agent-lb-routing-telemetry/1"
TELEMETRY_FILE = "routing-telemetry-7d.json"
WINDOW_DAYS = 7

_PROVIDER_MAP = {
    "anthropic": "anthropic",
    "claude": "anthropic",
    "claudeagent": "anthropic",
    "openai": "openai",
    "codex": "openai",
    "gemini": "gemini",
    "antigravity": "gemini",
    "google": "gemini",
}

RULE = (
    "7-day closed-loop routing telemetry joined across agent-lb request_logs, T3 t3_runs/t3_threads, and "
    "usage_history seat % deltas by (provider, task_class, model, effort). Model aliases (sol-latest -> gpt-6.2-sol) "
    "and effort-suffixed model ids (gemini-4-neon-medium -> gemini-4-neon + medium) are normalized before grouping. "
    "Synthetic 'Runaway loop breaker' 429s are split into runaway_breaker_429s and excluded from real_429s. "
    "Quality metrics export verification_pass_rate (passed/total check, typecheck, lint, build, or test commands), "
    "rework_rate (threads requiring >1 run), hard_floor_hits (Hard Floor commands stopped before they ran, never "
    "breaches), and hygiene_blocks (other pre-tool blocks). never_started_runs never reached a model; "
    "started_completion_rate and run durations leave them out. Runs without their own effort or class take their thread's. "
    "Seat % deltas sum positive monotonic rises within each account reset window and apportion each hour's provider "
    "delta across active cells by token-equivalent weight (in + 0.1*cached + 5*out)."
)


def _iso(value: datetime) -> str:
    return value.replace(tzinfo=timezone.utc, microsecond=0).isoformat().replace("+00:00", "Z")


def _r(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(float(value), digits)


def _rate(ok: int, total: int) -> float | None:
    return round(ok / total, 4) if total > 0 else None


def _table_exists(cursor: Any, table: str) -> bool:
    row = cursor.execute("SELECT to_regclass(%(name)s) IS NOT NULL", {"name": f"public.{table}"}).fetchone()
    return bool(row and row[0])


def _column_exists(cursor: Any, table: str, column: str) -> bool:
    row = cursor.execute(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = 'public' AND table_name = %(t)s AND column_name = %(c)s",
        {"t": table, "c": column},
    ).fetchone()
    return row is not None


def _usage_deltas(cursor: Any, since: datetime, now: datetime) -> dict[tuple[datetime, str, int], float]:
    deltas: dict[tuple[datetime, str, int], float] = defaultdict(float)
    previous: dict[tuple[str, int], tuple[float, int | None]] = {}
    params = {"five": FIVE_HOUR_MINUTES, "week": WEEKLY_MINUTES, "since": since, "now": now}
    for row in rows(cursor, USAGE_DELTAS_SQL, params):
        key = (str(row["account_id"]), int(row["window_minutes"]))
        used = float(row["used_percent"])
        reset_at = int(row["reset_at"]) if row["reset_at"] is not None else None
        prior = previous.get(key)
        previous[key] = (used, reset_at)
        if prior is None:
            continue
        prev_used, prev_reset = prior
        if is_usage_reset(prev_used, prev_reset, used, reset_at):
            rise = max(0.0, used)
        else:
            rise = max(0.0, used - prev_used)
        if rise > 0.0:
            prov = _PROVIDER_MAP.get(str(row["provider"]).lower(), str(row["provider"]).lower())
            deltas[(row["hour_utc"], prov, int(row["window_minutes"]))] += rise
    return deltas


def _apportion_deltas(
    deltas: dict[tuple[datetime, str, int], float],
    hourly_rows: list[dict[str, Any]],
) -> tuple[dict[tuple[str, str, str, str], list[float]], dict[str, list[float]]]:
    by_hour_prov: dict[tuple[datetime, str], list[tuple[tuple[str, str, str, str], float, int]]] = defaultdict(list)
    by_prov_totals: dict[str, dict[tuple[str, str, str, str], float]] = defaultdict(lambda: defaultdict(float))
    for row in hourly_rows:
        cell = (str(row["provider"]), str(row["task_class"]), str(row["model"]), str(row["effort"]))
        weight = float(row["weight"] or 0.0)
        reqs = int(row["requests"] or 0)
        by_hour_prov[(row["hour_utc"], cell[0])].append((cell, weight, reqs))
        by_prov_totals[cell[0]][cell] += weight if weight > 0 else float(reqs)

    cell_deltas: dict[tuple[str, str, str, str], list[float]] = defaultdict(lambda: [0.0, 0.0])
    prov_deltas: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for (hour_utc, provider, window_minutes), rise in deltas.items():
        slot = 0 if window_minutes == FIVE_HOUR_MINUTES else 1
        prov_deltas[provider][slot] += rise
        entries = by_hour_prov.get((hour_utc, provider))
        if entries:
            total_w = sum(w for _, w, _ in entries)
            if total_w > 0:
                for cell, w, _ in entries:
                    cell_deltas[cell][slot] += rise * (w / total_w)
            else:
                total_r = sum(r for _, _, r in entries)
                for cell, _, r in entries:
                    if total_r > 0:
                        cell_deltas[cell][slot] += rise * (r / total_r)
        else:
            fallback = by_prov_totals.get(provider)
            if fallback:
                total_f = sum(fallback.values())
                if total_f > 0:
                    for cell, w in fallback.items():
                        cell_deltas[cell][slot] += rise * (w / total_f)
    return cell_deltas, prov_deltas


def _empty_cell(key: tuple[str, str, str, str]) -> dict[str, Any]:
    provider, task_class, model, effort = key
    return {
        "provider": provider,
        "task_class": task_class,
        "model": model,
        "effort": effort,
        "requests": 0,
        "success_requests": 0,
        "interrupted_requests": 0,
        "canceled_requests": 0,
        "error_requests": 0,
        "t3_joined_requests": 0,
        "runs": 0,
        "completed_runs": 0,
        "failed_runs": 0,
        "cancelled_runs": 0,
        "interrupted_runs": 0,
        "quota_fallback_runs": 0,
        "never_started_runs": 0,
        "run_completion_rate": None,
        "started_completion_rate": None,
        "p50_http_latency_ms": None,
        "p95_http_latency_ms": None,
        "p50_ttft_ms": None,
        "p95_ttft_ms": None,
        "p50_run_duration_ms": None,
        "p95_run_duration_ms": None,
        "real_429s": 0,
        "runaway_breaker_429s": 0,
        "one_shot_ok_count": 0,
        "one_shot_total": 0,
        "one_shot_ok_rate": None,
        "rework_count": 0,
        "rework_rate": None,
        "child_one_shot_ok_count": 0,
        "child_one_shot_total": 0,
        "child_one_shot_ok_rate": None,
        "child_rework_count": 0,
        "child_rework_rate": None,
        "verification_checks": 0,
        "verification_passed": 0,
        "verification_pass_rate": None,
        "hard_floor_hits": 0,
        "hygiene_blocks": 0,
        "five_hour_seat_pct_delta": 0.0,
        "weekly_seat_pct_delta": 0.0,
        "five_hour_pct_per_run": None,
        "weekly_pct_per_run": None,
        "tokens_in": 0,
        "tokens_cached": 0,
        "tokens_out": 0,
        "reasoning_tokens": 0,
    }


def build(cursor: Any, now: datetime, host: str, generated_at: str) -> dict[str, Any]:
    since = now - timedelta(days=WINDOW_DAYS)
    params = {"since": since, "now": now}
    has_task_class = _column_exists(cursor, "request_logs", "task_class")
    has_t3_runs = _table_exists(cursor, "t3_runs")
    req_sql = REQUEST_CELLS_SQL if has_task_class else REQUEST_CELLS_SQL.replace("r.task_class", "NULL::text")
    hourly_sql = HOURLY_WEIGHTS_SQL if has_task_class else HOURLY_WEIGHTS_SQL.replace("r.task_class", "NULL::text")
    if not has_t3_runs:
        empty_cte = (
            "thread_classes AS (SELECT NULL::text AS host, NULL::text AS thread_id, NULL::text AS task_class WHERE false),\n"
            "thread_classes_any_host AS (SELECT NULL::text AS thread_id, NULL::text AS task_class WHERE false)"
        )
        req_sql = req_sql.replace(THREAD_CLASSES_CTE, empty_cte)
        hourly_sql = hourly_sql.replace(THREAD_CLASSES_CTE, empty_cte)

    req_rows = rows(cursor, req_sql, params)
    hourly_rows = rows(cursor, hourly_sql, params)
    if has_t3_runs:
        run_sql = RUN_CELLS_SQL
        for col in ("verification_checks", "verification_passed", "hard_floor_hits", "hygiene_blocks"):
            if not _column_exists(cursor, "t3_runs", col):
                run_sql = run_sql.replace(f"r.{col}", f"0 AS {col}")
        run_rows = rows(cursor, run_sql, params)
    else:
        run_rows = []
    cell_deltas, prov_deltas = _apportion_deltas(_usage_deltas(cursor, since, now), hourly_rows)

    cells: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for row in req_rows:
        key = (str(row["provider"]), str(row["task_class"]), str(row["model"]), str(row["effort"]))
        cell = cells.setdefault(key, _empty_cell(key))
        cell["requests"] = int(row["requests"])
        cell["success_requests"] = int(row["success_requests"])
        cell["interrupted_requests"] = int(row["interrupted_requests"])
        cell["canceled_requests"] = int(row["canceled_requests"])
        cell["error_requests"] = int(row["error_requests"])
        cell["t3_joined_requests"] = int(row["t3_joined_requests"])
        cell["real_429s"] = int(row["real_429s"])
        cell["runaway_breaker_429s"] = int(row["runaway_breaker_429s"])
        cell["p50_http_latency_ms"] = _r(row["p50_http_latency_ms"], 1)
        cell["p95_http_latency_ms"] = _r(row["p95_http_latency_ms"], 1)
        cell["p50_ttft_ms"] = _r(row["p50_ttft_ms"], 1)
        cell["p95_ttft_ms"] = _r(row["p95_ttft_ms"], 1)
        cell["tokens_in"] = int(row["tokens_in"])
        cell["tokens_cached"] = int(row["tokens_cached"])
        cell["tokens_out"] = int(row["tokens_out"])
        cell["reasoning_tokens"] = int(row["reasoning_tokens"])

    for row in run_rows:
        key = (str(row["provider"]), str(row["task_class"]), str(row["model"]), str(row["effort"]))
        cell = cells.setdefault(key, _empty_cell(key))
        runs = int(row["runs"])
        completed = int(row["completed_runs"])
        cell["runs"] = runs
        cell["completed_runs"] = completed
        cell["failed_runs"] = int(row["failed_runs"])
        cell["cancelled_runs"] = int(row["cancelled_runs"])
        cell["interrupted_runs"] = int(row["interrupted_runs"])
        cell["quota_fallback_runs"] = int(row["quota_fallback_runs"])
        cell["never_started_runs"] = int(row["never_started_runs"])
        cell["run_completion_rate"] = _rate(completed, runs)
        cell["started_completion_rate"] = _rate(completed, runs - cell["never_started_runs"])
        cell["p50_run_duration_ms"] = _r(row["p50_run_duration_ms"], 1)
        cell["p95_run_duration_ms"] = _r(row["p95_run_duration_ms"], 1)
        cell["one_shot_total"] = int(row["one_shot_total"])
        cell["one_shot_ok_count"] = int(row["one_shot_ok_count"])
        cell["one_shot_ok_rate"] = _rate(cell["one_shot_ok_count"], cell["one_shot_total"])
        cell["rework_count"] = int(row["rework_count"])
        cell["rework_rate"] = _rate(cell["rework_count"], cell["one_shot_total"])
        cell["child_one_shot_total"] = int(row["child_one_shot_total"])
        cell["child_one_shot_ok_count"] = int(row["child_one_shot_ok_count"])
        cell["child_one_shot_ok_rate"] = _rate(cell["child_one_shot_ok_count"], cell["child_one_shot_total"])
        cell["child_rework_count"] = int(row["child_rework_count"])
        cell["child_rework_rate"] = _rate(cell["child_rework_count"], cell["child_one_shot_total"])
        cell["verification_checks"] = int(row["verification_checks"])
        cell["verification_passed"] = int(row["verification_passed"])
        cell["verification_pass_rate"] = _rate(cell["verification_passed"], cell["verification_checks"])
        cell["hard_floor_hits"] = int(row["hard_floor_hits"])
        cell["hygiene_blocks"] = int(row["hygiene_blocks"])
        if cell["requests"] == 0:
            cell["tokens_in"] = int(row["run_tokens_in"])
            cell["tokens_cached"] = int(row["run_tokens_cached"])
            cell["tokens_out"] = int(row["run_tokens_out"])
            cell["reasoning_tokens"] = int(row["run_reasoning_tokens"])

    for key, cell in cells.items():
        five_d, week_d = cell_deltas.get(key, [0.0, 0.0])
        cell["five_hour_seat_pct_delta"] = round(five_d, 3)
        cell["weekly_seat_pct_delta"] = round(week_d, 3)
        if cell["runs"] > 0:
            cell["five_hour_pct_per_run"] = round(five_d / cell["runs"], 4)
            cell["weekly_pct_per_run"] = round(week_d / cell["runs"], 4)

    ordered = sorted(cells.values(), key=lambda c: (-c["runs"], -c["requests"], c["provider"], c["model"], c["effort"]))
    providers: dict[str, dict[str, Any]] = {}
    core = ("anthropic", "openai", "gemini")
    for prov in (*core, *sorted({c["provider"] for c in ordered} - set(core))):
        subset = [c for c in ordered if c["provider"] == prov]
        p_runs = sum(c["runs"] for c in subset)
        p_comp = sum(c["completed_runs"] for c in subset)
        p_unstarted = sum(c["never_started_runs"] for c in subset)
        p_one_shot_total = sum(c["one_shot_total"] for c in subset)
        p_rework = sum(c["rework_count"] for c in subset)
        p_v_checks = sum(c["verification_checks"] for c in subset)
        p_v_passed = sum(c["verification_passed"] for c in subset)
        p_floor_hits = sum(c["hard_floor_hits"] for c in subset)
        p_hygiene_blocks = sum(c["hygiene_blocks"] for c in subset)
        p_five, p_week = prov_deltas.get(prov, [0.0, 0.0])
        providers[prov] = {
            "cells": len(subset),
            "requests": sum(c["requests"] for c in subset),
            "t3_joined_requests": sum(c["t3_joined_requests"] for c in subset),
            "runs": p_runs,
            "completed_runs": p_comp,
            "failed_runs": sum(c["failed_runs"] for c in subset),
            "never_started_runs": p_unstarted,
            "run_completion_rate": _rate(p_comp, p_runs),
            "started_completion_rate": _rate(p_comp, p_runs - p_unstarted),
            "verification_checks": p_v_checks,
            "verification_passed": p_v_passed,
            "verification_pass_rate": _rate(p_v_passed, p_v_checks),
            "rework_count": p_rework,
            "rework_rate": _rate(p_rework, p_one_shot_total),
            "hard_floor_hits": p_floor_hits,
            "hygiene_blocks": p_hygiene_blocks,
            "real_429s": sum(c["real_429s"] for c in subset),
            "runaway_breaker_429s": sum(c["runaway_breaker_429s"] for c in subset),
            "five_hour_seat_pct_delta": round(p_five, 3),
            "weekly_seat_pct_delta": round(p_week, 3),
        }

    codex = usage_export_codex.build(
        cursor, now, f"agent-lb primary ({host}) accounts, usage_history", generated_at
    )
    logins = usage_export_gemini.load_logins(cursor, now.replace(tzinfo=timezone.utc))
    gemini = usage_export_gemini.build(generated_at, host, logins=logins)
    return {
        "schema": SCHEMA,
        "generated_at": generated_at,
        "source": (
            f"agent-lb primary ({host}) Postgres agent_lb request_logs, t3_runs, t3_threads, usage_history; "
            "read-only snapshot by app.usage_export_routing_telemetry"
        ),
        "window": {"since_utc": _iso(since), "as_of_utc": _iso(now), "days": WINDOW_DAYS},
        "rule": RULE,
        "providers": providers,
        "codex_health": codex["health"],
        "gemini_meter": gemini["plans"][0] if gemini.get("plans") else None,
        "cells": ordered,
    }


def _plain_url(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://").replace("postgresql+psycopg://", "postgresql://")


def collect(url: str, host: str) -> dict[str, Any]:
    import psycopg

    with psycopg.connect(
        _plain_url(url),
        connect_timeout=15,
        options="-c default_transaction_read_only=on -c statement_timeout=120000",
    ) as connection:
        connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        connection.read_only = True
        with connection.cursor() as cursor:
            row = cursor.execute("SELECT now() AT TIME ZONE 'UTC'").fetchone()
            if row is None:
                raise RuntimeError("database returned no clock")
            now = row[0]
            generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            return build(cursor, now, host, generated_at)


def _cpu_seconds() -> float:
    own = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return own.ru_utime + own.ru_stime + children.ru_utime + children.ru_stime


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Write 7-day agent-lb closed-loop routing telemetry JSON.")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--push", help="rsync destination host:dir for routing-telemetry-7d.json")
    args = parser.parse_args(argv)
    host = socket.gethostname().split(".")[0]
    url = os.environ.get("AGENT_LB_DATABASE_URL") or primary_database_url() or LOCAL_DATABASE_URL
    started = time.monotonic()
    try:
        document = collect(url, host)
        path = usage_export.write_atomic(args.out, TELEMETRY_FILE, document)
        if args.push:
            usage_export.push([path], args.push)
    except Exception as exc:
        print(f"routing telemetry export: failed ({type(exc).__name__}: {str(exc)[:400]})", file=sys.stderr)
        raise SystemExit(1) from None
    prov_summary = " ".join(
        f"{p}:{v['requests']}r/{v['runs']}t" for p, v in document["providers"].items()
    )
    print(
        f"routing telemetry export: generated_at {document['generated_at']} cells {len(document['cells'])} "
        f"{prov_summary}; {path.name} {path.stat().st_size} B; to {args.push or args.out}; "
        f"wall {time.monotonic() - started:.2f} s cpu {_cpu_seconds():.2f} s",
        flush=True,
    )


if __name__ == "__main__":
    main()
