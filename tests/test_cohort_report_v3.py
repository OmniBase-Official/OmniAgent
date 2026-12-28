"""Reporter v3: schema version 3 runs and the argument-shape counts (ruling 272).

Test plan item 5 of the amendment of 2026-12-28, section (f): a version 3 run is read and a
version 2 run gets the one-line refusal (``test_cohort_report.py``); the new count lines list
all 13 words with zero counts shown; and the report is byte-identical to reporter v2's outside
those lines, so no gate, metric or trigger moved. The counts are descriptive only.

Every run is written under ``tmp_path`` through the real writer with invented values.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.records_support import evaluation_line
from tests.test_cohort_report import (
    Line,
    _freeze_json,
    chain,
    freeze,
    where,
    write_run,
    write_run_v2,
)
from tests.test_eval_records_v2 import _git_blob

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import cohort_report as cr

#: The integration commit before ruling 272's slices: reporter v2 and the writer it read with.
REPORTER_V2_COMMIT = "93e4612"
HEAD = "      read_file calls by argument shape:"
CROSS = "      read_file calls ending "
RF = "read_file"


def _block(lines: tuple[str, ...] | list[str]) -> tuple[int, int]:
    """Where the argument-shape lines start and end; the rest is reporter v2's report."""
    start = next(index for index, line in enumerate(lines) if line.startswith(HEAD))
    end = start + 1
    while end < len(lines) and (lines[end].startswith(CROSS) or lines[end].startswith("        ")):
        end += 1
    return start, end


def _outside(lines: tuple[str, ...] | list[str]) -> list[str]:
    start, end = _block(lines)
    return [*lines[:start], *lines[end:]]


def _groups(lines: tuple[str, ...]) -> dict[str, dict[str, int]]:
    """Each count list in the block, by its head, parsed back into ``{word: count}``."""
    start, end = _block(lines)
    groups: dict[str, list[str]] = {}
    current = ""
    for line in lines[start:end]:
        text = line
        if not line.startswith("        "):
            head, _, text = line.partition(":")
            current = head.strip()
        groups.setdefault(current, []).append(text)
    parsed: dict[str, dict[str, int]] = {}
    for head, parts in groups.items():
        items = [item.strip() for item in " ".join(parts).split(",")]
        counts = [item.rsplit(" ", 1) for item in items]
        parsed[head] = {word: int(number) for word, number in counts}
        assert [word for word, _ in counts] == list(cr.ARG_SHAPE_WORDS), head
    return parsed


def _report(tmp_path: Path, change: Callable[[Line], Line | None] | None = None) -> cr.Report:
    repo, root, run_id = write_run(tmp_path, change=change)
    return cr.build_report(root, run_id, freeze(), repository=repo)


SHAPED = chain(
    where(
        "task-00",
        1,
        tools=[RF, RF, RF],
        tool_status=["error", "error", "ok"],
        tool_ending=["refused_missing", "refused_missing", "ok"],
        read_file_arg_shape=["colon_tail", "folder_dropped", "exact"],
    ),
    where(
        "task-01",
        2,
        allowlist=[RF, "list_directory"],
        tools=["list_directory", RF],
        tool_status=["ok", "ok"],
        tool_ending=["ok", "ok"],
        read_file_arg_shape=["not_read_file", "space_tail"],
    ),
    where(
        "task-02",
        3,
        tool_status=["error"],
        tool_ending=["refused_path"],
        read_file_arg_shape=["escape_or_hidden"],
    ),
)


def _without_shapes(change: Callable[[Line], Line | None]) -> Callable[[Line], Line | None]:
    """The same change for a version 2 line, which has no ``read_file_arg_shape``."""

    def changed(line: Line) -> Line | None:
        result = change(line)
        if result is not None:
            result.pop("read_file_arg_shape", None)
        return result

    return changed


# --------------------------------------------------------------------------- #
# the new lines
# --------------------------------------------------------------------------- #


def test_a_clean_run_lists_all_13_words_with_zero_counts(tmp_path: Path) -> None:
    report = _report(tmp_path)
    assert report.exit_code == cr.EXIT_COMPLETE
    groups = _groups(report.lines)
    assert list(groups) == [
        "read_file calls by argument shape",
        "read_file calls ending ok, by argument shape",
    ]
    expected = dict.fromkeys(cr.ARG_SHAPE_WORDS, 0) | {"exact": 36}
    assert groups["read_file calls by argument shape"] == expected
    assert groups["read_file calls ending ok, by argument shape"] == expected


def test_the_lines_sit_right_below_m7d_and_no_count_is_cut(tmp_path: Path) -> None:
    lines = _report(tmp_path).lines
    start, end = _block(lines)
    assert lines[start - 1].startswith(
        "      calls with an unregistered tool name, by rule B word: "
    )
    assert all(len(line) < cr._LINE_WIDTH for line in lines[start:end])
    first = " not_read_file 0, no_path 0, escape_or_hidden 0, exact 36, exact_but_case 0,"
    second = "colon_tail 0, space_tail 0, folder_dropped 0, dropped_with_tail 0, extra_prefix 0,"
    cross = " not_read_file 0, no_path 0, escape_or_hidden 0, exact 36,"
    cross_second = "exact_but_case 0, colon_tail 0, space_tail 0, folder_dropped 0, "
    assert lines[start:end] == (
        HEAD + first,
        "        " + second + " subject_folder 0,",
        "        other_in_folder 0, other 0",
        CROSS + "ok, by argument shape:" + cross,
        "        " + cross_second + "dropped_with_tail 0, extra_prefix 0,",
        "        subject_folder 0, other_in_folder 0, other 0",
    )


