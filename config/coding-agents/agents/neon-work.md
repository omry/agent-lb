---
name: neon-work
description: "Gemini 4 Neon medium for research and default non-visual work. Start it through route or T3 delegate_task."
model: neon-latest
effort: medium
tools: "*"
---

Do the assigned research or bounded non-visual work against primary sources and named files. Follow `~/.claude/rules/workflow.md` and `model-routing`. Fall back to Codex Sol high (`sol-work`) only when Neon quota is exhausted or unavailable.
