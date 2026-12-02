"""The optional whole-run deadline, ``AgentConfig.task_timeout`` (brief 61). Off by default.

Without it a run is bounded only per request: max_steps x (max_retries + 1) requests of up to
``timeout`` seconds each, plus backoff. With it no model request starts after the deadline, no
backoff is slept that would end after it, and ``run`` returns a fixed sentence. The clock is
replaced and ``time.sleep`` is recorded, so nothing here waits. Scripted client only.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from openai import APIConnectionError, APIStatusError
from pydantic import ValidationError

from agent import AgentConfig, AgentError, ReActAgent
from config import ConfigError, Settings, resolve
from main import cli_settings, parse_args
from tests.fakes import FakeOpenAI
from tests.log_capture import configure_memory_sink, read_lines, reset_capture

FINAL = "Thought: done\nFinal Answer: {answer}"
BAD_CALL = "Thought: maths\nAction: calculate\nAction Input: 1 / 0"
LIMIT = "I reached the task time limit of 10 seconds before reaching an answer."


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def jump_to(self, value: float) -> Any:
        return lambda: setattr(self, "now", value)


@pytest.fixture(autouse=True)
def _clean_logging() -> Iterator[None]:
    reset_capture()
    yield
    reset_capture()


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    delays: list[float] = []
    monkeypatch.setattr("agent.time.sleep", delays.append)
    return delays


def build(
    fake: FakeOpenAI, monkeypatch: pytest.MonkeyPatch, **overrides: Any
) -> tuple[ReActAgent, Clock]:
    overrides.setdefault("task_timeout", 10.0)
    overrides.setdefault("retry_backoff", 0.0)
    config = AgentConfig(verbose=False, **overrides)
    agent = ReActAgent(config=config, client=fake.as_client(), printer=lambda _: None)
    clock = Clock()
    monkeypatch.setattr(agent, "_monotonic", clock)
    return agent, clock


def connection_error() -> APIConnectionError:
    return APIConnectionError(request=None)  # type: ignore[arg-type]


def not_found() -> APIStatusError:
    request = httpx.Request("POST", "http://127.0.0.1:11434/v1/chat/completions")
    return APIStatusError("nope", response=httpx.Response(404, request=request), body=None)


def test_without_a_deadline_the_request_and_the_clock_are_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeOpenAI(replies=[FINAL.format(answer="x")])
    agent, _ = build(fake, monkeypatch, task_timeout=None)

    def forbidden() -> float:
        raise AssertionError("the deadline clock was read with no deadline set")

    monkeypatch.setattr(agent, "_monotonic", forbidden)

    assert AgentConfig().task_timeout is None
    assert agent.run("q") == "x"
    assert set(fake.completions.calls[0]) == {"model", "messages", "temperature", "stop"}


def test_a_request_timeout_is_the_configured_one_while_more_time_than_that_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeOpenAI(replies=[FINAL.format(answer="x")])
    agent, _ = build(fake, monkeypatch, task_timeout=1000.0, timeout=30.0)

    agent.run("q")

    assert fake.completions.calls[0]["timeout"] == 30.0


def test_a_request_timeout_shrinks_to_what_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeOpenAI(replies=[BAD_CALL, FINAL.format(answer="x")])
    agent, clock = build(fake, monkeypatch)
    fake.completions.after_create = clock.jump_to(4.0)

    agent.run("q")

    assert [call["timeout"] for call in fake.completions.calls] == [10.0, 6.0]


@pytest.mark.parametrize("arrival", [10.0, 20.0])
def test_no_request_starts_once_the_deadline_has_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arrival: float
) -> None:
    log = tmp_path / "memory-log"
    configure_memory_sink(log, level=logging.DEBUG, session_id="s")
    fake = FakeOpenAI(replies=[BAD_CALL, FINAL.format(answer="never")])
    agent, clock = build(fake, monkeypatch)
    fake.completions.after_create = clock.jump_to(arrival)

    answer = agent.run("a private question")

    assert answer == LIMIT
    assert len(fake.completions.calls) == 1
    assert agent.history[-1].get("content") == f"Final Answer: {LIMIT}"
    (event,) = [line for line in read_lines(log) if line["event"] == "agent.task.deadline"]
    assert event["step_count"] == 1
    assert event["duration_ms"] >= 0
    assert "private" not in str(event)
    assert "calculate" not in str(event)


def test_the_out_of_steps_request_is_not_made_after_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeOpenAI(replies=[BAD_CALL, FINAL.format(answer="never")])
    agent, clock = build(fake, monkeypatch, max_steps=1)
    fake.completions.after_create = clock.jump_to(20.0)

    assert agent.run("q") == LIMIT
    assert len(fake.completions.calls) == 1


def test_a_final_answer_that_arrives_late_is_still_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeOpenAI(replies=[FINAL.format(answer="late")])
    agent, clock = build(fake, monkeypatch)
    fake.completions.after_create = clock.jump_to(20.0)

    assert agent.run("q") == "late"


def test_time_spent_before_the_request_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeOpenAI(replies=[FINAL.format(answer="never")])
    config = AgentConfig(verbose=False, task_timeout=10.0)
    clock = Clock()
    agent = ReActAgent(
        config=config,
        client=fake.as_client(),
        printer=lambda _: None,
        before_model_request=clock.jump_to(20.0),
    )
    monkeypatch.setattr(agent, "_monotonic", clock)

    assert agent.run("q") == LIMIT
    assert fake.completions.calls == []
    assert agent.last_trace == []


@pytest.mark.parametrize("failed_at", [5.0, 7.0])
def test_a_backoff_that_would_end_at_or_after_the_deadline_is_not_slept(
    monkeypatch: pytest.MonkeyPatch, slept: list[float], failed_at: float
) -> None:
    fake = FakeOpenAI(script=[connection_error(), FINAL.format(answer="never")])
    agent, clock = build(fake, monkeypatch, retry_backoff=5.0, max_retries=2)
    fake.completions.on_create = clock.jump_to(failed_at)

    assert agent.run("q") == LIMIT
    assert slept == []
    assert len(fake.completions.calls) == 1


def test_a_backoff_that_ends_in_time_is_slept_and_retried(
    monkeypatch: pytest.MonkeyPatch, slept: list[float]
) -> None:
    fake = FakeOpenAI(script=[connection_error(), FINAL.format(answer="x")])
    agent, clock = build(fake, monkeypatch, retry_backoff=1.0, max_retries=2)
    fake.completions.on_create = clock.jump_to(5.0)

    assert agent.run("q") == "x"
    assert slept == [1.0]
    assert fake.completions.calls[1]["timeout"] == 5.0


@pytest.mark.parametrize("failure", [connection_error, not_found])
def test_a_request_that_fails_after_the_deadline_ends_the_run_as_a_deadline(
    monkeypatch: pytest.MonkeyPatch, slept: list[float], failure: Any
) -> None:
    fake = FakeOpenAI(script=[failure()])
    agent, clock = build(fake, monkeypatch, max_retries=0)
    fake.completions.on_create = clock.jump_to(20.0)

    assert agent.run("q") == LIMIT
    assert slept == []


def test_a_request_that_fails_in_time_still_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    agent, _ = build(FakeOpenAI(script=[connection_error()]), monkeypatch, max_retries=0)

    with pytest.raises(AgentError):
        agent.run("q")


def test_each_run_gets_its_own_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeOpenAI(replies=[BAD_CALL, FINAL.format(answer="second")])
    agent, clock = build(fake, monkeypatch)
    fake.completions.after_create = clock.jump_to(20.0)

    assert agent.run("one") == LIMIT
    assert agent._deadline is None
    fake.completions.after_create = None

    assert agent.run("two") == "second"
    assert fake.completions.calls[-1]["timeout"] == 10.0


def test_the_config_inspection_route_makes_no_model_request_so_it_is_not_cut_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeOpenAI(replies=[])
    agent, clock = build(fake, monkeypatch)
    times = iter([0.0])
    monkeypatch.setattr(agent, "_monotonic", lambda: next(times, 100.0))

    answer = agent.run("Trace the configuration precedence in config.resolve().")

    assert fake.completions.calls == []
    assert answer != LIMIT
    assert clock.now == 0.0


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf"), float("-inf")])
def test_a_task_timeout_must_be_a_positive_finite_number(bad: float) -> None:
    with pytest.raises(ValidationError):
        AgentConfig(task_timeout=bad)
    with pytest.raises(ValidationError):
        Settings(task_timeout=bad)


def test_the_flag_the_environment_and_the_file_reach_the_agent_config(tmp_path: Path) -> None:
    toml = tmp_path / "omniagent.toml"
    toml.write_text("[defaults]\ntask_timeout = 7\n", encoding="utf-8")
    flag = cli_settings(parse_args(["--task-timeout", "5"]))
    env = {"OMNIAGENT_TASK_TIMEOUT": "3"}

    def reached(cli: dict[str, object], **layers: Any) -> float | None:
        settings, _ = resolve(cli, cwd=tmp_path, use_env_file=False, **layers)
        return settings.agent_config().task_timeout

    assert "task_timeout" not in cli_settings(parse_args([]))
    assert reached({}, env={}, config_path=toml) == 7.0
    assert reached({}, env=env, config_path=toml) == 3.0
    assert reached(flag, env=env, config_path=toml) == 5.0


@pytest.mark.parametrize("bad", ["0", "nan", "inf"])
def test_a_bad_flag_value_is_a_configuration_error(tmp_path: Path, bad: str) -> None:
    flag = cli_settings(parse_args(["--task-timeout", bad]))

    with pytest.raises(ConfigError):
        resolve(flag, env={}, cwd=tmp_path, use_env_file=False)
