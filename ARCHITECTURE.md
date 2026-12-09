# Architecture

OmniAgent is a local-only ReAct agent written in Python 3.12. Its frozen MVP boundary is recorded in the [agentic contract](docs/architecture/security/agentic-mvp-contract-2026-11-03.md).

## Core modules

- `agent.py` — ReAct loop, model-client validation, output parsing, tool dispatch, and conversation memory.
- `tools.py` — tool implementations, argument schemas, and the tool registry.
- `sandbox.py` — workspace path admission and the filesystem boundary used by file tools and approved patch replacement.
- `patch_approval.py` — validates a one-file unified diff and binds the preview to the current file hash.
- `config.py` — settings model and configuration-layer resolution.
- `config_inspection.py` — static inspection of the configuration resolver's layer order.
- `main.py` — CLI argument parsing, preflight, interactive REPL, and separate human patch approval prompt.
- `observability.py` — writes sanitized operational telemetry with a closed field schema (event status, duration, step count, fixed tool names, model tags/digests, runtime version); trajectory data is not accepted, and `configure(console=True)` streams JSON lines to stderr.

## Repository map

- `tests/` — pytest suite.
- `scripts/` — project scripts and utilities.
- `docs/architecture/` — architecture and security documents, including the frozen contract linked above.
