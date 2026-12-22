# Task

## Goal

Prepare the CLI-first 0.1.0 package for installation from wheel and source distribution.

## Done

The project defines an `omniagent` console command, documents that a stable Python import API is not promised, tests wheel and source-distribution contents plus installed CLI behavior on Windows, and pins the optional training Transformers dependency to the Dependabot-patched version. Both artifacts installed with resolved runtime dependencies in fresh Windows virtual environments and separate Linux CI virtual environments, where `pip check` and `omniagent --help` passed.

## Next

Review the Draft package PRs. After the dependency change reaches the default branch, verify Dependabot alert closure and address remaining release blockers.

## Open edge cases

Fresh-environment installation was verified on Windows and in Linux CI. Dependabot still reports an open Transformers alert and identifies `requirements.txt`, which currently has no Transformers entry, while the optional training pin lives in `pyproject.toml`; verify alert closure after merge. Training-model compatibility after the Transformers update and Gitleaks triage remain unverified.

## Verify

```powershell
python -m ruff check .
python -m mypy
python -m pytest
python -c "import agent; print(agent.__file__)"
```
