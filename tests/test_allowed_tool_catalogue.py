"""The system prompt shows the model only the tools its task allows (owner ruling 250).

A task's allowlist was enforced by the dispatcher but never shown to the model: the prompt listed
and recommended every registered tool. These tests pin the change and what it must not change:
the CLI's prompt (no allowlist) is byte-identical to the one before, and the dispatcher still
refuses a tool the prompt no longer shows. Names are checked as tool-name tokens, never as loose
words. Fakes only: no model server, and the sealed bank is never opened.
"""

from __future__ import annotations

import hashlib
import re
import sys
from dataclasses import replace
from itertools import combinations
from pathlib import Path
from typing import Any

import pytest

import agent
import dataset_provenance
import tools
from agent import (
    SYSTEM_PROMPT_TEMPLATE,
    ReActAgent,
    render_system_prompt,
)
from sandbox import SandboxError, Workspace, workspace_scope
from tests.fakes import FakeOpenAI
from tests.test_eval_bank import _bank_dir
from tests.test_grounding_cohort import _fixed_model, _fixed_revision, _preflight
from tools import FIXED_TOOL_ALLOWLIST, TOOLS, describe_tools, tool_names

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import eval_bank
import grounding_cohort
from eval_bank import bank_sha256, load_bank
from eval_records import DiscardingRecorder
from grounding_cohort import TASKS, Task, run_cohort

#: SHA-256 of the prompts as they were at 463d9c3, before allowlists shaped the prompt.
CLI_PROMPT_SHA256 = "3933d374426a0cfa43e7b4b7161286df7c06a5c83f94d14459695da2f54c4150"
TEMPLATE_SHA256 = "ce257908308f6b967ba564b089540d5a7c9b4a52d5d562b1ba84982ab8e4b235"
CATALOGUE_SHA256 = "af1d1c65f004c5d129c318a4bdab06e275015b52e5ea3ac79fb5c63dbd40c389"

REGISTERED = tuple(TOOLS)
FINAL = "Thought: done\nFinal Answer: UNANSWERABLE"
ACTION_LINE = re.compile(r"^Action: <exactly one of: (.*)>$", re.MULTILINE)


def named_tools(text: str) -> set[str]:
    """The registered tool names that appear in ``text`` as whole tokens."""
    return {
        name
        for name in REGISTERED
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text)
    }


def action_choices(prompt: str) -> list[str]:
    (line,) = ACTION_LINE.findall(prompt)
    return [name.strip() for name in line.split(",")]


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def a_agent(allowed_tools: Any = None) -> ReActAgent:
    return ReActAgent(
        client=FakeOpenAI().as_client(), printer=lambda _: None, allowed_tools=allowed_tools
    )


