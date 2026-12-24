"""Operator script: list the run folders and delete the ones past their retention date.

Not a tool the agent can call and not part of a run. Run it by hand::

    python scripts/eval_retention.py --root <records folder> list
    python scripts/eval_retention.py --root <records folder> delete --expired
    python scripts/eval_retention.py --root <records folder> delete --expired --apply
    python scripts/eval_retention.py --root <records folder> delete --run <run id> --apply

``--root`` has no default and is checked by ``eval_records.check_records_root``. A delete is a
dry run unless ``--apply`` is given, and is refused while ``omniagent-eval.lock`` exists. It
removes only the three files a run holds and then the folder with a plain ``rmdir``: never a
recursive delete, so a link, a junction or an unknown entry stops it and is reported. Each
deletion is checked with ``lstat`` and appended to ``deletions.jsonl``, which holds ids,
times and hashes and no trial data.

A run the script will not delete stays on disk and blocks every new run until the owner removes
it. That is a folder ``list`` shows as ``state=unreadable`` (no readable manifest, so it is dated
by its name), and the refusal says "the owner decides". Remove it by hand, in this order: run
``list`` and look inside the folder first; delete the files it holds, ``manifest.json``,
``trials.jsonl`` and ``outcome.json``, one by one; then delete the empty folder. Do not delete a
folder together with what is in it, and do not use a one-line shell command for it. A folder that
holds anything else, or that is a link or a junction, is not a run: leave it and look at it.
A run shown as ``state=future`` is dated after the clock; check the clock before anything else,
and delete it only with ``--run <run id> --apply`` if it really is wrong.

This is ordinary deletion, not secure erase. Backups, shadow copies, an antivirus quarantine
and copies somebody made are not reached. The script does not rely on the folder surviving: a
missing folder is reported and is not an error.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import stat
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from eval_records import (
    LEDGER_NAME,
    MANIFEST_NAME,
    OUTCOME_NAME,
    PROJECT,
    RUN_FILES,
    RUN_ID,
    TRIALS_NAME,
    RecordWriteError,
    RunEntry,
    check_records_root,
    common_git_directory,
    scan_runs,
)

LOCK_NAME = "omniagent-eval.lock"
#: Deleted in this order, so a run interrupted half way still has its manifest.
_DELETE_ORDER = (OUTCOME_NAME, TRIALS_NAME, MANIFEST_NAME)
_SECONDS_PER_DAY = 86_400


class RefusedError(Exception):
    """Something stops a deletion. The message is fixed text, never a path or a value."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _is_link(metadata: os.stat_result) -> bool:
    reparse = getattr(metadata, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
    )
    return bool(reparse) or stat.S_ISLNK(metadata.st_mode)


def _inspect(entry: RunEntry) -> tuple[tuple[str, ...], str]:
    """The files that would be deleted and the hash of the manifest, or a ``RefusedError``.

    Everything is looked at again with ``lstat`` here, right before it is used.
    """
    try:
        folder = entry.path.lstat()
    except OSError:
        raise RefusedError("the run folder could not be inspected") from None
    if _is_link(folder) or not stat.S_ISDIR(folder.st_mode):
        raise RefusedError("the run folder is a link, a junction or not a folder")
    if not entry.readable:
        raise RefusedError(
            "the manifest is unreadable or names another run; the owner decides. After `list`, "
            "delete its record files one by one by hand, then the empty folder"
        )
    try:
        names = sorted(child.name for child in os.scandir(entry.path))
    except OSError:
        raise RefusedError("the run folder could not be listed") from None
    for name in names:
        if name not in RUN_FILES:
            raise RefusedError("the run folder holds an entry that is not one of the three files")
        try:
            metadata = (entry.path / name).lstat()
        except OSError:
            raise RefusedError("a record file could not be inspected") from None
        if _is_link(metadata) or not stat.S_ISREG(metadata.st_mode):
            raise RefusedError("a record file is a link or not a regular file")
        if metadata.st_nlink != 1:
            raise RefusedError("a record file has more than one hard link")
    if MANIFEST_NAME not in names:
        raise RefusedError("the manifest is missing")
    manifest = hashlib.sha256((entry.path / MANIFEST_NAME).read_bytes()).hexdigest()
    return tuple(names), manifest


