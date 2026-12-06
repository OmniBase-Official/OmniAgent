---
name: ci-workflow-trust-guards
description: Use when changing GitHub Actions workflow triggers, permissions, secrets, or action references in OmniAgent.
---

# CI Workflow Trust Guards

## When to use

Use this workflow when editing `.github/workflows/ci.yml` or adding a CI workflow that runs pull request code.

## Preconditions

- Work in an isolated OmniAgent worktree.
- Read `AGENTS.md`, `SECURITY.md`, and the workflow being changed.
- Keep CI on untrusted PRs read-only and do not pass repository secrets.

## Steps

1. Update the shape-bound checks in `tests/test_ci_workflow.py` with any workflow change.
2. Keep `pull_request_target` out of jobs that run PR-controlled code.
3. Keep action references pinned to full commit SHAs and checkout credentials disabled unless a documented requirement says otherwise.
4. Add synthetic tests for unsafe event and secret-reference forms; fail loudly when workflow structure is unsupported.
5. Mutation-check each guard independently, save and restore the source, and compare hashes.

## Verify

- `python -m pytest -q tests/test_ci_workflow.py`
- `python -m ruff check .`
- `python -m mypy`
- `python -m pytest`
- `git diff --check`

## Pitfalls

- The repo-wide inventory tests can inspect a pytest temp directory placed inside the worktree. On Windows sandbox runs, put `--basetemp` in a temporary sibling under `.scratch`, outside the worktree root, and clean it with a temporary-directory context.
- The sandbox may deny `os.link` under the default user temp directory. If so, request approved execution for the local test command; do not weaken or skip the hard-link test.

## Provenance

Verified on integration snapshot `d16a19fe46c282e727c44ce4bad1e7abb22c1cb0` on 2026-12-06. Full pytest required a sibling `.scratch` basetemp in this sandbox.
