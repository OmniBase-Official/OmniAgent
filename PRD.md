# Product Requirements (Skeleton)

## Product

OmniAgent is a local-only ReAct (Reason + Act) agent in Python 3.12. The first-use MVP is for one user on one machine, reading a user-selected workspace. It talks to a model on loopback; the README describes Ollama as the local model runtime.

## Included

- A model-led loop chooses whether to answer or call a permitted tool; application code validates and dispatches tool calls and enforces a step limit.
- Registered tools are read-only. The opt-in interactive CLI can stage one diff for one existing workspace text file and apply it only after showing the full diff and receiving a separate digest-bound human confirmation.
- The current MVP has no delegation to other agents.
- The CLI supports an interactive REPL, one-shot questions, and direct tool mode.

## Explicitly out of scope

The MVP does not run arbitrary commands, allow direct model writes, create or delete files, fetch network resources, or load plugins. The patch approval flow is disabled by default and unavailable in one-shot, direct-tool, and default library modes. It does not promise parity with ChatGPT or guarantee correct reasoning.

## TBD

Anything not established by `AGENTS.md`, `README.md`, or the frozen agentic contract remains `TBD`.
