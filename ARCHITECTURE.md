# Architecture

OmniAgent is a local-only ReAct agent written in Python 3.12. Its frozen MVP boundary is recorded in the [agentic contract](docs/architecture/security/agentic-mvp-contract-2026-11-03.md).

## Core modules

- `agent.py` — ReAct loop, model-client validation, output parsing, tool dispatch, and conversation memory.
- `tools.py` — tool implementations, argument schemas, and the tool registry.
- `sandbox.py` — workspace path admission and the filesystem boundary used by file tools.
- `config.py` — settings model and configuration-layer resolution.
- `config_inspection.py` — static inspection of the configuration resolver's layer order.
- `main.py` — CLI argument parsing, preflight, and interactive REPL.
- `observability.py` — writes sanitized operational telemetry with a closed field schema. In addition to the `record_type` and `event` envelope fields, it persists status, duration, step count, fixed tool names, `model_digest`, and runtime version; trajectory data is not accepted, and `configure(console=True)` streams JSON lines to stderr.

## Repository map

Where is what. The core modules are listed above; this covers the rest.

| Looking for | Where it is |
| --- | --- |
| Dataset export, validation and provenance | `export_dataset.py`, `validate_dataset.py`, `dataset_provenance.py`, `dataset_limits.py`, `trajectory_utils.py` |
| Model evaluation | `scripts/holdout_eval.py`, `scripts/session_eval.py`, `scripts/grounding_cohort.py`; `scripts/eval_bank.py` loads and checks the local evaluation bank against its pinned hash (the bank is not published); shared parts in `scripts/eval_scoring.py` and `scripts/eval_workspace.py` |
| The fixture the grounding evaluation reads (frozen) | `grounding-cohort/` |
| Training | `scripts/build_notebook.py` generates `notebooks/train_omniagent_lora.ipynb`; also `scripts/smoke_train.py`, `scripts/run_dir.py`, `scripts/promote_model.py` |
| Dataset collection and publishing | `scripts/collect_dataset.py` (the transcript collector is disabled), `scripts/publish_dataset.py`; format in [dataset bundles](docs/dataset-bundles.md) |
| Other scripts | `scripts/ff_guard.py` (refuses a fast-forward that would overwrite an untracked file), `scripts/check_review_evidence.py` (fails a code review that cites lines, code, names or results the reviewed git range does not hold; rules in [review evidence rules](docs/architecture/review-evidence-rules.md)), `scripts/make_demo_svg.py` (renders a terminal demo) |
| Tests | `tests/`; the fake model client is `tests/fakes.py`, log capture is `tests/log_capture.py` |
| Shipped settings and packaging | `omniagent.toml`, `pyproject.toml`, `requirements.txt` |
| CI, issue and pull request templates | `.github/` |
| Frozen contract and threat model | [contract](docs/architecture/security/agentic-mvp-contract-2026-11-03.md), [threat model](docs/architecture/security/threat-model-2026-11-02-the-search-boundary.md) |
| Contract amendments (approved, although the file names say "proposed") | [endpoint](docs/architecture/security/proposed-contract-amendment-endpoint-2026-11-22.md), [seventh tool](docs/architecture/security/proposed-contract-amendment-seventh-tool-2026-11-25.md) |
| Decisions and system documents | [docs/architecture](docs/architecture/README.md) |
| Graph runtime (a proposed design, not built) | [ADR-0005](docs/architecture/ADR-0005-the-graph-runtime.md), [specification](docs/architecture/graph-runtime-spec.md), [engineering rules](docs/architecture/graph-runtime-engineering-rules.md) |
| Old snapshots and plans | `docs/history/` |
