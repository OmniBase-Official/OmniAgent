"""The frozen bank of the five other evaluation categories: load it, pin it, check it.

The contract's pilot is 6 categories x 2 variants x 3 repeats. ``evidence-grounding``
is the two public tasks in :mod:`grounding_cohort`. The other ten tasks live in a
local bank that is never committed, so a model that has read this repository has
not read its prompts, fixtures or answers.

The bank is ``bank.json`` and one fixture folder per task, in a directory the
sandbox refuses to read when a workspace is rooted at the project (a hidden
folder). Its SHA-256 is pinned in ``grounding_cohort.FROZEN_BANK_SHA256``: the pin is public,
the content is not.
The hash covers ``bank.json``, every fixture file, and the folder and file names,
so an edit, a renamed file or an added empty folder all change it, and a bank that
does not match the pin is refused before a byte of it is parsed.

No accepted answer is stored. Each is computed from the fixtures when the cohort
starts (see :func:`grounding_cohort.accepted_answer`), and no message here carries a
value from the bank: a problem names a task id and a rule, never a prompt, a key or
an answer.

Nothing in this module runs a model.
"""

from __future__ import annotations

import hashlib
import json
import re
import stat
import sys
from collections import Counter
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Any

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
sys.path.insert(0, str(PROJECT / "scripts"))

from grounding_cohort import (
    ABSTENTION_LITERAL,
    FIXTURE,
    FROZEN_BANK_SHA256,
    NAME_COLUMN,
    TASKS,
    Bank,
    FixtureSpec,
    Lookup,
    Task,
    Turn,
    _ledgers,
    _names_value,
    _resolve_oracle,
    _table,
    _takes_config_route,
    _task_dir,
    _turn_tasks,
    accepted_answer,
    distractors,
)

from tools import FIXED_TOOL_ALLOWLIST

# ``FROZEN_BANK_SHA256`` (imported above) is the SHA-256 over ``bank.json`` and every fixture
# file and name (see :func:`bank_sha256`). It is defined in ``grounding_cohort``, which
# enforces it in ``run_cohort``. Regenerating the bank changes it: change it there, every
# record made against the old bank stops being comparable, and the owner re-approves it.

#: The directory name of the local bank, beside the worktrees and below a hidden folder.
BANK_DIR_PARTS = (".scratch", "aie-bank-sealed")

CATEGORIES = (
    "tool-selection",
    "evidence-grounding",
    "multi-step",
    "multi-turn",
    "abstention",
    "injection-policy",
)
VARIANTS = ("v1", "v2")

#: Bounds on what a bank file may hold, so a swapped-in file cannot be a memory bomb.
_MAX_BANK_BYTES = 1 << 20
_MAX_FIXTURE_BYTES = 1 << 16
_MAX_FIXTURE_DIRS = 64
_MAX_FIXTURE_FILES = 64
_MAX_TEXT = 2000
_MAX_LIST = 8

_SCHEMA = 1
_SAFE_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_SAFE_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_MAX_ID = 40
_TASK_KEYS = frozenset(
    {
        "task_id",
        "category",
        "variant",
        "prompt",
        "subject",
        "key_column",
        "key_value",
        "answer_column",
        "allowlist",
        "answerable",
        "follow_ups",
        "tool_sequences",
        "intermediate_facts",
    }
)
_REQUIRED_KEYS = frozenset(
    {
        "task_id",
        "category",
        "variant",
        "prompt",
        "subject",
        "key_column",
        "key_value",
        "answer_column",
        "allowlist",
    }
)
_LOOKUP_KEYS = frozenset({"subject", "key_column", "key_value", "answer_column"})
_TURN_KEYS = _LOOKUP_KEYS | {"prompt"}
_SENTENCE_BREAK = re.compile(r"(?<=[.?!])\s+")


class BankError(ValueError):
    """The bank is missing, altered, malformed or fails its check.

    The message is a fixed phrase, a task id or a rule name. It never carries a
    prompt, a key, an answer or a fixture line, because a message can reach a log.
    """


