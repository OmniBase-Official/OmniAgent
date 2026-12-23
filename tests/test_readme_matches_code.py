"""Keep the user-facing README defaults and tool list aligned with code."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from agent import DEFAULT_MODEL
from tools import FIXED_TOOL_ALLOWLIST, TOOLS

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
README_PATH = REPOSITORY_ROOT / "README.md"
TASK_PATH = REPOSITORY_ROOT / "TASK.md"


def _table_rows_between(markdown: str, start: str, end: str) -> list[str]:
    section = markdown.split(start, maxsplit=1)[1].split(end, maxsplit=1)[0]
    return [line for line in section.splitlines() if line.startswith("| `")]


def test_readme_cli_default_matches_the_code() -> None:
    markdown = README_PATH.read_text(encoding="utf-8")
    rows = _table_rows_between(markdown, "### CLI options", "### REPL commands")
    model_row = next(row for row in rows if row.startswith("| `--model` |"))
    default = model_row.split("|")[2].strip().strip("`")

    assert default == DEFAULT_MODEL


def test_every_fixed_tool_has_a_row_in_the_readme() -> None:
    markdown = README_PATH.read_text(encoding="utf-8")
    rows = _table_rows_between(markdown, "## Tools", "### Typed arguments")
    signatures = {
        row.split("`", maxsplit=2)[1].replace(r"\|", "|") for row in rows
    }

    assert {TOOLS[name].signature for name in FIXED_TOOL_ALLOWLIST} <= signatures


def test_a_new_user_config_prints_the_shipped_default_without_a_model_call(
    tmp_path: Path,
) -> None:
    shutil.copyfile(REPOSITORY_ROOT / "omniagent.toml", tmp_path / "omniagent.toml")

    completed = subprocess.run(  # noqa: S603 - fixed argv, trusted local script
        [sys.executable, "-B", str(REPOSITORY_ROOT / "main.py"), "--print-config"],
        cwd=tmp_path,
        env={
            name: value
            for name, value in os.environ.items()
            if not name.startswith("OMNIAGENT_")
        },
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    assert DEFAULT_MODEL in completed.stdout


def test_readme_uses_the_mirror_clone_url_and_personal_profile_output() -> None:
    markdown = README_PATH.read_text(encoding="utf-8")
    clone_lines = [line for line in markdown.splitlines() if line.startswith("git clone ")]

    assert clone_lines == ["git clone https://github.com/mntoyg/OmniAgent.git"]
    assert "profile:demo" not in markdown


def test_readme_documents_supported_platforms_and_ci() -> None:
    markdown = README_PATH.read_text(encoding="utf-8")
    setup = markdown.split("## Setup", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    limitations = markdown.split("## Known limitations", maxsplit=1)[1].split(
        "\n## ", maxsplit=1
    )[0]

    for section in (setup, limitations):
        assert "Supported platforms are Windows and Linux" in section
        assert "Python 3.12" in section
    assert "CI runs the test suite on both" in setup
    assert "CI test suite runs on both" in limitations
    assert "macOS/Linux" not in markdown


def test_readme_documents_the_installed_cli_command() -> None:
    markdown = README_PATH.read_text(encoding="utf-8")

    assert "pip install ." in markdown
    assert "After installing OmniAgent, start the interactive CLI with `omniagent`." in markdown
    assert '`omniagent --ask "What is 2 + 2?"`' in markdown
    assert "`python main.py` remains available when running from a source" in markdown


def test_task_distinguishes_windows_artifact_checks_from_linux_clean_installs() -> None:
    markdown = TASK_PATH.read_text(encoding="utf-8")

    assert "Windows artifact tests use `--no-deps` in a target directory" in markdown
    assert "Linux CI installs both artifacts in separate fresh virtual environments" in markdown
    assert "fresh Windows virtual environments" not in markdown


def test_readme_powershell_tool_input_matches_json() -> None:
    markdown = README_PATH.read_text(encoding="utf-8")
    prefix = "python main.py --tool read_file --tool-input "
    commands = [
        line.removeprefix(prefix)
        for line in markdown.splitlines()
        if line.startswith(prefix)
    ]

    assert len(commands) == 2
    regular = next(command for command in commands if r'\"' not in command)
    powershell = next(command for command in commands if r'\"' in command)
    regular_json = regular[1:-1]
    powershell_json = powershell[1:-1].replace(r'\"', '"')

    assert json.loads(powershell_json) == json.loads(regular_json)
