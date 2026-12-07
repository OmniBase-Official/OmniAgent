# Task

## Goal

TBD

## Done

The repository contains `ARCHITECTURE.md`, `PRD.md`, `TASK.md`, `API.md`, and `.github/copilot-instructions.md`.

## Next

TBD

## Open edge cases

Product details not established by `AGENTS.md`, `README.md`, or the frozen contract remain `TBD`.

## Verify

```powershell
python -m ruff check .
python -m mypy
python -m pytest
python -c "import agent; print(agent.__file__)"
```
