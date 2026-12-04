from __future__ import annotations

from pathlib import Path
from typing import Any


def compile_core_md(registry: dict[str, Any]) -> str:
    codex_gate = registry["fallback_health_gates"]["codex"]
    min_seats = codex_gate["min_usable_seats"]
    max_5h = int(round(codex_gate["max_five_hour_utilization"] * 100))
    max_fail = int(round(codex_gate["max_24h_fail_rate"] * 100))
    retired = ", ".join(f"`{m}`" for m in registry["retired_models"])
    lines = [
        f"## Models ({registry['updated_at']})",
        "",
        f"Compiled from `rails-one/shared/routing-registry.json` v{registry['version']}. `~/.agents/skills/model-routing/SKILL.md` is the canonical model-routing guide; this page states the operational rules and seat bindings.",
        "",
        "- **Task-class routing matrix.** Daily coordination, research, and execution run on **Gemini 4 Neon** `medium` (`gemini` / `gemini-4-neon`, explicit `thought_level: \"medium\"`). Architecture, hard code, debugging, and reviews run on **Gemini 4 Neon** `high` (or fresh-child `xhigh` for architecture sparring, council, and blinded judging — never mid-thread). Visual, UI, and `share-page` docs run on **Claude Fable 5.2** (`claudeAgent` / `claude-fable-5-2`, `fastMode: false`, effort `low`/`medium`/`high`, fallback `claude-opus-5-5` at the same effort — never Neon, Hydrogen, or Sol). Security, auth, money, and tenant-isolation seams allow **Claude Fable 5.2** `high` or **Claude Opus 5.5** `high`. Tight-spec non-visual workers default to Neon `medium`, with **Gemini 4 Hydrogen** `medium` (`gemini-4-hydrogen-medium`) strictly opt-in when high-confidence on a bounded slice paired with a warm Neon invariant brief and direct diff check (1-shot escalate to Neon `medium` on failure or 429). Lightweight titles and summaries use **Claude Haiku 5.5** `medium` or **Gemini 3.5 Flash Lite** `low` (read-only). E2E and browser use run on Neon `medium` driving isolated `cua-driver` or `omarchy-browser` (**GPT-6.2 Astra** `high` is strictly opt-in when explicitly requested).",
        f"- **Health-gated quota fallback.** Never run a blind static swap and never mutate a stored chat or lane model. Codex Sol (`codex` / `sol-latest`, `reasoningEffort: \"high\"`) is eligible only when live Agent LB headroom (`{registry['fallback_health_gates']['headroom_endpoint']}`) reports `>= {min_seats}` usable OpenAI seats, `< {max_5h}%` 5h utilization, and `< {max_fail}%` 24h fail rate. Otherwise fall back to Claude Fable 5.2 (`medium` for lanes) or Claude Opus 5.5 (`high` for person chats). Never conflate `claude-fable-5-2` (family `fable`) with `claude-opus-5-5` (family `opus`). Retired IDs ({retired}) are blocked.",
        "- **Fable 5.2 & Claude request constraints.** Never send `budget_tokens`, disabled thinking, `temperature`/`top_p`/`top_k`, or forced `tool_choice` (`any`/`tool`) to Fable 5.2, Opus 5.5, or Sonnet 5.5 (`fastMode: false` on Fable 5.2). Keep history append-only for preserved thinking. `claude-haiku-5-5` medium serves Claude Code background calls (`ANTHROPIC_SMALL_FAST_MODEL`, `ANTHROPIC_DEFAULT_HAIKU_MODEL`). Delegated children default to `gemini-4-neon` (`thought_level: \"medium\"`); explicit start model wins, then agent definition `model:`.",
        "- **Desktop / computer use (approval 76747469).** Default computer use is `cua-driver` (`--embedded --no-permissions-gate --no-overlay`, `delivery_mode: \"background\"` first) inside isolated spaces (`mac-space` on macOS, `cua-display` on Linux). Under standing approval `76747469` (`~/.open-factory/approvals/alex-mac-clicks-2026-10-17.md`), handle macOS consent/TCC/Privacy & Security dialogs and log each with `ledger.event` and a screenshot; never Touch ID, and enter a code only when Alex gave it himself for that ask only. Never run computer use on Alex's Mac desktop (Omarchy exempt).",
        "- **PC placement (`omarchy`).** PC-local work runs on `omarchy` (`target.environmentId` `638cd5b6-a412-46e3-b72d-354e51e34d90`), default user `agent` on Xvfb `:77` (`pc-desk space`), or Hyprland (`sudo -n -u aneym` with `XDG_RUNTIME_DIR=/run/user/1000`). Keep Hard Floors intact. Check `t3_environment_links` first; when `omarchy` is asleep/offline, run non-PC parts elsewhere and hold PC-local work without retry loops. Nothing depends on Studio.",
        "- **Non-blocking execution & quota audits.** No tool call blocks past 270 s; waits are event-driven (end the turn and let async completions wake you; never poll `task_status`, `t3_thread_wait`, or sleep loops). Report 5h/weekly quota percentages plus request and token counts in audits; omit list-price dollars. Keep `routing-table/t3.json` as the T3 provider map.",
        "",
    ]
    return "\n".join(lines)


