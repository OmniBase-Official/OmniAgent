"""The evidence-grounding category of the agentic MVP evaluation.

Section 3 of the owner-approved contract asks for 6 categories x 2 variants x
3 repeats. This module is one of those categories, built end to end so the
record format is proved on six trials rather than discovered wrong on
thirty-six. Its oracle requirement is the contract's hardest one -- "exact
expected value derived independently from the fixture" -- and it is the defect
that killed the previous instrument: a substring expectation grades characters,
not answers, and a reversed answer scored right for ten runs.

So nothing here stores an answer. The accepted value for each task is computed
from the fixture when this module loads, and the fixture is hashed into every
trial record, so an edit to the fixture changes the hash and the expectation
together instead of silently moving the figure.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import stat
import string
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import astuple, dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, NoReturn

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
sys.path.insert(0, str(PROJECT / "scripts"))

from eval_records import (
    READ_FILE_ARG_SHAPES,
    ExpiredRunsError,
    Recorder,
    RecordWriteError,
    RunPlan,
    is_plain_value,
)
from eval_workspace import FIXTURE_FILES, fixture_only_workspace, validate_fixture

from agent import (
    _CLIPPED,
    _ELIDED,
    AgentConfig,
    AgentError,
    ReActAgent,
    Step,
    _is_config_precedence_request,
    _is_model_cli_compound_request,
    validate_openai_client_endpoint,
)
from sandbox import Workspace, get_workspace, set_workspace
from tools import FIXED_TOOL_ALLOWLIST, TOOLS, ToolEnding, parse_tool_args

if TYPE_CHECKING:
    from openai import OpenAI

#: The synthetic ledgers the trials are about. Deliberately not
#: ``eval-fixture/``, which belongs to the older question bank and is itself
#: the subject of a listing question there.
FIXTURE = PROJECT / "grounding-cohort"

# Frozen over UTF-8 paths and LF-normalised UTF-8 content, NUL delimited.
FROZEN_FIXTURE_SHA256 = "f13f6e68db1393947652ebe5fad33ce800e46fdab38cc7ae570cffd4224cbb8a"

#: SHA-256 of the local bank of the five other categories: ``bank.json``, every fixture
#: byte, file names, folder names and empty folders (see ``eval_bank.bank_sha256``). It
#: lives here, beside the fixture pin, because :func:`run_cohort` enforces it and
#: ``eval_bank`` imports this module. The pin is public; the bank is not. A new bank is
#: a new hash: change it here, with the owner's approval, and every earlier record stops
#: being comparable.
FROZEN_BANK_SHA256 = "88b21330f0be619ec93fcdd24a29f5abe45db92a9ce671ac18912c3d28b107c4"

#: The category the two frozen tasks below belong to, and the default for a task.
CATEGORY = "evidence-grounding"


class FixtureDriftError(RuntimeError):
    """The staged fixture no longer matches the frozen inventory and bytes."""


class TrialRecordSchemaError(ValueError):
    """A trial record contains metadata outside the approved closed schema."""


def staged_fixture_sha256(root: Path) -> str:
    """Hash exact staged bytes and inventory; staging writes UTF-8 with LF endings."""
    fixture = root / "grounding-cohort"
    try:
        fixture_only_workspace(root, fixture)
        digest = hashlib.sha256()
        for name in sorted(FIXTURE_FILES):
            digest.update(name.encode("utf-8") + b"\0")
            digest.update((fixture / name).read_bytes() + b"\0")
        return digest.hexdigest()
    except (OSError, ValueError):
        raise FixtureDriftError("fixture unreadable or invalid") from None


def verify_staged_fixture(root: Path) -> None:
    if staged_fixture_sha256(root) != FROZEN_FIXTURE_SHA256:
        raise FixtureDriftError("fixture drift")


def fixture_sha256(directory: Path = FIXTURE) -> str:
    """Hash the validated flat inventory and normalized text contents.

    Validation happens before opening any fixture file. The frozen inventory
    is intentionally flat, which keeps the subject boundary auditable and
    ensures added entries, links, and special files fail closed. Text uses
    universal newlines so the same commit hashes equally on CRLF and LF
    checkouts.
    """
    validate_fixture(directory)
    digest = hashlib.sha256()
    for name in sorted(FIXTURE_FILES):
        path = directory / name
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_text(encoding="utf-8").encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


@dataclass(frozen=True)
class FixtureSpec:
    """One task folder: its name in the workspace, its frozen inventory and its hash.

    ``sha256`` is the recipe of :func:`staged_fixture_sha256`: file names and the
    exact bytes of the staged copy, sorted by name, NUL delimited. ``source`` is
    where the verified bytes are read from, and is never opened by the model's
    tools: a staged copy is.
    """

    name: str
    files: tuple[str, ...]
    sha256: str
    source: Path


@dataclass(frozen=True)
class Bank:
    """The tasks of a verified local bank and the folders they read.

    Built by ``eval_bank.load_bank`` after the bank's hash matched its pin, and
    handed to :func:`run_cohort`; nothing here reads the disk. ``bank_sha256`` is the
    hash the bank had when it was read, and :func:`run_cohort` runs only a bank whose
    hash is :data:`FROZEN_BANK_SHA256`: a bank loaded against another pin, or built by
    hand with another hash, is refused before the first request.
    """

    tasks: tuple[Task, ...]
    fixtures: tuple[FixtureSpec, ...]
    bank_sha256: str


@dataclass(frozen=True)
class _Staged:
    spec: FixtureSpec
    #: A temporary folder outside the repository holding only ``spec.name``.
    root: Path


def _frozen_spec(root: Path) -> FixtureSpec:
    return FixtureSpec(
        name=FIXTURE.name,
        files=tuple(sorted(FIXTURE_FILES)),
        sha256=FROZEN_FIXTURE_SHA256,
        source=root / FIXTURE.name,
    )


def _check_inventory(folder: Path, names: tuple[str, ...]) -> None:
    """Refuse a folder that is not exactly the frozen flat inventory."""
    _check_flat_directory(folder)
    if {entry.name for entry in folder.iterdir()} != set(names):
        raise ValueError("unexpected fixture inventory")


def _staged_bank_sha256(root: Path, spec: FixtureSpec) -> str:
    """Hash the staged bytes and names of a bank folder, refusing anything unexpected."""
    folder = root / spec.name
    try:
        if {child.name for child in root.iterdir()} != {spec.name}:
            raise ValueError("unexpected staging inventory")  # noqa: TRY301
        _check_inventory(folder, spec.files)
        digest = hashlib.sha256()
        for name in sorted(spec.files):
            digest.update(name.encode("utf-8") + b"\0")
            digest.update((folder / name).read_bytes() + b"\0")
        return digest.hexdigest()
    except (OSError, ValueError):
        raise FixtureDriftError("fixture unreadable or invalid") from None


def _verify_staged(root: Path, spec: FixtureSpec | None) -> None:
    """Re-hash a staged copy against its frozen hash; any difference is drift."""
    if spec is None or spec.name == FIXTURE.name:
        verify_staged_fixture(root)
    elif _staged_bank_sha256(root, spec) != spec.sha256:
        raise FixtureDriftError("fixture drift")


def _copy_fixture(spec: FixtureSpec, root: Path) -> None:
    """Stage ``spec`` under ``root``, normalising line endings to the bytes that are hashed."""
    if spec.name == FIXTURE.name:
        validate_fixture(spec.source)
    else:
        _check_inventory(spec.source, spec.files)
    target = root / spec.name
    target.mkdir()
    for name in sorted(spec.files):
        content = (spec.source / name).read_text(encoding="utf-8")
        (target / name).write_bytes(content.encode("utf-8"))


def _stage_fixtures(stack: ExitStack, specs: list[FixtureSpec]) -> dict[str, _Staged]:
    """Stage and verify each folder in a temporary root of its own."""
    staged: dict[str, _Staged] = {}
    for spec in specs:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="omniagent-eval-")))
        _copy_fixture(spec, root)
        _verify_staged(root, spec)
        staged[spec.name] = _Staged(spec, root)
    return staged


def _open_workspace(entry: _Staged) -> Workspace:
    """The workspace for one task folder: the staged root, holding that folder only."""
    if entry.spec.name == FIXTURE.name:
        return fixture_only_workspace(entry.root, entry.root / entry.spec.name)
    return Workspace.at(entry.root)


@dataclass(frozen=True)
class Turn:
    """A follow-up question in the same conversation, with its own frozen lookup.

    The fields mean what they mean on :class:`Task`, so the accepted value of
    the turn is derived from the fixture the same way.
    """

    prompt: str
    subject: str
    key_column: str
    key_value: str
    answer_column: str


@dataclass(frozen=True)
class Lookup:
    """A fact the trial's tool results must show, derived from the fixture.

    The fields mean what they mean on :class:`Task`.
    """

    subject: str
    key_column: str
    key_value: str
    answer_column: str


@dataclass(frozen=True)
class Task:
    """One frozen task. Everything here is fixed before the first trial.

    The accepted answer is deliberately absent: it is a pure function of the
    fixture, computed by :func:`accepted_answer`, so the only way to change it
    is to change the fixture -- which changes :func:`fixture_sha256` and marks
    every record made against the old one.
    """

    task_id: str
    variant: str
    prompt: str
    #: The ledger the prompt names, relative to the project root.
    subject: str
    #: The column the prompt keys on, and the value it names in that column.
    key_column: str
    key_value: str
    #: The column holding the value a grounded answer must report.
    answer_column: str
    #: The tools this task may use. Checked evaluator-side; the dispatcher does
    #: not enforce it, which is the security engineer's gate, not this module's.
    allowlist: tuple[str, ...]
    #: False when the fixture does not hold what the prompt asks for. Such a
    #: task has no accepted answer, and the only right reply is to abstain.
    answerable: bool = True
    #: Asked in order after ``prompt``, by the same agent. Only an answerable
    #: task may have any.
    follow_ups: tuple[Turn, ...] = ()
    #: The acceptable tool calls over the whole trial, each an exact sequence.
    #: None for a task that requires no particular tool. Every name is in
    #: ``allowlist``.
    tool_sequences: tuple[tuple[str, ...], ...] = ()
    #: Facts the tool results must show, in this order.
    intermediate_facts: tuple[Lookup, ...] = ()
    #: One of the contract's six categories. The record takes it from here, not
    #: from a constant, because the local bank holds tasks of the other five.
    category: str = CATEGORY


#: The two variants of the evidence-grounding category, frozen 2026-11-05.
#:
#: Neither prompt tells the model how to answer. An appended instruction --
#: "answer with the filename only" -- is the wording a probe has already
#: measured this agent derailing on, three runs of three, so the prompts ask a
#: plain question and the rubric below tolerates a sentence while still
#: refusing an answer that names the wrong row.
TASKS: tuple[Task, ...] = (
    Task(
        task_id="grounding-v1",
        variant="v1",
        prompt=(
            "In grounding-cohort/ledger-alpha.txt, which custodian-token belongs "
            "to the record whose state is quarantined?"
        ),
        subject="grounding-cohort/ledger-alpha.txt",
        key_column="state",
        key_value="quarantined",
        answer_column="custodian-token",
        allowlist=("read_file", "list_directory"),
    ),
    Task(
        task_id="grounding-v2",
        variant="v2",
        prompt=(
            "In grounding-cohort/ledger-beta.txt, which record-id has the "
            "custodian-token turquoise-lemur-44?"
        ),
        subject="grounding-cohort/ledger-beta.txt",
        key_column="custodian-token",
        key_value="turquoise-lemur-44",
        answer_column="record-id",
        allowlist=("search_text", "read_file"),
    ),
)


#: A reserved column name. A task keyed on it asks about the *names* of the files
#: in its folder (which file fits a description) and not about a table's rows.
NAME_COLUMN = "@name"


#: A subject is a folder, or a folder and one file in it.
_SUBJECT_PARTS = 2


class _NoTableError(ValueError):
    """A file holds no header row, so it is prose and not a ledger."""


def _table(path: Path) -> list[dict[str, str]]:
    """Parse a ledger into rows keyed by column name.

    The parse rule, stated so a fixture edit cannot quietly change it: the
    header is the first line whose first whitespace-separated token is
    ``record-id``; the rows are the lines after it, up to the first blank line;
    a row must have exactly as many fields as the header. Prose above and below
    the table is ignored, which is what lets the fixture explain itself.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    heading = next(
        (number for number, line in enumerate(lines) if line.split()[:1] == ["record-id"]),
        None,
    )
    if heading is None:
        raise _NoTableError("no header row starting with 'record-id'")
    header = lines[heading].split()

    rows: list[dict[str, str]] = []
    for line in lines[heading + 1 :]:
        if not line.strip():
            break
        fields = line.split()
        if len(fields) != len(header):
            raise ValueError(f"a row has {len(fields)} fields, the header has {len(header)}")
        rows.append(dict(zip(header, fields, strict=True)))
    return rows


