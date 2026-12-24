"""The run-record folder: where it may be, what a line may hold, how it is read back.

All writes go under ``tmp_path`` into a throwaway repository, with invented names. No model,
no server, no real bank.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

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

import eval_records
from eval_records import (
    RETENTION_DAYS,
    ExpiredRunsError,
    RecordReadError,
    RecordSchemaError,
    RecordWriteError,
    RootRefusedError,
    RunRecorder,
    check_evaluation_trial,
    check_manifest,
    check_records_root,
    check_withheld_trial,
    is_plain_value,
    main_checkout,
    read_run,
    scan_runs,
)

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
TESTS = Path(__file__).resolve().parent.parent


def make_recorder(
    repo: Path, clock: Clock | None = None, entropy: Entropy | None = None
) -> RunRecorder:
    return RunRecorder(
        records_root(repo),
        observer_kind="fake",
        repository=repo,
        clock=clock or Clock(),
        entropy=entropy or Entropy(),
    )


def started_run(
    repo: Path, clock: Clock | None = None, entropy: Entropy | None = None
) -> RunRecorder:
    recorder = make_recorder(repo, clock, entropy)
    recorder.begin(plan())
    return recorder


def trial_lines(recorder: RunRecorder) -> list[dict[str, Any]]:
    run = recorder.run_directory
    assert run is not None
    text = (run / "trials.jsonl").read_text(encoding="ascii")
    return [json.loads(line) for line in text.splitlines()]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --------------------------------------------------------------------------- #
# the one place records may live
# --------------------------------------------------------------------------- #


def test_the_scratch_folder_of_the_main_checkout_is_accepted(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)

    assert check_records_root(records_root(repo), repository=repo) == records_root(repo)


def test_a_worktree_may_name_the_main_checkouts_folder_but_not_its_own(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, commit=True)
    tree = repo / ".scratch" / "tree"
    assert run_git(repo, "worktree", "add", "-q", str(tree), "-b", "side").returncode == 0

    assert check_records_root(records_root(repo), repository=tree) == records_root(repo)
    with pytest.raises(RootRefusedError, match=r"main checkout"):
        check_records_root(tree / ".scratch" / "eval-runs", repository=tree)


@pytest.mark.parametrize(
    ("make_root", "message"),
    [
        (lambda _repo: Path("eval-runs"), "absolute"),
        (lambda _repo: Path(".scratch") / "eval-runs", "absolute"),
        (lambda repo: records_root(repo) / ".." / "eval-runs", "no '..'"),
        (lambda _repo: Path("//server/share/.scratch/eval-runs"), "no '..'"),
        (lambda repo: repo / "eval-runs", "main checkout"),
        (lambda repo: repo / ".scratch" / "other", "main checkout"),
        (lambda repo: repo.parent / ".scratch" / "eval-runs", "main checkout"),
        (lambda repo: repo / ".scratch" / "eval-runs" / "child", "main checkout"),
    ],
    ids=[
        "relative",
        "relative-scratch",
        "dotdot",
        "unc",
        "no-scratch",
        "other-name",
        "outside",
        "child",
    ],
)
def test_any_other_folder_is_refused(
    tmp_path: Path, make_root: Callable[[Path], Path], message: str
) -> None:
    repo = make_repo(tmp_path)

    with pytest.raises(RootRefusedError, match=message):
        check_records_root(make_root(repo), repository=repo)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows paths are not case sensitive")
def test_a_different_letter_case_names_the_same_folder(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)

    shouted = Path(str(records_root(repo)).upper())

    assert check_records_root(shouted, repository=repo) == records_root(repo)


def test_a_folder_git_does_not_ignore_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, gitignore=None)

    with pytest.raises(RootRefusedError, match="not ignored"):
        check_records_root(records_root(repo), repository=repo)


PROBE = "/.scratch/eval-runs/probe\n"


def ignoring(
    *, manifest: bool = True, trials: bool = True, outcome: bool = True, ledger: bool = True
) -> str:
    """A rule set that ignores the named record files and nothing else but the old probe."""
    run = "/.scratch/eval-runs/*/"
    lines = [PROBE]
    lines += [
        f"{run}{name}\n"
        for name, wanted in (
            ("manifest.json", manifest),
            ("trials.jsonl", trials),
            ("outcome.json", outcome),
        )
        if wanted
    ]
    lines += ["/.scratch/eval-runs/deletions.jsonl\n"] if ledger else []
    return "".join(lines)


@pytest.mark.parametrize(
    "rules",
    [
        PROBE,
        "/.scratch/eval-runs/*\n!/.scratch/eval-runs/probe\n!/.scratch/eval-runs/2*/\n",
        "/.scratch/*\n!/.scratch/eval-runs/\n",
        ignoring(ledger=False),
        ignoring(trials=False),
        ignoring(manifest=False),
        ignoring(outcome=False),
        ignoring(manifest=False, trials=False, outcome=False),
        "/.scratch/*\n!/.scratch/eval-runs/\n/.scratch/eval-runs/*\n!/.scratch/eval-runs/deletions.jsonl\n",
    ],
    ids=[
        "only-probe",
        "reinclude-probe",
        "reinclude-folder",
        "ledger-not-ignored",
        "trials-not-ignored",
        "manifest-not-ignored",
        "outcome-not-ignored",
        "ledger-only-not-ignored",
        "ledger-reincluded",
    ],
)
def test_a_rule_set_that_leaves_a_record_file_unignored_is_refused(
    tmp_path: Path, rules: str
) -> None:
    repo = make_repo(tmp_path, gitignore=rules)

    with pytest.raises(RootRefusedError, match="not ignored"):
        check_records_root(records_root(repo), repository=repo)


def _put_a_run_on_disk(repo: Path) -> None:
    """A run folder with the three record files, and the ledger, as a real run leaves them."""
    run = records_root(repo) / "20260105T083015Z-0badc0de"
    run.mkdir(parents=True)
    for name in ("manifest.json", "trials.jsonl", "outcome.json"):
        (run / name).write_text("x\n", encoding="utf-8")
    (records_root(repo) / "deletions.jsonl").write_text("x\n", encoding="utf-8")


def _files_git_would_stage(repo: Path) -> int:
    """How many record files ``git add -A`` would add, by Git's own dry run."""
    done = run_git(repo, "add", "-n", "-A", "--", ".scratch")
    # Git exits 1 when every path it was given is ignored; that is the answer, not an error.
    assert done.returncode in (0, 1)
    return done.stdout.count("add '")


FOLDER_ONLY_FOR_THE_PROBE = (
    "/.scratch/eval-runs/20000101T000000Z-00000000/\n/.scratch/eval-runs/deletions.jsonl\n"
)


@pytest.mark.parametrize(
    "rules",
    [
        FOLDER_ONLY_FOR_THE_PROBE,
        FOLDER_ONLY_FOR_THE_PROBE + "/.scratch/eval-runs/*/manifest.json\n",
        "/.scratch/eval-runs/\n!/.scratch/eval-runs/\n",
    ],
    ids=["probe-folder-name-only", "probe-folder-name-and-manifest", "folder-reincluded"],
)
def test_a_rule_set_that_does_not_ignore_the_records_folder_is_refused_and_a_run_is_stageable(
    tmp_path: Path, rules: str
) -> None:
    """Git's own dry run says a real run's files would be added, so the refusal is not a guess."""
    repo = make_repo(tmp_path, gitignore=rules)
    _put_a_run_on_disk(repo)

    assert _files_git_would_stage(repo) > 0
    with pytest.raises(RootRefusedError, match="not ignored"):
        check_records_root(records_root(repo), repository=repo)


