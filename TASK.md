# TASK

- ID: `cicd-security-hardening-20261206`
- Title: Audit and harden GitHub Actions workflows
- Status: doing
- Owner: mntoyg
- Base: canonical `main` snapshot `602e52350e386f839263df63b2f7ae9f4d348019`

## Goal

Review every workflow on the canonical-main snapshot and make a small, tested
change to reduce mutable action and WakaTime PR risks.

## Done

- Pinned `actions/checkout` and `actions/setup-python` to reviewed commit SHAs.
- Disabled persisted checkout credentials on every checkout step.
- Limited both privileged WakaTime jobs to `main` and set job timeouts.
- Made the WakaTime PR step fail closed when the stats branch changes files other than `README.md`.
- Added regression tests and documented the manual-dispatch branch in `README.md`.
- Local Windows gates passed on this worktree; see `PROGRESS.md` for evidence.

## Next step

Get an independent SE review, then run hosted checks on the exact published branch
snapshot after owner approval. Owner/admin must separately resolve the trusted
enforcement gap before merge.

## Open edge cases

- The pinned WakaTime action still uses a floating Docker base image and Python dependency ranges.
- Main ruleset evidence shows PR and status-check requirements but zero required approvals; organization enforcement remains unverified.
- No hosted CI run or SE review exists for this worktree snapshot.
- Do not merge PRs or change repository/organization settings in this task.

## Verify commands

- `python -m ruff check .`
- `python -m mypy`
- `python -m pytest`
- Parse all `.github/workflows/*.yml` and `*.yaml` files with PyYAML.
- `git diff --check`
