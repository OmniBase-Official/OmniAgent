# API (Current Snapshot)

This page lists the implemented CLI and registered tools. API versioning and compatibility guarantees: `UNKNOWN: API stability policy`.

## CLI

Run `python main.py` for the interactive REPL, `python main.py --ask <QUESTION>` for one question, or `python main.py --tool <NAME> --tool-input <INPUT>` for direct tool mode. `python main.py --version` prints the version from `version.py:__version__`; the installed `omniagent` console script supports the same option. `python main.py --preview-patches` opts the interactive REPL into read-only patch previews. If a preview request targets a valid workspace file that has not been read, the agent reads it with `read_file` and asks the model to retry; the preview tool runs only on a later request after a successful read of the same resolved file. `agent.py:ReActAgent` can also receive the explicit `preview_tools` allowlist. Entry points: `main.py:main`, `main.py:parse_args`, `main.py:__main__`; packaged script: `pyproject.toml:[project.scripts]`; usage examples: `README.md:Usage`.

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
| `preview_patch` | `preview_patch(path: str, old_text: str, new_text: str) -> str` | `tools.py:PreviewPatchArgs`, `patch_preview.py:preview_patch` |

The seven default tools are in `tools.py:TOOLS`. The opt-in preview tool is in `tools.py:PREVIEW_TOOLS`. The frozen default tool list and preview boundary are also recorded in [the agentic contract](docs/architecture/security/agentic-mvp-contract-2026-11-03.md).
