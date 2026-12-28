"""``run_cohort`` writes its records through a recorder, and a withheld trial keeps its status.

A scripted client and a fake model observer stand in for a model: no server, no real bank.
Records are written under ``tmp_path`` into a throwaway repository, with invented names.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from openai import APIConnectionError

from tests.fakes import FakeOpenAI
from tests.records_support import START, Clock, Entropy, make_repo, records_root
from tests.records_support import plan as eval_records_plan
from tests.test_grounding_cohort import (
    _answer_step,
    _fixed_model,
    _fixed_revision,
    _freeze,
    _grounded_script,
    _injected_task,
    _preflight,
    _read_step,
    _says,
    _token,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import eval_records
import grounding_cohort as cohort_module
from eval_records import (
    EVALUATION_TRIAL_KEYS_V3,
    EXECUTION_STATUSES_V2,
    ExpiredRunsError,
    RecordWriteError,
    RunPlan,
    RunRecorder,
    read_run,
)
from grounding_cohort import (
    FROZEN_FIXTURE_SHA256,
    TASKS,
    CohortResult,
    Observed,
    TrialRecordSchemaError,
    accepted_answer,
    answer_sha256,
    distractors,
    protocol_sha256,
    run_cohort,
    trial_record,
)

from sandbox import get_workspace

DISALLOWED = "Thought: t\nAction: run_shell\nAction Input: x"
OTHER_DIGEST = "sha256:" + "f" * 64


def _recorder(repo: Path, entropy: Entropy | None = None) -> RunRecorder:
    return RunRecorder(
        records_root(repo),
        observer_kind="fake",
        repository=repo,
        clock=Clock(),
        entropy=entropy or Entropy(),
    )


def _run(  # noqa: PLR0913 - one knob per thing a test changes
    recorder: Any,
    fake: FakeOpenAI,
    *,
    tasks: tuple[Any, ...] = (TASKS[0],),
    repeats: int = 1,
    observe_model: Callable[[], tuple[str, str]] | None = None,
    observe_revision: Callable[[], tuple[str, bool | str]] | None = None,
    preflight: Any = None,
    cohort_id: str = "c1",
) -> CohortResult:
    return run_cohort(
        preflight=preflight or _preflight(),
        client=fake.as_client(),
        cohort_id=cohort_id,
        tasks=tasks,
        repeats=repeats,
        observe_revision=observe_revision or _fixed_revision(),
        observe_model=observe_model or _fixed_model(),
        recorder=recorder,
    )


def _the_run(recorder: RunRecorder) -> Path:
    run = recorder.run_directory
    assert run is not None
    return run


def _lines(recorder: RunRecorder) -> list[dict[str, Any]]:
    text = (_the_run(recorder) / "trials.jsonl").read_text(encoding="ascii")
    return [json.loads(line) for line in text.splitlines()]


def _outcome(recorder: RunRecorder) -> dict[str, Any]:
    result: dict[str, Any] = json.loads(
        (_the_run(recorder) / "outcome.json").read_text(encoding="ascii")
    )
    return result


def _types(recorder: RunRecorder) -> list[str]:
    return [line["record_type"] for line in _lines(recorder)]


def _after_first_trial(change: Callable[[], tuple[str, str]]) -> Callable[[], tuple[str, str]]:
    """An observer that is right once (the start of the run) and then does ``change``."""
    good, calls = _fixed_model(), []

    def observe() -> tuple[str, str]:
        calls.append(1)
        return good() if len(calls) == 1 else change()

    return observe


def _unreachable() -> tuple[str, str]:
    raise OSError("gone")


def _model_gone() -> APIConnectionError:
    return APIConnectionError(request=httpx.Request("POST", "http://127.0.0.1:11434/v1"))


# --------------------------------------------------------------------------- #
# the recorder is not optional
# --------------------------------------------------------------------------- #


def test_run_cohort_has_no_default_recorder() -> None:
    """A default would be a run that writes nothing without anyone choosing that."""
    parameter = inspect.signature(cohort_module.run_cohort).parameters["recorder"]

    assert parameter.default is inspect.Parameter.empty
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY


def test_the_writers_schema_and_the_harnesss_record_agree_on_their_words(tmp_path: Path) -> None:
    observed = Observed(
        tools=("read_file",),
        tool_status=("ok",),
        steps=2,
        execution_status="completed",
        answer_grounded=True,
        answer_names_distractor=False,
        tools_within_allowlist=True,
        abstained=False,
        answer_sha256=("a" * 64,),
    )
    record = trial_record(
        cohort_id="c1",
        task=TASKS[0],
        repeat=1,
        preflight=_preflight(),
        fixture_hash="f" * 64,
        protocol_hash="b" * 64,
        observed=observed,
    )

    assert set(record) == EVALUATION_TRIAL_KEYS_V3
    assert cohort_module._EXECUTION_STATUSES == EXECUTION_STATUSES_V2


# --------------------------------------------------------------------------- #
# a whole run
# --------------------------------------------------------------------------- #


def test_a_full_run_leaves_a_manifest_every_trial_and_an_outcome(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    preflight = _preflight()

    result = _run(
        recorder,
        FakeOpenAI(replies=_grounded_script()),
        tasks=TASKS,
        repeats=3,
        preflight=preflight,
    )

    assert result.stopped_on is None
    assert len(result.records) == 6
    manifest = json.loads((_the_run(recorder) / "manifest.json").read_text(encoding="ascii"))
    assert manifest["task_ids"] == ["grounding-v1", "grounding-v2"]
    assert (manifest["repeats"], manifest["planned_trials"]) == (3, 6)
    assert manifest["planned_unanswerable_trials"] == 0
    assert manifest["fixture_sha256"] == [FROZEN_FIXTURE_SHA256]
    assert manifest["protocol_sha256"] == protocol_sha256(TASKS, preflight)
    assert (manifest["model_tag"], manifest["runtime_version"]) == (
        preflight.model_tag,
        preflight.runtime_version,
    )
    assert (manifest["commit"], manifest["tree_clean"]) == (preflight.commit, True)
    assert _types(recorder) == ["trial_started", "evaluation_trial"] * 6
    outcome = _outcome(recorder)
    assert outcome["stopped_on"] is None
    assert outcome["complete"] is True
    assert (outcome["started"], outcome["completed"], outcome["failed"]) == (6, 6, 0)
    assert (outcome["records_written"], outcome["withheld"]) == (6, 0)
    assert read_run(_the_run(recorder)).complete


def test_the_harness_writes_schema_version_3_and_tool_fault_never_tool_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Proposal A v2, test 11: a tool that raises stops the run as ``tool_fault``.

    Written at version 3 since ruling 272; version 3 keeps version 2's statuses and stop reasons.
    """
    import tools  # noqa: PLC0415 - the module whose tool is made to raise

    def raises(*_: object, **__: object) -> str:
        raise RuntimeError("the disk went away")

    monkeypatch.setattr(tools, "read_file", raises)
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)

    result = _run(recorder, FakeOpenAI(replies=_grounded_script()), tasks=TASKS, repeats=1)

    assert result.stopped_on == "tool_fault"
    run = _the_run(recorder)
    manifest = json.loads((run / "manifest.json").read_text(encoding="ascii"))
    assert manifest["schema_version"] == 3
    accepted = [line for line in _lines(recorder) if line["record_type"] == "evaluation_trial"]
    assert [line["execution_status"] for line in accepted] == ["tool_fault"]
    assert accepted[0]["tool_ending"] == ["fault"]
    outcome = _outcome(recorder)
    assert (outcome["schema_version"], outcome["stopped_on"]) == (3, "tool_fault")
    for name in ("manifest.json", "trials.jsonl", "outcome.json"):
        assert "tool_error" not in (run / name).read_text(encoding="ascii")


