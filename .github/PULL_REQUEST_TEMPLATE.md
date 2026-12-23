<!--
Thanks for contributing to agent-lb! 🙏
Fill in the sections below. Delete sections that don't apply.
-->

## Summary

<!-- One or two sentences: what does this PR change and why? -->

## Type of change

<!-- Check the box that matches your PR. Commit titles must follow Conventional Commits. -->

- [ ] `fix:` — bug fix (no behavior change beyond the bug)
- [ ] `feat:` — new user-facing feature or capability
- [ ] `refactor:` — internal refactor (no behavior change, no API change)
- [ ] `docs:` — documentation only
- [ ] `chore:` / `ci:` / `build:` — tooling, CI, packaging
- [ ] `test:` — test-only change
- [ ] **Breaking change** (also append `!` after the type, e.g. `feat!:` or include `BREAKING CHANGE:` footer)

Linked issue: <!-- e.g. Closes #123, Fixes #456 -->

## Provider faithfulness

- [ ] Not applicable — docs / CI / chore only
- [ ] This PR touches a provider-faithful path (OpenAI/Codex or
      Anthropic/Claude request/response shape, SSE framing, OAuth flow) and
      preserves upstream-equivalent behavior

## Changes

<!-- Bulleted list of the substantive changes. Group by area if multiple. -->

-
-

## Test plan

<!--
How did you verify this works? Paste the commands you ran and the relevant outputs.
Required: end-to-end proof for new behavior.
-->

```
# uv run pytest tests/floor -q
# uv run pytest tests/e2e -q
```

## Screenshots / output

<!--
Required for dashboard, UI, or public screenshot changes: include before/after
screenshots or explain why screenshots are not applicable.

For proxy/API behavior: include an example request + response, stream excerpt,
or relevant log excerpt.
-->

## Checklist

- [ ] Title is in Conventional Commits format (`<type>(<scope>)?: <subject>`).
- [ ] Linked the related issue / discussion above.
- [ ] Added a [news fragment](https://github.com/rails-so/agent-lb/blob/main/CONTRIBUTING.md#news-fragments) for each non-trivial user-facing change, if applicable.
- [ ] Added or updated tests covering the change.
- [ ] Ran `./check --all` and `make test-floor` locally.
- [ ] Dashboard/UI-visible changes include screenshots or a clear not-applicable reason.