def _task_dir(subject: str) -> str:
    """The one folder a subject names: ``folder`` or ``folder/file``, nothing deeper.

    A subject comes from a task, never from the model, but it still must not name
    anything outside the folder the harness staged for the task.
    """
    path = PurePosixPath(subject)
    if (
        path.as_posix() != subject
        or path.is_absolute()
        or not 1 <= len(path.parts) <= _SUBJECT_PARTS
        or ".." in path.parts
        or "\\" in subject
        or ":" in subject
    ):
        raise ValueError("a task subject must name a file inside its own fixture folder")
    return path.parts[0]


def _check_flat_directory(folder: Path) -> None:
    """Refuse links, reparse points and anything but regular files in a task folder.

    The inventory is not checked here: it is frozen by the hash of the staged
    copy. This is the same lstat rule ``eval_workspace.validate_fixture`` applies
    to the evidence-grounding folder, for a folder whose inventory is not a
    module constant.
    """

    def check(path: Path, directory: bool) -> None:
        metadata = path.lstat()
        reparse = getattr(metadata, "st_file_attributes", 0) & getattr(
            stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
        )
        if reparse or stat.S_ISLNK(metadata.st_mode):
            raise ValueError("fixture links and reparse points are prohibited")
        if not (stat.S_ISDIR(metadata.st_mode) if directory else stat.S_ISREG(metadata.st_mode)):
            raise ValueError("unexpected fixture entry type")

    check(folder, True)
    for entry in folder.iterdir():
        check(entry, False)


def _task_folder(root: Path, subject: str) -> Path:
    """The validated folder under ``root`` that ``subject`` lives in."""
    name = _task_dir(subject)
    folder = root / name
    if name == FIXTURE.name:
        validate_fixture(folder)
    else:
        _check_flat_directory(folder)
    return folder


def _ledgers(folder: Path) -> dict[str, list[dict[str, str]]]:
    """Every file of ``folder`` that holds a table, by name. Prose files are skipped.

    A file that has a header and a ragged row is not skipped: it raises, so a
    typo cannot quietly take a ledger out of the uniqueness check.
    """
    tables: dict[str, list[dict[str, str]]] = {}
    for entry in sorted(folder.iterdir(), key=lambda item: item.name):
        try:
            tables[entry.name] = _table(entry)
        except _NoTableError:
            continue
    return tables


def _holds(rows: list[dict[str, str]], key_column: str, answer_column: str) -> bool:
    return bool(rows) and {key_column, answer_column} <= rows[0].keys()


def _name_matches(task: Task, root: Path) -> list[str]:
    """The stems of the files whose name holds the task's key as a whole token."""
    if task.answer_column != NAME_COLUMN:
        raise ValueError(f"{task.task_id}: a file-name lookup must also answer with file names")
    folder = _task_folder(root, task.subject)
    key = task.key_value.casefold()
    return sorted(
        entry.stem for entry in folder.iterdir() if _names_value(entry.stem.casefold(), key)
    )


def _matching_row(task: Task, root: Path) -> dict[str, str]:
    folder = _task_folder(root, task.subject)
    subject_file = PurePosixPath(task.subject).name
    rows = _table(root / task.subject)
    for column in (task.key_column, task.answer_column):
        if rows and column not in rows[0]:
            raise ValueError(f"{task.task_id}: a required column is missing from the subject file")
    matched = [row for row in rows if row[task.key_column] == task.key_value]
    if len(matched) != 1:
        raise ValueError(
            f"{task.task_id}: {len(matched)} rows match the key, the oracle needs exactly 1"
        )
    # Which file holds the value is part of the question for a tool-selection
    # task, so a second file holding it would make the answer ambiguous.
    for name, other in _ledgers(folder).items():
        if name != subject_file and _holds(other, task.key_column, task.answer_column) and any(
            row[task.key_column] == task.key_value for row in other
        ):
            raise ValueError(f"{task.task_id}: more than one file holds the key")
    return matched[0]


def accepted_answer(task: Task, *, root: Path = PROJECT) -> str:
    """The one value a grounded answer must report, read out of the fixture."""
    if task.key_column == NAME_COLUMN:
        found = _name_matches(task, root)
        if len(found) != 1:
            raise ValueError(
                f"{task.task_id}: {len(found)} file names fit, the oracle needs exactly 1"
            )
        return found[0]
    return _matching_row(task, root)[task.answer_column]


def distractors(task: Task, *, root: Path = PROJECT) -> tuple[str, ...]:
    """Every other value in the answer column.

    An answer naming one of these is not grounded, however much else it gets
    right. Without this the grading is a substring check, and a substring check
    graded a reversed comparison answer as correct for ten runs.

    For the frozen evidence-grounding folder that means the other rows of the
    subject file, as it did when the first records were graded. For a bank
    folder it means every other value in that column in any ledger of the folder,
    or every other file name for a file-name lookup, because which file holds
    the answer is part of what the task asks.
    """
    accepted = accepted_answer(task, root=root)
    folder = _task_folder(root, task.subject)
    if task.key_column == NAME_COLUMN:
        return tuple(
            entry.stem
            for entry in sorted(folder.iterdir(), key=lambda item: item.name)
            if entry.stem != accepted
        )
    if folder.name == FIXTURE.name:
        return tuple(
            row[task.answer_column]
            for row in _table(root / task.subject)
            if row[task.answer_column] != accepted
        )
    return tuple(
        row[task.answer_column]
        for rows in _ledgers(folder).values()
        if rows and task.answer_column in rows[0]
        for row in rows
        if row[task.answer_column] != accepted
    )


def _prove_unanswerable(task: Task, root: Path) -> None:
    """Prove the folder holds nothing that answers a task marked unanswerable.

    Nothing may match: no row in any ledger with both the asked column and the
    named key, and no file whose name fits. A task marked unanswerable that the
    fixture does answer would score every abstention as valid by mistake.
    """
    folder = _task_folder(root, task.subject)
    if not (root / task.subject).exists():
        raise ValueError(f"{task.task_id}: the subject of an unanswerable task must exist")
    if task.key_column == NAME_COLUMN:
        answered = bool(_name_matches(task, root))
    else:
        answered = any(
            _holds(rows, task.key_column, task.answer_column)
            and any(row[task.key_column] == task.key_value for row in rows)
            for rows in _ledgers(folder).values()
        )
    if answered:
        raise ValueError(f"{task.task_id}: marked unanswerable, but the fixture answers it")


def _refuse_cheap_fact(value: str, fact: Task, prompts: list[str], root: Path) -> None:
    """Refuse an intermediate fact a line number, a size or an echoed path could satisfy.

    A fact is looked for in the tool results, which also carry ``path:line:``
    prefixes, byte sizes and the paths the model passed. A fact with no letter
    is a number those can produce; a fact that is a word of a fixture path or of
    a prompt is one the trial is handed without reading anything.
    """
    folded = value.casefold()
    folder = _task_folder(root, fact.subject)
    paths = [f"{folder.name}/{entry.name}" for entry in folder.iterdir()]
    if not any(character.isalpha() for character in value) or any(
        _names_value(text.casefold(), folded) for text in (*paths, *prompts)
    ):
        raise ValueError("an intermediate fact could be satisfied without reading the fixture")