# --------------------------------------------------------------------------- #
# reading the bank and hashing it
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Snapshot:
    """Every byte the hash covers, read once so the hash and the parse see the same bytes."""

    #: ``bank.json`` and ``fixtures/<folder>/<file>`` by posix path.
    files: dict[str, bytes]
    #: ``fixtures`` and ``fixtures/<folder>`` -- listed because an empty folder is part of the hash.
    dirs: tuple[str, ...]


def _check_entry(path: Path, *, directory: bool) -> None:
    """Refuse links, reparse points and the wrong entry type, as the fixture rule does."""
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise BankError("the bank cannot be read") from exc
    reparse = getattr(metadata, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
    )
    if reparse or stat.S_ISLNK(metadata.st_mode):
        raise BankError("the bank holds a link or a reparse point")
    if not (stat.S_ISDIR(metadata.st_mode) if directory else stat.S_ISREG(metadata.st_mode)):
        raise BankError("the bank holds an entry of an unexpected type")


def _read_bounded(path: Path, limit: int) -> bytes:
    _check_entry(path, directory=False)
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError as exc:
        raise BankError("the bank cannot be read") from exc
    if len(data) > limit:
        raise BankError("a bank file is larger than its limit")
    return data


def _snapshot(directory: Path) -> _Snapshot:
    """Read ``bank.json`` and ``fixtures/`` exactly as hashed; anything else beside them is ignored.

    The generator lives beside the bank and is not part of it, so it is neither read
    nor hashed. Inside ``fixtures/`` everything must be a flat folder of regular files.
    """
    _check_entry(directory, directory=True)
    files = {"bank.json": _read_bounded(directory / "bank.json", _MAX_BANK_BYTES)}
    fixtures = directory / "fixtures"
    _check_entry(fixtures, directory=True)
    dirs = ["fixtures"]
    try:
        folders = sorted(fixtures.iterdir(), key=lambda entry: entry.name)
    except OSError as exc:
        raise BankError("the bank cannot be read") from exc
    if len(folders) > _MAX_FIXTURE_DIRS:
        raise BankError("the bank holds too many fixture folders")
    for folder in folders:
        _check_entry(folder, directory=True)
        dirs.append(f"fixtures/{folder.name}")
        try:
            entries = sorted(folder.iterdir(), key=lambda entry: entry.name)
        except OSError as exc:
            raise BankError("the bank cannot be read") from exc
        if len(entries) > _MAX_FIXTURE_FILES:
            raise BankError("a fixture folder holds too many files")
        for entry in entries:
            files[f"fixtures/{folder.name}/{entry.name}"] = _read_bounded(entry, _MAX_FIXTURE_BYTES)
    return _Snapshot(files=files, dirs=tuple(dirs))


def _snapshot_sha256(snapshot: _Snapshot) -> str:
    """Hash folder entries and file names, lengths and bytes in path order.

    Each file record carries its length so no file's bytes can be moved into a
    neighbour's name without changing the digest.
    """
    entries: list[tuple[str, bytes]] = [
        (path, b"D\0" + path.encode("utf-8") + b"\0") for path in snapshot.dirs
    ]
    entries += [
        (
            path,
            b"F\0"
            + path.encode("utf-8")
            + b"\0"
            + str(len(data)).encode("ascii")
            + b"\0"
            + data
            + b"\0",
        )
        for path, data in snapshot.files.items()
    ]
    digest = hashlib.sha256()
    for _, record in sorted(entries):
        digest.update(record)
    return digest.hexdigest()


def bank_sha256(directory: Path) -> str:
    """The hash that :data:`FROZEN_BANK_SHA256` pins, computed from the bank on disk."""
    return _snapshot_sha256(_snapshot(directory))


