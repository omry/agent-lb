# Architectural Decisions

This file records long-lived architecture decisions for agent-lb. New decisions
are appended and superseded by later entries rather than edited in place.

ADR-0001: [ProxyService decomposition](docs/decisions/proxy-decomposition.md).

ADR-0002: [Driver aliases and canonical seats](docs/decisions/driver-aliases-and-canonical-seats.md).

ADR-0003: [The factory principles govern the routing canon and agent-lb's own changes](docs/decisions/factory-principles-routing-canon.md).

## ADR-0004: Seats, their boxes and the implement escalation are routing data resolved at a pinned commit

- **Date:** 2026-09-27
- **Status:** Accepted
- **Scope:** config/coding-agents/**, clients/route

### Context

The owner's 2026-09-27 steer: "sol wont be the only implementer option, we just have our sync'd routing rules. so that when we update them, all machines get them". Four seats existed on one machine only, and workflow templates hardcode seat sets.

### Decision

Every definition has one seat entry naming its vendor, box adapter or local-only status, and (for seats without class entries) its model alias and effort. Auditors carry `needs_test_run`. The implement escalation seat and fix round are routing data. The installer manages all definitions and the verifier checks their consistency. `route seat` and `route seats` resolve from a pinned or applied commit of the policy clone, falling back to the installed table without APPLIED. Doctor reports the applied commit and distance from origin.

### Evidence

- Only gpt-implementer has a box proven by factory E2 and E9; it alone starts with a box adapter.
- The fold pipeline escalates at fix round 2. The factory scoreboard found 18 of 32 pieces ended needs_orchestrator in 24 h; a second failure goes to the escalation seat instead of a third cheap round.

### Alternatives

- Read the managed table by default: rejected because it can be half-installed and has no commit. It remains the fallback without APPLIED, labelled `source: installed` with its hash (owner steer, 2026-09-27).
- Push rules to machines: rejected; each machine pulls.
- Keep a model or seat list in each template: rejected as the drift this removes.

### Consequences

- Every machine installs four more managed seats. A differing local copy is checkpointed before replacement.
- `route seat` follows APPLIED after sync and answers from the installed table elsewhere; it fails only when neither exists.
- An adapter beyond codex, claude-code, cursor and devin needs a `BOX_ADAPTERS` edit.

## ADR-0005: Cursor and Devin accounts are leased per attempt from the seat registry

[Decision, evidence, and follow-up routing changes](ADR-0005-SEAT-LEASES.md).

## guard-trim (2026-10-08): accidental commands, not an adversarial boundary

M3: deliberately forged alex-* records are outside this posture; reject symlinked records cheaply, but do not build provenance enforcement. M7: no-chrome and desktop are not kept floors; timeout fail-open is correct. xargs-fed deletion and SQL comment obfuscation (DROP/**/TABLE) remain accepted residuals, tracked with xfail boundary cases. Only actual floor guards belong in dispatcher fail-closed lists.

## ADR-0006: Time-boxed per-model account exclusions

- **Date:** 2026-10-22
- **Status:** Accepted
- **Scope:** `model_account_exclusions` in `app/core/config/settings_fields.py`, applied by `app/core/balancer/exclusions.py`

`model_account_exclusions` maps a model to `{account_id: until_epoch}`. Until that time the account is not selected
for that model; it still serves every other model, and if the rule would leave no account the full list is used.
An exclusion always carries an expiry; there are no permanent ones. When it expires the account rejoins, and the
windowed error drain (19cd985a) moves traffic off it again if it keeps failing. To extend an exclusion, a new
expiry has to be set on evidence: its overload rate stays well above the other accounts' for the same model.

First use: Codex accounts 2661c1c1 and 409a8db4 returned every `server_is_overloaded` on gpt-6.1-sol in the 01Z hour
of 2026-10-22 (391; the other three had none), which made prod chat first tokens 9-25 s. They are excluded from
gpt-6.1-sol until 2026-10-22T14:40Z (area-ship ruling b-20261022022947).



## Claude hands enforcement (October 22, 2026)

