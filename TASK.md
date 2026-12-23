# Task

## Goal

Keep the CLI-first 0.1.0 line healthy, and add a repeatable, local-only evaluation of the agent's grounding without publishing any evaluation answer material.

## Done

- The `omniagent` console command, tested from the wheel and the source distribution. Windows artifact tests use `--no-deps` in a target directory. Linux CI installs both artifacts in separate fresh virtual environments with dependencies, then runs `pip check` and `omniagent --help`.
- A documentation clean-up: contributing, security, conduct and architecture documents, and a reorganised README.
- A loader for the local evaluation bank (`scripts/eval_bank.py`) that compares a pinned SHA-256 before it parses the bank. The bank is not published.
- At the last check, on 2026-12-23, GitHub reported no open Dependabot or code-scanning alerts (RECORDED, not re-measured for this change).

## Next

Two changes are written and in review, not merged: records of evaluation runs with a 90-day retention script, and a change that makes a run accept only the frozen bank hash. After review they go in through pull requests to `integration/canonical-20261122`.

## Open edge cases

Training-model compatibility after the Transformers update and Gitleaks triage remain unverified. Linux and macOS behaviour of the new evaluation scripts is untested; macOS is not a supported platform.

## Verify

```powershell
python -m ruff check .
python -m mypy
python -m pytest
python -c "import agent; print(agent.__file__)"
```
