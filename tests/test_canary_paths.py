"""Canaries through the paths ``test_canary_end_to_end`` left out.

That test follows one scripted run of ``main.main --ask`` to every operational sink. This one
reuses its canary families, its detector, its forms and its sink taps, and drives:

* the error paths, where the code logs with ``exc_info=True`` (a model that is unreachable, times
  out, or answers with an HTTP status, at preflight and during a run, and Ctrl-C);
* the REPL, through stdin, with an error turn, a cancelled turn, ``/tool``, ``/reset``, ``/exit``;
* ``--tool`` mode, with a good read, a missing file, a real crash and bad arguments;
* the dataset exporter, on synthetic logs under ``tmp_path`` only;
* encoded and split copies (base64, hex, percent-encoding, a canary broken across lines) in the
  sinks of the original scenario.

No model, no Ollama, no network. The sinks are the ones of the first test: stderr (the JSON console
handler), every record handed to the ``omniagent`` loggers, every record of every other logger,
any new file under ``tmp_path``, and stdout. What each sink may carry is stated per test.

Errors carry canaries in every place a real one does: the exception message, the response body, a
response header, and the ``__cause__`` chain. The traceback ``exc_info=True`` asks for is
rendered by the record tap, so a traceback that reached a record would show its canary there.

The exporter is different by design: its output *is* the training data. The fields it replays
(system prompt, question, reply, observation, answer of a turn it exports) are allowed in the
dataset and nowhere else; everything else in a log line (config, key, environment, traceback,
error text, extra fields) and every field of a turn it skips must be absent from the dataset, its
provenance sidecar, stdout and stderr. ``--stats`` prints the tool names found in exported replies,
which is derived from exported content and is not asserted on.

Not an operational sink, so not asserted on: the model request, what the CLI prints as the
requested result (an answer, a direct tool result), and the exporter's dataset for the fields it
replays by design.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import sys
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from openai import APIConnectionError, APIStatusError, APITimeoutError

import agent as agent_module
import export_dataset
import main as cli
from agent import AgentConfig
from sandbox import Workspace
from tests.fakes import FakeOpenAI
from tests.test_canary_end_to_end import (
    CANARIES,
    Canary,
    _as_bytes,
    _canary,
    _events,
    _isolated_logging,
    _run_the_cli,
    _tree,
)

# --------------------------------------------------------------------------- #
# more canaries, and the forms the first test did not check
# --------------------------------------------------------------------------- #

EXTRA_ROLES = (
    "HEADER",
    "BODY",
    "CAUSE",
    "TURNTWO",
    "TURNTHREE",
    "TURNFOUR",
    "ANSWERTWO",
    "TOOLJSON",
)
REGISTRY: dict[str, Canary] = {
    **CANARIES,
    **{role: _canary(role) for role in EXTRA_ROLES},
}


def _text(role: str) -> str:
    return REGISTRY[role].text


_LINE_BREAKS = re.compile(rb"(?:\\[rnt])|\s+")


def _encoded_forms(canary: Canary) -> dict[str, bytes]:
    """Copies a person would not see: hex, base64 at each alignment, percent-encoding.

    Each is at least 20 bytes long (120 bits of the canary) and made of the canary's own bytes,
    so none can occur inside a SHA-256 digest the code writes on purpose (64 hex characters of
    unrelated data).
    """
    data = canary.text.encode("utf-8")
    forms = {
        "hex": data.hex().encode("ascii"),
        "hex-upper": data.hex().upper().encode("ascii"),
        "percent-encoded": urllib.parse.quote(canary.text, safe="").encode("ascii"),
    }
    for shift in range(3):
        padded = b"\0" * shift + data
        # The first group mixes in the padding and the last one may be padded: both dropped.
        forms[f"base64-{shift}"] = base64.b64encode(padded)[4:-4]
        forms[f"base64url-{shift}"] = base64.urlsafe_b64encode(padded)[4:-4]
    return forms


def scan(data: bytes, allowed: frozenset[str] = frozenset()) -> list[str]:
    """``role/form`` for every canary form in ``data``: the first test's forms, then more."""
    squeezed = _LINE_BREAKS.sub(b"", data)
    found: list[str] = []
    for canary in REGISTRY.values():
        if canary.role in allowed:
            continue
        needles = {**canary.forms(), **_encoded_forms(canary)}
        found += [f"{canary.role}/{form}" for form, needle in needles.items() if needle in data]
        if canary.text.encode("utf-8") in squeezed:
            found.append(f"{canary.role}/line-broken")
    return found


