# Architecture

OmniAgent is a local-only ReAct agent written in Python 3.12. Its frozen MVP boundary is recorded in the [agentic contract](docs/architecture/security/agentic-mvp-contract-2026-11-03.md).

## Core modules

- `agent.py` — ReAct loop, model-client validation, output parsing, tool dispatch, and conversation memory. Preview mode requires a later preview request after the resolved source file was read successfully. Test-guided preview requests require a matching conventional test file to be read first; the agent tries a small set of conventional test paths, reads the target with a match, and requires a retry.
- `tools.py` — tool implementations, argument schemas, and the tool registry.
- `patch_preview.py` — validates one exact replacement in a workspace file and returns a bounded diff without writing.
- `sandbox.py` — workspace path admission and the filesystem boundary used by file tools.
- `config.py` — settings model and configuration-layer resolution.
- `config_inspection.py` — static inspection of the configuration resolver's layer order.
- `main.py` — CLI argument parsing, preflight, and interactive REPL.
- `observability.py` — writes sanitized operational telemetry with a closed field schema. In addition to the `record_type` and `event` envelope fields, it persists status, duration, step count, fixed tool names, `model_digest`, and runtime version; trajectory data is not accepted, and `configure(console=True)` streams JSON lines to stderr.

## Repository map

- `tests/` — pytest suite.
- `scripts/` — project scripts and utilities.
- `docs/architecture/` — architecture and security documents, including the frozen contract linked above.