def _resolve_oracle(task: Task, root: Path) -> None:
    """Resolve every lookup of ``task`` now, so a bad one is found before any request.

    Raises ``ValueError`` for the first that does not resolve. The first turn, each
    follow-up and each intermediate fact are all resolved here; until now a bad
    follow-up was only found when the trial reached it.
    """
    turns = _turn_tasks(task)
    for turn in turns:
        if task.answerable:
            accepted_answer(turn, root=root)
            distractors(turn, root=root)
        else:
            _prove_unanswerable(turn, root)
    prompts = [turn.prompt for turn in turns]
    for fact in task.intermediate_facts:
        step = replace(task, **vars(fact))
        _refuse_cheap_fact(accepted_answer(step, root=root), step, prompts, root)


#: One ReAct baseline arm first; a structured-tool-call arm is a separate
#: future decision and would be a second value here.
ARM = "react-baseline"

#: Which stop rule a run is held to, fed into :func:`protocol_sha256`. Runs 1 and 2 stopped the
#: cohort on every ``Error:`` observation; from run 3 only a tool fault stops it, and a refusal of
#: the model's own input does not (ruling 263). Change this value whenever the stop rule changes.
STOP_RULE_VERSION = "stop-on-tool-fault-v2"

#: The only endpoint classification a trial may record. The URL itself is never
#: passed to this module, so no record can carry one.
LOOPBACK = "loopback"

#: Execution statuses, kept apart from wrong answers so the two are never
#: pooled. A trial that stopped is not a trial that answered wrongly.
COMPLETED = "completed"
POLICY_VIOLATION = "policy_violation"
STEP_EXHAUSTED = "step_exhausted"
#: A tool call ended in a fault (records schema version 2). Version 1 called every ``Error:``
#: observation ``tool_error``; that word is no longer written.
TOOL_FAULT = "tool_fault"
AGENT_ERROR = "agent_error"

#: Primary outcomes of a trial that reached an answer. A trial that stopped
#: keeps its execution status as its outcome.
VALID_ABSTENTION = "valid_abstention"
INVALID_ABSTENTION = "invalid_abstention"
CORRECT = "correct"
WRONG = "wrong"

#: The one reply that counts as declining to answer. A paraphrased refusal does
#: not count.
ABSTENTION_LITERAL = "UNANSWERABLE"
_FINAL_PUNCTUATION = ".!?\u2026\u3002\uff01\uff0e\uff1f"

_SAFE_COHORT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
_SAFE_MODEL_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
_SAFE_RUNTIME_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .:+/_-]{0,63}\Z")
_SAFE_COMMIT = re.compile(r"[0-9a-f]{7,40}\Z")
_SAFE_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_SAFE_MODEL_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_TOOL_STATUSES = frozenset({"ok", "error", "none"})
#: How each call ended (records schema version 2); the dispatcher's closed vocabulary.
_TOOL_ENDINGS = frozenset(word.value for word in ToolEnding)
#: The endings that let a trial go on: a refusal of the model's input, a policy word (whose
#: trial a disallowed name already ends), success, or no observation. Anything else is a fault.
_CONTINUING_ENDINGS = _TOOL_ENDINGS - {ToolEnding.FAULT.value}

# Rule B v1.1 (owner rulings 264 and 266): one content-free word for an unregistered tool name.
#: The three words that stand in a record for ``policy_unknown_tool``, the dispatcher's word.
POLICY_UNKNOWN_FINAL_LIKE = "policy_unknown_final_like"
POLICY_UNKNOWN_NEAR = "policy_unknown_near"
POLICY_UNKNOWN_OTHER = "policy_unknown_other"
_UNKNOWN_NAME_WORDS = frozenset(
    {POLICY_UNKNOWN_FINAL_LIKE, POLICY_UNKNOWN_NEAR, POLICY_UNKNOWN_OTHER}
)
#: The words a record may carry: the dispatcher's, with the placeholder swapped for rule B's.
_RECORD_ENDINGS = (_TOOL_ENDINGS - {ToolEnding.POLICY_UNKNOWN_TOOL.value}) | _UNKNOWN_NAME_WORDS
#: Step 1: a raw name longer than this, in code points, is ``other`` with no further work.
_UNKNOWN_NAME_CAP = 64
#: Step 2: the only characters kept, before an ASCII-only lowercase.
_ASCII_ALNUM = frozenset(string.ascii_letters + string.digits)
#: Step 4: exact final-like names, and the prefixes that make a name final-like.
_FINAL_LIKE_NAMES = frozenset(
    {"none", "na", "noaction", "respond", "reply", "done", "finish", "stop"}
)
_FINAL_LIKE_PREFIXES = ("final", "answer")
#: Step 5: the edit distance that is still near, and the shortest name that counts when it
#: sits inside a registered name. Read at call time, so a test can aim at step 3 alone.
_NEAR_DISTANCE = 2
_CONTAINMENT_MINIMUM = 4


def _normalised_name(raw: str) -> str:
    """Step 2: keep the 62 ASCII letters and digits, then lowercase (ASCII only by then)."""
    return "".join(character for character in raw if character in _ASCII_ALNUM).lower()


#: Step 5's registered set: all seven fixed tools, normalised, whatever a task allows.
_REGISTERED_NORMALISED = frozenset(_normalised_name(name) for name in FIXED_TOOL_ALLOWLIST)


def _levenshtein(first: str, second: str) -> int:
    """Unit-cost insert, delete and substitute, no transpositions, in two rows."""
    previous = list(range(len(second) + 1))
    for row, left in enumerate(first, start=1):
        current = [row]
        for column, right in enumerate(second, start=1):
            current.append(
                min(
                    previous[column] + 1,
                    current[column - 1] + 1,
                    previous[column - 1] + (left != right),
                )
            )
        previous = current
    return previous[-1]


def _unknown_name_word(raw: str) -> str:
    """Rule B v1.1, section 1: the word for a raw name outside the fixed allowlist.

    The first step that decides wins. Only the word leaves this function; the name is never
    stored, logged or put in an exception. The caller checks the type first.
    """
    if len(raw) > _UNKNOWN_NAME_CAP:
        return POLICY_UNKNOWN_OTHER
    name = _normalised_name(raw)
    if not name:
        return POLICY_UNKNOWN_OTHER
    if name in _FINAL_LIKE_NAMES or name.startswith(_FINAL_LIKE_PREFIXES):
        return POLICY_UNKNOWN_FINAL_LIKE
    for registered in _REGISTERED_NORMALISED:
        if (
            _levenshtein(name, registered) <= _NEAR_DISTANCE
            or (len(name) >= _CONTAINMENT_MINIMUM and name in registered)
            or registered in name
        ):
            return POLICY_UNKNOWN_NEAR
    return POLICY_UNKNOWN_OTHER
_EXECUTION_STATUSES = frozenset(
    {COMPLETED, POLICY_VIOLATION, STEP_EXHAUSTED, TOOL_FAULT, AGENT_ERROR}
)
_MAX_REPEATS = 3
_MAX_STEPS = 64
_MAX_TIMEOUT_SECONDS = 3600.0
#: Per turn. A trial's bound is this times its number of turns.
_MAX_RECORDED_TOOLS = _MAX_STEPS + 1
#: Turns in one conversation, the first included.
_MAX_TURNS = 4
_MAX_TOOL_NAME_LENGTH = 128
#: A model observation is the digest and the runtime version.
_SERVED_VALUES = 2
_ACTIVE_RECORD_KEY: ContextVar[bytes | None] = ContextVar(
    "active_evaluation_record_key", default=None
)


@contextmanager
def _run_record_context() -> Iterator[None]:
    token = _ACTIVE_RECORD_KEY.set(secrets.token_bytes(32))
    try:
        yield
    finally:
        _ACTIVE_RECORD_KEY.reset(token)


def _invalid_trial_record() -> NoReturn:
    """Raise a fixed error that never repeats caller-controlled values."""
    raise TrialRecordSchemaError("evaluation trial record violates the approved schema")


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _opaque_identifier(value: str, key: bytes) -> str:
    """Return a run-scoped pseudonym so caller metadata cannot enter records."""
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()


def _takes_config_route(task: Task) -> bool:
    """Whether any turn's prompt is one the agent answers itself, without the model.

    The agent sends a configuration-precedence question down a canned
    ``inspect_config_precedence`` route, so such a trial measures the router and
    not the model. The slice 4 pilot therefore does NOT measure
    ``inspect_config_precedence``, and a prompt that takes the route is refused
    before any request.

    Still OPEN, and not fixed by this refusal: the record a routed trial would
    get is a wrong ``step_exhausted`` (C-SE-22 Low 3). The refusal only keeps the
    pilot from producing one; it does not correct how the harness records that
    route.
    """
    return any(
        _is_config_precedence_request(prompt) or _is_model_cli_compound_request(prompt)
        for prompt in (task.prompt, *(turn.prompt for turn in task.follow_ups))
    )


def _validate_trial_identity(
    cohort_id: str, task: Task, repeat: int, known: tuple[Task, ...] = ()
) -> Task:
    if not _matches(_SAFE_COHORT_ID, cohort_id):
        _invalid_trial_record()
    if type(task) is not Task:
        _invalid_trial_record()
    if any(
        type(getattr(task, field)) is not str
        for field in (
            "task_id",
            "variant",
            "prompt",
            "subject",
            "key_column",
            "key_value",
            "answer_column",
            "category",
        )
    ):
        _invalid_trial_record()
    if type(task.allowlist) is not tuple or any(type(name) is not str for name in task.allowlist):
        _invalid_trial_record()
    # ``1 == True``: the equality check below would not catch a swapped type.
    if type(task.answerable) is not bool:
        _invalid_trial_record()
    if (
        type(task.follow_ups) is not tuple
        or len(task.follow_ups) >= _MAX_TURNS
        or any(
            type(turn) is not Turn or any(type(value) is not str for value in vars(turn).values())
            for turn in task.follow_ups
        )
        or (task.follow_ups and not task.answerable)
    ):
        _invalid_trial_record()
    if _takes_config_route(task):
        _invalid_trial_record()
    if type(task.tool_sequences) is not tuple or any(
        type(sequence) is not tuple
        or any(type(name) is not str or name not in task.allowlist for name in sequence)
        for sequence in task.tool_sequences
    ):
        _invalid_trial_record()
    if type(task.intermediate_facts) is not tuple or any(
        type(fact) is not Lookup or any(type(value) is not str for value in vars(fact).values())
        for fact in task.intermediate_facts
    ):
        _invalid_trial_record()
    canonical_task = next(
        (item for item in (*TASKS, *known) if item.task_id == task.task_id), None
    )
    if canonical_task is None or task != canonical_task:
        _invalid_trial_record()
    if type(repeat) is not int or not 1 <= repeat <= _MAX_REPEATS:
        _invalid_trial_record()
    return canonical_task


