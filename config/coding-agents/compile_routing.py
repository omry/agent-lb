#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

CODING_AGENTS_DIR = Path(__file__).resolve().parent
if str(CODING_AGENTS_DIR) not in sys.path:
    sys.path.insert(0, str(CODING_AGENTS_DIR))

from compile_routing_docs import (  # type: ignore[missing-import]
    compile_core_md,
    compile_fable_orchestrator,
    compile_frontend_designer,
    compile_neon_work,
    compile_plan_reviewer,
    compile_planner,
    compile_sol_work,
)

DEFAULT_REGISTRY = Path.home() / "repos" / "rails-one" / "shared" / "routing-registry.json"

_ALIAS_BY_MODEL_ID = {
    "gemini-4-neon": "neon-latest",
    "gemini-4-hydrogen": "hydrogen-latest",
    "claude-fable-5-2": "fable-latest",
    "claude-opus-5-5": "opus-latest",
    "claude-haiku-5-5": "haiku-latest",
    "gemini-3.5-flash-lite": "flash-lite-latest",
    "sol-latest": "sol-latest",
    "gpt-6.2-astra": "astra-latest",
}

_PINNED_BY_MODEL_ID = {
    "gemini-4-neon": "gemini-4-neon",
    "gemini-4-hydrogen": "gemini-4-hydrogen-medium",
    "claude-fable-5-2": "claude-fable-5-2",
    "claude-opus-5-5": "claude-opus-5-5",
    "claude-haiku-5-5": "claude-haiku-5-5",
    "gemini-3.5-flash-lite": "gemini-3.5-flash-lite",
    "sol-latest": "gpt-6.2-sol",
    "gpt-6.2-astra": "gpt-6.2-astra",
}

_VENDOR_MAP = {"gemini": "google", "anthropic": "anthropic", "openai": "openai"}