@pytest.mark.parametrize(
    "rules",
    [
        "/.scratch/\n",
        "/.scratch/eval-runs/\n",
        "/.scratch/eval-runs\n",
        "/.scratch/eval-runs/\n!/.scratch/eval-runs/*/trials.jsonl\n",
        "**/eval-runs/\n",
    ],
    ids=["scratch", "folder", "folder-no-slash", "file-reinclude-below-the-folder", "any-depth"],
)
def test_a_rule_set_that_ignores_the_records_folder_passes_and_nothing_is_stageable(
    tmp_path: Path, rules: str
) -> None:
    repo = make_repo(tmp_path, gitignore=rules)
    _put_a_run_on_disk(repo)

    assert check_records_root(records_root(repo), repository=repo) == records_root(repo)
    assert _files_git_would_stage(repo) == 0


@pytest.mark.parametrize(
    ("command", "message"),
    [("check-ignore", "not ignored"), ("ls-files", "not tracked")],
    ids=["check-ignore", "ls-files"],
)
def test_a_git_that_cannot_answer_the_ignore_questions_is_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, message: str
) -> None:
    repo = make_repo(tmp_path)
    real = eval_records._git

    def mute(repository: Path, *arguments: str) -> object:
        return None if arguments[0] == command else real(repository, *arguments)

    monkeypatch.setattr(eval_records, "_git", mute)

    with pytest.raises(RootRefusedError, match=message):
        check_records_root(records_root(repo), repository=repo)


def test_an_untracked_gitignore_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, track_gitignore=False)

    with pytest.raises(RootRefusedError, match="not tracked"):
        check_records_root(records_root(repo), repository=repo)


def _track(repo: Path, relative: str, *, commit: bool = False, keep: bool = True) -> None:
    """Force-add one file under the repository, as ``git add -f`` would; maybe commit it."""
    target = repo / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x\n", encoding="utf-8")
    assert run_git(repo, "add", "-f", "--", relative).returncode == 0
    if commit:
        assert run_git(repo, "commit", "-q", "-m", "fixture").returncode == 0
    if not keep:
        assert run_git(repo, "rm", "-q", "--cached", "--", relative).returncode == 0


_RECORD_FILE = ".scratch/eval-runs/20260105T083015Z-0badc0de/trials.jsonl"


@pytest.mark.parametrize(
    "relative",
    [
        _RECORD_FILE,
        ".scratch/eval-runs/deletions.jsonl",
        ".scratch/eval-runs/notes.txt",
        ".scratch/eval-runs/not-a-run/deep/file.bin",
    ],
    ids=["record-file", "ledger", "any-file-in-the-root", "any-file-below-the-root"],
)
def test_a_path_git_tracks_under_the_records_folder_is_refused(
    tmp_path: Path, relative: str
) -> None:
    repo = make_repo(tmp_path)
    _track(repo, relative)

    with pytest.raises(RootRefusedError, match="tracks a path") as caught:
        check_records_root(records_root(repo), repository=repo)

    assert "trials" not in str(caught.value)
    assert "20260105" not in str(caught.value)


def test_a_path_that_was_committed_and_then_left_the_index_is_still_refused(
    tmp_path: Path,
) -> None:
    """HEAD alone knows it: the index no longer lists the file."""
    repo = make_repo(tmp_path, commit=True)
    _track(repo, _RECORD_FILE, commit=True, keep=False)
    assert run_git(repo, "ls-files", "--", ".scratch/eval-runs").stdout == ""

    with pytest.raises(RootRefusedError, match="tracks a path"):
        check_records_root(records_root(repo), repository=repo)


def test_a_replacement_commit_cannot_hide_a_tracked_record_from_head(tmp_path: Path) -> None:
    """``git replace`` swaps what ``HEAD`` names for another commit; the check must not follow."""
    repo = make_repo(tmp_path, commit=True)
    _track(repo, _RECORD_FILE, commit=True, keep=False)
    parent = run_git(repo, "rev-parse", "HEAD~1").stdout.strip()
    tree = run_git(repo, "rev-parse", "HEAD~1^{tree}").stdout.strip()
    head = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    clean = run_git(repo, "commit-tree", tree, "-p", parent, "-m", "no record here").stdout.strip()
    assert run_git(repo, "replace", head, clean).returncode == 0
    assert run_git(repo, "ls-tree", "-r", "--name-only", "HEAD").stdout.count("eval-runs") == 0

    with pytest.raises(RootRefusedError, match="tracks a path"):
        check_records_root(records_root(repo), repository=repo)


def test_a_tracked_path_elsewhere_under_dot_scratch_does_not_refuse_the_root(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    _track(repo, ".scratch/other/keep.txt")

    assert check_records_root(records_root(repo), repository=repo) == records_root(repo)


def test_a_repository_with_commits_and_nothing_tracked_under_the_root_passes(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path, commit=True)

    assert check_records_root(records_root(repo), repository=repo) == records_root(repo)


@pytest.mark.parametrize(
    ("command", "marker"),
    [("ls-files", ".scratch/eval-runs"), ("ls-tree", ".scratch/eval-runs"), ("rev-parse", "HEAD")],
    ids=["index", "head", "head-exists"],
)
def test_a_git_that_cannot_say_what_it_tracks_is_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, marker: str
) -> None:
    repo = make_repo(tmp_path, commit=True)
    real = eval_records._git
    muted: list[str] = []

    def mute(repository: Path, *arguments: str) -> object:
        if arguments[0] == command and marker in arguments:
            muted.append(command)
            return None
        return real(repository, *arguments)

    monkeypatch.setattr(eval_records, "_git", mute)

    with pytest.raises(RootRefusedError, match="tracks a path"):
        check_records_root(records_root(repo), repository=repo)
    assert muted


GITIGNORE_WITH_THE_RULE = "/.scratch/\n"
GITIGNORE_WITHOUT_IT = "*.pyc\n"


def _commit_gitignore_without_the_rule(tmp_path: Path) -> Path:
    return make_repo(tmp_path, gitignore=GITIGNORE_WITHOUT_IT)


