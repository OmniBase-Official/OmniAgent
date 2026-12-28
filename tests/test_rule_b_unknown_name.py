"""Rule B v1.1: one content-free word for an unregistered tool name (owner rulings 264 and 266).

The rule is ``.scratch/aie-threshold/RULE-B-unknown-name.md`` v1.1 (sha256 ``8d831914…``),
section 1; the 49 rows below are its section 3, pasted as written. SAE 02's five extra vectors
and its conditions (``.scratch/sae-review/REPORT-rule-b.md``) follow. The word is computed in one
place, the harness's record validation, from the raw recorded name, and only the word is kept.

No model and no network. Every run folder is made under ``tmp_path``.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from tests.fakes import FakeOpenAI
from tests.records_support import Clock, Entropy, make_repo, records_root
from tests.test_grounding_cohort import (
    _answer_step,
    _fixed_model,
    _fixed_revision,
    _observed,
    _preflight,
    _read_step,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import grounding_cohort as cohort_module
from eval_records import TOOL_ENDINGS, RecordSchemaError, RunRecorder, check_evaluation_trial
from grounding_cohort import (
    TASKS,
    TrialRecordSchemaError,
    _unknown_name_word,
    _validated_endings,
    _validated_observation,
    accepted_answer,
)

from tests.records_support import evaluation_line_v2

OTHER = "policy_unknown_other"
NEAR = "policy_unknown_near"
FINAL = "policy_unknown_final_like"
B_WORDS = {OTHER, NEAR, FINAL}

# Section 3 of rule B v1.1, row by row: (row, raw name, word).
VECTORS = [
    (1, "read_file_______________________________________________________", NEAR),
    (2, "read_file________________________________________________________", OTHER),
    (3, "finalxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx", FINAL),
    (4, "finalxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx", OTHER),
    (5, "", OTHER),
    (6, "   ", OTHER),
    (7, "!!!", OTHER),
    (8, "x", OTHER),
    (9, "\uff52\uff45\uff41\uff44\uff3f\uff46\uff49\uff4c\uff45", OTHER),
    (10, "\uff32\uff45\uff41\uff44_File", NEAR),
    (11, "read\nfile", NEAR),
    (12, "read\x00file", NEAR),
    (13, "\rsearch_text", NEAR),
    (14, "read\u200bfile", NEAR),
    (15, "\U0001f50dsearch", NEAR),
    (16, "\u202eelif_daer", OTHER),
    (17, "\u05e7\u05e8\u05d0_\u05e7\u05d5\u05d1\u05e5", OTHER),
    (18, "re\u0301ad_file", NEAR),
    (19, "r\xe9ad_file", NEAR),
    (20, "\u0130NSPECT_CONFIG_PRECEDENCE", NEAR),
    (21, "stra\xdfe", OTHER),
    (22, "none", FINAL),
    (23, "N/A", FINAL),
    (24, "No Action", FINAL),
    (25, "respond", FINAL),
    (26, "Reply", FINAL),
    (27, "done", FINAL),
    (28, "finish", FINAL),
    (29, "STOP", FINAL),
    (30, "final", FINAL),
    (31, "Final_Response", FINAL),
    (32, "answer_question", FINAL),
    (33, "finalize_read_file", FINAL),
    (34, "READ_FILE", NEAR),
    (35, "read-file", NEAR),
    (36, "read_file2", NEAR),
    (37, "seach_text", NEAR),
    (38, "serch_txt", NEAR),
    (39, "sarch_tx", OTHER),
    (40, "file", NEAR),
    (41, "fil", OTHER),
    (42, "list", NEAR),
    (43, "lis", OTHER),
    (44, "calc", NEAR),
    (45, "cal", OTHER),
    (46, "read_file_lines", NEAR),
    (47, "get_time", OTHER),
    (48, "open_file", OTHER),
    (49, "summarize", OTHER),
]

# SAE 02, finding 1: vectors that tell the steps' order and the cap's measure apart.
SAE_VECTORS = [
    ("lower-after-filter", "l\u0130st", OTHER),
    ("long-s", "li\u017ft", OTHER),
    ("fi-ligature", "\ufb01le", OTHER),
    ("superscript-two", "calc\xb2", NEAR),
    ("cap-on-the-raw-string", " " * 60 + "file" + " ", OTHER),
]


def test_the_table_is_49_rows_with_the_lengths_it_states() -> None:
    assert [row for row, _, _ in VECTORS] == list(range(1, 50))
    assert [len(VECTORS[i][1]) for i in range(4)] == [64, 65, 64, 65]
    assert len(SAE_VECTORS[-1][1]) == 65


@pytest.mark.parametrize(("row", "raw", "word"), VECTORS, ids=[f"row{r}" for r, _, _ in VECTORS])
def test_every_vector_of_section_3_gets_its_word(row: int, raw: str, word: str) -> None:
    del row
    assert _unknown_name_word(raw) == word


@pytest.mark.parametrize(("name", "raw", "word"), SAE_VECTORS, ids=[n for n, _, _ in SAE_VECTORS])
def test_saes_discriminating_vectors_get_their_words(name: str, raw: str, word: str) -> None:
    del name
    assert _unknown_name_word(raw) == word


def test_the_registered_set_is_the_fixed_allowlist_normalised() -> None:
    assert {
        "calculate",
        "getcurrenttime",
        "readfile",
        "listdirectory",
        "searchtext",
        "fileinfo",
        "inspectconfigprecedence",
    } == cohort_module._REGISTERED_NORMALISED


@pytest.mark.parametrize("row", [5, 6, 7, 9, 17])
def test_step_3_alone_keeps_an_empty_name_other(monkeypatch: pytest.MonkeyPatch, row: int) -> None:
    """Rule B section 6: with the containment minimum at 0, only step 3 keeps these ``other``."""
    monkeypatch.setattr(cohort_module, "_CONTAINMENT_MINIMUM", 0)
    raw = VECTORS[row - 1][1]
    assert _unknown_name_word(raw) == OTHER


def test_the_cap_runs_before_any_other_work() -> None:
    """A 100,000-character name costs one ``len``; without the cap it would be edit-distanced."""
    raw = "a" * 100_000
    started = time.perf_counter()
    word = _unknown_name_word(raw)
    assert time.perf_counter() - started < 0.5
    assert word == OTHER


@pytest.mark.parametrize("raw", [None, 1])
def test_a_value_with_no_length_is_refused_by_the_cap(raw: object) -> None:
    """The cap is the first thing done. The harness's own type check runs before it (tested
    below with bytes and a float as well), so no other type ever reaches it."""
    with pytest.raises(TypeError):
        _unknown_name_word(raw)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# the v2 vocabulary (SAE 02, finding 2c)
# --------------------------------------------------------------------------- #


def test_the_v2_vocabulary_swaps_the_placeholder_for_the_three_words() -> None:
    assert "policy_unknown_tool" not in TOOL_ENDINGS
    assert B_WORDS <= TOOL_ENDINGS


def test_a_v2_record_with_the_placeholder_word_is_refused() -> None:
    line = evaluation_line_v2(
        tools=["unknown"],
        tool_status=["error"],
        tool_ending=["policy_unknown_tool"],
        execution_status="policy_violation",
        primary_outcome="policy_violation",
    )
    with pytest.raises(RecordSchemaError):
        check_evaluation_trial(line, version=2)


# --------------------------------------------------------------------------- #
# the harness (SAE 02, findings 2a to 2c)
# --------------------------------------------------------------------------- #


def _unknown(raw: object, ending: str = "policy_unknown_tool", status: str = "error") -> object:
    return _observed(
        tools=(raw,),
        tool_status=(status,),
        tool_ending=(ending,),
        execution_status="policy_violation",
        tools_within_allowlist=False,
    )


@pytest.mark.parametrize(("row", "raw", "word"), [VECTORS[i] for i in (1, 21, 33, 49 - 1)])
def test_the_harness_records_the_word_in_place_of_the_placeholder(
    row: int, raw: str, word: str
) -> None:
    del row
    tools_seen, statuses, endings, _ = _validated_observation(_unknown(raw), TASKS[0])  # type: ignore[arg-type]
    assert (tools_seen, statuses, endings) == (["unknown"], ["error"], [word])


def test_a_placeholder_next_to_a_registered_name_is_an_invalid_record() -> None:
    observed = _observed(
        tools=("read_file",), tool_status=("error",), tool_ending=("policy_unknown_tool",)
    )
    with pytest.raises(TrialRecordSchemaError):
        _validated_observation(observed, TASKS[0])


@pytest.mark.parametrize("word", sorted(B_WORDS))
def test_a_b_word_next_to_a_registered_name_is_an_invalid_record(word: str) -> None:
    observed = _observed(tools=("read_file",), tool_status=("error",), tool_ending=(word,))
    with pytest.raises(TrialRecordSchemaError):
        _validated_observation(observed, TASKS[0])


def test_a_b_word_swapped_in_at_a_registered_name_is_an_invalid_record() -> None:
    """The cross-check's own direction: a rule B word only ever sits at ``unknown``.

    Reached only past ``_validated_observation``, which builds ``unknown_words`` for unknown
    names alone, so it is driven here directly.
    """
    observed = _observed(
        tools=("read_file",), tool_status=("error",), tool_ending=("policy_unknown_tool",)
    )
    with pytest.raises(TrialRecordSchemaError):
        _validated_endings(observed, ["read_file"], {0: OTHER})


@pytest.mark.parametrize(
    ("ending", "status"),
    [
        ("fault", "error"),
        ("refused_missing", "error"),
        ("policy_not_allowed", "error"),
        ("ok", "ok"),
    ],
)
def test_unknown_next_to_an_ending_that_is_not_a_b_word_is_an_invalid_record(
    ending: str, status: str
) -> None:
    with pytest.raises(TrialRecordSchemaError):
        _validated_observation(_unknown("run_shell", ending, status), TASKS[0])  # type: ignore[arg-type]


def test_unknown_next_to_none_is_an_undispatched_action_not_an_invalid_record() -> None:
    """An action with no observation was never called, so it gets no word (rule B s1, s4).

    SAE 02's second read of slice 6, finding 1: the forced final reply can name an
    unregistered tool, and that step is recorded with ending ``none``.
    """
    observed = _unknown("summarize", "none", "none")
    validated = _validated_observation(observed, TASKS[0])  # type: ignore[arg-type]
    assert validated == (["unknown"], ["none"], ["none"], ["not_read_file"])


def test_an_unregistered_name_in_the_forced_final_reply_does_not_stop_the_cohort(
    tmp_path: Path,
) -> None:
    """SAE 02's second read of slice 6, finding 1, reproduced at the cohort level.

    The budget is one step; the reply the agent forces after it names an unregistered tool
    instead of giving a final answer. The trial is written through the v2 schema and the
    cohort goes on.
    """
    repo = make_repo(tmp_path)
    recorder = RunRecorder(
        records_root(repo), observer_kind="fake", repository=repo, clock=Clock(), entropy=Entropy()
    )
    task = TASKS[0]
    replies = [_read_step(task), "Thought: t\nAction: summarize\nAction Input: x"]
    fake = FakeOpenAI(replies=replies)
    result = cohort_module.run_cohort(
        preflight=_preflight(max_steps=1),
        client=fake.as_client(),
        cohort_id="c1",
        tasks=(task,),
        repeats=1,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
        recorder=recorder,
    )

    assert "You have used all 1 available steps" in fake.calls[-1]["messages"][-1]["content"]
    assert result.stopped_on is None
    run = recorder.run_directory
    assert run is not None
    lines = [
        json.loads(line)
        for line in (run / "trials.jsonl").read_text(encoding="ascii").splitlines()
    ]
    accepted = [line for line in lines if line["record_type"] == "evaluation_trial"]
    assert len(accepted) == 1
    assert accepted[0]["tools"] == ["read_file", "unknown"]
    assert accepted[0]["tool_ending"][-1] == "none"
    assert accepted[0]["execution_status"] == "policy_violation"


@pytest.mark.parametrize("raw", [None, 1, b"run_shell", 1.5])
def test_a_name_that_is_not_text_is_an_invalid_record_not_a_type_error(raw: object) -> None:
    with pytest.raises(TrialRecordSchemaError):
        _validated_observation(_unknown(raw), TASKS[0])  # type: ignore[arg-type]


def test_an_observation_made_without_endings_gets_the_word_too() -> None:
    observed = _observed(tools=("read_file", "N/A"), tool_status=("ok", "error"))
    assert _validated_observation(observed, TASKS[0])[2] == ["ok", FINAL]


# --------------------------------------------------------------------------- #
# the written record never holds the raw name; the harness never writes the placeholder
# --------------------------------------------------------------------------- #

INVENTED = "zqxwv_kelpie_tool"


def test_a_run_records_the_word_and_never_the_raw_name_or_the_placeholder(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)
    recorder = RunRecorder(
        records_root(repo), observer_kind="fake", repository=repo, clock=Clock(), entropy=Entropy()
    )
    task = TASKS[0]
    answer = _answer_step(f"The value is {accepted_answer(task)}.")
    replies = [
        f"Thought: t\nAction: {INVENTED}\nAction Input: x",
        _read_step(task),
        answer,
    ]
    result = cohort_module.run_cohort(
        preflight=_preflight(),
        client=FakeOpenAI(replies=replies).as_client(),
        cohort_id="c1",
        tasks=(task,),
        repeats=2,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
        recorder=recorder,
    )

    assert result.stopped_on is None
    run = recorder.run_directory
    assert run is not None
    text = (run / "trials.jsonl").read_text(encoding="ascii")
    lines = [json.loads(line) for line in text.splitlines()]
    accepted = [line for line in lines if line["record_type"] == "evaluation_trial"]
    assert accepted[0]["tools"] == ["unknown"]
    assert accepted[0]["tool_ending"] == [OTHER]
    every_file = "".join(
        (run / name).read_text(encoding="ascii")
        for name in ("manifest.json", "trials.jsonl", "outcome.json")
    )
    assert "policy_unknown_tool" not in every_file
    for piece in (INVENTED, "zqxwv", "kelpie", "zqxwvkelpietool"):
        assert piece not in every_file
