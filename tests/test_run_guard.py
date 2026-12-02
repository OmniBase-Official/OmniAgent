"""One ``run()`` at a time per agent (brief 61).

``run`` rewrites ``last_trace`` and ``history`` and counts turns on the instance, so two callers
sharing one agent used to interleave into one mixed trace. A second ``run``, and a ``reset``
while a run is in progress, are now refused with a fixed message.

No sleeps: the first request is held open on an event, and every wait has a timeout so a
regression fails the test instead of hanging the suite. Scripted client only.
"""

from __future__ import annotations

import threading

import pytest

from agent import AgentBusyError, AgentConfig, ReActAgent
from tests.fakes import FakeOpenAI

FIRST = "Thought: done\nFinal Answer: one"
SECOND = "Thought: done\nFinal Answer: two"
WAIT = 5.0


def build(fake: FakeOpenAI) -> ReActAgent:
    config = AgentConfig(verbose=False, retry_backoff=0.0, max_retries=0)
    return ReActAgent(config=config, client=fake.as_client(), printer=lambda _: None)


def contents(agent: ReActAgent) -> list[object]:
    return [message.get("content") for message in agent.history]


def run_bounded(agent: ReActAgent, question: str) -> list[str]:
    """``run`` in a daemon thread, so a guard that waits instead of refusing cannot hang."""
    answers: list[str] = []
    worker = threading.Thread(target=lambda: answers.append(agent.run(question)), daemon=True)
    worker.start()
    worker.join(WAIT)
    assert not worker.is_alive(), "a call made during a run waited instead of being refused"
    return answers


def test_a_second_thread_is_refused_while_the_first_run_holds_the_agent() -> None:
    fake = FakeOpenAI(replies=[FIRST, SECOND])
    agent = build(fake)
    entered, release = threading.Event(), threading.Event()

    def hold_the_first_request() -> None:
        if len(fake.completions.calls) == 1:
            entered.set()
            assert release.wait(WAIT)

    fake.completions.on_create = hold_the_first_request
    answers: list[str] = []
    worker = threading.Thread(target=lambda: answers.append(agent.run("first question")))
    worker.daemon = True
    worker.start()
    try:
        assert entered.wait(WAIT)
        with pytest.raises(AgentBusyError) as caught:
            agent.run("second question")
    finally:
        release.set()
        worker.join(WAIT)

    assert not worker.is_alive()
    assert answers == ["one"]
    assert str(caught.value) == (
        "This agent is already running a question; use one agent per concurrent caller."
    )
    assert isinstance(caught.value, RuntimeError)
    assert len(fake.completions.calls) == 1
    assert [step.final_answer for step in agent.last_trace] == ["one"]
    assert contents(agent) == ["first question", "Final Answer: one"]
    assert agent._turn == 1


def test_the_agent_runs_again_after_a_normal_run() -> None:
    agent = build(FakeOpenAI(replies=[FIRST, SECOND]))

    assert agent.run("a") == "one"
    assert agent.run("b") == "two"


def test_the_agent_runs_again_after_a_run_that_raised() -> None:
    fake = FakeOpenAI(script=[ValueError("boom"), SECOND])
    agent = build(fake)

    with pytest.raises(ValueError, match="boom"):
        agent.run("a")

    assert agent.run("b") == "two"
    agent.reset()


def test_reset_during_a_run_is_refused_and_changes_nothing() -> None:
    fake = FakeOpenAI(replies=[FIRST, SECOND])
    agent = build(fake)
    agent.run("earlier question")
    seen: list[list[object]] = []

    def reset_mid_run() -> None:
        with pytest.raises(AgentBusyError):
            agent.reset()
        seen.append(contents(agent))

    fake.completions.on_create = reset_mid_run

    assert run_bounded(agent, "current question") == ["two"]

    assert seen == [["earlier question", "Final Answer: one"]]
    assert len(agent.history) == 4
    agent.reset()
    assert agent.history == []
    assert agent.last_trace == []


def test_a_reentrant_run_from_the_same_thread_is_refused() -> None:
    fake = FakeOpenAI(replies=[FIRST, SECOND])
    agent = build(fake)
    refused: list[AgentBusyError] = []

    def call_back_in() -> None:
        with pytest.raises(AgentBusyError) as caught:
            agent.run("nested secret question")
        refused.append(caught.value)

    fake.completions.on_create = call_back_in

    assert run_bounded(agent, "outer") == ["one"]

    assert len(refused) == 1
    assert "nested" not in str(refused[0])
    assert contents(agent) == ["outer", "Final Answer: one"]
