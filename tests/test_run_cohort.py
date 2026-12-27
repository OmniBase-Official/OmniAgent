"""The thin cohort runner, with a synthetic bank, a throwaway repository and fakes only.

No test reaches a model server. ``socket.socket.connect`` fails the test and counts the attempt;
the client is ``tests.fakes.FakeOpenAI`` or, in one test, the agent's real guarded client whose
last hop (``httpx.HTTPTransport.handle_request``) is answered by a fake server. The real, sealed
bank is never resolved: ``eval_bank.default_bank_dir`` fails the test. Records and the lock are
written in a repository under ``tmp_path``.
"""

from __future__ import annotations

import inspect
import json
import logging
import socket
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.fakes import FakeOpenAI
from tests.records_support import START, Clock, Entropy, make_repo, plan, records_root
from tests.test_capability_probe import DIGEST as PROBE_DIGEST
from tests.test_eval_bank import _bank_dir

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import cohort_report
import eval_bank
import grounding_cohort
import run_cohort as runner
from capability_probe import LOCK_NAME, Stop, take_lock
from eval_bank import bank_sha256, load_bank
from eval_records import RunRecorder, read_run
from grounding_cohort import TASKS, Preflight, protocol_sha256
from model_observer import LoopbackModelObserver, ModelUnobservableError

from agent import AgentConfig, build_openai_client

PROJECT = Path(__file__).resolve().parent.parent
REVISION = ("87a1297", True)
FINAL = "Thought: done\nFinal Answer: UNANSWERABLE"
OTHER_DIGEST = "sha256:" + "f" * 64
CANARY = "RUNNERCANARY5K"
SERVED = (runner.MODEL_DIGEST, runner.RUNTIME_VERSION)