def _check(sinks: dict[str, tuple[bytes, frozenset[str]]]) -> None:
    leaks = [
        f"{sink}/{found}"
        for sink, (data, allowed) in sinks.items()
        for found in scan(data, allowed)
    ]
    assert not leaks, "canary leaked (sink/role/form): " + ", ".join(sorted(leaks))


# --------------------------------------------------------------------------- #
# the detector, for the forms added here
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("role", list(REGISTRY))
def test_every_encoded_form_and_a_broken_line_is_found(role: str) -> None:
    canary = REGISTRY[role]
    for form, needle in _encoded_forms(canary).items():
        assert f"{role}/{form}" in scan(b"before " + needle + b" after"), form
    text = canary.text.encode("utf-8")
    middle = len(text) // 2
    for separator in (b"\n", b"\r\n", b"\\n", b"\n    "):
        assert f"{role}/line-broken" in scan(text[:middle] + separator + text[middle:]), separator


def test_a_hash_the_code_writes_on_purpose_is_not_mistaken_for_a_copy() -> None:
    digests = b"".join(
        hashlib.sha256(f"{role}-{index}".encode()).hexdigest().encode()
        for role in REGISTRY
        for index in range(50)
    )
    sample = json.dumps({"system_prompt_sha256": hashlib.sha256(b"x").hexdigest()}).encode()

    assert scan(digests + sample) == []


def test_the_encoded_forms_are_long_and_no_role_s_form_is_inside_another_role_s() -> None:
    forms = [
        (role, needle) for role, c in REGISTRY.items() for needle in _encoded_forms(c).values()
    ]
    assert all(len(needle) >= 20 for _, needle in forms)
    for role, needle in forms:
        assert all(needle not in other for other_role, other in forms if other_role != role)


# --------------------------------------------------------------------------- #
# a driver for the other entry points
# --------------------------------------------------------------------------- #

_NOTHING: frozenset[str] = frozenset()


@dataclass
class Driven:
    exit_code: int
    stdout: bytes
    stderr: bytes
    log_records: bytes
    root_records: bytes
    new_files: dict[str, bytes]
    events: list[str]
    calls: int
    vanished: set[str]


def _request() -> httpx.Request:
    return httpx.Request("POST", "http://127.0.0.1:11434/v1/chat/completions")


def _connection_error() -> APIConnectionError:
    error = APIConnectionError(message=_text("ERRORTEXT"), request=_request())
    error.__cause__ = OSError(_text("CAUSE"))
    return error


def _timeout_error() -> APITimeoutError:
    error = APITimeoutError(request=_request())
    error.__cause__ = OSError(_text("CAUSE"))
    return error


def _status_error(code: int) -> APIStatusError:
    response = httpx.Response(
        code,
        request=_request(),
        headers=[(b"x-detail", _text("HEADER").encode("utf-8"))],
        json={"error": {"message": _text("BODY")}},
    )
    error = APIStatusError(_text("ERRORTEXT"), response=response, body={"message": _text("BODY")})
    error.__cause__ = OSError(_text("CAUSE"))
    return error


