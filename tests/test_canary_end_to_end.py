"""End-to-end canary test: nothing a run is given or reads reaches an operational sink.

The existing canary tests each hold one component to account (the formatter, the
telemetry schema, one event, one error message, the record writer). This one runs the
real command line (``main.main``), which resolves the real settings layers, builds the
real agent, and drives the real loop, dispatcher, sandbox and read-only tools. Only the
model is scripted: a fake client from ``tests.fakes`` hands back five replies. No model,
no Ollama and no network are involved, so no evaluation lock is needed.

What goes in (each role has its own unique canary, so a failure names what leaked):

* ``SYSTEMPROMPT``  a line added to the system prompt template;
* ``USERPROMPT``    the question given to ``--ask``;
* ``THOUGHT``       the model's own reasoning text in a reply;
* ``ARGUMENT``      the raw argument of a real ``read_file`` call (a file name);
* ``QUERY``         the raw argument of a real ``search_text`` call;
* ``IGNOREDACTION`` a second ``Action:`` name in one reply, which the loop ignores;
* ``FILECONTENT``   the contents of a real file the model reads;
* ``ERRORTEXT``     the text of a real tool error: a real file removed between two steps;
* ``CRASHTEXT``     the text of a real tool crash: a real file removed while ``read_file``
  is running, so the real ``stat`` raises past the tool's own handlers into the
  dispatcher's catch-all (``tool.crashed``);
* ``ANSWER``        the model's final answer;
* ``ENVKEY`` / ``CFGKEY``  a fake API key in the environment and in the TOML config file;
* ``ENVOTHER``      a fake secret in the environment that the agent never reads.

Where it must not go, byte for byte (the sinks):

* ``stderr``       the JSON-lines console handler (``--log-console --log-level DEBUG``)
                   and anything else written to file descriptor 2;
* ``log-records``  every record handed to the ``omniagent`` loggers, before any formatter
                   (message, arguments, extra fields, exception text, traceback);
* ``root-logger``  every record of every other logger, so one reaching the root;
* ``new-files``    any file created or changed anywhere under the test's temporary
                   directory, which holds the working directory and the workspace;
                   the code supports no persistent log file (``--log-file`` is
                   refused), so any new file is a leak by construction;
* ``stdout``       what the CLI prints. The final answer is printed there on purpose, so
                   ``ANSWER`` is allowed. With ``--verbose`` the CLI also prints the
                   Thought / Action / Action Input / Observation trace for the person at
                   the terminal, so the roles that trace shows are allowed too. The
                   system prompt, the question and every secret never are.

Forms checked for every canary in every sink: the exact bytes; lower-case; upper-case;
JSON-escaped (``\\u00e9``); Python-escaped (``\\xe9``); UTF-16-LE; Latin-1; the first 14
and the last 14 characters (a truncated copy). The canaries contain a non-ASCII
character so that the escaped and re-encoded forms differ from the exact one.

Not an operational sink, so not asserted on: the model request (the model is meant to
see the prompt and the observations), the final answer the agent returns, and the
agent's in-memory history and trace.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

import agent as agent_module
import main as cli
import observability as obs
from agent import AgentConfig
from sandbox import Workspace
from tests.fakes import FakeOpenAI
from tests.records_support import make_repo, records_root
from tests.test_cohort_records import _recorder, _run
from tests.test_grounding_cohort import _answer_step

_HEAD = 14
_TAIL = 14


@dataclass(frozen=True)
class Canary:
    role: str
    text: str

    def forms(self) -> dict[str, bytes]:
        text = self.text
        return {
            "exact": text.encode("utf-8"),
            "lower": text.lower().encode("utf-8"),
            "upper": text.upper().encode("utf-8"),
            "json-escaped": json.dumps(text)[1:-1].encode("ascii"),
            "ascii-escaped": ascii(text)[1:-1].encode("ascii"),
            "utf-16": text.encode("utf-16-le"),
            "latin-1": text.encode("latin-1"),
            "head": text[:_HEAD].encode("utf-8"),
            "tail": text[-_TAIL:].encode("utf-8"),
        }


def _canary(role: str) -> Canary:
    digest = hashlib.sha256(role.encode("ascii")).hexdigest()
    return Canary(role, f"Zq{digest[:6]}-{role}-\u00e9-{digest[6:12]}")


ROLES = (
    "SYSTEMPROMPT",
    "USERPROMPT",
    "THOUGHT",
    "ARGUMENT",
    "QUERY",
    "IGNOREDACTION",
    "FILECONTENT",
    "ERRORTEXT",
    "CRASHTEXT",
    "ANSWER",
    "ENVKEY",
    "CFGKEY",
    "ENVOTHER",
)
CANARIES = {role: _canary(role) for role in ROLES}


def _text(role: str) -> str:
    return CANARIES[role].text


def leaks_in(data: bytes, allowed: frozenset[str] = frozenset()) -> list[str]:
    """``role/form`` for every canary form found in ``data``; never the bytes themselves."""
    found: list[str] = []
    for canary in CANARIES.values():
        if canary.role in allowed:
            continue
        for form, needle in canary.forms().items():
            if needle in data:
                found.append(f"{canary.role}/{form}")
    return found


# The roles each sink may legitimately carry. Everything else must be absent.
_NOTHING: frozenset[str] = frozenset()
_STDOUT_QUIET = frozenset({"ANSWER"})
_STDOUT_VERBOSE = frozenset(
    {"ANSWER", "THOUGHT", "ARGUMENT", "QUERY", "FILECONTENT", "ERRORTEXT", "CRASHTEXT"}
)


# --------------------------------------------------------------------------- #
# the detector itself
# --------------------------------------------------------------------------- #


def test_the_forms_that_are_checked_are_the_ones_the_docstring_names() -> None:
    assert set(CANARIES["ANSWER"].forms()) == {
        "exact",
        "lower",
        "upper",
        "json-escaped",
        "ascii-escaped",
        "utf-16",
        "latin-1",
        "head",
        "tail",
    }


@pytest.mark.parametrize("role", ROLES)
def test_the_detector_finds_every_form_of_every_canary(role: str) -> None:
    for form, needle in CANARIES[role].forms().items():
        assert f"{role}/{form}" in leaks_in(b"before " + needle + b" after"), form


def test_the_detector_ignores_an_allowed_role_and_clean_data() -> None:
    answer = CANARIES["ANSWER"].forms()["exact"]

    assert leaks_in(answer, frozenset({"ANSWER"})) == []
    assert leaks_in(b'{"event": "agent.turn.end", "status": "completed"}') == []


def test_every_canary_is_distinct_and_no_form_is_inside_another() -> None:
    forms = [
        (role, form, needle) for role, c in CANARIES.items() for form, needle in c.forms().items()
    ]
    assert len(set(map(_text, ROLES))) == len(ROLES)
    for role, form, needle in forms:
        for other_role, other_form, other in forms:
            if role != other_role:
                assert needle not in other, f"{role}/{form} is inside {other_role}/{other_form}"


# --------------------------------------------------------------------------- #
# the sinks
# --------------------------------------------------------------------------- #


class _Tap(logging.Handler):
    """Keeps everything a handler could be given about a record, as one text."""

    def __init__(self) -> None:
        super().__init__(level=logging.NOTSET)
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        parts = [
            record.name,
            record.getMessage(),
            repr(sorted(record.__dict__.items(), key=lambda item: item[0])),
        ]
        if record.exc_info:
            parts.extend(traceback.format_exception(*record.exc_info))
        if record.exc_text:
            parts.append(record.exc_text)
        self.records.append("\n".join(parts))

    def data(self) -> bytes:
        return "\n".join(self.records).encode("utf-8")


def _tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@dataclass
class CliRun:
    exit_code: int
    stdout: bytes
    stderr: bytes
    log_records: bytes
    root_records: bytes
    created_or_changed: dict[str, bytes]
    removed: set[str]
    events: list[str]
    statuses: list[str]
    requests: str
    api_keys: list[str]
    vanished: set[str]


def _as_bytes(files: dict[str, bytes]) -> bytes:
    """Every path and every byte of the given files, as one blob."""
    return b"\n".join(path.encode("utf-8") + b"\n" + content for path, content in files.items())


def _events(stderr: bytes) -> tuple[list[str], list[str]]:
    """Event names and tool-result statuses, read from the flat JSON objects in stderr.

    Found by shape rather than by line, so one stray write that glues itself onto a log
    line cannot hide the events (the leak check, not this, must report that write).
    """
    names: list[str] = []
    statuses: list[str] = []
    for found in re.finditer(r"\{[^{}\n]*\}", stderr.decode("utf-8", errors="replace")):
        try:
            record = json.loads(found.group())
        except ValueError:
            continue
        names.append(str(record.get("event")))
        if record.get("event") == "agent.tool.result":
            statuses.append(str(record.get("status")))
    return names, statuses


@contextmanager
def _isolated_logging(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[_Tap, _Tap]]:
    """Reset the agent's logging, and tap it right after ``main`` configures it."""
    obs.reset()
    inside, outside = _Tap(), _Tap()
    real_configure = obs.configure

    def configure_then_tap(**kwargs: Any) -> str:
        session = real_configure(**kwargs)
        logger = obs.get_logger()
        if inside not in logger.handlers:
            logger.addHandler(inside)
        return session

    monkeypatch.setattr(obs, "configure", configure_then_tap)
    root = logging.getLogger()
    previous_level = root.level
    root.addHandler(outside)
    root.setLevel(logging.DEBUG)
    try:
        yield inside, outside
    finally:
        root.removeHandler(outside)
        root.setLevel(previous_level)
        obs.reset()