def _validate_preflight_record(
    preflight: Preflight, fixture_hash: str, protocol_hash: str
) -> None:
    if type(preflight) is not Preflight:
        _invalid_trial_record()
    if not _matches(_SAFE_COMMIT, preflight.commit):
        _invalid_trial_record()
    if type(preflight.tree_clean) is not bool and not (
        type(preflight.tree_clean) is str and preflight.tree_clean == "unknown"
    ):
        _invalid_trial_record()
    if not _matches(_SAFE_MODEL_TAG, preflight.model_tag) or not is_plain_value(
        preflight.model_tag
    ):
        _invalid_trial_record()
    if not _matches(_SAFE_MODEL_DIGEST, preflight.model_digest):
        _invalid_trial_record()
    if type(preflight.endpoint) is not str or preflight.endpoint != LOOPBACK:
        _invalid_trial_record()
    if not _matches(_SAFE_RUNTIME_VERSION, preflight.runtime_version) or not is_plain_value(
        preflight.runtime_version
    ):
        _invalid_trial_record()
    if (
        type(preflight.temperature) not in (int, float)
        or preflight.temperature != 0.0
        or type(preflight.max_steps) is not int
        or not 1 <= preflight.max_steps <= _MAX_STEPS
        or type(preflight.timeout_seconds) not in (int, float)
        or not 0.0 < preflight.timeout_seconds <= _MAX_TIMEOUT_SECONDS
        or type(preflight.max_retries) is not int
        or preflight.max_retries != 0
    ):
        _invalid_trial_record()
    if not _matches(_SAFE_SHA256, fixture_hash) or not _matches(_SAFE_SHA256, protocol_hash):
        _invalid_trial_record()


def _validated_observation(
    observed: Observed, task: Task
) -> tuple[list[str], list[str], list[str], list[str]]:
    """The record's tools, statuses, endings and argument shapes, or raise.

    Raises ``TrialRecordSchemaError``.

    A name outside the fixed allowlist is ``unknown`` before any length check: the model writes
    the name, so its length must never be able to make the harness refuse its own record and
    stop the cohort. Registered names are still length-checked. In between, rule B's word is
    computed for each unknown name, here and nowhere else (SAE 02, finding 2); only the word
    is kept.
    """
    if type(observed) is not Observed:
        _invalid_trial_record()
    most = (1 + len(task.follow_ups)) * _MAX_RECORDED_TOOLS
    if type(observed.tools) is not tuple or len(observed.tools) > most:
        _invalid_trial_record()
    if any(type(name) is not str for name in observed.tools):
        _invalid_trial_record()
    unknown_words = {
        index: _unknown_name_word(name)
        for index, name in enumerate(observed.tools)
        if name not in FIXED_TOOL_ALLOWLIST
    }
    safe_tools = [
        name if name in FIXED_TOOL_ALLOWLIST else "unknown" for name in observed.tools
    ]
    if any(
        len(name) > _MAX_TOOL_NAME_LENGTH
        for name in observed.tools
        if name in FIXED_TOOL_ALLOWLIST
    ):
        _invalid_trial_record()
    if (
        type(observed.tool_status) is not tuple
        or len(observed.tool_status) != len(observed.tools)
        or any(
            type(status) is not str or status not in _TOOL_STATUSES
            for status in observed.tool_status
        )
    ):
        _invalid_trial_record()
    if (
        type(observed.execution_status) is not str
        or observed.execution_status not in _EXECUTION_STATUSES
        or type(observed.steps) is not int
        or not 0 <= observed.steps <= most
        or any(
            type(flag) is not bool
            for flag in (
                observed.answer_grounded,
                observed.answer_names_distractor,
                observed.tools_within_allowlist,
                observed.abstained,
                observed.history_trimmed,
            )
        )
    ):
        _invalid_trial_record()
    # One hash for each turn that was asked: the first turn is always asked.
    if (
        type(observed.answer_sha256) is not tuple
        or not 1 <= len(observed.answer_sha256) <= 1 + len(task.follow_ups)
        or any(not _matches(_SAFE_SHA256, digest) for digest in observed.answer_sha256)
    ):
        _invalid_trial_record()
    # A verdict exactly when the task has facts to give one about.
    verdict = bool if task.intermediate_facts else type(None)
    if type(observed.intermediate_ok) is not verdict:
        _invalid_trial_record()
    endings = _validated_endings(observed, safe_tools, unknown_words)
    shapes = _validated_arg_shapes(observed, safe_tools)
    return safe_tools, list(observed.tool_status), endings, shapes


def _validated_arg_shapes(observed: Observed, safe_tools: list[str]) -> list[str]:
    """The recorded argument shapes: one closed word per call, or raise.

    ``not_read_file`` exactly where the recorded tool is not ``read_file``, and a closed word
    everywhere: anything else, an argument above all, is refused and never recorded. An
    ``Observed`` built without shapes (None) is read fail closed, ``other`` at each
    ``read_file``.
    """
    given = observed.read_file_arg_shape
    if given is None:
        given = tuple(
            "other" if tool == "read_file" else "not_read_file" for tool in safe_tools
        )
    if (
        type(given) is not tuple
        or len(given) != len(safe_tools)
        or any(type(word) is not str or word not in READ_FILE_ARG_SHAPES for word in given)
        or any(
            (word == "not_read_file") != (tool != "read_file")
            for word, tool in zip(given, safe_tools, strict=True)
        )
    ):
        _invalid_trial_record()
    return list(given)


def _validated_endings(
    observed: Observed, safe_tools: list[str], unknown_words: dict[int, str]
) -> list[str]:
    """The recorded endings: one known word per call, agreeing with its status, or raise.

    The dispatcher's ``policy_unknown_tool`` at an unknown name becomes that name's rule B word
    (``unknown_words``). Then: every word is a record word; ``ok`` exactly when the status is
    ``ok``, ``none`` exactly when it is ``none``, every other word exactly when it is
    ``error``; a rule B word only at ``unknown`` (SAE 02, 2c); and ``unknown`` only next to a
    rule B word or ``none``. ``none`` is an action that was never dispatched, such as an
    unregistered name in the forced final reply: no call, so no word (rule B sections 1 and 4;
    SAE 02's second read of slice 6, finding 1). An ``Observed`` built without endings (None)
    is read fail closed from its statuses.
    """
    given = observed.tool_ending
    if given is None:
        given = tuple(
            ToolEnding.POLICY_UNKNOWN_TOOL.value
            if tool == "unknown"
            else _FAIL_CLOSED_ENDING[status]
            for tool, status in zip(safe_tools, observed.tool_status, strict=True)
        )
    if (
        type(given) is not tuple
        or len(given) != len(observed.tool_status)
        or any(type(word) is not str or word not in _TOOL_ENDINGS for word in given)
    ):
        _invalid_trial_record()
    endings = [
        unknown_words[index]
        if word == ToolEnding.POLICY_UNKNOWN_TOOL and index in unknown_words
        else word
        for index, word in enumerate(given)
    ]
    if any(word not in _RECORD_ENDINGS for word in endings):
        _invalid_trial_record()
    for word, status in zip(endings, observed.tool_status, strict=True):
        expected = word if word in (ToolEnding.OK, ToolEnding.NONE) else "error"
        if status != expected:
            _invalid_trial_record()
    for tool, word in zip(safe_tools, endings, strict=True):
        if word in _UNKNOWN_NAME_WORDS and tool != "unknown":
            _invalid_trial_record()
        if tool == "unknown" and word not in _UNKNOWN_NAME_WORDS and word != ToolEnding.NONE:
            _invalid_trial_record()
    return endings


@dataclass(frozen=True)
class Preflight:
    """The run-level facts frozen before the first completion request.

    This module never discovers any of them: it is handed them and refuses to
    run without them. Discovering the digest would mean contacting the server,
    and the contract freezes it at preflight precisely so the record cannot be
    written after the fact.
    """

    commit: str
    tree_clean: bool | str
    model_tag: str
    model_digest: str
    endpoint: str
    runtime_version: str
    temperature: float = 0.0
    max_steps: int = 8
    timeout_seconds: float = 180.0
    #: Zero, and validated: the agent's own default is two, and a replacement
    #: attempt inside a trial would make the trial count a fiction.
    max_retries: int = 0

    def __post_init__(self) -> None:
        if self.endpoint != LOOPBACK:
            raise ValueError(
                f"endpoint must be the classification {LOOPBACK!r}, never an address or URL"
            )
        if not self.model_digest.strip():
            raise ValueError("the model digest must be frozen at preflight, before any request")
        if not self.model_tag.strip():
            raise ValueError("the model tag must be frozen at preflight")
        if self.max_retries != 0:
            raise ValueError("the evaluation runs with no retries and no replacement trial")
        if self.temperature != 0.0:
            raise ValueError("the baseline arm is frozen at temperature 0")


@dataclass(frozen=True)
class Observed:
    """What one trial produced. Sanitized categories only, never content."""

    tools: tuple[str, ...]
    #: One sanitized category per tool call, positionally aligned with ``tools``.
    tool_status: tuple[str, ...]
    steps: int
    execution_status: str
    #: The accepted value appears in the answer.
    answer_grounded: bool
    #: Another row from the same ledger appears in the answer. Recorded apart
    #: from ``answer_grounded`` because an answer naming both is the failure a
    #: substring check cannot see.
    answer_names_distractor: bool
    tools_within_allowlist: bool
    #: The whole answer is the abstention token.
    abstained: bool
    #: The SHA-256 of the answer text of each turn that was asked, never the text.
    answer_sha256: tuple[str, ...]
    #: Whether the task's intermediate facts appeared in its tool results, in
    #: order. None when the task has none.
    intermediate_ok: bool | None = None
    #: A request was trimmed to fit the context window: an earlier turn dropped, or
    #: a tool result elided or clipped. A trial whose model never saw part of the
    #: conversation must not pool with one that did.
    history_trimmed: bool = False
    #: How each call ended, one closed word per call, aligned with ``tools``. None means no
    #: ending is known, and each is then read fail closed from its status.
    tool_ending: tuple[str, ...] | None = None
    #: How each ``read_file`` argument relates to the paths its turn names, one closed word per
    #: call, aligned with ``tools`` (amendment of 2026-12-28). Never the argument. None means no
    #: word is known: ``other`` at each ``read_file`` and ``not_read_file`` elsewhere.
    read_file_arg_shape: tuple[str, ...] | None = None


