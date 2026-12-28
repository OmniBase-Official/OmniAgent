"""Where an evaluation run keeps its records, for how long, and how they are read back.

A cohort run used to return its trial records in memory and write nothing, so a
Ctrl-C lost the finished trials and a trial that ended with a model change left no
trace of what it had done. This module is the writer and the reader of the
record folder::

    <main checkout>/.scratch/eval-runs/
      <run_id>/                 one folder per cohort run
        manifest.json           written once, before the first model request
        trials.jsonl            append only, flushed and fsynced after each line
        outcome.json            written once, when the run ends
      deletions.jsonl           the deletion ledger, appended by scripts/eval_retention.py

The folder is passed in explicitly on every run; there is no default. Records are
kept 90 days from the start of the run (``retain_until``) and removed by the
operator script, never by this module.

Nothing here is a prompt, a reply, an answer, a file's contents, a tool argument, a
raw error, an endpoint or a path. A record holds closed-schema metadata and the
SHA-256 of each answer. A short answer can be guessed from its hash, so a records
folder is treated like sealed material: no file from it goes into a chat, a brief,
a commit or a report, and reports carry counts only.

Every refusal is a fixed message that repeats nothing the caller passed in.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol

PROJECT = Path(__file__).resolve().parent.parent

#: The version every new run is written with. Version 1 is runs 1 and 2 (2026-12-25) and
#: version 2 is run 3 (2026-12-27); both are read only.
SCHEMA_VERSION = 3
#: The versions a reader accepts. Each run is read against its own manifest's version.
SUPPORTED_SCHEMA_VERSIONS = frozenset({1, 2, 3})
#: How long a run is kept, counted from the second it started.
RETENTION_DAYS = 90

MANIFEST_NAME = "manifest.json"
TRIALS_NAME = "trials.jsonl"
OUTCOME_NAME = "outcome.json"
LEDGER_NAME = "deletions.jsonl"
#: The only three files a run folder may hold.
RUN_FILES = (MANIFEST_NAME, TRIALS_NAME, OUTCOME_NAME)

#: UTC start time and eight random hex characters. No caller text goes into a path.
RUN_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\Z")
#: ``<main checkout>/`` followed by these two names is the only root a run may use.
ROOT_PARTS = (".scratch", "eval-runs")

ObserverKind = Literal["real", "fake"]
_OBSERVER_KINDS = ("real", "fake")

#: What a trial ended as, in schema version 1. Frozen for runs 1 and 2: ``tool_error`` there
#: means any ``Error:`` observation.
EXECUTION_STATUSES = frozenset(
    {"completed", "policy_violation", "step_exhausted", "tool_error", "agent_error"}
)
#: What a trial ended as, in schema version 2; kept equal to the harness's own set by a test.
#: ``tool_fault`` is a tool call that ended in a fault; a refusal of the model's input is not one.
EXECUTION_STATUSES_V2 = frozenset(
    {"completed", "policy_violation", "step_exhausted", "tool_fault", "agent_error"}
)
#: Why a trial that ran is not accepted. Fixed words, never a caught message.
WITHHELD_REASONS = frozenset(
    {"model_drift", "runtime_drift", "model_unobservable", "fixture_drift", "invalid_trial_record"}
)
#: Why a run stopped early, in schema version 1. ``None`` in ``outcome.json`` means it ran to
#: the end.
STOP_REASONS = frozenset(
    {
        "revision_drift",
        "tree_dirty",
        "model_drift",
        "runtime_drift",
        "model_unobservable",
        "oracle_mismatch",
        "tool_error",
        "agent_error",
        "fixture_drift",
        "invalid_trial_record",
        "record_write_failed",
        "interrupted",
        "unexpected_error",
    }
)

#: Why a run stopped early, in schema version 2: ``tool_fault`` in place of ``tool_error``.
STOP_REASONS_V2 = (STOP_REASONS - {"tool_error"}) | {"tool_fault"}

#: Exactly the keys of an accepted trial in schema version 1: the harness's record and its answer
#: hashes.
EVALUATION_TRIAL_KEYS = frozenset(
    {
        "record_type",
        "cohort_id_hmac_sha256",
        "trial_id",
        "task_id",
        "variant",
        "repeat",
        "arm",
        "category",
        "commit",
        "tree_clean",
        "fixture_sha256",
        "protocol_sha256",
        "model_tag_hmac_sha256",
        "model_digest_hmac_sha256",
        "runtime_version_hmac_sha256",
        "endpoint",
        "temperature",
        "max_steps",
        "timeout_seconds",
        "max_retries",
        "allowlist",
        "tools",
        "tool_status",
        "steps",
        "execution_status",
        "answer_grounded",
        "answer_names_distractor",
        "tools_within_allowlist",
        "abstained",
        "primary_outcome",
        "sequence_ok",
        "intermediate_ok",
        "history_trimmed",
        "answer_sha256",
    }
)

#: Schema version 2 adds one key: how each tool call ended, one word per call.
EVALUATION_TRIAL_KEYS_V2 = EVALUATION_TRIAL_KEYS | {"tool_ending"}

#: Schema version 3 adds one key: how each ``read_file`` argument relates to the paths its turn
#: names, one word per call (contract amendment of 2026-12-28, PM ruling 272).
EVALUATION_TRIAL_KEYS_V3 = EVALUATION_TRIAL_KEYS_V2 | {"read_file_arg_shape"}

#: The closed words of ``tool_ending`` (schema version 2). The code path that ends a call picks
#: the word; it is never derived from the observation text, except that an ``Error:`` with no
#: word set is ``fault`` (fail closed). An unregistered name has one of rule B's three words
#: (owner rulings 264 and 266), never the dispatcher's ``policy_unknown_tool``.
TOOL_ENDINGS = frozenset(
    {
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
    }
)

#: The closed words of ``read_file_arg_shape`` (schema version 3). The harness computes one per
#: call, lexically from the argument and the paths the turn names, never from the file system;
#: the word is the whole record of the argument. ``not_read_file`` is exactly the calls whose
#: tool is not ``read_file``. The amendment's rules 2 and 14 share ``other``, so 13 words.
READ_FILE_ARG_SHAPES = frozenset(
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


@dataclass(frozen=True)
class _SchemaTable:
    """What one schema version allows: statuses, stop reasons and the accepted-trial keys."""

    execution_statuses: frozenset[str]
    stop_reasons: frozenset[str]
    trial_keys: frozenset[str]


_SCHEMA_TABLES: dict[int, _SchemaTable] = {
    1: _SchemaTable(EXECUTION_STATUSES, STOP_REASONS, EVALUATION_TRIAL_KEYS),
    2: _SchemaTable(EXECUTION_STATUSES_V2, STOP_REASONS_V2, EVALUATION_TRIAL_KEYS_V2),
    3: _SchemaTable(EXECUTION_STATUSES_V2, STOP_REASONS_V2, EVALUATION_TRIAL_KEYS_V3),
}

_MANIFEST_KEYS = frozenset(
    {
        "schema_version",
        "run_id",
        "started_at",
        "retain_until",
        "retention_days",
        "arm",
        "task_ids",
        "repeats",
        "planned_trials",
        "planned_unanswerable_trials",
        "commit",
        "tree_clean",
        "fixture_sha256",
        "protocol_sha256",
        "model_tag",
        "model_digest",
        "runtime_version",
        "endpoint",
        "temperature",
        "seed",
        "max_steps",
        "timeout_seconds",
        "max_retries",
        "observer_kind",
    }
)
_OUTCOME_KEYS = frozenset(
    {
        "schema_version",
        "run_id",
        "ended_at",
        "stopped_on",
        "complete",
        "started",
        "completed",
        "failed",
        "records_written",
        "withheld",
        "trials_sha256",
    }
)

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_MODEL_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_COMMIT = re.compile(r"[0-9a-f]{7,40}\Z")
_MODEL_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
_RUNTIME_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .:+/_-]{0,63}\Z")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")
_TEXT = re.compile(r"[ -~]{0,200}\Z")
_DRIVE_PATH = re.compile(r"[A-Za-z]:[/\\]")

_STAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_RUN_ID_FORMAT = "%Y%m%dT%H%M%SZ"
_RUN_ID_STAMP_LENGTH = 16
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

#: How far after ``now`` a run's start may be before the run counts as future-dated. Stamps
#: have one-second resolution and a clock steps back by seconds (a time sync, a second
#: process), so a run started this second, or a few seconds ago by a clock that has since
#: stepped, is not future. A date that is wrong (a hand edit, a clock set ahead) is days or
#: years away, never minutes. Five minutes sits far above the first and far below the second.
FUTURE_TOLERANCE = timedelta(minutes=5)

_MAX_REPEATS = 3
_MAX_STEPS = 64
_MAX_TIMEOUT_SECONDS = 3600.0
_MAX_TASKS = 64
_MAX_ANSWER_HASHES = 4
_MAX_LIST = 300
_MAX_FILE_BYTES = 16 * 1024 * 1024
_GIT_TIMEOUT_SECONDS = 30


class RecordWriteError(Exception):
    """Records could not be written. The message is fixed text, never a caller's value."""


