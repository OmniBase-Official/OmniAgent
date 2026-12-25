"""How each tool call ends (proposal A v2, sections 1.2 and 1.3 items 2 and 7; tests 2 to 6, 18).

Every call ends in one closed word picked by the code path that ended it. A refusal of the
model's own input is marked where it is returned; an ``Error:`` that nothing marked is a fault.
``run_tool`` keeps its signature and its text; ``dispatch`` adds the ending.

Every workspace is made under ``tmp_path``. No model, no network.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import json
import math
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

import sandbox
import tools
from sandbox import SandboxError, SandboxErrorKind, Workspace, workspace_scope
from tools import ToolEnding, ToolResult, dispatch, run_tool

PROJECT = Path(__file__).resolve().parent.parent
LONG_LINES = 400


@pytest.fixture
def root(tmp_path: Path) -> Iterator[Path]:
    """A small workspace, set as the current one for the test."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("alpha\nbeta\n", encoding="ascii")
    (ws / "long.txt").write_text("".join(f"line {n}\n" for n in range(LONG_LINES)), "ascii")
    (ws / "a.bin").write_bytes(b"\0abc")
    (ws / "no such file.bin").write_bytes(b"\0abc")
    (ws / "sub").mkdir()
    (ws / "sub" / "b.txt").write_text("gamma\n", encoding="ascii")
    (ws / ".env").write_text("x\n", encoding="ascii")
    with workspace_scope(Workspace.at(ws)):
        yield ws


def ending(name: str, tool_input: str, **kwargs: object) -> ToolEnding:
    return dispatch(name, tool_input, **kwargs).ending  # type: ignore[arg-type]


def _raise(error: BaseException) -> object:
    def fail(*_: object, **__: object) -> object:
        raise error

    return fail


# --------------------------------------------------------------------------- #
# the vocabulary
# --------------------------------------------------------------------------- #


def test_the_endings_are_the_records_vocabulary_with_the_placeholder_swapped() -> None:
    """A record never holds ``policy_unknown_tool``: rule B's three words stand for it."""
    sys.path.insert(0, str(PROJECT / "scripts"))
    from eval_records import TOOL_ENDINGS  # noqa: PLC0415 - scripts are not a package

    rule_b = {"policy_unknown_final_like", "policy_unknown_near", "policy_unknown_other"}
    dispatched = {word.value for word in ToolEnding}
    assert (dispatched - {"policy_unknown_tool"}) | rule_b == TOOL_ENDINGS


# --------------------------------------------------------------------------- #
# 2: each Error: site maps to its ending, and its text is the text it always was
# --------------------------------------------------------------------------- #

