# HANDOFF

## Goal

Audit and harden the GitHub Actions workflows on the current canonical-main snapshot.

## Read

- `AGENTS.md` supplied by the owner in chat (repository file absent on this snapshot)
- `TASK.md`
- `PROGRESS.md`
- `.github/workflows/ci.yml`
- `.github/workflows/waka-readme.yml`

## Change

- Pin referenced GitHub Actions to reviewed immutable commit SHAs.
- Disable checkout credential persistence where explicit tokens are used.
- Restrict privileged WakaTime jobs to the main ref and bound runtime.
- Refuse WakaTime PR creation when the stats branch contains paths beyond `README.md`.
- Add deterministic regression coverage for these workflow contracts.

## Must not change

- Main checkout, remotes, GitHub settings, secrets, branch protection, or rulesets.
- PR merge state, published history, action dispatches, or model/evaluation behavior.
- WakaTime action dependency chain without owner approval.

## Steps

1. Add regression tests and confirm they fail on the current snapshot.
2. Make the smallest workflow changes.
3. Run YAML parsing, targeted tests, repository gates, import-path check, and diff check.
4. Record exact SHA and diff fingerprint; do not commit or push without fresh approval.

## Edge cases

- GitHub suppresses some workflow runs caused by `GITHUB_TOKEN`; retain the explicit CI dispatch.
- WakaTime action SHA pin does not pin its Docker base image or Python dependency ranges.
- Job-level main-ref guards reduce accidental dispatches but do not replace owner-controlled rulesets.

## Acceptance tests

- Workflow regression tests fail before the fix and pass afterward.
- Both workflow files parse as YAML.
- Ruff, mypy, pytest, and `git diff --check` pass on this worktree snapshot.
- `agent.__file__` resolves inside this worktree.

## Out of scope

- GitHub organization/repository rulesets, credentials, workflow runs, merge, commit, and push.
