---
name: extract-pure-agent-module-boundaries
description: Use when reducing a large Python module by moving pure helpers while preserving existing imports and behavior.
---

# Extract Pure Module Boundaries

## When to use
Use for a small, behavior-preserving extraction from a large Python module when callers depend on existing import paths.

## Preconditions
- Read `ARCHITECTURE.md` and identify the module's layer and callers.
- Confirm the candidate code has no hidden dependency on orchestration state or a higher-level module.
- Record the source snapshot and current diff before editing.

## Steps
1. Search all callers and tests for every symbol in the candidate slice.
2. Move only pure logic into a focused top-level module; keep I/O and orchestration with their current owner.
3. Re-export old names from the original module to preserve compatibility.
4. Register the new module in `pyproject.toml` package and type-check configuration; add it to Ruff's first-party list.
5. Update `ARCHITECTURE.md` and the active task record with the new dependency boundary.

## Verify
- Compare moved function ASTs against the source snapshot.
- Assert compatibility imports resolve to the same function objects.
- Run focused tests, full `pytest`, Ruff, and configured `mypy` from the isolated worktree.
- Print the loaded module path and verify it is inside that worktree.
- Run `git diff --check` and inspect the complete diff before requesting publication approval.

## Pitfalls
- AST-based source inspectors may depend on exact code shape; preserve their input contract and run the evidence tests.
- Re-exports can be flagged as unused imports; use an explicit compatibility alias and a narrow Ruff suppression where required.
- A passing test suite does not replace a type check when the project requires one.

## Provenance
- OmniAgent, based on commit `2be3da1df81d6c0f2dd7db6a5214ed5b0b8206b0`.
- Verified: moved-function AST comparison, compatibility identity checks, focused tests, full pytest exit 0, Ruff pass.
- Verified on this snapshot: mypy reported no issues in 51 source files.
