# Product Requirements (Skeleton)

## Product

OmniAgent is a local-only ReAct (Reason + Act) agent in Python 3.12. The first-use MVP is for one user on one machine, reading a user-selected workspace. It talks to a model on loopback; the README describes Ollama as the local model runtime.

## Included

- A model-led loop chooses whether to answer or call a permitted tool; application code validates and dispatches tool calls and enforces a step limit.
- Tools are read-only.
- The interactive CLI can opt into a bounded patch-preview tool. It returns a diff and never writes or applies changes.
- The current MVP has no delegation to other agents.
- The CLI supports an interactive REPL, one-shot questions, and direct tool mode.

## Explicitly out of scope

The MVP does not run arbitrary commands, write or delete files, fetch network resources, or load plugins. Patch preview does not grant write access. The product does not promise parity with ChatGPT or guarantee correct reasoning.

## TBD

Anything not established by `AGENTS.md`, `README.md`, or the frozen agentic contract remains `TBD`.
