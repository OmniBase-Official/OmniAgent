"""Tool telemetry uses the dispatcher field and the closed status vocabulary."""

from __future__ import annotations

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
) -> ReActAgent:
    return ReActAgent(
        config=AgentConfig(verbose=False, retry_backoff=0.0),
        client=FakeOpenAI(replies=replies).as_client(),
        printer=lambda _text: None,
        allowed_tools=allowed_tools,
    )


@pytest.mark.parametrize(
    ("action", "expected_result_status", "final_reply", "expected_answer"),
    [
        ("calculate\nAction Input: 1 + 1", "completed", "2", "2"),
        (
            "calculate\nAction Input: 1 / 0",
            "failed",
            "I could not divide by zero.",
            "I could not divide by zero.",
        ),
        ("read_file\nAction Input: no-such-file.txt", "rejected", "2", ""),
    ],
)
def test_tool_events_record_fixed_tool_name_status_and_step_count(
    tmp_path: Path,
    action: str,
    expected_result_status: str,
    final_reply: str,
    expected_answer: str,
) -> None:
    sink = tmp_path / "events.jsonl"
    configure_memory_sink(sink, level=logging.DEBUG)
    replies = [
        f"Thought: fixed thought\nAction: {action}",
        f"Thought: done\nFinal Answer: {final_reply}",
    ]
    agent = _run_agent(replies, allowed_tools={"calculate"})

    assert agent.run("run this operation") == expected_answer

    records = read_lines(sink)
    call = next(record for record in records if record["event"] == "agent.tool.call")
    result = next(record for record in records if record["event"] == "agent.tool.result")
    expected_tool = "calculate" if action.startswith("calculate") else "read_file"
    assert call["tool_name"] == expected_tool
    assert call["status"] == "requested"
    assert call["step_count"] == 1
    assert result["tool_name"] == expected_tool
    assert result["status"] == expected_result_status
    assert result["step_count"] == 1
    assert "tool" not in call
    assert "tool" not in result
    policy_events = [
        record for record in records if record["event"] == "agent.tool.policy_violation"
    ]
    if expected_result_status == "rejected":
        assert len(policy_events) == 1
        assert policy_events[0]["status"] == "rejected"
        assert policy_events[0]["tool_name"] == "read_file"
        assert policy_events[0]["step_count"] == 1
    else:
        assert policy_events == []


def test_repeated_action_event_uses_the_closed_tool_field(tmp_path: Path) -> None:
    sink = tmp_path / "events.jsonl"
    configure_memory_sink(sink, level=logging.DEBUG)
    agent = _run_agent(
        [
            "Thought: divide\nAction: calculate\nAction Input: 1 / 0",
            "Thought: divide again\nAction: calculate\nAction Input: 1 / 0",
            "Thought: done\nFinal Answer: no result",
        ],
        allowed_tools={"calculate"},
    )

    agent.run("divide by zero")

    repeated = [
        record
        for record in read_lines(sink)
        if record["event"] == "agent.loop.repeated_action"
    ]
    assert len(repeated) == 1
    assert repeated[0]["tool_name"] == "calculate"
    assert repeated[0]["status"] == "repeated_action"
    assert repeated[0]["step_count"] == 2
    assert "tool" not in repeated[0]
