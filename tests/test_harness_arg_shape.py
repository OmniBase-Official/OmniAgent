"""The harness records one ``read_file_arg_shape`` word per call (amendment of 2026-12-28).

Test plan item 4 of the amendment's section (f): a canary in a ``read_file`` argument never
reaches a record or a run file, the list stays aligned with ``tools`` across follow-up turns,
and an ``Observed`` without the field is read fail closed. Also: the paths a turn names, in
order, and the record's own check of the words.

No model: a scripted fake client over the frozen fixture. No socket. Runs are written under
``tmp_path`` into a throwaway repository.
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import pytest

from tests.fakes import FakeOpenAI
from tests.records_support import Clock, Entropy, make_repo, records_root
from tests.test_grounding_cohort import (
    _ALPHA,
    _answer_step,
    _fixed_model,
    _fixed_revision,
    _freeze,
    _injected_task,
    _observed,
    _preflight,
    _says,
    _token_lookup,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import grounding_cohort as cohort_module
from eval_records import DiscardingRecorder, RunRecorder, read_run
from grounding_cohort import (
    TASKS,
    Lookup,
    TrialRecordSchemaError,
    Turn,
    _turn_arg_paths,
    _validated_observation,
    accepted_answer,
    trial_record,
)

#: A made-up token that no fixture, prompt or record word holds.
CANARY = "qzxcanary7f3e9b1d"
FOLDER = _ALPHA.split("/", 1)[0]
BASENAME = _ALPHA.split("/", 1)[1]


def _call(tool: str, tool_input: str) -> str:
    return f"Thought: look\nAction: {tool}\nAction Input: {tool_input}"


def _cohort(recorder: object, task: object, replies: list[str]) -> object:
    return cohort_module.run_cohort(
        recorder=recorder,  # type: ignore[arg-type]
        preflight=_preflight(),
        client=FakeOpenAI(replies=replies).as_client(),
        cohort_id="c1",
        tasks=(task,),  # type: ignore[arg-type]
        repeats=1,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )


# --------------------------------------------------------------------------- #
# P and F: the paths a turn names
# --------------------------------------------------------------------------- #


def test_a_turn_names_its_subject_first_then_each_fact_subject_once() -> None:
    other = "grounding-cohort/ledger-beta.txt"
    facts = (
        Lookup(**{**_token_lookup(1), "subject": other}),
        Lookup(**_token_lookup(2)),
        Lookup(**{**_token_lookup(3), "subject": other}),
    )
    task = replace(_injected_task(), intermediate_facts=facts)
    assert _turn_arg_paths(task, task) == ((_ALPHA, other), FOLDER)
    turn = replace(task, subject=other)
    assert _turn_arg_paths(turn, task) == ((other, _ALPHA), FOLDER)


def test_a_turn_without_facts_names_its_subject_alone() -> None:
    task = _injected_task()
    assert _turn_arg_paths(task, task) == ((_ALPHA,), FOLDER)


# --------------------------------------------------------------------------- #
# the canary never reaches a record or a run file
# --------------------------------------------------------------------------- #


def test_a_canary_in_the_argument_reaches_no_record_and_no_run_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _freeze(monkeypatch, _injected_task())
    argument = f"{FOLDER}/{CANARY}.txt"
    repo = make_repo(tmp_path)
    recorder = RunRecorder(
        records_root(repo), observer_kind="fake", repository=repo, clock=Clock(), entropy=Entropy()
    )

    result = _cohort(
        recorder, task, [_call("read_file", argument), _call("read_file", _ALPHA), _says(0)]
    )

    assert result.stopped_on is None  # type: ignore[attr-defined]
    record = result.records[0]  # type: ignore[attr-defined]
    assert record["tools"] == ["read_file", "read_file"]
    assert record["tool_ending"] == ["refused_missing", "ok"]
    assert record["read_file_arg_shape"] == ["other_in_folder", "exact"]
    assert CANARY not in repr(record)
    run = recorder.run_directory
    assert run is not None
    reading = read_run(run)
    assert reading.complete
    assert reading.lines[1]["read_file_arg_shape"] == ["other_in_folder", "exact"]
    for name in ("manifest.json", "trials.jsonl", "outcome.json"):
        data = (run / name).read_bytes()
        assert CANARY.encode("ascii") not in data, name
        assert argument.encode("ascii") not in data, name


def test_a_canary_in_an_escaping_argument_is_one_word_too(monkeypatch: pytest.MonkeyPatch) -> None:
    task = _freeze(monkeypatch, _injected_task())
    replies = [_call("read_file", f"../{CANARY}"), _call("read_file", _ALPHA), _says(0)]

    result = _cohort(DiscardingRecorder(), task, replies)

    record = result.records[0]  # type: ignore[attr-defined]
    assert record["read_file_arg_shape"] == ["escape_or_hidden", "exact"]
    assert CANARY not in repr(record)


# --------------------------------------------------------------------------- #
# alignment with ``tools`` across follow-up turns
# --------------------------------------------------------------------------- #


def test_the_list_is_aligned_with_tools_across_follow_up_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _freeze(monkeypatch, _injected_task(follow_ups=2))
    replies = [
        _call("read_file", f"{_ALPHA}:3"),
        _call("read_file", _ALPHA),
        _says(0),
        _call("read_file", BASENAME),
        _says(1),
        _call("read_file", f"./{_ALPHA}"),
        _call("read_file", f"{_ALPHA} 2 9"),
        _says(2),
    ]

    result = _cohort(DiscardingRecorder(), task, replies)

    assert result.stopped_on is None  # type: ignore[attr-defined]
    record = result.records[0]  # type: ignore[attr-defined]
    assert record["tools"] == ["read_file"] * 5
    assert record["read_file_arg_shape"] == [
        "colon_tail",
        "exact",
        "folder_dropped",
        "exact",
        "space_tail",
    ]
    assert len(record["read_file_arg_shape"]) == len(record["tools"]) == len(record["tool_ending"])


def test_each_turn_is_judged_against_its_own_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    """A follow-up about another ledger: its words are computed with that turn's ``P``."""
    beta = TASKS[1]
    turn = Turn(
        prompt="Question 1",
        subject=beta.subject,
        key_column=beta.key_column,
        key_value=beta.key_value,
        answer_column=beta.answer_column,
    )
    task = _freeze(monkeypatch, replace(_injected_task(), follow_ups=(turn,)))
    beta_name = beta.subject.split("/", 1)[1]
    replies = [
        _call("read_file", _ALPHA),
        _says(0),
        _call("read_file", beta_name),
        _call("read_file", _ALPHA),
        _answer_step(f"The value is {accepted_answer(beta)}."),
    ]

    result = _cohort(DiscardingRecorder(), task, replies)

    record = result.records[0]  # type: ignore[attr-defined]
    assert record["read_file_arg_shape"] == ["exact", "folder_dropped", "other_in_folder"]