@pytest.fixture(autouse=True)
def _never_the_real_bank(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse() -> Path:
        raise AssertionError("a test must not resolve or open the real bank")

    monkeypatch.setattr(eval_bank, "default_bank_dir", refuse)


# --------------------------------------------------------------------------- #
# no allowlist: the prompt as it was
# --------------------------------------------------------------------------- #


def test_the_cli_prompt_is_byte_identical_to_the_one_before() -> None:
    assert sha256(a_agent().system_prompt) == CLI_PROMPT_SHA256
    assert sha256(render_system_prompt()) == CLI_PROMPT_SHA256
    assert sha256(SYSTEM_PROMPT_TEMPLATE) == TEMPLATE_SHA256
    assert sha256(describe_tools()) == CATALOGUE_SHA256
    assert tool_names() == ", ".join(REGISTERED)


def test_the_dataset_fingerprint_is_unchanged() -> None:
    assert dataset_provenance.prompt_fingerprint() == CLI_PROMPT_SHA256


def test_allowing_every_tool_renders_the_cli_prompt() -> None:
    assert render_system_prompt(FIXED_TOOL_ALLOWLIST) == render_system_prompt()
    assert a_agent(FIXED_TOOL_ALLOWLIST).system_prompt == a_agent().system_prompt
    assert describe_tools(FIXED_TOOL_ALLOWLIST) == describe_tools()


def test_the_registered_descriptions_are_unchanged() -> None:
    assert TOOLS["read_file"].description == (
        "Read workspace text with line numbers. For long files, use JSON path, "
        "start_line, and end_line to read at most 100 relevant lines; oversized full "
        "reads are refused, not shortened. Use file_info for size facts and search_text "
        "to locate text. Outside paths, hidden files, hard links, and credentials are refused."
    )
    assert TOOLS["file_info"].description == (
        "Report bytes, line count, and first/last lines WITHOUT returning the file. "
        "Use this, not read_file, for size/length/edge-line questions; read_file for contents."
    )


# --------------------------------------------------------------------------- #
# a task allowlist: only its tools, anywhere in the prompt
# --------------------------------------------------------------------------- #


def test_a_two_tool_allowlist_names_no_other_tool_anywhere() -> None:
    prompt = a_agent({"list_directory", "read_file"}).system_prompt

    assert named_tools(prompt) == {"list_directory", "read_file"}
    assert action_choices(prompt) == ["read_file", "list_directory"]
    assert "WORKED EXAMPLE" not in prompt
    assert "calculate(2 + 2)" not in prompt


@pytest.mark.parametrize(
    "allowed",
    [
        frozenset(subset)
        for size in range(1, len(REGISTERED) + 1)
        for subset in combinations(REGISTERED, size)
    ],
    ids=lambda allowed: "+".join(sorted(allowed)),
)
def test_every_allowlist_shows_exactly_its_tools_in_registry_order(allowed: frozenset[str]) -> None:
    prompt = render_system_prompt(allowed)

    assert named_tools(prompt) == set(allowed)
    assert action_choices(prompt) == [name for name in REGISTERED if name in allowed]
    assert named_tools(describe_tools(allowed)) == set(allowed)
    shows_examples = {"calculate", "get_current_time"} <= allowed
    assert ("WORKED EXAMPLE" in prompt) == shows_examples


def test_an_empty_allowlist_shows_no_tool_and_still_renders() -> None:
    prompt = a_agent(set()).system_prompt

    assert named_tools(prompt) == set()
    assert action_choices(prompt) == ["(none)"]


def test_a_name_outside_the_fixed_list_is_never_shown() -> None:
    prompt = a_agent({"read_file", "fetch_url"}).system_prompt

    assert "fetch_url" not in prompt
    assert action_choices(prompt) == ["read_file"]


def test_every_public_and_synthetic_bank_allowlist_shows_only_its_tools(tmp_path: Path) -> None:
    directory = _bank_dir(tmp_path)
    bank = load_bank(directory, pin=bank_sha256(directory))

    for task in (*TASKS, *bank.tasks):
        prompt = a_agent(task.allowlist).system_prompt
        assert named_tools(prompt) == set(task.allowlist), task.task_id
        assert action_choices(prompt) == [n for n in REGISTERED if n in task.allowlist]


@pytest.mark.parametrize("pointed", ["search_text", "file_info"])
def test_read_file_points_at_another_tool_only_when_it_is_allowed(pointed: str) -> None:
    without = describe_tools({"read_file"})
    with_it = describe_tools({"read_file", pointed})
    block = with_it[with_it.index("- read_file(") :].split("\n- ", 1)[0]

    assert pointed not in without
    assert pointed in block


def test_file_info_points_at_read_file_only_when_it_is_allowed() -> None:
    without = describe_tools({"file_info"})

    assert "read_file" not in without
    assert "WITHOUT returning the file" in without
    assert without.count("read_file") == 0
    assert describe_tools({"file_info", "read_file"}).count("read_file") >= 3


def test_a_rule_that_names_a_tool_appears_only_with_that_tool() -> None:
    assert '"calculate" for EVERY arithmetic step' in render_system_prompt({"calculate"})
    assert '"calculate" for EVERY' not in render_system_prompt({"read_file"})
    assert '"get_current_time" whenever' in render_system_prompt({"get_current_time"})
    assert "get_current_time" not in render_system_prompt({"calculate"})
    assert "use read_file with a JSON object" in render_system_prompt({"read_file"})
    assert "full-file read" not in render_system_prompt({"list_directory"})


def test_rules_are_numbered_without_gaps() -> None:
    prompt = render_system_prompt({"list_directory"})
    rules = prompt[prompt.index("HARD RULES\n") :].splitlines()[1:]
    numbers = [int(line.split(".", 1)[0]) for line in rules if re.match(r"\d+\. ", line)]

    assert numbers == list(range(1, len(numbers) + 1))


# --------------------------------------------------------------------------- #
# hiding a tool authorizes nothing: the dispatcher still refuses it
# --------------------------------------------------------------------------- #

SEARCH = "Thought: search first\nAction: search_text\nAction Input: anything"
UNKNOWN = "Thought: fetch it\nAction: fetch_url\nAction Input: http://example.invalid/"


@pytest.mark.parametrize("reply", [SEARCH, UNKNOWN], ids=["hidden-tool", "unknown-tool"])
def test_a_hidden_or_unknown_tool_is_refused_never_run_and_counted(
    monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    ran: list[object] = []

    def must_not_run(args: object) -> str:
        ran.append(args)
        raise AssertionError("a tool outside the allowlist ran")

    monkeypatch.setitem(TOOLS, "search_text", replace(TOOLS["search_text"], run=must_not_run))
    dispatched: list[str] = []
    real_dispatch = tools.dispatch

    def recording_dispatch(name: str, tool_input: str, **kwargs: Any) -> tools.ToolResult:
        dispatched.append(name)
        return real_dispatch(name, tool_input, **kwargs)

    # The agent's own gate: a name outside the allowlist never reaches the dispatcher.
    monkeypatch.setattr(agent, "dispatch", recording_dispatch)
    task = next(t for t in TASKS if "search_text" not in t.allowlist)
    fake = FakeOpenAI(replies=[reply, FINAL])

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        tasks=(task,),
        repeats=1,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
        recorder=DiscardingRecorder(),
    )

    (record,) = result.records
    assert record["execution_status"] == "policy_violation"
    assert record["tools_within_allowlist"] is False
    assert ran == []
    assert dispatched == []
    assert len(fake.calls) == 1
    system = fake.calls[0]["messages"][0]["content"]
    assert "search_text" not in system
    assert "fetch_url" not in system


def test_the_dispatcher_alone_refuses_a_hidden_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[object] = []

    def must_not_run(args: object) -> str:
        ran.append(args)
        raise AssertionError("a tool outside the allowlist ran")

    monkeypatch.setitem(TOOLS, "search_text", replace(TOOLS["search_text"], run=must_not_run))

    # Valid arguments, so only the allowlist check stands between the request and the tool.
    valid = TOOLS["search_text"].example
    answer = tools.run_tool("search_text", valid, allowed_tools={"list_directory", "read_file"})

    assert answer == "Error: tool is not allowed for this task."
    assert ran == []


def test_the_agent_still_refuses_a_hidden_tool_outside_the_cohort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[object] = []

    def record(args: object) -> str:
        ran.append(args)
        return ""

    monkeypatch.setitem(TOOLS, "search_text", replace(TOOLS["search_text"], run=record))
    fake = FakeOpenAI(replies=[SEARCH, FINAL])
    bot = ReActAgent(
        client=fake.as_client(), printer=lambda _: None, allowed_tools={"list_directory"}
    )

    assert bot.run("Where is the ledger?") == ""
    assert ran == []
    assert "search_text" not in bot.system_prompt


# --------------------------------------------------------------------------- #
# through the cohort: each task's first request shows its own allowlist
# --------------------------------------------------------------------------- #


def test_each_tasks_first_request_lists_only_that_tasks_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = _bank_dir(tmp_path)
    monkeypatch.setattr(grounding_cohort, "FROZEN_BANK_SHA256", bank_sha256(directory))
    bank = load_bank(directory, pin=bank_sha256(directory))
    tasks: tuple[Task, ...] = (*TASKS, *bank.tasks)
    allowlists = {frozenset(task.allowlist) for task in tasks}
    assert len(allowlists) > 1, "the synthetic tasks must not all share one allowlist"

    for task in tasks:
        fake = FakeOpenAI(replies=[FINAL] * 8)
        result = run_cohort(
            preflight=_preflight(),
            client=fake.as_client(),
            cohort_id="c1",
            tasks=(task,),
            repeats=1,
            observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
            recorder=DiscardingRecorder(),
            bank=bank,
        )
        assert result.started == 1, task.task_id
        first = fake.calls[0]["messages"][0]
        assert first["role"] == "system"
        assert first["content"] == render_system_prompt(task.allowlist), task.task_id
        assert named_tools(first["content"]) == set(task.allowlist), task.task_id


def test_the_module_keeps_one_template_for_the_full_prompt() -> None:
    # The template is what dataset_provenance fingerprints; it must stay the all-tools render.
    assert agent.SYSTEM_PROMPT_TEMPLATE.format(
        tools=tools.describe_tools(), tool_names=tools.tool_names()
    ) == render_system_prompt(None)


# --------------------------------------------------------------------------- #
# a tool's own messages name no tool the task hides
# --------------------------------------------------------------------------- #

LONG_TEXT = "".join(f"line {number} of filler text here\n" for number in range(300))
LONG_HEAD = (
    f"Error: long.txt is {len(LONG_TEXT):,} characters, too long to return in full. Reading the "
    "start of it would not tell you what the rest contains. For a relevant section, use "
    'read_file with JSON like {"path":"file.py","start_line":1,"end_line":20}.'
)
LONG_FULL = (
    LONG_HEAD + " For its size or line count, call file_info next (Action: file_info, "
    "Action Input: long.txt). Use search_text to locate relevant text."
)
DIRECTORY_FULL = "Error: folder is a directory; use list_directory"
DIRECTORY_NEUTRAL = "Error: folder is a directory"
NO_FILES = (
    "No match for 'x' in {} (0 files searched). No readable files were found under this path. "
)
NO_FILES_FULL = (
    NO_FILES + "Check it with list_directory or search from the workspace root '.'; "
    "do not assume a source subdirectory."
)
NO_FILES_NEUTRAL = (
    NO_FILES + "Search from the workspace root '.'; do not assume a source subdirectory."
)

#: Every tool message that pointed at another tool, as (tool, Action Input, text with no allowlist).
MESSAGES = {
    "long-read": ("read_file", "long.txt", LONG_FULL),
    "read-directory": ("read_file", "folder", DIRECTORY_FULL),
    "ranged-read-directory": (
        "read_file",
        '{"path": "folder", "start_line": 1, "end_line": 2}',
        DIRECTORY_FULL,
    ),
    "file-info-directory": ("file_info", "folder", DIRECTORY_FULL),
    "search-missing-path": (
        "search_text",
        '{"query": "x", "path": "nope"}',
        NO_FILES_FULL.format("nope"),
    ),
    "search-nothing-readable": (
        "search_text",
        '{"query": "x", "path": "empty"}',
        NO_FILES_FULL.format("empty"),
    ),
}


@pytest.fixture
def workspace(tmp_path: Path) -> Any:
    (tmp_path / "long.txt").write_text(LONG_TEXT, encoding="utf-8")
    (tmp_path / "folder").mkdir()
    (tmp_path / "empty").mkdir()
    with workspace_scope(Workspace(root=tmp_path)):
        yield tmp_path


@pytest.mark.parametrize("message", list(MESSAGES))
def test_with_no_allowlist_or_every_tool_a_message_is_unchanged(
    workspace: Path, message: str
) -> None:
    tool, tool_input, before = MESSAGES[message]

    assert tools.run_tool(tool, tool_input) == before
    assert tools.run_tool(tool, tool_input, allowed_tools=FIXED_TOOL_ALLOWLIST) == before


@pytest.mark.parametrize("message", list(MESSAGES))
def test_a_message_names_no_tool_outside_any_allowlist(workspace: Path, message: str) -> None:
    tool, tool_input, _ = MESSAGES[message]
    others = [name for name in REGISTERED if name != tool]

    for size in range(len(others) + 1):
        for extra in combinations(others, size):
            allowed = frozenset({tool, *extra})
            observation = tools.run_tool(tool, tool_input, allowed_tools=allowed)
            assert named_tools(observation) <= allowed, (message, sorted(allowed))


def test_the_cohort_shapes_get_the_neutral_wording(workspace: Path) -> None:
    narrow = {"list_directory", "read_file"}
    searching = {"read_file", "search_text"}

    assert tools.run_tool("read_file", "long.txt", allowed_tools=narrow) == LONG_HEAD
    assert tools.run_tool("read_file", "folder", allowed_tools=narrow) == DIRECTORY_FULL
    assert tools.run_tool("read_file", "folder", allowed_tools=searching) == DIRECTORY_NEUTRAL
    assert tools.run_tool(
        "search_text", '{"query": "x", "path": "nope"}', allowed_tools=searching
    ) == NO_FILES_NEUTRAL.format("nope")
    assert tools.run_tool("read_file", "long.txt", allowed_tools=searching) == (
        LONG_HEAD + " Use search_text to locate relevant text."
    )


def test_the_allowlist_of_one_call_does_not_leak_into_the_next(workspace: Path) -> None:
    tools.run_tool("read_file", "long.txt", allowed_tools={"read_file"})

    assert tools.read_file("long.txt") == LONG_FULL
    assert tools.run_tool("read_file", "long.txt") == LONG_FULL


def test_the_sandbox_still_ends_a_directory_refusal_with_the_known_hint(workspace: Path) -> None:
    with pytest.raises(SandboxError) as caught:
        Workspace(root=workspace).read_text("folder")

    assert str(caught.value).endswith(tools._DIRECTORY_HINT)


def test_a_long_read_in_a_cohort_trial_points_at_no_hidden_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def add_a_long_file(tasks: list[dict[str, Any]], files: dict[str, dict[str, str]]) -> None:
        task = next(task for task in tasks if task["task_id"] == "abstention-v1")
        files[task["subject"].split("/")[0]]["long-notes.txt"] = LONG_TEXT

    directory = _bank_dir(tmp_path, add_a_long_file)
    monkeypatch.setattr(grounding_cohort, "FROZEN_BANK_SHA256", bank_sha256(directory))
    bank = load_bank(directory, pin=bank_sha256(directory))
    task = next(task for task in bank.tasks if task.task_id == "abstention-v1")
    assert set(task.allowlist) == {"list_directory", "read_file"}
    folder = task.subject.split("/")[0]
    read = f"Thought: read it\nAction: read_file\nAction Input: {folder}/long-notes.txt"
    fake = FakeOpenAI(replies=[read, FINAL])

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        tasks=(task,),
        repeats=1,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
        recorder=DiscardingRecorder(),
        bank=bank,
    )

    assert result.started == 1
    assert len(fake.calls) == 2
    observation = fake.calls[1]["messages"][-1]["content"]
    assert observation.startswith("Observation: Error: ")
    assert "too long to return in full" in observation
    assert '"start_line":1' in observation
    assert named_tools(observation) <= {"list_directory", "read_file"}
    assert "file_info" not in observation
    assert "search_text" not in observation