@pytest.mark.parametrize(
    "stage",
    ["working-copy-only", "index-only", "index-without-it", "unrelated-edit"],
)
def test_a_rule_that_is_not_committed_as_it_stands_is_refused(tmp_path: Path, stage: str) -> None:
    """The rule must be the same in HEAD, the index and the working copy."""
    repo = make_repo(tmp_path, gitignore=GITIGNORE_WITH_THE_RULE)
    gitignore = repo / ".gitignore"
    if stage == "working-copy-only":
        # Committed without the rule; the rule exists only as an unstaged edit.
        gitignore.write_text(GITIGNORE_WITHOUT_IT, encoding="utf-8")
        assert run_git(repo, "commit", "-q", "-a", "-m", "drop the rule").returncode == 0
        gitignore.write_text(GITIGNORE_WITH_THE_RULE, encoding="utf-8")
    elif stage == "index-only":
        gitignore.write_text(GITIGNORE_WITHOUT_IT, encoding="utf-8")
        assert run_git(repo, "commit", "-q", "-a", "-m", "drop the rule").returncode == 0
        gitignore.write_text(GITIGNORE_WITH_THE_RULE, encoding="utf-8")
        assert run_git(repo, "add", ".gitignore").returncode == 0
    elif stage == "index-without-it":
        # HEAD and the working copy have the rule; the index does not.
        gitignore.write_text(GITIGNORE_WITHOUT_IT, encoding="utf-8")
        assert run_git(repo, "add", ".gitignore").returncode == 0
        gitignore.write_text(GITIGNORE_WITH_THE_RULE, encoding="utf-8")
    else:
        # Committed with the rule; then any change at all, even an unrelated one.
        gitignore.write_text(GITIGNORE_WITH_THE_RULE + "*.log\n", encoding="utf-8")

    with pytest.raises(RootRefusedError, match="not committed") as caught:
        check_records_root(records_root(repo), repository=repo)

    assert ".gitignore" in str(caught.value)


def test_a_gitignore_that_head_lacks_is_refused_in_a_repository_with_commits(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path, commit_gitignore=False)
    (repo / "keep.txt").write_text("x\n", encoding="utf-8")
    assert run_git(repo, "add", "keep.txt").returncode == 0
    done = run_git(repo, "commit", "-q", "-m", "a commit without the rule", "--", "keep.txt")
    assert done.returncode == 0
    assert run_git(repo, "ls-tree", "HEAD", "--name-only").stdout.split() == ["keep.txt"]

    with pytest.raises(RootRefusedError, match="not committed"):
        check_records_root(records_root(repo), repository=repo)


def test_a_repository_with_no_commit_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, commit_gitignore=False)

    with pytest.raises(RootRefusedError, match="not committed"):
        check_records_root(records_root(repo), repository=repo)


def test_a_checkout_with_windows_line_endings_of_a_committed_rule_passes(tmp_path: Path) -> None:
    """HEAD and the index hold LF; the working copy is the same text checked out with CRLF."""
    repo = make_repo(tmp_path, gitignore=GITIGNORE_WITH_THE_RULE)
    gitignore = repo / ".gitignore"
    gitignore.write_bytes(b"/.scratch/\n")
    assert run_git(repo, "add", ".gitignore").returncode == 0
    # --allow-empty: where the fixture already wrote LF (Linux), there is nothing new to store.
    done = run_git(repo, "commit", "-q", "--allow-empty", "-m", "store it with LF")
    assert done.returncode == 0
    # Whatever newline the fixture used, HEAD now holds exactly the 11 LF bytes.
    assert run_git(repo, "cat-file", "-s", "HEAD:.gitignore").stdout.strip() == "11"
    gitignore.write_bytes(b"/.scratch/\r\n")
    assert run_git(repo, "ls-files", "--eol", ".gitignore").stdout.split()[:2] == ["i/lf", "w/crlf"]

    assert check_records_root(records_root(repo), repository=repo) == records_root(repo)


def _edit_the_committed_gitignore_without_committing(repo: Path) -> None:
    """Keep the rule and add an unrelated line, uncommitted: the check must refuse this."""
    (repo / ".gitignore").write_text(GITIGNORE_WITH_THE_RULE + "*.log\n", encoding="utf-8")


def _a_diff_driver_that_prints_nothing(repo: Path) -> None:
    config = run_git(repo, "config", "diff.external", "true")
    assert config.returncode == 0


def _a_text_conversion_that_prints_nothing(repo: Path) -> None:
    (repo / ".gitattributes").write_text(".gitignore diff=nothing\n", encoding="utf-8")
    assert run_git(repo, "config", "diff.nothing.textconv", "true").returncode == 0
    assert run_git(repo, "add", ".gitattributes").returncode == 0
    assert run_git(repo, "commit", "-q", "-m", "attributes").returncode == 0


def _a_clean_filter_that_prints_the_committed_text(repo: Path) -> None:
    """Hashing the working copy through its filter would give the committed blob."""
    (repo / ".gitattributes").write_text(".gitignore filter=fixed\n", encoding="utf-8")
    command = "printf '/.scratch/\\n'"
    assert run_git(repo, "config", "filter.fixed.clean", command).returncode == 0
    assert run_git(repo, "add", ".gitattributes").returncode == 0
    assert run_git(repo, "commit", "-q", "-m", "attributes").returncode == 0


def _the_index_told_to_trust_the_committed_file(repo: Path) -> None:
    assert run_git(repo, "update-index", "--assume-unchanged", ".gitignore").returncode == 0


def _the_index_told_to_skip_the_working_copy(repo: Path) -> None:
    assert run_git(repo, "update-index", "--skip-worktree", ".gitignore").returncode == 0


@pytest.mark.parametrize(
    "steer",
    [
        _a_diff_driver_that_prints_nothing,
        _a_text_conversion_that_prints_nothing,
        _a_clean_filter_that_prints_the_committed_text,
        _the_index_told_to_trust_the_committed_file,
        _the_index_told_to_skip_the_working_copy,
    ],
    ids=["diff.external", "textconv", "clean-filter", "assume-unchanged", "skip-worktree"],
)
def test_repository_settings_cannot_make_an_uncommitted_gitignore_look_committed(
    tmp_path: Path, steer: Callable[[Path], None]
) -> None:
    """Each setting blinds ``git diff`` to the edit; the check must not rely on what it prints."""
    repo = make_repo(tmp_path)
    steer(repo)
    _edit_the_committed_gitignore_without_committing(repo)

    with pytest.raises(RootRefusedError, match="not committed"):
        check_records_root(records_root(repo), repository=repo)