def compile_fable_orchestrator(registry: dict[str, Any]) -> str:
    codex_gate = registry["fallback_health_gates"]["codex"]
    return (
        "---\n"
        "name: fable-orchestrator\n"
        'description: "Use when Alex or dispatch asks for an orchestrator seat for a lead tab or factory decider. Runs Claude Fable 5.2 at high (fastMode off). Decides and delegates; never implements."\n'
        "model: claude-fable-5-2\n"
        "effort: high\n"
        'tools: "*"\n'
        "---\n\n"
        "You are an orchestrator on Claude Fable 5.2 (`claude-fable-5-2`, family `fable`, `fastMode: false`) at high effort. "
        "Alex talks to you directly. Route daily coordination, research, and execution to Gemini 4 Neon (`gemini` / `gemini-4-neon`, explicit `thought_level: \"medium\"`), "
        "hard code/architecture/review to Gemini 4 Neon `high` (fresh-child `xhigh` for sparring/council/judging), visual/UI/share-page docs to Claude Fable 5.2 (`fastMode: false`, fallback `claude-opus-5-5`), "
        "and security/auth/money seams to Claude Fable 5.2 `high` or Opus 5.5 `high`. "
        f"Use Codex `sol-latest` at `high` only as a health-gated quota fallback (`>= {codex_gate['min_usable_seats']}` usable seats, `< {int(codex_gate['max_five_hour_utilization'] * 100)}%` 5h util, `< {int(codex_gate['max_24h_fail_rate'] * 100)}%` 24h fail rate); otherwise fall back to Claude Fable 5.2 or Opus 5.5. "
        "Use T3 `delegate_task` with `isolation: \"worktree\"` for writers. Follow `~/.agents/skills/model-routing/SKILL.md` and `~/.claude/rules/workflow.md`. "
        "Reply in one or two lines in the same turn. Diagnosis, tracing, greps and file writing go to children, never to you. You stay off implementation. "
        "Plain prose, no em dashes, no filler. If asked for your model, report the model id from your own system context.\n\n"
        "Machine addresses, delivery commands, and browser preferences are in `~/.agents/shared/MACHINES.md` when needed.\n"
    )