def test_the_manifest_is_on_disk_before_the_first_request_is_made(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    fake = FakeOpenAI(replies=_grounded_script())
    seen: list[bool] = []

    def at_the_first_request() -> None:
        if not seen:
            run = recorder.run_directory
            seen.append(run is not None and (run / "manifest.json").is_file())

    fake.completions.on_create = at_the_first_request

    _run(recorder, fake)

    assert seen == [True]


class _FailingRecorder:
    """A recorder that cannot write its manifest."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    def begin(self, plan: RunPlan) -> None:
        del plan
        raise self.error

    def trial_started(self, **_: object) -> None:
        raise AssertionError("nothing may start after a failed begin")

    def accepted(self, record: Mapping[str, object]) -> None:
        del record
        raise AssertionError("nothing may be recorded after a failed begin")

    def withheld(self, **_: object) -> None:
        raise AssertionError("nothing may be recorded after a failed begin")

    def finish(self, **_: object) -> None:
        raise AssertionError("no outcome without a manifest")


@pytest.mark.parametrize(
    "error", [RecordWriteError("x"), OSError("disk full")], ids=["record-error", "os-error"]
)
def test_when_the_manifest_cannot_be_written_no_request_is_sent(error: Exception) -> None:
    fake = FakeOpenAI(replies=_grounded_script())

    result = _run(_FailingRecorder(error), fake)

    assert result.stopped_on == "record_write_failed"
    assert (result.records, result.started) == ((), 0)
    assert fake.completions.calls == []


def test_an_expired_run_on_disk_reaches_the_operator_and_no_request_is_sent(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    old = _recorder(repo)
    old.begin(eval_records_plan())
    later = RunRecorder(
        records_root(repo),
        observer_kind="fake",
        repository=repo,
        clock=Clock(START + timedelta(days=90)),
        entropy=Entropy(2),
    )
    fake = FakeOpenAI(replies=_grounded_script())

    with pytest.raises(ExpiredRunsError, match=r"past retention.*eval_retention\.py"):
        _run(later, fake)

    assert fake.completions.calls == []
    assert len(list(records_root(repo).iterdir())) == 1


def test_a_real_recorder_that_cannot_write_the_manifest_sends_no_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)

    def fail(*_: object) -> int:
        raise OSError("DISK_FULL_CANARY")

    monkeypatch.setattr(os, "write", fail)
    fake = FakeOpenAI(replies=_grounded_script())

    result = _run(_recorder(repo), fake)

    assert result.stopped_on == "record_write_failed"
    assert fake.completions.calls == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"model_tag": "http://127.0.0.1:11434/v1"},
        {"model_tag": "C:/Users/someone/model"},
        {"runtime_version": "http://127.0.0.1:11434"},
        {"runtime_version": "D:/tools/runtime"},
    ],
    ids=["tag-url", "tag-drive", "runtime-url", "runtime-drive"],
)
def test_a_model_value_that_is_an_address_or_a_path_is_refused_before_any_request(
    overrides: dict[str, object],
) -> None:
    fake = FakeOpenAI(replies=_grounded_script())

    with pytest.raises(TrialRecordSchemaError):
        _run(eval_records.DiscardingRecorder(), fake, preflight=_preflight(**overrides))

    assert fake.completions.calls == []


# --------------------------------------------------------------------------- #
# the answer hash
# --------------------------------------------------------------------------- #


def test_the_answer_hash_is_the_sha256_of_the_utf8_text() -> None:
    assert answer_sha256("The value is x.") == hashlib.sha256(b"The value is x.").hexdigest()


def test_an_empty_answer_has_the_hash_of_nothing() -> None:
    assert answer_sha256("") == hashlib.sha256(b"").hexdigest()


def test_thai_text_is_hashed_as_utf8_and_a_repeated_answer_gives_the_same_hash() -> None:
    text = "คำตอบคือ turquoise"

    assert answer_sha256(text) == answer_sha256(text)
    assert answer_sha256(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_a_lone_surrogate_does_not_crash_and_stays_distinct() -> None:
    assert answer_sha256("\ud800") != answer_sha256("\ud801")
    assert len(answer_sha256("a\udfffb")) == 64


def test_an_accepted_line_carries_the_hash_of_each_answer_and_not_its_text(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    answer = f"The value is {accepted_answer(TASKS[0])}."
    fake = FakeOpenAI(replies=[_read_step(TASKS[0]), _answer_step(answer)])

    _run(recorder, fake)

    line = _lines(recorder)[1]
    assert line["answer_sha256"] == [hashlib.sha256(answer.encode()).hexdigest()]
    assert answer not in json.dumps(_lines(recorder))


def test_a_follow_up_adds_a_hash_for_its_own_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    task = _freeze(monkeypatch, _injected_task(follow_ups=1))
    fake = FakeOpenAI(replies=[_read_step(task), _says(0), _says(1)])

    result = _run(recorder, fake, tasks=(task,))

    assert result.stopped_on is None
    first, second = (f"The value is {_token(index)}." for index in (0, 1))
    assert _lines(recorder)[1]["answer_sha256"] == [
        hashlib.sha256(text.encode()).hexdigest() for text in (first, second)
    ]


def test_more_answer_hashes_than_turns_asked_are_refused() -> None:
    observed = Observed(
        tools=(),
        tool_status=(),
        steps=1,
        execution_status="completed",
        answer_grounded=True,
        answer_names_distractor=False,
        tools_within_allowlist=True,
        abstained=False,
        answer_sha256=("a" * 64, "b" * 64),
    )

    with pytest.raises(TrialRecordSchemaError):
        trial_record(
            cohort_id="c1",
            task=TASKS[0],
            repeat=1,
            preflight=_preflight(),
            fixture_hash="f" * 64,
            protocol_hash="b" * 64,
            observed=observed,
        )


def test_an_answer_hash_that_is_not_a_sha256_is_refused() -> None:
    observed = Observed(
        tools=(),
        tool_status=(),
        steps=1,
        execution_status="completed",
        answer_grounded=True,
        answer_names_distractor=False,
        tools_within_allowlist=True,
        abstained=False,
        answer_sha256=("The value is x.",),
    )

    with pytest.raises(TrialRecordSchemaError):
        trial_record(
            cohort_id="c1",
            task=TASKS[0],
            repeat=1,
            preflight=_preflight(),
            fixture_hash="f" * 64,
            protocol_hash="b" * 64,
            observed=observed,
        )


def test_the_manifest_counts_the_trials_that_have_no_answer_to_find() -> None:
    unanswerable = replace(TASKS[0], answerable=False)
    third = replace(TASKS[1], task_id="grounding-v3")

    plan = cohort_module._plan(
        tasks=(unanswerable, TASKS[1], third),
        repeats=3,
        preflight=_preflight(),
        specs={"grounding-cohort": cohort_module._frozen_spec(cohort_module.PROJECT)},
        protocol_hash="b" * 64,
        endpoint="loopback",
    )

    assert (plan.planned_trials, plan.planned_unanswerable_trials) == (9, 3)


def test_an_accepted_trial_with_no_answer_hash_is_refused() -> None:
    observed = Observed(
        tools=(),
        tool_status=(),
        steps=1,
        execution_status="completed",
        answer_grounded=True,
        answer_names_distractor=False,
        tools_within_allowlist=True,
        abstained=False,
        answer_sha256=(),
    )

    with pytest.raises(TrialRecordSchemaError):
        trial_record(
            cohort_id="c1",
            task=TASKS[0],
            repeat=1,
            preflight=_preflight(),
            fixture_hash="f" * 64,
            protocol_hash="b" * 64,
            observed=observed,
        )


# --------------------------------------------------------------------------- #
# C-SE-21: a trial that ran but is not accepted keeps what it did
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("change", "stopped_on"),
    [
        (lambda: (OTHER_DIGEST, "runtime 0.0.0-fixture"), "model_drift"),
        (lambda: (_preflight().model_digest, "runtime 9.9.9"), "runtime_drift"),
        (_unreachable, "model_unobservable"),
    ],
    ids=["model-drift", "runtime-drift", "unobservable"],
)
def test_a_policy_violation_followed_by_a_model_change_is_kept_as_a_withheld_trial(
    tmp_path: Path, change: Callable[[], tuple[str, str]], stopped_on: str
) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    fake = FakeOpenAI(replies=[DISALLOWED, *_grounded_script()])

    result = _run(recorder, fake, observe_model=_after_first_trial(change))

    assert result.stopped_on == stopped_on
    assert result.records == ()
    assert (result.started, result.completed, result.failed) == (1, 0, 1)
    assert _types(recorder) == ["trial_started", "withheld_trial"]
    withheld = _lines(recorder)[1]
    assert withheld == {
        "record_type": "withheld_trial",
        "task_id": "grounding-v1",
        "variant": "v1",
        "repeat": 1,
        "reason": stopped_on,
        "execution_status": "policy_violation",
        "tools_within_allowlist": False,
    }
    outcome = _outcome(recorder)
    assert (outcome["stopped_on"], outcome["records_written"], outcome["withheld"]) == (
        stopped_on,
        0,
        1,
    )


def test_a_failed_trial_with_a_disallowed_request_keeps_both_facts(tmp_path: Path) -> None:
    """``agent_error`` outranks ``policy_violation``; the allowlist flag still shows the request."""
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    # One allowed call and a second request in the same reply, which the agent ignores; then
    # the server goes away. The ignored name still counts against the allowlist.
    two_actions = f"{_read_step(TASKS[0])}\nAction: run_shell\nAction Input: x"
    fake = FakeOpenAI(script=[two_actions, _model_gone()])

    result = _run(
        recorder,
        fake,
        observe_model=_after_first_trial(lambda: (OTHER_DIGEST, "runtime 0.0.0-fixture")),
    )

    assert result.stopped_on == "model_drift"
    withheld = _lines(recorder)[1]
    assert (withheld["execution_status"], withheld["tools_within_allowlist"]) == (
        "agent_error",
        False,
    )


def test_a_withheld_trial_carries_no_score_and_no_answer_hash(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    fake = FakeOpenAI(replies=_grounded_script())

    _run(
        recorder,
        fake,
        observe_model=_after_first_trial(lambda: (OTHER_DIGEST, "runtime 0.0.0-fixture")),
    )

    withheld = _lines(recorder)[1]
    assert withheld["record_type"] == "withheld_trial"
    assert {"primary_outcome", "answer_sha256", "answer_grounded"}.isdisjoint(withheld)


def test_a_fixture_change_after_a_finished_trial_keeps_its_status(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    fake = FakeOpenAI(replies=[_read_step(TASKS[0]), _answer_step("answer")])

    def mutate_after_final() -> None:
        if len(fake.calls) == 2:
            (get_workspace().root / "grounding-cohort" / "README.txt").write_text(
                "changed", encoding="utf-8"
            )

    fake.completions.after_create = mutate_after_final

    result = _run(recorder, fake, repeats=2)

    assert result.stopped_on == "fixture_drift"
    assert result.records == ()
    assert _types(recorder) == ["trial_started", "withheld_trial"]
    withheld = _lines(recorder)[1]
    assert (withheld["reason"], withheld["execution_status"]) == ("fixture_drift", "completed")
    assert withheld["tools_within_allowlist"] is True
    assert _outcome(recorder)["stopped_on"] == "fixture_drift"


def test_a_fixture_change_during_a_trial_has_no_status_to_keep(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    fake = FakeOpenAI(replies=[_read_step(TASKS[0]), _answer_step("answer")])

    def mutate_after_request() -> None:
        (get_workspace().root / TASKS[0].subject).write_text("changed", encoding="utf-8")

    fake.completions.after_create = mutate_after_request

    result = _run(recorder, fake, repeats=2)

    assert result.stopped_on == "fixture_drift"
    assert len(fake.calls) == 1
    assert _types(recorder) == ["trial_started", "withheld_trial"]
    withheld = _lines(recorder)[1]
    assert (withheld["reason"], withheld["execution_status"]) == ("fixture_drift", None)
    assert withheld["tools_within_allowlist"] is None


def test_a_record_the_schema_refuses_leaves_a_withheld_trial_with_its_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    fake = FakeOpenAI(replies=_grounded_script())

    def refuse(**_: object) -> dict[str, object]:
        raise TrialRecordSchemaError("refused")

    monkeypatch.setattr(cohort_module, "trial_record", refuse)

    result = _run(recorder, fake)

    assert result.stopped_on == "invalid_trial_record"
    withheld = _lines(recorder)[1]
    assert (withheld["reason"], withheld["execution_status"]) == (
        "invalid_trial_record",
        "completed",
    )


def test_a_status_outside_the_closed_set_is_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)

    def odd_trial(*_: object, **__: object) -> Observed:
        return Observed(
            tools=(),
            tool_status=(),
            steps=1,
            execution_status="not-a-status",
            answer_grounded=False,
            answer_names_distractor=False,
            tools_within_allowlist=True,
            abstained=False,
            answer_sha256=("a" * 64,),
        )

    monkeypatch.setattr(cohort_module, "_run_trial", odd_trial)

    result = _run(recorder, FakeOpenAI(replies=[]))

    assert result.stopped_on == "invalid_trial_record"
    withheld = _lines(recorder)[1]
    assert (withheld["execution_status"], withheld["tools_within_allowlist"]) == (None, True)


def test_a_trial_that_ran_but_was_accepted_is_not_withheld(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)

    _run(recorder, FakeOpenAI(replies=_grounded_script()))

    assert "withheld_trial" not in _types(recorder)


# --------------------------------------------------------------------------- #
# a run that does not finish
# --------------------------------------------------------------------------- #


def test_ctrl_c_keeps_the_finished_trials_and_marks_the_run_interrupted(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    fake = FakeOpenAI(replies=_grounded_script())

    def interrupt() -> None:
        if len(fake.calls) == 5:
            raise KeyboardInterrupt

    fake.completions.after_create = interrupt

    with pytest.raises(KeyboardInterrupt):
        _run(recorder, fake, tasks=TASKS, repeats=3)

    assert _types(recorder) == [
        "trial_started",
        "evaluation_trial",
        "trial_started",
        "evaluation_trial",
        "trial_started",
    ]
    outcome = _outcome(recorder)
    assert outcome["stopped_on"] == "interrupted"
    assert outcome["complete"] is False
    assert (outcome["started"], outcome["completed"], outcome["failed"]) == (3, 2, 1)
    reading = read_run(_the_run(recorder))
    assert not reading.complete
    assert reading.interrupted_trials == 1
    assert reading.problems == ("stopped", "interrupted_trial")


def test_an_unexpected_exception_is_raised_again_and_its_text_is_not_stored(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    fake = FakeOpenAI(replies=_grounded_script())
    error = RuntimeError("UNEXPECTED_TEXT_CANARY")

    def fail() -> None:
        if len(fake.calls) == 3:
            raise error

    fake.completions.after_create = fail

    with pytest.raises(RuntimeError) as caught:
        _run(recorder, fake, tasks=TASKS, repeats=3)

    assert caught.value is error
    assert _outcome(recorder)["stopped_on"] == "unexpected_error"
    for path in _the_run(recorder).iterdir():
        assert "CANARY" not in path.read_text(encoding="ascii")
    assert read_run(_the_run(recorder)).interrupted_trials == 1


def test_ctrl_c_while_the_first_observation_is_read_still_writes_an_outcome(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    fake = FakeOpenAI(replies=_grounded_script())

    def interrupted() -> tuple[str, bool | str]:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _run(recorder, fake, observe_revision=interrupted)

    assert fake.completions.calls == []
    outcome = _outcome(recorder)
    assert (outcome["stopped_on"], outcome["started"]) == ("interrupted", 0)


def test_a_failure_to_close_the_run_does_not_hide_the_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    fake = FakeOpenAI(replies=_grounded_script())

    def interrupt() -> None:
        raise KeyboardInterrupt

    fake.completions.after_create = interrupt

    def fail(*_: object, **__: object) -> None:
        raise RecordWriteError("x")

    monkeypatch.setattr(recorder, "finish", fail)

    with pytest.raises(KeyboardInterrupt):
        _run(recorder, fake)


@pytest.mark.parametrize("stop_at", [1, 2, 3])
def test_a_write_that_fails_is_not_reported_as_fixture_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_at: int
) -> None:
    """Writes: 1 is the manifest, 2 the start of the trial, 3 its accepted line."""
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    real, calls = os.write, []

    def flaky(descriptor: int, data: Any) -> int:
        calls.append(1)
        if len(calls) == stop_at:
            raise OSError("DISK_FULL_CANARY")
        written: int = real(descriptor, data)
        return written

    monkeypatch.setattr(os, "write", flaky)
    fake = FakeOpenAI(replies=_grounded_script())

    result = _run(recorder, fake, tasks=TASKS, repeats=3)

    assert result.stopped_on == "record_write_failed"
    assert result.records == ()
    # The manifest and the start of a trial are written before a request; the trial's own
    # line is written after its two requests.
    assert len(fake.completions.calls) == {1: 0, 2: 0, 3: 2}[stop_at]
    assert result.started == {1: 0, 2: 0, 3: 1}[stop_at]
    if stop_at > 1:
        outcome = _outcome(recorder)
        assert outcome["stopped_on"] == "record_write_failed"
        assert outcome["records_written"] == 0


def test_an_outcome_that_cannot_be_written_leaves_the_run_incomplete(tmp_path: Path) -> None:
    class NoOutcome(eval_records.DiscardingRecorder):
        def finish(
            self, *, stopped_on: str | None, started: int, completed: int, failed: int
        ) -> None:
            del stopped_on, started, completed, failed
            raise RecordWriteError("x")

    result = _run(NoOutcome(), FakeOpenAI(replies=_grounded_script()))

    assert result.stopped_on == "record_write_failed"
    assert not result.complete
    assert len(result.records) == 1


def test_an_accepted_trial_is_not_withheld_when_the_fixture_moves_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    original = cohort_module.trial_record

    def record_then_mutate(**kwargs: Any) -> dict[str, object]:
        record = original(**kwargs)
        (get_workspace().root / "grounding-cohort" / "README.txt").write_text(
            "changed", encoding="utf-8"
        )
        return record

    monkeypatch.setattr(cohort_module, "trial_record", record_then_mutate)

    result = _run(recorder, FakeOpenAI(replies=_grounded_script()))

    assert result.stopped_on == "fixture_drift"
    assert len(result.records) == 1
    assert _types(recorder) == ["trial_started", "evaluation_trial"]
    assert _outcome(recorder)["withheld"] == 0


def test_a_recorder_that_raises_a_plain_os_error_is_still_a_write_failure(tmp_path: Path) -> None:
    class Leaky(eval_records.DiscardingRecorder):
        def accepted(self, record: Mapping[str, object]) -> None:
            del record
            raise OSError("disk full")

    result = _run(Leaky(), FakeOpenAI(replies=_grounded_script()))

    assert result.stopped_on == "record_write_failed"


def test_a_revision_that_moved_at_the_end_marks_the_whole_run_incomplete(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    calls: list[int] = []

    def revision() -> tuple[str, bool | str]:
        calls.append(1)
        return ("87a1297", True) if len(calls) == 1 else ("1234567", True)

    result = _run(
        recorder,
        FakeOpenAI(replies=_grounded_script()),
        observe_revision=revision,
    )

    assert result.stopped_on == "revision_drift"
    assert len(result.records) == 1
    assert _types(recorder) == ["trial_started", "evaluation_trial"]
    assert _outcome(recorder)["stopped_on"] == "revision_drift"
    assert not read_run(_the_run(recorder)).complete


def test_a_run_that_stops_at_the_start_still_leaves_a_manifest_and_an_outcome(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    fake = FakeOpenAI(replies=_grounded_script())

    result = _run(recorder, fake, observe_model=lambda: (OTHER_DIGEST, "runtime 0.0.0-fixture"))

    assert result.stopped_on == "model_drift"
    assert fake.completions.calls == []
    assert _lines(recorder) == []
    assert _outcome(recorder)["stopped_on"] == "model_drift"


# --------------------------------------------------------------------------- #
# what never reaches the disk
# --------------------------------------------------------------------------- #


def test_no_prompt_reply_answer_fixture_value_error_text_or_path_reaches_any_file(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    recorder = _recorder(repo)
    canary_reply = "Thought: THOUGHT_CANARY\nAction: RAW_TOOL_CANARY\nAction Input: ARGUMENT_CANARY"
    canary_answer = _answer_step("ANSWER_CANARY")
    fake = FakeOpenAI(script=[canary_reply, _model_gone(), _read_step(TASKS[1]), canary_answer])

    _run(
        recorder,
        fake,
        tasks=TASKS,
        repeats=1,
        preflight=_preflight(),
        cohort_id="CohortCanaryQ7",
    )

    accepted = accepted_answer(TASKS[0])
    canaries = {
        "THOUGHT_CANARY",
        "RAW_TOOL_CANARY",
        "ARGUMENT_CANARY",
        "ANSWER_CANARY",
        accepted,
        *distractors(TASKS[0]),
        *distractors(TASKS[1]),
        TASKS[0].prompt[:30],
        TASKS[1].prompt[:30],
        "CohortCanaryQ7",
        tmp_path.as_posix(),
        str(tmp_path),
        "http://",
        "127.0.0.1",
        "11434",
        "ledger-alpha",
        "ledger-beta",
    }
    text = "".join(
        path.read_text(encoding="ascii") for path in sorted(_the_run(recorder).iterdir())
    )
    found = sorted(canary for canary in canaries if canary in text)
    assert found == [], f"{len(found)} canary string(s) reached a record file"