def _stage(workspace: Path) -> tuple[str, str]:
    """A readable file and a file the tool will lose mid-read; their names carry canaries."""
    notes = f"notes-{_text('ARGUMENT')}.txt"
    crashing = f"crash-{_text('CRASHTEXT')}.txt"
    (workspace / notes).write_text(f"first\n{_text('FILECONTENT')}\nlast\n", encoding="utf-8")
    (workspace / crashing).write_text("removed while it is read\n", encoding="utf-8")
    return notes, crashing


def _drive(  # noqa: PLR0913 - one knob per thing a path test changes
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfdbinary: pytest.CaptureFixture[bytes],
    *,
    argv: Callable[[Path], list[str]],
    fake: FakeOpenAI,
    stdin: str | None = None,
    lose_a_file_mid_read: bool = False,
) -> Driven:
    base = tmp_path / "case"
    workspace, cwd = base / "workspace", base / "cwd"
    workspace.mkdir(parents=True)
    cwd.mkdir()
    _, crashing = _stage(workspace)
    (cwd / "omniagent.toml").write_text(
        f'[defaults]\napi_key = "{_text("CFGKEY")}"\nretry_backoff = 0.0\n', encoding="utf-8"
    )
    for name in [name for name in os.environ if name.startswith("OMNIAGENT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("OMNIAGENT_API_KEY", _text("ENVKEY"))
    monkeypatch.setenv("SERVICE_TOKEN_NOT_READ_BY_THE_AGENT", _text("ENVOTHER"))
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(
        agent_module,
        "SYSTEM_PROMPT_TEMPLATE",
        agent_module.SYSTEM_PROMPT_TEMPLATE + f"\nHouse rule: {_text('SYSTEMPROMPT')}\n",
    )
    vanished: set[str] = set()
    if lose_a_file_mid_read:
        original = Workspace.read_text

        def read_then_lose_the_file(self: Workspace, candidate: str) -> str:
            text = original(self, candidate)
            if candidate == crashing:
                (workspace / crashing).unlink()
                vanished.add(crashing)
            return text

        monkeypatch.setattr(Workspace, "read_text", read_then_lose_the_file)

    def build_client(_config: AgentConfig) -> Any:
        return fake.as_client()

    monkeypatch.setattr(agent_module, "build_openai_client", build_client)
    if stdin is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))

    before = _tree(tmp_path)
    capfdbinary.readouterr()
    with _isolated_logging(monkeypatch) as (inside, outside):
        exit_code = cli.main(
            [
                "--config",
                str(cwd / "omniagent.toml"),
                "--workspace",
                str(workspace),
                "--log-console",
                "--log-level",
                "DEBUG",
                "--quiet",
                *argv(workspace),
            ]
        )
    out, err = capfdbinary.readouterr()
    after = _tree(tmp_path)
    names, _ = _events(err)
    return Driven(
        exit_code=exit_code,
        stdout=out,
        stderr=err,
        log_records=inside.data(),
        root_records=outside.data(),
        new_files={path: data for path, data in after.items() if before.get(path) != data},
        events=names,
        calls=len(fake.calls),
        vanished=vanished,
    )


def _no_sink_but_stdout(run: Driven, stdout_allowed: frozenset[str]) -> None:
    _check(
        {
            "stderr": (run.stderr, _NOTHING),
            "log-records": (run.log_records, _NOTHING),
            "root-logger": (run.root_records, _NOTHING),
            "new-files": (_as_bytes(run.new_files), _NOTHING),
            "stdout": (run.stdout, stdout_allowed),
        }
    )
    assert run.new_files == {}


def _final(role: str) -> str:
    return f"Thought: done\nFinal Answer: {_text(role)}"


# --------------------------------------------------------------------------- #
# 1. the error paths that log with exc_info=True
# --------------------------------------------------------------------------- #

_ASK = ["--ask", f"Please check the notes. {_text('USERPROMPT')}"]