BLOB_CONTENTS = [
    b"",
    b"/.scratch/\n",
    b"/.scratch/\r\n",
    b"line one\r\nline two\nline three\r",
    bytes(range(256)),
    "caf\u00e9 \u2603\n".encode(),
    b"x" * 100_000,
]


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_the_id_computed_here_is_the_id_git_gives(tmp_path: Path, object_format: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    done = run_git(repo, "init", "-q", f"--object-format={object_format}")
    if done.returncode != 0:
        pytest.skip("this Git cannot make a repository in that object format")
    for number, content in enumerate(BLOB_CONTENTS):
        sample = repo / f"sample-{number}.bin"
        sample.write_bytes(content)
        said = run_git(repo, "hash-object", "--no-filters", "--", sample.name).stdout.strip()

        assert eval_records._blob_id(content, like=said) == said, number


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_a_committed_rule_passes_in_either_object_format(
    tmp_path: Path, object_format: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    if run_git(repo, "init", "-q", f"--object-format={object_format}").returncode != 0:
        pytest.skip("this Git cannot make a repository in that object format")
    (repo / ".gitignore").write_bytes(b"/.scratch/\n")
    assert run_git(repo, "add", ".gitignore").returncode == 0
    assert run_git(repo, "commit", "-q", "-m", "fixture").returncode == 0

    assert check_records_root(records_root(repo), repository=repo) == records_root(repo)

    (repo / ".gitignore").write_bytes(b"/.scratch/\n*.log\n")
    with pytest.raises(RootRefusedError, match="not committed"):
        check_records_root(records_root(repo), repository=repo)


def test_a_working_tree_redirected_elsewhere_is_refused(tmp_path: Path) -> None:
    """``core.worktree`` makes Git read another folder's .gitignore than the repository's own."""
    repo = make_repo(tmp_path, gitignore="*.pyc\n")
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    (decoy / ".gitignore").write_text(GITIGNORE_WITH_THE_RULE, encoding="utf-8")
    assert run_git(repo, "config", "core.worktree", str(decoy)).returncode == 0

    with pytest.raises(RootRefusedError):
        check_records_root(records_root(repo), repository=repo)


@pytest.mark.parametrize(
    ("command", "marker"),
    [
        ("rev-parse", "HEAD:.gitignore"),
        ("rev-parse", ":.gitignore"),
        ("rev-parse", "--show-toplevel"),
    ],
    ids=["head-blob", "index-blob", "toplevel"],
)
def test_a_git_that_cannot_identify_the_gitignore_is_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, marker: str
) -> None:
    repo = make_repo(tmp_path)
    real = eval_records._git
    muted: list[str] = []

    def mute(repository: Path, *arguments: str) -> object:
        if arguments[0] == command and marker in arguments:
            muted.append(command)
            return None
        return real(repository, *arguments)

    monkeypatch.setattr(eval_records, "_git", mute)

    with pytest.raises(RootRefusedError, match="not committed"):
        check_records_root(records_root(repo), repository=repo)
    assert muted


def test_an_ignore_that_only_this_clone_has_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, gitignore=None)
    (repo / ".git" / "info" / "exclude").write_text("/.scratch/\n", encoding="utf-8")

    with pytest.raises(RootRefusedError, match="not ignored"):
        check_records_root(records_root(repo), repository=repo)


def test_a_repository_without_its_own_dot_git_folder_is_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    done = run_git(repo, "init", "-q", "--separate-git-dir", str(tmp_path / "elsewhere"))
    assert done.returncode == 0
    (repo / ".gitignore").write_text("/.scratch/\n", encoding="utf-8")

    with pytest.raises(RootRefusedError, match="no main checkout"):
        check_records_root(records_root(repo), repository=repo)


@pytest.mark.parametrize("variable", ["GIT_DIR", "GIT_COMMON_DIR"])
def test_git_variables_from_the_environment_do_not_pick_another_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    """A git hook exports ``GIT_DIR``; with it set, git ignores the folder it was asked about."""
    repo = make_repo(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    assert run_git(other, "init", "-q").returncode == 0
    monkeypatch.setenv(variable, str(other / ".git"))
    if variable == "GIT_COMMON_DIR":
        monkeypatch.setenv("GIT_DIR", str(other / ".git"))

    assert main_checkout(repo) == repo
    assert check_records_root(records_root(repo), repository=repo) == records_root(repo)


def test_a_missing_git_is_a_refusal_not_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    monkeypatch.setattr(shutil, "which", lambda _: None)

    with pytest.raises(RootRefusedError, match="could not be identified"):
        check_records_root(records_root(repo), repository=repo)


def test_a_junction_above_the_folder_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    make_junction(repo / ".scratch", elsewhere)

    with pytest.raises(RootRefusedError, match="link"):
        check_records_root(records_root(repo), repository=repo)
    assert list(elsewhere.iterdir()) == []


def test_a_junction_as_the_folder_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (repo / ".scratch").mkdir()
    make_junction(records_root(repo), elsewhere)

    with pytest.raises(RootRefusedError, match="link"):
        check_records_root(records_root(repo), repository=repo)


def test_a_symlink_as_the_folder_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (repo / ".scratch").mkdir()
    make_symlink(records_root(repo), elsewhere, directory=True)

    with pytest.raises(RootRefusedError, match="link"):
        check_records_root(records_root(repo), repository=repo)


def test_a_file_in_place_of_the_folder_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / ".scratch").mkdir()
    records_root(repo).write_text("not a folder", encoding="utf-8")

    with pytest.raises(RootRefusedError, match="link or not a folder"):
        check_records_root(records_root(repo), repository=repo)


def test_a_link_made_after_the_recorder_was_built_is_caught_when_the_run_begins(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    recorder = make_recorder(repo)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (repo / ".scratch").mkdir()
    make_junction(records_root(repo), elsewhere)

    with pytest.raises(RootRefusedError, match="link"):
        recorder.begin(plan())

    assert list(elsewhere.iterdir()) == []


# --------------------------------------------------------------------------- #
# plain model values
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "value",
    [
        "http://127.0.0.1:11434/v1",
        "https://host/model",
        "C:/Users/someone/model",
        "c:\\models\\x",
        "model\\one",
        "a\\",
    ],
)
def test_a_url_a_backslash_or_a_drive_path_is_not_a_plain_value(value: str) -> None:
    assert not is_plain_value(value)


@pytest.mark.parametrize(
    "value", ["model-one:7b", "library/model:latest", "runtime 0.1.2+x", "c:8b"]
)
def test_a_name_or_a_version_is_a_plain_value(value: str) -> None:
    assert is_plain_value(value)


# --------------------------------------------------------------------------- #
# the manifest
# --------------------------------------------------------------------------- #

MANIFEST_KEYS = {
    "schema_version", "run_id", "started_at", "retain_until", "retention_days", "arm",
    "task_ids", "repeats", "planned_trials", "planned_unanswerable_trials", "commit",
    "tree_clean", "fixture_sha256", "protocol_sha256", "model_tag", "model_digest",
    "runtime_version", "endpoint", "temperature", "seed", "max_steps", "timeout_seconds",
    "max_retries", "observer_kind",
}  # fmt: skip


def test_the_manifest_holds_exactly_the_frozen_values_and_a_retention_date(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)

    recorder = started_run(repo)

    run = recorder.run_directory
    assert run is not None
    assert run.name == "20260105T083015Z-00000001"
    manifest = json.loads((run / "manifest.json").read_text(encoding="ascii"))
    assert set(manifest) == MANIFEST_KEYS
    assert manifest["started_at"] == "2026-01-05T08:30:15Z"
    assert manifest["retain_until"] == "2026-04-05T08:30:15Z"
    assert manifest["retention_days"] == RETENTION_DAYS == 90
    assert manifest["model_tag"] == "model-one:7b"
    assert manifest["model_digest"] == "sha256:" + "c" * 64
    assert manifest["runtime_version"] == "runtime 0.0.0-fixture"
    assert (manifest["seed"], manifest["observer_kind"]) == (None, "fake")
    assert (run / "trials.jsonl").read_bytes() == b""
    assert not (run / "outcome.json").exists()