def test_read_file_calls_are_counted_by_shape_and_by_ending(tmp_path: Path) -> None:
    report = _report(tmp_path, SHAPED)
    assert report.exit_code == cr.EXIT_COMPLETE
    groups = _groups(report.lines)
    zero = dict.fromkeys(cr.ARG_SHAPE_WORDS, 0)
    assert groups == {
        "read_file calls by argument shape": zero
        | {
            "exact": 34,
            "colon_tail": 1,
            "folder_dropped": 1,
            "space_tail": 1,
            "escape_or_hidden": 1,
        },
        "read_file calls ending ok, by argument shape": zero | {"exact": 34, "space_tail": 1},
        "read_file calls ending refused_missing, by argument shape": zero
        | {"colon_tail": 1, "folder_dropped": 1},
        "read_file calls ending refused_path, by argument shape": zero | {"escape_or_hidden": 1},
    }


def test_a_run_with_no_read_file_call_still_lists_the_zero_counts(tmp_path: Path) -> None:
    def no_calls(line: Line) -> Line:
        line.update(tools=[], tool_status=[], tool_ending=[], read_file_arg_shape=[])
        return line

    groups = _groups(_report(tmp_path, no_calls).lines)
    assert groups == {"read_file calls by argument shape": dict.fromkeys(cr.ARG_SHAPE_WORDS, 0)}


# --------------------------------------------------------------------------- #
# descriptive only: no gate, metric or trigger reads them
# --------------------------------------------------------------------------- #


def test_the_shapes_move_nothing_outside_their_own_lines(tmp_path: Path) -> None:
    """Every call recorded as ``other`` instead of ``exact``: only the new lines differ."""

    def all_other(line: Line) -> Line:
        tools = line["tools"]
        assert type(tools) is list
        line["read_file_arg_shape"] = ["other" if tool == RF else "not_read_file" for tool in tools]
        return line

    (tmp_path / "clean").mkdir()
    (tmp_path / "other").mkdir()
    clean = _report(tmp_path / "clean")
    other = _report(tmp_path / "other", all_other)
    assert other.exit_code == clean.exit_code == cr.EXIT_COMPLETE
    assert _outside(other.lines) == _outside(clean.lines)
    assert _groups(other.lines)["read_file calls by argument shape"]["other"] == 36


def _reporter_v2_stdout(repo: Path, run_id: str, tmp_path: Path) -> str:
    reporter = _git_blob(f"{REPORTER_V2_COMMIT}:scripts/cohort_report.py")
    writer = _git_blob(f"{REPORTER_V2_COMMIT}:scripts/eval_records.py")
    if reporter is None or writer is None:
        pytest.skip(f"this clone does not hold {REPORTER_V2_COMMIT}")
    scripts = repo / "scripts"
    scripts.mkdir()
    (scripts / "cohort_report.py").write_bytes(reporter)
    (scripts / "eval_records.py").write_bytes(writer)
    freeze_path = tmp_path / "freeze-v2.json"
    freeze_path.write_text(json.dumps(_freeze_json(freeze())), encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    done = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-I", str(scripts / "cohort_report.py"), run_id, str(freeze_path)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=120,
    )
    assert done.returncode == cr.EXIT_COMPLETE, done.stdout[-300:]
    return done.stdout


@pytest.mark.parametrize("shaped", [False, True], ids=["clean", "shaped"])
def test_the_report_is_byte_identical_to_reporter_v2_outside_the_new_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], shaped: bool
) -> None:
    """Reporter v2 at 93e4612, run from its own files on the same run written at version 2."""
    change = SHAPED if shaped else None
    (tmp_path / "v2").mkdir()
    (tmp_path / "v3").mkdir()
    v2_repo, _, v2_id = write_run_v2(
        tmp_path / "v2", change=_without_shapes(change) if change else None
    )
    v3_repo, _, v3_id = write_run(tmp_path / "v3", change=change)
    assert v2_id == v3_id
    before = _reporter_v2_stdout(v2_repo, v2_id, tmp_path)

    freeze_path = tmp_path / "freeze-v3.json"
    freeze_path.write_text(json.dumps(_freeze_json(freeze())), encoding="utf-8")
    assert cr.main([v3_id, str(freeze_path)], repository=v3_repo) == cr.EXIT_COMPLETE
    after = capsys.readouterr().out

    kept = _outside(after.splitlines())
    assert "".join(line + "\n" for line in kept) == before
    start, end = _block(after.splitlines())
    assert end - start >= 3


# --------------------------------------------------------------------------- #
# trial_from_line reads the list, and refuses one that does not fit
# --------------------------------------------------------------------------- #


def test_a_line_is_read_with_its_shapes() -> None:
    trial = cr.trial_from_line(evaluation_line(read_file_arg_shape=["dropped_with_tail"]))
    assert trial is not None
    assert trial.read_file_arg_shape == ("dropped_with_tail",)


@pytest.mark.parametrize(
    "shapes",
    [None, "exact", [], ["exact", "exact"], ["somewhere"], ["not_read_file"], [1]],
    ids=["missing", "string", "short", "long", "unknown-word", "misplaced", "not-a-string"],
)
def test_a_line_whose_shapes_do_not_fit_is_malformed(shapes: object) -> None:
    line = evaluation_line()
    if shapes is None:
        del line["read_file_arg_shape"]
    else:
        line["read_file_arg_shape"] = shapes
    assert cr.trial_from_line(line) is None


def test_a_shape_word_at_another_tool_is_malformed() -> None:
    line = evaluation_line(
        tools=["list_directory"],
        tool_status=["ok"],
        tool_ending=["ok"],
        read_file_arg_shape=["exact"],
    )
    assert cr.trial_from_line(line) is None
    line["read_file_arg_shape"] = ["not_read_file"]
    assert cr.trial_from_line(line) is not None
