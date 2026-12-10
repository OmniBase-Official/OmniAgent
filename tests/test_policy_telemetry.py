"""Telemetry for dispatch policy refusals contains only fixed fields."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent import AgentConfig, ReActAgent
from tests.fakes import FakeOpenAI
from tests.log_capture import configure_memory_sink, read_lines, reset_capture


@pytest.fixture(autouse=True)
def _clean_logging() -> Iterator[None]:
    reset_capture()
    yield
    reset_capture()


def _run_agent(
    replies: list[str],
    *,
    allowed_tools: set[str] | None = None,
    max_steps: int = 4,
    printed: list[str] | None = None,
) -> ReActAgent:
    return ReActAgent(
        config=AgentConfig(verbose=False, max_steps=max_steps, retry_backoff=0.0),
        client=FakeOpenAI(replies=replies).as_client(),
        printer=(printed.append if printed is not None else lambda _text: None),
        allowed_tools=allowed_tools,
    )


@pytest.mark.parametrize("forced", [False, True], ids=["final-reply", "after-budget"])
def test_ignored_disallowed_actions_are_logged_without_model_strings(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    forced: bool,
) -> None:
    sink = tmp_path / "events.jsonl"
    configure_memory_sink(sink, level=logging.DEBUG)
    canary = "MODEL_ACTION_CANARY"
    printed: list[str] = []
    if forced:
        replies = [
            "Thought: calculate\nAction: calculate\nAction Input: 1 + 1",
            f"Thought: done\nFinal Answer: 2\nAction: read_file\nAction: {canary}",
        ]
        max_steps = 1
        expected_step = 2
    else:
        replies = [
            f"Thought: done\nFinal Answer: unchanged\nAction: read_file\nAction: {canary}"
        ]
        max_steps = 4
        expected_step = 1
    agent = _run_agent(
        replies,
        allowed_tools={"calculate"},
        max_steps=max_steps,
        printed=printed,
    )

    expected = "2" if forced else "unchanged"
    assert agent.run("finish this turn") == expected

    captured = capsys.readouterr()
    records = read_lines(sink)
    violations = [
        record for record in records if record["event"] == "agent.tool.policy_violation"
    ]
    assert len(violations) == 2
    assert all(record["status"] == "rejected" for record in violations)
    assert all(record["step_count"] == expected_step for record in violations)
    known = [record for record in violations if record.get("tool_name") == "read_file"]
    unknown = [record for record in violations if "tool_name" not in record]
    assert len(known) == 1
    assert len(unknown) == 1
    assert canary not in json.dumps(records)
    assert canary not in captured.out + captured.err + "\n".join(printed)


def test_unknown_action_request_is_rejected_without_leaking_model_text(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sink = tmp_path / "events.jsonl"
    configure_memory_sink(sink, level=logging.DEBUG)
    action_canary = "UNKNOWN_ACTION_POLICY_CANARY"
    input_canary = "UNKNOWN_ACTION_INPUT_CANARY"
    fake = FakeOpenAI(
        replies=[
            f"Thought: do not echo this\nAction: {action_canary}\nAction Input: {input_canary}",
            "Thought: unused\nFinal Answer: should not be requested",
        ]
    )
    printed: list[str] = []
    agent = ReActAgent(
        config=AgentConfig(verbose=False, retry_backoff=0.0),
        client=fake.as_client(),
        printer=printed.append,
        allowed_tools={"calculate"},
    )

    assert agent.run("request an unavailable action") == ""
    assert len(fake.calls) == 1

    captured = capsys.readouterr()
    records = read_lines(sink)
    violations = [
        record for record in records if record["event"] == "agent.tool.policy_violation"
    ]
    assert len(violations) == 1
    assert violations[0]["status"] == "rejected"
    assert violations[0]["step_count"] == 1
    assert "tool_name" not in violations[0]
    serialized_records = json.dumps(records)
    captured_output = captured.out + captured.err + "\n".join(printed)
    assert action_canary not in serialized_records + captured_output
    assert input_canary not in serialized_records + captured_output
