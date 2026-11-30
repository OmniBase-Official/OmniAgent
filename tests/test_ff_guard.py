"""scripts/ff_guard.py refuses a fast-forward that would overwrite a file git does not track.

Measured with git 2.56.1: ``git merge --ff-only`` silently replaces an IGNORED untracked file
when the incoming commit tracks the same path (an UNTRACKED, not ignored file it refuses on its
own). The owner's main checkout holds ignored private rule files while the integration line
tracks the same names, so the guard names every such path before the merge, from names only.

Every repository is a throwaway under ``tmp_path``, built with ``GIT_*`` scrubbed (a git hook
exports ``GIT_DIR``). Commits take their identity from ``-c`` on the command line, never from a
config file. Non-ASCII names are built from code points so this source stays ASCII.

Static: local git only, no network, no model.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ff_guard

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "ff_guard.py"
GIT = shutil.which("git")
IDENTITY = ("-c", "user.name=guard-test", "-c", "user.email=guard-test@invalid")
PRIVATE = "PRIVATE-TEXT"
BRANCH = "BRANCH-TEXT"


def clean_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    assert GIT is not None, "git is required for this test and was not found on PATH"
    done = subprocess.run(  # noqa: S603 - controlled argv; shell=False
        [GIT, "-C", str(root), *IDENTITY, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=clean_env(),
        check=False,
        timeout=60,
    )
    assert not check or done.returncode == 0, f"git {args[0]} failed: {done.returncode}"
    return done


def write(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def guard(
    root: Path, ref: str = "feat", env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - controlled argv; shell=False
        [sys.executable, "-I", str(SCRIPT), ref, "--root", str(root)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**(env or clean_env()), "PYTHONIOENCODING": "utf-8"},
        check=False,
        timeout=60,
    )


def make_repo(root: Path, head_files: dict[str, str] | None = None) -> Path:
    root.mkdir()
    git(root, "init", "-q")
    for name, text in {"a.txt": "base\n", **(head_files or {})}.items():
        write(root, name, text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    git(root, "branch", "-M", "base")
    return root


def collide(
    tmp_path: Path, name: str = "RULES.md", *, ignore: bool = True, ref_files: int = 1
) -> Path:
    """HEAD is ``base``; ``feat`` tracks ``name`` (and ``ref_files - 1`` more); the work tree
    holds an untracked ``name`` with PRIVATE, ignored by ``.git/info/exclude`` if ``ignore``."""
    repo = make_repo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "feat")
    for index in range(ref_files):
        write(repo, name if index == 0 else f"extra{index}.md", BRANCH)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "feat")
    git(repo, "checkout", "-q", "base")
    for index in range(ref_files):
        write(repo, name if index == 0 else f"extra{index}.md", PRIVATE)
    if ignore:
        exclude = repo / ".git" / "info" / "exclude"
        with exclude.open("ab") as handle:
            for index in range(ref_files):
                handle.write(f"/{name if index == 0 else f'extra{index}.md'}\n".encode())
    return repo


def read(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def shown(done: subprocess.CompletedProcess[str]) -> str:
    return done.stdout + done.stderr


def test_git_really_overwrites_an_ignored_file_on_a_fast_forward(tmp_path: Path) -> None:
    """The premise: without this the guard could be refusing something git never does."""
    repo = collide(tmp_path)

    merged = git(repo, "merge", "--ff-only", "feat", check=False)

    assert merged.returncode == 0
    assert read(repo / "RULES.md") == BRANCH


def test_git_itself_refuses_to_overwrite_an_untracked_file_that_is_not_ignored(
    tmp_path: Path,
) -> None:
    repo = collide(tmp_path, ignore=False)

    merged = git(repo, "merge", "--ff-only", "feat", check=False)

    assert merged.returncode != 0
    assert read(repo / "RULES.md") == PRIVATE


def test_the_guard_refuses_the_fast_forward_that_would_overwrite_an_ignored_file(
    tmp_path: Path,
) -> None:
    repo = collide(tmp_path)

    done = guard(repo)

    assert done.returncode == 1
    assert done.stdout.splitlines() == ["RULES.md: ignored, and feat tracks it"]
    assert PRIVATE not in shown(done)
    assert BRANCH not in shown(done)
    assert read(repo / "RULES.md") == PRIVATE


def test_the_guard_refuses_an_untracked_file_that_is_not_ignored(tmp_path: Path) -> None:
    done = guard(collide(tmp_path, ignore=False))

    assert done.returncode == 1
    assert done.stdout.splitlines() == ["RULES.md: untracked, and feat tracks it"]


def test_an_ignored_file_the_target_does_not_track_is_safe_and_survives_the_merge(
    tmp_path: Path,
) -> None:
    repo = collide(tmp_path, "other.md")
    (repo / "other.md").unlink()
    write(repo, "notes.txt", PRIVATE)
    (repo / ".git" / "info" / "exclude").write_bytes(b"/notes.txt\n")

    done = guard(repo)
    merged = git(repo, "merge", "--ff-only", "feat", check=False)

    assert (done.returncode, done.stdout) == (0, "")
    assert merged.returncode == 0
    assert read(repo / "notes.txt") == PRIVATE
    assert read(repo / "other.md") == BRANCH


def test_a_path_tracked_in_head_is_left_to_git(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo", {"RULES.md": "old\n"})
    git(repo, "checkout", "-q", "-b", "feat")
    write(repo, "RULES.md", BRANCH)
    git(repo, "commit", "-q", "-a", "-m", "feat")
    git(repo, "checkout", "-q", "base")
    (repo / ".git" / "info" / "exclude").write_bytes(b"/RULES.md\n")

    assert guard(repo).returncode == 0


@pytest.mark.parametrize(
    "name",
    [
        "sub/dir/RULES.md",
        "with space.md",
        "a b/c d.txt",
        "caf" + chr(0xE9) + ".md",
        chr(0x4E2D) + chr(0x6587) + ".txt",
    ],
)
def test_a_collision_is_found_under_a_subdirectory_with_spaces_or_non_ascii(
    tmp_path: Path, name: str
) -> None:
    done = guard(collide(tmp_path, name))

    assert done.returncode == 1
    assert [line.split(":")[0] for line in done.stdout.splitlines()] == [
        name.encode("ascii", "backslashreplace").decode()
    ]


def test_every_collision_gets_one_line_and_a_long_list_is_cut(tmp_path: Path) -> None:
    few = guard(collide(tmp_path, ref_files=3))
    assert few.returncode == 1
    assert len(few.stdout.splitlines()) == 3

    (tmp_path / "again").mkdir()
    many = guard(collide(tmp_path / "again", ref_files=ff_guard.MAX_LINES + 5))
    lines = many.stdout.splitlines()
    assert many.returncode == 1
    assert len(lines) == ff_guard.MAX_LINES + 1
    assert lines[-1] == "... and 5 more"


def test_the_target_equal_to_head_has_nothing_to_collide(tmp_path: Path) -> None:
    repo = collide(tmp_path)

    assert guard(repo, "HEAD").returncode == 0
    assert guard(repo, "base").returncode == 0


def test_a_ref_that_does_not_exist_is_a_usage_error_not_a_pass(tmp_path: Path) -> None:
    done = guard(collide(tmp_path), "no-such-branch")

    assert done.returncode == 2
    assert done.stdout == ""
    assert "Traceback" not in done.stderr
    assert "no-such-branch" not in done.stderr


@pytest.mark.parametrize("ref", ["--upload-pack=x", "-", ""])
def test_a_ref_that_looks_like_an_option_is_refused(tmp_path: Path, ref: str) -> None:
    repo = collide(tmp_path)

    done = subprocess.run(  # noqa: S603 - controlled argv; shell=False
        [sys.executable, "-I", str(SCRIPT), "--root", str(repo), "--", ref],
        capture_output=True,
        text=True,
        env=clean_env(),
        check=False,
        timeout=60,
    )

    assert done.returncode == 2
    assert done.stdout == ""


@pytest.mark.parametrize("ref", ["--upload-pack=x", "-x", "-", ""])
def test_an_option_like_target_is_refused_before_git_is_run(
    ref: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``^{commit}`` suffix would also make git refuse these; this aims at the guard."""

    def forbidden(*_args: object, **_kwargs: object) -> bytes:
        raise AssertionError("git was run for an option-like target")

    monkeypatch.setattr(ff_guard, "run", forbidden)

    with pytest.raises(ff_guard.GuardError, match="must be a branch, tag or commit name"):
        ff_guard.collisions(Path(), ref)