def _interrupt_on_call(fake: FakeOpenAI, number: int) -> None:
    def hook() -> None:
        if len(fake.calls) == number:
            raise KeyboardInterrupt

    fake.completions.on_create = hook


@dataclass(frozen=True)
class ErrorCase:
    fake: Callable[[], FakeOpenAI]
    exit_code: int
    events: tuple[str, ...]
    calls: int
    answered: bool = False


ERROR_CASES = {
    "preflight-unreachable": ErrorCase(
        lambda: FakeOpenAI(models_error=_connection_error()),
        1,
        ("agent.connection.unreachable",),
        0,
    ),
    "preflight-http-500": ErrorCase(
        lambda: FakeOpenAI(models_error=_status_error(500)),
        1,
        ("agent.connection.error",),
        0,
    ),
    "run-unreachable": ErrorCase(
        lambda: FakeOpenAI(script=[_connection_error() for _ in range(3)]),
        1,
        ("agent.llm.retry", "agent.llm.unreachable", "cli.aborted"),
        3,
    ),
    "run-timeout": ErrorCase(
        lambda: FakeOpenAI(script=[_timeout_error() for _ in range(3)]),
        1,
        ("agent.llm.retry", "agent.llm.unreachable", "cli.aborted"),
        3,
    ),
    "run-http-503-then-an-answer": ErrorCase(
        lambda: FakeOpenAI(script=[_status_error(503), _final("ANSWER")]),
        0,
        ("agent.llm.retry", "agent.turn.end"),
        2,
        answered=True,
    ),
    "run-http-503-every-time": ErrorCase(
        lambda: FakeOpenAI(script=[_status_error(503) for _ in range(3)]),
        1,
        ("agent.llm.retry", "agent.llm.error", "cli.aborted"),
        3,
    ),
    "run-http-404": ErrorCase(
        lambda: FakeOpenAI(script=[_status_error(404)]),
        1,
        ("agent.llm.error", "cli.aborted"),
        1,
    ),
}


@pytest.mark.parametrize("case", list(ERROR_CASES))
def test_a_failing_model_leaves_no_canary_in_any_sink_traceback_included(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfdbinary: pytest.CaptureFixture[bytes],
    case: str,
) -> None:
    expected = ERROR_CASES[case]
    fake = expected.fake()

    run = _drive(tmp_path, monkeypatch, capfdbinary, argv=lambda _: _ASK, fake=fake)

    # The error was raised into the path: the agent asked this many times and took each branch.
    assert run.exit_code == expected.exit_code
    assert run.calls == expected.calls
    for event in expected.events:
        assert event in run.events, f"the console log never carried {event}"
    assert (_text("ANSWER").encode("utf-8") in run.stdout) is expected.answered

    _no_sink_but_stdout(run, frozenset({"ANSWER"}) if expected.answered else _NOTHING)


def test_the_exceptions_really_carry_the_canaries_in_message_body_header_and_cause() -> None:
    error = _status_error(500)

    assert _text("ERRORTEXT") in str(error.message)
    assert _text("BODY") in json.dumps(error.body, ensure_ascii=False)
    assert _text("HEADER").encode("utf-8") in error.response.headers.raw[0][1]
    assert _text("BODY") in error.response.text
    assert _text("CAUSE") in str(error.__cause__)
    assert _text("ERRORTEXT") in str(_connection_error().message)


def test_ctrl_c_during_a_request_leaves_no_canary_and_drops_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    fake = FakeOpenAI(replies=[_final("ANSWER")])
    _interrupt_on_call(fake, 1)

    run = _drive(tmp_path, monkeypatch, capfdbinary, argv=lambda _: _ASK, fake=fake)

    assert run.exit_code == 130
    assert "cli.interrupted" in run.events
    assert run.calls == 1
    _no_sink_but_stdout(run, _NOTHING)


# --------------------------------------------------------------------------- #
# 2. the REPL
# --------------------------------------------------------------------------- #


