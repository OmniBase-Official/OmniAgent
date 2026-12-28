"""Records schema version 2 and the reading of version 1 runs side by side (proposal A v2, 3.1).

Runs 1 and 2 (2026-12-25) were written with schema version 1, where any ``Error:`` observation
made the trial ``tool_error``. Run 3 onwards is written with version 2: ``tool_fault`` in its
place and one ``tool_ending`` word per tool call. The reader takes the version from each run's
own manifest, so a version 1 run reads, lists and deletes as it always did, and a run that mixes
the two is refused.

Every run here is written under ``tmp_path`` in a throwaway repository with invented values.
Runs 1 and 2 themselves are never opened. The test numbers are those of the proposal's section 4.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from types import ModuleType

import pytest

from tests.records_support import (
    START,
    Clock,
    Entropy,
    evaluation_line_v1,
    evaluation_line_v2,
    make_repo,
    plan,
    records_root,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import eval_records
import eval_retention
from eval_records import (
    EVALUATION_TRIAL_KEYS,
    EVALUATION_TRIAL_KEYS_V2,
    EXECUTION_STATUSES,
    EXECUTION_STATUSES_V2,
    STOP_REASONS,
    STOP_REASONS_V2,
    SUPPORTED_SCHEMA_VERSIONS,
    TOOL_ENDINGS,
    RecordReadError,
    RecordSchemaError,
    RunRecorder,
    check_evaluation_trial,
    check_manifest,
    check_outcome,
    check_withheld_trial,
    read_run,
    scan_runs,
)

PROJECT = Path(__file__).resolve().parent.parent
#: The commit whose writer wrote runs 1 and 2's schema (the proposal's line numbers are read there).
V1_WRITER_COMMIT = "f158116"
DAY = timedelta(days=1)


# --------------------------------------------------------------------------- #
# writers: the f158116 module itself, and today's writer held at version 1
# --------------------------------------------------------------------------- #


def _git_blob(spec: str) -> bytes | None:
    """A blob from this repository's object store, or None if the clone lacks it. Reads only."""
    git = shutil.which("git")
    if git is None:
        return None
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    done = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [git, "-C", str(PROJECT), "cat-file", "blob", spec],
        capture_output=True,
        env=env,
        check=False,
        timeout=60,
    )
    return done.stdout if done.returncode == 0 else None