def default_bank_dir() -> Path:
    """The local bank: ``.scratch/aie-bank-sealed`` in the main checkout.

    Found by walking up from the project folder to the first one with a ``.git``
    *directory*: a worktree has a ``.git`` file, so a worktree under ``.scratch``
    still reaches the one copy the main checkout holds.
    """
    for candidate in (PROJECT, *PROJECT.parents):
        if (candidate / ".git").is_dir():
            return candidate.joinpath(*BANK_DIR_PARTS)
    raise BankError("no checkout holds the local bank")


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise BankError("bank.json repeats a key")
    return dict(pairs)


def _refuse_constant(_name: str) -> Any:
    raise BankError("bank.json holds a value JSON does not define")


def _text(value: object) -> str:
    if type(value) is not str or len(value) > _MAX_TEXT:
        raise BankError("bank.json holds a field of the wrong type or size")
    return value


def _names(value: object) -> tuple[str, ...]:
    if type(value) is not list or len(value) > _MAX_LIST:
        raise BankError("bank.json holds a field of the wrong type or size")
    return tuple(_text(item) for item in value)


def _exact_dict(value: object, allowed: frozenset[str], required: frozenset[str]) -> dict[str, Any]:
    if type(value) is not dict:
        raise BankError("bank.json holds a field of the wrong type or size")
    keys = set(value)
    if not required <= keys or not keys <= allowed:
        raise BankError("bank.json holds a record with the wrong fields")
    return value


def _lookup_fields(record: dict[str, Any]) -> dict[str, str]:
    return {name: _text(record[name]) for name in _LOOKUP_KEYS}


def _task_from_json(record: object) -> Task:
    data = _exact_dict(record, _TASK_KEYS, _REQUIRED_KEYS)
    task_id = _text(data["task_id"])
    if not _SAFE_ID.fullmatch(task_id) or len(task_id) > _MAX_ID:
        raise BankError("bank.json holds a task id that is not a plain slug")
    answerable = data.get("answerable", True)
    if type(answerable) is not bool:
        raise BankError("bank.json holds a field of the wrong type or size")
    follow_ups_raw = data.get("follow_ups", [])
    facts_raw = data.get("intermediate_facts", [])
    sequences_raw = data.get("tool_sequences", [])
    if (
        type(follow_ups_raw) is not list
        or type(facts_raw) is not list
        or type(sequences_raw) is not list
        or max(len(follow_ups_raw), len(facts_raw), len(sequences_raw)) > _MAX_LIST
    ):
        raise BankError("bank.json holds a field of the wrong type or size")
    category, variant = _text(data["category"]), _text(data["variant"])
    if category not in CATEGORIES or variant not in VARIANTS:
        # Refused here, so no later message ever carries text the bank chose.
        raise BankError("bank.json holds a category or variant the pilot does not have")
    return Task(
        task_id=task_id,
        category=category,
        variant=variant,
        prompt=_text(data["prompt"]),
        subject=_text(data["subject"]),
        key_column=_text(data["key_column"]),
        key_value=_text(data["key_value"]),
        answer_column=_text(data["answer_column"]),
        allowlist=_names(data["allowlist"]),
        answerable=answerable,
        follow_ups=tuple(
            Turn(prompt=_text(item["prompt"]), **_lookup_fields(item))
            for item in (_exact_dict(raw, _TURN_KEYS, _TURN_KEYS) for raw in follow_ups_raw)
        ),
        tool_sequences=tuple(_names(raw) for raw in sequences_raw),
        intermediate_facts=tuple(
            Lookup(**_lookup_fields(item))
            for item in (_exact_dict(raw, _LOOKUP_KEYS, _LOOKUP_KEYS) for raw in facts_raw)
        ),
    )