Team-lead's seat-guard-enforce brief supersedes warn-only hands admission: Agent
hook errors route recognizable Claude dispatches without OPUS-REASON to the
normal Codex target, or gpt-implementer when classification fails. Workflow
hands calls rewrite when statically checkable; dynamic options block. The
shared OPUS-REASON exemption and SEAT_GUARD_ALLOW_ANTHROPIC override remain.
Mac-only opus-seat briefs without OPUS-REASON forward to gpt-implementer-local
through seat-run on Studio instead of doing the work in-process.
## Hands dispatch stays off Claude (2026-10-22)

Team-lead restated Alex's decision: Opus supplies architecture and Codex executes.
Implementation, fix, fix-forward and migration resolve to implement; sweep, probe
and test-run to mechanical; investigation and exploration to explore. Dispatch
records both names. Fix retains its never-explore and Grok exclusion rules.
Implement, mechanical, explore and research default to Sol. On exhaustion they
try eligible non-Claude table arms, then wait; this supersedes the cross-vendor
Claude fallback for those classes. Opus authority classes retain their policy.

## Browser guard classifies execution, not brief words (October 23, 2026)

Alex's 02:42Z factory request authorizes fixing false browser-floor refusals.
The owner-browser and profile floor is unchanged. Browser names, `open`, and
ordinary Library log/plist paths in briefs and message arguments are data,
not browser launches. Shell wrappers, substitutions, executable heredocs,
profile reads/copies, AppleScript browser control and CDP attaches still
refuse; unreadable input or unparseable commands fail closed.

agent-lb now owns the hook and its existing Python shell/argv classifier via
install-policy, replacing the old factory-runtime symlink atomically. The
classifier, rather than a whole-command keyword regex, decides both the hook
and dispatcher prefilter. Explicit headless Playwright launches without
profile overrides use a fresh context; persistent contexts need a literal
agent-owned profile, never the owner's Library or copied profile state.
page-shot, acct-browser and Rails test-account sessions remain sanctioned.
Real hook-input subprocess cases cover refusals and legitimate proof/brief
commands; the existing Open Factory browser-floor replay is kept unchanged.

## 2026-10-23: Requested seats are not hook policy

Pick the seat by the routing rules; hooks never rewrite seats. Removed Agent and Workflow seat guards, their hands classifier and Bash steering nudge, and the OPUS-REASON exception. The policy installer retires their installed files and hook registrations. Mac-only Opus forwarding keeps Opus rather than selecting Sol. Kept-floor guards are unchanged.

## 2026-10-24: Relay wrappers run on Sol

Forwarding wrapper seats (host-relay, codex-*, gpt-*, verifier and the rest of RELAY_SEATS) render `model: gpt-6.1-sol` from the relay standard's `wrapper_model: sol-latest`. They carry no decision, and on Sonnet they were the remaining helper rows in the E1 quota matrix (lane goal-quota-routing, receipt S7b-E1). `sol-latest` pins `gpt-6.1-sol` for the workflow relay seat, matching open-factory's alias pin.

## 2026-10-26: The routing table source is a directory

The routing table source is `config/coding-agents/routing-table/`, one JSON file per responsibility (classes, explore, ladders, models, policy, pools, seats, standards). Each file holds a disjoint set of top-level keys. A reader that needs a few keys reads the file that defines them. Only `route` and `install-policy.py` compose the whole table. They read the files in name order and refuse a repeated key. The installed `~/.agent-lb/managed/coding-agents/routing-table.json` stays one generated file because agent-rails hooks, box sync and `table_sha256` depend on it, and its digest equals the source directory digest. `route` reads either form at a pinned rules commit. The policy mirror drops its old single-file copy.

## 2026-10-26: Relay launchers set TMPPREFIX

Box seats mount /tmp read-only and give a writable TMPDIR, but the seat Bash shell is zsh, which writes heredoc temp files under TMPPREFIX (default /tmp/zsh). Every relay launcher passes its contract by heredoc, so a forward from inside a box seat failed with "can't create temp file for here document" before the launcher ran. Each launcher block now sets `TMPPREFIX="${TMPDIR:-/tmp}/zsh"` after its `cd`. The `[claude-code:unrecognized_model]` line for `gpt-6.1-sol` is Claude Code's non-fatal stderr notice for a model outside its own catalog; the request still reaches the bridge and succeeds.