def v1_writer_module(tmp_path: Path) -> ModuleType:
    """``scripts/eval_records.py`` exactly as ``f158116`` has it, loaded from ``tmp_path``.

    A shallow clone (a hosted CI checkout) does not hold that commit; the test is then skipped,
    and the companion test that holds today's writer at version 1 still runs.
    """
    source = _git_blob(f"{V1_WRITER_COMMIT}:scripts/eval_records.py")
    if source is None:
        pytest.skip(f"this clone does not hold {V1_WRITER_COMMIT}")
    folder = tmp_path / "v1-writer"
    folder.mkdir()
    path = folder / "eval_records_f158116.py"
    path.write_bytes(source)
    spec = importlib.util.spec_from_file_location("eval_records_f158116", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[spec.name]
    assert module.SCHEMA_VERSION == 1
    return module


def write_v1_run(
    recorder_class: type, repo: Path, *, started: object = START, entropy: int = 1
) -> Path:
    """A finished version 1 run shaped like run 2: one refusal stopped the cohort.

    Today's ``RunRecorder`` is held at version 1 while it writes; the f158116 one is version 1.
    """
    with pytest.MonkeyPatch.context() as patch:
        if recorder_class is RunRecorder:
            patch.setattr(eval_records, "SCHEMA_VERSION", 1)
        return _write_v1_run(recorder_class, repo, started=started, entropy=entropy)


def _write_v1_run(recorder_class: type, repo: Path, *, started: object, entropy: int) -> Path:
    recorder = recorder_class(
        records_root(repo),
        observer_kind="real",
        repository=repo,
        clock=Clock(started),  # type: ignore[arg-type]
        entropy=Entropy(entropy),
    )
    recorder.begin(plan())
    recorder.trial_started(task_id="task-a", variant="v1", repeat=1)
    recorder.accepted(evaluation_line_v1())
    recorder.trial_started(task_id="task-a", variant="v1", repeat=2)
    recorder.accepted(
        evaluation_line_v1(
            repeat=2,
            trial_id="d" * 64 + "/task-a/r2",
            tool_status=["error"],
            execution_status="tool_error",
            primary_outcome="tool_error",
        )
    )
    recorder.trial_started(task_id="task-a", variant="v1", repeat=3)
    recorder.withheld(
        task_id="task-a",
        variant="v1",
        repeat=3,
        reason="fixture_drift",
        execution_status="tool_error",
        tools_within_allowlist=True,
    )
    recorder.finish(stopped_on="tool_error", started=3, completed=1, failed=2)
    assert recorder.run_directory is not None
    return Path(recorder.run_directory)


def v2_run(repo: Path, *, entropy: int = 1) -> Path:
    """A finished version 2 run written by today's writer held at version 2, as run 3 was."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(eval_records, "SCHEMA_VERSION", 2)
        recorder = RunRecorder(
            records_root(repo),
            observer_kind="real",
            repository=repo,
            clock=Clock(),
            entropy=Entropy(entropy),
        )
        recorder.begin(plan())
        recorder.trial_started(task_id="task-a", variant="v1", repeat=1)
        recorder.accepted(evaluation_line_v2())
        recorder.finish(stopped_on=None, started=1, completed=1, failed=0)
    assert recorder.run_directory is not None
    return recorder.run_directory


def v1_run_of_one_start(repo: Path) -> Path:
    """A finished version 1 run whose only line is one that both versions accept.

    A line appended to it is then the only thing that can make the run unreadable, so a test
    that appends one is aimed at the table the reader picks, and at nothing else.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(eval_records, "SCHEMA_VERSION", 1)
        recorder = RunRecorder(
            records_root(repo),
            observer_kind="real",
            repository=repo,
            clock=Clock(),
            entropy=Entropy(),
        )
        recorder.begin(plan())
        recorder.trial_started(task_id="task-a", variant="v1", repeat=1)
        recorder.finish(stopped_on="interrupted", started=1, completed=0, failed=1)
    assert recorder.run_directory is not None
    return recorder.run_directory


def append_raw(run: Path, line: dict[str, object]) -> None:
    with (run / "trials.jsonl").open("ab") as handle:
        handle.write((json.dumps(line) + "\n").encode("ascii"))


# --------------------------------------------------------------------------- #
# 11 (schema part): the version 2 table
# --------------------------------------------------------------------------- #


def test_the_version_1_names_keep_their_version_1_values() -> None:
    # Version 3 (ruling 272) is written now; test_eval_records_v3.py holds its table.
    assert {1, 2, 3} == SUPPORTED_SCHEMA_VERSIONS
    assert eval_records.SCHEMA_VERSION == 3
    assert "tool_error" in EXECUTION_STATUSES
    assert "tool_fault" not in EXECUTION_STATUSES
    assert "tool_error" in STOP_REASONS
    assert "tool_fault" not in STOP_REASONS
    assert "tool_ending" not in EVALUATION_TRIAL_KEYS
    assert (EXECUTION_STATUSES - {"tool_error"}) | {"tool_fault"} == EXECUTION_STATUSES_V2
    assert (STOP_REASONS - {"tool_error"}) | {"tool_fault"} == STOP_REASONS_V2
    assert EVALUATION_TRIAL_KEYS | {"tool_ending"} == EVALUATION_TRIAL_KEYS_V2


def test_the_ending_vocabulary_is_table_1_2_with_rule_bs_three_words() -> None:
    assert {
        "ok",
        "refused_path",
        "refused_missing",
        "refused_directory",
        "refused_range",
        "refused_long_read",
        "refused_argument",
        "refused_input",
        "policy_unknown_final_like",
        "policy_unknown_near",
        "policy_unknown_other",
        "policy_not_allowed",
        "fault",
        "none",
    } == TOOL_ENDINGS


@pytest.mark.parametrize("word", sorted(TOOL_ENDINGS))
def test_version_2_accepts_every_ending_word(word: str) -> None:
    line = evaluation_line_v2(tools=["read_file"], tool_status=["ok"], tool_ending=[word])
    assert check_evaluation_trial(line, version=2) == line


def test_version_2_accepts_tool_fault_as_a_status_and_a_stop_reason() -> None:
    line = evaluation_line_v2(
        tool_status=["error"],
        tool_ending=["fault"],
        execution_status="tool_fault",
        primary_outcome="tool_fault",
    )
    assert check_evaluation_trial(line, version=2) == line
    withheld = {
        "record_type": "withheld_trial",
        "task_id": "task-a",
        "variant": "v1",
        "repeat": 1,
        "reason": "fixture_drift",
        "execution_status": "tool_fault",
        "tools_within_allowlist": True,
    }
    assert check_withheld_trial(withheld, version=2) == withheld


@pytest.mark.parametrize(
    "ending",
    [
        ["tool_error"],
        ["error"],
        ["refused"],
        ["policy_unknown_tool"],
        ["OK"],
        ["ok "],
        [],
        ["ok", "ok"],
        "ok",
        [None],
        [1],
        [True],
        None,
    ],
)
def test_version_2_refuses_any_other_ending(ending: object) -> None:
    with pytest.raises(RecordSchemaError):
        check_evaluation_trial(evaluation_line_v2(tool_ending=ending), version=2)


def test_version_2_refuses_the_version_1_status_word() -> None:
    line = evaluation_line_v2(
        tool_status=["error"],
        tool_ending=["fault"],
        execution_status="tool_error",
        primary_outcome="tool_error",
    )
    with pytest.raises(RecordSchemaError):
        check_evaluation_trial(line, version=2)


def test_the_writer_held_at_version_2_writes_version_2(tmp_path: Path) -> None:
    run = v2_run(make_repo(tmp_path))
    manifest = json.loads((run / "manifest.json").read_text(encoding="ascii"))
    outcome = json.loads((run / "outcome.json").read_text(encoding="ascii"))
    assert manifest["schema_version"] == 2
    assert outcome["schema_version"] == 2
    reading = read_run(run)
    assert reading.complete
    assert reading.lines[1]["tool_ending"] == ["ok"]


def test_the_writer_refuses_a_version_1_line(tmp_path: Path) -> None:
    recorder = RunRecorder(
        records_root(make_repo(tmp_path)),
        observer_kind="fake",
        repository=tmp_path / "repo",
        clock=Clock(),
        entropy=Entropy(),
    )
    recorder.begin(plan())
    with pytest.raises(RecordSchemaError):
        recorder.accepted(evaluation_line_v1())
    with pytest.raises(RecordSchemaError):
        recorder.finish(stopped_on="tool_error", started=0, completed=0, failed=0)


@pytest.mark.parametrize("version", [0, 4, -1, True, 2.0, "2", None])
def test_a_manifest_names_a_supported_version_as_an_exact_integer(
    tmp_path: Path, version: object
) -> None:
    run = v2_run(make_repo(tmp_path))
    manifest = json.loads((run / "manifest.json").read_text(encoding="ascii"))
    manifest["schema_version"] = version
    with pytest.raises(RecordSchemaError):
        check_manifest(manifest)


@pytest.mark.parametrize("version", [0, 4, True, "1"])
def test_a_check_against_an_unsupported_version_is_a_schema_error(version: object) -> None:
    with pytest.raises(RecordSchemaError):
        check_evaluation_trial(evaluation_line_v2(), version=version)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# 13: a version 1 run is read with every line accepted
# --------------------------------------------------------------------------- #


def _assert_reads_as_version_1(run: Path) -> None:
    reading = read_run(run)
    assert reading.manifest["schema_version"] == 1
    assert reading.outcome is not None
    assert reading.outcome["stopped_on"] == "tool_error"
    assert [line["record_type"] for line in reading.lines] == [
        "trial_started",
        "evaluation_trial",
        "trial_started",
        "evaluation_trial",
        "trial_started",
        "withheld_trial",
    ]
    assert reading.lines[3]["execution_status"] == "tool_error"
    assert all("tool_ending" not in line for line in reading.lines)
    # Stopped, as run 2 was; nothing else is wrong with it.
    assert reading.problems == ("stopped",)


def test_a_run_written_by_the_f158116_writer_is_read_with_every_line(tmp_path: Path) -> None:
    old = v1_writer_module(tmp_path)
    run = write_v1_run(old.RunRecorder, make_repo(tmp_path))
    _assert_reads_as_version_1(run)


def test_a_run_written_at_version_1_by_todays_writer_is_read_with_every_line(
    tmp_path: Path,
) -> None:
    run = write_v1_run(RunRecorder, make_repo(tmp_path))
    _assert_reads_as_version_1(run)


def test_todays_writer_at_version_1_writes_what_the_f158116_writer_wrote(tmp_path: Path) -> None:
    old = v1_writer_module(tmp_path)
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    old_run = write_v1_run(old.RunRecorder, make_repo(first))
    new_run = write_v1_run(RunRecorder, make_repo(second))
    for name in ("manifest.json", "trials.jsonl", "outcome.json"):
        assert (old_run / name).read_bytes() == (new_run / name).read_bytes(), name


# --------------------------------------------------------------------------- #
# 14: the retention script lists and deletes a version 1 run
# --------------------------------------------------------------------------- #


def _writer(kind: str, tmp_path: Path) -> type:
    return v1_writer_module(tmp_path).RunRecorder if kind == "f158116" else RunRecorder


@pytest.mark.parametrize("kind", ["f158116", "today-at-v1"])
def test_a_version_1_run_is_listed_as_ok_and_deleted_on_its_date(
    tmp_path: Path, kind: str, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    run = write_v1_run(_writer(kind, tmp_path), repo)
    root = records_root(repo)
    entries = scan_runs(root, START + 95 * DAY)
    assert [(entry.readable, entry.expired) for entry in entries] == [(True, True)]

    def script(*arguments: str) -> int:
        return eval_retention.main(
            ["--root", str(root), *arguments], repository=repo, clock=Clock(START + 95 * DAY)
        )

    assert script("list") == 0
    listing = capsys.readouterr().out.splitlines()
    assert listing[0] == f"{run.name} age_days=95 expired=yes complete=no state=ok"

    assert script("delete", "--expired", "--apply") == 0
    assert not run.exists()
    ledger = (root / "deletions.jsonl").read_text(encoding="ascii").splitlines()
    assert len(ledger) == 1
    assert json.loads(ledger[0])["run_id"] == run.name


# --------------------------------------------------------------------------- #
# 15: each version's lines are checked against that version's own table
# --------------------------------------------------------------------------- #


def test_a_version_2_line_without_tool_ending_is_refused_in_a_version_2_run(
    tmp_path: Path,
) -> None:
    run = v2_run(make_repo(tmp_path))
    append_raw(run, evaluation_line_v1(repeat=2))
    with pytest.raises(RecordReadError):
        read_run(run)


def test_a_line_with_tool_ending_is_refused_in_a_version_1_run(tmp_path: Path) -> None:
    run = v1_run_of_one_start(make_repo(tmp_path))
    assert read_run(run).manifest["schema_version"] == 1
    append_raw(run, evaluation_line_v2())
    with pytest.raises(RecordReadError):
        read_run(run)


def test_a_withheld_tool_fault_is_refused_in_a_version_1_run(tmp_path: Path) -> None:
    """A withheld line has the same keys in both versions: only its status word differs."""
    run = v1_run_of_one_start(make_repo(tmp_path))
    append_raw(
        run,
        {
            "record_type": "withheld_trial",
            "task_id": "task-a",
            "variant": "v1",
            "repeat": 1,
            "reason": "fixture_drift",
            "execution_status": "tool_fault",
            "tools_within_allowlist": True,
        },
    )
    with pytest.raises(RecordReadError):
        read_run(run)


def test_tool_fault_is_refused_in_a_version_1_run(tmp_path: Path) -> None:
    run = v1_run_of_one_start(make_repo(tmp_path))
    append_raw(
        run,
        evaluation_line_v1(
            repeat=2,
            tool_status=["error"],
            execution_status="tool_fault",
            primary_outcome="tool_fault",
        ),
    )
    with pytest.raises(RecordReadError):
        read_run(run)


def test_tool_error_is_refused_in_a_version_2_run(tmp_path: Path) -> None:
    run = v2_run(make_repo(tmp_path))
    append_raw(
        run,
        evaluation_line_v2(
            repeat=2,
            tool_status=["error"],
            tool_ending=["fault"],
            execution_status="tool_error",
            primary_outcome="tool_error",
        ),
    )
    with pytest.raises(RecordReadError):
        read_run(run)


def test_each_stop_word_is_refused_in_the_other_versions_outcome() -> None:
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
    assert check_outcome({**base, "schema_version": 1, "stopped_on": "tool_error"}, version=1)
    assert check_outcome({**base, "schema_version": 2, "stopped_on": "tool_fault"}, version=2)
    with pytest.raises(RecordSchemaError):
        check_outcome({**base, "schema_version": 1, "stopped_on": "tool_fault"}, version=1)
    with pytest.raises(RecordSchemaError):
        check_outcome({**base, "schema_version": 2, "stopped_on": "tool_error"}, version=2)


# --------------------------------------------------------------------------- #
# 16: a run mixes versions only to be refused
# --------------------------------------------------------------------------- #


def test_a_version_1_manifest_with_version_2_lines_is_refused(tmp_path: Path) -> None:
    run = v1_run_of_one_start(make_repo(tmp_path))
    # Lines that each table alone accepts: a status both versions share, a word only v2 has.
    append_raw(run, evaluation_line_v2(repeat=2, tool_ending=["ok"]))
    with pytest.raises(RecordReadError):
        read_run(run)


def test_an_outcome_that_names_another_version_than_its_manifest_is_refused(
    tmp_path: Path,
) -> None:
    run = v2_run(make_repo(tmp_path))
    path = run / "outcome.json"
    outcome = json.loads(path.read_text(encoding="ascii"))
    outcome["schema_version"] = 1
    path.write_text(json.dumps(outcome), encoding="ascii")
    with pytest.raises(RecordReadError):
        read_run(run)


# --------------------------------------------------------------------------- #
# 17: the frozen reporter, run from f158116's own files, still reports a version 1 run;
# this tree's reporter v2 refuses it (ruling 267, choice 2)
# --------------------------------------------------------------------------- #

#: The LF SHA-256 of the reporter frozen for runs 1 and 2 (ruling 244).
FROZEN_REPORTER_SHA256 = "94efb29ee46d4554d6268cc5177132e7b8be79337c95c494626f2314085ca0ab"


def test_the_frozen_reporter_reports_a_version_1_run_and_reporter_v2_refuses_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Characterization of the snapshot-tree rule: runs 1 and 2 are reported from f158116.

    The repository the run lives in is given f158116's ``scripts/cohort_report.py`` and
    ``scripts/eval_records.py``, and the reporter runs in its own isolated interpreter, so it
    reads with the version 1 reader it was frozen with: it reports a clean version 1 run as
    complete. This tree's reporter is reporter v3, which reads version 3 runs only, so it
    refuses the same run with exit status 2 and one fixed line (ruling 267, choice 2; ruling
    272, question 3).
    """
    import hashlib  # noqa: PLC0415 - only this test hashes a blob

    from tests import test_cohort_report as report_tests  # noqa: PLC0415 - its run builder

    reporter = _git_blob(f"{V1_WRITER_COMMIT}:scripts/cohort_report.py")
    writer = _git_blob(f"{V1_WRITER_COMMIT}:scripts/eval_records.py")
    if reporter is None or writer is None:
        pytest.skip(f"this clone does not hold {V1_WRITER_COMMIT}")
    assert hashlib.sha256(reporter).hexdigest() == FROZEN_REPORTER_SHA256

    repo, _, run_id = report_tests.write_run_v1(tmp_path)
    scripts = repo / "scripts"
    scripts.mkdir()
    (scripts / "cohort_report.py").write_bytes(reporter)
    (scripts / "eval_records.py").write_bytes(writer)
    freeze_path = tmp_path / "freeze.json"
    freeze_path.write_text(
        json.dumps(report_tests._freeze_json(report_tests.freeze())), encoding="utf-8"
    )

    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    frozen = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-I", str(scripts / "cohort_report.py"), run_id, str(freeze_path)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=120,
    )

    import cohort_report  # noqa: PLC0415 - this tree's reporter v3, over the reader

    code = cohort_report.main([run_id, str(freeze_path)], repository=repo)
    today = capsys.readouterr().out
    assert frozen.returncode == 0
    assert "status: COMPLETE" in frozen.stdout.splitlines()
    assert code == cohort_report.EXIT_UNREADABLE == 2
    assert today.splitlines() == ["the run is not schema version 3"]
