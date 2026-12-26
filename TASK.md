# Task

## Goal

Keep the CLI-first 0.1.0 line healthy, and add a repeatable, local-only evaluation of the agent's grounding without publishing any evaluation answer material.

## Done

- The `omniagent` console command, tested from the wheel and the source distribution. Windows artifact tests use `--no-deps` in a target directory. Linux CI installs both artifacts in separate fresh virtual environments with dependencies, then runs `pip check` and `omniagent --help`.
- A documentation clean-up: contributing, security, conduct and architecture documents, and a reorganised README.
- A loader for the local evaluation bank (`scripts/eval_bank.py`) that compares a pinned SHA-256 before it parses the bank. The bank is not published.
- At the last check, on 2026-12-23, GitHub reported no open Dependabot or code-scanning alerts (RECORDED, not re-measured for this change).

## Next

As checked on 2026-12-26, Proposal A v2 slices 1-5 are open in [mirror PR #42](https://github.com/mntoyg/OmniAgent/pull/42) and [organization PR #53](https://github.com/OmniBase-Official/OmniAgent/pull/53), both at head `a3bc2b9`. Their latest `pull_request` CI runs succeeded (#288 and #196). Neither PR is merged. Review and merge decisions remain owner work.

Follow-up slices named by those PRs are Rule B, a protocol-hash marker with a new cohort ID, and a contract amendment. Each needs its own approved scope and acceptance criteria before implementation. Cohort run 3 is not authorized.

The local run-directory and telemetry-hardening backlog has commits and local test evidence, but those changes are not part of the integration branch and have no hosted CI or independent review. Keep them local until after cohort run 3, or until a freeze when PM authorizes integration.

## Open edge cases

Training-model compatibility after the Transformers update and Gitleaks triage remain unverified. Linux and macOS behaviour of the new evaluation scripts is untested; macOS is not a supported platform.

## Verify

```powershell
python -m ruff check .
python -m mypy
python -m pytest
python -c "import agent; print(agent.__file__)"
```