def _load_registry(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    for key in ("models", "retired_models", "lane_policy", "task_classes", "fallback_health_gates", "invariants"):
        if key not in data:
            raise ValueError(f"routing registry missing required key: {key}")
    return data


def _alias_for(model_id: str) -> str:
    return _ALIAS_BY_MODEL_ID.get(model_id, model_id)


def _vendor_for(registry: dict[str, Any], model_id: str) -> str:
    spec = registry["models"].get(model_id, {})
    return _VENDOR_MAP.get(str(spec.get("provider", "")), str(spec.get("provider", "anthropic")))


def _t3_options(registry: dict[str, Any], model_id: str, effort: str) -> list[dict[str, Any]]:
    spec = registry["models"][model_id]
    provider = spec["t3_provider"]
    if provider == "gemini":
        return [{"id": "thought_level", "value": effort}]
    if provider == "codex":
        return [{"id": "reasoningEffort", "value": effort}]
    options: list[dict[str, Any]] = [{"id": "effort", "value": effort}]
    if "fast_mode" in spec:
        options.append({"id": "fastMode", "value": bool(spec["fast_mode"])})
    return options


def compile_models(registry: dict[str, Any], existing_path: Path) -> str:
    existing = json.loads(existing_path.read_text(encoding="utf-8")) if existing_path.is_file() else {}
    aliases: dict[str, Any] = dict(existing.get("aliases") or {})
    for model_id, spec in registry["models"].items():
        alias = _alias_for(model_id)
        entry: dict[str, Any] = {
            "vendor": _VENDOR_MAP.get(spec["provider"], spec["provider"]),
            "family": spec["family"],
            "pinned": _PINNED_BY_MODEL_ID.get(model_id, model_id),
        }
        if spec["provider"] == "anthropic":
            entry["harness"] = spec["family"]
        if model_id == "claude-fable-5-2":
            entry["fallback"] = "opus-latest"
        aliases[alias] = entry
    retired = list(existing.get("retired") or [])
    for retired_id in registry["retired_models"]:
        if retired_id not in retired:
            retired.append(retired_id)
    document = {
        "aliases": aliases,
        "retired": retired,
        "blocked": list(existing.get("blocked") or []),
        "off_default": list(existing.get("off_default") or []),
        "older_allowed": dict(existing.get("older_allowed") or {}),
    }
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def compile_seats(registry: dict[str, Any], existing_path: Path) -> str:
    existing = json.loads(existing_path.read_text(encoding="utf-8")) if existing_path.is_file() else {}
    seats: dict[str, Any] = dict(existing.get("seats") or {})
    tc = registry["task_classes"]
    seats.update(
        {
            "planner": {
                "vendor": _vendor_for(registry, tc["architecture_planning"]["primary"]["model"]),
                "box": None,
                "model": _alias_for(tc["architecture_planning"]["primary"]["model"]),
                "effort": tc["architecture_planning"]["primary"]["effort"],
            },
            "plan-reviewer": {
                "vendor": _vendor_for(registry, tc["review_eval_judge"]["primary"]["model"]),
                "box": None,
                "model": _alias_for(tc["review_eval_judge"]["primary"]["model"]),
                "effort": tc["review_eval_judge"]["primary"]["effort"],
            },
            "fable-orchestrator": {
                "vendor": _vendor_for(registry, "claude-fable-5-2"),
                "box": None,
                "model": _alias_for("claude-fable-5-2"),
                "effort": tc["visual_docs_ui"]["effort_by_scope"]["visual_lead"],
            },
            "frontend-designer": {
                "vendor": _vendor_for(registry, tc["visual_docs_ui"]["primary"]["model"]),
                "box": None,
                "model": _alias_for(tc["visual_docs_ui"]["primary"]["model"]),
                "effort": tc["visual_docs_ui"]["effort_by_scope"]["visual_lead"],
            },
            "sol-work": {
                "vendor": _vendor_for(registry, tc["quota_fallback"]["primary"]["model"]),
                "box": {"adapter": "codex"},
                "model": _alias_for(tc["quota_fallback"]["primary"]["model"]),
                "effort": tc["quota_fallback"]["primary"]["effort"],
            },
            "astra-e2e": {
                "vendor": _vendor_for(registry, "gpt-6.2-astra"),
                "box": {"adapter": "codex"},
                "model": _alias_for("gpt-6.2-astra"),
                "effort": registry["models"]["gpt-6.2-astra"]["default_effort"],
            },
            "neon-work": {
                "vendor": _vendor_for(registry, tc["daily_coord_exec"]["primary"]["model"]),
                "box": None,
                "model": _alias_for(tc["daily_coord_exec"]["primary"]["model"]),
                "effort": tc["daily_coord_exec"]["primary"]["effort"],
            },
        }
    )
    document = {
        "background_model": _alias_for(tc["lightweight_meta"]["primary"]["model"]),
        "autocompact_window": existing.get("autocompact_window") or {"tab": 400000, "lane": 180000, "box": 400000},
        "seats": seats,
    }
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def compile_standards(registry: dict[str, Any], existing_path: Path) -> str:
    existing = json.loads(existing_path.read_text(encoding="utf-8")) if existing_path.is_file() else {}
    standards: dict[str, Any] = dict(existing.get("standards") or {})
    tc = registry["task_classes"]
    src = f"Compiled from rails-one/shared/routing-registry.json v{registry['version']} ({registry['updated_at']})."
    specs = (
        ("plan", "planner", "architecture_planning", "primary", "architecture", None),
        ("lane", "neon-work", "daily_coord_exec", "primary", "architecture", None),
        ("review", "plan-reviewer", "review_eval_judge", "primary", "verdict", None),
        ("design", "frontend-designer", "visual_docs_ui", "primary", "architecture", None),
        ("audit", "plan-reviewer", "review_eval_judge", "primary", "verdict", None),
        ("implement", "neon-work", "daily_coord_exec", "primary", "bounded", None),
        ("mechanical", "neon-work", "tight_spec_worker", "primary", "bounded", None),
        ("research", "neon-work", "daily_coord_exec", "primary", "bounded", None),
        ("verify", "neon-work", "hard_code_debug", "primary", "bounded", None),
        ("council", "planner", "architecture_planning", "fresh_child", "bounded", None),
        ("decide", "neon-work", "daily_coord_exec", "primary", "bounded", None),
        ("digest", "jev", "lightweight_meta", "primary", "none", None),
        ("judge", "plan-reviewer", "review_eval_judge", "fresh_child", "verdict", None),
        ("classify", "jev", "lightweight_meta", "primary", "bounded", None),
        ("e2e", "neon-work", "e2e_browser_cua", "primary", "none", None),
        ("fallback", "sol-work", "quota_fallback", "primary", "bounded", ["sol-latest", "fable-latest", "opus-latest"]),
    )
    for name, seat, cls_key, slot, authority, chain in specs:
        cls = tc[cls_key]
        target = cls[slot]
        prefix = "Fresh-child only. " if slot == "fresh_child" else ""
        entry: dict[str, Any] = {
            "seat": seat,
            "model": _alias_for(target["model"]),
            "effort": target["effort"],
            "explore": False,
            "authority": authority,
            "evidence": f"{prefix}{cls['notes']} {src}",
        }
        if chain is not None:
            entry["chain"] = chain
        standards[name] = entry
    return json.dumps({"standards": standards}, indent=2, ensure_ascii=False) + "\n"


def compile_fallback_chain(registry: dict[str, Any]) -> str:
    lp = registry["lane_policy"]
    chains: dict[str, list[dict[str, Any]]] = {}
    for lane_model in lp["models"]:
        sequence = [lane_model, *lp["fallback_order"].get(lane_model, [])]
        entries: list[dict[str, Any]] = []
        for item in sequence:
            model_id = lp["model_ids"][item]
            effort = lp["default_effort"][item]
            entries.append(
                {
                    "providerInstanceId": lp["provider"][item],
                    "model": model_id,
                    "options": _t3_options(registry, model_id, effort),
                }
            )
        chains[lane_model] = entries
    document = {
        "schema": "model-fallback-chain/1",
        "source_version": registry["version"],
        "updated_at": registry["updated_at"],
        "default_lane_model": lp["default_lane_model"],
        "default_chat_model": lp["default_chat_model"],
        "fallback_health_gates": registry["fallback_health_gates"],
        "chains": chains,
    }
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def _is_hydrogen(value: object) -> bool:
    return isinstance(value, str) and "hydrogen" in value.lower()


def _assert_hydrogen_opt_in(
    registry: dict[str, Any],
    outputs: dict[Path, str],
    target_dir: Path,
) -> None:
    violations: list[str] = []
    lp = registry.get("lane_policy") or {}
    for field in ("default_lane_model", "default_chat_model"):
        if _is_hydrogen(lp.get(field)):
            violations.append(f"lane_policy.{field}={lp.get(field)}")
    for cls_name, spec in (registry.get("task_classes") or {}).items():
        primary = (spec or {}).get("primary") or {}
        if _is_hydrogen(primary.get("model")):
            violations.append(f"task_classes.{cls_name}.primary.model={primary.get('model')}")
    seats_doc = json.loads(outputs[target_dir / "routing-table/seats.json"])
    if _is_hydrogen(seats_doc.get("background_model")):
        violations.append(f"seats.background_model={seats_doc.get('background_model')}")
    for seat_name, seat in (seats_doc.get("seats") or {}).items():
        if _is_hydrogen((seat or {}).get("model")):
            violations.append(f"seats.{seat_name}.model={seat.get('model')}")
    standards_doc = json.loads(outputs[target_dir / "routing-table/standards.json"])
    for std_name, std in (standards_doc.get("standards") or {}).items():
        if _is_hydrogen((std or {}).get("model")):
            violations.append(f"standards.{std_name}.model={std.get('model')}")
    classes_path = target_dir / "routing-table/classes.json"
    if classes_path.is_file():
        classes_doc = json.loads(classes_path.read_text(encoding="utf-8"))
        if _is_hydrogen(classes_doc.get("implement_default")):
            violations.append(f"classes.implement_default={classes_doc.get('implement_default')}")
        for cls_name, spec in (classes_doc.get("classes") or {}).items():
            for idx, entry in enumerate((spec or {}).get("chain") or []):
                if _is_hydrogen((entry or {}).get("model")) or _is_hydrogen((entry or {}).get("seat")):
                    violations.append(f"classes.{cls_name}.chain[{idx}]={entry}")
    for agent_path in sorted((target_dir / "agents").glob("*.md")):
        content = outputs.get(agent_path)
        if content is None:
            content = agent_path.read_text(encoding="utf-8")
        if content.startswith("---\n"):
            frontmatter = content.split("\n---\n", 1)[0]
            for line in frontmatter.splitlines():
                if line.startswith("model:") and _is_hydrogen(line.split(":", 1)[1]):
                    violations.append(f"agents/{agent_path.name}:{line.strip()}")
    if violations:
        raise ValueError("Gemini 4 Hydrogen must stay strictly opt-in, never a default: " + ", ".join(violations))


def compile_all(registry_path: Path, target_dir: Path, check_only: bool) -> int:
    registry = _load_registry(registry_path)
    outputs = {
        target_dir / "routing-table/models.json": compile_models(registry, target_dir / "routing-table/models.json"),
        target_dir / "routing-table/seats.json": compile_seats(registry, target_dir / "routing-table/seats.json"),
        target_dir / "routing-table/standards.json": compile_standards(
            registry, target_dir / "routing-table/standards.json"
        ),
        target_dir / "model-fallback-chain.json": compile_fallback_chain(registry),
        target_dir / "routing/core.md": compile_core_md(registry),
        target_dir / "agents/fable-orchestrator.md": compile_fable_orchestrator(registry),
        target_dir / "agents/planner.md": compile_planner(registry),
        target_dir / "agents/frontend-designer.md": compile_frontend_designer(
            registry, target_dir / "agents/frontend-designer.md"
        ),
        target_dir / "agents/plan-reviewer.md": compile_plan_reviewer(
            registry, target_dir / "agents/plan-reviewer.md"
        ),
        target_dir / "agents/sol-work.md": compile_sol_work(registry),
        target_dir / "agents/neon-work.md": compile_neon_work(registry),
    }
    _assert_hydrogen_opt_in(registry, outputs, target_dir)
    drifted: list[Path] = []
    for path, content in outputs.items():
        current = path.read_text(encoding="utf-8") if path.is_file() else None
        if current != content:
            drifted.append(path)
            if not check_only:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
                print(f"compiled {path.relative_to(target_dir)}")
    if check_only:
        if drifted:
            for path in drifted:
                print(f"drift: {path.relative_to(target_dir)}", file=sys.stderr)
            return 1
        print("routing artifacts up to date")
        return 0
    if not drifted:
        print("routing artifacts already converged")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compile agent-lb coding-agents routing artifacts from SSOT registry.")
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--out", type=Path, default=CODING_AGENTS_DIR)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    return compile_all(args.registry, args.out, args.check)


if __name__ == "__main__":
    raise SystemExit(main())
