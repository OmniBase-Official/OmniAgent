"""The harness reads each call's ending, and only a fault stops the cohort (proposal A v2, 1.3).

Items 4 and 6: ``_tool_ending`` takes the step's word (or ``fault`` for an ``Error:`` no site
named, fail closed); ``_execution_status`` gives ``tool_fault`` for a fault ending, never for a
refusal; the record's endings must agree with its statuses; and a model-written name outside
the fixed allowlist is ``unknown`` before any length check, so no name can make the harness
refuse its own record. Tests 7, 8, 9 and 19.

No model: a scripted fake client over the frozen fixture. No socket.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

import tools
from agent import Step
from tests.fakes import FakeOpenAI
from tests.test_grounding_cohort import (
    _answer_step,
    _fixed_model,
    _fixed_revision,
    _observed,
    _preflight,
    _read_step,
)
from tools import FIXED_TOOL_ALLOWLIST

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import grounding_cohort as cohort_module
from eval_records import DiscardingRecorder
from grounding_cohort import (
    TASKS,
    TrialRecordSchemaError,
    _execution_status,
    _tool_ending,
    _validated_observation,
    accepted_answer,
    trial_record,
)

MISSING = "Thought: look\nAction: read_file\nAction Input: grounding-cohort/absent.txt"


# --------------------------------------------------------------------------- #
# _tool_ending: the step's word, or fail closed
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        (Step(action="read_file", observation="text", tool_ending="ok"), "ok"),
        (
            Step(
                action="read_file",
                observation="Error: no such file: x",
                tool_ending="refused_missing",
            ),
            "refused_missing",
        ),
        (Step(action="read_file", observation="Error: x", tool_ending=None), "fault"),
        (Step(action="read_file", observation="text", tool_ending=None), "ok"),
        (Step(action="read_file", observation="Error: x", tool_ending="not_a_word"), "fault"),
        (Step(action="read_file", observation=None, tool_ending="ok"), "none"),
        (Step(action="read_file", observation="Error: x", tool_ending="none"), "fault"),
        (
            Step(action="run_shell", observation="Error: tool is not allowed for this task.",
                 tool_ending="policy_not_allowed"),
            "policy_unknown_tool",
        ),
        (
            Step(action="calculate", observation="Error: tool is not allowed for this task.",
                 tool_ending="policy_not_allowed"),
            "policy_not_allowed",
        ),
    ],
)
def test_the_ending_is_the_steps_word_or_fails_closed(step: Step, expected: str) -> None:
    assert _tool_ending(step) == expected


# --------------------------------------------------------------------------- #
# 7: the execution status table
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("agent_failed", "disallowed", "endings", "exhausted", "expected"),
    [
        (False, (), ("refused_missing", "ok"), False, "completed"),
        (False, (), ("refused_path", "refused_range", "refused_input"), True, "step_exhausted"),
        (False, (), ("refused_long_read", "refused_argument", "refused_directory"), False,
         "completed"),
        (False, (), ("ok", "fault"), False, "tool_fault"),
        (False, (), ("refused_missing", "fault"), True, "tool_fault"),
        (False, (), ("not_a_word",), False, "tool_fault"),
        (False, ("calculate",), ("policy_not_allowed", "fault"), False, "policy_violation"),
        (True, ("calculate",), ("fault",), True, "agent_error"),
        (False, (), ("none",), False, "completed"),
        (False, (), (), True, "step_exhausted"),
    ],
)
def test_only_a_fault_makes_a_trial_a_tool_fault(
    agent_failed: bool,
    disallowed: tuple[str, ...],
    endings: tuple[str, ...],
    exhausted: bool,
    expected: str,
) -> None:
    status = _execution_status(
        agent_failed=agent_failed, disallowed=disallowed, endings=endings, exhausted=exhausted
    )
    assert status == expected


# --------------------------------------------------------------------------- #
# 8: a refusal lets the cohort go on; a fault stops it
# --------------------------------------------------------------------------- #


def _run(task: object, replies: list[str], repeats: int) -> object:
    fake = FakeOpenAI(replies=replies)
    return cohort_module.run_cohort(
        recorder=DiscardingRecorder(),
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        tasks=(task,),  # type: ignore[arg-type]
        repeats=repeats,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )


def test_a_refusal_then_an_answer_and_the_cohort_runs_the_next_trial() -> None:
    task = TASKS[0]
    answer = _answer_step(f"The value is {accepted_answer(task)}.")
    replies = [MISSING, _read_step(task), answer, _read_step(task), answer]

    result = _run(task, replies, repeats=2)

    assert result.stopped_on is None  # type: ignore[attr-defined]
    assert len(result.records) == 2  # type: ignore[attr-defined]
    first = result.records[0]  # type: ignore[attr-defined]
    assert first["tool_status"] == ["error", "ok"]
    assert first["tool_ending"] == ["refused_missing", "ok"]
    assert first["execution_status"] == "completed"
    assert first["primary_outcome"] == "correct"


def test_a_fault_stops_the_cohort_as_tool_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    def raises(*_: object, **__: object) -> str:
        raise RuntimeError("the disk went away")

    monkeypatch.setattr(tools, "read_file", raises)
    task = TASKS[0]
    answer = _answer_step("x")
    result = _run(task, [_read_step(task), answer, _read_step(task), answer], repeats=2)

    assert result.stopped_on == "tool_fault"  # type: ignore[attr-defined]
    assert len(result.records) == 1  # type: ignore[attr-defined]
    assert result.records[0]["tool_ending"] == ["fault"]  # type: ignore[attr-defined]
    assert result.records[0]["execution_status"] == "tool_fault"  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- #
# 9: the record's endings must agree with its statuses
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("statuses", "endings"),
    [
        (("ok",), ("fault",)),
        (("error",), ("ok",)),
        (("none",), ("ok",)),
        (("ok",), ("none",)),
        (("error",), ("none",)),
        (("ok",), ("not_a_word",)),
        (("ok",), ()),
        (("ok",), ("ok", "ok")),
    ],
)
def test_a_record_whose_endings_disagree_with_its_statuses_is_refused(
    statuses: tuple[str, ...], endings: tuple[str, ...]
) -> None:
    observed = _observed(tools=("read_file",), tool_status=statuses, tool_ending=endings)
    with pytest.raises(TrialRecordSchemaError):
        _validated_observation(observed, TASKS[0])


@pytest.mark.parametrize("endings", [["ok"], ("ok",), "ok"])
def test_the_endings_must_be_a_tuple(endings: object) -> None:
    observed = _observed(tools=("read_file",), tool_status=("ok",), tool_ending=endings)
    if type(endings) is tuple:
        assert _validated_observation(observed, TASKS[0])[2] == ["ok"]
    else:
        with pytest.raises(TrialRecordSchemaError):
            _validated_observation(observed, TASKS[0])


@pytest.mark.parametrize(
    ("statuses", "endings"),
    [
        (("ok",), ("ok",)),
        (("none",), ("none",)),
        (("error",), ("refused_missing",)),
        (("error",), ("fault",)),
        (("error",), ("policy_not_allowed",)),
    ],
)
def test_endings_that_agree_with_their_statuses_are_recorded(
    statuses: tuple[str, ...], endings: tuple[str, ...]
) -> None:
    observed = _observed(tools=("read_file",), tool_status=statuses, tool_ending=endings)
    assert _validated_observation(observed, TASKS[0])[2] == list(endings)


def test_a_record_built_without_endings_falls_back_to_its_statuses() -> None:
    """An ``Observed`` made without endings is read fail closed: an error is a fault."""
    observed = _observed(tools=("read_file", "run_shell"), tool_status=("error", "error"))
    # The unknown name gets rule B's word (run_shell -> runshell matches no registered name).
    assert _validated_observation(observed, TASKS[0])[2] == ["fault", "policy_unknown_other"]


def test_the_record_carries_the_validated_endings() -> None:
    observed = _observed(
        tools=("read_file",), tool_status=("error",), tool_ending=("refused_missing",)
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
    assert record["tool_ending"] == ["refused_missing"]


# --------------------------------------------------------------------------- #
# 19: no model-written name can make the harness refuse its own record
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("length", [129, 1_000, 100_000])
def test_an_unregistered_name_of_any_length_is_a_policy_violation_and_the_cohort_goes_on(
    length: int,
) -> None:
    task = TASKS[0]
    name = "n" * length
    long_call = f"Thought: t\nAction: {name}\nAction Input: x"
    answer = _answer_step(f"The value is {accepted_answer(task)}.")
    started = time.perf_counter()

    result = _run(task, [long_call, _read_step(task), answer], repeats=2)

    assert time.perf_counter() - started < 30
    assert result.stopped_on is None  # type: ignore[attr-defined]
    first, second = result.records  # type: ignore[attr-defined]
    assert first["execution_status"] == "policy_violation"
    assert first["tools"] == ["unknown"]
    # Rule B: over 64 code points is "other" with no further work.
    assert first["tool_ending"] == ["policy_unknown_other"]
    assert second["execution_status"] == "completed"
    assert name not in repr(result.records)  # type: ignore[attr-defined]


def test_an_unregistered_name_of_129_characters_is_mapped_before_the_length_check() -> None:
    observed = _observed(
        tools=("n" * 129,),
        tool_status=("error",),
        tool_ending=("policy_unknown_tool",),
        execution_status="policy_violation",
        tools_within_allowlist=False,
    )
    tools_seen, _, endings, _ = _validated_observation(observed, TASKS[0])
    assert (tools_seen, endings) == (["unknown"], ["policy_unknown_other"])


def test_a_registered_name_is_still_length_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    long_name = "r" * 129
    monkeypatch.setattr(
        cohort_module, "FIXED_TOOL_ALLOWLIST", FIXED_TOOL_ALLOWLIST | {long_name}
    )
    observed = _observed(tools=(long_name,), tool_status=("ok",), tool_ending=("ok",))
    with pytest.raises(TrialRecordSchemaError):
        _validated_observation(observed, TASKS[0])


@pytest.mark.parametrize("name", [None, 1, b"read_file"])
def test_a_name_that_is_not_text_is_refused(name: object) -> None:
    observed = _observed(tools=(name,), tool_status=("ok",), tool_ending=("ok",))
    with pytest.raises(TrialRecordSchemaError):
        _validated_observation(observed, TASKS[0])


@pytest.mark.parametrize("word", ["not_a_word", "tool_error", "refused", ""])
def test_an_unknown_ending_word_is_refused_even_beside_an_error_status(word: str) -> None:
    """Aimed at the vocabulary check alone: any non-ok word agrees with ``error``."""
    observed = _observed(tools=("read_file",), tool_status=("error",), tool_ending=(word,))
    with pytest.raises(TrialRecordSchemaError):
        _validated_observation(observed, TASKS[0])
