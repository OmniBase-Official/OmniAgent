"""The agent must not persist raw user or model content in telemetry."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from agent import AgentConfig, ReActAgent, Step
from config import Settings
from tests.fakes import FakeOpenAI
from tests.log_capture import configure_memory_sink, read_lines, reset_capture


def test_raw_trace_is_opt_in_by_default(capsys: pytest.CaptureFixture[str]) -> None:
    assert AgentConfig().verbose is False
    assert Settings().verbose is False

    agent = ReActAgent(client=FakeOpenAI().as_client())
    agent._trace(
        1,
        Step(
            thought="PRIVATE_THOUGHT_CANARY",
            action="read_file",
            action_input="PRIVATE_INPUT_CANARY",
            final_answer=None,
            raw="",
        ),
    )
    agent._trace_observation("PRIVATE_OBSERVATION_CANARY")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""

    verbose_agent = ReActAgent(
        config=AgentConfig(verbose=True),
        client=FakeOpenAI().as_client(),
    )
    verbose_agent._trace_observation("EXPLICIT_TRACE_CANARY")
    assert "EXPLICIT_TRACE_CANARY" in capsys.readouterr().out


def test_raw_turn_content_never_reaches_persisted_telemetry(tmp_path: Path) -> None:
    path = tmp_path / "omniagent.jsonl"
    reset_capture()
    configure_memory_sink(path, level=logging.DEBUG, session_id="SESSION_CANARY")
    question = "QUESTION_PRIVATE_CANARY"
    reply = "Thought: PRIVATE_THOUGHT_CANARY\nFinal Answer: PRIVATE_ANSWER_CANARY"
    agent = ReActAgent(
        config=AgentConfig(verbose=False),
        client=FakeOpenAI(replies=[reply]).as_client(),
        printer=lambda _: None,
    )

    assert agent.run(question) == "PRIVATE_ANSWER_CANARY"
    serialized = json.dumps(read_lines(path))
    assert "QUESTION_PRIVATE_CANARY" not in serialized
    assert "PRIVATE_THOUGHT_CANARY" not in serialized
    assert "PRIVATE_ANSWER_CANARY" not in serialized
    assert "SESSION_CANARY" not in serialized
    reset_capture()
