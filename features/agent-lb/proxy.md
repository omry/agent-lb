---
id: proxy
product: agent-lb
owner: weekend-finish
status: live
covers: ["route:/api/anthropic/session-route", "route:/api/codex/usage", "route:/backend-api/codex/agent-identities/jwks", "route:/backend-api/codex/alpha/search", "route:/backend-api/codex/analytics-events/events", "route:/backend-api/codex/memories/trace_summarize", "route:/backend-api/codex/models", "route:/backend-api/codex/opportunistic/admission", "route:/backend-api/codex/realtime/calls", "route:/backend-api/codex/responses", "route:/backend-api/codex/responses/compact", "route:/backend-api/codex/safety/arc", "route:/backend-api/codex/thread/goal/clear", "route:/backend-api/codex/thread/goal/get", "route:/backend-api/codex/thread/goal/set", "route:/backend-api/files", "route:/backend-api/transcribe", "route:/backend-api/wham/agent-identities/jwks", "route:/internal/bridge/responses", "route:/v1/audio/transcriptions", "route:/v1/ccgpt/messages", "route:/v1/ccgpt/messages/count_tokens", "route:/v1/chat/completions", "route:/v1/images/edits", "route:/v1/images/generations", "route:/v1/images/variations", "route:/v1/messages", "route:/v1/messages/count_tokens", "route:/v1/models", "route:/v1/responses", "route:/v1/responses/compact", "route:/v1/usage", "route:/v1/warmup", "route:/v1beta/models"]
paths: ["features/agent-lb/proxy.md"]
proofs:
  - {"id": "provider-response", "kind": "journey", "cmd": "python3 scripts/test-identity/journeys.py provider-response", "timeout_s": 90, "side_effects": ["network", "writes-test-data"], "floor": false}
unmapped:
  - {"path": "app/modules/proxy/api.py", "date": "2026-10-18", "reason": "dynamic route template /api/frame/{path:path} is unclassifiable"}
  - {"path": "app/modules/proxy/api.py", "date": "2026-10-18", "reason": "dynamic route template /backend-api/files/{file_id}/uploaded is unclassifiable"}
  - {"path": "app/modules/proxy/api.py", "date": "2026-10-18", "reason": "dynamic route template /v1/warmup/{mode} is unclassifiable"}
  - {"path": "app/modules/proxy/gemini_routes.py", "date": "2026-11-20", "reason": "dynamic route template /v1beta/models/{name} is unclassifiable"}
  - {"path": "app/modules/proxy/gemini_routes.py", "date": "2026-11-20", "reason": "dynamic route template /v1beta/models/{target} is unclassifiable"}
---
# Proxy

## Sub-features
HTTP route handlers defined in `app/modules/proxy/api.py`.

## How to get to it
Run agent-lb and call its HTTP routes.

## Driving it
Use an HTTP client with the required credentials for the route.

## Gotchas
The inventory derives literal routes from source decorators. Router prefixes are represented by endpoint templates in this file.
`/api/codex/usage` answers `chatgpt-account-id: agent-lb-pool` with pooled usage for keyless trusted clients; `scripts/codex-pool-identity` sets that up for a Codex home with no login (T3 Code's usage page).
`/v1beta` speaks the Gemini API for team keys (`Authorization: Bearer` or `x-goog-api-key`): it lists Gemini 4 Neon and its effort ids and streams `generateContent` through a gemini account. The upstream is Google Code Assist (`v1internal:streamGenerateContent`) on the gemini account's own sign-in: each body is wrapped as `{model, project, user_prompt_id, request}` with the account's Code Assist project (looked up and stored on first use) the model from `AGENT_LB_GEMINI_CODE_ASSIST_MODEL` (default `gemini-4-neon`) plus the effort suffix (`gemini-4-neon-high` and so on, the ids Code Assist lists), and the Antigravity CLI 1.5.12 User-Agent, which Code Assist needs before it lists or serves Neon; each streamed `response` is unwrapped back into a plain Gemini chunk. `AGENT_LB_GEMINI_CODE_ASSIST_BASE_URL` points it at another host; `AGENT_LB_GEMINI_UPSTREAM=fake` swaps the upstream for a local fake; without a gemini account every call answers a Gemini-shaped `no_gemini_account` error. Gemini accounts never leave this instance through federation. Antigravity's checkpoint summary request drops its oldest turns and leads with a synthetic `Continue`, which misses the cached prefix and re-pays the whole history uncached; the gateway keeps the last request per model and `labels.cascade_id` in memory (192 MiB, 1 h) and, when the summary's remaining turns are an exact suffix of that request with the same system instruction and tools, puts the dropped turns back so the request extends the cached prefix (`app/modules/proxy/gemini_checkpoint.py`); any mismatch passes the request through unchanged. Before that, each Antigravity `run_command` result over 4 KB is cut to its first and last 1,900 bytes and `t3_thread_read` over 16 KB to its first and last 7,800 bytes with a one-line note, and any earlier (already-consumed) tool output over 16 KB on Gemini or OpenAI Responses is compacted to its first and last 7,800 bytes while keeping the newest unconsumed batch intact and full receipts untouched in saved history (`app/modules/proxy/gemini_command_output.py`, `app/modules/proxy/responses_tool_output.py`). T3's agy wrapper gives every agy process a private app-data dir named after its PID (`~/.gemini/antigravity-cli-runs/<pid>`), and agy writes that path into its system instruction ahead of the history, so each agy restart (30-minute idle stop, provider switch, steer, deploy) changed the prefix and re-paid the whole conversation uncached; the gateway rewrites `antigravity-cli-runs/<pid>` to `antigravity-cli` in Antigravity system instructions, the shared dir those private entries link to, so a reloaded session repeats its old prefix byte for byte (`app/modules/proxy/gemini_system_prefix.py`).
