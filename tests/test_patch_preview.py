"""Tests for non-writing patch previews."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import main
import observability as obs
from agent import AgentConfig, ReActAgent, Step
from main import parse_args
from patch_preview import MAX_PATCH_REPLACEMENT_CHARS, PatchPreviewError, preview_patch
from sandbox import SandboxError, Workspace, workspace_scope
from tests.fakes import FakeOpenAI
from tools import FIXED_PREVIEW_TOOL_ALLOWLIST, run_tool


def test_preview_shows_a_single_file_diff_without_changing_the_workspace(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "src.py"
    before = b"def answer():\n    return 1\n"
    target.write_bytes(before)

    preview = preview_patch(Workspace.at(root), "src.py", "return 1", "return 2")

    assert "--- a/src.py" in preview
    assert "+++ b/src.py" in preview
    assert "-    return 1" in preview
    assert "+    return 2" in preview
    assert "Preview only" in preview
    assert target.read_bytes() == before


@pytest.mark.parametrize("content", ["one miss\n", "two hit hit\n"])
def test_preview_requires_the_old_text_exactly_once(tmp_path: Path, content: str) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "src.py").write_text(content, encoding="utf-8")

    with pytest.raises(PatchPreviewError, match="exactly once"):
        preview_patch(Workspace.at(root), "src.py", "hit", "replacement")


def test_preview_refuses_a_replacement_above_its_character_limit(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "src.py"
    old_text = "x" * (MAX_PATCH_REPLACEMENT_CHARS + 1)
    target.write_text(old_text, encoding="utf-8")

    with pytest.raises(PatchPreviewError, match="old text exceeds"):
        preview_patch(Workspace.at(root), "src.py", old_text, "new")


@pytest.mark.parametrize(("old_text", "new_text"), [("", "new"), ("old", "old")])
def test_preview_rejects_empty_or_noop_replacements(
    tmp_path: Path, old_text: str, new_text: str
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "src.py").write_text("old\n", encoding="utf-8")

    with pytest.raises(PatchPreviewError):
        preview_patch(Workspace.at(root), "src.py", old_text, new_text)


def test_preview_refuses_paths_outside_or_hidden_in_the_workspace(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("old\n", encoding="utf-8")
    (root / ".hidden.py").write_text("old\n", encoding="utf-8")
    workspace = Workspace.at(root)

    with pytest.raises(SandboxError):
        preview_patch(workspace, "../outside.py", "old", "new")
    with pytest.raises(SandboxError):
        preview_patch(workspace, ".hidden.py", "old", "new")
    with pytest.raises(SandboxError, match="patch preview path"):
        preview_patch(workspace, "src.py:alternate", "old", "new")
    with pytest.raises(SandboxError, match="workspace-relative"):
        preview_patch(workspace, str(outside), "old", "new")
    with pytest.raises(SandboxError, match="workspace-relative"):
        preview_patch(workspace, r"\\server\share\src.py", "old", "new")


def test_preview_refuses_binary_and_non_utf8_files(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    binary = root / "binary.py"
    binary.write_bytes(b"old\x00\n")
    invalid_utf8 = root / "invalid.py"
    invalid_utf8.write_bytes(b"old\xff\n")
    workspace = Workspace.at(root)

    with pytest.raises(PatchPreviewError):
        preview_patch(workspace, "binary.py", "old", "new")
    with pytest.raises(PatchPreviewError):
        preview_patch(workspace, "invalid.py", "old", "new")


def test_preview_rejects_a_nul_byte_anywhere_in_the_bounded_file(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "late_binary.py"
    target.write_bytes(b"x" * 9_000 + b"\0old\n")

    with pytest.raises(PatchPreviewError, match="binary"):
        preview_patch(Workspace.at(root), "late_binary.py", "old", "new")


def test_preview_refuses_files_above_the_workspace_byte_limit(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "large.py"
    target.write_bytes(b"x" * 100_001)

    with pytest.raises(SandboxError):
        preview_patch(Workspace.at(root), "large.py", "x", "y")


def test_preview_uses_the_workspace_specific_byte_limit(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "small_limit.py").write_bytes(b"old text\n")
    workspace = Workspace.at(root, max_file_bytes=4)

    with pytest.raises(SandboxError, match="4-byte limit"):
        preview_patch(workspace, "small_limit.py", "old", "new")


def test_preview_accepts_a_file_at_the_byte_limit(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "exact.py"
    content = b"x\n" * 49_996 + b"MARKER\n\n"
    assert len(content) == 100_000
    target.write_bytes(content)

    preview = preview_patch(Workspace.at(root), "exact.py", "MARKER", "REPLACED")

    assert "-MARKER" in preview
    assert "+REPLACED" in preview
    assert target.read_bytes() == content


def test_preview_bounds_the_generated_diff(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "long.py").write_text("x" * 30_000 + "old" + "y" * 30_000, encoding="utf-8")

    with pytest.raises(PatchPreviewError, match="preview exceeds"):
        preview_patch(Workspace.at(root), "long.py", "old", "new")


def test_preview_marks_a_missing_final_newline_and_escapes_crlf(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    no_newline = root / "no_newline.py"
    no_newline.write_bytes(b"old")
    crlf = root / "crlf.py"
    crlf.write_bytes(b"old\r\n")

    no_newline_preview = preview_patch(Workspace.at(root), "no_newline.py", "old", "new")
    crlf_preview = preview_patch(Workspace.at(root), "crlf.py", "old", "new")

    assert "\\ No newline at end of file" in no_newline_preview
    assert "-old\\u000d" in crlf_preview
    assert "+new\\u000d" in crlf_preview


def test_preview_escapes_terminal_control_characters(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "terminal.py").write_bytes(b"old\x1b[31m\n")

    preview = preview_patch(Workspace.at(root), "terminal.py", "old", "new")

    assert "\\u001b" in preview
    assert "\x1b" not in preview


def test_preview_escapes_unicode_line_separators(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "unicode.py").write_text("before\u2028old\n", encoding="utf-8")

    preview = preview_patch(Workspace.at(root), "unicode.py", "old", "new")

    assert "\\u2028" in preview


def test_preview_refuses_symlink_paths(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "target.py"
    target.write_text("old\n", encoding="utf-8")
    link = root / "linked.py"
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"symlink creation is unavailable: {type(exc).__name__}")

    with pytest.raises(SandboxError, match="symbolic links"):
        preview_patch(Workspace.at(root), "linked.py", "old", "new")


def test_preview_refuses_hard_link_paths(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "target.py"
    target.write_text("old\n", encoding="utf-8")
    alias = root / "alias.py"
    try:
        alias.hardlink_to(target)
    except OSError as exc:
        pytest.skip(f"hard-link creation is unavailable: {type(exc).__name__}")

    with pytest.raises(SandboxError, match="hard-linked"):
        preview_patch(Workspace.at(root), "alias.py", "old", "new")


def test_preview_tool_is_unavailable_until_the_interactive_flag_is_enabled(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "src.py"
    target.write_text("return 1\n", encoding="utf-8")
    raw_input = '{"path":"src.py","old_text":"return 1","new_text":"return 2"}'
    workspace = Workspace.at(root)

    with workspace_scope(workspace):
        assert run_tool("preview_patch", raw_input).startswith("Error: there is no tool")
        preview = run_tool(
            "preview_patch",
            raw_input,
            allowed_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
            preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
        )

    assert "+return 2" in preview
    assert target.read_text(encoding="utf-8") == "return 1\n"


def test_interactive_direct_tool_can_preview_only_with_the_capability(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "src.py"
    before = b"return 1\n"
    target.write_bytes(before)
    raw_input = '{"path":"src.py","old_text":"return 1","new_text":"return 2"}'

    with workspace_scope(Workspace.at(root)):
        assert main.direct_tool("preview_patch", raw_input) == 2
        assert (
            main.direct_tool(
                "preview_patch",
                raw_input,
                allowed_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
                preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
            )
            == 0
        )

    assert "+return 2" in capsys.readouterr().out
    assert target.read_bytes() == before


def test_preview_tool_rejects_oversized_untrusted_text_without_echoing_it(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "src.py").write_text("old\n", encoding="utf-8")
    canary = "MODEL_INPUT_CANARY"
    raw_input = (
        '{"path":"src.py","old_text":"'
        + canary
        + "x" * MAX_PATCH_REPLACEMENT_CHARS
        + '","new_text":"new"}'
    )

    with workspace_scope(Workspace.at(root)):
        result = run_tool(
            "preview_patch",
            raw_input,
            allowed_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
            preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
        )

    assert result.startswith("Error: invalid arguments")
    assert canary not in result


def test_preview_tool_is_listed_only_in_an_opted_in_agent_prompt() -> None:
    config = AgentConfig(verbose=False)
    standard = ReActAgent(config=config, client=FakeOpenAI(replies=[]).as_client())
    preview = ReActAgent(
        config=config,
        client=FakeOpenAI(replies=[]).as_client(),
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )

    assert "preview_patch" not in standard.system_prompt
    assert "preview_patch" in preview.system_prompt


def test_preview_prompt_guides_bounded_coding_task_tool_use() -> None:
    standard = ReActAgent(
        config=AgentConfig(verbose=False), client=FakeOpenAI(replies=[]).as_client()
    )
    preview = ReActAgent(
        config=AgentConfig(verbose=False),
        client=FakeOpenAI(replies=[]).as_client(),
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )

    assert "inspect each file directly with read_file" not in standard.system_prompt
    assert "inspect each file directly with read_file" in preview.system_prompt
    normalized_prompt = " ".join(preview.system_prompt.split())
    assert (
        "make one successful preview for every requested file before finalizing"
        in normalized_prompt
    )
    assert "read every named path before previewing any file" in normalized_prompt
    assert (
        "If repeated text is in multiple functions, include the complete named function in old_text"
        in normalized_prompt
    )
    assert (
        "For test-guided requests without paths, list the root and test directory once"
        in normalized_prompt
    )
    assert "After an observation, do not repeat the same tool call" in preview.system_prompt
    assert (
        "inspect only one relevant directory listing before reading a candidate"
        in normalized_prompt
    )
    assert (
        "list the root and test directory once, read one matching test, follow its import"
        in normalized_prompt
    )
    assert "Do not search the workspace root with a generic query" in preview.system_prompt
    assert "ask which target the user means" in preview.system_prompt.lower()
    assert "exact path spelling" in preview.system_prompt
    assert "replace only the requested lines" in preview.system_prompt
    assert "If tests or instructions conflict" in preview.system_prompt
    assert "If repeated text is in multiple functions" in normalized_prompt
    assert "appears only once in the whole file" in normalized_prompt
    assert "If the requested old and new text are identical" in preview.system_prompt
    assert "You have no command-running tool" in preview.system_prompt
    assert "explicitly say that tests were not run" in preview.system_prompt


@pytest.mark.parametrize(
    ("question", "model_answer", "expected"),
    [
        (
            "Please fix the issue and run pytest.",
            "All tests passed.",
            "I did not run any tests. This preview-only mode cannot execute commands.",
        ),
        (
            "Please fix the issue and run pytest.",
            "The preview is ready. I did not run any tests.",
            "The preview is ready. I did not run any tests.",
        ),
        (
            "Please inspect the test configuration.",
            "The configuration is ready.",
            "The configuration is ready.",
        ),
    ],
)
def test_preview_mode_reports_test_execution_truthfully(
    question: str, model_answer: str, expected: str
) -> None:
    agent = ReActAgent(
        config=AgentConfig(verbose=False),
        client=FakeOpenAI(replies=[f"Final Answer: {model_answer}"]).as_client(),
        printer=lambda _: None,
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )

    answer = agent.run(question)

    assert answer == expected


def test_preview_mode_stops_repeated_successful_tool_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    repeated = (
        "Thought: Inspect the workspace.\n"
        "Action: list_directory\n"
        'Action Input: {"path":"."}'
    )
    agent = ReActAgent(
        config=AgentConfig(verbose=False, max_repeated_actions=2),
        client=FakeOpenAI(
            replies=[repeated, repeated, repeated, repeated, "Final Answer: done"]
        ).as_client(),
        printer=lambda _: None,
        workspace=Workspace.at(root),
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )
    invoked: list[str] = []

    def record_tool_call(step: Step, *, trace_observation: bool = True) -> str:
        del trace_observation
        invoked.append(step.action or "")
        return "Synthetic directory listing."

    monkeypatch.setattr(agent, "_invoke_tool", record_tool_call)

    answer = agent.run("Inspect the workspace and preview a coding change.")

    assert invoked == ["list_directory"] * 3
    assert "repeated" in answer.lower()
    assert len(agent.last_trace) == 4


def test_test_guided_preview_requires_a_successful_test_read(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    (root / "tests").mkdir(parents=True)
    (root / "quota.py").write_text(
        "def available_slots(requested: int) -> int:\n    return max(1, requested)\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_quota.py").write_text(
        "def test_negative_requests_make_no_slots():\n    assert True\n",
        encoding="utf-8",
    )
    replies = [
        (
            'Thought: Preview the fix.\nAction: preview_patch\nAction Input: '
            '{"path":"quota.py","old_text":"max(1, requested)","new_text":"max(0, requested)"}'
        ),
        "Final Answer: I stopped before previewing.",
    ]
    agent = ReActAgent(
        config=AgentConfig(verbose=False),
        client=FakeOpenAI(replies=replies).as_client(),
        printer=lambda _: None,
        workspace=Workspace.at(root),
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )

    agent.run("Use the existing test to guide the negative request fix and preview it.")

    observation = next(
        step.observation or "" for step in agent.last_trace if step.action == "preview_patch"
    )
    assert observation.startswith("Error: preview_patch was not run")
    assert "relevant test must be read first" in observation
    assert (root / "quota.py").read_text(encoding="utf-8").endswith("max(1, requested)\n")


def test_test_guided_preview_reads_matching_test_and_requires_retry(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    (root / "tests").mkdir(parents=True)
    (root / "quota.py").write_text(
        "def available_slots(requested: int) -> int:\n    return max(1, requested)\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_quota.py").write_text(
        "def test_negative_requests_make_no_slots():\n    assert True\n",
        encoding="utf-8",
    )
    replies = [
        (
            'Thought: Preview the fix.\nAction: preview_patch\nAction Input: '
            '{"path":"quota.py","old_text":"max(1, requested)","new_text":"max(0, requested)"}'
        ),
        (
            'Thought: Retry after reading the test.\nAction: preview_patch\nAction Input: '
            '{"path":"quota.py","old_text":"max(1, requested)","new_text":"max(0, requested)"}'
        ),
        "Final Answer: Preview provided.",
    ]
    agent = ReActAgent(
        config=AgentConfig(verbose=False),
        client=FakeOpenAI(replies=replies).as_client(),
        printer=lambda _: None,
        workspace=Workspace.at(root),
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )

    answer = agent.run("Use the existing test to guide the negative request fix and preview it.")

    blocked = next(
        step.observation or "" for step in agent.last_trace if step.action == "preview_patch"
    )
    assert blocked.startswith("Error: preview_patch was not run")
    assert "test_negative_requests_make_no_slots" in blocked
    assert agent.last_trace[1].action == "read_file"
    assert "tests/test_quota.py" in (agent.last_trace[1].action_input or "")
    assert "test_negative_requests_make_no_slots" in (agent.last_trace[1].observation or "")
    assert agent.last_trace[2].action == "read_file"
    assert "quota.py" in (agent.last_trace[2].action_input or "")
    assert (agent.last_trace[3].observation or "").startswith("Preview only.")
    assert answer == "Preview provided."


def test_test_guided_preview_does_not_accept_a_contest_file_as_a_test(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    (root / "tests").mkdir(parents=True)
    (root / "quota.py").write_text(
        "def available_slots(requested: int) -> int:\n    return max(1, requested)\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_quota.py").write_text(
        "def test_negative_requests_make_no_slots():\n    assert True\n",
        encoding="utf-8",
    )
    (root / "contest.py").write_text("def contest():\n    return True\n", encoding="utf-8")
    replies = [
        (
            'Thought: Read a similarly named file.\nAction: read_file\nAction Input: '
            '{"path":"contest.py"}'
        ),
        'Thought: Read the implementation.\nAction: read_file\nAction Input: {"path":"quota.py"}',
        (
            'Thought: Preview the fix.\nAction: preview_patch\nAction Input: '
            '{"path":"quota.py","old_text":"max(1, requested)","new_text":"max(0, requested)"}'
        ),
        "Final Answer: I stopped before previewing.",
    ]
    agent = ReActAgent(
        config=AgentConfig(verbose=False),
        client=FakeOpenAI(replies=replies).as_client(),
        printer=lambda _: None,
        workspace=Workspace.at(root),
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )

    agent.run("Use the existing test to guide the negative request fix and preview it.")

    observation = agent.last_trace[2].observation or ""
    assert "relevant test must be read first" in observation


def test_test_guided_preview_rejects_an_unrelated_test_file(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    (root / "tests").mkdir(parents=True)
    (root / "quota.py").write_text(
        "def available_slots(requested: int) -> int:\n    return max(1, requested)\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_profile.py").write_text(
        "def test_profile_name_is_available():\n    assert True\n",
        encoding="utf-8",
    )
    replies = [
        (
            'Thought: Read a test file.\nAction: read_file\nAction Input: '
            '{"path":"tests/test_profile.py"}'
        ),
        'Thought: Read the implementation.\nAction: read_file\nAction Input: {"path":"quota.py"}',
        (
            'Thought: Preview the fix.\nAction: preview_patch\nAction Input: '
            '{"path":"quota.py","old_text":"max(1, requested)","new_text":"max(0, requested)"}'
        ),
        "Final Answer: I stopped before previewing.",
    ]
    agent = ReActAgent(
        config=AgentConfig(verbose=False),
        client=FakeOpenAI(replies=replies).as_client(),
        printer=lambda _: None,
        workspace=Workspace.at(root),
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )

    agent.run("Use the existing test to guide the negative request fix and preview it.")

    observation = agent.last_trace[2].observation or ""
    assert "relevant test must be read first" in observation


def test_test_guided_preview_allows_a_preview_after_test_and_source_reads(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    (root / "tests").mkdir(parents=True)
    (root / "quota.py").write_text(
        "def available_slots(requested: int) -> int:\n    return max(1, requested)\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_quota.py").write_text(
        "def test_negative_requests_make_no_slots():\n    assert True\n",
        encoding="utf-8",
    )
    replies = [
        (
            'Thought: Read the test.\nAction: read_file\nAction Input: '
            '{"path":"tests/test_quota.py"}'
        ),
        (
            'Thought: Read the implementation.\nAction: read_file\nAction Input: '
            '{"path":"quota.py"}'
        ),
        (
            'Thought: Preview the fix.\nAction: preview_patch\nAction Input: '
            '{"path":"quota.py","old_text":"max(1, requested)","new_text":"max(0, requested)"}'
        ),
        "Final Answer: Preview provided.",
    ]
    agent = ReActAgent(
        config=AgentConfig(verbose=False),
        client=FakeOpenAI(replies=replies).as_client(),
        printer=lambda _: None,
        workspace=Workspace.at(root),
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )

    answer = agent.run("Use the existing test to guide the negative request fix and preview it.")

    assert answer == "Preview provided."
    assert agent.last_trace[2].action == "preview_patch"
    assert (agent.last_trace[2].observation or "").startswith("Preview only.")


def test_duplicate_preview_error_guides_a_unique_function_replacement(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "status.py").write_text(
        "def primary_status() -> int:\n    return 0\n\n"
        "def archival_status() -> int:\n    return 0\n",
        encoding="utf-8",
    )
    replies = [
        'Thought: Read the target.\nAction: read_file\nAction Input: {"path":"status.py"}',
        (
            'Thought: Preview the change.\nAction: preview_patch\nAction Input: '
            '{"path":"status.py","old_text":"return 0","new_text":"return 1"}'
        ),
        "Final Answer: I could not make the preview.",
    ]
    fake_client = FakeOpenAI(replies=replies)
    agent = ReActAgent(
        config=AgentConfig(verbose=False),
        client=fake_client.as_client(),
        printer=lambda _: None,
        workspace=Workspace.at(root),
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )

    agent.run("Update primary_status only and return a preview.")

    assert agent.last_trace[0].action == "read_file"
    assert not (agent.last_trace[0].observation or "").startswith("Error:")
    observation = agent.last_trace[1].observation or ""
    assert "old text must appear exactly once" in observation
    assert "include the complete named function in old_text" in observation
    assert "include the complete named function in old_text" in str(
        fake_client.calls[2]["messages"]
    )


def test_preview_mode_stops_after_two_failed_preview_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    replies = [
        (
            "Thought: Inspect the first target.\nAction: read_file\nAction Input: "
            '{"path":"src/first.py"}'
        ),
        (
            "Thought: Preview the change.\nAction: preview_patch\nAction Input: "
            '{"path":"src/first.py","old_text":"old","new_text":"new"}'
        ),
        (
            "Thought: Inspect the second target.\nAction: read_file\nAction Input: "
            '{"path":"src/second.py"}'
        ),
        (
            "Thought: Try the other path.\nAction: preview_patch\nAction Input: "
            '{"path":"src/second.py","old_text":"old","new_text":"new"}'
        ),
        "Final Answer: done",
    ]
    agent = ReActAgent(
        config=AgentConfig(verbose=False),
        client=FakeOpenAI(replies=replies).as_client(),
        printer=lambda _: None,
        workspace=Workspace.at(root),
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )
    invoked: list[str] = []

    def failed_preview(step: Step, *, trace_observation: bool = True) -> str:
        del trace_observation
        invoked.append(step.action or "")
        if step.action == "read_file":
            return "Synthetic file contents."
        return "Error: synthetic preview failure."

    monkeypatch.setattr(agent, "_invoke_tool", failed_preview)

    answer = agent.run("Preview the requested local change.")

    assert invoked == ["read_file", "preview_patch", "read_file", "preview_patch"]
    assert "confirm the file path" in answer.lower()
    assert "did not run any tests" in answer.lower()
    assert len(agent.last_trace) == 4


def test_preview_mode_reads_target_after_a_different_file_was_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    read_other_path = (
        "Thought: Inspect a different file.\nAction: read_file\nAction Input: "
        '{"path":"src/other.py"}'
    )
    grounded_preview = (
        "Thought: Preview the inspected change.\nAction: preview_patch\nAction Input: "
        '{"path":"src/value.py","old_text":"return 1","new_text":"return 2"}'
    )
    agent = ReActAgent(
        config=AgentConfig(verbose=False),
        client=FakeOpenAI(
            replies=[
                read_other_path,
                grounded_preview,
                grounded_preview,
                "Final Answer: preview shown",
            ]
        ).as_client(),
        printer=lambda _: None,
        workspace=Workspace.at(root),
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )
    invoked: list[str] = []

    def record_tool_call(step: Step, *, trace_observation: bool = True) -> str:
        del trace_observation
        invoked.append(step.action or "")
        return "Preview only: synthetic diff."

    monkeypatch.setattr(agent, "_invoke_tool", record_tool_call)

    answer = agent.run("Preview the requested change in src/value.py.")

    assert invoked == ["read_file", "read_file", "preview_patch"]
    assert "read_file result" in (agent.last_trace[1].observation or "")
    assert "Preview only: synthetic diff." in (agent.last_trace[1].observation or "")
    assert answer == "preview shown"


def test_preview_mode_accepts_a_path_alias_for_the_read_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    (root / "src").mkdir(parents=True)
    read_target = (
        "Thought: Inspect the target.\nAction: read_file\nAction Input: "
        '{"path":"src/value.py"}'
    )
    preview_alias = (
        "Thought: Preview the inspected target.\nAction: preview_patch\nAction Input: "
        '{"path":"./src/value.py","old_text":"return 1","new_text":"return 2"}'
    )
    agent = ReActAgent(
        config=AgentConfig(verbose=False),
        client=FakeOpenAI(replies=[read_target, preview_alias, "Final Answer: preview shown"])
        .as_client(),
        printer=lambda _: None,
        workspace=Workspace.at(root),
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )
    invoked: list[str] = []

    def record_tool_call(step: Step, *, trace_observation: bool = True) -> str:
        del trace_observation
        invoked.append(step.action or "")
        return "Preview only: synthetic diff."

    monkeypatch.setattr(agent, "_invoke_tool", record_tool_call)

    answer = agent.run("Preview the change in src/value.py.")

    assert invoked == ["read_file", "preview_patch"]
    assert answer == "preview shown"


def test_preview_mode_reads_an_uninspected_target_before_retrying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    (root / "src").mkdir(parents=True)
    target = root / "src" / "value.py"
    target.write_text("def value() -> int:\n    return 1\n", encoding="utf-8")
    preview = (
        "Thought: Preview the requested edit.\nAction: preview_patch\nAction Input: "
        '{"path":"src/value.py","old_text":"return 1","new_text":"return 2"}'
    )
    fake_client = FakeOpenAI(replies=[preview, preview, "Final Answer: preview shown"])
    agent = ReActAgent(
        config=AgentConfig(verbose=False),
        client=fake_client.as_client(),
        printer=lambda _: None,
        workspace=Workspace.at(root),
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )
    invoked: list[str] = []

    def record_tool_call(step: Step, *, trace_observation: bool = True) -> str:
        del trace_observation
        invoked.append(step.action or "")
        if step.action == "read_file":
            return "Synthetic target content: return 1"
        return "Preview only: synthetic diff."

    monkeypatch.setattr(agent, "_invoke_tool", record_tool_call)

    answer = agent.run("Preview changing src/value.py from return 1 to return 2.")

    assert invoked == ["read_file", "preview_patch"]
    assert "Synthetic target content" in (agent.last_trace[0].observation or "")
    assert "Synthetic target content" in str(fake_client.calls[1]["messages"])
    assert answer == "preview shown"


@pytest.mark.parametrize("target_path", ["../outside.py", ".hidden.py"])
def test_preview_mode_does_not_auto_read_refused_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_path: str
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (tmp_path / "outside.py").write_text("outside sentinel", encoding="utf-8")
    (root / ".hidden.py").write_text("hidden sentinel", encoding="utf-8")
    preview = (
        "Thought: Preview the requested edit.\nAction: preview_patch\nAction Input: "
        f'{{"path":"{target_path}","old_text":"sentinel","new_text":"updated"}}'
    )
    agent = ReActAgent(
        config=AgentConfig(verbose=False),
        client=FakeOpenAI(
            replies=[preview, "Final Answer: please choose a readable workspace file"]
        ).as_client(),
        printer=lambda _: None,
        workspace=Workspace.at(root),
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )
    invoked: list[str] = []

    def record_tool_call(step: Step, *, trace_observation: bool = True) -> str:
        del trace_observation
        invoked.append(step.action or "")
        return "unexpected tool invocation"

    monkeypatch.setattr(agent, "_invoke_tool", record_tool_call)

    answer = agent.run("Preview the requested local replacement.")

    assert invoked == []
    assert "please choose a readable workspace file" in answer
    assert "outside sentinel" not in answer
    assert "hidden sentinel" not in answer


def test_opted_in_agent_returns_a_patch_preview_without_changing_a_real_file(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "src.py"
    before = b"def answer():\n    return 1\n"
    target.write_bytes(before)
    read = (
        "Thought: Inspect the target.\n"
        "Action: read_file\n"
        'Action Input: {"path":"src.py"}'
    )
    reply = (
        "Thought: I can preview the requested replacement.\n"
        "Action: preview_patch\n"
        'Action Input: {"path":"src.py","old_text":"return 1","new_text":"return 2"}'
    )
    agent = ReActAgent(
        config=AgentConfig(verbose=False),
        client=FakeOpenAI(
                replies=[read, reply, "Thought: done\nFinal Answer: preview shown"]
        ).as_client(),
        printer=lambda _: None,
        workspace=Workspace.at(root),
        preview_tools=FIXED_PREVIEW_TOOL_ALLOWLIST,
    )

    assert agent.run("Preview this local change") == "preview shown"
    assert agent.last_trace[0].action == "read_file"
    assert agent.last_trace[1].action == "preview_patch"
    assert "+    return 2" in (agent.last_trace[1].observation or "")
    assert target.read_bytes() == before


def test_cli_restricts_preview_mode_to_the_interactive_repl() -> None:
    assert parse_args(["--preview-patches"]).preview_patches is True
    with pytest.raises(SystemExit):
        parse_args(["--preview-patches", "--ask", "review this change"])
    with pytest.raises(SystemExit):
        parse_args(["--preview-patches", "--tool", "read_file"])


def test_cli_passes_preview_capability_only_when_the_flag_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = Workspace.at(tmp_path)
    settings = SimpleNamespace(
        agent_config=lambda: AgentConfig(verbose=False),
        log_level="INFO",
        log_file=None,
        log_console=False,
        workspace=tmp_path,
    )
    captured: list[dict[str, object]] = []

    class StubAgent:
        allowed_tools: frozenset[str] = frozenset()

    def fake_resolve(*_args: object, **_kwargs: object) -> tuple[object, dict[str, str]]:
        return settings, {}

    def fake_agent(**kwargs: object) -> StubAgent:
        captured.append(kwargs)
        return StubAgent()

    monkeypatch.setattr(main, "resolve", fake_resolve)
    monkeypatch.setattr(obs, "configure", lambda **_kwargs: "session")
    monkeypatch.setattr(
        main,
        "without_own_transcripts",
        lambda _root, _log_file: workspace,
    )
    monkeypatch.setattr(main, "ReActAgent", fake_agent)
    monkeypatch.setattr(main, "preflight", lambda _agent: True)
    monkeypatch.setattr(main, "repl", lambda _agent: 0)

    assert main.main(["--preview-patches"]) == 0

    assert captured[0]["preview_tools"] == FIXED_PREVIEW_TOOL_ALLOWLIST





\n