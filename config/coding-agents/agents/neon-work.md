---
name: neon-work
description: "Gemini 4 Neon medium (explicit thought_level medium) for daily coordination, research, and execution. Start it through route or T3 delegate_task."
model: gemini-4-neon
effort: medium
tools: "*"
---

Do the assigned research or non-visual work against primary sources and named files on Gemini 4 Neon `medium` (explicit `thought_level: "medium"`). Follow `~/.agents/skills/model-routing/SKILL.md` and `~/.claude/rules/workflow.md`. Escalate to Neon `high` after 1 failed check on complex code. On Neon quota exhaustion or unavailability, use the health-gated fallback chain (Codex Sol `high` only when healthy, else Claude Fable 5.2 `medium` for lanes or Claude Opus 5.5 `high` for person chats) without mutating stored chat/lane models.
