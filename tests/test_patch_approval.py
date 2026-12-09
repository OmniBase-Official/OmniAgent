"""Focused regressions for staged patch validation and interactive approval."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import main
import observability as obs
from agent import AgentConfig, ReActAgent
from patch_approval import PatchProposalError, stage_patch
from sandbox import SandboxError, Workspace
from tests.fakes import FakeOpenAI


def _input(path: str, diff: str) -> str:
    return json.dumps({"path": path, "diff": diff})


def _diff(path: str, old: str, new: str) -> str:
    return (
        f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n"
        f"-{old}\n+{new}\n"
    )


def test_stage_patch_creates_complete_preview_and_binds_base(tmp_path: Path) -> None:
    target = tmp_path / "note.txt"
    target.write_bytes(b"old\n")
    workspace = Workspace.at(tmp_path)

    proposal = stage_patch(
        workspace, _input("note.txt", _diff("note.txt", "old", "new"))
    )

    assert proposal.path == "note.txt"
    assert proposal.diff == _diff("note.txt", "old", "new")
    assert len(proposal.digest) == 64
    assert proposal.base_sha256
    assert proposal.replacement == b"new\n"
    assert target.read_bytes() == b"old\n"


def test_stage_patch_refuses_no_op_diff(tmp_path: Path) -> None:
    (tmp_path / "note.txt").write_bytes(b"same\n")

    with pytest.raises(PatchProposalError):
        stage_patch(
            Workspace.at(tmp_path),
            _input("note.txt", _diff("note.txt", "same", "same")),
        )


@pytest.mark.parametrize(
    ("path", "diff", "initial"),
    [
        (
            "note.txt",
            "--- a/note.txt\n+++ b/other.txt\n@@ -1 +1 @@\n-old\n+new\n",
            b"old\n",
        ),
        ("note.txt", "--- a/note.txt\n+++ b/note.txt\n", b"old\n"),
        (
            "../outside.txt",
            "--- a/../outside.txt\n+++ b/../outside.txt\n@@ -1 +1 @@\n-old\n+new\n",
            b"old\n",
        ),
        (
            "sub/../note.txt",
            "--- a/sub/../note.txt\n+++ b/sub/../note.txt\n@@ -1 +1 @@\n-old\n+new\n",
            b"old\n",
        ),
        (
            "/absolute.txt",
            "--- a/absolute.txt\n+++ b/absolute.txt\n@@ -1 +1 @@\n-old\n+new\n",
            b"old\n",
        ),
        (
            "C:\\outside.txt",
            "--- a/C:\\outside.txt\n+++ b/C:\\outside.txt\n@@ -1 +1 @@\n-old\n+new\n",
            b"old\n",
        ),
        (
            "//server/share.txt",
            "--- a//server/share.txt\n+++ b//server/share.txt\n@@ -1 +1 @@\n-old\n+new\n",
            b"old\n",
        ),
        (".hidden", "--- a/.hidden\n+++ b/.hidden\n@@ -1 +1 @@\n-old\n+new\n", b"old\n"),
        ("secret.pem", "--- a/secret.pem\n+++ b/secret.pem\n@@ -1 +1 @@\n-old\n+new\n", b"old\n"),
    ],
)
def test_stage_patch_refuses_invalid_path_or_diff(
    tmp_path: Path, path: str, diff: str, initial: bytes
) -> None:
    (tmp_path / "note.txt").write_bytes(initial)
    with pytest.raises((PatchProposalError, SandboxError)):
        stage_patch(Workspace.at(tmp_path), _input(path, diff))


def test_stage_patch_requires_one_matching_file_and_existing_text(
    tmp_path: Path,
) -> None:
    (tmp_path / "note.txt").write_bytes(b"old\n")
    workspace = Workspace.at(tmp_path)
    multi_file = "diff --git a/note.txt b/note.txt\n" + _diff("note.txt", "old", "new")

    create_file = "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+new\n"
    delete_file = "--- a/note.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n"
    for invalid_diff in (multi_file, create_file, delete_file):
        with pytest.raises(PatchProposalError):
            stage_patch(workspace, _input("note.txt", invalid_diff))

    (tmp_path / "binary.txt").write_bytes(b"old\x00\n")
    with pytest.raises(PatchProposalError):
        stage_patch(workspace, _input("binary.txt", _diff("binary.txt", "old", "new")))

    (tmp_path / "invalid.txt").write_bytes(b"\xff\xfe")
    with pytest.raises(PatchProposalError):
        stage_patch(
            workspace, _input("invalid.txt", _diff("invalid.txt", "old", "new"))
        )


def test_stage_patch_rejects_symlink(tmp_path: Path) -> None:
    target = tmp_path / "note.txt"
    target.write_bytes(b"old\n")
    workspace = Workspace.at(tmp_path)
    try:
        (tmp_path / "linked.txt").symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable")

    with pytest.raises(PatchProposalError):
        stage_patch(
            workspace, _input("linked.txt", _diff("linked.txt", "old", "new"))
        )


def test_stage_patch_rejects_hardlink(tmp_path: Path) -> None:
    target = tmp_path / "note.txt"
    target.write_bytes(b"old\n")
    workspace = Workspace.at(tmp_path)
    try:
        (tmp_path / "hardlinked.txt").hardlink_to(target)
    except OSError:
        pytest.skip("hard-link creation is unavailable")

    with pytest.raises(PatchProposalError):
        stage_patch(
            workspace,
            _input("hardlinked.txt", _diff("hardlinked.txt", "old", "new")),
        )


def test_stage_patch_rejects_oversized_result(tmp_path: Path) -> None:
    (tmp_path / "small.txt").write_bytes(b"old\n")
    small_workspace = Workspace.at(tmp_path, max_file_bytes=4)
    with pytest.raises(PatchProposalError):
        stage_patch(
            small_workspace,
            _input("small.txt", _diff("small.txt", "old", "replacement")),
        )


def test_stage_patch_preserves_crlf_and_missing_final_newline(tmp_path: Path) -> None:
    (tmp_path / "crlf.txt").write_bytes(b"old\r\n")
    workspace = Workspace.at(tmp_path)
    crlf = stage_patch(workspace, _input("crlf.txt", _diff("crlf.txt", "old", "new")))
    assert crlf.replacement == b"new\r\n"

    (tmp_path / "plain.txt").write_bytes(b"old")
    plain_diff = (
        "--- a/plain.txt\n+++ b/plain.txt\n@@ -1 +1 @@\n"
        "-old\n\\ No newline at end of file\n"
        "+new\n\\ No newline at end of file\n"
    )
    plain = stage_patch(workspace, _input("plain.txt", plain_diff))
    assert plain.replacement == b"new"


def test_stage_patch_preserves_unicode_line_separators(tmp_path: Path) -> None:
    (tmp_path / "unicode.txt").write_bytes("alpha\u2028beta\nold\n".encode("utf-8"))
    diff = (
        "--- a/unicode.txt\n+++ b/unicode.txt\n@@ -1,2 +1,2 @@\n"
        " alpha\u2028beta\n-old\n+new\n"
    )

    proposal = stage_patch(Workspace.at(tmp_path), _input("unicode.txt", diff))

    assert proposal.replacement == "alpha\u2028beta\nnew\n".encode("utf-8")


def test_stage_patch_refuses_lone_surrogate_in_hunk_header(tmp_path: Path) -> None:
    (tmp_path / "note.txt").write_bytes(b"old\n")
    diff = (
        "--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\ud800\n"
        "-old\n+new\n"
    )

    with pytest.raises(PatchProposalError):
        stage_patch(Workspace.at(tmp_path), _input("note.txt", diff))


def test_patch_approval_requires_exact_digest_and_unchanged_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "note.txt"
    target.write_bytes(b"old\n")
    workspace = Workspace.at(tmp_path)
    proposal = stage_patch(workspace, _input("note.txt", _diff("note.txt", "old", "new")))
    agent = _agent(workspace)

    monkeypatch.setattr("builtins.input", lambda _prompt: "apply wrong")
    main._review_patch(agent, proposal)
    assert target.read_bytes() == b"old\n"

    monkeypatch.setattr("builtins.input", lambda _prompt: f"apply {proposal.digest}")
    main._review_patch(agent, proposal)
    assert target.read_bytes() == b"new\n"
    assert "--- a/note.txt" in capsys.readouterr().out


def test_patch_approval_refuses_changed_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "note.txt"
    target.write_bytes(b"old\n")
    workspace = Workspace.at(tmp_path)
    proposal = stage_patch(workspace, _input("note.txt", _diff("note.txt", "old", "new")))
    target.write_bytes(b"changed\n")

    monkeypatch.setattr("builtins.input", lambda _prompt: f"apply {proposal.digest}")
    main._review_patch(_agent(workspace), proposal)

    assert target.read_bytes() == b"changed\n"


def test_patch_flag_is_interactive_only() -> None:
    assert main.parse_args(["--approve-patches"]).approve_patches is True
    with pytest.raises(SystemExit):
        main.parse_args(["--approve-patches", "--ask", "edit file"])
    with pytest.raises(SystemExit):
        main.parse_args(["--approve-patches", "--tool", "calculate", "--tool-input", "1+1"])
    with pytest.raises(SystemExit):
        main.parse_args(["--approve-patches", "--print-config"])


def test_model_action_text_cannot_act_as_approval(tmp_path: Path) -> None:
    (tmp_path / "note.txt").write_bytes(b"old\n")
    workspace = Workspace.at(tmp_path)

    with pytest.raises(PatchProposalError):
        stage_patch(workspace, _input("note.txt", "apply " + "0" * 64))


def test_library_agent_is_patch_disabled_by_default(tmp_path: Path) -> None:
    agent = _agent(Workspace.at(tmp_path))

    assert agent.patch_staging_enabled is False
    assert agent.take_patch_proposal() is None


def test_model_proposal_is_staged_without_logging_its_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "note.txt").write_bytes(b"old\n")
    diff = _diff("note.txt", "old", "new")
    reply = "Thought: Make the requested edit.\nAction: propose_patch\nAction Input: " + _input(
        "note.txt", diff
    )
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        obs,
        "event",
        lambda name, **fields: events.append((name, fields)),
    )
    printed: list[str] = []
    agent = ReActAgent(
        config=AgentConfig(verbose=True),
        client=FakeOpenAI([reply]).as_client(),
        printer=printed.append,
        workspace=Workspace.at(tmp_path),
        patch_staging_enabled=True,
    )

    assert agent.run("Edit note.txt") == "A patch proposal is ready for review."
    proposal = agent.take_patch_proposal()

    assert proposal is not None
    assert agent.take_patch_proposal() is None
    assert proposal.diff == diff
    assert diff not in repr(events)
    assert diff not in "".join(printed)
    assert "[patch proposal contents redacted]" in repr(events)


def _agent(workspace: Workspace) -> ReActAgent:
    return ReActAgent(client=FakeOpenAI().as_client(), workspace=workspace)