def _run_the_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfdbinary: pytest.CaptureFixture[bytes],
    *,
    verbose: bool,
    key_layer: str,
) -> CliRun:
    base = tmp_path / "case"
    workspace = base / "workspace"
    cwd = base / "cwd"
    workspace.mkdir(parents=True)
    cwd.mkdir()
    notes = f"notes-{_text('ARGUMENT')}.txt"
    vanishing = f"vanish-{_text('ERRORTEXT')}.txt"
    crashing = f"crash-{_text('CRASHTEXT')}.txt"
    (workspace / notes).write_text(
        f"first line\n{_text('FILECONTENT')}\nlast line\n", encoding="utf-8"
    )
    (workspace / vanishing).write_text("removed before it is read\n", encoding="utf-8")
    (workspace / crashing).write_text("removed while it is read\n", encoding="utf-8")
    config_file = cwd / "omniagent.toml"
    config_file.write_text(f'[defaults]\napi_key = "{_text("CFGKEY")}"\n', encoding="utf-8")

    for name in [name for name in os.environ if name.startswith("OMNIAGENT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("SERVICE_TOKEN_NOT_READ_BY_THE_AGENT", _text("ENVOTHER"))
    if key_layer == "environment":
        monkeypatch.setenv("OMNIAGENT_API_KEY", _text("ENVKEY"))
    monkeypatch.chdir(cwd)

    monkeypatch.setattr(
        agent_module,
        "SYSTEM_PROMPT_TEMPLATE",
        agent_module.SYSTEM_PROMPT_TEMPLATE + f"\nHouse rule: {_text('SYSTEMPROMPT')}\n",
    )
    search = json.dumps({"query": _text("QUERY"), "path": "."})
    replies = [
        f"Thought: {_text('THOUGHT')}\nAction: read_file\nAction Input: {notes}",
        (
            f"Thought: look further\nAction: search_text\nAction Input: {search}\n"
            f"Action: {_text('IGNOREDACTION')}"
        ),
        f"Thought: read it\nAction: read_file\nAction Input: {vanishing}",
        f"Thought: once more\nAction: read_file\nAction Input: {crashing}",
        f"Thought: done\nFinal Answer: {_text('ANSWER')}",
    ]
    fake = FakeOpenAI(replies=replies)
    vanished: set[str] = set()

    def remove_before_the_third_reply() -> None:
        if len(fake.calls) == 3:
            (workspace / vanishing).unlink()
            vanished.add(vanishing)

    fake.completions.on_create = remove_before_the_third_reply

    original_read_text = Workspace.read_text

    def read_then_lose_the_file(self: Workspace, candidate: str) -> str:
        text = original_read_text(self, candidate)
        if candidate == crashing:
            (workspace / crashing).unlink()
            vanished.add(crashing)
        return text

    monkeypatch.setattr(Workspace, "read_text", read_then_lose_the_file)

    api_keys: list[str] = []

    def build_client(config: AgentConfig) -> Any:
        api_keys.append(config.api_key)
        return fake.as_client()

    monkeypatch.setattr(agent_module, "build_openai_client", build_client)

    before = _tree(tmp_path)
    argv = [
        "--ask",
        f"Please check the notes. {_text('USERPROMPT')}",
        "--config",
        str(config_file),
        "--workspace",
        str(workspace),
        "--log-console",
        "--log-level",
        "DEBUG",
        "--verbose" if verbose else "--quiet",
    ]
    capfdbinary.readouterr()
    with _isolated_logging(monkeypatch) as (inside, outside):
        exit_code = cli.main(argv)
    out, err = capfdbinary.readouterr()
    after = _tree(tmp_path)

    names, statuses = _events(err)
    requests = "\n".join(
        str(message.get("content", "")) for call in fake.calls for message in call["messages"]
    )
    return CliRun(
        exit_code=exit_code,
        stdout=out,
        stderr=err,
        log_records=inside.data(),
        root_records=outside.data(),
        created_or_changed={
            path: digest for path, digest in after.items() if before.get(path) != digest
        },
        removed=set(before) - set(after),
        events=names,
        statuses=statuses,
        requests=requests,
        api_keys=api_keys,
        vanished=vanished,
    )


# --------------------------------------------------------------------------- #
# the test
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("key_layer", ["environment", "config-file"])
@pytest.mark.parametrize("verbose", [False, True], ids=["quiet", "verbose"])
def test_nothing_a_run_is_given_or_reads_reaches_an_operational_sink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfdbinary: pytest.CaptureFixture[bytes],
    verbose: bool,
    key_layer: str,
) -> None:
    run = _run_the_cli(tmp_path, monkeypatch, capfdbinary, verbose=verbose, key_layer=key_layer)

    # The run did what the canaries need it to have done. Without these, a clean sink
    # would only show that nothing happened.
    assert run.exit_code == 0
    assert run.api_keys == [_text("ENVKEY" if key_layer == "environment" else "CFGKEY")]
    assert len(run.vanished) == 2
    assert _text("ANSWER").encode() in run.stdout
    for role in ("SYSTEMPROMPT", "USERPROMPT", "THOUGHT", "ARGUMENT", "QUERY"):
        assert _text(role) in run.requests, role
    for role in ("FILECONTENT", "ERRORTEXT", "CRASHTEXT"):
        assert _text(role) in run.requests, f"{role} never reached the model as an observation"
    assert "raised FileNotFoundError" in run.requests
    leaks = [
        f"{sink}/{found}"
        for sink, data, allowed in (
            ("stderr", run.stderr, _NOTHING),
            ("log-records", run.log_records, _NOTHING),
            ("root-logger", run.root_records, _NOTHING),
            ("new-files", _as_bytes(run.created_or_changed), _NOTHING),
            ("stdout", run.stdout, _STDOUT_VERBOSE if verbose else _STDOUT_QUIET),
        )
        for found in leaks_in(data, allowed)
    ]
    assert not leaks, "canary leaked (sink/role/form): " + ", ".join(sorted(leaks))

    for event in (
        "agent.created",
        "agent.turn.start",
        "agent.llm.request",
        "agent.llm.response",
        "agent.tool.call",
        "agent.tool.result",
        "agent.tool.policy_violation",
        "tool.crashed",
        "agent.step.final_answer",
        "agent.turn.end",
    ):
        assert event in run.events, f"the console log never carried {event}"
    assert run.statuses.count("failed") == 2
    assert run.log_records, "the record tap saw nothing"

    # No sink is a file: the run created nothing, changed nothing it only reads, and
    # removed exactly the two files the scenario removed itself.
    assert run.created_or_changed == {}
    assert {Path(path).name for path in run.removed} == run.vanished


def test_a_persistent_log_file_is_still_refused_and_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfdbinary: pytest.CaptureFixture[bytes],
) -> None:
    obs.reset()
    monkeypatch.chdir(tmp_path)
    for name in [name for name in os.environ if name.startswith("OMNIAGENT_")]:
        monkeypatch.delenv(name)
    target = tmp_path / f"log-{_text('ARGUMENT')}.jsonl"
    before = _tree(tmp_path)

    capfdbinary.readouterr()
    exit_code = cli.main(["--ask", f"hello {_text('USERPROMPT')}", "--log-file", str(target)])
    out, err = capfdbinary.readouterr()

    assert exit_code != 0
    assert not target.exists()
    assert _tree(tmp_path) == before
    assert out, "the refusal printed nothing"
    assert leaks_in(err) == []
    assert leaks_in(out) == []
    obs.reset()


