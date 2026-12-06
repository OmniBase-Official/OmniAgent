# Handoff: CI workflow trust guards

## Goal
Add regression coverage that keeps the CI workflow from enabling `pull_request_target` or referencing repository secrets, while documenting the verified CI boundary and filling required short project-document skeletons.

## Files to read
- `AGENTS.md`
- `CLAUDE.md`
- `SECURITY.md`
- `.github/workflows/ci.yml`
- `tests/test_ci_workflow.py`
- `README.md`
- `pyproject.toml`

## Files to change
- `tests/test_ci_workflow.py`
- `HANDOFF.md`
- `TASK.md`
- `PROGRESS.md`
- `CURSOR.md`
- `.github/copilot-instructions.md`
- `ARCHITECTURE.md`
- `PRD.md`
- `API.md`
- `.claude/skills/ci-workflow-trust-guards/SKILL.md`
- `.codex/skills` (junction or identical ignored copy)
- `.gitignore` only if required to keep a copied `.codex/skills/` tree out of version control

## Must not change
- `.github/workflows/ci.yml` or any production source
- GitHub settings, rulesets, secrets, permissions, remotes, PR state, or protected refs
- Any files outside this worktree or any sealed evaluation material

## Steps
1. Verify every listed path and the current workflow/test helper signatures.
2. Add failing tests for workflow event and secret-context detection using synthetic text; keep the parser bounded to the current workflow shape and add no dependency.
3. Implement the smallest helpers and assert the real CI workflow stays within the intended trust boundary.
4. Mutation-check each guard independently, restore from saved copies, and compare hashes.
5. Run Ruff, mypy, full pytest, `git diff --check`, and confirm `agent.__file__` resolves inside this worktree.
6. Add short, factual required-doc skeletons and a verified skill note; update `TASK.md` and append one `PROGRESS.md` record.
7. Review the complete diff. Do not commit or push in this task.

## Edge cases
- LF and CRLF input
- `pull_request_target` with varied indentation and comments
- `secrets.NAME` and `secrets['NAME']` expression forms
- whitespace-only and empty workflow input
- parser must fail loudly for unsupported structural changes rather than silently passing

## Acceptance tests
- Unsafe synthetic workflow text is detected for each prohibited trigger/secret form.
- The actual workflow passes the guards and retains the existing branch, permissions, action-pin, and checkout-credential tests.
- Each security guard's test fails when its corresponding guard is removed.
- Ruff, mypy, full pytest, and `git diff --check` pass in this worktree.

## Out of scope
- Changing or applying GitHub repository/organization rulesets
- Gitleaks classification or scanner policy
- Action version updates, hosted workflow dispatch, merge, commit, or push
