"""Refuse a fast-forward that would overwrite a file git does not track.

``git merge --ff-only`` (and merge, pull, checkout of a later commit, reset) silently replaces an
ignored untracked file when the incoming commit tracks the same path; for an untracked file that is
not ignored git stops on its own. A private rule file kept out of the index with
``.git/info/exclude`` is exactly such a file, so look before you move.

    python scripts/ff_guard.py <target-ref> [--root PATH]

Exit 0: no path tracked in ``<target-ref>`` exists in the work tree without being tracked in HEAD.
Exit 1: one line per such path (cut at MAX_LINES) saying whether it is ignored or untracked.
Exit 2: a usage or git error, never a silent pass. Nothing here reads, prints or hashes file
contents; names are cut and shown without control characters. It is not wired into any hook.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

GIT = shutil.which("git")
MAX_LINES = 50
MAX_NAME = 200


class GuardError(Exception):
    """A fixed-text failure: no ref, path or git output travels in it."""


def run(root: Path, *args: str, stdin: bytes = b"", ok: tuple[int, ...] = (0,)) -> bytes:
    """Run git in ``root`` without any ``GIT_*`` variable (a git hook exports ``GIT_DIR``)."""
    if GIT is None:
        raise GuardError("git was not found on PATH")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        done = subprocess.run(  # noqa: S603 - controlled argv; shell=False
            [GIT, "-C", str(root), *args],
            input=stdin,
            capture_output=True,
            env=env,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GuardError("git could not be run") from error
    if done.returncode not in ok:
        raise GuardError(f"git {args[0]} failed")
    return done.stdout


def commit(top: Path, name: str) -> str:
    """The commit ``name`` resolves to, or a GuardError that does not echo ``name``."""
    try:
        return run(top, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}").decode().strip()
    except GuardError:
        raise GuardError("the target ref or HEAD does not name a commit") from None


def paths(top: Path, sha: str) -> set[bytes]:
    listing = run(top, "ls-tree", "-r", "-z", "--name-only", "--full-tree", sha)
    return set(listing.split(b"\0")) - {b""}


def present(path: Path) -> bool:
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as error:
        raise GuardError("a path could not be inspected") from error
    return True


def collisions(root: Path, target: str) -> list[tuple[bytes, str]]:
    """Paths tracked in ``target``, present in the work tree and not tracked in HEAD, with why."""
    if not target or target.startswith("-"):
        raise GuardError("the target must be a branch, tag or commit name")
    top = Path(os.fsdecode(run(root, "rev-parse", "--show-toplevel").removesuffix(b"\n")))
    new = sorted(paths(top, commit(top, target)) - paths(top, commit(top, "HEAD")))
    found = [name for name in new if present(top / os.fsdecode(name))]
    if not found:
        return []
    listing = b"\0".join(found) + b"\0"
    check = ("check-ignore", "--stdin", "-z", "--no-index")
    ignored = set(run(top, *check, stdin=listing, ok=(0, 1)).split(b"\0"))
    return [(name, "ignored" if name in ignored else "untracked") for name in found]


def show(text: str) -> str:
    """ASCII only, control characters as ``?``, cut at MAX_NAME: safe to print."""

    def char(item: str) -> str:
        if item.isascii():
            return item if item.isprintable() else "?"
        return item.encode("ascii", "backslashreplace").decode() if item.isprintable() else "?"

    text = "".join(map(char, text))
    return text if len(text) <= MAX_NAME else text[:MAX_NAME] + "..."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Exit 1 if fast-forwarding to TARGET would overwrite a file git does not track."
    )
    parser.add_argument("target", help="Branch, tag or commit the fast-forward moves to.")
    parser.add_argument("--root", type=Path, default=Path(), help="Work tree (default: here).")
    args = parser.parse_args(argv)
    try:
        found = collisions(args.root, args.target)
    except GuardError as error:
        print(f"ff_guard: {error}", file=sys.stderr)
        return 2
    for name, reason in found[:MAX_LINES]:
        print(f"{show(os.fsdecode(name))}: {reason}, and {show(args.target)} tracks it")
    if len(found) > MAX_LINES:
        print(f"... and {len(found) - MAX_LINES} more")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