def _is_absent(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _check_ledger(root: Path) -> Path:
    """The ledger path, refused if it exists as anything but a plain file."""
    ledger = root / LEDGER_NAME
    try:
        metadata = ledger.lstat()
    except FileNotFoundError:
        return ledger
    except OSError:
        raise RefusedError("the deletion ledger could not be inspected") from None
    if _is_link(metadata) or not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise RefusedError("the deletion ledger is a link or not a plain file")
    return ledger


def _append_ledger(ledger: Path, line: dict[str, object]) -> None:
    flags = (
        os.O_WRONLY
        | os.O_APPEND
        | os.O_CREAT
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    data = (json.dumps(line, ensure_ascii=True, allow_nan=False) + "\n").encode("ascii")
    descriptor = os.open(ledger, flags, 0o600)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(descriptor, view) :]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _delete_run(entry: RunEntry, *, root: Path, reason: str, now: datetime) -> tuple[bool, str]:
    """Delete one run, verify it with ``lstat`` and log it. Returns ``(verified, message)``."""
    try:
        files, manifest_hash = _inspect(entry)
        ledger = _check_ledger(root)
    except RefusedError as refusal:
        return False, f"refused {entry.run_id}: {refusal}"
    for name in _DELETE_ORDER:
        if name in files:
            try:
                (entry.path / name).unlink()
            except OSError:
                break
    else:
        with contextlib.suppress(OSError):
            entry.path.rmdir()
    gone = [name for name in files if _is_absent(entry.path / name)]
    verified = len(gone) == len(files) and _is_absent(entry.path)
    line: dict[str, object] = {
        "run_id": entry.run_id,
        "deleted_at": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reason": reason,
        "files_removed": gone,
        "manifest_sha256": manifest_hash,
        "verified_absent": verified,
    }
    try:
        _append_ledger(ledger, line)
    except OSError:
        return (
            False,
            f"FAILED {entry.run_id}: removed={len(gone)} but the ledger could not be written",
        )
    if not verified:
        return False, f"FAILED {entry.run_id}: still present after delete, recorded as failed"
    return True, f"deleted {entry.run_id}: {len(gone)} files and the folder, verified absent"


def _list(root: Path, now: datetime) -> int:
    entries = scan_runs(root, now)
    for entry in entries:
        age_days = max(0, int((now - entry.started).total_seconds() // _SECONDS_PER_DAY))
        # A future-dated run is named for what makes it blocked, ahead of "unreadable": it is
        # not expired, so the owner has to see why it still stops a new run.
        if not entry.real_folder:
            state = "unsafe"
        elif entry.future:
            state = "future"
        else:
            state = "ok" if entry.readable else "unreadable"
        complete = "unknown" if entry.complete is None else ("yes" if entry.complete else "no")
        print(
            f"{entry.run_id} age_days={age_days} expired={'yes' if entry.expired else 'no'} "
            f"complete={complete} state={state}"
        )
    expired = sum(entry.expired for entry in entries)
    print(f"runs={len(entries)} expired={expired}")
    return 0


def _targets(root: Path, args: argparse.Namespace, now: datetime) -> tuple[list[RunEntry], str]:
    entries = scan_runs(root, now)
    if args.run is not None:
        if RUN_ID.fullmatch(args.run) is None:
            raise RefusedError("the run id is not a run id")
        return [entry for entry in entries if entry.run_id == args.run], "owner_request"
    return [entry for entry in entries if entry.expired], "expired"


def _delete(root: Path, args: argparse.Namespace, now: datetime, lock_directory: Path) -> int:
    if (lock_directory / LOCK_NAME).exists():
        print(f"refused: {LOCK_NAME} exists, so a model run may be in progress")
        return 1
    try:
        targets, reason = _targets(root, args, now)
    except RefusedError as refusal:
        print(f"refused: {refusal}")
        return 1
    if args.run is not None and not targets:
        print("refused: no such run in the records folder")
        return 1
    if not targets:
        print("nothing is past its retention date")
        return 0
    failed = 0
    for entry in targets:
        if args.apply:
            verified, message = _delete_run(entry, root=root, reason=reason, now=now)
        else:
            try:
                files, _ = _inspect(entry)
                verified, message = True, f"would delete {entry.run_id}: {len(files)} files"
            except RefusedError as refusal:
                verified, message = False, f"would refuse {entry.run_id}: {refusal}"
        print(message)
        failed += not verified
    if not args.apply:
        print("dry run: nothing was changed. Add --apply to delete.")
    return 1 if failed else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", maxsplit=1)[0])
    parser.add_argument("--root", required=True, help="the records folder; there is no default")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="show every run; deletes nothing")
    delete = commands.add_parser("delete", help="delete one run or every expired run")
    which = delete.add_mutually_exclusive_group(required=True)
    which.add_argument("--run", help="one run id, deleted at the owner's request")
    which.add_argument("--expired", action="store_true", help="every run past its retention date")
    delete.add_argument("--apply", action="store_true", help="really delete; without it, a dry run")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    repository: Path = PROJECT,
    clock: Callable[[], datetime] = _utc_now,
) -> int:
    args = _parser().parse_args(argv)
    try:
        root = check_records_root(Path(args.root), repository=repository)
        lock_directory = common_git_directory(repository)
    except RecordWriteError as refusal:
        print(f"refused: {refusal}")
        return 1
    if not root.is_dir():
        print("no records folder: nothing to list or delete")
        return 0
    now = clock()
    if args.command == "list":
        return _list(root, now)
    return _delete(root, args, now, lock_directory)


if __name__ == "__main__":
    sys.exit(main())
