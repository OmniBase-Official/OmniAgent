"""Records schema version 3: one closed ``read_file_arg_shape`` word per tool call (ruling 272).

The amendment (``proposed-contract-amendment-read-file-arg-shape-2026-12-28.md``, sections (b)
and (d)) adds one key to an accepted trial: a list as long as ``tools``, each item one word of a
closed set of 13, with ``not_read_file`` exactly where the tool is not ``read_file``. The word is
the whole record of the argument. Runs of versions 1 and 2 keep their own tables.

Every run here is written under ``tmp_path`` in a throwaway repository with invented values.
Test plan item 3 of the amendment's section (f).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from tests.records_support import (
    Clock,
    Entropy,
    evaluation_line,
    evaluation_line_v1,
    evaluation_line_v2,
    make_repo,
    plan,
    records_root,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import eval_records
from eval_records import (
    EVALUATION_TRIAL_KEYS_V2,
    EVALUATION_TRIAL_KEYS_V3,
    EXECUTION_STATUSES_V2,
    READ_FILE_ARG_SHAPES,
    STOP_REASONS_V2,
    SUPPORTED_SCHEMA_VERSIONS,
    RecordReadError,
    RecordSchemaError,
    RunRecorder,
    check_evaluation_trial,
    check_outcome,
    read_run,
)

#: The 13 words of the amendment's section (b), rule 2 and rule 14 sharing ``other``.
THIRTEEN_WORDS = frozenset(
    {
        "not_read_file",
        "other",
        "no_path",
        "escape_or_hidden",
        "exact",
        "exact_but_case",
        "colon_tail",
        "space_tail",
        "folder_dropped",
        "dropped_with_tail",
        "extra_prefix",
        "subject_folder",
        "other_in_folder",
    }
)
SHAPE_WORDS = sorted(THIRTEEN_WORDS - {"not_read_file"})


def _run(repo: Path, line: dict[str, object], *, version: int | None = None) -> Path:
    """A finished one-trial run; the writer is held at ``version`` when one is given."""
    with pytest.MonkeyPatch.context() as patch:
        if version is not None:
            patch.setattr(eval_records, "SCHEMA_VERSION", version)
        recorder = RunRecorder(
            records_root(repo),
            observer_kind="real",
            repository=repo,
            clock=Clock(),
            entropy=Entropy(),
        )
        recorder.begin(plan())
        recorder.trial_started(task_id="task-a", variant="v1", repeat=1)
        recorder.accepted(line)
        recorder.finish(stopped_on=None, started=1, completed=1, failed=0)
    assert recorder.run_directory is not None
    return recorder.run_directory


def _append(run: Path, line: dict[str, object]) -> None:
    with (run / "trials.jsonl").open("ab") as handle:
        handle.write((json.dumps(line) + "\n").encode("ascii"))


# --------------------------------------------------------------------------- #
# the version 3 table
# --------------------------------------------------------------------------- #


def test_version_3_is_written_and_versions_1_and_2_are_still_read() -> None:
    assert eval_records.SCHEMA_VERSION == 3
    assert {1, 2, 3} == SUPPORTED_SCHEMA_VERSIONS
    assert EVALUATION_TRIAL_KEYS_V2 | {"read_file_arg_shape"} == EVALUATION_TRIAL_KEYS_V3
    assert "read_file_arg_shape" not in EVALUATION_TRIAL_KEYS_V2


def test_the_closed_set_is_the_amendments_13_words() -> None:
    assert len(READ_FILE_ARG_SHAPES) == 13
    assert THIRTEEN_WORDS == READ_FILE_ARG_SHAPES
    assert all(word.isascii() and word.islower() for word in READ_FILE_ARG_SHAPES)


def test_version_3_has_version_2s_statuses_and_stop_reasons() -> None:
    line = evaluation_line(
        tool_status=["error"],
        tool_ending=["fault"],
        execution_status="tool_fault",
        primary_outcome="tool_fault",
    )
    assert check_evaluation_trial(line, version=3) == line
    for status in EXECUTION_STATUSES_V2:
        assert check_evaluation_trial(evaluation_line(execution_status=status), version=3)
    base = {
        "run_id": "20260105T083015Z-00000001",
        "ended_at": "2026-01-05T08:30:15Z",
        "complete": False,
        "started": 1,
        "completed": 0,
        "failed": 1,
        "records_written": 1,
        "withheld": 0,
        "trials_sha256": "0" * 64,
    }
    for reason in STOP_REASONS_V2:
        assert check_outcome({**base, "schema_version": 3, "stopped_on": reason}, version=3)
    with pytest.raises(RecordSchemaError):
        check_outcome({**base, "schema_version": 3, "stopped_on": "tool_error"}, version=3)


@pytest.mark.parametrize("word", SHAPE_WORDS)
def test_version_3_accepts_every_shape_word_at_a_read_file_call(word: str) -> None:
    line = evaluation_line(tools=["read_file"], read_file_arg_shape=[word])
    assert check_evaluation_trial(line, version=3) == line


@pytest.mark.parametrize("tool", ["list_directory", "search_text", "unknown"])
def test_version_3_accepts_not_read_file_at_any_other_call(tool: str) -> None:
    line = evaluation_line(
        tools=["read_file", tool],
        tool_status=["ok", "ok"],
        tool_ending=["ok", "ok"],
        read_file_arg_shape=["colon_tail", "not_read_file"],
    )
    assert check_evaluation_trial(line, version=3) == line


def test_version_3_accepts_an_empty_list_when_no_tool_was_called() -> None:
    line = evaluation_line(tools=[], tool_status=[], tool_ending=[], read_file_arg_shape=[])
    assert check_evaluation_trial(line, version=3) == line


def test_a_version_3_trial_without_the_key_is_refused() -> None:
    line = evaluation_line()
    del line["read_file_arg_shape"]
    with pytest.raises(RecordSchemaError):
        check_evaluation_trial(line, version=3)


@pytest.mark.parametrize(
    "word",
    ["Exact", "exact ", " exact", "", "exact_case", "directory", "refused_path", "ok", "none"],
)
def test_a_word_outside_the_set_is_refused(word: str) -> None:
    with pytest.raises(RecordSchemaError):
        check_evaluation_trial(evaluation_line(read_file_arg_shape=[word]), version=3)


@pytest.mark.parametrize("item", [None, 1, True, 0.0])
def test_an_item_that_is_not_a_string_is_refused(item: object) -> None:
    with pytest.raises(RecordSchemaError):
        check_evaluation_trial(evaluation_line(read_file_arg_shape=[item]), version=3)


@pytest.mark.parametrize("shapes", [[], ["exact", "exact"], "exact", None, 1])
def test_a_list_of_another_length_than_tools_is_refused(shapes: object) -> None:
    with pytest.raises(RecordSchemaError):
        check_evaluation_trial(evaluation_line(read_file_arg_shape=shapes), version=3)


def test_not_read_file_at_a_read_file_call_is_refused() -> None:
    line = evaluation_line(tools=["read_file"], read_file_arg_shape=["not_read_file"])
    with pytest.raises(RecordSchemaError):
        check_evaluation_trial(line, version=3)


@pytest.mark.parametrize("word", SHAPE_WORDS)
def test_a_shape_word_at_another_call_is_refused(word: str) -> None:
    line = evaluation_line(
        tools=["read_file", "list_directory"],
        tool_status=["ok", "ok"],
        tool_ending=["ok", "ok"],
        read_file_arg_shape=["exact", word],
    )
    with pytest.raises(RecordSchemaError):
        check_evaluation_trial(line, version=3)


def test_a_version_2_line_is_refused_against_version_3() -> None:
    with pytest.raises(RecordSchemaError):
        check_evaluation_trial(evaluation_line_v2(), version=3)


def test_a_version_3_line_is_refused_against_versions_1_and_2() -> None:
    with pytest.raises(RecordSchemaError):
        check_evaluation_trial(evaluation_line(), version=2)
    with pytest.raises(RecordSchemaError):
        check_evaluation_trial(evaluation_line(), version=1)


# --------------------------------------------------------------------------- #
# runs: the writer writes version 3; each run is read against its own table
# --------------------------------------------------------------------------- #


def test_the_writer_writes_version_3(tmp_path: Path) -> None:
    run = _run(make_repo(tmp_path), evaluation_line(read_file_arg_shape=["space_tail"]))
    manifest = json.loads((run / "manifest.json").read_text(encoding="ascii"))
    outcome = json.loads((run / "outcome.json").read_text(encoding="ascii"))
    assert manifest["schema_version"] == 3
    assert outcome["schema_version"] == 3
    reading = read_run(run)
    assert reading.complete
    assert reading.lines[1]["read_file_arg_shape"] == ["space_tail"]


def test_the_writer_refuses_a_version_2_line(tmp_path: Path) -> None:
    recorder = RunRecorder(
        records_root(make_repo(tmp_path)),
        observer_kind="fake",
        repository=tmp_path / "repo",
        clock=Clock(),
        entropy=Entropy(),
    )
    recorder.begin(plan())
    recorder.trial_started(task_id="task-a", variant="v1", repeat=1)
    with pytest.raises(RecordSchemaError):
        recorder.accepted(evaluation_line_v2())


def test_a_version_2_run_is_read_against_its_own_table(tmp_path: Path) -> None:
    run = _run(make_repo(tmp_path), evaluation_line_v2(), version=2)
    reading = read_run(run)
    assert reading.manifest["schema_version"] == 2
    assert reading.complete
    assert "read_file_arg_shape" not in reading.lines[1]
    assert reading.lines[1]["tool_ending"] == ["ok"]


def test_a_version_1_run_is_read_against_its_own_table(tmp_path: Path) -> None:
    run = _run(make_repo(tmp_path), evaluation_line_v1(), version=1)
    reading = read_run(run)
    assert reading.manifest["schema_version"] == 1
    assert reading.complete
    assert "read_file_arg_shape" not in reading.lines[1]
    assert "tool_ending" not in reading.lines[1]


def test_an_appended_valid_line_is_read_so_the_refusals_below_are_about_the_table(
    tmp_path: Path,
) -> None:
    """The control for the refusals below: appending alone does not make a run unreadable."""
    run = _run(make_repo(tmp_path), evaluation_line())
    _append(run, evaluation_line(repeat=2, read_file_arg_shape=["other"]))
    reading = read_run(run)
    assert reading.lines[-1]["read_file_arg_shape"] == ["other"]
    assert "trials_changed" in reading.problems


def test_a_version_3_line_is_refused_in_a_version_2_run(tmp_path: Path) -> None:
    run = _run(make_repo(tmp_path), evaluation_line_v2(), version=2)
    _append(run, evaluation_line(repeat=2))
    with pytest.raises(RecordReadError):
        read_run(run)


def test_a_version_3_line_is_refused_in_a_version_1_run(tmp_path: Path) -> None:
    run = _run(make_repo(tmp_path), evaluation_line_v1(), version=1)
    _append(run, evaluation_line(repeat=2))
    with pytest.raises(RecordReadError):
        read_run(run)


def test_a_version_2_line_is_refused_in_a_version_3_run(tmp_path: Path) -> None:
    run = _run(make_repo(tmp_path), evaluation_line())
    _append(run, evaluation_line_v2(repeat=2))
    with pytest.raises(RecordReadError):
        read_run(run)


def test_a_bad_shape_word_on_disk_makes_a_version_3_run_unreadable(tmp_path: Path) -> None:
    run = _run(make_repo(tmp_path), evaluation_line())
    _append(run, evaluation_line(repeat=2, read_file_arg_shape=["somewhere"]))
    with pytest.raises(RecordReadError):
        read_run(run)