def test_a_repl_session_with_an_error_a_cancel_and_direct_tools_leaves_no_canary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    notes = f"notes-{_text('ARGUMENT')}.txt"
    missing = f"missing-{_text('ERRORTEXT')}.txt"
    fake = FakeOpenAI(
        script=[
            f"Thought: {_text('THOUGHT')}\nAction: read_file\nAction Input: {notes}",
            _final("ANSWER"),
            *[_connection_error() for _ in range(3)],
            _final("ANSWERTWO"),
        ]
    )
    _interrupt_on_call(fake, 6)
    lines = [
        f"Please check the notes. {_text('USERPROMPT')}",
        f"{_text('TURNTWO')} this one hits a dead server",
        f"/tool read_file {missing}",
        f"/tool read_file {notes}",
        f"{_text('TURNTHREE')} this one is cancelled",
        "/reset",
        f"{_text('TURNFOUR')} one more question",
        "/exit",
        "this line is never read",
    ]

    run = _drive(
        tmp_path,
        monkeypatch,
        capfdbinary,
        argv=lambda _: [],
        fake=fake,
        stdin="\n".join(lines) + "\n",
    )

    # Every turn ran: two answers, one dead server (three attempts), one cancel, two direct tools.
    assert run.exit_code == 0
    assert run.calls == 7
    for event in ("agent.llm.unreachable", "cli.aborted", "cli.interrupted", "agent.turn.end"):
        assert event in run.events, f"the console log never carried {event}"
    assert b"(cancelled)" in run.stdout
    assert b"Bye." in run.stdout
    # What the REPL prints back is the requested result, so those roles may appear on stdout.
    assert _text("ANSWER").encode() in run.stdout
    assert _text("ANSWERTWO").encode() in run.stdout
    assert _text("FILECONTENT").encode() in run.stdout
    shown = frozenset({"ANSWER", "ANSWERTWO", "FILECONTENT", "ARGUMENT", "ERRORTEXT"})
    _no_sink_but_stdout(run, shown)


# --------------------------------------------------------------------------- #
# 3. --tool mode
# --------------------------------------------------------------------------- #


def _tool_run(  # noqa: PLR0913 - one knob per thing a tool-mode test changes
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfdbinary: pytest.CaptureFixture[bytes],
    tool_input: Callable[[str, str], str],
    *,
    lose: bool = False,
    tool: str = "read_file",
) -> Driven:
    notes = f"notes-{_text('ARGUMENT')}.txt"
    crashing = f"crash-{_text('CRASHTEXT')}.txt"
    return _drive(
        tmp_path,
        monkeypatch,
        capfdbinary,
        argv=lambda _: ["--tool", tool, "--tool-input", tool_input(notes, crashing)],
        fake=FakeOpenAI(replies=[]),
        lose_a_file_mid_read=lose,
    )


def test_tool_mode_with_a_real_read_prints_the_file_and_logs_nothing_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    run = _tool_run(
        tmp_path, monkeypatch, capfdbinary, lambda notes, _c: json.dumps({"path": notes})
    )

    assert run.exit_code == 0
    assert _text("FILECONTENT").encode() in run.stdout
    assert run.calls == 0
    _no_sink_but_stdout(run, frozenset({"FILECONTENT", "ARGUMENT"}))