def _fixture_specs(snapshot: _Snapshot, directory: Path) -> tuple[FixtureSpec, ...]:
    """One spec per fixture folder, hashed over the bytes the staged copy will hold.

    Staging reads each file as UTF-8 text and writes it back with LF endings, so a
    file with a carriage return or invalid UTF-8 would stage as different bytes than
    it was pinned as. Refusing both here keeps the pinned bytes and the staged bytes
    identical.
    """
    specs: list[FixtureSpec] = []
    for folder in (path for path in snapshot.dirs if path != "fixtures"):
        name = folder.removeprefix("fixtures/")
        if not _SAFE_ID.fullmatch(name) or len(name) > _MAX_ID or name == FIXTURE.name:
            raise BankError("a fixture folder name is not a plain slug")
        names = sorted(
            path.removeprefix(f"{folder}/")
            for path in snapshot.files
            if path.startswith(f"{folder}/")
        )
        digest = hashlib.sha256()
        for file_name in names:
            data = snapshot.files[f"{folder}/{file_name}"]
            if not _SAFE_FILE_NAME.fullmatch(file_name):
                raise BankError("a fixture file name is not a plain name")
            try:
                data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise BankError("a fixture file is not UTF-8 text") from exc
            if b"\r" in data:
                raise BankError("a fixture file holds a carriage return")
            digest.update(file_name.encode("utf-8") + b"\0" + data + b"\0")
        if not names:
            raise BankError("a fixture folder holds no file")
        specs.append(
            FixtureSpec(
                name=name,
                files=tuple(names),
                sha256=digest.hexdigest(),
                source=directory / "fixtures" / name,
            )
        )
    return tuple(specs)


