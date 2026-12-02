"""Durations and step counts reach the telemetry sink (brief 62).

The telemetry schema is closed: a field it does not name is dropped without a word. The agent
emitted ``elapsed_ms`` and ``steps_used`` where the schema names ``duration_ms`` and
``step_count``, so no duration of a turn, a model reply or a tool call was ever recorded.
Scripted client only.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from agent import AgentConfig, ReActAgent
from tests.fakes import FakeOpenAI
from tests.log_capture import configure_memory_sink, read_lines, reset_capture

TOOL_CALL = "Thought: maths\nAction: calculate\nAction Input: 1 + 1"
FINAL = "Thought: done\nFinal Answer: 2"


@pytest.fixture(autouse=True)
def _clean_logging() -> Iterator[None]:
    reset_capture()
    yield
    reset_capture()


@pytest.fixture
def events(tmp_path: Path) -> list[dict[str, Any]]:
    sink = tmp_path / "memory-log"
    configure_memory_sink(sink, level=logging.DEBUG, session_id="s")
    fake = FakeOpenAI(replies=[TOOL_CALL, FINAL])
    ReActAgent(
        config=AgentConfig(verbose=False), client=fake.as_client(), printer=lambda _: None
    ).run("what is 1 + 1")
    return read_lines(sink)


@pytest.mark.parametrize(
    ("name", "steps"),
    [("agent.llm.response", [1, 2]), ("agent.tool.result", [1]), ("agent.turn.end", [2])],
)
def test_each_timed_event_records_its_duration_and_step_count(
    events: list[dict[str, Any]], name: str, steps: list[int]
) -> None:
    recorded = [event for event in events if event["event"] == name]

    assert [event.get("step_count") for event in recorded] == steps
    assert all(
        isinstance(event.get("duration_ms"), float) and event["duration_ms"] >= 0
        for event in recorded
    ), [sorted(event) for event in recorded]
