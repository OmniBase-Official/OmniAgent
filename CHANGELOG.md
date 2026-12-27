# Changelog

All notable changes are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Version `0.1.0` is the first release. The entries below summarize the integration line.

## [Unreleased]

### Added
- An installed `omniagent` command for the interactive CLI, one-shot questions, and direct tool mode.
- `scripts/eval_bank.py` loads and checks a local evaluation bank against a pinned SHA-256 before it parses anything. The bank itself is not published.
- `README.md` is reorganised for first-time readers: highlights, a quick start, a documentation index and contributing links come first; the dataset and fine-tuning workflows moved under "For maintainers".

### Security
- The optional training extra pins Transformers to the Dependabot-patched version `5.25.0`.

## [0.1.0] - 2026-12-11

### Added
- A local-only ReAct agent that talks to a model on the user's machine, with structured logging and a pytest suite.
- A typed tool layer: tool arguments are validated before a tool runs.
- Read-only file tools behind a filesystem sandbox.
- Resilience in the loop: retry with backoff, detection of a model repeating a failing action, clean interruption.
- One settings layer with documented, tested precedence, and a CI workflow.
- A configuration-inspection tool, `inspect_config_precedence`, recorded as the seventh approved tool.
- Export of run logs as a chat-format dataset, publishing with proof of what arrived, and a promotion gate that refuses a run
  the evaluations have not passed.
- A LoRA fine-tuning notebook and its generator.
- Sealed evaluation workspaces: a directory can be listable without being readable, and the agent cannot read its own
  transcripts.
- The MIT licence file.
- An optional whole-run deadline, `task_timeout` (`--task-timeout`, `OMNIAGENT_TASK_TIMEOUT`), off by default: no model request starts after it and the answer says the limit was reached. A running tool call is not interrupted.

### Changed
- The default model changed to `qwen2.5-coder:7b`; pull it with Ollama before running the agent.
- CI actions are pinned to full commit SHAs (checkout v7.0.1, setup-python v7.1.0) and the checkout no longer leaves its token in the work tree.
- A `ReActAgent` runs one question at a time: a second `run()`, or `reset()` while a run is in progress, now raises `AgentBusyError`. Use one agent per concurrent caller.
- The CI workflow now also runs for pushes and pull requests to the integration branch, `integration/canonical-20261122`.
- Supported platforms are Windows and Linux; the CI test suite runs on both with Python 3.12, and Linux CI installs the wheel and source distribution in separate fresh virtual environments. Real-model use has been tried only on Windows; macOS is not supported or tested.
- The default model endpoint is the loopback IP literal `127.0.0.1`, and the printed endpoint no longer appears in messages
  or logs.
- `read_file` refuses a file it cannot return in full, and the too-long error ends with the exact next call.
- One tool observation can take only a bounded share of the prompt.

### Fixed
- The `training` extra requires `torch>=2.10.0`: the old floor admitted builds with published code-execution advisories in checkpoint loading.
- `publish_dataset.py` refuses an unsafe output name before it creates the destination directory.
- `timeout` and `retry_backoff` no longer accept infinity (an endless wait): the value must be finite.
- Telemetry now records `duration_ms` and `step_count` for turns, model replies and tool calls; they were emitted under names the closed schema drops.
- `publish_dataset.py` now refuses output-name collisions (case, Unicode form, trailing spaces or dots, the reserved `SHA256SUMS` and `MANIFEST.json`, the same file twice) before it creates the destination or copies anything, instead of silently dropping a file.
- An empty answer now exits non-zero instead of printing a blank success.
- The preflight prints the HTTP status, not the model server's error body.

### Removed
- The WakaTime workflow and the README "Coding time" statistics were removed from the public tree.

### Security
- Hard-linked files can no longer be used to escape the workspace.
- Per-guard tests pin each tool-allowlist guard, and a 31-form corpus pins the endpoint policy.
- Provenance readers and dataset exports have read limits, and deeply nested configuration, question banks and run manifests
  are refused with a message instead of a traceback.
