# Task

## Goal

Implement the owner-approved optional interactive patch proposal flow, limited by contract amendment v1.

## Done

The owner-approved contract amendment v1 is recorded in the frozen agentic MVP contract.

## Next

Run hosted CI and request a second-reader review on this branch before merge.

## Open edge cases

Concurrent local process writers remain outside the approved v1 guarantee; platform-specific atomic replacement behavior still needs verification.

## Verify

```powershell
python -c "import agent; print(agent.__file__)"
python -m ruff check .
python -m mypy
python -m pytest
```