class RootRefusedError(RecordWriteError):
    """The folder is not the one place records may live."""


class ExpiredRunsError(RecordWriteError):
    """A run past its retention date is still on disk, so no new run may start."""


class RecordSchemaError(RecordWriteError):
    """A line or a file does not match its closed schema."""


class RecordReadError(Exception):
    """A run folder could not be read back. The message is fixed text."""


# --------------------------------------------------------------------------- #
# plain values
# --------------------------------------------------------------------------- #


def is_plain_value(value: str) -> bool:
    """Whether a model tag or runtime version is a name and not an address or a path.

    The harness's own patterns let ``http://127.0.0.1:11434/v1`` and
    ``C:/Users/someone/model`` through as a model tag. Both are refused here: a URL
    (``://``), a backslash anywhere, and a leading drive letter.
    """
    return "://" not in value and "\\" not in value and _DRIVE_PATH.match(value) is None


# --------------------------------------------------------------------------- #
# the folder: one place, checked by Git and by lstat
# --------------------------------------------------------------------------- #


def _git(repository: Path, *arguments: str) -> subprocess.CompletedProcess[str] | None:
    git = shutil.which("git")
    if git is None:
        return None
    # A git hook exports GIT_DIR and friends; nothing from the caller's environment decides.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    # ``git replace`` makes a name stand for another object; what is tracked is what is stored.
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        return subprocess.run(  # noqa: S603 - fixed argv, no shell, no caller text
            [git, "-C", str(repository), *arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def common_git_directory(repository: Path = PROJECT) -> Path:
    """The ``.git`` folder shared by the main checkout and every worktree of it."""
    done = _git(repository, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if done is None or done.returncode != 0 or not done.stdout.strip():
        raise RootRefusedError("the repository could not be identified")
    common = Path(done.stdout.strip())
    if not common.is_absolute() or common.name != ".git":
        raise RootRefusedError("the repository has no main checkout with its own .git folder")
    return common


def main_checkout(repository: Path = PROJECT) -> Path:
    """The main checkout of the repository ``repository`` belongs to, a worktree or not."""
    return common_git_directory(repository).parent


def expected_root(repository: Path = PROJECT) -> Path:
    """The one folder a run may write to: ``<main checkout>/.scratch/eval-runs``."""
    return main_checkout(repository).joinpath(*ROOT_PARTS)


def _is_link(metadata: os.stat_result) -> bool:
    reparse = getattr(metadata, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
    )
    return bool(reparse) or stat.S_ISLNK(metadata.st_mode)


def refuse_links(path: Path) -> None:
    """Refuse a path when any component that exists is a link, junction or reparse point.

    Every component is looked at with ``lstat``, from the drive down, so a link at
    any level is found whether it points inside the repository or out of it. A
    component that does not exist yet ends the walk: whatever is created below it
    is created by the caller.
    """
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            return
        except OSError:
            raise RootRefusedError("the records folder could not be inspected") from None
        if _is_link(metadata) or not stat.S_ISDIR(metadata.st_mode):
            raise RootRefusedError("a component of the records folder is a link or not a folder")


#: A run-id-shaped folder that does not exist: only its name is put to Git.
_PROBE_RUN = "20000101T000000Z-00000000"
#: The records folder itself, as a directory. Git cannot re-include anything below an excluded
#: folder, so a rule that ignores the folder covers every run folder, whatever its name. A rule
#: set that names only the probe folder's fixed name above would pass the file checks below and
#: leave a real run stageable.
_FOLDER = f"{ROOT_PARTS[0]}/{ROOT_PARTS[1]}/"
#: The folder, then the files a run writes and the ledger the script appends to: every one must
#: be ignored. The files are asked about as well because the folder path alone can match a rule
#: that only covers its children (``/.scratch/eval-runs/*``), which a re-include then undoes.
_RECORD_PATHS = (
    _FOLDER,
    *(f".scratch/eval-runs/{_PROBE_RUN}/{name}" for name in RUN_FILES),
    f".scratch/eval-runs/{LEDGER_NAME}",
)


def _not_ignored() -> RootRefusedError:
    return RootRefusedError("the records folder is not ignored by the repository's .gitignore")


def _not_committed() -> RootRefusedError:
    return RootRefusedError("the repository's .gitignore is not committed as it stands")


_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _object_id(repository: Path, *arguments: str) -> str | None:
    """The object id a Git command prints, or ``None`` if it failed or printed anything else."""
    done = _git(repository, *arguments)
    if done is None or done.returncode != 0:
        return None
    text = done.stdout.strip()
    return text if _OBJECT_ID.fullmatch(text) else None


def _blob_id(content: bytes, *, like: str) -> str:
    """The id Git gives a file with these bytes, in the object format ``like`` is written in.

    Git hashes ``blob <size>\\0`` followed by the bytes: SHA-1, or SHA-256 for a repository made
    with ``--object-format=sha256`` (its ids are 64 characters long). It is computed here rather
    than by ``git hash-object`` so that nothing is piped to a process or written to a temporary
    file; a test holds this to what ``git hash-object`` says, for both formats.
    """
    algorithm = "sha256" if len(like) == 64 else "sha1"  # noqa: PLR2004 - SHA-256 id length
    header = b"blob %d\0" % len(content)
    return hashlib.new(algorithm, header + content, usedforsecurity=False).hexdigest()


def _refuse_uncommitted_gitignore(repository: Path) -> None:
    """Refuse unless ``.gitignore`` is the same file in ``HEAD``, the index and the working copy.

    The rules are read from the working copy, but "tracked" only says the index lists the
    file. A rule that exists only in the working copy, or only in the index, protects nothing
    once that copy is reset or the commit is made without it. So the committed file must be the
    file the rules came from. This also refuses any unrelated uncommitted edit of ``.gitignore``
    until it is committed or reverted, and a repository with no commit: a deliberate cost, since
    a run is rare and the message says what to do.

    The comparison is by object id, not by ``git diff``. A diff can be made to print nothing by
    repository settings (``diff.external``, a ``textconv`` named in ``.gitattributes``) and does
    not look at the working copy for a file the index marks ``assume-unchanged`` or
    ``skip-worktree``; it also refreshes the index, which can run a hook. Here Git only names the
    ``HEAD`` and index blobs, and the working copy's bytes are hashed here, with no filter.
    ``core.worktree`` could make Git read another folder's ``.gitignore`` than the one hashed
    here, so the top level Git reports must be this repository. A line-ending difference alone
    (a checkout with Windows line endings) is not a difference: the file is hashed as it is, with
    LF and with CRLF line endings.
    """
    head = _object_id(repository, "rev-parse", "--verify", "--quiet", "HEAD:.gitignore")
    index = _object_id(repository, "rev-parse", "--verify", "--quiet", ":.gitignore")
    if head is None or head != index:
        raise _not_committed()
    top = _git(repository, "rev-parse", "--show-toplevel")
    path = repository / ".gitignore"
    try:
        if top is None or top.returncode != 0 or not Path(top.stdout.strip()).samefile(repository):
            raise _not_committed()
        data = path.read_bytes()
    except OSError:
        raise _not_committed() from None
    plain = data.replace(b"\r\n", b"\n")
    candidates = (data, plain, plain.replace(b"\n", b"\r\n"))
    if any(_blob_id(content, like=head) == head for content in candidates):
        return
    raise _not_committed()


def _refuse_untracked_ignore(root: Path) -> None:
    """Refuse a root unless the tracked ``.gitignore`` ignores the folder and its record files.

    Git is asked about the folder itself and about the real record names under a run-id-shaped
    folder, not about one stand-in file. A path counts only if the rule that matched it comes
    from the repository's own ``.gitignore`` and is not a ``!`` re-include, and that file must
    itself be tracked.
    """
    repository = root.parent.parent
    done = _git(repository, "check-ignore", "-v", "--no-index", "--", *_RECORD_PATHS)
    if done is None:
        raise _not_ignored()
    # "<source>:<line>:<pattern>\t<path>"; a path no rule matched is not listed at all.
    reported: dict[str, str] = {}
    for line in done.stdout.splitlines():
        rule, _, path = line.partition("\t")
        reported[path] = rule
    for path in _RECORD_PATHS:
        source, _, rest = reported.get(path, "").partition(":")
        pattern = rest.partition(":")[2]
        if source != ".gitignore" or pattern.startswith("!"):
            raise _not_ignored()
    tracked = _git(repository, "ls-files", "--error-unmatch", "--", ".gitignore")
    if tracked is None or tracked.returncode != 0:
        raise RootRefusedError("the repository's .gitignore is not tracked")
    _refuse_uncommitted_gitignore(repository)


def _tracks_a_path() -> RootRefusedError:
    return RootRefusedError("Git tracks a path under the records folder")


def _refuse_tracked_paths(root: Path) -> None:
    """Refuse a root when Git tracks any path under it, in the index or in ``HEAD``.

    ``check-ignore --no-index`` answers by the rules alone, so a record file that was added
    earlier with ``git add -f`` would not be noticed and the next edit would stage it. The
    question here is the plain one: does Git list anything under the folder. Git failing to
    answer is a refusal, and the message names no path.
    """
    repository = root.parent.parent
    folder = f"{ROOT_PARTS[0]}/{ROOT_PARTS[1]}"
    staged = _git(repository, "ls-files", "--", folder)
    if staged is None or staged.returncode != 0 or staged.stdout.strip():
        raise _tracks_a_path()
    # A repository with no commit has no HEAD to ask; any other failure is not an answer.
    head = _git(repository, "rev-parse", "--verify", "--quiet", "HEAD")
    if head is None or head.returncode not in (0, 1):
        raise _tracks_a_path()
    if head.returncode == 0:
        committed = _git(repository, "ls-tree", "-r", "--name-only", "HEAD", "--", folder)
        if committed is None or committed.returncode != 0 or committed.stdout.strip():
            raise _tracks_a_path()


def check_records_root(root: Path, *, repository: Path = PROJECT) -> Path:
    """Return the canonical records folder, or refuse ``root``.

    Allowed: exactly ``<main checkout>/.scratch/eval-runs`` of the repository
    ``repository`` belongs to (a worktree's own ``.scratch`` is not it), given as an
    absolute local path with no ``..``; no existing component a link, junction or
    reparse point; the folder ignored by the tracked ``.gitignore``, committed as it stands
    (the same in ``HEAD``, the index and the working copy), so a stray ``git add`` cannot
    stage it; and nothing under it tracked by Git, in the index or in ``HEAD``, so a file
    added earlier with ``git add -f`` is not waved through.

    Not stopped: see the report of slice 5. A swap made after this check, another
    local account reading the folder, ``git clean -x`` removing it, and a caller who
    names a different repository are all outside what a path check can see.
    """
    if not isinstance(root, Path) or not root.is_absolute():
        raise RootRefusedError("the records folder must be an absolute path")
    text = str(root)
    if text.startswith(("\\\\", "//")) or ".." in root.parts:
        raise RootRefusedError("the records folder must be a local path with no '..'")
    wanted = expected_root(repository)
    if os.path.normcase(os.path.normpath(root)) != os.path.normcase(os.path.normpath(wanted)):
        raise RootRefusedError("the records folder must be .scratch/eval-runs of the main checkout")
    refuse_links(wanted)
    _refuse_untracked_ignore(wanted)
    _refuse_tracked_paths(wanted)
    return wanted


# --------------------------------------------------------------------------- #
# closed schemas
# --------------------------------------------------------------------------- #


def _schema_error() -> RecordSchemaError:
    return RecordSchemaError("a record does not match its closed schema")


def _is_str(value: object, pattern: re.Pattern[str]) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _is_int(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _is_number(value: object, high: float) -> bool:
    return type(value) in (int, float) and isinstance(value, int | float) and 0 < value <= high


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(_STAMP_FORMAT)


def _parse_stamp(text: str) -> datetime:
    """A stamp as a time. One that looks right and is not a date (30 February) is a schema error."""
    try:
        return datetime.strptime(text, _STAMP_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        raise _schema_error() from None


def _table(version: object) -> _SchemaTable:
    """The table of a supported version. ``True`` equals 1 as a dict key, so the type is exact."""
    if type(version) is not int or version not in SUPPORTED_SCHEMA_VERSIONS:
        raise _schema_error()
    return _SCHEMA_TABLES[version]


def _version(version: int | None) -> int:
    """The version a check is made against: the caller's, or the one new runs are written with.

    Read at call time, not bound when the module loads, so the writer follows ``SCHEMA_VERSION``.
    """
    return SCHEMA_VERSION if version is None else version


def _exact_keys(value: object, keys: frozenset[str]) -> dict[str, object]:
    if type(value) is not dict or set(value) != keys:
        raise _schema_error()
    return value


def _check_hash_list(value: object, low: int, high: int) -> None:
    if (
        type(value) is not list
        or not low <= len(value) <= high
        or any(not _is_str(item, _SHA256) for item in value)
    ):
        raise _schema_error()


def check_manifest(value: object) -> dict[str, object]:
    """Return ``value`` if it is exactly a manifest, else raise ``RecordSchemaError``."""
    manifest = _exact_keys(value, _MANIFEST_KEYS)
    ids = manifest["task_ids"]
    planned = manifest["planned_trials"]
    unanswerable = manifest["planned_unanswerable_trials"]
    checks = (
        type(manifest["schema_version"]) is int
        and manifest["schema_version"] in SUPPORTED_SCHEMA_VERSIONS,
        _is_str(manifest["run_id"], RUN_ID),
        _is_str(manifest["started_at"], _STAMP),
        _is_str(manifest["retain_until"], _STAMP),
        manifest["retention_days"] == RETENTION_DAYS and type(manifest["retention_days"]) is int,
        _is_str(manifest["arm"], _NAME),
        type(ids) is list and 1 <= len(ids) <= _MAX_TASKS and all(_is_str(i, _NAME) for i in ids),
        _is_int(manifest["repeats"], 1, _MAX_REPEATS),
        _is_int(planned, 1, _MAX_TASKS * _MAX_REPEATS),
        _is_int(unanswerable, 0, _MAX_TASKS * _MAX_REPEATS),
        _is_str(manifest["commit"], _COMMIT),
        type(manifest["tree_clean"]) is bool or manifest["tree_clean"] == "unknown",
        _is_str(manifest["protocol_sha256"], _SHA256),
        _is_str(manifest["model_tag"], _MODEL_TAG) and is_plain_value(str(manifest["model_tag"])),
        _is_str(manifest["model_digest"], _MODEL_DIGEST),
        _is_str(manifest["runtime_version"], _RUNTIME_VERSION)
        and is_plain_value(str(manifest["runtime_version"])),
        manifest["endpoint"] == "loopback" and type(manifest["endpoint"]) is str,
        type(manifest["temperature"]) in (int, float) and manifest["temperature"] == 0,
        manifest["seed"] is None,
        _is_int(manifest["max_steps"], 1, _MAX_STEPS),
        _is_number(manifest["timeout_seconds"], _MAX_TIMEOUT_SECONDS),
        type(manifest["max_retries"]) is int and manifest["max_retries"] == 0,
        manifest["observer_kind"] in _OBSERVER_KINDS and type(manifest["observer_kind"]) is str,
    )
    if not all(checks):
        raise _schema_error()
    _check_hash_list(manifest["fixture_sha256"], 1, _MAX_TASKS)
    if type(unanswerable) is int and type(planned) is int and unanswerable > planned:
        raise _schema_error()
    if type(ids) is list and len(set(ids)) != len(ids):
        raise _schema_error()
    # The retention date is the start plus the retention days, whatever the file says.
    started = _parse_stamp(str(manifest["started_at"]))
    try:
        due = _stamp(started + timedelta(days=RETENTION_DAYS))
    except OverflowError:
        raise _schema_error() from None
    if manifest["retain_until"] != due:
        raise _schema_error()
    if not str(manifest["run_id"]).startswith(started.strftime(_RUN_ID_FORMAT)):
        raise _schema_error()
    return manifest


def _shallow_values(line: Mapping[str, object]) -> None:
    for value in line.values():
        items = value if type(value) is list else [value]
        if type(value) is list and len(value) > _MAX_LIST:
            raise _schema_error()
        for item in items:
            if item is None or type(item) in (bool, int, float):
                continue
            if type(item) is not str or _TEXT.fullmatch(item) is None:
                raise _schema_error()
            # Not a dict, not a nested list: free text has nowhere to hide.


def _check_tool_ending(line: Mapping[str, object]) -> None:
    """Schema version 2: one closed word per tool call, as many as ``tools`` has."""
    endings = line["tool_ending"]
    tools = line["tools"]
    if (
        type(endings) is not list
        or type(tools) is not list
        or len(endings) != len(tools)
        or any(type(word) is not str or word not in TOOL_ENDINGS for word in endings)
    ):
        raise _schema_error()


def _check_read_file_arg_shape(line: Mapping[str, object]) -> None:
    """Schema version 3: one closed word per call; ``not_read_file`` exactly off ``read_file``."""
    shapes = line["read_file_arg_shape"]
    tools = line["tools"]
    if (
        type(shapes) is not list
        or type(tools) is not list
        or len(shapes) != len(tools)
        or any(type(word) is not str or word not in READ_FILE_ARG_SHAPES for word in shapes)
        or any(
            (word == "not_read_file") != (tool != "read_file")
            for word, tool in zip(shapes, tools, strict=True)
        )
    ):
        raise _schema_error()


def check_evaluation_trial(value: object, *, version: int | None = None) -> dict[str, object]:
    """Return ``value`` if it is exactly an accepted trial of ``version``, else raise.

    ``version`` defaults to the one new runs are written with. A reader passes the version of
    the run's own manifest, so a run is never read against another version's table.
    """
    table = _table(_version(version))
    line = _exact_keys(value, table.trial_keys)
    _shallow_values(line)
    status = line["execution_status"]
    # A list or a dict has no place in a set lookup: it would raise TypeError, not refuse.
    if (
        line["record_type"] != "evaluation_trial"
        or type(status) is not str
        or status not in table.execution_statuses
    ):
        raise _schema_error()
    _check_hash_list(line["answer_sha256"], 1, _MAX_ANSWER_HASHES)
    if "tool_ending" in table.trial_keys:
        _check_tool_ending(line)
    if "read_file_arg_shape" in table.trial_keys:
        _check_read_file_arg_shape(line)
    return line


def _check_identity(line: Mapping[str, object]) -> None:
    if (
        not _is_str(line["task_id"], _NAME)
        or not _is_str(line["variant"], _NAME)
        or not _is_int(line["repeat"], 1, _MAX_REPEATS)
    ):
        raise _schema_error()


def check_trial_started(value: object, *, version: int | None = None) -> dict[str, object]:
    _table(_version(version))
    line = _exact_keys(value, frozenset({"record_type", "task_id", "variant", "repeat"}))
    if line["record_type"] != "trial_started":
        raise _schema_error()
    _check_identity(line)
    return line


def check_withheld_trial(value: object, *, version: int | None = None) -> dict[str, object]:
    table = _table(_version(version))
    line = _exact_keys(
        value,
        frozenset(
            {
                "record_type",
                "task_id",
                "variant",
                "repeat",
                "reason",
                "execution_status",
                "tools_within_allowlist",
            }
        ),
    )
    status = line["execution_status"]
    allowed = line["tools_within_allowlist"]
    if (
        line["record_type"] != "withheld_trial"
        or type(line["reason"]) is not str
        or line["reason"] not in WITHHELD_REASONS
        or not (status is None or (type(status) is str and status in table.execution_statuses))
        or not (allowed is None or type(allowed) is bool)
    ):
        raise _schema_error()
    _check_identity(line)
    return line


def check_outcome(value: object, *, version: int | None = None) -> dict[str, object]:
    """Return ``value`` if it is exactly an outcome of ``version``, else raise.

    The outcome's own ``schema_version`` must be ``version``: a reader passes the manifest's, so
    a run whose outcome names another version than its manifest is refused.
    """
    wanted = _version(version)
    table = _table(wanted)
    outcome = _exact_keys(value, _OUTCOME_KEYS)
    stopped = outcome["stopped_on"]
    counts = ("started", "completed", "failed", "records_written", "withheld")
    if (
        type(outcome["schema_version"]) is not int
        or outcome["schema_version"] != wanted
        or not _is_str(outcome["run_id"], RUN_ID)
        or not _is_str(outcome["ended_at"], _STAMP)
        or not (stopped is None or (type(stopped) is str and stopped in table.stop_reasons))
        or type(outcome["complete"]) is not bool
        or outcome["complete"] is not (stopped is None)
        or any(not _is_int(outcome[name], 0, 100_000) for name in counts)
        or not _is_str(outcome["trials_sha256"], _SHA256)
    ):
        raise _schema_error()
    return outcome


_LINE_CHECKS: dict[str, Callable[..., dict[str, object]]] = {
    "trial_started": check_trial_started,
    "evaluation_trial": check_evaluation_trial,
    "withheld_trial": check_withheld_trial,
}


def check_trial_line(value: object, *, version: int | None = None) -> dict[str, object]:
    """Route a ``trials.jsonl`` line to the schema of its ``record_type`` in ``version``."""
    kind = value.get("record_type") if type(value) is dict else None
    check = _LINE_CHECKS.get(kind) if type(kind) is str else None
    if check is None:
        raise _schema_error()
    return check(value, version=_version(version))


# --------------------------------------------------------------------------- #
# the plan a run is started with, and the recorder contract
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RunPlan:
    """The run-level facts frozen before the first request. Plain values only."""

    arm: str
    task_ids: tuple[str, ...]
    repeats: int
    planned_trials: int
    planned_unanswerable_trials: int
    commit: str
    tree_clean: bool | str
    fixture_sha256: tuple[str, ...]
    protocol_sha256: str
    model_tag: str
    model_digest: str
    runtime_version: str
    endpoint: str
    temperature: float
    max_steps: int
    timeout_seconds: float
    max_retries: int


class Recorder(Protocol):
    """What ``run_cohort`` needs from whatever keeps the records.

    Every method raises :class:`RecordWriteError` when it cannot write; the run then
    stops with ``record_write_failed`` and sends nothing further.
    """

    def begin(self, plan: RunPlan) -> None: ...

    def trial_started(self, *, task_id: str, variant: str, repeat: int) -> None: ...

    def accepted(self, record: Mapping[str, object]) -> None: ...

    def withheld(  # noqa: PLR0913 - one parameter per field of the line
        self,
        *,
        task_id: str,
        variant: str,
        repeat: int,
        reason: str,
        execution_status: str | None,
        tools_within_allowlist: bool | None,
    ) -> None: ...

    def finish(
        self, *, stopped_on: str | None, started: int, completed: int, failed: int
    ) -> None: ...


class DiscardingRecorder:
    """Writes nothing. For tests and dry runs; a caller has to choose it by name."""

    def begin(self, plan: RunPlan) -> None:
        del plan

    def trial_started(self, *, task_id: str, variant: str, repeat: int) -> None:
        del task_id, variant, repeat

    def accepted(self, record: Mapping[str, object]) -> None:
        del record

    def withheld(  # noqa: PLR0913 - one parameter per field of the line
        self,
        *,
        task_id: str,
        variant: str,
        repeat: int,
        reason: str,
        execution_status: str | None,
        tools_within_allowlist: bool | None,
    ) -> None:
        del task_id, variant, repeat, reason, execution_status, tools_within_allowlist

    def finish(
        self, *, stopped_on: str | None, started: int, completed: int, failed: int
    ) -> None:
        del stopped_on, started, completed, failed


# --------------------------------------------------------------------------- #
# writing
# --------------------------------------------------------------------------- #


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _create_exclusive(path: Path) -> int:
    """Create ``path`` for writing, failing if anything is already there."""
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    return os.open(path, flags, 0o600)


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(descriptor, view) :]
    os.fsync(descriptor)


def _write_new_file(path: Path, data: bytes) -> None:
    descriptor = _create_exclusive(path)
    try:
        _write_all(descriptor, data)
    finally:
        os.close(descriptor)


def _encode(value: Mapping[str, object], *, indent: bool = False) -> bytes:
    """ASCII JSON with no NaN, so no odd character or non-finite number reaches disk."""
    text = json.dumps(value, ensure_ascii=True, allow_nan=False, indent=2 if indent else None)
    return (text + "\n").encode("ascii")


def _manifest(plan: RunPlan, *, run_id: str, started: datetime, observer: str) -> dict[str, object]:
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "started_at": _stamp(started),
        "retain_until": _stamp(started + timedelta(days=RETENTION_DAYS)),
        "retention_days": RETENTION_DAYS,
        "arm": plan.arm,
        "task_ids": list(plan.task_ids),
        "repeats": plan.repeats,
        "planned_trials": plan.planned_trials,
        "planned_unanswerable_trials": plan.planned_unanswerable_trials,
        "commit": plan.commit,
        "tree_clean": plan.tree_clean,
        "fixture_sha256": sorted(set(plan.fixture_sha256)),
        "protocol_sha256": plan.protocol_sha256,
        "model_tag": plan.model_tag,
        "model_digest": plan.model_digest,
        "runtime_version": plan.runtime_version,
        "endpoint": plan.endpoint,
        "temperature": plan.temperature,
        "seed": None,
        "max_steps": plan.max_steps,
        "timeout_seconds": plan.timeout_seconds,
        "max_retries": plan.max_retries,
        "observer_kind": observer,
    }


class RunRecorder:
    """Writes one run's records under a checked root. One recorder serves one run.

    ``observer_kind`` says whether the model observer is a real one or a fake, so a
    reader can tell a rehearsal from a measurement. ``clock`` and ``entropy`` are
    there for tests; a real run uses the wall clock and ``secrets``.
    """

    def __init__(
        self,
        root: Path,
        *,
        observer_kind: ObserverKind,
        repository: Path = PROJECT,
        clock: Callable[[], datetime] = _utc_now,
        entropy: Callable[[int], str] = secrets.token_hex,
    ) -> None:
        if observer_kind not in _OBSERVER_KINDS:
            raise RecordWriteError("the observer kind must be 'real' or 'fake'")
        self._root = check_records_root(root, repository=repository)
        self._observer: str = observer_kind
        self._clock = clock
        self._entropy = entropy
        self._run: Path | None = None
        self._run_id = ""
        self._started: datetime | None = None
        self._descriptor: int | None = None
        self._finished = False
        self._written = 0
        self._withheld = 0

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def run_directory(self) -> Path | None:
        return self._run

    def begin(self, plan: RunPlan) -> None:
        if self._run is not None:
            raise RecordWriteError("a recorder serves one run")
        now = self._clock()
        if type(now) is not datetime or now.tzinfo is None:
            raise RecordWriteError("the clock must give an aware time")
        now = now.astimezone(UTC).replace(microsecond=0)
        # The manifest is checked in full before anything is created on disk.
        provisional = _manifest(
            plan,
            run_id=now.strftime(_RUN_ID_FORMAT) + "-00000000",
            started=now,
            observer=self._observer,
        )
        check_manifest(provisional)
        try:
            refuse_links(self._root)
            self._root.mkdir(parents=True, exist_ok=True)
            refuse_expired(self._root, now)
            run_id = f"{now.strftime(_RUN_ID_FORMAT)}-{self._entropy(4)}"
            if RUN_ID.fullmatch(run_id) is None:
                raise RecordWriteError("the run id is malformed")
            run = self._root / run_id
            run.mkdir()
            manifest = _manifest(plan, run_id=run_id, started=now, observer=self._observer)
            _write_new_file(run / MANIFEST_NAME, _encode(check_manifest(manifest), indent=True))
            self._descriptor = _create_exclusive(run / TRIALS_NAME)
        except OSError:
            raise RecordWriteError("the run folder or its manifest could not be written") from None
        self._run, self._run_id, self._started = run, run_id, now

    def _append(self, line: dict[str, object]) -> None:
        if self._descriptor is None:
            raise RecordWriteError("the run is not open for records")
        try:
            _write_all(self._descriptor, _encode(line))
        except OSError:
            raise RecordWriteError("a record line could not be written") from None

    def trial_started(self, *, task_id: str, variant: str, repeat: int) -> None:
        line = {
            "record_type": "trial_started",
            "task_id": task_id,
            "variant": variant,
            "repeat": repeat,
        }
        self._append(check_trial_started(line, version=SCHEMA_VERSION))

    def accepted(self, record: Mapping[str, object]) -> None:
        self._append(check_evaluation_trial(dict(record), version=SCHEMA_VERSION))
        self._written += 1

    def withheld(  # noqa: PLR0913 - one parameter per field of the line
        self,
        *,
        task_id: str,
        variant: str,
        repeat: int,
        reason: str,
        execution_status: str | None,
        tools_within_allowlist: bool | None,
    ) -> None:
        line = {
            "record_type": "withheld_trial",
            "task_id": task_id,
            "variant": variant,
            "repeat": repeat,
            "reason": reason,
            "execution_status": execution_status,
            "tools_within_allowlist": tools_within_allowlist,
        }
        self._append(check_withheld_trial(line, version=SCHEMA_VERSION))
        self._withheld += 1

    def finish(self, *, stopped_on: str | None, started: int, completed: int, failed: int) -> None:
        if self._run is None or self._finished:
            raise RecordWriteError("the run is not open for an outcome")
        self._finished = True
        try:
            if self._descriptor is not None:
                os.close(self._descriptor)
            self._descriptor = None
            digest = hashlib.sha256((self._run / TRIALS_NAME).read_bytes()).hexdigest()
            outcome: dict[str, object] = {
                "schema_version": SCHEMA_VERSION,
                "run_id": self._run_id,
                "ended_at": _stamp(self._clock()),
                "stopped_on": stopped_on,
                "complete": stopped_on is None,
                "started": started,
                "completed": completed,
                "failed": failed,
                "records_written": self._written,
                "withheld": self._withheld,
                "trials_sha256": digest,
            }
            checked = check_outcome(outcome, version=SCHEMA_VERSION)
            _write_new_file(self._run / OUTCOME_NAME, _encode(checked, indent=True))
        except OSError:
            raise RecordWriteError("the outcome could not be written") from None


# --------------------------------------------------------------------------- #
# reading, and which runs are past their date
# --------------------------------------------------------------------------- #


def _read_regular(path: Path) -> bytes:
    """Read a regular file of a bounded size; a link or anything else is unreadable."""
    try:
        metadata = path.lstat()
        if _is_link(metadata) or not stat.S_ISREG(metadata.st_mode):
            raise RecordReadError("a record file is not a regular file")
        if metadata.st_size > _MAX_FILE_BYTES:
            raise RecordReadError("a record file is too large")
        return path.read_bytes()
    except OSError:
        raise RecordReadError("a record file could not be read") from None


def _reject_constant(_: str) -> object:
    raise ValueError("non-finite number")


def _parse(data: bytes) -> object:
    try:
        return json.loads(data.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise RecordReadError("a record file is not valid JSON") from None


def read_manifest(run: Path) -> dict[str, object]:
    """The validated manifest of ``run``, whose id must be the folder's own name."""
    try:
        manifest = check_manifest(_parse(_read_regular(run / MANIFEST_NAME)))
    except RecordSchemaError:
        raise RecordReadError("the manifest does not match its schema") from None
    if manifest["run_id"] != run.name:
        raise RecordReadError("the manifest names another run")
    return manifest


def _split_lines(data: bytes) -> tuple[list[bytes], bool]:
    """Complete lines, and whether the file ends in a partial one (no trailing newline)."""
    if not data:
        return [], False
    pieces = data.split(b"\n")
    tail = pieces.pop()
    return pieces, bool(tail)


@dataclass(frozen=True)
class RunReading:
    """What a reader may rely on. A run that is not ``complete`` is not a result."""

    manifest: dict[str, object]
    lines: tuple[dict[str, object], ...]
    outcome: dict[str, object] | None
    truncated_tail: bool
    interrupted_trials: int
    problems: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return not self.problems


def read_run(run: Path) -> RunReading:
    """Read a run folder back. A partial last line is reported, never repaired.

    Every line and the outcome are checked against the version the run's own manifest names,
    so a version 1 run (runs 1 and 2) reads as it always did and a run mixing versions is a
    schema error.
    """
    manifest = read_manifest(run)
    version = manifest["schema_version"]
    if type(version) is not int:
        raise RecordReadError("the manifest does not match its schema")
    data = _read_regular(run / TRIALS_NAME)
    raw_lines, truncated = _split_lines(data)
    lines: list[dict[str, object]] = []
    for raw in raw_lines:
        try:
            lines.append(check_trial_line(_parse(raw), version=version))
        except RecordSchemaError:
            raise RecordReadError("a trial line does not match its schema") from None
    interrupted = _count_interrupted(lines) + (1 if truncated and not _ends_open(lines) else 0)
    outcome: dict[str, object] | None = None
    problems: list[str] = []
    outcome_path = run / OUTCOME_NAME
    if outcome_path.exists() or outcome_path.is_symlink():
        try:
            outcome = check_outcome(_parse(_read_regular(outcome_path)), version=version)
        except RecordSchemaError:
            raise RecordReadError("the outcome does not match its schema") from None
    if outcome is None:
        problems.append("no_outcome")
    else:
        if outcome["run_id"] != run.name:
            problems.append("outcome_names_another_run")
        if outcome["stopped_on"] is not None:
            problems.append("stopped")
        if outcome["trials_sha256"] != hashlib.sha256(data).hexdigest():
            problems.append("trials_changed")
    if truncated:
        problems.append("truncated_tail")
    if interrupted:
        problems.append("interrupted_trial")
    return RunReading(
        manifest=manifest,
        lines=tuple(lines),
        outcome=outcome,
        truncated_tail=truncated,
        interrupted_trials=interrupted,
        problems=tuple(problems),
    )


def _ends_open(lines: list[dict[str, object]]) -> bool:
    return bool(lines) and lines[-1]["record_type"] == "trial_started"


def _count_interrupted(lines: list[dict[str, object]]) -> int:
    """Trials that started and have no accepted or withheld line after them."""
    count = 0
    pending = False
    for line in lines:
        if line["record_type"] == "trial_started":
            count += 1 if pending else 0
            pending = True
        else:
            pending = False
    return count + (1 if pending else 0)


@dataclass(frozen=True)
class RunEntry:
    """One run folder as the retention script sees it."""

    run_id: str
    path: Path
    started: datetime
    retain_until: datetime
    expired: bool
    #: A real folder, not a link, junction or reparse point.
    real_folder: bool
    #: The manifest is valid and names this folder.
    readable: bool
    #: ``None`` when the run could not be read.
    complete: bool | None
    #: Its start, from the manifest or the folder name, is later than ``now`` by more than
    #: ``FUTURE_TOLERANCE``. Such a run is not expired and is never deleted automatically:
    #: a wrong clock must not destroy a valid run. It still blocks a new run.
    future: bool = False


def _name_start(name: str) -> datetime:
    """The start time a folder name claims, or the epoch if it cannot be dated.

    A name is untrusted. One that is not a date (30 February) or whose retention date would
    pass the end of the calendar (year 9999) is dated at the epoch, so it counts as expired:
    it is listed for the owner and blocks a new run, and nothing raises.
    """
    try:
        start = datetime.strptime(name[:_RUN_ID_STAMP_LENGTH], _RUN_ID_FORMAT).replace(tzinfo=UTC)
        _ = start + timedelta(days=RETENTION_DAYS)  # raises OverflowError past year 9999
    except (ValueError, OverflowError):
        return _EPOCH
    return start


def scan_runs(root: Path, now: datetime) -> tuple[RunEntry, ...]:
    """Every direct child of ``root`` whose name is a run id, oldest first.

    Expiry comes from the manifest. A run whose manifest cannot be read is dated by
    its folder name instead, so it still blocks a new run and shows up for the owner.
    A run is expired at ``retain_until`` itself: that instant is the first it is no
    longer retained. A run whose start is later than ``now`` (beyond the tolerance) is
    ``future``, not expired.
    """
    try:
        names = sorted(entry.name for entry in os.scandir(root) if RUN_ID.fullmatch(entry.name))
    except FileNotFoundError:
        return ()
    entries: list[RunEntry] = []
    for name in names:
        path = root / name
        try:
            metadata = path.lstat()
        except OSError:
            continue
        real = not _is_link(metadata) and stat.S_ISDIR(metadata.st_mode)
        manifest: dict[str, object] | None = None
        if real:
            try:
                manifest = read_manifest(path)
            except RecordReadError:
                manifest = None
        started = _parse_stamp(str(manifest["started_at"])) if manifest else _name_start(name)
        retain_until = (
            _parse_stamp(str(manifest["retain_until"]))
            if manifest
            else started + timedelta(days=RETENTION_DAYS)
        )
        complete: bool | None = None
        if manifest is not None:
            try:
                complete = read_run(path).complete
            except RecordReadError:
                complete = None
        entries.append(
            RunEntry(
                run_id=name,
                path=path,
                started=started,
                retain_until=retain_until,
                expired=now >= retain_until,
                real_folder=real,
                readable=manifest is not None,
                complete=complete,
                future=started > now + FUTURE_TOLERANCE,
            )
        )
    return tuple(entries)


def refuse_expired(root: Path, now: datetime) -> None:
    """Refuse a new run while any run on disk is past retention or dated in the future.

    A future-dated run is not offered for deletion by ``--expired``; the message sends the
    owner to the listing, because the clock or the folder is what needs checking.
    """
    entries = scan_runs(root, now)
    expired = sum(1 for entry in entries if entry.expired)
    future = sum(1 for entry in entries if entry.future)
    problems: list[str] = []
    if expired:
        problems.append(
            f"{expired} run(s) are past retention; delete them first with: "
            "python scripts/eval_retention.py --root <records folder> delete --expired --apply "
            "(a run it refuses as unreadable stays: check with list, then remove it by hand, "
            "as the docstring of scripts/eval_retention.py describes)"
        )
    if future:
        problems.append(
            f"{future} run(s) are dated after the current time; check the clock and the folder: "
            "python scripts/eval_retention.py --root <records folder> list"
        )
    if problems:
        raise ExpiredRunsError("; ".join(problems))