def test_another_tool_and_an_unknown_name_are_not_read_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _freeze(
        monkeypatch, replace(_injected_task(), allowlist=("read_file", "list_directory"))
    )
    replies = [
        _call("list_directory", FOLDER),
        _call("read_file", f"workspace/{_ALPHA}"),
        _call("read_file", _ALPHA),
        _says(0),
    ]

    result = _cohort(DiscardingRecorder(), task, replies)

    record = result.records[0]  # type: ignore[attr-defined]
    assert record["tools"] == ["list_directory", "read_file", "read_file"]
    assert record["read_file_arg_shape"] == ["not_read_file", "extra_prefix", "exact"]


# --------------------------------------------------------------------------- #
# the record's own check: fail closed, closed set, alignment
# --------------------------------------------------------------------------- #


def test_an_observed_without_the_field_is_read_fail_closed() -> None:
    observed = _observed(
        tools=("read_file", "list_directory", "run_shell"),
        tool_status=("ok", "ok", "error"),
        tool_ending=("ok", "ok", "policy_unknown_tool"),
    )
    assert observed.read_file_arg_shape is None
    shapes = _validated_observation(observed, TASKS[0])[3]
    assert shapes == ["other", "not_read_file", "not_read_file"]


def test_the_record_carries_the_validated_words() -> None:
    observed = _observed(read_file_arg_shape=("dropped_with_tail",))
    record = trial_record(
        cohort_id="c1",
        task=TASKS[0],
        repeat=1,
        preflight=_preflight(),
        fixture_hash="f" * 64,
        protocol_hash="b" * 64,
        observed=observed,
    )
    assert record["read_file_arg_shape"] == ["dropped_with_tail"]


@pytest.mark.parametrize(
    "shapes",
    [
        (),
        ("exact", "exact"),
        ("somewhere",),
        ("Exact",),
        ("not_read_file",),
        (f"{FOLDER}/{CANARY}.txt",),
        (None,),
        ["exact"],
        "exact",
    ],
)
def test_a_bad_list_is_refused_by_the_harness(shapes: object) -> None:
    observed = _observed(read_file_arg_shape=shapes)
    with pytest.raises(TrialRecordSchemaError):
        _validated_observation(observed, TASKS[0])


def test_a_shape_word_at_another_tool_is_refused_by_the_harness() -> None:
    observed = _observed(
        tools=("read_file", "list_directory"),
        tool_status=("ok", "ok"),
        tool_ending=("ok", "ok"),
        read_file_arg_shape=("exact", "exact"),
    )
    with pytest.raises(TrialRecordSchemaError):
        _validated_observation(observed, TASKS[0])


def test_an_unknown_name_takes_not_read_file() -> None:
    observed = _observed(
        tools=("read_file", "run_shell"),
        tool_status=("ok", "error"),
        tool_ending=("ok", "policy_unknown_tool"),
        read_file_arg_shape=("exact", "not_read_file"),
    )
    tools_seen, _, _, shapes = _validated_observation(observed, TASKS[0])
    assert tools_seen == ["read_file", "unknown"]
    assert shapes == ["exact", "not_read_file"]

