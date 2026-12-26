# Task

## Goal

Keep the CLI-first 0.1.0 line healthy, and add a repeatable, local-only evaluation of the agent's grounding without publishing any evaluation answer material.

## Done

- The `omniagent` console command, tested from the wheel and the source distribution. Windows artifact tests use `--no-deps` in a target directory. Linux CI installs both artifacts in separate fresh virtual environments with dependencies, then runs `pip check` and `omniagent --help`.
- A documentation clean-up: contributing, security, conduct and architecture documents, and a reorganised README.
- Evaluation-run records with 90-day retention, commits `ac06b6d` and `3bd8d6b`.
- The frozen evaluation-bank hash pin, commit `d340e57`.
- Proposal A v2 slices 1–5, merged on 2026-12-26 through mirror PR #42 and organization PR #53 at commit `25483e1`.
- Rule B (slice 6), merged through mirror PR #43 and organization PR #54 at commit `8313048`.
- At the last check, on 2026-12-23, GitHub reported no open Dependabot or code-scanning alerts (RECORDED, not re-measured for this change).

## Next

As of integration `bef950c`, the protocol-hash marker with a new cohort ID and the contract amendment remain under review and are not merged. Each needs its own approved scope and acceptance criteria before implementation.

## Open edge cases

Training-model compatibility after the Transformers update and Gitleaks triage remain unverified. Linux and macOS behaviour of the new evaluation scripts is untested; macOS is not a supported platform.

## Verify

```powershell
python -m ruff check .
python -m mypy
python -m pytest
python -c "import agent; print(agent.__file__)"
```
