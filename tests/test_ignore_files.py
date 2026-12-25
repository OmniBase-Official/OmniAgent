"""The search-ignore files must never hide a tracked file (AGENTS.md section 11).

Root ``.ignore`` is read by ripgrep, Claude Code's Grep tool and Codex's file search; root
``.cursorignore`` is read by Cursor. Both exist to cut clutter (tool state, virtualenvs, data)
out of agents' searches. A pattern that also matches a TRACKED file makes that file invisible
to every one of those searches, even though git still tracks it: an agent then cannot find
code, tests or the rule files themselves. ripgrep honours ignore rules for tracked files too,
so this is not hypothetical (a clone-local exclude line once hid the tracked AGENTS.md).

The check asks git itself, with gitignore semantics: ``git ls-files --cached --ignored
--exclude-from=<file>`` lists the tracked paths a file's patterns match. It must list none.
The function takes a repository root, so it is proved red on throwaway repositories.
Only paths are reported, never file contents.

Static: read-only git (the real repository is only listed), no model, no socket.
``GIT_*`` is scrubbed (a git hook exports ``GIT_DIR``) and the global config is replaced.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parent.parent
GIT = shutil.which("git")
IGNORE_FILES = (".ignore", ".cursorignore")


def run_git(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    assert GIT is not None, "git is required for this test and was not found on PATH"
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return subprocess.run(  # noqa: S603 - controlled argv; shell=False
        [GIT, "-C", str(root), *args],
        capture_output=True,
        env=env,
        check=False,
        timeout=60,
    )


def tracked_paths_hidden_by(root: Path, ignore_file: str) -> list[str]:
    """Tracked paths under ``root`` that the patterns in ``root/ignore_file`` match."""
    done = run_git(
        root, "ls-files", "-z", "--cached", "--ignored", f"--exclude-from={root / ignore_file}"
    )
    assert done.returncode == 0, f"git ls-files failed for {ignore_file}"
    return sorted(name for name in done.stdout.decode("utf-8", "replace").split("\0") if name)


def patterns(path: Path) -> list[str]:
    """Non-empty, non-comment lines, without trailing whitespace or a CR."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return [line.rstrip() for line in lines if line.strip() and not line.lstrip().startswith("#")]


def make_repo(tmp_path: Path, tracked: dict[str, str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert run_git(repo, "init", "-q").returncode == 0
    for name, text in tracked.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    assert run_git(repo, "add", "--", *tracked).returncode == 0
    return repo


@pytest.mark.parametrize("ignore_file", IGNORE_FILES)
def test_the_real_ignore_file_exists_and_is_tracked(ignore_file: str) -> None:
    assert (PROJECT / ignore_file).is_file(), f"{ignore_file} is missing at the repository root"
    done = run_git(PROJECT, "ls-files", "--error-unmatch", "--", ignore_file)
    assert done.returncode == 0, f"{ignore_file} must be tracked so every clone has it"


@pytest.mark.parametrize("ignore_file", IGNORE_FILES)
def test_the_real_ignore_file_hides_no_tracked_file(ignore_file: str) -> None:
    hidden = tracked_paths_hidden_by(PROJECT, ignore_file)
    assert hidden == [], (
        f"{ignore_file} hides tracked files from agents' searches; "
        f"narrow the pattern: {hidden[:10]}"
    )


def test_every_ignore_entry_is_also_in_cursorignore() -> None:
    """The two files carry the same clutter list; .cursorignore adds the .gitignore paths."""
    missing = sorted(set(patterns(PROJECT / ".ignore")) - set(patterns(PROJECT / ".cursorignore")))
    assert missing == [], f".cursorignore is out of step with .ignore; add: {missing}"


def test_the_ignore_file_lists_entries() -> None:
    """An emptied .ignore would pass the hidden-file check trivially; it must keep its list."""
    assert patterns(PROJECT / ".ignore"), ".ignore has no patterns"
    assert patterns(PROJECT / ".cursorignore"), ".cursorignore has no patterns"


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("*.py", ["agent.py", "tests/test_a.py"]),
        ("AGENTS.md", ["AGENTS.md"]),
        ("/tests/", ["tests/test_a.py"]),
        ("CLAUDE.md\n!CLAUDE.md", []),
        ("/.codex/", []),
    ],
)
def test_the_check_finds_a_tracked_file_a_pattern_hides(
    tmp_path: Path, pattern: str, expected: list[str]
) -> None:
    """Proves the check can go red: a broad pattern over tracked files is reported."""
    repo = make_repo(
        tmp_path,
        {
            "agent.py": "x = 1\n",
            "tests/test_a.py": "y = 2\n",
            "AGENTS.md": "# r\n",
            "CLAUDE.md": "# c\n",
        },
    )
    (repo / ".ignore").write_text(f"# clutter\n{pattern}\n", encoding="utf-8")

    assert tracked_paths_hidden_by(repo, ".ignore") == expected


def test_the_check_reads_crlf_ignore_files(tmp_path: Path) -> None:
    """A Windows checkout writes CRLF; the patterns must still match."""
    repo = make_repo(tmp_path, {"agent.py": "x = 1\n"})
    (repo / ".ignore").write_bytes(b"# clutter\r\n*.py\r\n")

    assert tracked_paths_hidden_by(repo, ".ignore") == ["agent.py"]
