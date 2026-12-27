# Task

## Goal

Keep the CLI-first 0.1.0 line healthy, and add a repeatable, local-only evaluation of the agent's grounding without publishing any evaluation answer material.

## Done

- The `omniagent` console command, tested from the wheel and the source distribution. Windows artifact tests use `--no-deps` in a target directory. Linux CI installs both artifacts in separate fresh virtual environments with dependencies, then runs `pip check` and `omniagent --help`.
- A documentation clean-up: contributing, security, conduct and architecture documents, and a reorganised README.
- Evaluation-run records with 90-day retention, commits `ac06b6d` and `3bd8d6b`.
- The frozen evaluation-bank hash pin, commit `d340e57`.
- A loader for the local evaluation bank (`scripts/eval_bank.py`) compares a pinned SHA-256 before it parses the bank; the bank is not published.
- Proposal A v2 slices 1–5, merged on 2026-12-26 through mirror PR #42 and organization PR #53 at commit `25483e1`.
- Rule B (slice 6), first implemented in `8313048` and fixed in `bef950c`, merged through mirror PR #43 and organization PR #54 at `bef950c`.
- Proposal A slices 7–8, the protocol-hash marker for cohort ID `pilot-react-run3` and the contract amendment, merged at integration `7341501` through mirror PR #44 and organization PR #55 on 2026-12-26.
- Reporter v2 for cohort run 3, merged at `7d348b8` through mirror PR #55 and organization PR #66.
- The run 3 runtime pin, merged at `62481f2` through mirror PR #56 and organization PR #67.
- Cohort run 3 was frozen, ran and was attested on 2026-12-27.
- At the last check, on 2026-12-23, GitHub reported no open Dependabot or code-scanning alerts (RECORDED, not re-measured for this change).

## Next

As of the landing branch over `62481f2`, Proposal A slices 1–8, reporter v2 and the run 3 runtime pin are merged, and cohort run 3 was frozen, ran and was attested on 2026-12-27. The ten Codex follow-up branches (mirror PRs #45–#54, organization PRs #56–#65) land on integration through this landing branch.

## Open edge cases

Training-model compatibility after the Transformers update and Gitleaks triage remain unverified. Linux and macOS behaviour of the new evaluation scripts is untested; macOS is not a supported platform.

## Verify

```powershell
python -m ruff check .
python -m mypy
python -m pytest
python -c "import agent; print(agent.__file__)"
```