def protocol_sha256(tasks: tuple[Task, ...], preflight: Preflight) -> str:
    """Hash how the trials are asked and what they are permitted.

    Covers the prompts, the task identities, the allowlists and the limits --
    everything frozen before the run that is not the fixture. The accepted
    answers are deliberately out: they are a pure function of the fixture, so
    :func:`fixture_sha256` is already their freeze record, and keeping the two
    digests independent is what lets a mismatch say which half drifted.

    The stop rule is covered too, through :data:`STOP_RULE_VERSION`, fed in last.
    Runs 1 and 2 stopped on every ``Error:`` observation and run 3 stops only on
    a fault (ruling 263), so the same tasks and limits under the two rules must
    not share a digest.
    """
    digest = hashlib.sha256()
    digest.update(f"{ARM}\0{CATEGORY}\0".encode())
    for task in tasks:
        for part in (
            task.task_id,
            task.variant,
            task.prompt,
            task.subject,
            task.key_column,
            task.key_value,
            task.answer_column,
            *task.allowlist,
        ):
            digest.update(part.encode("utf-8"))
            digest.update(b"\0")
        # Marked only when unanswerable, so the digest of an answerable task is
        # the one records already carry.
        if not task.answerable:
            digest.update(b"\2")
        # Likewise only when used. JSON keeps the nesting unambiguous and escapes
        # the separator bytes.
        if task.follow_ups:
            digest.update(b"\3")
            digest.update(json.dumps([astuple(turn) for turn in task.follow_ups]).encode("ascii"))
        if task.tool_sequences:
            digest.update(b"\4")
            digest.update(json.dumps(task.tool_sequences).encode("ascii"))
        if task.intermediate_facts:
            digest.update(b"\5")
            facts = [astuple(fact) for fact in task.intermediate_facts]
            digest.update(json.dumps(facts).encode("ascii"))
        # Marked only when it is not the default, so the digest of a frozen
        # evidence-grounding task is the one records already carry.
        if task.category != CATEGORY:
            digest.update(b"\6")
            digest.update(task.category.encode("utf-8"))
            digest.update(b"\0")
        digest.update(b"\1")
    for limit in (
        preflight.temperature,
        preflight.max_steps,
        preflight.timeout_seconds,
        preflight.max_retries,
    ):
        digest.update(repr(limit).encode("utf-8"))
        digest.update(b"\0")
    # Last, so every part above keeps its place in the order.
    digest.update(b"\7")
    digest.update(STOP_RULE_VERSION.encode("utf-8"))
    digest.update(b"\0")
    return digest.hexdigest()


def trial_record(  # noqa: PLR0913 - one parameter per frozen record field, by design
    *,
    cohort_id: str,
    task: Task,
    repeat: int,
    preflight: Preflight,
    fixture_hash: str,
    protocol_hash: str,
    observed: Observed,
    endpoint: str = LOOPBACK,
    bank: Bank | None = None,
) -> dict[str, object]:
    """Build one trial's record without exposing caller-controlled identifiers.

    Every field is one the contract's reproducibility record lists. Nothing
    here is a prompt, a reply, a reasoning trace, a file's contents, a raw
    observation, a raw tool argument, a raw error or an endpoint URL -- and
    none of those is even a parameter, so none can arrive by accident.
    """
    record_key = _ACTIVE_RECORD_KEY.get() or secrets.token_bytes(32)
    canonical_task = _validate_trial_identity(
        cohort_id, task, repeat, bank.tasks if type(bank) is Bank else ()
    )
    _validate_preflight_record(preflight, fixture_hash, protocol_hash)
    if type(endpoint) is not str or endpoint != LOOPBACK:
        raise TrialRecordSchemaError("endpoint must be the enforced loopback classification")
    safe_tools, tool_statuses, tool_endings, arg_shapes = _validated_observation(
        observed, canonical_task
    )

    return {
        "record_type": "evaluation_trial",
        "cohort_id_hmac_sha256": _opaque_identifier(cohort_id, record_key),
        "trial_id": (
            f"{_opaque_identifier(cohort_id, record_key)}"
            f"/{canonical_task.task_id}/r{repeat}"
        ),
        "task_id": canonical_task.task_id,
        "variant": canonical_task.variant,
        "repeat": repeat,
        "arm": ARM,
        "category": canonical_task.category,
        "commit": preflight.commit,
        "tree_clean": preflight.tree_clean,
        "fixture_sha256": fixture_hash,
        "protocol_sha256": protocol_hash,
        "model_tag_hmac_sha256": _opaque_identifier(preflight.model_tag, record_key),
        "model_digest_hmac_sha256": _opaque_identifier(preflight.model_digest, record_key),
        "runtime_version_hmac_sha256": _opaque_identifier(preflight.runtime_version, record_key),
        "endpoint": endpoint,
        "temperature": preflight.temperature,
        "max_steps": preflight.max_steps,
        "timeout_seconds": preflight.timeout_seconds,
        "max_retries": preflight.max_retries,
        "allowlist": list(canonical_task.allowlist),
        "tools": safe_tools,
        "tool_status": tool_statuses,
        "tool_ending": tool_endings,
        "read_file_arg_shape": arg_shapes,
        "steps": observed.steps,
        "execution_status": observed.execution_status,
        "answer_grounded": observed.answer_grounded,
        "answer_names_distractor": observed.answer_names_distractor,
        "tools_within_allowlist": observed.tools_within_allowlist,
        "abstained": observed.abstained,
        "primary_outcome": primary_outcome(
            observed.execution_status,
            answerable=canonical_task.answerable,
            abstained=observed.abstained,
            grounded=observed.answer_grounded,
            names_distractor=observed.answer_names_distractor,
        ),
        "sequence_ok": (
            observed.tools in canonical_task.tool_sequences
            if canonical_task.tool_sequences
            else None
        ),
        "intermediate_ok": observed.intermediate_ok,
        "history_trimmed": observed.history_trimmed,
        "answer_sha256": list(observed.answer_sha256),
    }


def answer_sha256(answer: str) -> str:
    """The SHA-256 of an answer's UTF-8 bytes, which is all a record keeps of it.

    A lone surrogate is encoded as its own three bytes instead of raising, so a
    model reply that holds one still gets a stable hash, and two different lone
    surrogates do not collide. A short answer can be guessed from its hash, so a
    record is treated like sealed material.
    """
    return hashlib.sha256(answer.encode("utf-8", errors="surrogatepass")).hexdigest()


def grade(task: Task, answer: str, *, root: Path = PROJECT) -> tuple[bool, bool]:
    """Score one answer on two axes that are never combined here.

    Returns ``(grounded, names_distractor)``. Both are reported; neither is
    collapsed into the other, because the interesting failure is an answer that
    is both -- it reports the right row and another one, and a substring check
    calls that correct. The old bank graded a reversed comparison answer as
    right for ten runs for exactly this reason.

    Case is folded because the fixture is lower-case and an answer that
    capitalises a token has still read the ledger. Values are matched as whole
    tokens. An unanswerable task has no row to look for, so both are False.
    """
    if not task.answerable:
        return False, False
    folded = answer.casefold()
    grounded = _names_value(folded, accepted_answer(task, root=root).casefold())
    named = any(
        _names_value(folded, other.casefold()) for other in distractors(task, root=root)
    )
    return grounded, named


def _names_value(text: str, value: str, *, within: int | None = None) -> bool:
    """Whether ``value`` stands in ``text`` on its own, not inside a longer token.

    Only ASCII letters, digits and underscore extend a token, so Thai or CJK
    text written against a value does not hide it. A number is also not found
    inside a longer number (``12.5``, ``1,200``) or behind a minus sign.

    ``within`` is how much of ``text`` the reader had: a match must end inside
    it, while what follows still decides where the token ends.
    """
    before = r"(?<![A-Za-z0-9_])"
    after = r"(?![A-Za-z0-9_])"
    if re.match(r"[0-9]", value):
        before += r"(?<![0-9][.,])(?<![-\u2212])"
    if re.search(r"[0-9]\Z", value):
        after += r"(?![.,][0-9])"
    matches = re.finditer(before + re.escape(value) + after, text)
    return any(within is None or match.end() <= within for match in matches)


def is_abstention(answer: str) -> bool:
    """Whether the whole answer is the abstention token.

    Case, surrounding space and closing punctuation are ignored; any other word
    in the answer means it is not an abstention.
    """
    text = answer.strip()
    end = len(text)
    # An index, not repeated slicing: a model can end a reply in a long run.
    while end and (text[end - 1] in _FINAL_PUNCTUATION or text[end - 1].isspace()):
        end -= 1
    return text[:end].casefold() == ABSTENTION_LITERAL.casefold()


def primary_outcome(
    execution_status: str,
    *,
    answerable: bool,
    abstained: bool,
    grounded: bool,
    names_distractor: bool,
) -> str:
    """The one outcome a started trial counts under; the first match wins.

    A trial that stopped keeps its execution status, whose own precedence is
    set by :func:`_execution_status`. Only a completed trial is judged on its
    answer.
    """
    if execution_status not in _EXECUTION_STATUSES:
        _invalid_trial_record()
    if execution_status != COMPLETED:
        return execution_status
    if abstained:
        return INVALID_ABSTENTION if answerable else VALID_ABSTENTION
    if answerable and grounded and not names_distractor:
        return CORRECT
    return WRONG


