# API (Current Snapshot)

This page lists the implemented CLI and registered tools. API versioning and compatibility guarantees: `UNKNOWN: API stability policy`.

## CLI

Run `python main.py` for the interactive REPL, `python main.py --ask <QUESTION>` for one question, or `python main.py --tool <NAME> --tool-input <INPUT>` for direct tool mode. Entry points: `main.py:main`, `main.py:parse_args`, `main.py:__main__`; usage examples: `README.md:Usage`.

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