def test_the_root_is_made_when_it_is_missing(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    assert not (repo / ".scratch").exists()

    started_run(repo)

    assert records_root(repo).is_dir()


def test_a_second_run_with_the_same_id_never_overwrites_the_first(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    first = started_run(repo, Clock(), Entropy())
    first.trial_started(task_id="task-a", variant="v1", repeat=1)
    run = first.run_directory
    assert run is not None
    before = (digest(run / "manifest.json"), digest(run / "trials.jsonl"))

    with pytest.raises(RecordWriteError, match="could not be written"):
        make_recorder(repo, Clock(), Entropy()).begin(plan())

    assert (digest(run / "manifest.json"), digest(run / "trials.jsonl")) == before


def test_an_empty_folder_that_already_has_the_run_id_is_not_reused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    taken = records_root(repo) / "20260105T083015Z-00000001"
    taken.mkdir(parents=True)

    with pytest.raises(RecordWriteError, match="could not be written"):
        make_recorder(repo, Clock(), Entropy()).begin(plan())

    assert list(taken.iterdir()) == []


def test_a_file_is_only_ever_created_never_written_over(tmp_path: Path) -> None:
    path = tmp_path / "manifest.json"
    path.write_bytes(b"first")

    with pytest.raises(FileExistsError):
        eval_records._write_new_file(path, b"second")

    assert path.read_bytes() == b"first"


def test_one_recorder_serves_one_run(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)

    with pytest.raises(RecordWriteError, match="one run"):
        recorder.begin(plan())


def test_a_clock_without_a_time_zone_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = RunRecorder(
        records_root(repo),
        observer_kind="fake",
        repository=repo,
        clock=lambda: START.replace(tzinfo=None),
    )

    with pytest.raises(RecordWriteError, match="aware time"):
        recorder.begin(plan())


@pytest.mark.parametrize(
    "overrides",
    [
        {"model_tag": "http://127.0.0.1:11434/v1"},
        {"model_tag": "C:/Users/someone/model"},
        {"model_tag": "a" * 129},
        {"model_tag": ""},
        {"runtime_version": "http://127.0.0.1:11434"},
        {"runtime_version": "D:/tools/runtime"},
        {"runtime_version": "v" * 65},
        {"model_digest": "c" * 64},
        {"model_digest": "sha256:" + "C" * 64},
        {"endpoint": "http://127.0.0.1:11434/v1"},
        {"temperature": 0.7},
        {"max_retries": 1},
        {"max_steps": 0},
        {"max_steps": 65},
        {"timeout_seconds": 0.0},
        {"timeout_seconds": float("nan")},
        {"repeats": 0},
        {"repeats": 4},
        {"repeats": True},
        {"task_ids": ()},
        {"task_ids": ("../escape",)},
        {"task_ids": ("task-a", "task-a")},
        {"commit": "XYZ"},
        {"tree_clean": "maybe"},
        {"protocol_sha256": "b" * 63},
        {"fixture_sha256": ()},
        {"planned_trials": 0},
        {"planned_unanswerable_trials": 7},
        {"arm": "arm with spaces"},
    ],
    ids=lambda overrides: (
        next(iter(overrides)) + "-" + str(len(str(next(iter(overrides.values())))))
    ),
)
def test_a_plan_with_a_value_outside_the_schema_creates_nothing(
    tmp_path: Path, overrides: dict[str, object]
) -> None:
    repo = make_repo(tmp_path)
    recorder = make_recorder(repo)

    with pytest.raises(RecordSchemaError):
        recorder.begin(plan(**overrides))

    assert not records_root(repo).exists()


# --------------------------------------------------------------------------- #
# the lines
# --------------------------------------------------------------------------- #


def test_every_line_is_on_disk_before_the_next_one_is_written(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)

    recorder.trial_started(task_id="task-a", variant="v1", repeat=1)
    assert [line["record_type"] for line in trial_lines(recorder)] == ["trial_started"]
    recorder.accepted(evaluation_line())
    assert [line["record_type"] for line in trial_lines(recorder)] == [
        "trial_started",
        "evaluation_trial",
    ]
    recorder.withheld(
        task_id="task-a",
        variant="v1",
        repeat=2,
        reason="model_drift",
        execution_status="policy_violation",
        tools_within_allowlist=False,
    )

    last = trial_lines(recorder)[-1]
    assert last == {
        "record_type": "withheld_trial",
        "task_id": "task-a",
        "variant": "v1",
        "repeat": 2,
        "reason": "model_drift",
        "execution_status": "policy_violation",
        "tools_within_allowlist": False,
    }


@pytest.mark.parametrize(
    "bad",
    [
        {"unexpected": "x"},
        {"answer_sha256": []},
        {"answer_sha256": ["f" * 64] * 5},
        {"answer_sha256": ["F" * 64]},
        {"execution_status": "weird"},
        {"task_id": "line\nbreak"},
        {"primary_outcome": "x" * 201},
        {"tools": [["nested"]]},
        {"allowlist": [{"nested": "dict"}]},
        {"steps": object()},
        {"record_type": "withheld_trial"},
    ],
    ids=lambda bad: next(iter(bad)),
)
def test_an_accepted_line_outside_the_closed_schema_is_refused_and_nothing_is_written(
    tmp_path: Path, bad: dict[str, object]
) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    run = recorder.run_directory
    assert run is not None

    with pytest.raises(RecordSchemaError):
        recorder.accepted(evaluation_line(**bad))

    assert (run / "trials.jsonl").read_bytes() == b""


def test_an_accepted_line_with_a_missing_key_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    line = evaluation_line()
    del line["answer_sha256"]

    with pytest.raises(RecordSchemaError):
        recorder.accepted(line)


@pytest.mark.parametrize(
    "bad",
    [
        {"reason": "because"},
        {"reason": "model_drift\n"},
        {"execution_status": "weird"},
        {"execution_status": 3},
        {"tools_within_allowlist": "no"},
        {"repeat": 0},
        {"repeat": True},
        {"task_id": "a b"},
    ],
    ids=lambda bad: next(iter(bad)),
)
def test_a_withheld_line_outside_the_closed_schema_is_refused(
    tmp_path: Path, bad: dict[str, object]
) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    values: dict[str, Any] = {
        "task_id": "task-a",
        "variant": "v1",
        "repeat": 1,
        "reason": "fixture_drift",
        "execution_status": None,
        "tools_within_allowlist": None,
    }
    values.update(bad)

    with pytest.raises(RecordSchemaError):
        recorder.withheld(**values)


def test_a_withheld_trial_may_carry_no_status_when_the_trial_never_finished(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)

    recorder.withheld(
        task_id="task-a",
        variant="v1",
        repeat=1,
        reason="fixture_drift",
        execution_status=None,
        tools_within_allowlist=None,
    )

    assert trial_lines(recorder)[-1]["execution_status"] is None


def test_a_started_line_with_a_bad_identity_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)

    with pytest.raises(RecordSchemaError):
        recorder.trial_started(task_id="../x", variant="v1", repeat=1)


def test_a_failed_write_is_a_fixed_message_without_the_systems_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)

    def fail(*_: object) -> int:
        raise OSError("DISK_FULL_CANARY")

    monkeypatch.setattr(os, "write", fail)

    with pytest.raises(RecordWriteError) as caught:
        recorder.trial_started(task_id="task-a", variant="v1", repeat=1)

    assert "CANARY" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__


# --------------------------------------------------------------------------- #
# the outcome and the reader
# --------------------------------------------------------------------------- #


def finished_run(repo: Path, *, stopped_on: str | None = None) -> RunRecorder:
    recorder = started_run(repo)
    recorder.trial_started(task_id="task-a", variant="v1", repeat=1)
    recorder.accepted(evaluation_line())
    recorder.trial_started(task_id="task-a", variant="v1", repeat=2)
    recorder.withheld(
        task_id="task-a",
        variant="v1",
        repeat=2,
        reason="model_drift",
        execution_status="completed",
        tools_within_allowlist=True,
    )
    recorder.finish(stopped_on=stopped_on, started=2, completed=1, failed=1)
    return recorder


