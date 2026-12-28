"""Shared helpers for the run-record tests: a throwaway repository and a valid plan.

Everything is built under ``tmp_path`` with invented names. ``GIT_*`` is scrubbed (a git hook
exports ``GIT_DIR``) and the global config is replaced, so nothing on the developer's machine
decides what Git says.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from eval_records import RunPlan

GIT = shutil.which("git")
START = datetime(2026, 1, 5, 8, 30, 15, tzinfo=UTC)


def run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    assert GIT is not None, "git is required for this test and was not found on PATH"
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_AUTHOR_NAME"] = env["GIT_COMMITTER_NAME"] = "fixture"
    env["GIT_AUTHOR_EMAIL"] = env["GIT_COMMITTER_EMAIL"] = "noreply@anthropic.com"
    return subprocess.run(  # noqa: S603 - controlled argv, shell=False
        [GIT, "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=60,
    )


def make_repo(
    tmp_path: Path,
    *,
    gitignore: str | None = "/.scratch/\n",
    commit: bool = False,
    track_gitignore: bool = True,
    commit_gitignore: bool = True,
) -> Path:
    """A repository, with ``.scratch/`` ignored unless told otherwise.

    The ``.gitignore`` is added to the index (tracked) and committed, alone, unless told
    otherwise: the records root is accepted only for a rule that is committed. ``commit=True``
    also commits a second file, which a worktree needs and nothing else here does.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    assert run_git(repo, "init", "-q").returncode == 0
    if gitignore is not None:
        (repo / ".gitignore").write_text(gitignore, encoding="utf-8")
        if track_gitignore:
            assert run_git(repo, "add", ".gitignore").returncode == 0
    if commit:
        (repo / "keep.txt").write_text("x\n", encoding="utf-8")
        assert run_git(repo, "add", "-A").returncode == 0
        assert run_git(repo, "commit", "-q", "-m", "fixture").returncode == 0
    elif commit_gitignore and gitignore is not None and track_gitignore:
        assert run_git(repo, "commit", "-q", "-m", "fixture").returncode == 0
    return repo


def records_root(repo: Path) -> Path:
    return repo / ".scratch" / "eval-runs"


def make_junction(link: Path, target: Path) -> None:
    """A Windows directory junction, or skip when the host cannot make one."""
    # os.name, not sys.platform: mypy treats a sys.platform test as a fixed fact for the platform
    # it checks, and pytest.skip never returns, so on Linux it called the rest of this unreachable.
    if os.name != "nt":
        pytest.skip("Windows junctions require Windows")
    done = subprocess.run(  # noqa: S603 - fixed argv
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if done.returncode != 0:
        pytest.skip("could not create a junction")


def make_symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError):
        pytest.skip("this environment does not allow creating symlinks")


def plan(**overrides: object) -> RunPlan:
    """A valid run plan for two invented tasks, three repeats."""
    values: dict[str, object] = {
        "arm": "react-baseline",
        "task_ids": ("task-a", "task-b"),
        "repeats": 3,
        "planned_trials": 6,
        "planned_unanswerable_trials": 0,
        "commit": "87a1297",
        "tree_clean": True,
        "fixture_sha256": ("a" * 64,),
        "protocol_sha256": "b" * 64,
        "model_tag": "model-one:7b",
        "model_digest": "sha256:" + "c" * 64,
        "runtime_version": "runtime 0.0.0-fixture",
        "endpoint": "loopback",
        "temperature": 0.0,
        "max_steps": 8,
        "timeout_seconds": 180.0,
        "max_retries": 0,
    }
    values.update(overrides)
    return RunPlan(**values)  # type: ignore[arg-type]


def evaluation_line(**overrides: object) -> dict[str, object]:
    """A syntactically valid accepted-trial line of schema version 3 with invented values.

    Unless ``read_file_arg_shape`` is given, it is fitted to the final ``tools``: ``exact`` at
    each ``read_file`` and ``not_read_file`` elsewhere, so only the field under test differs.
    """
    values = evaluation_line_v2()
    values.update(overrides)
    if "read_file_arg_shape" not in overrides:
        values["read_file_arg_shape"] = fitted_arg_shapes(values["tools"])
    return values


def fitted_arg_shapes(tools: object) -> list[str]:
    """One argument-shape word per tool: ``exact`` at ``read_file``, else ``not_read_file``."""
    names = tools if type(tools) is list else []
    return ["exact" if name == "read_file" else "not_read_file" for name in names]


def evaluation_line_v2(**overrides: object) -> dict[str, object]:
    """A syntactically valid accepted-trial line of schema version 2 (run 3)."""
    values = evaluation_line_v1(tool_ending=["ok"])
    values.update(overrides)
    return values


def evaluation_line_v1(**overrides: object) -> dict[str, object]:
    """A syntactically valid accepted-trial line of schema version 1 (runs 1 and 2)."""
    values: dict[str, object] = {
        "record_type": "evaluation_trial",
        "cohort_id_hmac_sha256": "d" * 64,
        "trial_id": "d" * 64 + "/task-a/r1",
        "task_id": "task-a",
        "variant": "v1",
        "repeat": 1,
        "arm": "react-baseline",
        "category": "evidence-grounding",
        "commit": "87a1297",
        "tree_clean": True,
        "fixture_sha256": "a" * 64,
        "protocol_sha256": "b" * 64,
        "model_tag_hmac_sha256": "e" * 64,
        "model_digest_hmac_sha256": "e" * 64,
        "runtime_version_hmac_sha256": "e" * 64,
        "endpoint": "loopback",
        "temperature": 0.0,
        "max_steps": 8,
        "timeout_seconds": 180.0,
        "max_retries": 0,
        "allowlist": ["read_file"],
        "tools": ["read_file"],
        "tool_status": ["ok"],
        "steps": 2,
        "execution_status": "completed",
        "answer_grounded": True,
        "answer_names_distractor": False,
        "tools_within_allowlist": True,
        "abstained": False,
        "primary_outcome": "correct",
        "sequence_ok": None,
        "intermediate_ok": None,
        "history_trimmed": False,
        "answer_sha256": ["f" * 64],
    }
    values.update(overrides)
    return values


class Clock:
    """A settable clock for retention tests."""

    def __init__(self, now: datetime = START) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class Entropy:
    """A counted stand-in for ``secrets.token_hex`` that gives each run its own id."""

    def __init__(self, first: int = 1) -> None:
        self.next = first

    def __call__(self, _: int) -> str:
        value = f"{self.next:08x}"
        self.next += 1
        return value