@pytest.fixture(autouse=True)
def socket_attempts(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Every socket connect fails the test and is counted; the real bank cannot be resolved."""

    def refuse_bank() -> Path:
        raise AssertionError("a test must not resolve or open the real bank")

    attempts: list[object] = []

    def no_socket(_self: socket.socket, address: object) -> None:
        attempts.append(address)
        raise AssertionError("a test opened a socket")

    monkeypatch.setattr(eval_bank, "default_bank_dir", refuse_bank)
    monkeypatch.setattr(socket.socket, "connect", no_socket)
    return attempts


@dataclass
class Setup:
    repo: Path
    bank: Path

    @property
    def lock(self) -> Path:
        return self.repo / ".git" / LOCK_NAME


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    bank = _bank_dir(tmp_path)
    monkeypatch.setattr(grounding_cohort, "FROZEN_BANK_SHA256", bank_sha256(bank))
    return Setup(repo=make_repo(tmp_path), bank=bank)


def never(*_: object) -> Any:
    raise AssertionError("check mode built something it must not build")


def fixed_observer(*_: object) -> Callable[[], tuple[str, str]]:
    return lambda: SERVED


def call(  # noqa: PLR0913 - one knob per seam a test replaces
    setup: Setup,
    argv: list[str],
    *,
    observe_revision: Callable[[], tuple[str, bool | str]] = lambda: REVISION,
    observer_factory: Callable[..., Any] = fixed_observer,
    client_factory: Callable[..., Any] = never,
    recorder_factory: Callable[..., Any] | None = None,
) -> int:
    extra: dict[str, Any] = {}
    if recorder_factory is not None:
        extra["recorder_factory"] = recorder_factory
    return runner.main(
        argv,
        repository=setup.repo,
        bank_directory=setup.bank,
        observe_revision=observe_revision,
        observer_factory=observer_factory,
        client_factory=client_factory,
        **extra,
    )


def fake_client(fake: FakeOpenAI) -> Callable[[AgentConfig], Any]:
    def build(_config: AgentConfig) -> Any:
        return fake.as_client()

    return build


def the_run(setup: Setup) -> Path:
    (run,) = [path for path in records_root(setup.repo).iterdir() if path.is_dir()]
    return run


def expected_hash(setup: Setup) -> str:
    bank = load_bank(setup.bank, pin=grounding_cohort.FROZEN_BANK_SHA256)
    return protocol_sha256((*TASKS, *bank.tasks), runner.frozen_preflight(*REVISION))


# --------------------------------------------------------------------------- #
# the frozen values come from where they already live
# --------------------------------------------------------------------------- #


def test_the_frozen_model_is_rulings_223_and_269_and_the_demo_profile() -> None:
    """Ruling 223 froze the model digest; ruling 269 moved the runtime from 0.40.25 to 0.40.26."""
    demo = tomllib.loads((PROJECT / "omniagent.toml").read_text(encoding="utf-8"))
    assert demo["profile"]["demo"]["model"] == runner.MODEL_TAG
    assert f"sha256:{PROBE_DIGEST}" == runner.MODEL_DIGEST
    assert runner.RUNTIME_VERSION == "0.40.26"


def test_the_cohort_id_names_run_3() -> None:
    """Ruling 263: run 3 must not share a cohort id (and so a cohort hmac) with runs 1 and 2."""
    assert runner.COHORT_ID == "pilot-react-run3"


def test_the_preflight_limits_are_the_harness_defaults_and_the_reporters() -> None:
    preflight = runner.frozen_preflight(*REVISION)

    assert (preflight.model_tag, preflight.model_digest, preflight.runtime_version) == (
        runner.MODEL_TAG,
        runner.MODEL_DIGEST,
        runner.RUNTIME_VERSION,
    )
    assert preflight.endpoint == grounding_cohort.LOOPBACK
    assert (
        preflight.temperature,
        preflight.max_steps,
        preflight.timeout_seconds,
        preflight.max_retries,
    ) == (
        cohort_report.TEMPERATURE,
        cohort_report.MAX_STEPS,
        cohort_report.TIMEOUT_SECONDS,
        cohort_report.MAX_RETRIES,
    )
    defaults = {name: field.default for name, field in Preflight.__dataclass_fields__.items()}
    assert (preflight.temperature, preflight.max_steps) == (
        defaults["temperature"],
        defaults["max_steps"],
    )
    assert (preflight.timeout_seconds, preflight.max_retries) == (
        defaults["timeout_seconds"],
        defaults["max_retries"],
    )


def test_the_pilot_is_the_public_tasks_then_the_bank_in_its_order(setup: Setup) -> None:
    bank = load_bank(setup.bank, pin=grounding_cohort.FROZEN_BANK_SHA256)

    tasks = runner.pilot_tasks(bank)

    assert tasks == (*TASKS, *bank.tasks)
    assert len(tasks) == cohort_report.PLANNED_TASKS
    assert len(tasks) * cohort_report.REPEATS == cohort_report.PLANNED_TRIALS == 36


def test_the_defaults_wire_the_real_observer_client_and_recorder() -> None:
    defaults = {
        name: parameter.default
        for name, parameter in inspect.signature(runner.main).parameters.items()
    }

    assert defaults["observer_factory"] is LoopbackModelObserver
    assert defaults["client_factory"] is build_openai_client
    assert defaults["recorder_factory"] is runner._real_recorder
    assert defaults["observe_revision"] is grounding_cohort._observe_revision
    assert defaults["bank_directory"] is None


# --------------------------------------------------------------------------- #
# check: no network at all
# --------------------------------------------------------------------------- #


def test_check_prints_the_protocol_hash_and_fixed_words_and_connects_nowhere(
    setup: Setup,
    capsys: pytest.CaptureFixture[str],
    socket_attempts: list[object],
) -> None:
    code = call(setup, [], observer_factory=never, client_factory=never, recorder_factory=never)

    out, err = capsys.readouterr()
    assert code == runner.EXIT_OK
    assert out.splitlines() == [
        f"protocol_sha256={expected_hash(setup)}",
        (
            "check OK: 12 tasks x 3 repeats = 36 trials; clean commit, bank pin and records "
            "folder accepted; no request was sent"
        ),
    ]
    assert err == ""
    assert socket_attempts == []
    assert not setup.lock.exists()
    assert not records_root(setup.repo).exists()


@pytest.mark.parametrize(
    "revision", [("87a1297", False), ("87a1297", "unknown"), ("unknown", True)]
)
def test_check_refuses_a_tree_that_is_not_a_clean_known_commit(
    setup: Setup, capsys: pytest.CaptureFixture[str], revision: tuple[str, bool | str]
) -> None:
    code = call(setup, [], observe_revision=lambda: revision)

    assert code == runner.EXIT_REFUSED
    assert capsys.readouterr().out == (
        "refused: the tree is not a known commit with a clean tree\n"
    )


def test_check_refuses_a_bank_that_is_not_the_pinned_one(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(grounding_cohort, "FROZEN_BANK_SHA256", "0" * 64)

    assert call(setup, []) == runner.EXIT_REFUSED
    assert capsys.readouterr().out == "refused: the bank does not load against its pin\n"


def test_check_refuses_a_records_folder_whose_ignore_rule_is_not_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bank = _bank_dir(tmp_path)
    monkeypatch.setattr(grounding_cohort, "FROZEN_BANK_SHA256", bank_sha256(bank))
    setup = Setup(repo=make_repo(tmp_path, commit_gitignore=False), bank=bank)

    assert call(setup, []) == runner.EXIT_REFUSED
    assert capsys.readouterr().out == (
        "refused: the records folder is not .scratch/eval-runs of the main checkout\n"
    )


def test_bad_arguments_exit_2_without_quoting_them(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        runner.main([f"--{CANARY}"])

    assert caught.value.code == runner.EXIT_USAGE
    assert CANARY not in "".join(capsys.readouterr())


# --------------------------------------------------------------------------- #
# --run, with fakes
# --------------------------------------------------------------------------- #


def test_run_writes_one_run_through_the_real_recorder_under_the_lock(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeOpenAI(replies=[FINAL] * 200)
    lock_seen: list[bool] = []
    fake.completions.on_create = lambda: lock_seen.append(setup.lock.exists())
    built: list[tuple[object, ...]] = []

    def observer_factory(*arguments: object) -> Callable[[], tuple[str, str]]:
        built.append(arguments)
        return lambda: SERVED

    code = call(
        setup, ["--run"], observer_factory=observer_factory, client_factory=fake_client(fake)
    )

    assert capsys.readouterr().out == "stopped_on=none started=36 completed=36 failed=0\n"
    assert code == runner.EXIT_OK
    assert built == [(AgentConfig().base_url, runner.MODEL_TAG)]
    assert lock_seen
    assert all(lock_seen)
    assert not setup.lock.exists()
    reading = read_run(the_run(setup))
    assert reading.complete
    manifest = reading.manifest
    assert manifest["observer_kind"] == "real"
    assert manifest["planned_trials"] == 36
    assert manifest["repeats"] == 3
    assert manifest["model_digest"] == runner.MODEL_DIGEST
    assert manifest["runtime_version"] == runner.RUNTIME_VERSION
    assert manifest["protocol_sha256"] == expected_hash(setup)
    assert [line["record_type"] for line in reading.lines].count("evaluation_trial") == 36


def test_a_lock_that_exists_refuses_the_run_and_is_left_alone(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    setup.lock.write_text("", encoding="ascii")

    code = call(setup, ["--run"], observer_factory=never, client_factory=never)

    assert code == runner.EXIT_REFUSED
    assert capsys.readouterr().out == (
        f"refused: {LOCK_NAME} exists, so a model run may be in progress\n"
    )
    assert setup.lock.exists()
    assert not records_root(setup.repo).exists()


def test_ctrl_c_immediately_after_lock_creation_removes_the_new_lock(
    setup: Setup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original_take_lock = take_lock

    def interrupt_after_creation(directory: Path, *, token: str | None = None) -> Path:
        original_take_lock(directory, token=token)
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "take_lock", interrupt_after_creation)

    code = call(setup, ["--run"], observer_factory=never, client_factory=never)

    assert code == runner.EXIT_CANCELLED
    assert capsys.readouterr().out == "cancelled\n"
    assert not setup.lock.exists()


def test_a_foreign_lock_created_after_the_check_survives_our_interrupt(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    foreign_contents = "another run"

    def foreign_lock_then_interrupt(_directory: Path, *, token: str | None = None) -> Path:
        _ = token
        assert not setup.lock.exists()
        setup.lock.write_text(foreign_contents, encoding="ascii")
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "take_lock", foreign_lock_then_interrupt)

    code = call(setup, ["--run"], observer_factory=never, client_factory=never)

    assert code == runner.EXIT_CANCELLED
    assert capsys.readouterr().out == "cancelled\n"
    assert setup.lock.read_text(encoding="ascii") == foreign_contents


def test_a_foreign_empty_lock_created_after_the_check_survives_our_interrupt(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def foreign_empty_lock_then_interrupt(_directory: Path, *, token: str | None = None) -> Path:
        _ = token
        assert not setup.lock.exists()
        setup.lock.touch()
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "take_lock", foreign_empty_lock_then_interrupt)

    code = call(setup, ["--run"], observer_factory=never, client_factory=never)

    assert code == runner.EXIT_CANCELLED
    assert capsys.readouterr().out == "cancelled\n"
    assert setup.lock.exists()
    assert setup.lock.stat().st_size == 0


def test_a_lock_read_oserror_does_not_replace_the_interrupt(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    original_read_bytes = Path.read_bytes

    def fail_read_for_lock(path: Path) -> bytes:
        if path == setup.lock:
            raise OSError("synthetic lock read failure")
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", fail_read_for_lock)

    def foreign_empty_lock_then_interrupt(_directory: Path, *, token: str | None = None) -> Path:
        _ = token
        assert not setup.lock.exists()
        setup.lock.touch()
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "take_lock", foreign_empty_lock_then_interrupt)

    code = call(setup, ["--run"], observer_factory=never, client_factory=never)

    assert code == runner.EXIT_CANCELLED
    assert capsys.readouterr().out == "cancelled\n"
    assert setup.lock.exists()
    assert setup.lock.stat().st_size == 0


def test_a_lock_present_at_the_check_survives_interrupt_before_lock_creation(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    existing_contents = "another run"
    setup.lock.write_text(existing_contents, encoding="ascii")

    def interrupt_before_creation(_directory: Path, *, token: str | None = None) -> Path:
        _ = token
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "take_lock", interrupt_before_creation)

    code = call(setup, ["--run"], observer_factory=never, client_factory=never)

    assert code == runner.EXIT_CANCELLED
    assert capsys.readouterr().out == "cancelled\n"
    assert setup.lock.read_text(encoding="ascii") == existing_contents


def test_a_refused_lock_attempt_does_not_remove_a_foreign_lock(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    foreign_contents = "another run"

    def foreign_lock_then_refuse(_directory: Path, *, token: str | None = None) -> Path:
        _ = token
        assert not setup.lock.exists()
        setup.lock.write_text(foreign_contents, encoding="ascii")
        raise Stop(
            f"refused: {LOCK_NAME} exists, so a model run may be in progress",
            runner.EXIT_REFUSED,
        )

    monkeypatch.setattr(runner, "take_lock", foreign_lock_then_refuse)

    code = call(setup, ["--run"], observer_factory=never, client_factory=never)

    assert code == runner.EXIT_REFUSED
    assert capsys.readouterr().out == (
        f"refused: {LOCK_NAME} exists, so a model run may be in progress\n"
    )
    assert setup.lock.read_text(encoding="ascii") == foreign_contents


def test_a_vanished_owned_lock_is_reported_and_fails_the_run(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def remove_lock_then_succeed(**_: object) -> int:
        setup.lock.unlink()
        return runner.EXIT_OK

    monkeypatch.setattr(runner, "_run_locked", remove_lock_then_succeed)

    code = call(setup, ["--run"], observer_factory=never, client_factory=never)

    assert code == runner.EXIT_FAILED
    assert capsys.readouterr().out == f"failed: {LOCK_NAME} was already gone\n"


def test_the_lock_is_removed_when_a_step_fails_unexpectedly(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(_config: AgentConfig) -> Any:
        raise RuntimeError(CANARY)

    code = call(setup, ["--run"], client_factory=broken)

    assert code == runner.EXIT_FAILED
    assert capsys.readouterr().out == "failed: unexpected RuntimeError\n"
    assert not setup.lock.exists()


def test_the_lock_is_removed_after_a_refusal_inside_the_run(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    code = call(setup, ["--run"], observe_revision=lambda: ("87a1297", False))

    assert code == runner.EXIT_REFUSED
    assert "clean tree" in capsys.readouterr().out
    assert not setup.lock.exists()


def test_ctrl_c_during_a_trial_removes_the_lock_and_the_run_says_interrupted(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeOpenAI(replies=[FINAL] * 200)

    def interrupt() -> None:
        raise KeyboardInterrupt

    fake.completions.on_create = interrupt

    code = call(setup, ["--run"], client_factory=fake_client(fake))

    assert code == runner.EXIT_CANCELLED
    assert capsys.readouterr().out == "cancelled\n"
    assert not setup.lock.exists()
    outcome = json.loads((the_run(setup) / "outcome.json").read_text(encoding="ascii"))
    assert outcome["stopped_on"] == "interrupted"


def test_an_expired_run_starts_nothing_names_the_retention_script_and_deletes_nothing(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    old = RunRecorder(
        records_root(setup.repo),
        observer_kind="fake",
        repository=setup.repo,
        clock=Clock(START),
        entropy=Entropy(),
    )
    old.begin(plan())
    before = sorted(path.name for path in records_root(setup.repo).iterdir())
    fake = FakeOpenAI(replies=[FINAL] * 200)

    code = call(setup, ["--run"], client_factory=fake_client(fake))

    out = capsys.readouterr().out
    assert code == runner.EXIT_REFUSED
    assert out == runner.EXPIRED_LINE + "\n"
    assert "scripts/eval_retention.py" in out
    assert fake.calls == []
    assert sorted(path.name for path in records_root(setup.repo).iterdir()) == before
    assert not setup.lock.exists()


def test_a_model_change_seen_by_the_observer_stops_the_run(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    answers = iter([SERVED, (OTHER_DIGEST, runner.RUNTIME_VERSION)])

    def drifting(*_: object) -> Callable[[], tuple[str, str]]:
        return lambda: next(answers)

    fake = FakeOpenAI(replies=[FINAL] * 200)

    code = call(setup, ["--run"], observer_factory=drifting, client_factory=fake_client(fake))

    assert capsys.readouterr().out == "stopped_on=model_drift started=1 completed=0 failed=1\n"
    assert code == runner.EXIT_INCOMPLETE
    assert not setup.lock.exists()
    reading = read_run(the_run(setup))
    assert [line["record_type"] for line in reading.lines] == ["trial_started", "withheld_trial"]


def test_an_observer_that_cannot_be_built_refuses_before_any_client(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(*_: object) -> Any:
        raise ModelUnobservableError("the endpoint is not a loopback endpoint")

    code = call(setup, ["--run"], observer_factory=refuse, client_factory=never)

    assert code == runner.EXIT_REFUSED
    assert capsys.readouterr().out == "refused: the model observer could not be built\n"
    assert not setup.lock.exists()


def test_a_lock_that_cannot_be_removed_is_reported_and_fails_the_run(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real_unlink = Path.unlink

    def stuck(self: Path, missing_ok: bool = False) -> None:
        if self.name == LOCK_NAME:
            raise OSError(CANARY)
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", stuck)
    fake = FakeOpenAI(replies=[FINAL] * 200)

    code = call(setup, ["--run"], client_factory=fake_client(fake))

    out = capsys.readouterr().out
    assert code == runner.EXIT_FAILED
    assert out.splitlines()[-1] == f"failed: {LOCK_NAME} could not be removed; remove it by hand"
    assert CANARY not in out
    real_unlink(setup.lock)


# --------------------------------------------------------------------------- #
# the real client and observer, over a fake last hop
# --------------------------------------------------------------------------- #


@dataclass
class FakeServer:
    """The loopback server as the client and the observer see it, after the last real hop."""

    requests: list[httpx.Request] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/api/version":
            body = json.dumps({"version": runner.RUNTIME_VERSION}).encode()
            return httpx.Response(200, stream=httpx.ByteStream(body), request=request)
        if path == "/api/tags":
            models = [{"name": f"{runner.MODEL_TAG}:latest", "digest": PROBE_DIGEST}]
            body = json.dumps({"models": models}).encode()
            return httpx.Response(200, stream=httpx.ByteStream(body), request=request)
        if path == "/v1/chat/completions":
            return httpx.Response(200, json=_completion(FINAL), request=request)
        return httpx.Response(404, json={"error": CANARY}, request=request)


def _completion(content: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 0,
        "model": runner.MODEL_TAG,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def test_the_real_client_and_observer_share_one_loopback_endpoint(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server = FakeServer()
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda _self, request: server.handle(request)
    )

    code = runner.main(
        ["--run"],
        repository=setup.repo,
        bank_directory=setup.bank,
        observe_revision=lambda: REVISION,
    )

    assert capsys.readouterr().out == "stopped_on=none started=36 completed=36 failed=0\n"
    assert code == runner.EXIT_OK
    assert {(request.url.host, request.url.port) for request in server.requests} == {
        ("127.0.0.1", 11434)
    }
    paths = [request.url.path for request in server.requests]
    # Asked before the first trial and after each of the 36.
    assert paths.count("/api/version") == paths.count("/api/tags") == 37
    assert set(paths) == {"/api/version", "/api/tags", "/v1/chat/completions"}
    assert read_run(the_run(setup)).manifest["observer_kind"] == "real"
    assert not setup.lock.exists()


# --------------------------------------------------------------------------- #
# nothing a trial sends reaches a log, and the pilot must be 36 trials
# --------------------------------------------------------------------------- #

PROMPT_CANARY = "PROMPTCANARY3W"


def test_a_debug_log_holds_no_prompt_and_the_logger_levels_come_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    def mark(tasks: list[dict[str, Any]], _files: object) -> None:
        for task in tasks:
            task["prompt"] = f"Reference {PROMPT_CANARY}. {task['prompt']}"

    bank = _bank_dir(tmp_path, mark)
    monkeypatch.setattr(grounding_cohort, "FROZEN_BANK_SHA256", bank_sha256(bank))
    setup = Setup(repo=make_repo(tmp_path), bank=bank)
    server = FakeServer()
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda _self, request: server.handle(request)
    )
    # What an operator's environment might set: everything at DEBUG, two levels chosen by hand.
    caplog.set_level(logging.DEBUG)
    names = ("openai", "httpx", "httpcore")
    for logger in (logging.getLogger(name) for name in names):
        monkeypatch.setattr(logger, "level", logger.level)
    logging.getLogger("openai").setLevel(logging.DEBUG)
    logging.getLogger("httpx").setLevel(5)
    before = [logging.getLogger(name).level for name in names]

    code = runner.main(
        ["--run"],
        repository=setup.repo,
        bank_directory=setup.bank,
        observe_revision=lambda: REVISION,
    )

    out, err = capsys.readouterr()
    assert code == runner.EXIT_OK
    sent = [
        r.content.decode("utf-8") for r in server.requests if r.url.path.endswith("/completions")
    ]
    assert any(PROMPT_CANARY in body for body in sent), "the canary never reached a request"
    assert [r for r in caplog.records if PROMPT_CANARY in r.getMessage()] == []
    assert PROMPT_CANARY not in out + err
    assert [logging.getLogger(name).level for name in names] == before


@pytest.mark.parametrize(
    "case",
    [
        ([], "one-task-short"),
        ([], "one-task-extra"),
        (["--run"], "one-task-short"),
        (["--run"], "one-task-extra"),
    ],
)
def test_a_task_set_that_is_not_36_trials_is_refused_before_any_client(
    setup: Setup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    socket_attempts: list[object],
    case: tuple[list[str], str],
) -> None:
    argv, change = case
    real = runner.pilot_tasks

    def wrong(bank: Any) -> tuple[Any, ...]:
        tasks = real(bank)
        return tasks[:-1] if change == "one-task-short" else (*tasks, tasks[0])

    monkeypatch.setattr(runner, "pilot_tasks", wrong)

    code = call(setup, argv, observer_factory=never, client_factory=never, recorder_factory=never)

    assert code == runner.EXIT_REFUSED
    assert capsys.readouterr().out == "refused: the pilot is not 36 trials\n"
    assert socket_attempts == []
    assert not setup.lock.exists()
    assert not records_root(setup.repo).exists()