## 2026-10-26: Usage is shown in quota units, never dollars

Alex: "never do raw dollar amount, we're using subsidized subscriptions and the dollar amount is just an at cost api token estimation and not really relevant." `request_logs.cost_usd` is an API-price estimate, so the menubar, dashboards, reports and docs state usage as share of weekly quota, % of one account's week, burn ÷ sustainable, requests or tokens. Agent work now runs only inside T3 Code; everything else on the desktop and primary hosts was stopped the same day. Findings and method: `docs/burn-audit.md`.

## 2026-10-29: Headless credentials

Alex, first-hand, 2026-10-29 ~21:42Z: "assume all our machines including studio are headless effectively". Routing core and floors carry his full instruction. Supersedes the Mac password prompt procedure: never request his Mac or Studio password, keychain unlock or Always Allow click. Use agent-secret, file or env tokens, a build keychain agents create and unlock, or drop the step. Never print or write a secret.

## 2026-10-30: Retired workflow guards

Classify t3-live-restart-guard as non-floor. Verify retired non-floor hooks
against committed blobs: Studio sync refused five stale references. Keep hash
and path checks and all floor guards.

## 2026-10-30: Headless verification must finish with a verdict

Three route-run Codex reviews spawned child agents and completed their root turn with no final message (dcn_01M6556SV4MD3M11TEF4PS23ZW, dcn_01M655G0FXMVN9QVNHQ0MCNCZV, dcn_01M655VV2H840P8VKKWNPV62DN). The parser returned the opening progress message and exit zero marked it successful. Disable Codex multi-agent tools for synchronous verification and require an explicit terminal PASS/FAIL verdict. Missing verdicts fail with exit 65 and REVIEW-NO-VERDICT; a FAIL verdict remains a completed review, not approval.

## 2026-10-31: Terminal verdicts allow formatting trailers

The terminal-verdict rule accepts markdown emphasis around the verdict line and trailing blank lines, bare code fences, or route-run diagnostics. Any other content after the verdict still fails, as does progress-only output; a verdict earlier in the response is not enough.

## 2026-11-01: Refuse Codex home and volume walks

The organizer recorded repeated pc-wsl home scans at 00:48Z; renicing left the metadata walks running. Register the existing wide-scan classifier as a managed Codex Bash hook with `--block-walks`. This mode denies the roots the classifier already identifies, including metadata searches and du, and denies unparseable commands. Claude behavior stays with its existing mode. Managed requirements force hooks on even for isolated seat homes. Proof: real Codex exec broad and scoped searches on Linux and WSL hosts.

## 2026-11-01: Wide-scan guard limits and failure modes

A Sonnet review of the Codex walk guard asked for fixes. A path whose last part is a bare glob (`*`, `.*`, `**`) now resolves to its directory, so `cd ~; grep -r x *` counts as a home walk. `ls -R` and `ls --recursive` are classified like du. The generic mount-point test is gone because it refused any mount (`~/.codex`, the CI runner homes, `/srv/data` and the cow trees). The guarded roots are now named: `/`, home, `/data`, `/mnt`, `/media` and the macOS volumes. `find` with `-maxdepth 0` or `1` passes on any root, the same exemption the `/srv/cow` rule already had.

The guard reads the command text only, so it does not cover every walk. A root that only appears at run time passes: `x=~; rg y $x`, `rg y $(echo ~)`, `eval`, and a script that walks on its own such as Python `os.walk`. Accept that; it stops the walks agents actually type.

One guard file decides every Codex Bash call, so a missing guard file, `jq` or `python3` refuses every call. Accept that. The managed Codex hook starts the guard through `/usr/bin/python3.12`; if that interpreter goes away (a distro Python upgrade), the hook exits 127 and Codex treats that as non-blocking, so the guard fails open until `agent-floors sync` rewrites requirements with the new interpreter.