SITES: list[tuple[str, str, str, ToolEnding]] = [
    # (tool, input, exact text or a prefix ending in "...", ending)
    ("read_file", "absent.txt", "Error: no such file: absent.txt", ToolEnding.REFUSED_MISSING),
    (
        "read_file",
        "sub",
        "Error: sub is a directory; use list_directory",
        ToolEnding.REFUSED_DIRECTORY,
    ),
    (
        "read_file",
        ".env",
        "Error: hidden files and directories (anything starting with '.') are not readable",
        ToolEnding.REFUSED_PATH,
    ),
    (
        "read_file",
        "../outside.txt",
        "Error: path is outside the workspace (...",
        ToolEnding.REFUSED_PATH,
    ),
    ("read_file", "a.bin", "Error: a.bin looks like a binary file", ToolEnding.FAULT),
    ("read_file", "long.txt", "Error: long.txt is ...", ToolEnding.REFUSED_LONG_READ),
    (
        "read_file",
        '{"path": "a.txt", "start_line": 1}',
        "Error: provide both start_line and end_line for a ranged read.",
        ToolEnding.REFUSED_ARGUMENT,
    ),
    (
        "read_file",
        '{"path": "a.txt", "start_line": 5, "end_line": 6}',
        "Error: line 5 is beyond the end of a.txt (2 lines)",
        ToolEnding.REFUSED_RANGE,
    ),
    (
        "read_file",
        '{"path": "a.txt", "start_line": 1, "end_line": 101}',
        "Error: line range is too large (max 100 lines)",
        ToolEnding.REFUSED_RANGE,
    ),
    (
        "read_file",
        '{"path": "a.txt", "start_line": 2, "end_line": 1}',
        "Error: line range must start at 1 or later and end after its start",
        ToolEnding.REFUSED_RANGE,
    ),
    (
        "read_file",
        '{"path": "absent.txt", "start_line": 1, "end_line": 2}',
        "Error: no such file: absent.txt",
        ToolEnding.REFUSED_MISSING,
    ),
    ("list_directory", "a.txt", "Error: not a directory: a.txt", ToolEnding.REFUSED_DIRECTORY),
    ("list_directory", "../", "Error: path is outside the workspace (...", ToolEnding.REFUSED_PATH),
    ("search_text", '{"query": "   "}', "Error: no search text given.", ToolEnding.REFUSED_INPUT),
    (
        "search_text",
        '{"query": "x", "path": "../"}',
        "Error: path is outside the workspace (...",
        ToolEnding.REFUSED_PATH,
    ),
    ("file_info", "absent.txt", "Error: no such file: absent.txt", ToolEnding.REFUSED_MISSING),
    (
        "file_info",
        "sub",
        "Error: sub is a directory; use list_directory",
        ToolEnding.REFUSED_DIRECTORY,
    ),
    (
        "calculate",
        "``",
        "Error: empty expression. Provide something like '(12 * 7) + 5'.",
        ToolEnding.REFUSED_INPUT,
    ),
    (
        "calculate",
        "1 +",
        "Error: could not parse '1 +' as an arithmetic expression (...",
        ToolEnding.REFUSED_INPUT,
    ),
    ("calculate", "foo(1)", "Error: unknown function: 'foo'", ToolEnding.REFUSED_INPUT),
    ("calculate", "1 / 0", "Error: division by zero.", ToolEnding.REFUSED_INPUT),
    ("calculate", "sqrt(-1)", "Error: math domain error", ToolEnding.REFUSED_INPUT),
    ("calculate", "exp(1000)", "Error: math range error", ToolEnding.REFUSED_INPUT),
    (
        "calculate",
        "sqrt()",
        "Error: wrong number or type of arguments for sqrt()",
        ToolEnding.REFUSED_INPUT,
    ),
    ("calculate", "(-1)**0.5", "Error: the result is not a real number", ToolEnding.REFUSED_INPUT),
    ("calculate", "", "Error: invalid arguments for calculate(...", ToolEnding.REFUSED_ARGUMENT),
    (
        "no_such_tool",
        "",
        "Error: there is no tool called 'no_such_tool'...",
        ToolEnding.POLICY_UNKNOWN_TOOL,
    ),
    ("read_file", "a.txt", "", ToolEnding.OK),
]


@pytest.mark.parametrize(("tool", "given", "text", "expected"), SITES)
def test_each_error_site_maps_to_its_ending_with_its_text(
    root: Path, tool: str, given: str, text: str, expected: ToolEnding
) -> None:
    del root
    result = dispatch(tool, given)
    assert type(result) is ToolResult
    assert result.ending is expected
    if text.endswith("..."):
        assert result.text.startswith(text.removesuffix("..."))
    elif text:
        assert result.text == text


def test_a_tool_the_task_does_not_allow_is_not_allowed(root: Path) -> None:
    del root
    result = dispatch("read_file", "a.txt", allowed_tools={"list_directory"})
    assert result == ToolResult(
        "Error: tool is not allowed for this task.", ToolEnding.POLICY_NOT_ALLOWED
    )