def test_a_root_that_is_not_a_work_tree_is_a_usage_error(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    bare = tmp_path / "bare.git"
    git(tmp_path, "clone", "-q", "--bare", str(collide(tmp_path)), str(bare))

    assert guard(plain).returncode == 2
    assert guard(bare).returncode == 2
    assert guard(tmp_path / "missing").returncode == 2


def test_a_repository_without_a_commit_is_a_usage_error(tmp_path: Path) -> None:
    repo = tmp_path / "empty"
    repo.mkdir()
    git(repo, "init", "-q")

    assert guard(repo, "HEAD").returncode == 2


def test_inherited_git_variables_do_not_redirect_the_guard(tmp_path: Path) -> None:
    """A pre-push hook exports GIT_DIR; the guard must still look at the repository it was given."""
    repo = collide(tmp_path)
    other = make_repo(tmp_path / "other")
    hostile = {
        **clean_env(),
        "GIT_DIR": str(other / ".git"),
        "GIT_WORK_TREE": str(other),
        "GIT_INDEX_FILE": str(other / ".git" / "index"),
    }

    done = guard(repo, env=hostile)

    assert done.returncode == 1
    assert done.stdout.splitlines() == ["RULES.md: ignored, and feat tracks it"]


def test_a_missing_git_is_not_read_as_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = collide(tmp_path)
    monkeypatch.setattr(ff_guard, "GIT", None)

    with pytest.raises(ff_guard.GuardError):
        ff_guard.collisions(repo, "feat")


def test_a_name_is_shown_without_control_characters_and_bounded() -> None:
    hostile = "a\nb\x1b[31m\x00" + "x" * 500

    shown_name = ff_guard.show(hostile)

    assert "\n" not in shown_name
    assert "\x1b" not in shown_name
    assert "\x00" not in shown_name
    assert shown_name.startswith("a?b?[31m?x")
    assert len(shown_name) <= ff_guard.MAX_NAME + 3
