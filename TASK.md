# Task

## Goal

Document the current architecture, product boundary, CLI, and tools with five short skeleton files.

## Done

The five documentation files describe facts checked against repository sources; no application code or tests are changed.

## Next

The PM re-runs the commands below on the proposed merge SHA; the owner reviews the documents and decides whether to merge.

## Open edge cases

Product details not established by `AGENTS.md`, `README.md`, or the frozen contract remain `TBD`.

## Verify

```powershell
python -m ruff check .
python -m mypy
python -m pytest
python -c "import agent; print(agent.__file__)"
```