### 2026-11-03: Gate T3 placement on host startup readiness

Codex thread/start stalled for two minutes on pc-wsl with exhausted RAM and
69% memory PSI full avg60, while core-first placement still selected it.
Write, implement and Codex targets now require a live host probe alongside
Nomad headroom: at least 3072 MB available and 1536 MB per app-server including
the incoming server, PSI full avg60 at most 20%, and no recorded T3 startup
timeout in 15 minutes. Missing probes and exhausted candidates queue without
a caller fallback; pins use the same gates. Passing hosts retain their ranking.
ROUTE_MIN_AVAILABLE_MB and ROUTE_MAX_MEMORY_FULL_AVG60 allow temporary tuning.
The read-only T3 event log supplies timeout timestamps, excluding prompt text.

### 2026-11-06: Kimi monthly 429s follow the billing reset

Ax42 edge logs 381285–381287 record HTTP 429, rate_limit_error and
"monthly usage limit for this billing cycle"; quota headers were not retained.
The stored reset 1795478400 is November 24 UTC. Use that or the verified
subscription period end, never guess next month's first day. Unknown resets
keep short retries. Persist a monthly block reason to bypass the 60-second
selection clamp. Expiry or newer monthly quota availability releases it.
Remove synthetic usage and redundant cooldown writes; isolate DB failures
so account marking and request logging are still attempted.

### 2026-11-10: Claude routing spends the soonest-ending week first

See `openspec/changes/anthropic-soonest-weekly-reset`.


2026-11-13: [Explicit manual Claude reset-cap override](docs/decisions/manual-claude-reset-override.md).

## 2026-11-13: Honor named limit resets, probe once, hold background starts

A limit answer that names a reset now holds the account until that reset plus up to 30 s of per-account jitter, then lets one probe through; the 60 s retry cap made every bound session retry a spent account about once a minute (959 upstream 429s on 2026-11-13). New child and routine sessions get a 429 with the pool's next 5-hour reset when total 5-hour room is under one account; chats and offices are not held. Flags: `anthropic_limit_backoff_enabled`, `anthropic_start_gate_enabled`.

## 2026-11-17: Operator routes need a key

Loopback no longer reads accounts, pools, usage or keys without one: shared agents get their own unix users on multi-tenant hosts, and anything on loopback could list the pool. `dashboard_api_key_required` turns the check on; `dashboard_keyless_client_cidrs` keeps the browser dashboard open to the operator's own devices. Each local caller has its own key in agent-secret.

## 2026-11-17: Keyless dashboard needs the real peer

A forwarded address counts for the keyless list only with the ingress proof file, so no local process can claim the operator's devices over loopback.

2026-11-25: [Keep delegated Fable & Recruiter Opus on 1h cache](docs/decisions/delegated-fable-1h-cache.md).

2026-11-25: Default Claude leads and planners to Opus 5.5 high, builders to Opus 5.5 medium. Keep Fable only when Alex names it for a task. Leave existing chats' stored models alone. Alex in Factory main, 19:07 ET: "we should probably be using Fable a lot less and just defaulting to Opus".

2026-11-25: [Anthropic weekly-only refresh & 429 backoff](docs/decisions/anthropic-weekly-only-usage-refresh.md).

## 2026-11-25: Default non-visual work to Codex Sol

Use `sol-latest` at high for non-visual lanes, executors and routine work. Give every Sol build or result one light Opus 5.5 review at medium. Fix small nits inline and finish after that pass. Use GPT-6.2 Astra at high for build-loop E2E testing. Keep Gemini 4 Neon for person-facing chats and xhigh planning where its input is likely to improve the decision. The coding-agent policy installer renders this guidance from `config/coding-agents/routing/core.md`. The `route` defaults follow the same split. The `e2e` class uses Astra high. Person-facing chats try Neon high, Opus 5.5 high, then Sol high. Only the chat's own agent or Alex may change its live model. Silent compaction or handoff fallback for background lanes and executors uses Sol high.
