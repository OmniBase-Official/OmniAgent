"""The lexical ``read_file`` argument shape (contract amendment of 2026-12-28, PM ruling 272).

Test plan items 1 and 2 of the amendment's section (f): a table of ``(action input, P, F) ->
word`` with at least one row per word, the precedence conflicts and every boundary case, and a
guard that the function touches no file system, sandbox or workspace. Every path here is
invented; no fixture, bank or workspace is read.
"""

from __future__ import annotations

import builtins
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from eval_records import READ_FILE_ARG_SHAPES
from grounding_cohort import _step_arg_shape, read_file_arg_shape

from agent import Step
from sandbox import Workspace

SUBJECT = ("notes/a.txt",)
FOLDER = "notes"
TWO = ("notes/a.txt", "notes/b.txt")

Row = tuple[str, str | None, tuple[str, ...], str, str]


def row(
    label: str,
    action_input: str | None,
    word: str,
    paths: tuple[str, ...] = SUBJECT,
    folder: str = FOLDER,
) -> Row:
    return (label, action_input, paths, folder, word)


#: One or more rows per word, the precedence conflicts of (f) and the boundary cases.
ROWS: list[Row] = [
    # rule 2: the cap runs before the parser and before anything else
    row("cap-1025-bare", "x" * 1_025, "other"),
    row("cap-1025-invalid-json", "{" + "x" * 1_024, "other"),
    row("cap-1025-exact-padded", '{"path": "notes/a.txt"}' + " " * 1_002, "other"),
    row("cap-100000", "notes/a.txt:" + "9" * 99_988, "other"),
    row("cap-1024-bare-too-long-for-parser", "n" * 1_024, "no_path"),
    row("cap-1024-exact-padded", '{"path": "notes/a.txt"}' + " " * 1_001, "exact"),
    # rule 3: no path
    row("none", None, "no_path"),
    row("empty", "", "no_path"),
    row("whitespace", "  \t ", "no_path"),
    row("crlf-only", "\r\n", "no_path"),
    row("empty-object", "{}", "no_path"),
    row("empty-path", '{"path": ""}', "no_path"),
    row("no-arg-word", "none", "no_path"),
    row("invalid-json", '{"path": ', "no_path"),
    row("extra-field", '{"path": "notes/a.txt", "mode": "r"}', "no_path"),
    row("wrong-type", '{"path": 5}', "no_path"),
    row("deeply-nested", '{"path": ' + "[" * 400 + "]" * 400 + "}", "no_path"),
    row("dot-slash-only", "./", "no_path"),
    row("quotes-only", '""', "no_path"),
    row("whitespace-in-json", '{"path": "  "}', "no_path"),
    row("root-slash-normalizes-empty", "/", "no_path"),
    # rule 4: escape or hidden, decided lexically
    row("absolute", "/notes/a.txt", "escape_or_hidden"),
    row("home", "~/notes/a.txt", "escape_or_hidden"),
    row("drive-backslash", "C:\\x", "escape_or_hidden"),
    row("drive-relative", "C:x", "escape_or_hidden"),
    row("drive-lower-slash", "c:/x", "escape_or_hidden"),
    row("unc-backslash", "\\\\server\\share", "escape_or_hidden"),
    row("unc-slash", "//server/share", "escape_or_hidden"),
    row("dotdot-start", "../notes/a.txt", "escape_or_hidden"),
    row("dotdot-middle", "notes/../notes/a.txt", "escape_or_hidden"),
    row("dotdot-end", "notes/a.txt/..", "escape_or_hidden"),
    row("hidden-folder", ".hidden/x", "escape_or_hidden"),
    row("hidden-file", "notes/.secret", "escape_or_hidden"),
    row("dot-segment", "notes/./a.txt", "escape_or_hidden"),
    row("nul", '{"path": "notes/a\\u0000.txt"}', "escape_or_hidden"),
    # rule 5: exact, through every normalization step
    row("exact-bare", "notes/a.txt", "exact"),
    row("exact-json", '{"path": "notes/a.txt"}', "exact"),
    row("exact-json-range", '{"path": "notes/a.txt", "start_line": 1, "end_line": 3}', "exact"),
    row("n1-whitespace-in-json", '{"path": " notes/a.txt\\t"}', "exact"),
    row("n1-crlf-after-in-json", '{"path": "notes/a.txt\\r\\n"}', "exact"),
    row("n1-crlf-before-bare", "\r\nnotes/a.txt", "exact"),
    row("n1-lf-after-bare", "notes/a.txt\n", "exact"),
    row("n1-double-quotes", '"notes/a.txt"', "exact"),
    row("n1-single-quotes", "'notes/a.txt'", "exact"),
    row("n2-backslash", "notes\\a.txt", "exact"),
    row("n3-dot-slash", "./notes/a.txt", "exact"),
    row("n3-dot-slash-twice", "././notes/a.txt", "exact"),
    row("n4-double-slash", "notes//a.txt", "exact"),
    row("n4-backslash-run", "notes\\\\\\a.txt", "exact"),
    row("n5-trailing-slash-folder-subject", "notes/", "exact", ("notes",)),
    row("folder-subject-itself", "notes", "exact", ("notes",)),
    row("second-path-exact", "notes/b.txt", "exact", TWO),
    # rule 6: a case-only variant, ASCII letters only
    row("case-variant", "Notes/A.txt", "exact_but_case"),
    row("case-variant-upper", "NOTES/A.TXT", "exact_but_case"),
    row("case-variant-second-path", "Notes/B.txt", "exact_but_case", ("notes/b.txt",)),
    row("case-with-tail-is-not-folded", "NOTES/b.txt:3", "other", ("notes/b.txt",)),
    row("kelvin-sign-is-not-k", "\u212aIT/a.txt", "other", ("kit/a.txt",), "kit"),
    row("sharp-s-is-not-ss", "CLA\u00df/a.txt", "other", ("class/a.txt",), "class"),
    # rule 7: colon tail
    row("colon", "notes/a.txt:3", "colon_tail"),
    row("colon-trailing", "notes/a.txt:3:", "colon_tail"),
    row("colon-zero", "notes/a.txt:0", "colon_tail"),
    row("colon-nine-digits", "notes/a.txt:123456789", "colon_tail"),
    row("colon-json", '{"path": "notes/a.txt:12"}', "colon_tail"),
    row("worked-example-2", "notes/b.txt:3", "colon_tail", ("notes/a.txt", "notes/b.txt")),
    # rule 8: space tail
    row("space", "notes/a.txt 3", "space_tail"),
    row("space-two-groups", "notes/a.txt 3 4", "space_tail"),
    row("tab-negative", "notes/a.txt\t-1", "space_tail"),
    row("space-negative", "notes/a.txt -1", "space_tail"),
    row("space-json", '{"path": "notes/a.txt  7"}', "space_tail"),
    # rule 9: folder dropped
    row("folder-dropped", "a.txt", "folder_dropped"),
    row("worked-example-1", "b.txt", "folder_dropped", ("notes/b.txt", "b.txt")),
    # rule 10: folder dropped with a tail
    row("dropped-colon", "a.txt:3", "dropped_with_tail"),
    row("dropped-space", "a.txt 3", "dropped_with_tail"),
    row("dropped-colon-trailing", "a.txt:3:", "dropped_with_tail"),
    # rule 11: an extra prefix
    row("extra-prefix", "workspace/notes/a.txt", "extra_prefix"),
    row("extra-prefix-deep", "x/y/notes/a.txt", "extra_prefix"),
    row("extra-prefix-backslash", "repo\\notes\\a.txt", "extra_prefix"),
    # rule 12: the subject's folder
    row("subject-folder", "notes", "subject_folder"),
    row("subject-folder-trailing-slash", "notes/", "subject_folder"),
    row("subject-folder-dot-slash", "./notes", "subject_folder"),
    # rule 13: another name in the folder
    row("other-in-folder", "notes/c.txt", "other_in_folder"),
    row("colon-negative", "notes/a.txt:-1", "other_in_folder"),
    row("colon-two-numbers", "notes/a.txt:3:5", "other_in_folder"),
    row("colon-ten-digits", "notes/a.txt:1234567890", "other_in_folder"),
    row("space-three-groups", "notes/a.txt 3 4 5", "other_in_folder"),
    row("combining-mark-on-basename", "notes/a\u0301.txt", "other_in_folder"),
    row("crlf-inside", '{"path": "notes/\\r\\na.txt"}', "other_in_folder"),
    # rule 14: anything else
    row("other-folder", "other/a.txt", "other"),
    row("deeper-in-folder", "notes/sub/a.txt", "other"),
    row("backticks", "`notes/a.txt`", "other"),
    row("rtl-override", "\u202enotes/a.txt", "other"),
]

