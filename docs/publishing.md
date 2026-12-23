# Publishing Agent LB

Use [Publish to PyPI](../.github/workflows/publish.yml) in `rails-so/agent-lb`.
Only a manual run can publish. Merges and tags never trigger an upload.
Complete [one-time setup](#one-time-setup) before the first live run.

## Prepare the version

Select an exact release version. Before preparation, check that it is free on
PyPI and that upstream Git has no equivalent `v` tag. For a prerelease, check
its base stable version too. In a Git checkout, Nox checks the candidate against
locally available tags before changing version files. Nox does not check PyPI.

In a Sapling checkout, Nox skips the local tag check because `sl tags` is a
deprecated no-op and Git may not be able to read the worktree. Check the
candidate and, for a prerelease, its base stable version against upstream Git
tags and PyPI manually. The publish workflow repeats the tag and PyPI checks.

From a clean checkout, review the [news fragments](../CONTRIBUTING.md#news-fragments)
and prepare the version:

```sh
uv run --frozen towncrier build --draft --version Unreleased
uvx nox -s bump -- "${VERSION:?set an operator-selected exact version}"
```

The session updates `pyproject.toml`, `app/__init__.py`, `frontend/package.json`
and `uv.lock`. It checks the versions and prepends the Towncrier entry to
[NEWS.md](../NEWS.md). Prereleases keep the fragments so the final release
includes all changes since the previous stable version. Stable releases
record their removal in Git or Sapling. Nox creates no commit or tag.

1. Save the printed `version=` value for the workflow. GitHub tags use `v`
   plus that normalized Python version, such as `v0.1.0`, `v0.7.0b1` or
   `v0.7.0rc1` (from `0.7.0-rc.1`).
2. Review the version files and release notes. Run `make package` and include
   all changes, including fragment removals, in the release PR.
3. After merge, wait for the latest `ci.yml` push run on `main` for the release
   commit to pass. Record its full 40-character lowercase SHA.

## Dry run

Open [Actions](https://github.com/rails-so/agent-lb/actions) → **Publish to PyPI**
→ **Run workflow**. Select `main`, enter the version and commit SHA, and leave
`publish` unchecked. A blank commit selects the branch tip at dispatch.

Or set `VERSION` and `COMMIT` to the values above and run this command.

```sh
gh workflow run publish.yml -R rails-so/agent-lb --ref main \
  -f version="${VERSION:?}" -f commit="${COMMIT:?}" -f publish=false
```

Both dry runs and live runs stop before building if the version already exists
on PyPI or has an equivalent Git tag, including inherited Codex LB tags.
For a prerelease such as `0.7.0rc1`, both `0.7.0rc1` and `0.7.0` must be free.

Both modes require the top entry in `NEWS.md` at the selected commit to
match the requested version. Check the notes in the run summary. The
`release-notes-<attempt>` artifact contains the GitHub release body for
seven days, separately from the two PyPI files.

Check that `prepare` passed and `publish` and `release` were skipped. The dry run
builds and tests the package and runs strict Twine checks. It skips the live
environment and CI checks.

Report the run URL plus the version, commit and both SHA-256 hashes in the summary.
The wheel and source archive are in `distributions-<attempt>` for seven days.
**Stop here unless a live release was explicitly requested.**

## Publish

1. Repeat the run on `main` with the reviewed version and exact commit SHA.
   Check **Request approval to publish to PyPI and GitHub** or change the CLI
   flag to `-f publish=true`.
2. The live run builds fresh files. Give the required reviewer the live run URL,
   commit, release notes, filenames and SHA-256 hashes from **this run**.
3. The reviewer can [approve from the CLI](#approve-from-the-cli) or select
   **Review deployments → pypi-publish → Approve and deploy**.
   The upload job checks the hashes and uploads those files to PyPI via
   Trusted Publishing without rebuilding.
4. Confirm `release` passed. It verifies the PyPI filenames and hashes before
   creating the GitHub release at the selected commit with the saved notes.
   Report the PyPI and GitHub release URLs. Expect tag `v<VERSION>` and the **Pre-release**
   label for Python prereleases.

### Approve from the CLI

Set `RUN_ID` to the number after `/actions/runs/` in the **live** run URL.
As a required reviewer, confirm `Agent LB <VERSION> (publish)`, branch `main`
and a successful `prepare` job.

```sh
repo=rails-so/agent-lb
gh run view "${RUN_ID:?}" -R "$repo" --json displayTitle,headBranch,attempt,jobs,url
```

Set `ATTEMPT` to the displayed attempt number and `JOB_ID` to the `prepare`
job's `databaseId`. Verify `COMMIT` in the job log against the reviewed SHA.
The branch tip can differ. Check both filenames and hashes against the live run.

```sh
gh api "repos/$repo/actions/jobs/${JOB_ID:?}/logs" | grep 'COMMIT:'
dir=$(mktemp -d) &&
  gh run download "$RUN_ID" -R "$repo" -n "distributions-${ATTEMPT:?}" -D "$dir" &&
  shasum -a 256 "$dir"/*.whl "$dir"/*.tar.gz
```

Stop on missing evidence or a mismatch. Only after review,
[approve the pending deployment](https://docs.github.com/en/rest/actions/workflow-runs#review-pending-deployments-for-a-workflow-run).
If the attempt changed, review the new files first.

```sh
run="repos/rails-so/agent-lb/actions/runs/${RUN_ID:?}"
test "$(gh api "$run" --jq .run_attempt)" = "${ATTEMPT:?}" &&
  env_id=$(gh api "$run/pending_deployments" --jq '
    .[] | select(.environment.name == "pypi-publish" and .current_user_can_approve == true)
    | .environment.id') &&
  gh api "$run/pending_deployments" -X POST \
    -F "environment_ids[]=${env_id:?No eligible deployment}" \
    -f state=approved -f comment="Reviewed the release commit and distributions"
```

## Recover a failed run

- Before upload, correct the failure and rerun preparation. If approval
  expired, start a fresh run and review the new artifacts.
- If an upload failed or its result is uncertain, check
  `https://pypi.org/pypi/agent-lb/<VERSION>/json` against the retained
  manifest. Allow time for the index to update. Only retry the upload if
  neither file reached PyPI. For a partial upload, keep the original
  artifacts and have a maintainer reconcile the missing file. Stop on a
  digest mismatch. Never replace a published file or move an existing tag.
- If both files match and only GitHub finalization failed, use **Re-run
  failed jobs** to repeat verification and release creation. If GitHub
  already created the release, confirm its tag points at the reviewed
  commit. If the upload job failed despite both files matching, finish
  the GitHub release manually at that commit with the saved
  `release-notes.md` without uploading again.

## One-time setup

1. A repository administrator creates the `pypi-publish` GitHub environment,
   adds a custom deployment branch policy with only the `main` branch, and adds
   required reviewers.
   Choose whether to allow the person starting the run to approve it.
2. The PyPI owner configures a [pending Trusted Publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)
   for project `agent-lb`, owner `rails-so`, repository `agent-lb`, workflow
   `publish.yml`, environment `pypi-publish`. Use the project's publishing
   settings for an existing project. No PyPI token is needed. A pending
   publisher does not reserve the name.
3. After the first successful upload, invite the agreed co-owners through
   the project's PyPI collaborator settings.
