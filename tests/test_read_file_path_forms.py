"""Characterization tests for wrong read_file path forms.

PM 10 measured that cohort run 3 often supplied a dropped folder or copied a
``path:N`` suffix. These tests pin today's answers without changing behavior.
Changing an expectation requires an owner ruling.

Static tests only. They use a synthetic workspace, no model, socket, or network.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from sandbox import SandboxError, Workspace, get_workspace, set_workspace
from tools import ToolEnding, dispatch, read_file


@contextmanager
def install(workspace: Workspace) -> Iterator[Workspace]:
    previous = get_workspace()
    set_workspace(workspace)
    try:
        yield workspace
    finally:
        set_workspace(previous)


def today(workspace: Workspace, given: str) -> str:
    """Return the error produced by the sandbox before hint decoration."""
    try:
        workspace.read_text(given)
    except SandboxError as exc:
        return f"Error: {exc}"
    except OSError as exc:
        return f"Error: could not read {given!r}: {exc.strerror or exc}"
    raise AssertionError(f"{given!r} was readable; the case proves nothing")


@pytest.fixture
def workspace(tmp_path: Path) -> Iterator[Workspace]:
    root = tmp_path / "workspace"
    notes = root / "sub" / "notes.txt"
    notes.parent.mkdir(parents=True)
    notes.write_text("first line\nsecond line\nthird line\n", encoding="utf-8")
    with install(Workspace.at(root)) as installed:
        yield installed


def observe(workspace: Workspace, given: str) -> tuple[str, ToolEnding]:
    text = read_file(given)
    result = dispatch("read_file", json.dumps({"path": given}))
    assert result.text == text
    return text, result.ending


@pytest.mark.parametrize(
    ("given", "case_id"),
    [
        ("notes.txt", "dropped-leading-folder"),
        ("sub/notes.txt:3", "path-number-tail"),
        ("sub/notes.txt:3:", "path-number-colon-tail"),
    ],
)
def test_wrong_path_forms_keep_plain_missing_text_and_ending(
    workspace: Workspace, given: str, case_id: str
) -> None:
    text, ending = observe(workspace, given)

    assert text == today(workspace, given), case_id
    assert text.startswith("Error: no such file:"), case_id
    assert "Did you mean" not in text, case_id
    assert ending == ToolEnding.REFUSED_MISSING, case_id


def test_space_number_control_keeps_hint_and_missing_ending(workspace: Workspace) -> None:
    text, ending = observe(workspace, "sub/notes.txt 3")

    assert "Did you mean" in text
    assert ending == ToolEnding.REFUSED_MISSING


def test_exact_path_ends_ok(workspace: Workspace) -> None:
    result = dispatch("read_file", json.dumps({"path": "sub/notes.txt"}))

    assert result.ending == ToolEnding.OK


@pytest.mark.parametrize("given", ["notes.txt", "sub/notes.txt:3"])
def test_hidden_list_directory_is_not_named_for_wrong_paths(
    workspace: Workspace, given: str
) -> None:
    """Guard wrong-path parity; missing-file messages do not name this tool today."""
    visible = dispatch("read_file", json.dumps({"path": given}))
    result = dispatch(
        "read_file",
        json.dumps({"path": given}),
        allowed_tools=frozenset({"read_file"}),
    )

    assert result.ending == ToolEnding.REFUSED_MISSING
    assert visible.ending == result.ending
    assert visible.text == result.text
    assert "list_directory" not in visible.text
    assert "list_directory" not in result.text


def test_directory_refusal_hides_list_directory_when_not_allowed(
    workspace: Workspace,
) -> None:
    tool_input = json.dumps({"path": "sub"})
    visible = dispatch("read_file", tool_input)
    hidden = dispatch(
        "read_file",
        tool_input,
        allowed_tools=frozenset({"read_file"}),
    )

    assert visible.ending == ToolEnding.REFUSED_DIRECTORY
    assert visible.text.endswith("; use list_directory")
    assert hidden.ending == ToolEnding.REFUSED_DIRECTORY
    assert hidden.text == visible.text.removesuffix("; use list_directory")
    assert "list_directory" not in hidden.text
