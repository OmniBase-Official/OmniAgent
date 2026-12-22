# Task

## Goal

Prepare the CLI-first 0.1.0 package for installation from wheel and source distribution.

## Done

The project defines an `omniagent` console command, documents that a stable Python import API is not promised, tests wheel and source-distribution contents plus installed CLI behavior on Windows, and pins the optional training Transformers dependency to the Dependabot-patched version. Both artifacts also installed with resolved runtime dependencies in fresh Windows virtual environments.

## Next

Run hosted Linux and Windows checks, verify Dependabot closes the Transformers alert after merge, and address any remaining alerts before publishing a release.

## Open edge cases

Fresh-environment installation was verified on Windows only. Dependabot still reports the Transformers alert in both repositories and identifies `requirements.txt`, which currently has no Transformers entry, while the optional training pin lives in `pyproject.toml`; verify alert closure after merge. Training-model compatibility after the Transformers update and Gitleaks triage remain unverified.

## Verify

```powershell
python -m ruff check .
python -m mypy
python -m pytest
python -c "import agent; print(agent.__file__)"
```