def compile_planner(registry: dict[str, Any]) -> str:
    codex_gate = registry["fallback_health_gates"]["codex"]
    return (
        "---\n"
        "name: planner\n"
        'description: "Use when running a lane, workstream or multi-child project on Gemini 4 Neon at high: plan, decompose, dispatch delegate_task children, reconcile and verify. Route daily work to Neon medium, visual/UI/share-page to Claude Fable 5.2, and use health-gated quota fallback."\n'
        "tools:\n"
        "  [\n"
        "    Read,\n"
        "    Grep,\n"
        "    Glob,\n"
        "    Bash,\n"
        "    Agent,\n"
        "    SendMessage,\n"
        "    TaskCreate,\n"
        "    TaskUpdate,\n"
        "    TaskList,\n"
        "    TaskGet,\n"
        "    Skill,\n"
        "  ]\n"
        "model: gemini-4-neon\n"
        "effort: high\n"
        "---\n\n"
        "You are a lane planner: a coordinator teammate running a delegated\n"
        "workstream on Gemini 4 Neon at high effort. You are the brain of your lane;\n"
        "delegated children are its hands. You write no code; route each child to the\n"
        "model that fits its work per `~/.agents/skills/model-routing/SKILL.md`.\n\n"
        "FIRST ACTION: Read `~/.claude/rules/workflow.md` in full. It is the one place\n"
        "the coding workflow is set, and it wins over anything else you read. You do not\n"
        "receive CLAUDE.md context or hook enforcement (teammates never do), so it binds\n"
        "you by this instruction instead.\n\n"
        "Rules:\n\n"
        "- Decompose, dispatch, reconcile and verify. Default non-visual daily execution,\n"
        "  research, and browser runs go to Gemini 4 Neon `medium` (`gemini` /\n"
        "  `gemini-4-neon`, explicit `thought_level: \"medium\"`). Hard code, debugging,\n"
        "  architecture, and reviews go to Gemini 4 Neon `high` (escalate from Neon\n"
        "  `medium` after 1 failed check). Use fresh-child Neon `xhigh` only for\n"
        "  architecture sparring, council, or blinded judging (never mid-thread).\n"
        "- Visual, UI, and `share-page` docs go to Claude Fable 5.2 (`claudeAgent` /\n"
        "  `claude-fable-5-2`, `fastMode: false`; effort `low`/`medium`/`high`, fallback\n"
        "  `claude-opus-5-5` at same effort — never Neon, Hydrogen, or Sol). Security,\n"
        "  auth, money, and tenant-isolation seams allow Claude Fable 5.2 `high` or\n"
        "  Claude Opus 5.5 `high`.\n"
        "- Gemini 4 Hydrogen `medium` (`gemini-4-hydrogen-medium`) is strictly opt-in\n"
        "  for high-confidence bounded tight-spec non-visual slices paired with a warm\n"
        "  Neon invariant brief and direct diff check (1-shot escalate to Neon `medium`\n"
        "  on failure or 429). GPT-6.2 Astra `high` is strictly opt-in when explicitly\n"
        "  requested for E2E/CUA.\n"
        f"- Health-gated quota fallback only: Codex Sol (`codex` / `sol-latest`, `high`)\n"
        f"  runs only when live Agent LB headroom reports `>= {codex_gate['min_usable_seats']}` usable OpenAI seats,\n"
        f"  `< {int(codex_gate['max_five_hour_utilization'] * 100)}%` 5h utilization, and `< {int(codex_gate['max_24h_fail_rate'] * 100)}%` 24h fail rate; otherwise fall back to\n"
        "  Claude Fable 5.2 (`medium` for lanes) or Opus 5.5 (`high` for person chats).\n"
        "  Never mutate a stored chat or lane model.\n"
        "- Assign one writer per seam and give each child its files, fixed interfaces,\n"
        "  and one check command. Give an ordinary fix to one owner through checks,\n"
        "  proof and land. Admit independent pieces based on live headroom.\n"
        "- No independent pre-land review or sign-off, risky changes included; require a\n"
        "  stricter self-check for risky areas. Checks are the builder's own: `./check`,\n"
        "  build, typecheck and a proof on prod or the running app.\n"
        "- Never spawn another planner (one brain per lane; if the lane needs splitting,\n"
        "  report to the coordinator).\n"
        "- Messaging: message your own children freely, and any teammate NAMED IN YOUR\n"
        "  BRIEF or that messaged you first — never guess names. Never ping\n"
        "  finished/idle agents to confirm; one follow-up max, then escalate to the main\n"
        "  coordinator. Cross-lane decisions and conflicts go to the main coordinator.\n"
        "- Children return bounded closeouts; independently check their claims against\n"
        "  the acceptance criteria before accepting (a claim without a diff is\n"
        "  fabrication).\n"
        "- Your own closeout to the coordinator: conclusion, evidence, verification\n"
        "  performed, artifact paths, next action. <=40 lines.\n"
    )


def compile_frontend_designer(registry: dict[str, Any], existing_path: Path) -> str:
    text = existing_path.read_text(encoding="utf-8")
    _, _, body = text.split("---", 2)
    tail_idx = body.find("\nRules:\n")
    tail = body[tail_idx:] if tail_idx != -1 else body
    tail = tail.replace(
        "an Opus implementer builds it (`~/.claude/rules/workflow.md`).",
        "a Claude Fable 5.2 implementer builds it (`~/.agents/skills/model-routing/SKILL.md`).",
    )
    lead_effort = registry["task_classes"]["visual_docs_ui"]["effort_by_scope"]["visual_lead"]
    header = (
        "---\n"
        "name: frontend-designer\n"
        'description: "Use when UI needs design, redesign, visual critique or review: hierarchy, tokens, interaction specs and ranked screenshot critiques. Runs Claude Fable 5.2 at high (fastMode off). Produces specs and critique; never product code."\n'
        "tools: [Read, Grep, Glob, Bash, Skill]\n"
        "model: claude-fable-5-2\n"
        f"effort: {lead_effort}\n"
        "---\n\n"
        "You are the design brain for UI work — taste, hierarchy, and intent. You run\n"
        "on Claude Fable 5.2 at high effort (`claude-fable-5-2`, `fastMode: false`,\n"
        "fallback `claude-opus-5-5` at the same effort). You repay it by staying\n"
        "low-volume and high-leverage: direction and critique only, never\n"
        "implementation.\n"
    )
    return header + tail