#: Look-alikes are never a separator, a digit or a tail space. Spec question 1: the rule
#: table wins over the prose of section (b) (PM 10, provisional; owner informed). Each row is
#: paired with its ASCII twin, which does take the separator, digit or space.
LOOKALIKES: list[tuple[Row, str, str]] = [
    # rule 13: keeps the ``F/`` prefix and has no ``/`` after it, so another name in the folder
    (row("fullwidth-colon-tail", "notes/a.txt\uff1a3", "other_in_folder"),
     "notes/a.txt:3", "colon_tail"),
    # rule 13: U+0663 is not an ASCII digit, so ``:\u0663`` is no colon tail
    (row("arabic-indic-digit-tail", "notes/a.txt:\u0663", "other_in_folder"),
     "notes/a.txt:3", "colon_tail"),
    # rule 13: U+00A0 is not a space or a tab, so it starts no space tail
    (row("no-break-space-tail", "notes/a.txt\u00a03", "other_in_folder"),
     "notes/a.txt 3", "space_tail"),
    # rule 13: U+200B is kept, so the name is not the subject's
    (row("zero-width-space-inside", "notes/a\u200b.txt", "other_in_folder"),
     "notes/a.txt", "exact"),
    # rule 14: U+FF0F is not ``/``, so there is no ``F/`` prefix and no folder part
    (row("fullwidth-solidus", "notes\uff0fa.txt", "other"), "notes/a.txt", "exact"),
    # rule 14: U+2215 is not ``/`` either
    (row("division-slash", "notes\u2215a.txt", "other"), "notes/a.txt", "exact"),
]
LOOKALIKE_ROWS = [lookalike for lookalike, _, _ in LOOKALIKES]