@pytest.mark.parametrize(
    ("name", "tool_input", "tool", "shown", "event", "lose"),
    [
        (
            "missing-file",
            lambda _n, _c: f"missing-{_text('ERRORTEXT')}.txt",
            "read_file",
            {"ERRORTEXT"},
            None,
            False,
        ),
        (
            "real-crash",
            lambda _n, crashing: crashing,
            "read_file",
            {"CRASHTEXT"},
            "tool.crashed",
            True,
        ),
        (
            "bad-arguments",
            lambda _n, _c: json.dumps({"path": "x", "end_line": _text("TOOLJSON")}),
            "read_file",
            set(),
            "tool.invalid_args",
            False,
        ),
    ],
    ids=["missing-file", "real-crash", "bad-arguments"],
)
def test_a_failing_tool_call_prints_its_error_and_logs_nothing_of_it(  # noqa: PLR0913, PLR0917
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfdbinary: pytest.CaptureFixture[bytes],
    name: str,
    tool_input: Callable[[str, str], str],
    tool: str,
    shown: set[str],
    event: str | None,
    lose: bool,
) -> None:
    run = _tool_run(tmp_path, monkeypatch, capfdbinary, tool_input, lose=lose, tool=tool)

    assert run.exit_code == 2, name
    assert (len(run.vanished) == 1) is lose
    if event is not None:
        assert event in run.events, f"the console log never carried {event}"
    assert b"OmniAgent: Error:" in run.stdout
    # The requested result, an error here, is printed for the person who asked for it.
    _no_sink_but_stdout(run, frozenset(shown))


# --------------------------------------------------------------------------- #
# 4. the dataset exporter
# --------------------------------------------------------------------------- #

#: Printed into the dataset by design, for a turn it exports.
_IN_THE_DATASET = frozenset(
    {"SYSTEMPROMPT", "USERPROMPT", "THOUGHT", "ARGUMENT", "FILECONTENT", "ANSWER"}
)
#: A turn whose tool failed is exported only with --include-tool-errors.
_IN_A_FAILED_TURN = frozenset({"TURNTWO", "CRASHTEXT", "TURNTHREE"})
#: Fields the exporter does not read, on lines it does: none of these may reach any output.
_DECOYS = ("ENVKEY", "CFGKEY", "ENVOTHER", "HEADER", "BODY", "CAUSE", "ERRORTEXT", "QUERY")


def _log_lines() -> list[dict[str, Any]]:
    session = {"session_id": "s1", "level": "INFO"}
    reply = (
        f"Thought: {_text('THOUGHT')}\nAction: read_file\n"
        f"Action Input: notes-{_text('ARGUMENT')}.txt"
    )
    return [
        {
            "event": "agent.created",
            **session,
            "system_prompt": f"You are OmniAgent. House rule: {_text('SYSTEMPROMPT')}",
            "config": {"model": "m", "api_key": _text("CFGKEY")},
            "api_key": _text("ENVKEY"),
        },
        {
            "event": "agent.turn.start",
            **session,
            "turn": 1,
            "question": _text("USERPROMPT"),
            "env": {"SERVICE_TOKEN": _text("ENVOTHER")},
        },
        {
            "event": "agent.llm.response",
            **session,
            "turn": 1,
            "step": 1,
            "reply": reply,
            "headers": {"x-detail": _text("HEADER")},
        },
        {
            "event": "agent.tool.result",
            **session,
            "turn": 1,
            "step": 1,
            "tool": "read_file",
            "ok": True,
            "observation": f"notes ({_text('FILECONTENT')})",
            "error": _text("BODY"),
            "traceback": _text("CAUSE"),
        },
        {
            "event": "agent.llm.response",
            **session,
            "turn": 1,
            "step": 2,
            "reply": _final("ANSWER"),
        },
        {"event": "agent.turn.end", **session, "turn": 1, "answer": _text("ANSWER")},
        {"event": "agent.llm.error", **session, "exc_text": _text("ERRORTEXT")},
        {"event": "cli.aborted", **session, "reason": _text("QUERY")},
        {"event": "agent.turn.start", **session, "turn": 2, "question": _text("TURNTWO")},
        {
            "event": "agent.llm.response",
            **session,
            "turn": 2,
            "step": 1,
            "reply": "Thought: look\nAction: read_file\nAction Input: gone.txt",
        },
        {
            "event": "agent.tool.result",
            **session,
            "turn": 2,
            "step": 1,
            "tool": "read_file",
            "ok": False,
            "observation": f"Error: {_text('CRASHTEXT')}",
        },
        {
            "event": "agent.llm.response",
            **session,
            "turn": 2,
            "step": 2,
            "reply": "Thought: done\nFinal Answer: nothing",
        },
        {"event": "agent.turn.end", **session, "turn": 2, "answer": _text("TURNTHREE")},
    ]


