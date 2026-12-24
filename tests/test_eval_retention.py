"""The operator script that lists run folders and deletes the ones past retention.

Every run folder is built under ``tmp_path`` in a throwaway repository with invented values;
the clock is injected, so no test waits for 90 days.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tests.records_support import (
    START,
    Clock,
    Entropy,
    evaluation_line,
    make_junction,
    make_repo,
    make_symlink,
    plan,
    records_root,
    run_git,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import eval_retention
from eval_records import RunRecorder, scan_runs

DAY = timedelta(days=1)
LOCK = "omniagent-eval.lock"


def make_run(repo: Path, started: datetime, entropy: int) -> Path:
    """One finished run, started at ``started``."""
    recorder = RunRecorder(
        records_root(repo),
        observer_kind="fake",
        repository=repo,
        clock=Clock(started),
        entropy=Entropy(entropy),
    )
    recorder.begin(plan())
    recorder.trial_started(task_id="task-a", variant="v1", repeat=1)
    recorder.accepted(evaluation_line())
    recorder.finish(stopped_on=None, started=1, completed=1, failed=0)
    assert recorder.run_directory is not None
    return recorder.run_directory


def two_runs(repo: Path) -> tuple[Path, Path]:
    """An old run (expires at START + 90 days) and a newer one (10 days later)."""
    return make_run(repo, START, 1), make_run(repo, START + 10 * DAY, 2)


def run_script(
    repo: Path, *arguments: str, now: datetime = START + 95 * DAY, root: Path | None = None
) -> int:
    return eval_retention.main(
        ["--root", str(root or records_root(repo)), *arguments],
        repository=repo,
        clock=Clock(now),
    )


def snapshot(path: Path) -> dict[str, str]:
    """Every file under ``path`` and its hash, to show nothing moved."""
    return {
        str(item.relative_to(path)): hashlib.sha256(item.read_bytes()).hexdigest()
        for item in sorted(path.rglob("*"))
        if item.is_file()
    }


def ledger_lines(repo: Path) -> list[dict[str, object]]:
    ledger = records_root(repo) / "deletions.jsonl"
    if not ledger.exists():
        return []
    return [json.loads(line) for line in ledger.read_text(encoding="ascii").splitlines()]


def gone(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


# --------------------------------------------------------------------------- #
# listing and the dry run
# --------------------------------------------------------------------------- #

LIST_LINE = re.compile(
    r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8} age_days=[0-9]+ expired=(yes|no) "
    r"complete=(yes|no|unknown) state=(ok|unsafe|unreadable|future)\Z"
)


def test_list_shows_each_run_and_its_state_and_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    old, new = two_runs(repo)
    before = snapshot(records_root(repo))

    code = run_script(repo, "list")

    assert code == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"{old.name} age_days=95 expired=yes complete=yes state=ok"
    assert lines[1] == f"{new.name} age_days=85 expired=no complete=yes state=ok"
    assert lines[2] == "runs=2 expired=1"
    assert all(LIST_LINE.fullmatch(line) for line in lines[:2])
    assert snapshot(records_root(repo)) == before


def test_delete_without_apply_is_a_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    old, _ = two_runs(repo)
    before = snapshot(records_root(repo))

    code = run_script(repo, "delete", "--expired")

    assert code == 0
    out = capsys.readouterr().out
    assert f"would delete {old.name}: 3 files" in out
    assert "dry run" in out
    assert snapshot(records_root(repo)) == before
    assert ledger_lines(repo) == []


def test_a_dry_run_says_what_it_would_refuse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    old, _ = two_runs(repo)
    (old / "extra.txt").write_text("x", encoding="utf-8")

    code = run_script(repo, "delete", "--expired")

    assert code == 1
    assert f"would refuse {old.name}" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# one damaged file must not stop the script for every other run
# --------------------------------------------------------------------------- #


def damage_manifest(run: Path, **changes: object) -> None:
    manifest = json.loads((run / "manifest.json").read_text(encoding="ascii"))
    manifest.update(changes)
    (run / "manifest.json").write_text(json.dumps(manifest), encoding="ascii")


def damage_lines(run: Path, line: dict[str, object]) -> None:
    with (run / "trials.jsonl").open("ab") as handle:
        handle.write((json.dumps(line) + "\n").encode("ascii"))


WITHHELD = {
    "record_type": "withheld_trial",
    "task_id": "task-a",
    "variant": "v1",
    "repeat": 2,
    "reason": "model_drift",
    "execution_status": None,
    "tools_within_allowlist": None,
}

DAMAGE = {
    "february-30": lambda run: damage_manifest(run, started_at="2026-02-30T00:00:00Z"),
    "year-9999": lambda run: damage_manifest(run, started_at="9999-12-31T23:59:59Z"),
    "reason-list": lambda run: damage_lines(run, {**WITHHELD, "reason": []}),
    "status-list": lambda run: damage_lines(run, {**WITHHELD, "execution_status": []}),
    "eval-status-list": lambda run: damage_lines(run, evaluation_line(execution_status=[])),
}


def test_a_folder_named_like_a_run_in_year_9999_does_not_stop_the_script(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    good, _ = two_runs(repo)
    stray = good.parent / "99991231T000000Z-00000000"
    stray.mkdir()

    assert run_script(repo, "list") == 0
    lines = capsys.readouterr().out.splitlines()
    listed = next(line for line in lines if line.startswith(stray.name))
    assert LIST_LINE.fullmatch(listed)
    assert "state=unreadable" in listed

    assert run_script(repo, "delete", "--run", good.name, "--apply") == 0
    assert gone(good)
    assert run_script(repo, "delete", "--expired", "--apply") == 1
    assert "the owner decides" in capsys.readouterr().out
    assert stray.exists()


@pytest.mark.parametrize("case", sorted(DAMAGE))
def test_one_damaged_run_does_not_stop_the_list_or_the_other_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    repo = make_repo(tmp_path)
    good, bad = two_runs(repo)
    DAMAGE[case](bad)

    assert run_script(repo, "list") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith(good.name)
    assert LIST_LINE.fullmatch(lines[1])
    assert lines[1].startswith(bad.name)
    assert "state=unreadable" in lines[1] or "complete=unknown" in lines[1]
    assert lines[-1] == "runs=2 expired=1"

    assert run_script(repo, "delete", "--run", good.name, "--apply") == 0
    assert gone(good)
    assert bad.exists()


@pytest.mark.parametrize("case", sorted(DAMAGE))
def test_one_damaged_run_does_not_stop_the_expired_delete_or_a_new_run(
    tmp_path: Path, case: str
) -> None:
    repo = make_repo(tmp_path)
    good, bad = two_runs(repo)
    DAMAGE[case](bad)

    assert run_script(repo, "delete", "--expired", "--apply") == 0
    assert gone(good)
    RunRecorder(
        records_root(repo),
        observer_kind="fake",
        repository=repo,
        clock=Clock(START + 95 * DAY),
        entropy=Entropy(9),
    ).begin(plan())


# --------------------------------------------------------------------------- #
# deleting
# --------------------------------------------------------------------------- #


def test_apply_deletes_the_expired_run_checks_it_and_logs_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    old, new = two_runs(repo)
    manifest_hash = hashlib.sha256((old / "manifest.json").read_bytes()).hexdigest()
    kept = snapshot(new)

    code = run_script(repo, "delete", "--expired", "--apply")

    assert code == 0
    assert f"deleted {old.name}: 3 files and the folder, verified absent" in capsys.readouterr().out
    assert gone(old)
    assert snapshot(new) == kept
    assert ledger_lines(repo) == [
        {
            "run_id": old.name,
            "deleted_at": "2026-04-10T08:30:15Z",
            "reason": "expired",
            "files_removed": ["manifest.json", "outcome.json", "trials.jsonl"],
            "manifest_sha256": manifest_hash,
            "verified_absent": True,
        }
    ]


def test_a_future_dated_run_is_listed_with_its_own_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    ahead = make_run(repo, START + 30 * DAY, 1)
    stray = ahead.parent / "20260301T000000Z-0000000a"
    stray.mkdir()

    code = run_script(repo, "list", now=START)

    lines = capsys.readouterr().out.splitlines()
    assert code == 0
    assert f"{ahead.name} age_days=0 expired=no complete=yes state=future" in lines
    assert f"{stray.name} age_days=0 expired=no complete=unknown state=future" in lines
    assert all(LIST_LINE.fullmatch(line) for line in lines[:2])


def test_a_future_dated_run_is_never_deleted_by_the_expired_delete(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A wrong clock must not destroy a valid run, and the dry run says there is nothing to do."""
    repo = make_repo(tmp_path)
    ahead = make_run(repo, START + 30 * DAY, 1)
    before = snapshot(records_root(repo))

    code = run_script(repo, "delete", "--expired", "--apply", now=START)

    assert code == 0
    assert "nothing is past its retention date" in capsys.readouterr().out
    assert snapshot(records_root(repo)) == before
    assert ledger_lines(repo) == []
    assert not gone(ahead)