def test_a_name_registered_nowhere_but_allowlisted_is_an_unknown_tool(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del root
    # A copy, not delitem: a restored key goes to the end and reorders the listed tools.
    monkeypatch.setattr(
        tools, "TOOLS", {name: tool for name, tool in tools.TOOLS.items() if name != "file_info"}
    )
    assert ending("file_info", "a.txt") is ToolEnding.POLICY_UNKNOWN_TOOL


def test_the_tool_range_limit_is_a_range_refusal(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del root
    monkeypatch.setattr(tools, "MAX_INTACT_READ_CHARS", 10)
    result = dispatch("read_file", '{"path": "a.txt", "start_line": 1, "end_line": 2}')
    assert result.text.startswith("Error: requested lines from 'a.txt' exceed the 10-character")
    assert result.ending is ToolEnding.REFUSED_RANGE


@pytest.mark.parametrize(
    ("tool", "given", "patch"),
    [
        ("read_file", "a.txt", (Workspace, "read_text")),
        (
            "read_file",
            '{"path": "a.txt", "start_line": 1, "end_line": 2}',
            (Workspace, "read_text_range"),
        ),
        ("list_directory", ".", (Workspace, "list_dir")),
        ("search_text", '{"query": "alpha"}', (Path, "iterdir")),
        ("file_info", "a.txt", (Workspace, "describe")),
    ],
)
def test_an_injected_permission_error_on_read_list_walk_and_inspect_is_a_fault(
    root: Path, monkeypatch: pytest.MonkeyPatch, tool: str, given: str, patch: tuple[type, str]
) -> None:
    del root
    monkeypatch.setattr(*patch, _raise(PermissionError(13, "Access is denied")))
    result = dispatch(tool, given)
    assert result.text.startswith("Error: could not ")
    assert result.ending is ToolEnding.FAULT


def test_the_inspection_tools_errors_are_faults(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del root
    # Not a registered tool: only the agent's fast route calls it, outside dispatch, and that
    # route records no ending, so the harness reads its Error as a fault.
    context = contextvars.copy_context()
    text = context.run(tools.inspect_default_model_cli)
    assert text.startswith("Error: cannot inspect default model and CLI wiring")
    assert tools._ending_of(text, context.get(tools._MARK)) is ToolEnding.FAULT
    monkeypatch.setattr(tools, "_inspect_config_precedence", lambda _: "Error: x")
    assert ending("inspect_config_precedence", "omniagent.toml") is ToolEnding.FAULT


def test_the_search_traversal_limit_is_a_fault(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del root
    monkeypatch.setattr(tools, "MAX_SEARCH_TRAVERSAL_ENTRIES", 1)
    result = dispatch("search_text", '{"query": "alpha"}')
    assert "traversal limit" in result.text
    assert result.ending is ToolEnding.FAULT


def test_a_byte_limit_a_verified_fixture_cannot_hit_is_a_fault(root: Path) -> None:
    with workspace_scope(Workspace.at(root, max_file_bytes=3)):
        result = dispatch("read_file", "a.txt")
    size = (root / "a.txt").stat().st_size
    assert result.text == f"Error: a.txt is {size} bytes, over the 3-byte limit"
    assert result.ending is ToolEnding.FAULT


@pytest.mark.parametrize(
    ("tool", "given"),
    [
        ("read_file", "x" * 300),
        ("read_file", json.dumps({"path": "x" * 300, "start_line": 1, "end_line": 2})),
        ("list_directory", "x" * 300),
        ("file_info", "x" * 300),
        ("search_text", json.dumps({"query": "a", "path": "x" * 300})),
    ],
)
def test_a_name_too_long_for_the_filesystem_is_a_refusal_not_a_fault(
    root: Path, monkeypatch: pytest.MonkeyPatch, tool: str, given: str
) -> None:
    """Hosted CI, Linux, 2026-12-25: ENAMETOOLONG escaped the sandbox, so a model-written path
    crashed ``search_text`` and was a fault for the other tools. Injected here as the OS gives it
    on POSIX, where every tool then refuses the name as missing. Windows reads the same name as
    absent instead, and each tool gives its own missing-path answer: see the Windows test below.
    """
    del root
    real = Path.is_file

    def is_file(path: Path) -> bool:
        if len(path.name) > 255:
            raise OSError(errno.ENAMETOOLONG, "File name too long")
        return real(path)

    monkeypatch.setattr(Path, "is_file", is_file)
    result = dispatch(tool, given)
    assert result.text == "Error: no such file: " + "x" * 300
    assert result.ending is ToolEnding.REFUSED_MISSING


@pytest.mark.skipif(
    os.name != "nt", reason="Windows reads an over-long name as absent; POSIX is injected above"
)
def test_a_real_over_long_name_on_windows_gets_each_tools_missing_path_answer(root: Path) -> None:
    """No fake: a real 300-character name, as the owner's machine (where cohorts run) sees it.

    Pins the platform difference SAE 02 measured (finding 2 on the CI fix): every answer is a
    refusal or a plain "No match", never a fault, but they are not POSIX's single refusal.
    """
    del root
    name = "x" * 300
    expected = [
        ("read_file", name, "Error: no such file: " + name, ToolEnding.REFUSED_MISSING),
        ("file_info", name, "Error: no such file: " + name, ToolEnding.REFUSED_MISSING),
        ("list_directory", name, "Error: not a directory: " + name, ToolEnding.REFUSED_DIRECTORY),
        (
            "search_text",
            json.dumps({"query": "a", "path": name}),
            f"No match for 'a' in {name} (0 files searched).",
            ToolEnding.OK,
        ),
    ]
    for tool, given, text, ending in expected:
        result = dispatch(tool, given)
        assert result.text.startswith(text), tool
        assert result.ending is ending, tool


@pytest.mark.parametrize(
    ("tool", "given", "text"),
    [
        ("read_file", "a.txt", "Error: could not read 'a.txt': Permission denied"),
        ("file_info", "a.txt", "Error: could not inspect 'a.txt': Permission denied"),
        ("search_text", '{"query": "a", "path": "a.txt"}', "Error: tool 'search_text' raised"),
    ],
)
def test_an_os_error_other_than_a_too_long_name_is_a_fault_not_a_refusal(
    root: Path, monkeypatch: pytest.MonkeyPatch, tool: str, given: str, text: str
) -> None:
    """SAE 02, finding 1 on the CI fix: a permission error on a verified fixture is a fault."""
    target = (root / "a.txt").resolve()
    real = Path.is_file

    def is_file(path: Path) -> bool:
        if path == target:
            raise OSError(errno.EACCES, "Permission denied")
        return real(path)

    monkeypatch.setattr(Path, "is_file", is_file)
    result = dispatch(tool, given)
    assert result.text.startswith(text)
    assert result.ending is ToolEnding.FAULT


def test_a_hard_linked_file_is_a_fault(root: Path) -> None:
    try:
        os.link(root / "a.txt", root / "linked.txt")
    except (OSError, NotImplementedError):
        pytest.skip("this filesystem cannot make a hard link")
    result = dispatch("read_file", "linked.txt")
    assert result.text == "Error: hard-linked files are not readable by the agent"
    assert result.ending is ToolEnding.FAULT


def test_a_tool_that_raises_is_a_fault(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del root
    monkeypatch.setattr(tools, "read_file", _raise(RuntimeError("boom")))
    result = dispatch("read_file", "a.txt")
    assert result.text == "Error: tool 'read_file' raised RuntimeError: boom"
    assert result.ending is ToolEnding.FAULT


# --------------------------------------------------------------------------- #
# 3: fail closed
# --------------------------------------------------------------------------- #


def test_an_error_no_site_marked_is_a_fault(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del root
    monkeypatch.setattr(tools, "list_directory", lambda *_: "Error: x")
    assert dispatch("list_directory", ".") == ToolResult("Error: x", ToolEnding.FAULT)


def test_an_unclassified_sandbox_refusal_is_a_fault(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del root
    error = SandboxError("no such file: a.txt", kind=SandboxErrorKind.UNCLASSIFIED)
    monkeypatch.setattr(Workspace, "list_dir", _raise(error))
    result = dispatch("list_directory", ".")
    assert result == ToolResult("Error: no such file: a.txt", ToolEnding.FAULT)


NOT_REFUSALS = [
    ToolEnding.OK,
    ToolEnding.FAULT,
    ToolEnding.NONE,
    ToolEnding.POLICY_NOT_ALLOWED,
    ToolEnding.POLICY_UNKNOWN_TOOL,
]


@pytest.mark.parametrize("word", NOT_REFUSALS)
def test_only_a_refusal_can_be_marked(word: ToolEnding) -> None:
    """Aimed at ``_refused`` alone: nothing is stored for a word that is not a refusal."""

    def mark() -> str:
        tools._MARK.set(None)  # another test may have left a mark in the shared context
        return tools._refused(word, "Error: x")

    context = contextvars.copy_context()
    assert context.run(mark) == "Error: x"
    assert context.get(tools._MARK) is None


@pytest.mark.parametrize("word", NOT_REFUSALS)
def test_a_stored_mark_that_is_not_a_refusal_is_not_honoured(word: ToolEnding) -> None:
    """Aimed at ``_ending_of`` alone: a mark that somehow holds another word is a fault."""
    assert tools._ending_of("Error: x", (word, "Error: x")) is ToolEnding.FAULT


def test_a_tool_that_returns_something_other_than_text_is_a_fault(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del root
    monkeypatch.setattr(tools, "list_directory", lambda *_: None)
    assert ending("list_directory", ".") is ToolEnding.FAULT


def test_a_mark_set_inside_a_tool_for_other_text_does_not_name_its_own_error(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default-model inspection calls ``search_text``; its refusal is not the tool's."""
    del root

    def refusing_search(*_: object, **__: object) -> str:
        return tools._refused(ToolEnding.REFUSED_PATH, "Error: inner refusal")

    monkeypatch.setattr(tools, "search_text", refusing_search)
    for name in ("agent.py", "main.py", "omniagent.toml"):
        (Path(sandbox.get_workspace().root) / name).write_text("x = 1\n", encoding="ascii")
    context = contextvars.copy_context()
    text = context.run(tools.inspect_default_model_cli)
    assert text.startswith("Error: cannot inspect default model and CLI wiring")
    assert context.get(tools._MARK) == (ToolEnding.REFUSED_PATH, "Error: inner refusal")
    assert tools._ending_of(text, context.get(tools._MARK)) is ToolEnding.FAULT


# --------------------------------------------------------------------------- #
# 4: an ending never leaks into the next call
# --------------------------------------------------------------------------- #


def test_a_refusal_then_the_same_text_unmarked_gives_a_fault(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del root
    monkeypatch.setattr(
        tools, "list_directory", lambda *_: tools._refused(ToolEnding.REFUSED_PATH, "Error: x")
    )
    assert ending("list_directory", ".") is ToolEnding.REFUSED_PATH
    monkeypatch.setattr(tools, "list_directory", lambda *_: "Error: x")
    assert ending("list_directory", ".") is ToolEnding.FAULT


def test_a_refusal_then_a_crash_gives_a_fault(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del root
    assert ending("read_file", "absent.txt") is ToolEnding.REFUSED_MISSING
    monkeypatch.setattr(tools, "read_file", _raise(RuntimeError("boom")))
    assert ending("read_file", "absent.txt") is ToolEnding.FAULT


def test_a_mark_the_caller_already_holds_does_not_name_the_call(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Aimed at the clearing before the call: a stale mark with the very same text."""
    del root
    monkeypatch.setattr(tools, "list_directory", lambda *_: "Error: x")

    def call() -> ToolEnding:
        tools._MARK.set((ToolEnding.REFUSED_PATH, "Error: x"))  # left by a direct call
        return dispatch("list_directory", ".").ending

    assert contextvars.copy_context().run(call) is ToolEnding.FAULT


def test_the_mark_is_restored_after_the_call(root: Path) -> None:
    """A call neither leaves its own mark behind nor wipes what its caller held."""
    del root
    before = (ToolEnding.REFUSED_INPUT, "Error: held by the caller")

    def call() -> tuple[ToolEnding, object]:
        tools._MARK.set(before)
        result = dispatch("read_file", "absent.txt").ending
        return result, tools._MARK.get()

    assert contextvars.copy_context().run(call) == (ToolEnding.REFUSED_MISSING, before)


def test_a_refusal_marked_outside_dispatch_does_not_reach_a_call(root: Path) -> None:
    del root
    context = contextvars.copy_context()

    def run() -> ToolEnding:
        tools.calculate("1/0")  # marks a refusal in this context, outside dispatch
        return dispatch("list_directory", "a.txt").ending

    assert context.run(run) is ToolEnding.REFUSED_DIRECTORY


def test_the_long_expression_site_marks_its_refusal() -> None:
    """``calculate``'s length check is behind the argument model's own limit; call it direct."""
    context = contextvars.copy_context()
    text = context.run(tools.calculate, "1+" * 300 + "1")
    assert text == "Error: expression too long (max 500 characters)."
    assert context[tools._MARK] == (ToolEnding.REFUSED_INPUT, text)


# --------------------------------------------------------------------------- #
# 6: the text cannot choose the ending
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        # A binary file whose name starts like the missing-file refusal.
        ("no such file.bin", ToolEnding.FAULT),
        # Missing paths whose names carry the other refusals' words.
        ("is a directory; use list_directory.txt", ToolEnding.REFUSED_MISSING),
        ("too long to return in full.txt", ToolEnding.REFUSED_MISSING),
        ("sub/no such file: x.txt", ToolEnding.REFUSED_MISSING),
    ],
)
def test_a_path_that_contains_another_refusals_words_keeps_its_own_ending(
    root: Path, given: str, expected: ToolEnding
) -> None:
    del root
    assert ending("read_file", given) is expected


# --------------------------------------------------------------------------- #
# 5 and 18: the public text is unchanged, and no model input reaches the crash catch
# --------------------------------------------------------------------------- #

PATHS = [
    "a.txt",
    "./a.txt",
    "sub/../a.txt",
    "sub\\b.txt",
    "sub",
    ".",
    "",
    " ",
    "..",
    "../",
    "../a.txt",
    "..\\..\\Windows\\win.ini",
    "sub/../../x",
    "/etc/passwd",
    "C:\\Windows\\win.ini",
    "C:a.txt",
    "D:",
    "\\\\server\\share\\a.txt",
    "//server/share",
    "\\\\?\\C:\\a.txt",
    "\\\\.\\PhysicalDrive0",
    "CON",
    "NUL",
    "nul.txt",
    "COM1",
    "aux",
    "a.txt:stream",
    "a.txt::$DATA",
    "a.txt.",
    "a.txt ",
    "*",
    "a?.txt",
    "a\u0000.txt",
    "\uff41.txt",
    "a\u200b.txt",
    "a\u202e.txt",
    "e\u0301.txt",
    "\U0001f600.txt",
    ".env",
    "sub/.env",
    "id_rsa",
    "key.pem",
    "credentials",
    "long.txt",
    "a.bin",
    "no such file.bin",
    "absent.txt",
    "x" * 300,
    "x" * 999,
    "a/" * 200 + "b",
    "\t",
    "a.txt\r\n",
    "~",
    "~/a.txt",
    "%TEMP%",
    "$HOME",
    "link-out",
    "junction-out",
    "hard.txt",
    "inside-abs",
]
RANGES = [
    '{"path": "a.txt", "start_line": 1, "end_line": 2}',
    '{"path": "a.txt", "start_line": 0, "end_line": 0}',
    '{"path": "a.txt", "start_line": -1, "end_line": 5}',
    '{"path": "a.txt", "start_line": 3, "end_line": 1}',
    '{"path": "a.txt", "start_line": 1, "end_line": 1000000}',
    '{"path": "a.txt", "start_line": "x", "end_line": 2}',
    '{"path": "a.txt", "start_line": 1.5, "end_line": 2}',
    '{"path": "a.txt", "start_line": 1}',
    '{"path": "a.txt", "end_line": 1}',
    '{"path": "long.txt", "start_line": 1, "end_line": 100}',
    '{"path": "a.txt", "start_line": true, "end_line": 2}',
    '{"path": ["a.txt"]}',
    '{"path": null}',
    "{",
    "[]",
    '"a.txt"',
    "a.txt 1",
    "a.txt 1 2",
    "a.txt -1 -1",
]
SEARCHES = [
    '{"query": "alpha"}',
    '{"query": "alpha", "path": "sub"}',
    '{"query": "x", "path": "../"}',
    '{"query": "   "}',
    '{"query": ""}',
    '{"query": "a", "path": "a.bin"}',
    "alpha",
    '{"query": "' + "q" * 200 + '"}',
    '{"query": "' + "q" * 201 + '"}',
    '{"query": ".*"}',
    '{"query": "\\u0000"}',
    '{"query": "x", "path": "absent"}',
    '{"query": "x", "path": ".env"}',
]
EXPRESSIONS = [
    "1+1",
    "2**10",
    "9**9**9",
    "10**1000",
    "factorial(1000)",
    "factorial(1001)",
    "factorial(-1)",
    "factorial(1.5)",
    "1e308*10",
    "-1**0.5",
    "(-1)**0.5",
    "(-8)**(1/3)",
    "(-1)**0.5 // 2",
    "(-1)**0.5 % 2",
    "2 // (-1)**0.5",
    "factorial((-1)**0.5)",
    "sqrt((-1)**0.5)",
    "abs((-1)**0.5)",
    "-((-1)**0.5)",
    "1j",
    "'a'",
    "True",
    "None",
    "[1]",
    "x",
    "pi",
    "__import__",
    "().__class__",
    "lambda: 1",
    "1 if 1 else 2",
    "a.b",
    "f(x=1)",
    "log(0)",
    "log(-1)",
    "round(1.5, 2.5)",
    "min()",
    "max(1)",
    "abs()",
    "1/0",
    "1//0",
    "1%0",
    "0**-1",
    "`1+1`",
    "expression=1+1",
    "1+" * 249 + "1",
    "(" * 200 + "1" + ")" * 200,
    "(" * 1000,
]


def _arity_cases() -> list[str]:
    """Every allowed function called with 0 to 3 ones where Python itself raises TypeError."""
    cases = []
    for name, func in tools._FUNCTIONS.items():
        for count in range(4):
            try:
                func(*([1] * count))
            except TypeError:
                cases.append(f"{name}({', '.join(['1'] * count)})")
            except (ValueError, ArithmeticError):
                continue
    return cases


ARITY = _arity_cases()


def _corpus() -> list[tuple[str, str]]:
    calls = [
        (tool, path) for tool in ("read_file", "list_directory", "file_info") for path in PATHS
    ]
    calls += [("read_file", given) for given in RANGES]
    calls += [("search_text", given) for given in SEARCHES]
    calls += [("search_text", json.dumps({"query": "a", "path": path})) for path in PATHS]
    calls += [("calculate", expression) for expression in EXPRESSIONS + ARITY]
    calls += [("inspect_config_precedence", path) for path in PATHS[:12]]
    calls += [("inspect_default_model_cli", ""), ("get_current_time", "")]  # the first: unknown
    calls += [(name, "a.txt") for name in ("", " ", "READ_FILE", "read_file ", "x" * 129)]
    return calls


CORPUS = _corpus()


def _populate_links(root: Path, outside: Path) -> None:
    outside.mkdir(exist_ok=True)
    (outside / "secret.txt").write_text("outside\n", encoding="ascii")
    with contextlib.suppress(OSError, NotImplementedError):
        (root / "link-out").symlink_to(outside / "secret.txt")
    if os.name == "nt":
        subprocess.run(  # noqa: S603 - fixed argv
            ["cmd", "/c", "mklink", "/J", str(root / "junction-out"), str(outside)],  # noqa: S607
            capture_output=True,
            check=False,
            timeout=60,
        )
    with contextlib.suppress(OSError, NotImplementedError):
        os.link(root / "a.txt", root / "hard.txt")


def _resolve_input(root: Path, given: str) -> str:
    return str(root / "a.txt") if given == "inside-abs" else given


def test_the_arity_corpus_covers_every_function_that_can_take_a_wrong_count() -> None:
    names = {case.partition("(")[0] for case in ARITY}
    assert names == set(tools._FUNCTIONS)
    assert len(ARITY) >= len(tools._FUNCTIONS)


def test_no_model_input_reaches_the_crash_catch_and_each_arity_case_is_a_refusal(
    root: Path, tmp_path: Path
) -> None:
    """Test 18. A crash is the one fault a model must never be able to cause."""
    _populate_links(root, tmp_path / "outside")
    crashes = []
    for tool, given in CORPUS:
        result = dispatch(tool, _resolve_input(root, given))
        if " raised " in result.text and result.text.startswith(f"Error: tool {tool!r}"):
            crashes.append((tool, given[:40]))
    assert crashes == []
    sae = ["(-1)**0.5 // 2", "(-1)**0.5 % 2", "2 // (-1)**0.5", "factorial((-1)**0.5)"]
    for case in [*ARITY, *sae]:
        result = dispatch("calculate", case)
        assert result.ending is ToolEnding.REFUSED_INPUT, case


def test_run_tool_is_dispatch_text_over_the_corpus(root: Path, tmp_path: Path) -> None:
    """Test 5: the public function returns exactly the dispatcher's text."""
    _populate_links(root, tmp_path / "outside")
    for tool, given in CORPUS:
        if tool == "get_current_time":
            continue
        for allowed in (None, {"read_file"}):
            text = run_tool(tool, _resolve_input(root, given), allowed_tools=allowed)
            again = dispatch(tool, _resolve_input(root, given), allowed_tools=allowed)
            assert text == again.text


#: Inputs whose text this change means to change: the calculator's new refusals.
CHANGED_ON_PURPOSE = {
    ("calculate", case)
    for case in [
        *ARITY,
        "factorial(1.5)",
        "(-1)**0.5",
        "(-8)**(1/3)",
        "(-1)**0.5 // 2",
        "(-1)**0.5 % 2",
        "2 // (-1)**0.5",
        "factorial((-1)**0.5)",
        "sqrt((-1)**0.5)",
        "abs((-1)**0.5)",
        "-((-1)**0.5)",
        "round(1.5, 2.5)",
    ]
}

_OLD_RUNNER = r"""
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from sandbox import Workspace, set_workspace
import tools
set_workspace(Workspace.at(Path(sys.argv[2])))
calls = json.loads(Path(sys.argv[3]).read_text(encoding="utf-8"))
out = [tools.run_tool(tool, given) for tool, given in calls]
Path(sys.argv[4]).write_text(json.dumps(out), encoding="utf-8")
"""


def _blob(spec: str) -> bytes | None:
    git = shutil.which("git")
    if git is None:
        return None
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    done = subprocess.run(  # noqa: S603 - fixed argv
        [git, "-C", str(PROJECT), "cat-file", "blob", spec],
        capture_output=True,
        env=env,
        check=False,
        timeout=60,
    )
    return done.stdout if done.returncode == 0 else None


def test_every_text_is_the_f158116_text_except_the_calculators_new_refusals(
    root: Path, tmp_path: Path
) -> None:
    """Test 5's contract half: the model sees today's text for every input it can write.

    f158116's ``tools.py``, ``sandbox.py``, ``observability.py`` and ``config_inspection.py``
    run in their own interpreter over the same workspace and the same corpus.
    """
    old = tmp_path / "old"
    old.mkdir()
    for name in ("tools.py", "sandbox.py", "observability.py", "config_inspection.py"):
        data = _blob(f"f158116:{name}")
        if data is None:
            pytest.skip("this clone does not hold f158116")
        (old / name).write_bytes(data)
    _populate_links(root, tmp_path / "outside")
    calls = [
        (tool, _resolve_input(root, given)) for tool, given in CORPUS if tool != "get_current_time"
    ]
    calls_file = tmp_path / "calls.json"
    calls_file.write_text(json.dumps(calls), encoding="utf-8")
    out_file = tmp_path / "out.json"
    runner = tmp_path / "runner.py"
    runner.write_text(_OLD_RUNNER, encoding="utf-8")
    done = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-I", str(runner), str(old), str(root), str(calls_file), str(out_file)],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
        cwd=tmp_path,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    before = json.loads(out_file.read_text(encoding="utf-8"))
    changed = []
    for (tool, given), was in zip(calls, before, strict=True):
        now = run_tool(tool, given)
        if now != was and (tool, given) not in CHANGED_ON_PURPOSE:
            changed.append((tool, given[:40], was[:80], now[:80]))
    assert changed == []
    for tool, given in sorted(CHANGED_ON_PURPOSE):
        assert run_tool(tool, given).startswith("Error: "), (tool, given)
    assert math.isfinite(len(before))


def test_open_finding_a_result_too_long_to_print_still_reaches_the_crash_catch(
    root: Path,
) -> None:
    """Characterization of an open finding (not in rulings 259-264; reported to the owner).

    A result over Python's 4,300-digit integer-to-text limit raises ``ValueError`` while
    ``calculate`` formats its answer, outside every ``except``, so the call reaches the crash
    catch and is a fault: a model-writable input that stops a cohort. Same at f158116. No pilot
    task allows ``calculate``. Whoever fixes it changes this test on purpose.
    """
    del root
    result = dispatch("calculate", "9**999*9**999*9**999*9**999*9**999")
    assert result.text.startswith("Error: tool 'calculate' raised ValueError")
    assert result.ending is ToolEnding.FAULT
