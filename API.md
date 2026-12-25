# API (Current Snapshot)

This page lists the implemented CLI and registered tools. API versioning and compatibility guarantees: `UNKNOWN: API stability policy`.

## CLI

The installed CLI entry point is `omniagent`, defined by
`pyproject.toml:[project.scripts]` as `main:main`. Use it for the interactive
REPL, `omniagent --ask <QUESTION>` for one question, or
`omniagent --tool <NAME> --tool-input <INPUT>` for direct tool mode. From a
source checkout, `python main.py` remains equivalent. Entry points are
`main.py:main`, `main.py:parse_args` and `main.py:__main__`. Usage examples are
in `README.md:Usage`.

This release defines a CLI interface. A stable Python import API is not yet promised.

## Registered tools

| Name | Implemented signature | Source symbol |
|---|---|---|
| `calculate` | `calculate(expression: str) -> str` | `tools.py:calculate` |
| `get_current_time` | `get_current_time() -> str` | `tools.py:get_current_time` |
| `file_info` | `file_info(path: str) -> str` | `tools.py:file_info` |
| `read_file` | `read_file(path: str, start_line: int | None = None, end_line: int | None = None) -> str` | `tools.py:read_file` |
| `list_directory` | `list_directory(path: str = ".") -> str` | `tools.py:list_directory` |
| `search_text` | `search_text(query: str, path: str = ".") -> str` | `tools.py:search_text` |
| `inspect_config_precedence` | `inspect_config_precedence(path: str) -> str` | `tools.py:inspect_config_precedence` |

The registry is `tools.py:TOOLS`; the frozen tool list is also recorded in [the agentic contract](docs/architecture/security/agentic-mvp-contract-2026-11-03.md).

The system prompt is `agent.render_system_prompt(allowed_tools=None)`. With no allowlist (the CLI's agent) it lists every registered tool, as `SYSTEM_PROMPT_TEMPLATE` filled with `tools.describe_tools()` and `tools.tool_names()`. With a task allowlist it lists only those tools, in registry order, and its hard rules, worked examples and tool descriptions name no other tool (`describe_tools(allowed)`, `tool_names(allowed)`). The prompt's catalogue is not authorization: the dispatcher refuses any tool outside the allowlist.
