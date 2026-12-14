# Gemini / Antigravity sign-in

agent-lb's Gemini provider connects directly to Google's Antigravity backend.
The default sign-in bundles the published Antigravity application client ID and
client secret. Users sign in with their own Google accounts; they do not need to
register a Google application, supply an API key, or install `agent-secret`.

## Why this default

The previous implementation always executed the maintainer's private
`agent-secret` helper, so ordinary installations failed before opening Google
authorization. Requiring users to register their own application does not solve
that problem: a new Google OAuth client is not guaranteed access to Antigravity's
subscription backend or its requested scopes.

The bundled pair is application identification distributed by other Antigravity
clients, not an individual account credential. It does not itself grant access to
a user's account. Each user must approve Google sign-in, and agent-lb uses PKCE
and state validation to bind the authorization response to the pending sign-in.
Account access and refresh tokens remain private and encrypted in the database.

This approach preserves the existing direct proxy and avoids a dependency on
the official agent, its tools, or its private on-disk credential formats.
It removes the need for operator-specific Google client configuration to attempt
sign-in. Provider acceptance and account eligibility depend on Google's response
for each sign-in.

## Comparable implementations

These pinned source snapshots publish the same Antigravity application pair.
This cross-check covers the client pair only; it does not establish callback
parity or Google's acceptance of agent-lb's hosted callback:

- [CLIProxyAPI application configuration](https://github.com/router-for-me/CLIProxyAPI/blob/44c9b4e06f50259502dde8ff106c9614b35180b4/internal/auth/antigravity/constants.go)
  and [browser/manual callback login](https://github.com/router-for-me/CLIProxyAPI/blob/44c9b4e06f50259502dde8ff106c9614b35180b4/sdk/auth/antigravity.go).
- [Antigravity Manager OAuth configuration](https://github.com/lbjlaq/Antigravity-Manager/blob/28c64889a4a606b47b075f38a70a4d26f8a9a0fa/src-tauri/src/modules/oauth.rs).
- [OpenCode Antigravity auth configuration](https://github.com/NoeFabris/opencode-antigravity-auth/blob/821f824440b2b7c9ffe96bbdfad9d5cdead2f1de/src/constants.ts)
  and [PKCE sign-in](https://github.com/NoeFabris/opencode-antigravity-auth/blob/821f824440b2b7c9ffe96bbdfad9d5cdead2f1de/src/antigravity/oauth.ts).

CLIProxyAPI and OpenCode use the loopback redirect
`http://localhost:51121/oauth-callback`. Antigravity Manager accepts a
caller-supplied redirect. None of these snapshots establishes Google's
acceptance of `https://antigravity.google/oauth-callback` with this client pair.
The pair was cross-checked against all three snapshots on 2026-12-10. This is
evidence of an existing client-pair pattern, not Google approval or a successful
sign-in.

## Tradeoffs and support boundary

The Google application registration belongs to Google. Neither agent-lb's
maintainers nor self-hosting operators control it. Google may change or revoke
the client, permitted redirects, scopes, backend, or subscription access. Bundling
the pair avoids setup; it does not remove that external dependency.

Google's [Antigravity terms](https://antigravity.google/terms), checked on
2026-12-10, prohibit using Antigravity tokens outside its official runtime,
repurposing its harness as a raw model proxy, and sharing individual entitlements
across users. This direct proxy is not a Google-supported subscription API.
The terms state that violations may suspend Antigravity access. Popularity of
similar tools and successful authentication do not resolve that restriction.

Google documents [running its unmodified agent through ACP](https://antigravity.google/docs/ide/extensions/acp/)
or headless mode. That is a supported agent integration, with Google owning login
and execution; it is not a replacement for agent-lb's direct model proxy.
Reading the official client's token files would add a dependency on a private
storage format and would not make external token use supported.
Gemini API keys use [separate Developer API billing](https://antigravity.google/docs/plans/#bring-your-own-gemini-api-key),
not the user's Antigravity subscription quota.

## Configuration and callbacks

Credential selection is shared by authorization, code exchange, and refresh:

1. An explicit `AGENT_LB_GEMINI_OAUTH_CLIENT_ID` and
   `AGENT_LB_GEMINI_OAUTH_CLIENT_SECRET` pair takes precedence. Partial or empty
   configuration fails before authorization. Custom secrets must remain private.
2. With no explicit pair, an installed `agent-secret` helper preserves existing
   deployments. Presence of `agent-secret` on the server's `PATH` selects it,
   including when installed for another purpose. Its configured secret names
   remain unchanged. Helper failure produces an error; it does not silently
   switch to a different application.
3. Without either, use the bundled application pair.

On a host with `agent-secret`, set both explicit overrides to the public
`ANTIGRAVITY_CLIENT_ID` and `ANTIGRAVITY_CLIENT_SECRET` values in
`app/core/clients/google_oauth.py` to choose the bundled application. The helper
is checked again for authorization, code exchange, and refresh. Switching to a
different OAuth application changes the client used for existing Gemini
accounts. Google refresh tokens are client-bound, so those accounts must sign
in again after a switch.

The default callback remains `https://antigravity.google/oauth-callback`.
A human completed Google sign-in with this hosted default on 2026-12-10, and the
local dashboard showed an active Gemini account. This verifies sign-in for that
run only; live inference and token refresh were not tested. If Google rejects
the hosted default in another sign-in, `http://localhost:51121/oauth-callback`
is the loopback redirect used by CLIProxyAPI and OpenCode with this pair. The
agent-lb listener does not serve `/oauth-callback` on port 51121, so this URI
cannot complete automatically.
If Google accepts it and the browser shows the returned URL or code, paste that
value into the dashboard's manual callback field. For automatic completion,
configure a callback URL using the existing listener's host and port with
`/callback` or `/auth/callback`; the browser must be able to reach that listener
and Google must accept the complete URI for the selected client. The override
changes the requested callback URL, not the listener's address or port. The
pending flow retains its chosen redirect through a restart and token exchange.