def test_the_owner_can_still_delete_a_future_dated_run_by_its_id(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    ahead = make_run(repo, START + 30 * DAY, 1)

    code = run_script(repo, "delete", "--run", ahead.name, "--apply", now=START)

    assert code == 0
    assert gone(ahead)
    assert ledger_lines(repo)[0]["reason"] == "owner_request"


def test_the_owner_can_delete_a_run_that_is_not_yet_expired(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    _, new = two_runs(repo)

    code = run_script(repo, "delete", "--run", new.name, "--apply")

    assert code == 0
    assert gone(new)
    assert ledger_lines(repo)[0]["reason"] == "owner_request"


def test_a_second_deletion_appends_and_leaves_the_first_line_alone(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    old, new = two_runs(repo)
    run_script(repo, "delete", "--run", old.name, "--apply")
    first = (records_root(repo) / "deletions.jsonl").read_bytes()

    run_script(repo, "delete", "--run", new.name, "--apply")

    both = (records_root(repo) / "deletions.jsonl").read_bytes()
    assert both.startswith(first)
    assert [line["run_id"] for line in ledger_lines(repo)] == [old.name, new.name]


def test_nothing_past_retention_is_not_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    two_runs(repo)

    code = run_script(repo, "delete", "--expired", "--apply", now=START + DAY)

    assert code == 0
    assert "nothing is past its retention date" in capsys.readouterr().out


def test_a_new_run_can_start_once_the_expired_one_is_deleted(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    two_runs(repo)
    later = START + 95 * DAY
    blocked = RunRecorder(
        records_root(repo),
        observer_kind="fake",
        repository=repo,
        clock=Clock(later),
        entropy=Entropy(9),
    )
    with pytest.raises(Exception, match="past retention"):
        blocked.begin(plan())

    run_script(repo, "delete", "--expired", "--apply")
    RunRecorder(
        records_root(repo),
        observer_kind="fake",
        repository=repo,
        clock=Clock(later),
        entropy=Entropy(9),
    ).begin(plan())

    assert len(scan_runs(records_root(repo), later)) == 2


# --------------------------------------------------------------------------- #
# refusals
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("subcommand", ["--expired", "--run"])
@pytest.mark.parametrize("apply", [False, True], ids=["dry", "apply"])
def test_a_delete_is_refused_while_the_eval_lock_exists(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], subcommand: str, apply: bool
) -> None:
    repo = make_repo(tmp_path)
    old, _ = two_runs(repo)
    (repo / ".git" / LOCK).write_text("", encoding="utf-8")
    before = snapshot(records_root(repo))
    arguments = ["delete", subcommand] + ([old.name] if subcommand == "--run" else [])

    code = run_script(repo, *arguments, *(["--apply"] if apply else []))

    assert code == 1
    assert LOCK in capsys.readouterr().out
    assert snapshot(records_root(repo)) == before


def test_the_lock_of_the_main_checkout_stops_a_delete_made_from_a_worktree(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, commit=True)
    old, _ = two_runs(repo)
    tree = repo / ".scratch" / "tree"
    assert run_git(repo, "worktree", "add", "-q", str(tree), "-b", "side").returncode == 0
    (repo / ".git" / LOCK).write_text("", encoding="utf-8")

    code = eval_retention.main(
        ["--root", str(records_root(repo)), "delete", "--expired", "--apply"],
        repository=tree,
        clock=Clock(START + 95 * DAY),
    )

    assert code == 1
    assert old.exists()


def test_the_lock_does_not_stop_a_listing(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    two_runs(repo)
    (repo / ".git" / LOCK).write_text("", encoding="utf-8")

    assert run_script(repo, "list") == 0


@pytest.mark.parametrize(
    "run_id",
    [
        "../20260105T083015Z-00000001",
        "..",
        "D:\\x",
        "C:/Users/someone",
        "/etc/passwd",
        "\\\\server\\share\\x",
        "20260105T083015Z-0000000g",
        "20260105T083015Z-00000001/",
        "20260105T083015Z-00000001\n",
        "",
        "x",
        "20260105t083015z-00000001",
    ],
    ids=lambda value: re.sub(r"[^A-Za-z0-9]", "_", value)[:30] or "empty",
)
def test_a_run_id_that_is_not_a_run_id_is_refused_and_nothing_is_touched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], run_id: str
) -> None:
    repo = make_repo(tmp_path)
    two_runs(repo)
    before = snapshot(records_root(repo))

    code = run_script(repo, "delete", "--run", run_id, "--apply")

    assert code == 1
    assert "not a run id" in capsys.readouterr().out
    assert snapshot(records_root(repo)) == before
    assert ledger_lines(repo) == []


def test_a_well_formed_id_that_is_not_there_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    two_runs(repo)

    code = run_script(repo, "delete", "--run", "20260105T083015Z-0000ffff", "--apply")

    assert code == 1
    assert "no such run" in capsys.readouterr().out


def test_a_folder_whose_manifest_names_another_run_is_not_deleted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    old, _ = two_runs(repo)
    copy = old.parent / "20260105T083015Z-0000000f"
    shutil.copytree(old, copy)
    before = snapshot(copy)

    code = run_script(repo, "delete", "--run", copy.name, "--apply")

    assert code == 1
    assert "unreadable or names another run" in capsys.readouterr().out
    assert snapshot(copy) == before
    assert ledger_lines(repo) == []


def test_an_unknown_file_stops_the_delete_before_any_file_is_removed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    old, _ = two_runs(repo)
    (old / "notes.txt").write_text("x", encoding="utf-8")
    before = snapshot(old)

    code = run_script(repo, "delete", "--expired", "--apply")

    assert code == 1
    assert "not one of the three files" in capsys.readouterr().out
    assert snapshot(old) == before
    assert ledger_lines(repo) == []


def test_an_unknown_folder_inside_a_run_is_never_deleted_with_its_contents(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    old, _ = two_runs(repo)
    (old / "sub").mkdir()
    (old / "sub" / "keep.txt").write_text("keep", encoding="utf-8")

    code = run_script(repo, "delete", "--expired", "--apply")

    assert code == 1
    assert (old / "sub" / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert (old / "manifest.json").exists()


def test_a_symlinked_record_file_is_refused_and_its_target_survives(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    old, _ = two_runs(repo)
    target = tmp_path / "precious.txt"
    target.write_text("precious", encoding="utf-8")
    (old / "outcome.json").unlink()
    make_symlink(old / "outcome.json", target)

    code = run_script(repo, "delete", "--expired", "--apply")

    assert code == 1
    assert "link or not a regular file" in capsys.readouterr().out
    assert target.read_text(encoding="utf-8") == "precious"
    assert (old / "manifest.json").exists()


def test_a_junction_in_place_of_a_run_folder_is_refused_and_its_target_survives(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    old, _ = two_runs(repo)
    real = tmp_path / "elsewhere"
    shutil.copytree(old, real)
    shutil.rmtree(old)
    make_junction(old, real)
    before = snapshot(real)

    code = run_script(repo, "delete", "--expired", "--apply")

    assert code == 1
    assert "link, a junction or not a folder" in capsys.readouterr().out
    assert snapshot(real) == before


def test_a_record_file_with_a_second_hard_link_is_refused_and_both_names_survive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    old, _ = two_runs(repo)
    other = tmp_path / "other-name.jsonl"
    os.link(old / "trials.jsonl", other)

    code = run_script(repo, "delete", "--expired", "--apply")

    assert code == 1
    assert "more than one hard link" in capsys.readouterr().out
    assert other.exists()
    assert (old / "trials.jsonl").exists()


def test_an_expired_run_with_no_readable_manifest_is_reported_and_not_deleted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    old, _ = two_runs(repo)
    stray = old.parent / "20250101T000000Z-0000000a"
    stray.mkdir()
    (stray / "manifest.json").write_text("not json", encoding="utf-8")

    code = run_script(repo, "delete", "--expired", "--apply")

    out = capsys.readouterr().out
    assert code == 1
    assert f"refused {stray.name}" in out
    assert "the owner decides" in out
    assert stray.exists()
    assert gone(old), "a good expired run is still deleted"


def test_a_ledger_that_is_a_link_stops_the_delete_before_anything_is_removed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    old, _ = two_runs(repo)
    target = tmp_path / "elsewhere.jsonl"
    target.write_text("", encoding="utf-8")
    make_symlink(records_root(repo) / "deletions.jsonl", target)
    before = snapshot(old)

    code = run_script(repo, "delete", "--expired", "--apply")

    assert code == 1
    assert "ledger is a link" in capsys.readouterr().out
    assert snapshot(old) == before
    assert target.read_text(encoding="utf-8") == ""


# --------------------------------------------------------------------------- #
# verification
# --------------------------------------------------------------------------- #


def test_a_removal_that_silently_fails_is_reported_as_failed_not_as_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    old, _ = two_runs(repo)
    real = os.unlink

    def forgetful(path: str | os.PathLike[str]) -> None:
        if Path(path).name != "trials.jsonl":
            real(path)

    monkeypatch.setattr(os, "unlink", forgetful)

    code = run_script(repo, "delete", "--expired", "--apply")

    assert code == 1
    assert f"FAILED {old.name}: still present after delete" in capsys.readouterr().out
    (line,) = ledger_lines(repo)
    assert line["verified_absent"] is False
    assert line["files_removed"] == ["manifest.json", "outcome.json"]
    assert (old / "trials.jsonl").exists()


def test_a_delete_that_raises_stops_there_and_is_recorded_as_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    old, _ = two_runs(repo)
    real = os.unlink

    def busy(path: str | os.PathLike[str]) -> None:
        if Path(path).name == "trials.jsonl":
            raise PermissionError("busy")
        real(path)

    monkeypatch.setattr(os, "unlink", busy)

    code = run_script(repo, "delete", "--expired", "--apply")

    assert code == 1
    (line,) = ledger_lines(repo)
    assert line["verified_absent"] is False
    assert line["files_removed"] == ["outcome.json"]
    assert (old / "trials.jsonl").exists()
    assert (old / "manifest.json").exists(), "nothing is deleted after a file that would not go"


# --------------------------------------------------------------------------- #
# the folder, and what the script is not
# --------------------------------------------------------------------------- #


def test_a_missing_records_folder_is_not_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)

    assert run_script(repo, "list") == 0
    assert run_script(repo, "delete", "--expired", "--apply") == 0
    assert "no records folder" in capsys.readouterr().out
    assert not (repo / ".scratch").exists()


def test_a_root_other_than_the_one_folder_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    two_runs(repo)
    other = repo / "elsewhere"
    other.mkdir()

    code = run_script(repo, "list", root=other)

    assert code == 1
    assert capsys.readouterr().out.startswith("refused:")


def test_the_root_has_no_default_and_a_delete_names_what_it_deletes() -> None:
    with pytest.raises(SystemExit):
        eval_retention.main(["list"])
    with pytest.raises(SystemExit):
        eval_retention.main(["--root", "x", "delete", "--apply"])
    with pytest.raises(SystemExit):
        eval_retention.main(["--root", "x", "delete", "--run", "a", "--expired"])


def test_the_script_has_no_recursive_delete() -> None:
    """A text check, so it is advice and not proof: the behaviour tests above are the proof."""
    source = Path(eval_retention.__file__).read_text(encoding="utf-8")

    assert "rmtree" not in source
    assert "import shutil" not in source


# --------------------------------------------------------------------------- #
# what the operator is told about a run the script will not delete
# --------------------------------------------------------------------------- #

#: Words that would suggest deleting a folder together with what is inside it, or a one-liner.
NOT_ADVICE = ("rmtree", "rm -", "-recurse", "remove-item", "rmdir /", "rd /", "del /", "&&", "| ")
HINT = ("list", "by hand", "empty folder", "one by one")


def test_the_refusal_for_an_unreadable_run_says_how_to_remove_it_by_hand(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path)
    old, _ = two_runs(repo)
    stray = old.parent / "20250101T000000Z-0000000a"
    stray.mkdir()
    (stray / "manifest.json").write_text("SECRET-LOOKING-TEXT", encoding="utf-8")

    assert run_script(repo, "delete", "--expired", "--apply") == 1

    out = capsys.readouterr().out
    refusal = next(line for line in out.splitlines() if line.startswith(f"refused {stray.name}"))
    assert "the owner decides" in refusal
    for word in HINT:
        assert word in refusal, word
    assert not [bad for bad in NOT_ADVICE if bad in refusal.lower()]
    assert "SECRET-LOOKING-TEXT" not in out
    assert str(tmp_path) not in out, "the refusal names a path"
    assert stray.exists()


def test_the_module_docstring_describes_the_removal_by_hand_and_no_recursive_delete() -> None:
    text = (eval_retention.__doc__ or "").lower()

    for word in (*HINT, "manifest.json", "trials.jsonl", "outcome.json"):
        assert word in text, word
    assert not [bad for bad in NOT_ADVICE if bad in text]
