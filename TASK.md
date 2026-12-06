# Current Task

- ID: `CI-WORKFLOW-GUARDS-2026-12-06`
- Title: Guard CI workflow trust boundaries
- Status: review pending
- Owner: Codex
- PRD: [PRD.md](PRD.md)

## Goal

Add regression checks that prevent `pull_request_target` and repository secret references from entering the CI workflow.

## Done

- Confirmed the current integration snapshot pins actions by full commit SHA and sets `persist-credentials: false`.
- Confirmed the workflow uses `contents: read` and currently has no secret references.
- Added failing tests for event and secret-context detection; the focused pre-implementation run failed at the missing guards.
- Implemented shape-bound event and secret-reference guards; each was mutation-checked independently and its source hash matched after restoration.
- Added the required project-document skeletons and the CI workflow trust-guards skill; `.codex/skills/` is an ignored identical copy because Windows denied junction creation.
- Ran Ruff, mypy, full pytest, import-location, and whitespace checks successfully on this worktree snapshot.

## Next

- Obtain independent review of the exact diff and owner approval of its current fingerprint before any commit or push.

## Open edge cases

- GitHub-hosted CI has not run on this local diff; hosted enforcement ruleset configuration still requires owner/admin evidence.

## Verify commands

- `python -m ruff check .`
- `python -m mypy`
- `python -m pytest`
- `python -c "import agent; print(agent.__file__)"`
- `git diff --check`