@pytest.mark.parametrize("include_errors", [False, True], ids=["default", "include-tool-errors"])
def test_the_exporter_replays_only_what_it_reads_and_nothing_else_leaves(
    tmp_path: Path, capfdbinary: pytest.CaptureFixture[bytes], include_errors: bool
) -> None:
    log = tmp_path / "run.jsonl"
    log.write_text("".join(json.dumps(line) + "\n" for line in _log_lines()), encoding="utf-8")
    output = tmp_path / "out" / "dataset.jsonl"
    before = _tree(tmp_path)
    arguments = [str(log), "-o", str(output), "--stats"]
    if include_errors:
        arguments.append("--include-tool-errors")

    capfdbinary.readouterr()
    exit_code = export_dataset.main(arguments)
    out, err = capfdbinary.readouterr()
    after = _tree(tmp_path)

    # The run reached the canaries: every decoy and every replayed field is in the input log,
    # the exporter exported the turn(s) it should, and the dataset holds the replayed fields.
    source = log.read_bytes()
    in_the_log = "\n".join(
        json.dumps(json.loads(line), ensure_ascii=False)
        for line in source.decode("utf-8").splitlines()
    )
    assert exit_code == 0
    for role in (*_DECOYS, *_IN_THE_DATASET, *_IN_A_FAILED_TURN):
        assert _text(role) in in_the_log, f"{role} is not in the log the exporter reads"
    dataset = output.read_bytes()
    assert dataset.count(b"\n") == (2 if include_errors else 1)
    for role in _IN_THE_DATASET:
        assert _text(role).encode("utf-8") in dataset, f"{role} was not replayed"
    assert (_text("TURNTWO").encode("utf-8") in dataset) is include_errors
    assert b"exported   : " in out

    created = {path: data for path, data in after.items() if before.get(path) != data}
    sidecar = output.with_name(output.name + ".provenance.json")
    assert {Path(path).name for path in created} == {output.name, sidecar.name}, sorted(created)
    allowed_in_dataset = _IN_THE_DATASET | (_IN_A_FAILED_TURN if include_errors else frozenset())
    _check(
        {
            "dataset": (dataset, allowed_in_dataset),
            "sidecar": (sidecar.read_bytes(), _NOTHING),
            "stdout": (out, _NOTHING),
            "stderr": (err, _NOTHING),
        }
    )
    assert log.read_bytes() == source, "the exporter changed its input"


# --------------------------------------------------------------------------- #
# 5. encoded and broken copies, in the sinks of the first test's scenario
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("verbose", [False, True], ids=["quiet", "verbose"])
def test_no_encoded_or_line_broken_copy_reaches_a_sink_of_the_main_scenario(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfdbinary: pytest.CaptureFixture[bytes],
    verbose: bool,
) -> None:
    run = _run_the_cli(tmp_path, monkeypatch, capfdbinary, verbose=verbose, key_layer="environment")

    assert run.exit_code == 0
    assert len(run.vanished) == 2
    allowed = frozenset(
        {"ANSWER", "THOUGHT", "ARGUMENT", "QUERY", "FILECONTENT", "ERRORTEXT", "CRASHTEXT"}
        if verbose
        else {"ANSWER"}
    )
    _check(
        {
            "stderr": (run.stderr, _NOTHING),
            "log-records": (run.log_records, _NOTHING),
            "root-logger": (run.root_records, _NOTHING),
            "new-files": (_as_bytes(run.created_or_changed), _NOTHING),
            "stdout": (run.stdout, allowed),
        }
    )