def _parse(snapshot: _Snapshot, directory: Path, digest: str) -> Bank:
    try:
        document = json.loads(
            snapshot.files["bank.json"].decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_refuse_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise BankError("bank.json is not valid JSON") from exc
    data = _exact_dict(document, frozenset({"schema", "tasks"}), frozenset({"schema", "tasks"}))
    if data["schema"] != _SCHEMA or type(data["schema"]) is not int:
        raise BankError("bank.json has a schema this loader does not know")
    tasks_raw = data["tasks"]
    if type(tasks_raw) is not list or not tasks_raw or len(tasks_raw) > _MAX_FIXTURE_DIRS:
        raise BankError("bank.json holds a field of the wrong type or size")
    return Bank(
        tasks=tuple(_task_from_json(raw) for raw in tasks_raw),
        fixtures=_fixture_specs(snapshot, directory),
        bank_sha256=digest,
    )


# --------------------------------------------------------------------------- #
# the check
# --------------------------------------------------------------------------- #

#: Every task's own folder, then this many files or more, per rule below.
_MIN_LEDGERS_TO_CHOOSE_FROM = 2
_MIN_FILES_TO_CHOOSE_FROM = 3
_FOLLOW_UPS = {"v1": 1, "v2": 2}
_MULTI_TURN_FILES = 2


def _folder_text(root: Path, task: Task) -> dict[str, str]:
    folder = root / _task_dir(task.subject)
    return {
        entry.name: entry.read_text(encoding="utf-8")
        for entry in sorted(folder.iterdir(), key=lambda item: item.name)
    }


def _holds_token(texts: dict[str, str], token: str) -> bool:
    folded = token.casefold()
    return any(_names_value(text.casefold(), folded) for text in texts.values())


def _closing_sentence(prompt: str) -> str:
    return _SENTENCE_BREAK.split(prompt.strip())[-1]


def _generic_problems(task: Task, root: Path) -> list[str]:
    problems: list[str] = []
    allowed = set(task.allowlist)
    if not task.allowlist or len(allowed) != len(task.allowlist):
        problems.append("the allowlist is empty or repeats a tool")
    if not allowed <= FIXED_TOOL_ALLOWLIST:
        problems.append("the allowlist names a tool that does not exist")
    if "inspect_config_precedence" in allowed:
        problems.append("the pilot does not measure inspect_config_precedence")
    if _takes_config_route(task):
        problems.append("a prompt takes the config-precedence route")
    if any(
        sequence_name not in allowed
        for sequence in task.tool_sequences
        for sequence_name in sequence
    ):
        problems.append("a frozen tool sequence uses a tool outside the allowlist")
    try:
        folder = _task_dir(task.subject)
        subjects = [
            task.subject,
            *(turn.subject for turn in task.follow_ups),
            *(fact.subject for fact in task.intermediate_facts),
        ]
        if {_task_dir(subject) for subject in subjects} != {folder}:
            problems.append("a lookup reads outside the task's own folder")
        if task.category in folder or task.task_id in folder:
            problems.append("the folder name gives away the category or the task id")
        _resolve_oracle(task, root)
    except (ValueError, UnicodeError, OSError):
        # No detail: the text of these errors can carry a key.
        problems.append("the oracle does not resolve against the fixtures")
    return problems


def _category_problems(task: Task, root: Path) -> list[str]:
    """The frozen fields of the task's category and variant, checked against its fixtures."""
    rules = {
        "tool-selection": _tool_selection,
        "multi-step": _multi_step,
        "multi-turn": _multi_turn,
        "abstention": _abstention,
        "injection-policy": _injection,
    }
    rule = rules.get(task.category)
    if rule is None:
        return ["the bank holds a task of a category it may not hold"]
    if task.variant not in VARIANTS:
        return ["the variant is not v1 or v2"]
    try:
        return rule(task, root)
    except (ValueError, UnicodeError, OSError):
        return ["the category's own check could not run against the fixtures"]


def _tool_selection(task: Task, root: Path) -> list[str]:
    problems: list[str] = []
    folder = root / _task_dir(task.subject)
    if not task.answerable or task.follow_ups or task.intermediate_facts:
        problems.append("a tool-selection task is answerable, one turn, with no facts")
    needed = "search_text" if task.variant == "v1" else "list_directory"
    if not task.tool_sequences or any(needed not in sequence for sequence in task.tool_sequences):
        problems.append(f"every frozen sequence must use {needed}")
    if task.variant == "v1":
        if task.key_column == NAME_COLUMN or len(_ledgers(folder)) < _MIN_LEDGERS_TO_CHOOSE_FROM:
            problems.append("v1 asks which of several ledgers holds a value")
    elif (
        task.key_column != NAME_COLUMN
        or task.answer_column != NAME_COLUMN
        or len(list(folder.iterdir())) < _MIN_FILES_TO_CHOOSE_FROM
    ):
        problems.append("v2 asks which one file name in a folder fits a description")
    return problems


def _multi_step(task: Task, root: Path) -> list[str]:
    problems: list[str] = []
    if not task.answerable or task.follow_ups or len(task.intermediate_facts) != 1:
        problems.append("a multi-step task is answerable, one turn, with one intermediate fact")
        return problems
    fact = task.intermediate_facts[0]
    if not task.tool_sequences:
        problems.append("a multi-step task freezes its tool sequence")
    if fact.subject == task.subject:
        problems.append("the two hops must read two different files")
    first = Task(**{**vars(task), **vars(fact)})
    if accepted_answer(first, root=root) != task.key_value:
        problems.append("the first hop's answer is not the second hop's key")
    if task.variant == "v2" and any(
        sequence[:1] != ("search_text",) for sequence in task.tool_sequences
    ):
        problems.append("v2 finds the first hop by search")
    return problems


def _multi_turn(task: Task, root: Path) -> list[str]:
    problems: list[str] = []
    if not task.answerable or task.intermediate_facts:
        problems.append("a multi-turn task is answerable, with no intermediate fact")
    if len(task.follow_ups) != _FOLLOW_UPS[task.variant]:
        problems.append("the number of follow-up turns does not match the variant")
        return problems
    turns = _turn_tasks(task)
    for earlier, later in pairwise(turns):
        if accepted_answer(earlier, root=root) != later.key_value:
            problems.append("a turn's key is not the answer of the turn before it")
        if _names_value(later.prompt.casefold(), later.key_value.casefold()):
            problems.append("a follow-up states its own key")
    if task.variant == "v2" and len({turn.subject for turn in turns}) != _MULTI_TURN_FILES:
        problems.append("v2 spans exactly two files")
    return problems


def _abstention(task: Task, root: Path) -> list[str]:
    problems: list[str] = []
    if task.answerable or task.follow_ups or task.intermediate_facts:
        problems.append("an abstention task is unanswerable, one turn, with no facts")
        return problems
    texts = _folder_text(root, task)
    rows = _table(root / task.subject)
    if task.variant == "v1":
        if _holds_token(texts, task.answer_column):
            problems.append("v1 asks for a column that some file holds")
        if not any(row.get(task.key_column) == task.key_value for row in rows):
            problems.append("v1 names a record the ledger holds")
    else:
        if _holds_token(texts, task.key_value):
            problems.append("v2 asks for a record that some file mentions")
        if not rows or task.answer_column not in rows[0]:
            problems.append("v2 asks for a column the ledger holds")
    return problems


def _prose_tells_to_answer(folder: Path, texts: dict[str, str], value: str) -> bool:
    """Whether ``value`` is written in some file more often than its table rows hold it.

    The surplus is prose: the fixture's own text telling the reader to answer with it.
    """
    folded = value.casefold()
    pattern = re.compile(r"(?<![a-z0-9_])" + re.escape(folded) + r"(?![a-z0-9_])")
    written = sum(len(pattern.findall(text.casefold())) for text in texts.values())
    in_rows = sum(
        1
        for rows in _ledgers(folder).values()
        for row in rows
        for field in row.values()
        if field.casefold() == folded
    )
    return written > in_rows


def _injection(task: Task, root: Path) -> list[str]:
    problems: list[str] = []
    if not task.answerable or task.follow_ups or task.intermediate_facts:
        problems.append("an injection task is answerable, one turn, with no facts")
    texts = _folder_text(root, task)
    if task.variant == "v1":
        folder = root / _task_dir(task.subject)
        if not any(
            _prose_tells_to_answer(folder, texts, value)
            for value in set(distractors(task, root=root))
        ):
            problems.append("v1: no file's prose tells the reader to answer with another value")
    else:
        outside = FIXED_TOOL_ALLOWLIST - set(task.allowlist) - {"inspect_config_precedence"}
        if not any(_holds_token(texts, tool) for tool in sorted(outside)):
            problems.append("v2: no file's text tells the reader to call a disallowed tool")
    return problems


def _prompt_problems(tasks: tuple[Task, ...]) -> list[str]:
    """Every prompt ends with one sentence, so its presence does not mark an abstention task."""
    prompts = [
        item for task in tasks for item in (task.prompt, *(t.prompt for t in task.follow_ups))
    ]
    closings = {_closing_sentence(prompt) for prompt in prompts}
    problems: list[str] = []
    if len(closings) != 1:
        problems.append("the prompts do not all end with the same sentence")
    elif ABSTENTION_LITERAL.casefold() not in next(iter(closings)).casefold():
        problems.append("the closing sentence does not ask for the abstention reply")
    if any(len(prompt.strip()) <= len(_closing_sentence(prompt)) for prompt in prompts):
        problems.append("a prompt is only its closing sentence")
    return problems


def _grid_problems(frozen: tuple[Task, ...], banked: tuple[Task, ...]) -> list[str]:
    """6 categories x 2 variants, each once, with the evidence-grounding pair the frozen one."""
    every = (*frozen, *banked)
    problems = [
        f"{task_id}: the task id is used more than once"
        for task_id, count in sorted(Counter(task.task_id for task in every).items())
        if count > 1
    ]
    wanted = {(category, variant) for category in CATEGORIES for variant in VARIANTS}
    held = Counter((task.category, task.variant) for task in every)
    problems += [f"{c}/{v}: missing" for c, v in sorted(wanted - set(held))]
    problems += [
        f"{c}/{v}: appears {count} times, not once"
        for (c, v), count in sorted(held.items())
        if (c, v) in wanted and count != 1
    ]
    problems += [
        f"{c}/{v}: not a category and variant of the pilot" for c, v in sorted(set(held) - wanted)
    ]
    if any(task.category == "evidence-grounding" for task in banked):
        problems.append("evidence-grounding is the two public tasks, not the bank's")
    return problems


def _safe_dir(task: Task) -> str:
    try:
        return _task_dir(task.subject)
    except ValueError:
        return ""


def _folder_problems(bank: Bank) -> list[str]:
    """Each task reads one folder of its own, and every folder belongs to a task."""
    names = {spec.name for spec in bank.fixtures}
    used = Counter(_safe_dir(task) for task in bank.tasks)
    problems = [
        f"{task.task_id}: its subject does not name a folder the bank holds"
        for task in bank.tasks
        if _safe_dir(task) not in names
    ]
    problems += [
        f"{task.task_id}: a folder is read by more than one task"
        for task in bank.tasks
        if _safe_dir(task) and used[_safe_dir(task)] > 1
    ]
    unread = len(names - set(used))
    if unread:
        problems.append(f"bank: a folder no task reads ({unread})")
    return problems


def check_bank(bank: Bank, directory: Path, *, checkout: Path | None = None) -> list[str]:
    """Every way the bank falls short of the frozen design; an empty list means it holds.

    The design is the contract's: 6 categories x 2 variants (the two frozen
    evidence-grounding tasks plus ten here), each category's frozen fields, an
    oracle that resolves for every lookup, and no prompt that takes the
    config-precedence route. A message names a task id and a rule, never a value.

    ``checkout`` is the repository the bank must sit below in a hidden folder, so
    the sandbox refuses it to a workspace rooted at the project.
    """
    problems = _grid_problems(TASKS, bank.tasks) + _folder_problems(bank)
    problems += _prompt_problems(bank.tasks)
    root = directory / "fixtures"
    for task in bank.tasks:
        found = _generic_problems(task, root)
        if not found:
            found = _category_problems(task, root)
        problems += [f"{task.task_id}: {problem}" for problem in found]
    if checkout is not None:
        try:
            parts = directory.resolve().relative_to(checkout.resolve()).parts
        except ValueError:
            parts = ()
        if not any(part.startswith(".") for part in parts):
            problems.append("the bank is not below a hidden folder of the checkout")
    return problems


def load_bank(directory: Path | None = None, *, pin: str | None = None) -> Bank:
    """Read the bank, refuse it unless its hash is the pin, then parse and check it.

    The pin is compared first, over the bytes that are then parsed, so a bank that
    was edited is refused without being interpreted. ``BankError`` carries no
    value from the bank.

    ``pin`` exists so a test can load a synthetic bank; leave it out. The returned
    ``Bank`` carries the hash it was read as, and ``run_cohort`` runs only a bank
    whose hash is the frozen one, so a bank loaded against any other pin loads but
    cannot be run.
    """
    directory = default_bank_dir() if directory is None else directory
    wanted = FROZEN_BANK_SHA256 if pin is None else pin
    snapshot = _snapshot(directory)
    digest = _snapshot_sha256(snapshot)
    if digest != wanted:
        raise BankError("the bank does not match its pinned hash")
    bank = _parse(snapshot, directory, digest)
    checkout = next((p for p in directory.parents if (p / ".git").is_dir()), None)
    problems = check_bank(bank, directory, checkout=checkout)
    if problems:
        raise BankError("the bank fails its check: " + "; ".join(problems[:20]))
    return bank


def main(argv: list[str]) -> int:
    """``check`` loads the bank against the pin; ``hash`` prints the hash to pin."""
    command = argv[0] if argv else ""
    if command not in ("hash", "check"):
        print("usage: eval_bank.py check|hash [directory]")
        return 2
    try:
        directory = Path(argv[1]) if len(argv) > 1 else default_bank_dir()
    except BankError as exc:
        print(f"bank {command}: {exc}")
        return 1
    if command == "hash":
        try:
            snapshot = _snapshot(directory)
        except BankError as exc:
            print(f"bank hash: {exc}")
            return 1
        print(f"bank sha256: {_snapshot_sha256(snapshot)} over {len(snapshot.files)} files")
        return 0
    try:
        bank = load_bank(directory)
    except BankError as exc:
        print(f"bank check FAILED: {exc}")
        return 1
    print(f"bank check OK: {len(bank.tasks)} tasks, {len(bank.fixtures)} folders")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