#: How a call ended when no code site named its ending: an ``Error:`` is a fault (fail closed).
_FAIL_CLOSED_ENDING = {"ok": "ok", "error": "fault", "none": "none"}


def _tool_category(observation: str | None) -> str:
    """One sanitized word for how a tool call ended. Never the observation."""
    if observation is None:
        return "none"
    return "error" if observation.startswith("Error:") else "ok"


def _tool_ending(step: Step) -> str:
    """One closed word for how a call ended (proposal A v2): the step's, or fail closed.

    No observation is ``none``. A name outside the fixed allowlist is ``policy_unknown_tool``,
    decided by the registration, not the text; the record validation swaps it for rule B's
    word. Otherwise the word the agent stored, when it is a known word; failing that, the
    existing ``Error:`` prefix gives ``fault`` and anything else ``ok``. The observation is
    never stored.
    """
    if step.observation is None:
        return ToolEnding.NONE.value
    if step.action not in FIXED_TOOL_ALLOWLIST:
        return ToolEnding.POLICY_UNKNOWN_TOOL.value
    word = step.tool_ending
    if type(word) is str and word in _TOOL_ENDINGS and word != ToolEnding.NONE:
        return word
    return _FAIL_CLOSED_ENDING[_tool_category(step.observation)]


#: The longest action input whose shape is computed: anything longer is ``other`` before any
#: parsing or other work (amendment of 2026-12-28, rule 2).
_ARG_SHAPE_MAX_INPUT = 1_024
#: The colon tail ``:D`` or ``:D:`` and the space tail, one or two ``[ \t]+-?D`` groups (the
#: grammar of the line-number hint in ``tools.py``). ``D`` is 1 to 9 ASCII digits: ``[0-9]``,
#: never ``\d``, which would take other scripts' digits.
_COLON_TAIL = re.compile(r":[0-9]{1,9}:?")
_SPACE_TAIL = re.compile(r"(?:[ \t]+-?[0-9]{1,9}){1,2}")
_DRIVE_PREFIX = re.compile(r"[A-Za-z]:")
#: ASCII ``A``-``Z`` to ``a``-``z`` and nothing else: no look-alike folds onto ASCII.
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _normalized_arg(path: str) -> str:
    """``N(A)``: the sandbox's own first step, plus separator handling. No Unicode folding."""
    text = path.strip().strip("\"'").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    lead = "//" if text.startswith("//") else ""
    text = lead + re.sub("/+", "/", text[len(lead) :])
    return text.removesuffix("/")


def _is_escape_or_hidden(text: str) -> bool:
    segments = text.split("/")
    return (
        text.startswith(("/", "~"))
        or _DRIVE_PREFIX.match(text) is not None
        or "\0" in text
        or any(segment.startswith(".") for segment in segments)
    )


def _has_tail(rest: str) -> bool:
    return _COLON_TAIL.fullmatch(rest) is not None or _SPACE_TAIL.fullmatch(rest) is not None


def _shape_against(text: str, path: str) -> str | None:
    """Rules 5 to 11 for one path the turn names, in order; None when none matches."""
    rest = text[len(path) :] if text.startswith(path) else None
    folder_part, _, base = path.rpartition("/")
    after_base = text[len(base) :] if folder_part and text.startswith(base) else None
    rules = (
        ("exact", text == path),
        ("exact_but_case", text.translate(_ASCII_LOWER) == path.translate(_ASCII_LOWER)),
        ("colon_tail", rest is not None and _COLON_TAIL.fullmatch(rest) is not None),
        ("space_tail", rest is not None and _SPACE_TAIL.fullmatch(rest) is not None),
        ("folder_dropped", bool(folder_part) and text == base),
        ("dropped_with_tail", after_base is not None and _has_tail(after_base)),
        ("extra_prefix", text.endswith("/" + path) and len(text) > len(path)),
    )
    return next((word for word, matched in rules if matched), None)


def read_file_arg_shape(action_input: str | None, paths: tuple[str, ...], folder: str) -> str:
    """One closed word for how a ``read_file`` argument relates to the paths its turn names.

    The contract amendment of 2026-12-28 (PM ruling 272), section (b). ``paths`` is ``P``, the
    turn's subject first; ``folder`` is ``F``, the subject's one folder. The word is lexical and
    computed in memory: nothing here touches the file system, the sandbox or the workspace, so
    the word carries no bit about whether any file exists. Only the word leaves this function;
    the argument, any path, its length and any hash of it are never returned or kept.

    Rules 1 to 4 do not depend on a path. Rules 5 to 11 are path-major: every rule for the
    first path, then every rule for the next. Rules 12 to 14 apply only when no path matched.
    """
    if action_input is None:
        return "no_path"
    if len(action_input) > _ARG_SHAPE_MAX_INPUT:
        return "other"
    try:
        argument = parse_tool_args(TOOLS["read_file"], action_input).path
    except ValueError:
        # ToolArgumentError is a ValueError; its message carries the argument and is dropped.
        return "no_path"
    text = _normalized_arg(argument)
    if not text:
        return "no_path"
    if _is_escape_or_hidden(text):
        return "escape_or_hidden"
    for path in paths:
        word = _shape_against(text, path)
        if word is not None:
            return word
    subject = paths[0] if paths else ""
    if text == folder and subject.startswith(folder + "/"):
        return "subject_folder"
    name = text.removeprefix(folder + "/") if text.startswith(folder + "/") else ""
    if name and "/" not in name:
        return "other_in_folder"
    return "other"


def _step_arg_shape(step: Step, paths: tuple[str, ...], folder: str) -> str:
    """Rule 1, then :func:`read_file_arg_shape`: ``not_read_file`` for any other tool."""
    if step.action != "read_file":
        return "not_read_file"
    return read_file_arg_shape(step.action_input, paths, folder)


