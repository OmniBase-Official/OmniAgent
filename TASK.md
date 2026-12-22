# Task

## Goal

Prepare the CLI-first 0.1.0 package for installation from wheel and source distribution.

## Done

The project defines an `omniagent` console command, documents that a stable Python import API is not promised, tests wheel and source-distribution contents plus installed CLI behavior on Windows, and pins the optional training Transformers dependency to the Dependabot-patched version. Both artifacts also installed with resolved runtime dependencies in fresh Windows virtual environments.

## Next

Run the new hosted Linux wheel and sdist installs plus Windows regression checks on this follow-up branch. Verify Dependabot alert status after the dependency change reaches the branch GitHub evaluates, and address remaining alerts before publishing a release.

## Open edge cases

Fresh-environment installation was verified on Windows only; the new Linux clean-install workflow step has not run yet. Dependabot status could not be rechecked through the available GitHub connector, and the previously observed alert identifies `requirements.txt`, which currently has no Transformers entry, while the optional training pin lives in `pyproject.toml`. Training-model compatibility after the Transformers update and Gitleaks triage remain unverified.

## Verify

```powershell
python -m ruff check .
python -m mypy
python -m pytest
python -c "import agent; print(agent.__file__)"
```