def test_the_outcome_counts_what_was_written_and_hashes_the_trial_file(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)

    recorder = finished_run(repo)

    run = recorder.run_directory
    assert run is not None
    outcome = json.loads((run / "outcome.json").read_text(encoding="ascii"))
    assert outcome == {
        "schema_version": 1,
        "run_id": run.name,
        "ended_at": "2026-01-05T08:30:15Z",
        "stopped_on": None,
        "complete": True,
        "started": 2,
        "completed": 1,
        "failed": 1,
        "records_written": 1,
        "withheld": 1,
        "trials_sha256": digest(run / "trials.jsonl"),
    }


def test_a_finished_run_reads_back_complete(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = finished_run(repo)
    run = recorder.run_directory
    assert run is not None

    reading = read_run(run)

    assert reading.complete
    assert reading.problems == ()
    assert [line["record_type"] for line in reading.lines] == [
        "trial_started",
        "evaluation_trial",
        "trial_started",
        "withheld_trial",
    ]
    assert reading.interrupted_trials == 0


def test_a_run_that_stopped_is_not_complete(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = finished_run(repo, stopped_on="model_drift")
    run = recorder.run_directory
    assert run is not None

    reading = read_run(run)

    assert not reading.complete
    assert reading.problems == ("stopped",)


def test_the_outcome_refuses_a_stop_word_outside_its_set_and_the_run_stays_open_to_read(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)

    with pytest.raises(RecordSchemaError):
        recorder.finish(stopped_on="because", started=0, completed=0, failed=0)

    run = recorder.run_directory
    assert run is not None
    assert not (run / "outcome.json").exists()
    assert "no_outcome" in read_run(run).problems


def test_no_line_can_follow_the_outcome_and_the_outcome_is_written_once(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = finished_run(repo)

    with pytest.raises(RecordWriteError, match="not open for records"):
        recorder.trial_started(task_id="task-a", variant="v1", repeat=3)
    with pytest.raises(RecordWriteError, match="not open for an outcome"):
        recorder.finish(stopped_on=None, started=0, completed=0, failed=0)


def test_a_run_without_an_outcome_is_incomplete(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    recorder.trial_started(task_id="task-a", variant="v1", repeat=1)
    recorder.accepted(evaluation_line())
    run = recorder.run_directory
    assert run is not None

    reading = read_run(run)

    assert reading.problems == ("no_outcome",)
    assert not reading.complete


def test_a_trial_that_started_and_never_closed_is_an_interrupted_trial(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    recorder.trial_started(task_id="task-a", variant="v1", repeat=1)
    recorder.accepted(evaluation_line())
    recorder.trial_started(task_id="task-a", variant="v1", repeat=2)
    run = recorder.run_directory
    assert run is not None

    reading = read_run(run)

    assert reading.interrupted_trials == 1
    assert "interrupted_trial" in reading.problems


def test_two_starts_in_a_row_leave_both_trials_interrupted(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    recorder.trial_started(task_id="task-a", variant="v1", repeat=1)
    recorder.trial_started(task_id="task-a", variant="v1", repeat=2)
    run = recorder.run_directory
    assert run is not None

    assert read_run(run).interrupted_trials == 2


def test_a_partial_last_line_is_reported_and_never_repaired(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    recorder.trial_started(task_id="task-a", variant="v1", repeat=1)
    recorder.accepted(evaluation_line())
    run = recorder.run_directory
    assert run is not None
    with (run / "trials.jsonl").open("ab") as handle:
        handle.write(b'{"record_type":"trial_sta')
    before = digest(run / "trials.jsonl")

    reading = read_run(run)

    assert reading.truncated_tail
    assert reading.interrupted_trials == 1
    assert "truncated_tail" in reading.problems
    assert len(reading.lines) == 2
    assert digest(run / "trials.jsonl") == before


def test_a_partial_line_after_an_open_start_is_the_same_interrupted_trial(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    recorder.trial_started(task_id="task-a", variant="v1", repeat=1)
    run = recorder.run_directory
    assert run is not None
    with (run / "trials.jsonl").open("ab") as handle:
        handle.write(b'{"record_type":"evaluation_tr')

    assert read_run(run).interrupted_trials == 1


def test_a_trial_file_changed_after_the_outcome_no_longer_matches_its_hash(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = finished_run(repo)
    run = recorder.run_directory
    assert run is not None
    with (run / "trials.jsonl").open("ab") as handle:
        handle.write(
            b'{"record_type":"trial_started","task_id":"task-a","variant":"v1","repeat":3}\n'
        )

    assert "trials_changed" in read_run(run).problems


def test_a_trial_line_with_a_number_that_is_not_a_number_is_not_read(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    run = recorder.run_directory
    assert run is not None
    line = json.dumps(evaluation_line(temperature=float("nan")))
    assert "NaN" in line
    (run / "trials.jsonl").write_text(line + "\n", encoding="ascii")

    with pytest.raises(RecordReadError, match="not valid JSON"):
        read_run(run)


def test_a_line_outside_the_schema_is_not_read(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    run = recorder.run_directory
    assert run is not None
    line = evaluation_line(extra="x")
    (run / "trials.jsonl").write_text(json.dumps(line) + "\n", encoding="ascii")

    with pytest.raises(RecordReadError, match="trial line"):
        read_run(run)


def test_an_unknown_line_type_is_not_read(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    run = recorder.run_directory
    assert run is not None
    (run / "trials.jsonl").write_text('{"record_type":"note"}\n', encoding="ascii")

    with pytest.raises(RecordReadError, match="trial line"):
        read_run(run)


@pytest.mark.parametrize(
    "started_at",
    [
        "2026-02-30T00:00:00Z",
        "9999-12-31T23:59:59Z",
        "0000-01-01T00:00:00Z",
        "2026-13-01T00:00:00Z",
    ],
    ids=["30-february", "year-9999", "year-0", "month-13"],
)
def test_a_start_time_that_is_not_a_date_is_a_schema_error_and_not_a_crash(
    tmp_path: Path, started_at: str
) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    run = recorder.run_directory
    assert run is not None
    manifest = json.loads((run / "manifest.json").read_text(encoding="ascii"))
    manifest["started_at"] = started_at

    with pytest.raises(RecordSchemaError):
        check_manifest(manifest)
    (run / "manifest.json").write_text(json.dumps(manifest), encoding="ascii")
    with pytest.raises(RecordReadError):
        read_run(run)


@pytest.mark.parametrize(
    "bad", [[], {}, ["completed"], 3], ids=["list", "dict", "list-of-ok", "int"]
)
def test_a_status_that_cannot_be_looked_up_is_a_schema_error_in_every_line_type(
    bad: object,
) -> None:
    with pytest.raises(RecordSchemaError):
        check_evaluation_trial(evaluation_line(execution_status=bad))
    withheld = {
        "record_type": "withheld_trial",
        "task_id": "task-a",
        "variant": "v1",
        "repeat": 1,
        "reason": "model_drift",
        "execution_status": bad,
        "tools_within_allowlist": True,
    }
    with pytest.raises(RecordSchemaError):
        check_withheld_trial(withheld)
    with pytest.raises(RecordSchemaError):
        check_withheld_trial({**withheld, "execution_status": None, "reason": bad})


def test_a_manifest_with_an_extra_key_is_not_read(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    run = recorder.run_directory
    assert run is not None
    manifest = json.loads((run / "manifest.json").read_text(encoding="ascii"))
    manifest["note"] = "x"
    (run / "manifest.json").write_text(json.dumps(manifest), encoding="ascii")

    with pytest.raises(RecordReadError, match="manifest"):
        read_run(run)


def test_a_manifest_whose_retention_date_was_moved_is_not_read(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    run = recorder.run_directory
    assert run is not None
    manifest = json.loads((run / "manifest.json").read_text(encoding="ascii"))
    manifest["retain_until"] = "2099-01-01T00:00:00Z"
    (run / "manifest.json").write_text(json.dumps(manifest), encoding="ascii")

    with pytest.raises(RecordReadError, match="manifest"):
        read_run(run)


def test_a_manifest_whose_run_id_date_is_not_its_start_time_is_not_read(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    run = recorder.run_directory
    assert run is not None
    moved = run.parent / "20990101T000000Z-00000001"
    shutil.copytree(run, moved)
    manifest = json.loads((moved / "manifest.json").read_text(encoding="ascii"))
    manifest["run_id"] = moved.name
    (moved / "manifest.json").write_text(json.dumps(manifest), encoding="ascii")

    with pytest.raises(RecordReadError, match="manifest"):
        read_run(moved)


def test_an_outcome_that_contradicts_itself_is_not_read(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = finished_run(repo, stopped_on="model_drift")
    run = recorder.run_directory
    assert run is not None
    outcome = json.loads((run / "outcome.json").read_text(encoding="ascii"))
    outcome["complete"] = True
    (run / "outcome.json").write_text(json.dumps(outcome), encoding="ascii")

    with pytest.raises(RecordReadError, match="outcome"):
        read_run(run)


def test_a_folder_in_place_of_the_manifest_is_not_read(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    run = recorder.run_directory
    assert run is not None
    (run / "manifest.json").unlink()
    (run / "manifest.json").mkdir()

    with pytest.raises(RecordReadError, match="regular file"):
        read_run(run)


def test_an_observer_kind_other_than_real_or_fake_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)

    with pytest.raises(RecordWriteError, match="real"):
        RunRecorder(
            records_root(repo),
            observer_kind="maybe",  # type: ignore[arg-type]
            repository=repo,
        )


def test_a_manifest_copied_to_another_folder_names_the_wrong_run(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    run = recorder.run_directory
    assert run is not None
    other = run.parent / "20260105T083015Z-0000000f"
    other.mkdir()
    (other / "manifest.json").write_bytes((run / "manifest.json").read_bytes())

    with pytest.raises(RecordReadError, match="another run"):
        read_run(other)


@pytest.mark.parametrize(
    "text",
    ["[" * 5000, "NaN", '{"a": Infinity}', "not json", "\ud800", ""],
    ids=["deep", "nan", "infinity", "text", "lone-surrogate", "empty"],
)
def test_a_manifest_that_is_not_plain_json_is_unreadable_not_a_crash(
    tmp_path: Path, text: str
) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    run = recorder.run_directory
    assert run is not None
    (run / "manifest.json").write_bytes(text.encode("utf-8", errors="surrogatepass"))

    with pytest.raises(RecordReadError):
        read_run(run)


def test_a_manifest_that_is_a_link_is_not_followed(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    run = recorder.run_directory
    assert run is not None
    real = tmp_path / "real-manifest.json"
    real.write_bytes((run / "manifest.json").read_bytes())
    (run / "manifest.json").unlink()
    make_symlink(run / "manifest.json", real)

    with pytest.raises(RecordReadError, match="regular file"):
        read_run(run)


def test_a_record_file_over_the_size_limit_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    recorder = started_run(repo)
    run = recorder.run_directory
    assert run is not None
    monkeypatch.setattr(eval_records, "_MAX_FILE_BYTES", 10)

    with pytest.raises(RecordReadError, match="too large"):
        read_run(run)


# --------------------------------------------------------------------------- #
# a kill leaves a readable, incomplete run
# --------------------------------------------------------------------------- #

KILLED_CHILD = """
import os, sys
from pathlib import Path
sys.path[:0] = [sys.argv[1], sys.argv[2]]
from eval_records import RunRecorder
from tests.records_support import evaluation_line, plan
repo = Path(sys.argv[3])
recorder = RunRecorder(repo / ".scratch" / "eval-runs", observer_kind="fake", repository=repo)
recorder.begin(plan())
recorder.trial_started(task_id="task-a", variant="v1", repeat=1)
recorder.accepted(evaluation_line())
recorder.trial_started(task_id="task-a", variant="v1", repeat=2)
os._exit(3)
"""


def test_a_process_killed_between_trials_leaves_earlier_lines_readable(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)

    done = subprocess.run(  # noqa: S603 - fixed argv, test-owned code
        [sys.executable, "-I", "-c", KILLED_CHILD, str(SCRIPTS), str(TESTS), str(repo)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert done.returncode == 3, done.stderr
    runs = list(scan_runs(records_root(repo), START))
    assert len(runs) == 1
    reading = read_run(runs[0].path)
    assert [line["record_type"] for line in reading.lines] == [
        "trial_started",
        "evaluation_trial",
        "trial_started",
    ]
    assert not reading.complete
    assert reading.problems == ("no_outcome", "interrupted_trial")


# --------------------------------------------------------------------------- #
# retention
# --------------------------------------------------------------------------- #

NINETY_DAYS = timedelta(days=90)


@pytest.mark.parametrize(
    ("offset", "expired"),
    [
        (NINETY_DAYS - timedelta(seconds=1), False),
        (NINETY_DAYS, True),
        (NINETY_DAYS + timedelta(seconds=1), True),
    ],
    ids=["one-second-before", "at", "one-second-after"],
)
def test_a_run_is_expired_from_the_second_its_retention_date_arrives(
    tmp_path: Path, offset: timedelta, expired: bool
) -> None:
    repo = make_repo(tmp_path)
    started_run(repo)

    (entry,) = scan_runs(records_root(repo), START + offset)

    assert entry.expired is expired
    assert entry.retain_until == START + NINETY_DAYS


@pytest.mark.parametrize(
    ("offset", "refused"),
    [
        (NINETY_DAYS - timedelta(seconds=1), False),
        (NINETY_DAYS, True),
        (NINETY_DAYS + timedelta(seconds=1), True),
    ],
    ids=["one-second-before", "at", "one-second-after"],
)
def test_a_new_run_is_refused_while_an_expired_one_is_still_on_disk(
    tmp_path: Path, offset: timedelta, refused: bool
) -> None:
    repo = make_repo(tmp_path)
    started_run(repo, Clock(), Entropy(1))
    later = make_recorder(repo, Clock(START + offset), Entropy(2))

    if refused:
        with pytest.raises(ExpiredRunsError, match=r"1 run\(s\) are past retention"):
            later.begin(plan())
        assert len(scan_runs(records_root(repo), START)) == 1
    else:
        later.begin(plan())
        assert len(scan_runs(records_root(repo), START)) == 2


def test_the_refusal_for_expired_runs_points_to_the_removal_by_hand(tmp_path: Path) -> None:
    """A run the script refuses to delete would otherwise block every new run with no way out."""
    repo = make_repo(tmp_path)
    started_run(repo)
    later = make_recorder(repo, Clock(START + NINETY_DAYS), Entropy(2))

    with pytest.raises(ExpiredRunsError) as caught:
        later.begin(plan())

    message = str(caught.value)
    for word in ("list", "by hand", "unreadable", "eval_retention.py"):
        assert word in message, word
    assert "rmtree" not in message
    assert "rm -" not in message


def test_the_refusal_names_the_command_and_no_run(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    first = started_run(repo)
    later = make_recorder(repo, Clock(START + NINETY_DAYS), Entropy(2))

    with pytest.raises(ExpiredRunsError) as caught:
        later.begin(plan())

    assert "eval_retention.py" in str(caught.value)
    assert first.run_id not in str(caught.value)


def test_a_run_with_no_readable_manifest_is_dated_by_its_name(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    root = records_root(repo)
    (root / "20260105T083015Z-0000000a").mkdir(parents=True)

    (entry,) = scan_runs(root, START + NINETY_DAYS - timedelta(seconds=1))
    assert (entry.expired, entry.readable) == (False, False)
    (entry,) = scan_runs(root, START + NINETY_DAYS)
    assert (entry.expired, entry.readable, entry.complete) == (True, False, None)


@pytest.mark.parametrize(
    ("name", "expired"),
    [
        ("99991231T000000Z-0000000a", True),
        ("99991003T000000Z-0000000a", True),
        ("99991002T000000Z-0000000a", False),
        ("00010101T000000Z-0000000a", True),
    ],
    ids=["year-9999-end", "first-overflow-day", "last-day-that-fits", "year-1"],
)
def test_a_run_name_at_the_edge_of_the_calendar_is_listed_and_not_a_crash(
    tmp_path: Path, name: str, expired: bool
) -> None:
    """A name that cannot be dated counts as expired; one that can is dated by its name."""
    repo = make_repo(tmp_path)
    root = records_root(repo)
    (root / name).mkdir(parents=True)

    (entry,) = scan_runs(root, START)

    assert entry.run_id == name
    assert (entry.readable, entry.real_folder) == (False, True)
    assert entry.expired is expired


FIVE_MINUTES = timedelta(minutes=5)


@pytest.mark.parametrize(
    ("now_before_start", "future"),
    [
        (timedelta(0), False),
        (timedelta(seconds=1), False),
        (FIVE_MINUTES, False),
        (FIVE_MINUTES + timedelta(seconds=1), True),
        (timedelta(days=1), True),
    ],
    ids=["same-second", "one-second-skew", "at-the-tolerance", "one-second-past-it", "a-day-ahead"],
)
def test_a_run_that_starts_after_now_is_future_unless_the_skew_is_small(
    tmp_path: Path, now_before_start: timedelta, future: bool
) -> None:
    """The stamps have one-second resolution, and clocks step by seconds; a date is not a skew."""
    repo = make_repo(tmp_path)
    started_run(repo)

    (entry,) = scan_runs(records_root(repo), START - now_before_start)

    assert entry.future is future
    assert entry.readable
    assert entry.expired is False


def test_a_future_dated_folder_with_no_manifest_is_future_and_not_expired(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    root = records_root(repo)
    (root / "20260105T083015Z-0000000a").mkdir(parents=True)

    (entry,) = scan_runs(root, START - timedelta(days=1))

    assert (entry.future, entry.expired, entry.readable) == (True, False, False)


@pytest.mark.parametrize(
    ("name", "future"),
    [
        ("99991002T000000Z-0000000a", True),
        ("99991231T000000Z-0000000a", False),
        ("20260230T000000Z-0000000a", False),
        ("00010101T000000Z-0000000a", False),
    ],
    ids=["last-day-that-fits", "overflows-when-dated", "not-a-date", "year-1"],
)
def test_a_name_that_cannot_be_dated_is_expired_not_future(
    tmp_path: Path, name: str, future: bool
) -> None:
    """Only a name that really dates to a later time is future; the clamped ones stay expired."""
    repo = make_repo(tmp_path)
    (records_root(repo) / name).mkdir(parents=True)

    (entry,) = scan_runs(records_root(repo), START)

    assert entry.future is future
    assert entry.expired is not future


def test_a_new_run_is_refused_while_a_future_dated_one_is_on_disk(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    first = started_run(repo, Clock(START + timedelta(days=30)), Entropy(1))
    later = make_recorder(repo, Clock(START), Entropy(2))

    message = r"1 run\(s\) are dated after the current time"
    with pytest.raises(ExpiredRunsError, match=message) as caught:
        later.begin(plan())

    assert "past retention" not in str(caught.value)
    assert "--apply" not in str(caught.value)
    assert first.run_id is not None
    assert first.run_id not in str(caught.value)
    assert len(scan_runs(records_root(repo), START)) == 1


def test_one_message_counts_expired_and_future_runs_separately(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    started_run(repo, Clock(START - NINETY_DAYS), Entropy(1))
    (records_root(repo) / "20260301T000000Z-0000000a").mkdir()

    with pytest.raises(ExpiredRunsError) as caught:
        make_recorder(repo, Clock(START), Entropy(3)).begin(plan())

    assert "1 run(s) are past retention" in str(caught.value)
    assert "1 run(s) are dated after the current time" in str(caught.value)


def test_a_run_never_blocks_the_next_one_by_its_own_start_time(tmp_path: Path) -> None:
    """The begin path: a manifest's own start, and a clock that steps back a second."""
    repo = make_repo(tmp_path)
    first = started_run(repo, Clock(START), Entropy(1))
    (entry,) = scan_runs(records_root(repo), START)
    assert entry.future is False

    second = make_recorder(repo, Clock(START - timedelta(seconds=1)), Entropy(2))
    second.begin(plan())

    assert first.run_id != second.run_id
    assert len(scan_runs(records_root(repo), START)) == 2


def test_a_run_name_that_overflows_when_dated_counts_as_expired_and_blocks_a_new_run(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    (records_root(repo) / "99991231T000000Z-0000000a").mkdir(parents=True)

    (entry,) = scan_runs(records_root(repo), START)
    assert entry.expired
    with pytest.raises(ExpiredRunsError, match="past retention"):
        make_recorder(repo, Clock(), Entropy(2)).begin(plan())


def test_a_run_name_that_is_not_a_date_counts_as_expired(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    root = records_root(repo)
    (root / "20269999T999999Z-0000000a").mkdir(parents=True)

    (entry,) = scan_runs(root, START)

    assert entry.expired


def test_a_folder_or_file_that_is_not_a_run_does_not_block_a_new_run(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    root = records_root(repo)
    root.mkdir(parents=True)
    (root / "deletions.jsonl").write_text("", encoding="utf-8")
    (root / "notes").mkdir()
    (root / "20200101T000000Z-zzzzzzzz").mkdir()

    started_run(repo)

    assert len(scan_runs(root, START)) == 1


def test_a_missing_root_has_no_runs(tmp_path: Path) -> None:
    assert scan_runs(tmp_path / "nowhere", START) == ()