# --------------------------------------------------------------------------- #
# the evaluation run records
# --------------------------------------------------------------------------- #


def test_a_cohort_run_leaves_no_canary_in_its_records_or_its_output(
    tmp_path: Path, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    """The record files and the process output of a real cohort run, with a real tool error.

    The cohort harness runs the same real agent, dispatcher, sandbox and read-only tools
    against a staged fixture, with a scripted client. The model asks for a file that does
    not exist, so the real sandbox answers with an error that names the requested path:
    the raw argument and the raw error text carry the same canary. The model then
    answers with a third. The sink is every byte of every file the run wrote under the
    records folder, file names included, plus the process output.
    """
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    missing = f"missing-{_text('ARGUMENT')}.txt"
    fake = FakeOpenAI(
        script=[
            f"Thought: {_text('THOUGHT')}\nAction: read_file\nAction Input: {missing}",
            _answer_step(_text("ANSWER")),
        ]
    )

    capfdbinary.readouterr()
    result = _run(recorder, fake)
    out, err = capfdbinary.readouterr()

    # The run reached the canaries: the real error text went back to the model.
    requests = "\n".join(
        str(message.get("content", "")) for call in fake.calls for message in call["messages"]
    )
    assert len(fake.calls) == 2
    assert f"no such file: {missing}" in requests
    assert result.started == 1
    assert result.records, "the run recorded no trial"

    written = {
        path.relative_to(records_root(repo)).as_posix(): path.read_bytes()
        for path in sorted(records_root(repo).rglob("*"))
        if path.is_file()
    }
    assert {Path(name).name for name in written} >= {
        "manifest.json",
        "trials.jsonl",
        "outcome.json",
    }
    leaks = [
        f"{sink}/{found}"
        for sink, data in (
            ("record-files", _as_bytes(written)),
            ("stdout", out),
            ("stderr", err),
        )
        for found in leaks_in(data)
    ]
    assert not leaks, "canary leaked (sink/role/form): " + ", ".join(sorted(leaks))