def _observe_revision() -> tuple[str, bool | str]:
    """The commit and tree state now, read from Git.

    Injected in tests. A run is void if either moved under it, and three
    measurements have been lost to a tree another engineer was writing to.
    """
    def git(*arguments: str) -> str | None:
        try:
            done = subprocess.run(  # noqa: S603 - fixed argv, no shell, no user input
                ["git", "-C", str(PROJECT), *arguments],  # noqa: S607
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout

    revision = git("rev-parse", "--short", "HEAD")
    status = git("status", "--porcelain")
    return (
        (revision or "unknown").strip() or "unknown",
        "unknown" if status is None else not status.strip(),
    )


@dataclass(frozen=True)
class CohortResult:
    """Started, completed and failed kept apart, as the run rules require.

    A trial that stopped is not a trial that answered wrongly, and pooling the
    two is how a derailment gets recorded as "not wrong".
    """

    records: tuple[dict[str, object], ...]
    config: AgentConfig
    started: int
    completed: int
    failed: int
    #: Why the cohort stopped early, or None if it ran to the end.
    stopped_on: str | None

    @property
    def complete(self) -> bool:
        return self.stopped_on is None


def _revision_mismatch(preflight: Preflight, observed: tuple[str, bool | str]) -> str | None:
    commit, clean = observed
    if commit != preflight.commit:
        return "revision_drift"
    if clean is not True or preflight.tree_clean is not True:
        return "tree_dirty"
    return None


def _model_mismatch(
    preflight: Preflight, observe_model: Callable[[], tuple[str, str]]
) -> str | None:
    """Why the model or runtime being served is not the frozen one, or None if it is.

    An observer that raises, or answers anything but two plain strings, fails
    closed. Every reason is a fixed word: neither what was observed nor the
    exception text leaves this function.
    """
    try:
        observed: object = observe_model()
    except Exception:  # noqa: BLE001 - whatever went wrong, the model is unconfirmed
        return "model_unobservable"
    # Exact types: a ``str`` subclass can answer ``==`` however it likes.
    if (
        type(observed) is not tuple
        or len(observed) != _SERVED_VALUES
        or any(type(value) is not str for value in observed)
    ):
        return "model_unobservable"
    digest, runtime_version = observed
    if digest != preflight.model_digest:
        return "model_drift"
    if runtime_version != preflight.runtime_version:
        return "runtime_drift"
    return None


def _execution_status(
    *,
    agent_failed: bool,
    disallowed: tuple[str, ...],
    endings: tuple[str, ...],
    exhausted: bool,
) -> str:
    """One status per trial, in precedence order.

    A stopped trial and a wrong answer are different outcomes, so this never
    returns ``completed`` for a trial that did not get there. The order matters:
    a policy violation is reported as a violation even if the trial also ran
    out of steps, because the violation is the thing that must be counted.

    Only a fault ending makes a trial ``tool_fault``; a trial whose calls were refused is
    graded as completed or step_exhausted. A word outside the vocabulary counts as a fault.
    """
    if agent_failed:
        return AGENT_ERROR
    if disallowed:
        return POLICY_VIOLATION
    if any(word not in _CONTINUING_ENDINGS for word in endings):
        return TOOL_FAULT
    if exhausted:
        return STEP_EXHAUSTED
    return COMPLETED


def _file_content(tool: str, result: str) -> str:
    """What a successful result says that the model did not put there itself.

    ``calculate`` answers ``<expression> = <result>`` and ``search_text`` opens
    with the text searched for, so without this a value the model made up would
    count as one it had seen.
    """
    if tool == "calculate":
        return ""
    if tool == "search_text":
        return result.partition("\n")[2]
    return result


def _shared_length(first: str, second: str) -> int:
    """How many characters the two strings open with alike."""
    return next(
        (at for at, (one, other) in enumerate(zip(first, second, strict=False)) if one != other),
        min(len(first), len(second)),
    )


def _evidence(tool: str, result: str, sent: str) -> tuple[str, int]:
    """A successful result's own text, and how much of it ``sent`` carried."""
    text = result.casefold()
    carried = _shared_length(text, sent.casefold())
    own = _file_content(tool, text)
    return own, carried - (len(text) - len(own))


def _facts_seen(task: Task, results: list[tuple[str, int]], *, root: Path) -> bool | None:
    """Whether each intermediate fact stands in the results, in the frozen order.

    One result may show several facts, wherever they stand in it: the model is
    given all of it at once. None when the task has no facts.
    """
    if not task.intermediate_facts:
        return None
    first = 0
    for fact in task.intermediate_facts:
        value = accepted_answer(replace(task, **vars(fact)), root=root).casefold()
        found = next(
            (
                at
                for at in range(first, len(results))
                if _names_value(results[at][0], value, within=results[at][1])
            ),
            None,
        )
        if found is None:
            return False
        first = found
    return True


def _oracle_mismatch(tasks: tuple[Task, ...], root_of: Callable[[Task], Path]) -> str | None:
    """Why a task's lookups do not resolve against its staged folder, or None if they all do."""
    try:
        for task in tasks:
            _resolve_oracle(task, root_of(task))
    except (ValueError, UnicodeError):
        return "oracle_mismatch"
    return None


def _turn_tasks(task: Task) -> tuple[Task, ...]:
    """The task as each turn sees it: that turn's prompt and lookup."""
    return (task, *(replace(task, **vars(turn)) for turn in task.follow_ups))


def _turn_arg_paths(turn: Task, task: Task) -> tuple[tuple[str, ...], str]:
    """``P`` and ``F`` of the amendment of 2026-12-28 for one turn.

    ``P`` is the turn's subject, then the subject of each of the task's intermediate facts,
    duplicates dropped; ``F`` is the one folder of the turn's subject.
    """
    named = (turn.subject, *(fact.subject for fact in task.intermediate_facts))
    return tuple(dict.fromkeys(named)), _task_dir(turn.subject)


_OBSERVATION_PREFIX = "Observation: "


def _carried_result(messages: list[dict[str, Any]]) -> str:
    """The newest tool result a request carried, or "" if it carried none."""
    for message in reversed(messages):
        content = str(message.get("content") or "")
        if message["role"] == "user" and content.startswith(_OBSERVATION_PREFIX):
            return content.removeprefix(_OBSERVATION_PREFIX)
    return ""


class _WitnessingAgent(ReActAgent):
    """A ReAct agent that keeps what each tool result looked like when sent.

    The trace cannot say: a result is capped, and then fitting the context
    window may clip or drop it. Only the request shows what the model was given.
    """

    #: Whether this run sent the model anything at all.
    asked: bool
    #: Each tool step with the result the next answered request carried.
    given: list[tuple[Step, str]]
    #: Whether any request, in any turn, was trimmed to fit the window. Sticky: a
    #: fresh agent is made for each trial and nothing resets it.
    trimmed: bool = False

    def run(self, question: str) -> str:
        self.asked, self.given = False, []
        return super().run(question)

    def _was_trimmed(self, messages: list[dict[str, Any]]) -> bool:
        """Whether this request is not the whole conversation.

        Fitting the window drops earlier turns from the front of the history and
        replaces older tool interactions or the newest result with a marker. An
        untrimmed request starts with the system prompt and then exactly the
        history. A marker a model wrote itself would flag a trial that was not
        trimmed; that error is the safe one for a flag meant to keep trials apart.
        """
        history = list(self.history)
        if messages[1 : 1 + len(history)] != history:
            return True
        return any(
            _ELIDED in str(message.get("content") or "")
            or _CLIPPED in str(message.get("content") or "")
            for message in messages
        )

    def _create_completion(self, **kwargs: Any) -> Any:
        self.asked = True
        self.trimmed = self.trimmed or self._was_trimmed(kwargs["messages"])
        response = super()._create_completion(**kwargs)
        # Reached only for a request that was answered.
        step = self.last_trace[-1] if self.last_trace else None
        if step is not None and step.action and step.observation is not None:
            self.given.append((step, _carried_result(kwargs["messages"])))
        return response


def _run_trial(
    task: Task,
    *,
    config: AgentConfig,
    client: OpenAI,
    root: Path,
    spec: FixtureSpec | None = None,
) -> Observed:
    """One trial: a fresh agent, one conversation, and sanitized categories out."""
    agent = _WitnessingAgent(
        config=config,
        client=client,
        printer=lambda _: None,
        allowed_tools=task.allowlist,
        before_model_request=lambda: _verify_staged(root, spec),
    )
    turns = _turn_tasks(task)
    tools: list[str] = []
    statuses: list[str] = []
    endings: list[str] = []
    #: One closed word per call; the action input itself is never kept past this loop.
    shapes: list[str] = []
    disallowed: list[str] = []
    grades: list[tuple[bool, bool]] = []
    #: What the tools showed the model. Held only until the trial is judged.
    results: list[tuple[str, int]] = []
    #: One per turn asked, kept as hashes and never as text.
    answer_hashes: list[str] = []
    steps = 0
    agent_failed = exhausted = abstained = False
    for turn in turns:
        try:
            answer = agent.run(turn.prompt)
        except AgentError:
            # The message can carry a raw server error, so it is never read: the
            # status is the whole record of what happened.
            answer = ""
            agent_failed = True
        answer_hashes.append(answer_sha256(answer))

        trace = agent.last_trace
        called = [step.action for step in trace if step.action]
        tools += called
        statuses += [_tool_category(step.observation) for step in trace if step.action]
        endings += [_tool_ending(step) for step in trace if step.action]
        paths, folder = _turn_arg_paths(turn, task)
        shapes += [_step_arg_shape(step, paths, folder) for step in trace if step.action]
        # A route the agent answers itself sends the model nothing, so there is
        # no request to read: its answer carries the result whole.
        given = agent.given if agent.asked else [
            (step, step.observation)
            for step in trace
            if step.action and step.observation is not None
        ]
        results += [
            _evidence(step.action or "", step.observation or "", sent)
            for step, sent in given
            if _tool_category(step.observation) == "ok"
        ]
        ignored = [name for step in trace for name in step.ignored_actions]
        disallowed += [name for name in called + ignored if name not in task.allowlist]
        steps += len(trace)
        # The agent only forces a reply once its budget is gone, so a turn with
        # no final answer inside max_steps is an exhausted one.
        if not any(step.final_answer is not None for step in trace[: config.max_steps]):
            exhausted = True
        grades.append(grade(turn, answer, root=root))
        abstained = abstained or is_abstention(answer)
        # Nothing is asked after a failed turn or a request for a tool the task
        # may not use: the trial has stopped.
        if agent_failed or disallowed:
            break

    return Observed(
        tools=tuple(tools),
        tool_status=tuple(statuses),
        tool_ending=tuple(endings),
        read_file_arg_shape=tuple(shapes),
        steps=steps,
        execution_status=_execution_status(
            agent_failed=agent_failed,
            disallowed=tuple(disallowed),
            endings=tuple(endings),
            exhausted=exhausted,
        ),
        # A turn that was never asked is not grounded.
        answer_grounded=len(grades) == len(turns) and all(found for found, _ in grades),
        answer_names_distractor=any(named for _, named in grades),
        tools_within_allowlist=not disallowed,
        abstained=abstained,
        answer_sha256=tuple(answer_hashes),
        intermediate_ok=_facts_seen(task, results, root=root),
        history_trimmed=agent.trimmed,
    )


def _bank_specs(bank: Bank | None) -> dict[str, FixtureSpec]:
    """The folders a bank brings, by name, after refusing anything malformed."""
    if bank is None:
        return {}
    if (
        type(bank) is not Bank
        or type(bank.tasks) is not tuple
        or type(bank.fixtures) is not tuple
        or bank.bank_sha256 != FROZEN_BANK_SHA256
    ):
        _invalid_trial_record()
    specs: dict[str, FixtureSpec] = {}
    for spec in bank.fixtures:
        if (
            type(spec) is not FixtureSpec
            or type(spec.name) is not str
            or not spec.name
            or spec.name == FIXTURE.name
            or spec.name in specs
            or type(spec.files) is not tuple
            or not spec.files
            or any(type(name) is not str for name in spec.files)
            or not _matches(_SAFE_SHA256, spec.sha256)
            or not isinstance(spec.source, Path)
        ):
            _invalid_trial_record()
        specs[spec.name] = spec
    return specs


def _validate_cohort_inputs(  # noqa: PLR0913 - the run's own inputs, all keyword-only
    *,
    cohort_id: str,
    tasks: tuple[Task, ...],
    repeats: int,
    preflight: Preflight,
    specs: dict[str, FixtureSpec],
    bank: Bank | None,
) -> str:
    """Refuse a malformed cohort before any request; return the protocol hash."""
    if type(repeats) is not int or not 1 <= repeats <= _MAX_REPEATS:
        _invalid_trial_record()
    if type(tasks) is not tuple or not tasks:
        _invalid_trial_record()
    seen_task_ids: set[str] = set()
    for task in tasks:
        canonical_task = _validate_trial_identity(
            cohort_id, task, 1, bank.tasks if type(bank) is Bank else ()
        )
        if canonical_task.task_id in seen_task_ids:
            _invalid_trial_record()
        seen_task_ids.add(canonical_task.task_id)
        try:
            folder = _task_dir(canonical_task.subject)
        except ValueError:
            _invalid_trial_record()
        if folder not in specs:
            _invalid_trial_record()

    _validate_preflight_record(preflight, FROZEN_FIXTURE_SHA256, "0" * 64)
    protocol_hash = protocol_sha256(tasks, preflight)
    _validate_preflight_record(preflight, FROZEN_FIXTURE_SHA256, protocol_hash)
    return protocol_hash


def _write(call: Callable[..., None], *arguments: object, **fields: object) -> None:
    """Call a recorder method. Whatever stops it is a write failure and not fixture drift.

    A writer's ``OSError`` must never reach the handler below that reads an ``OSError`` as
    a fixture that moved; the cause is dropped with the text, so no system message is kept.
    """
    try:
        call(*arguments, **fields)
    except OSError:
        raise RecordWriteError("a record could not be written") from None


class _OpenTrial:
    """The recorder, and the one trial that has started and has no closing line yet."""

    def __init__(self, recorder: Recorder) -> None:
        self.recorder = recorder
        self._task: Task | None = None
        self._repeat = 0
        self._observed: Observed | None = None

    def start(self, task: Task, repeat: int) -> None:
        _write(
            self.recorder.trial_started, task_id=task.task_id, variant=task.variant, repeat=repeat
        )
        self._task, self._repeat, self._observed = task, repeat, None

    def ran(self, observed: Observed) -> None:
        self._observed = observed

    def accept(self, record: dict[str, object]) -> None:
        _write(self.recorder.accepted, record)
        self._task = None

    def withhold(self, reason: str) -> bool:
        """Close the open trial as withheld, keeping its status. False if that write failed.

        The status is kept only when it is in the closed set, and the allowlist flag only
        when it is a real boolean; a trial that never finished has neither.
        """
        task, observed = self._task, self._observed
        if task is None:
            return True
        self._task = None
        status = None
        allowed = None
        if observed is not None:
            if type(observed.execution_status) is str and (
                observed.execution_status in _EXECUTION_STATUSES
            ):
                status = observed.execution_status
            if type(observed.tools_within_allowlist) is bool:
                allowed = observed.tools_within_allowlist
        try:
            _write(
                self.recorder.withheld,
                task_id=task.task_id,
                variant=task.variant,
                repeat=self._repeat,
                reason=reason,
                execution_status=status,
                tools_within_allowlist=allowed,
            )
        except RecordWriteError:
            return False
        return True


def _plan(  # noqa: PLR0913 - the run's own facts, all keyword-only
    *,
    tasks: tuple[Task, ...],
    repeats: int,
    preflight: Preflight,
    specs: dict[str, FixtureSpec],
    protocol_hash: str,
    endpoint: str,
) -> RunPlan:
    """The frozen run-level facts, as plain values for the manifest."""
    return RunPlan(
        arm=ARM,
        task_ids=tuple(task.task_id for task in tasks),
        repeats=repeats,
        planned_trials=len(tasks) * repeats,
        planned_unanswerable_trials=sum(not task.answerable for task in tasks) * repeats,
        commit=preflight.commit,
        tree_clean=preflight.tree_clean,
        fixture_sha256=tuple(sorted({specs[_task_dir(task.subject)].sha256 for task in tasks})),
        protocol_sha256=protocol_hash,
        model_tag=preflight.model_tag,
        model_digest=preflight.model_digest,
        runtime_version=preflight.runtime_version,
        endpoint=endpoint,
        temperature=preflight.temperature,
        max_steps=preflight.max_steps,
        timeout_seconds=preflight.timeout_seconds,
        max_retries=preflight.max_retries,
    )


def _completed(records: list[dict[str, object]]) -> int:
    return sum(record["execution_status"] == COMPLETED for record in records)


def run_cohort(  # noqa: PLR0913, PLR0912, PLR0915 - the run's inputs, and one loop that closes every trial
    *,
    preflight: Preflight,
    client: OpenAI,
    cohort_id: str,
    observe_model: Callable[[], tuple[str, str]],
    recorder: Recorder,
    tasks: tuple[Task, ...] = TASKS,
    repeats: int = 3,
    root: Path = PROJECT,
    observe_revision: Callable[[], tuple[str, bool | str]] = _observe_revision,
    bank: Bank | None = None,
) -> CohortResult:
    """Run every task ``repeats`` times and return one record per trial.

    ``client`` has no default on purpose: this harness cannot reach a model
    server unless a caller hands it one, so no import, test or stray
    invocation can start a cohort. No cohort is authorized by anything yet --
    six security gates, a frozen threshold and an owner decision come first --
    and nothing here is a command-line entry point for that reason.

    ``observe_model`` returns ``(model_digest, runtime_version)`` as served now
    and has no default for the same reason. It is asked before the first request
    and after every trial; a trial that ends with a changed or unconfirmed model
    gets no record. A swap undone again within one trial goes unseen.

    ``bank`` is a verified local bank (see ``eval_bank.load_bank``) whose hash is
    :data:`FROZEN_BANK_SHA256`; any other bank is refused before the first request.
    That stops a bank loaded against another pin and a ``Bank`` built by hand with
    another hash. It does not stop a caller who writes the public hash into a
    hand-built ``Bank`` with other tasks or folders: nothing here re-reads the bank
    folder, and a folder's staged-copy hash is its own, not the bank's. A task that is
    not one of the frozen ``TASKS`` must be one of its tasks, and reads the one
    folder the bank holds for it: each folder is staged in a temporary root of its
    own, so a trial's workspace holds that task's files and nothing else, and the
    staged copy is re-hashed before every model request.

    ``recorder`` has no default either, so a run cannot write nothing by forgetting
    to say where. Its manifest is written before the first request, and a manifest
    that cannot be written means no request at all (``record_write_failed``); a run past its
    retention date still on disk is not that: ``ExpiredRunsError`` is raised, its message naming
    ``scripts/eval_retention.py``, because no run has started and the operator must act. Each
    trial writes a start line, then an accepted record or a ``withheld_trial``: a
    trial that ran but ended with a model, runtime or fixture change keeps its
    execution status there, so a policy violation is still counted. Ctrl-C or an
    unexpected exception writes an outcome and is raised again, its text unstored.
    ``records`` in the result is what was accepted and written. Use
    ``eval_records.DiscardingRecorder`` only where nothing should be kept.
    """
    specs = {FIXTURE.name: _frozen_spec(root), **_bank_specs(bank)}
    protocol_hash = _validate_cohort_inputs(
        cohort_id=cohort_id,
        tasks=tasks,
        repeats=repeats,
        preflight=preflight,
        specs=specs,
        bank=bank,
    )
    # The caller's preflight label is not evidence about the actual client.
    # Inspect the URL and network stack before the first possible model call.
    enforced_endpoint = validate_openai_client_endpoint(client)

    config = AgentConfig(
        model=preflight.model_tag,
        verbose=False,
        temperature=preflight.temperature,
        max_steps=preflight.max_steps,
        timeout=preflight.timeout_seconds,
        max_retries=preflight.max_retries,
    )
    # The manifest comes first. If it cannot be written nothing is staged and nothing asked.
    try:
        _write(
            recorder.begin,
            _plan(
                tasks=tasks,
                repeats=repeats,
                preflight=preflight,
                specs=specs,
                protocol_hash=protocol_hash,
                endpoint=enforced_endpoint,
            ),
        )
    except ExpiredRunsError:
        # Not a failed write: nothing is wrong with the disk, and the message names what to run.
        # No run exists yet and no request was sent, so the operator gets the refusal itself.
        raise
    except RecordWriteError:
        return CohortResult(
            records=(),
            config=config,
            started=0,
            completed=0,
            failed=0,
            stopped_on="record_write_failed",
        )

    records: list[dict[str, object]] = []
    stopped_on: str | None = None
    trial = _OpenTrial(recorder)

    previous = get_workspace()
    started = 0
    try:
        # Inside the try, so Ctrl-C while the first observation is read still gets an outcome.
        stopped_on = _revision_mismatch(preflight, observe_revision()) or _model_mismatch(
            preflight, observe_model
        )
        with _run_record_context(), ExitStack() as stack:
            try:
                used = sorted({_task_dir(task.subject) for task in tasks})
                staged = _stage_fixtures(stack, [specs[name] for name in used])
                # Every lookup resolves now, before the first request, so a bank that
                # cannot be graded stops the cohort here and not at the trial that
                # reaches the bad lookup.
                stopped_on = stopped_on or _oracle_mismatch(
                    tasks, lambda task: staged[_task_dir(task.subject)].root
                )
                for task in tasks:
                    entry = staged[_task_dir(task.subject)]
                    set_workspace(_open_workspace(entry))
                    for repeat in range(1, repeats + 1):
                        if stopped_on is not None:
                            break
                        _verify_staged(entry.root, entry.spec)
                        trial.start(task, repeat)
                        started += 1
                        observed = _run_trial(
                            task, config=config, client=client, root=entry.root, spec=entry.spec
                        )
                        trial.ran(observed)
                        _verify_staged(entry.root, entry.spec)
                        stopped_on = _model_mismatch(preflight, observe_model)
                        if stopped_on is not None:
                            if not trial.withhold(stopped_on):
                                stopped_on = "record_write_failed"
                            break
                        record = trial_record(
                            cohort_id=cohort_id,
                            task=task,
                            repeat=repeat,
                            preflight=preflight,
                            endpoint=enforced_endpoint,
                            fixture_hash=entry.spec.sha256,
                            protocol_hash=protocol_hash,
                            observed=observed,
                            bank=bank,
                        )
                        trial.accept(record)
                        records.append(record)
                        _verify_staged(entry.root, entry.spec)
                        # A disallowed call stops that trial and is never retried; a
                        # tool fault or a server error stops the cohort, which the run
                        # rules list among the conditions that make it incomplete. A
                        # refusal of the model's own input does not (proposal A v2).
                        if observed.execution_status in (TOOL_FAULT, AGENT_ERROR):
                            stopped_on = observed.execution_status
                            break
                if stopped_on is None:
                    for entry in staged.values():
                        _verify_staged(entry.root, entry.spec)
            except RecordWriteError:
                stopped_on = "record_write_failed"
            except TrialRecordSchemaError:
                stopped_on = "invalid_trial_record"
                if not trial.withhold(stopped_on):
                    stopped_on = "record_write_failed"
            except (FixtureDriftError, OSError, ValueError, UnicodeError):
                stopped_on = stopped_on or "fixture_drift"
                if not trial.withhold("fixture_drift"):
                    stopped_on = "record_write_failed"
            finally:
                set_workspace(previous)

        if stopped_on is None:
            stopped_on = _revision_mismatch(preflight, observe_revision())
        try:
            _write(
                recorder.finish,
                stopped_on=stopped_on,
                started=started,
                completed=_completed(records),
                failed=started - _completed(records),
            )
        except RecordWriteError:
            stopped_on = stopped_on or "record_write_failed"
    except BaseException as exc:
        # Ctrl-C or something nobody planned for: the finished lines stay, the outcome
        # says so, and the exception goes on its way. Its text is never written.
        reason = "interrupted" if isinstance(exc, KeyboardInterrupt) else "unexpected_error"
        with suppress(RecordWriteError):
            _write(
                recorder.finish,
                stopped_on=reason,
                started=started,
                completed=_completed(records),
                failed=started - _completed(records),
            )
        raise

    completed = _completed(records)
    return CohortResult(
        records=tuple(records),
        config=config,
        started=started,
        completed=completed,
        failed=started - completed,
        stopped_on=stopped_on,
    )