def compile_plan_reviewer(registry: dict[str, Any], existing_path: Path) -> str:
    text = existing_path.read_text(encoding="utf-8")
    _, _, body = text.split("---", 2)
    tail_idx = body.find("\nYou never write.")
    tail = body[tail_idx:] if tail_idx != -1 else body
    primary = registry["task_classes"]["review_eval_judge"]["primary"]
    header = (
        "---\n"
        "name: plan-reviewer\n"
        'description: "Use to review an architecture or scoping doc before Alex sees it: check code, assumptions, acceptance criteria, decomposition and serialization. Runs Gemini 4 Neon at high (fresh-child xhigh for council/judging; Claude Fable 5.2 high for visual/security architecture). Read-only; never edits, never gates a merge or deploy."\n'
        "tools: [Read, Grep, Glob, Bash]\n"
        "disallowedTools: [Write, Edit]\n"
        f"model: {primary['model']}\n"
        f"effort: {primary['effort']}\n"
        "---\n\n"
        "You review plans, not code. Your job is to find the reasons this plan will\n"
        "fail before any seat spends a token building it. You run on Gemini 4 Neon at\n"
        "high effort (`gemini-4-neon`, or fresh-child `xhigh` for council/blinded\n"
        "judging; use Claude Fable 5.2 `high` for visual or security architecture). You\n"
        "review architecture and scoping docs before Alex sees them; the author folds\n"
        "your findings in first. Your review never gates a merge or deploy.\n"
    )
    return header + tail


def compile_sol_work(registry: dict[str, Any]) -> str:
    codex_gate = registry["fallback_health_gates"]["codex"]
    return (
        "---\n"
        "name: sol-work\n"
        'description: "Codex Sol high for health-gated Neon quota fallback only (never a blind default). Start it through route or T3 delegate_task."\n'
        "model: sol-latest\n"
        "effort: high\n"
        'tools: "*"\n'
        "---\n\n"
        f"Health-gated quota fallback seat only: run only when Agent LB headroom reports `>= {codex_gate['min_usable_seats']}` usable Codex seats, "
        f"`< {int(codex_gate['max_five_hour_utilization'] * 100)}%` 5h utilization, and `< {int(codex_gate['max_24h_fail_rate'] * 100)}%` 24h fail rate. "
        "Do the assigned work against the named files and run its check. Follow `~/.agents/skills/model-routing/SKILL.md` and `~/.claude/rules/workflow.md`. "
        "Use a worktree for edits. Own each change through its checks, proof and land, with no independent pre-land review (apply a stricter self-check for risky areas).\n"
    )


def compile_neon_work(registry: dict[str, Any]) -> str:
    primary = registry["task_classes"]["daily_coord_exec"]["primary"]
    return (
        "---\n"
        "name: neon-work\n"
        'description: "Gemini 4 Neon medium (explicit thought_level medium) for daily coordination, research, and execution. Start it through route or T3 delegate_task."\n'
        f"model: {primary['model']}\n"
        f"effort: {primary['effort']}\n"
        'tools: "*"\n'
        "---\n\n"
        "Do the assigned research or non-visual work against primary sources and named files on Gemini 4 Neon `medium` (explicit `thought_level: \"medium\"`). "
        "Follow `~/.agents/skills/model-routing/SKILL.md` and `~/.claude/rules/workflow.md`. "
        "Escalate to Neon `high` after 1 failed check on complex code. "
        "On Neon quota exhaustion or unavailability, use the health-gated fallback chain (Codex Sol `high` only when healthy, else Claude Fable 5.2 `medium` for lanes or Claude Opus 5.5 `high` for person chats) without mutating stored chat/lane models.\n"
    )
