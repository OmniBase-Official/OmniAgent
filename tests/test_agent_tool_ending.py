"""The agent keeps each tool call's ending on its step (proposal A v2, section 1.3 item 3).

``Step.tool_ending`` holds the word the dispatcher picked, ``policy_not_allowed`` when the agent
refused the call itself, and nothing when no code site picked one, so the harness falls back
(an ``Error:`` is then a fault). Observations and log events are what they were.

No model: a scripted fake client. Workspaces are made under ``tmp_path``.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import agent as agent_module
import observability
import tools
from agent import AgentConfig, ReActAgent, Step
from sandbox import Workspace, workspace_scope
from tests.fakes import FakeOpenAI
from tools import FIXED_INTERNAL_CAPABILITY_ALLOWLIST, FIXED_TOOL_ALLOWLIST, run_tool

FINAL = "Thought: done\nFinal Answer: {answer}"
CALL = "Thought: look\nAction: {tool}\nAction Input: {given}"
CONFIG_QUESTION = "Trace the default model and CLI --model override precedence in config.resolve()."


@pytest.fixture
def root(tmp_path: Path) -> Iterator[Path]:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("alpha\n", encoding="ascii")
    with workspace_scope(Workspace.at(ws)):
        yield ws


def build(fake: FakeOpenAI, **overrides: Any) -> ReActAgent:
    overrides.setdefault("retry_backoff", 0.0)
    allowed = overrides.pop("allowed_tools", None)
    capabilities = overrides.pop("allowed_capabilities", None)
    config = AgentConfig(verbose=False, **overrides)
    kwargs: dict[str, Any] = {}
    if allowed is not None:
        kwargs["allowed_tools"] = allowed
    if capabilities is not None:
        kwargs["allowed_capabilities"] = capabilities
    return ReActAgent(config=config, client=fake.as_client(), printer=lambda _: None, **kwargs)


def run_one(tool: str, given: str, **overrides: Any) -> Step:
    fake = FakeOpenAI(replies=[CALL.format(tool=tool, given=given), FINAL.format(answer="x")])
    agent = build(fake, **overrides)
    agent.run("go")
    return agent.last_trace[0]


def test_a_step_has_no_ending_until_a_tool_runs() -> None:
    assert Step().tool_ending is None


@pytest.mark.parametrize(
    ("tool", "given", "expected"),
    [
        ("read_file", "a.txt", "ok"),
        ("read_file", "absent.txt", "refused_missing"),
        ("read_file", "../outside.txt", "refused_path"),
        ("list_directory", "a.txt", "refused_directory"),
        ("calculate", "1/0", "refused_input"),
        ("calculate", "sqrt()", "refused_input"),
    ],
)
def test_the_step_keeps_the_ending_the_dispatcher_picked(
    root: Path, tool: str, given: str, expected: str
) -> None:
    del root
    step = run_one(tool, given)
    assert step.tool_ending == expected
    assert type(step.tool_ending) is str
    # The observation is the public text, unchanged.
    assert step.observation == run_tool(tool, given, allowed_tools=FIXED_TOOL_ALLOWLIST)


def test_a_tool_that_raises_leaves_a_fault_on_its_step(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del root

    def raises(*_: object, **__: object) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(tools, "read_file", raises)
    step = run_one("read_file", "a.txt")
    assert step.tool_ending == "fault"
    assert step.observation == "Error: tool 'read_file' raised RuntimeError: boom"


@pytest.mark.parametrize("tool", ["calculate", "run_shell", "x" * 200])
def test_a_call_the_agent_refuses_itself_is_not_allowed(root: Path, tool: str) -> None:
    del root
    step = run_one(tool, "1", allowed_tools={"read_file"})
    assert step.tool_ending == "policy_not_allowed"
    assert step.observation == "Error: tool is not allowed for this task."


def test_the_refusal_before_dispatch_never_reaches_the_dispatcher(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del root
    called: list[str] = []
    real = tools.dispatch

    def spy(name: str, *args: Any, **kwargs: Any) -> tools.ToolResult:
        called.append(name)
        return real(name, *args, **kwargs)

    monkeypatch.setattr(agent_module, "dispatch", spy)
    step = run_one("calculate", "1", allowed_tools={"read_file"})
    assert step.tool_ending == "policy_not_allowed"
    assert called == []


def test_a_composed_fast_route_answer_carries_no_ending(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route puts another tool's text in front of the dispatched one: no site named that."""
    del root
    monkeypatch.setattr(tools, "inspect_config_precedence", lambda _: "Configuration layers")
    monkeypatch.setattr(agent_module, "inspect_default_model_cli", lambda: "Error: x")
    fake = FakeOpenAI(replies=[])
    agent = build(
        fake,
        allowed_tools=set(FIXED_TOOL_ALLOWLIST),
        allowed_capabilities=set(FIXED_INTERNAL_CAPABILITY_ALLOWLIST),
    )
    answer = agent.run(CONFIG_QUESTION)
    assert answer == "Error: x\n\nConfiguration layers"
    step = agent.last_trace[0]
    assert step.observation == answer
    assert step.tool_ending is None


def test_a_fast_route_refusal_for_a_missing_capability_carries_no_ending(root: Path) -> None:
    del root
    fake = FakeOpenAI(replies=[])
    agent = build(fake, allowed_tools=set(FIXED_TOOL_ALLOWLIST), allowed_capabilities=set())
    answer = agent.run(CONFIG_QUESTION)
    assert answer.startswith("Error: this task does not allow required inspection capabilities")
    assert agent.last_trace[0].tool_ending is None


def test_the_result_event_is_what_it_was(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The log line still says rejected, failed or completed, and holds no ending."""
    del root
    events: list[tuple[str, dict[str, Any]]] = []
    real = observability.event

    def spy(name: str, **fields: Any) -> None:
        events.append((name, fields))
        real(name, **fields)

    monkeypatch.setattr(observability, "event", spy)
    run_one("read_file", "absent.txt")
    run_one("calculate", "1", allowed_tools={"read_file"})
    results = [fields for name, fields in events if name == "agent.tool.result"]
    assert [fields["status"] for fields in results] == ["failed", "rejected"]
    assert all("tool_ending" not in fields and "ending" not in fields for fields in results)