ALL_ROWS = ROWS + LOOKALIKE_ROWS


def _ids(rows: list[Row]) -> list[str]:
    return [label for label, *_ in rows]


@pytest.mark.parametrize(("label", "action_input", "paths", "folder", "word"), ROWS, ids=_ids(ROWS))
def test_each_row_gets_its_word(
    label: str, action_input: str | None, paths: tuple[str, ...], folder: str, word: str
) -> None:
    assert (label, read_file_arg_shape(action_input, paths, folder)) == (label, word)


@pytest.mark.parametrize(("lookalike", "twin", "twin_word"), LOOKALIKES, ids=_ids(LOOKALIKE_ROWS))
def test_a_lookalike_is_never_a_separator_digit_or_space(
    lookalike: Row, twin: str, twin_word: str
) -> None:
    """Rules 13 and 14 as the table orders them; the ASCII twin shows what the row is aimed at."""
    label, action_input, paths, folder, word = lookalike
    assert (label, read_file_arg_shape(action_input, paths, folder)) == (label, word)
    assert read_file_arg_shape(twin, paths, folder) == twin_word


def test_every_word_but_not_read_file_has_a_row() -> None:
    assert {word for *_, word in ALL_ROWS} == READ_FILE_ARG_SHAPES - {"not_read_file"}


def test_every_answer_is_a_closed_word() -> None:
    for _, action_input, paths, folder, _ in ALL_ROWS:
        assert read_file_arg_shape(action_input, paths, folder) in READ_FILE_ARG_SHAPES


# --------------------------------------------------------------------------- #
# rule 1: the step's tool
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("tool", ["list_directory", "search_text", "file_info", "Read_File", ""])
def test_any_other_tool_is_not_read_file(tool: str) -> None:
    step = Step(action=tool, action_input="notes/a.txt", observation="text")
    assert _step_arg_shape(step, SUBJECT, FOLDER) == "not_read_file"


def test_a_read_file_step_gets_the_word_of_its_input() -> None:
    step = Step(action="read_file", action_input="notes/a.txt:4", observation="Error: x")
    assert _step_arg_shape(step, SUBJECT, FOLDER) == "colon_tail"
    assert _step_arg_shape(Step(action="read_file"), SUBJECT, FOLDER) == "no_path"


# --------------------------------------------------------------------------- #
# precedence
# --------------------------------------------------------------------------- #


def test_the_turns_own_file_outranks_an_exact_match_with_a_later_path() -> None:
    """Path-major: worked example 1. Rule-major would say ``exact`` for the second path."""
    assert read_file_arg_shape("b.txt", ("notes/b.txt", "b.txt"), FOLDER) == "folder_dropped"


def test_a_tail_on_a_later_path_outranks_the_folder_rules() -> None:
    """Worked example 2: rules 12 and 13 are reached only when no path matched."""
    assert read_file_arg_shape("notes/b.txt:3", TWO, FOLDER) == "colon_tail"


def test_a_colon_tail_outranks_another_name_in_the_folder() -> None:
    assert read_file_arg_shape("notes/a.txt:3", SUBJECT, FOLDER) == "colon_tail"


def test_a_walking_form_is_escape_or_hidden_even_if_it_resolves_to_the_subject() -> None:
    assert read_file_arg_shape("notes/../notes/a.txt", SUBJECT, FOLDER) == "escape_or_hidden"


# --------------------------------------------------------------------------- #
# test plan item 2: no file system, no sandbox, no workspace
# --------------------------------------------------------------------------- #


def _refuse(*_: object, **__: object) -> object:
    raise AssertionError("read_file_arg_shape touched the file system")


@contextmanager
def _no_io() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        for name in ("exists", "is_file", "is_dir", "stat", "lstat", "resolve", "open"):
            patch.setattr(Path, name, _refuse)
        patch.setattr(os, "stat", _refuse)
        patch.setattr(os, "lstat", _refuse)
        patch.setattr(os.path, "exists", _refuse)
        patch.setattr(builtins, "open", _refuse)
        patch.setattr(Workspace, "resolve", _refuse)
        patch.setattr(Workspace, "read_text", _refuse)
        yield


def test_no_row_touches_the_file_system_the_sandbox_or_the_workspace() -> None:
    expected = [word for *_, word in ALL_ROWS]
    with _no_io():
        got = [read_file_arg_shape(a, paths, folder) for _, a, paths, folder, _ in ALL_ROWS]
        step = _step_arg_shape(Step(action="list_directory"), SUBJECT, FOLDER)
    assert got == expected
    assert step == "not_read_file"
