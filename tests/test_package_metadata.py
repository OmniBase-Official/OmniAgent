from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

import main
from version import __version__

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def test_wheel_cli_entry_point_matches_the_readme() -> None:
    metadata = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    readme = (REPOSITORY_ROOT / "README.md").read_text(encoding="utf-8")

    assert metadata["project"]["scripts"]["omniagent"] == "main:main"
    assert "python -m pip install ./omniagent-0.1.0-py3-none-any.whl" in readme
    assert "omniagent --help" in readme


def test_cli_version_matches_project_metadata(capsys: pytest.CaptureFixture[str]) -> None:
    metadata = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    with pytest.raises(SystemExit) as exit_info:
        main.main(["--version"])

    assert exit_info.value.code == 0
    assert "version" in metadata["project"]["dynamic"]
    assert __version__ == "0.1.0"
    assert "omniagent --version" in (REPOSITORY_ROOT / "README.md").read_text(
        encoding="utf-8"
    )
    assert capsys.readouterr().out == f"omniagent {__version__}\n"
