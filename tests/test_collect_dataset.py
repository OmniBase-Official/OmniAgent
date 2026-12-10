"""Tests for question-bank preview and legacy dataset export behavior."""

from __future__ import annotations

import sys
import traceback
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from collect_dataset import SESSIONS, load_questions
from collect_dataset import main as collect_main

from export_dataset import build_examples, collect_turns

MAX_QUESTION_BANK_BYTES = 1024 * 1024
MAX_QUESTION_SESSIONS = 10_000


def test_collection_stops_before_model_preflight_when_persistent_logs_are_disabled(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit, match="2"):
        collect_main([])

    assert "requires persistent log files" in capsys.readouterr().err


def test_dry_run_still_previews_questions_without_model_preflight(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert collect_main(["--dry-run", "--limit", "1"]) == 0

    output = capsys.readouterr().out
    assert "1 session(s)" in output
    assert "What is 15% of 2400?" in output


def test_explicit_collection_log_file_is_rejected_early(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit, match="2"):
        collect_main(["--log-file", str(tmp_path / "transcript.jsonl")])

    assert "persistent log files are disabled" in capsys.readouterr().err


def test_environment_collection_log_file_is_rejected_before_preflight(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OMNIAGENT_LOG_FILE", "transcript.jsonl")

    with pytest.raises(SystemExit, match="2"):
        collect_main(["--dry-run"])

    assert "OMNIAGENT_LOG_FILE requests a persistent log" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# the built-in bank
# --------------------------------------------------------------------------- #


def test_the_bank_is_not_empty_and_has_no_blank_questions() -> None:
    assert len(SESSIONS) >= 20
    for session in SESSIONS:
        assert session
        for question in session:
            assert question.strip()


def test_the_bank_covers_every_tool() -> None:
    """A dataset built from one tool teaches one tool."""
    everything = " ".join(q for session in SESSIONS for q in session).lower()

    assert "%" in everything or "square root" in everything  # calculate
    assert "day" in everything or "time" in everything  # get_current_time
    assert "files" in everything  # list_directory
    assert "lines" in everything or "read" in everything  # read_file
    assert "find" in everything or "search" in everything  # search_text


def test_the_bank_includes_multi_turn_sessions() -> None:
    """Conversations with history are what teach the model to use what it knows."""
    assert any(len(session) > 1 for session in SESSIONS)


def test_the_bank_has_no_duplicate_questions() -> None:
    questions = [q for session in SESSIONS for q in session]

    assert len(questions) == len(set(questions))


# --------------------------------------------------------------------------- #
# loading a custom bank
# --------------------------------------------------------------------------- #


def test_plain_lines_become_one_question_sessions(tmp_path: Path) -> None:
    path = tmp_path / "q.txt"
    path.write_text("What is 2 + 2?\nWhat day is it?\n", encoding="utf-8")

    assert load_questions(path) == [["What is 2 + 2?"], ["What day is it?"]]


def test_a_json_array_becomes_one_multi_turn_session(tmp_path: Path) -> None:
    path = tmp_path / "q.txt"
    path.write_text('["What is 99 * 47?", "Now halve it."]\n', encoding="utf-8")

    assert load_questions(path) == [["What is 99 * 47?", "Now halve it."]]


def test_blank_lines_and_comments_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "q.txt"
    path.write_text("# a comment\n\n   \nWhat is 2 + 2?\n", encoding="utf-8")

    assert load_questions(path) == [["What is 2 + 2?"]]


def test_a_question_bank_at_the_byte_limit_is_read(tmp_path: Path) -> None:
    path = tmp_path / "bounded-bank.txt"
    body = b"q" + b" " * (MAX_QUESTION_BANK_BYTES - 1)
    path.write_bytes(body)

    assert load_questions(path) == [["q"]]


def test_an_oversized_question_bank_is_refused_before_parsing(
    tmp_path: Path,
) -> None:
    bank = tmp_path / PATH_MARKER
    marker = b"QUESTION_CONTENT_CANARY"
    bank.write_bytes(b"[" + b" " * MAX_QUESTION_BANK_BYTES + marker)

    with pytest.raises(ValueError, match=r"byte.*limit") as caught:
        load_questions(bank)

    error = str(caught.value)
    assert PATH_MARKER not in error
    assert f"{MAX_QUESTION_BANK_BYTES}-byte" in error
    assert marker.decode("ascii") not in error


def test_the_question_bank_accepts_the_session_limit(tmp_path: Path) -> None:
    bank = tmp_path / "sessions.txt"
    bank.write_text("q\n" * MAX_QUESTION_SESSIONS, encoding="utf-8")

    assert len(load_questions(bank)) == MAX_QUESTION_SESSIONS


def test_too_many_question_sessions_are_refused_with_the_usage_error(
    tmp_path: Path,
) -> None:
    bank = tmp_path / PATH_MARKER
    bank.write_text("q\n" * (MAX_QUESTION_SESSIONS + 1), encoding="utf-8")

    with pytest.raises(ValueError, match=r"session.*limit") as caught:
        load_questions(bank)

    error = str(caught.value)
    assert PATH_MARKER not in error
    assert f"{MAX_QUESTION_SESSIONS}-session" in error


# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# export session grouping behavior
# --------------------------------------------------------------------------- #


def test_merged_sessions_would_be_rejected_by_the_exporter(tmp_path: Path) -> None:
    """What the bug actually produced, so the damage is written down."""
    records: list[dict[str, Any]] = [
        {
            "event": "agent.created",
            "session_id": "shared",
            "system_prompt": "You are OmniAgent.",
        }
    ]
    # Two conversations, both logged as turn 1 of the same session.
    for letter, question, answer in (("a", "first?", "one"), ("b", "second?", "two")):
        records += [
            {
                "event": "agent.turn.start",
                "session_id": "shared",
                "turn": 1,
                "question": question,
            },
            {
                "event": "agent.llm.response",
                "session_id": "shared",
                "turn": 1,
                "reply": f"Thought: {letter}\nFinal Answer: {answer}",
            },
            {
                "event": "agent.turn.end",
                "session_id": "shared",
                "turn": 1,
                "answer": answer,
            },
        ]

    turns, prompts = collect_turns(records)
    examples, stats = build_examples(turns, prompts)

    assert len(turns) == 1, "the two conversations merged"
    assert examples == []
    assert any("roles do not alternate" in reason for reason in stats.skipped)


def test_distinct_session_ids_export_cleanly(tmp_path: Path) -> None:
    """The same two conversations, scoped properly."""
    records: list[dict[str, Any]] = []
    for index, (question, answer) in enumerate(
        [("first?", "one"), ("second?", "two")], start=1
    ):
        session = f"shared-{index:03d}"
        records += [
            {
                "event": "agent.created",
                "session_id": session,
                "system_prompt": "You are OmniAgent.",
            },
            {"event": "agent.turn.start", "session_id": session, "turn": 1, "question": question},
            {
                "event": "agent.llm.response",
                "session_id": session,
                "turn": 1,
                "reply": f"Thought: x\nFinal Answer: {answer}",
            },
            {"event": "agent.turn.end", "session_id": session, "turn": 1, "answer": answer},
        ]

    turns, prompts = collect_turns(records)
    examples, stats = build_examples(turns, prompts)

    assert len(turns) == 2
    assert stats.exported == 2
    assert [e["messages"][1]["content"] for e in examples] == ["first?", "second?"]


# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #


#: A question-bank line is a JSON array when it starts with "[". Nested a few thousand deep it
#: overflows the JSON reader, from a file with no size cap before the parse.
DEEP_BANK = "[" * 3000 + "]" * 3000 + "\n"


@pytest.mark.usefixtures("parsers_overflow_on_hostile_input")
def test_a_deep_question_line_overflows_the_json_reader_at_its_own_call(tmp_path: Path) -> None:
    """Without this, the refusal below could pass because nothing ever overflowed."""
    bank = tmp_path / "bank.txt"
    bank.write_text(DEEP_BANK, encoding="utf-8")

    with pytest.raises(RecursionError) as caught:
        load_questions(bank)

    frames = traceback.extract_tb(caught.value.__traceback__)
    assert "raw_decode" in [frame.name for frame in frames]


@pytest.mark.usefixtures("parsers_overflow_on_hostile_input")
def test_a_question_bank_nested_too_deeply_is_refused_with_the_usual_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bank = tmp_path / "bank.txt"
    bank.write_text(DEEP_BANK, encoding="utf-8")

    with pytest.raises(SystemExit, match="2"):
        collect_main(["--dry-run", "--questions", str(bank)])

    error = capsys.readouterr().err
    assert "the question bank has JSON nesting that is too deep to read" in error
    assert "RecursionError" not in error


def test_a_question_array_within_the_limit_is_still_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bank = tmp_path / "bank.txt"
    bank.write_text('["first", "second"]\n', encoding="utf-8")

    assert collect_main(["--dry-run", "--questions", str(bank)]) == 0

    assert "1 session(s), 2 question(s)" in capsys.readouterr().out


#: A line the bank's first character marks as a JSON array but that does not parse. The marker
#: stands for a question's text: the refusal must not repeat any of the line.
MARKER = "QUESTION-MARKER-4711"
UNREADABLE_BANKS = {
    "unterminated array": f'["{MARKER}", "b"\n'.encode(),
    "missing comma": f'["{MARKER}" "b"]\n'.encode(),
    "trailing comma": f'["{MARKER}",]\n'.encode(),
    "integer past the digit limit": b'["' + MARKER.encode() + b'", ' + b"9" * 5000 + b"]\n",
    "not UTF-8": b'["' + MARKER.encode() + b'"]\n\xff\xfe\n',
}


@pytest.mark.parametrize("kind", sorted(UNREADABLE_BANKS))
def test_an_unreadable_question_bank_is_refused_with_the_usual_usage_error(
    kind: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bank = tmp_path / "bank.txt"
    bank.write_bytes(UNREADABLE_BANKS[kind])

    with pytest.raises(SystemExit, match="2"):
        collect_main(["--dry-run", "--questions", str(bank)])

    error = capsys.readouterr().err
    assert "the question bank could not be read: a line is malformed JSON or not UTF-8" in error
    assert MARKER not in error
    assert "Error" not in error.split("error:", 1)[-1]
    assert "line 1" not in error


#: Distinguishes bounded-file refusals from generic I/O errors without exposing the path.
PATH_MARKER = "BANK-PATH-4711"
OPEN_FAILURE = "the question bank file could not be opened or read"


def refused_bank_error(bank: Path, capsys: pytest.CaptureFixture[str]) -> str:
    with pytest.raises(SystemExit, match="2"):
        collect_main(["--dry-run", "--questions", str(bank)])
    return capsys.readouterr().err


def assert_fixed_open_failure(error: str) -> None:
    assert OPEN_FAILURE in error
    assert PATH_MARKER not in error
    assert "Errno" not in error
    assert "Error" not in error.split("error:", 1)[-1]


def test_a_missing_question_bank_is_refused_with_the_usual_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert_fixed_open_failure(refused_bank_error(tmp_path / f"{PATH_MARKER}.txt", capsys))


def test_a_directory_given_as_the_question_bank_is_refused_the_same_way(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bank = tmp_path / PATH_MARKER
    bank.mkdir()

    error = refused_bank_error(bank, capsys)
    assert PATH_MARKER not in error
    assert "regular file" in error
    assert f"{MAX_QUESTION_BANK_BYTES}-byte" in error


def test_question_reader_checks_the_open_descriptor_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bank = tmp_path / PATH_MARKER
    bank.write_text("first question\n", encoding="utf-8")
    monkeypatch.setattr(
        "collect_dataset.stat.S_ISREG",
        lambda _mode: False,
    )

    with pytest.raises(ValueError, match="regular file") as caught:
        load_questions(bank)

    assert PATH_MARKER not in str(caught.value)


def test_a_question_bank_the_caller_may_not_read_is_refused_the_same_way(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulated: a permission error cannot be set up portably, so the read itself fails."""
    bank = tmp_path / f"{PATH_MARKER}.txt"
    bank.write_text('["first"]\n', encoding="utf-8")

    def denied(*_args: object, **_kwargs: object) -> int:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("collect_dataset.os.open", denied)

    assert_fixed_open_failure(refused_bank_error(bank, capsys))
