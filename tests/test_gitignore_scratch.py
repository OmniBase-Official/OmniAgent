"""The tracked ``.gitignore`` must ignore ``/.scratch/`` (brief 49).

Isolated trees for every role live under ``.scratch/``. Until now it was ignored only through a
clone-local ``.git/info/exclude`` line, so in a fresh clone ``git add -A`` would stage a tree.
This test builds a throwaway repository around a copy of the REAL ``.gitignore``, with the global
and per-clone ignore sources emptied, and asks git; it also fails if a tracked path ever starts
with ``.scratch``.

Static: local git only, no network, no model. ``GIT_*`` is scrubbed (a git hook exports
``GIT_DIR``) and the global config is replaced, so nothing on the developer's machine decides.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parent.parent
GIT = shutil.which("git")
PATTERN = "/.scratch/"
SAMPLE = ".scratch/tree/sub/y.txt"


def run_git(
    root: Path, *args: str, stdin: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    assert GIT is not None, "git is required for this test and was not found on PATH"
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    empty_global_ignore = f"core.excludesFile={root.parent / 'no-global-ignore'}"
    return subprocess.run(  # noqa: S603 - controlled argv; shell=False
        [GIT, "-C", str(root), "-c", empty_global_ignore, *args],
        input=stdin,
        capture_output=True,
        env=env,
        check=False,
        timeout=60,
    )


def make_repo(tmp_path: Path, gitignore: bytes) -> Path:
    (tmp_path / "no-global-ignore").write_bytes(b"")
    repo = tmp_path / "repo"
    repo.mkdir()
    assert run_git(repo, "init", "-q").returncode == 0
    (repo / ".gitignore").write_bytes(gitignore)
    (repo / "keep.txt").write_bytes(b"x\n")
    (repo / SAMPLE).parent.mkdir(parents=True)
    (repo / SAMPLE).write_bytes(b"x\n")
    return repo


def tracked_scratch(root: Path) -> list[str]:
    done = run_git(root, "ls-files", "-z")
    assert done.returncode == 0, "git ls-files failed"
    names = done.stdout.decode("utf-8", "replace").split("\0")
    return [name for name in names if name.startswith(".scratch")]


def real_gitignore() -> bytes:
    return (PROJECT / ".gitignore").read_bytes()


def test_the_tracked_gitignore_names_scratch_as_the_source_of_the_ignore(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, real_gitignore())

    done = run_git(repo, "check-ignore", "-v", "--no-index", SAMPLE)

    assert done.returncode == 0
    source, _, path = done.stdout.decode().rstrip("\n").partition("\t")
    assert path == SAMPLE
    assert source.startswith(".gitignore:")
    assert source.endswith(f":{PATTERN}")


def test_git_add_all_in_a_fresh_repository_stages_nothing_under_scratch(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, real_gitignore())

    assert run_git(repo, "add", "-A").returncode == 0

    staged = run_git(repo, "ls-files", "-z").stdout.decode().split("\0")
    assert "keep.txt" in staged
    assert [name for name in staged if name.startswith(".scratch")] == []


def test_without_the_rule_a_fresh_repository_would_stage_scratch(tmp_path: Path) -> None:
    """Proves the two checks above can fail: the same repository without the line stages it."""
    repo = make_repo(tmp_path, b"# empty\n")

    assert run_git(repo, "check-ignore", "-q", "--no-index", SAMPLE).returncode == 1
    run_git(repo, "add", "-A")
    assert tracked_scratch(repo) == [SAMPLE]


def test_the_real_repository_tracks_nothing_under_scratch() -> None:
    assert tracked_scratch(PROJECT) == [], ".scratch is local-only; do not track files there"


def test_a_tracked_scratch_path_would_be_found(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, real_gitignore())
    assert run_git(repo, "add", "-f", SAMPLE).returncode == 0

    assert tracked_scratch(repo) == [SAMPLE]


@pytest.mark.parametrize("name", ["scratch/a.txt", "docs/.scratch/a.txt", ".scratchpad/a.txt"])
def test_the_rule_is_anchored_to_the_one_directory(tmp_path: Path, name: str) -> None:
    repo = make_repo(tmp_path, real_gitignore())
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_bytes(b"x\n")

    assert run_git(repo, "check-ignore", "-q", "--no-index", name).returncode == 1
