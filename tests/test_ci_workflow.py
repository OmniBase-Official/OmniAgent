"""The CI workflow keeps running on the integration branch (brief 56).

The workflow names the integration branch by hand in two places. If that branch is renamed, or
one list is edited and the other not, CI stops running on the line that holds the code and
nothing fails. This test fails instead. It also pins the two jobs and the read-only token.

PyYAML is not in the ``[dev]`` extra and a dependency is not worth adding for one file, so
``read_workflow`` is a small reader bound to THIS file's shape: two-space indentation, inline
``branches: [a, b]`` lists, a ``permissions`` block of plain ``key: value`` lines. If the file
is reshaped (block-style lists, anchors, a flow-style mapping) the reader raises and the test
fails loudly; it never passes by finding nothing.

Static: reads one file, no network, no git.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parent.parent
WORKFLOW = PROJECT / ".github" / "workflows" / "ci.yml"

#: The one place the branch name is written in this test.
INTEGRATION_BRANCH = "integration/canonical-20261122"
EXPECTED_JOBS = {"gates", "windows-tests"}


def _block(lines: list[str], header: str, indent: int) -> list[str]:
    """The lines indented deeper than ``header`` under it (header is at ``indent``)."""
    start = next(
        (index for index, line in enumerate(lines) if line == " " * indent + header + ":"), None
    )
    if start is None:
        raise AssertionError(f"ci.yml has no '{header}:' at indent {indent}; shape-bound reader")
    body: list[str] = []
    for line in lines[start + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line)
    return body


def read_workflow(text: str) -> dict[str, object]:
    lines = [line.split(" #")[0].rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    triggers = _block(lines, "on", 0)
    branches: dict[str, list[str]] = {}
    for event in ("push", "pull_request"):
        match = [
            re.fullmatch(r"\s{4}branches: \[(.*)\]", line)
            for line in _block(triggers, event, 2)
            if line.strip().startswith("branches:")
        ]
        if len(match) != 1 or match[0] is None:
            raise AssertionError(f"ci.yml '{event}' has no single inline 'branches: [..]' line")
        branches[event] = [name.strip() for name in match[0].group(1).split(",") if name.strip()]
    names = _block(lines, "jobs", 0)
    jobs = {line.strip()[:-1] for line in names if re.fullmatch(r"  [\w-]+:", line)}
    permissions = {
        key.strip(): value.strip()
        for key, _, value in (line.partition(":") for line in _block(lines, "permissions", 0))
        if key.strip()
    }
    return {"branches": branches, "jobs": jobs, "permissions": permissions}


def current() -> dict[str, object]:
    return read_workflow(WORKFLOW.read_text(encoding="utf-8"))


def mutated(old: str, new: str) -> str:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert text.count(old) >= 1, f"{old!r} is not in ci.yml; the test below would prove nothing"
    return text.replace(old, new, 1)


def _workflow_events(text: str) -> set[str]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    triggers = _block(lines, "on", 0)
    events = {
        match.group(1)
        for line in triggers
        if (match := re.fullmatch(r"  ([A-Za-z_][\w-]*):(?:[ \t]+#.*)?", line)) is not None
    }
    if not events:
        raise AssertionError("ci.yml has no workflow event keys; shape-bound reader")
    return events


_SECRET_CONTEXT = re.compile(r"\$\{\{\s*secrets(?:\s*\.|\s*\[)", re.IGNORECASE)


def _uses_secret_context(text: str) -> bool:
    return _SECRET_CONTEXT.search(text) is not None


def lists(workflow: dict[str, object]) -> dict[str, list[str]]:
    return workflow["branches"]  # type: ignore[return-value]


def test_both_triggers_run_on_main_and_the_integration_branch() -> None:
    for event, names in lists(current()).items():
        assert {"main", INTEGRATION_BRANCH} <= set(names), f"{event} lacks main or integration"


def test_the_two_trigger_lists_are_the_same() -> None:
    triggers = lists(current())

    assert sorted(triggers["push"]) == sorted(triggers["pull_request"])


def test_the_two_jobs_are_still_defined() -> None:
    assert current()["jobs"] == EXPECTED_JOBS


def test_the_token_stays_read_only() -> None:
    assert current()["permissions"] == {"contents": "read"}


def test_the_reader_sees_a_missing_integration_branch() -> None:
    workflow = read_workflow(mutated("[main, " + INTEGRATION_BRANCH + "]", "[main]"))

    assert INTEGRATION_BRANCH not in lists(workflow)["push"]
    assert INTEGRATION_BRANCH in lists(workflow)["pull_request"]


def test_the_reader_sees_two_lists_that_differ() -> None:
    text = mutated("[main, " + INTEGRATION_BRANCH + "]", "[main, other]")
    triggers = lists(read_workflow(text))

    assert sorted(triggers["push"]) != sorted(triggers["pull_request"])


def test_the_reader_sees_a_widened_token() -> None:
    assert read_workflow(mutated("contents: read", "contents: write"))["permissions"] == {
        "contents": "write"
    }
    assert read_workflow(mutated("contents: read", "contents: read\n  id-token: write"))[
        "permissions"
    ] == {"contents": "read", "id-token": "write"}


def test_the_reader_sees_a_missing_job() -> None:
    assert read_workflow(mutated("  windows-tests:", "  windows-renamed:"))["jobs"] != EXPECTED_JOBS


def test_a_reshaped_file_fails_loudly_instead_of_passing() -> None:
    reshaped = mutated("branches: [main, " + INTEGRATION_BRANCH + "]", "branches:\n      - main")

    with pytest.raises(AssertionError, match=r"shape-bound|inline"):
        read_workflow(reshaped)


# --------------------------------------------------------------------------- #
# Actions are pinned (brief 62)
# --------------------------------------------------------------------------- #

WORKFLOWS = WORKFLOW.parent
SECURITY_WORKFLOW = WORKFLOWS / "security.yml"
#: ``uses: owner/repo[/path]@<40 hex> # vN[.N.N]``: a commit cannot be moved the way a tag can.
PINNED = re.compile(r"\s*(?:- )?uses: [\w.-]+(?:/[\w.-]+)+@[0-9a-f]{40} # v\d+(?:\.\d+)*")


def uses_lines(text: str) -> list[str]:
    """Every line that mentions ``uses:`` outside a comment, in any YAML style."""
    return [
        line.rstrip()
        for line in text.replace("\r\n", "\n").split("\n")
        if not line.lstrip().startswith("#") and re.search(r"\buses['\"]?\s*:", line)
    ]


def unpinned(text: str) -> list[str]:
    return [line.strip() for line in uses_lines(text) if not PINNED.fullmatch(line)]


def checkouts_that_keep_credentials(text: str) -> int:
    steps = re.split(r"(?m)^ {6}- ", text.replace("\r\n", "\n"))
    return sum(
        "actions/checkout@" in step and "persist-credentials: false" not in step for step in steps
    )


def test_every_action_in_every_workflow_is_pinned_to_a_commit() -> None:
    files = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    texts = {path.name: path.read_text(encoding="utf-8") for path in files}

    assert sum(len(uses_lines(text)) for text in texts.values()) >= 4, "nothing was checked"
    assert {name: found for name, text in texts.items() if (found := unpinned(text))} == {}


@pytest.mark.parametrize(
    "line",
    [
        "      - uses: actions/checkout@v4",
        "      - uses: actions/checkout@main # v4",
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
        "      - uses: actions/checkout@3d3c42e # v7.0.1",
        "        uses: actions/checkout@v7.0.1 # 3d3c42e5aac5ba805825da76410c181273ba90b1",
        "      - {uses: actions/checkout@v4}",
        '      - "uses": actions/checkout@v4',
    ],
)
def test_an_action_that_is_not_pinned_with_its_version_is_found(line: str) -> None:
    assert unpinned(f"steps:\n{line}\n") == [line.strip()]


def test_the_checkout_token_is_not_left_in_the_work_tree() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")

    assert checkouts_that_keep_credentials(text) == 0
    assert checkouts_that_keep_credentials(mutated("persist-credentials: false", "x: y")) == 1


def test_workflow_event_reader_finds_pull_request_target_with_crlf() -> None:
    text = "on:\r\n  pull_request_target: # untrusted event\r\n    types: [opened]\r\n"

    assert _workflow_events(text) == {"pull_request_target"}


def test_workflow_event_reader_fails_closed_on_unsupported_shape() -> None:
    with pytest.raises(AssertionError, match="shape-bound reader"):
        _workflow_events("on: push\n")


@pytest.mark.parametrize(
    "expression",
    ["${{ secrets.API_KEY }}", "${{ secrets['API_KEY'] }}", "${{  SeCrEtS . API_KEY }}"],
)
def test_secret_context_reader_detects_dot_and_bracket_forms(expression: str) -> None:
    assert _uses_secret_context(expression)


def test_ci_workflow_does_not_use_privileged_triggers_or_secrets() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")

    assert "pull_request_target" not in _workflow_events(text)
    assert not _uses_secret_context(text)


def test_security_workflow_scans_pull_requests_pushes_and_on_a_schedule() -> None:
    text = SECURITY_WORKFLOW.read_text(encoding="utf-8")
    events = _workflow_events(text)

    assert {"pull_request", "push", "schedule", "workflow_dispatch"} <= events
    assert "pull_request_target" not in events
    assert not _uses_secret_context(text)


def test_security_workflow_runs_codeql_and_pip_audit() -> None:
    text = SECURITY_WORKFLOW.read_text(encoding="utf-8")

    assert "github/codeql-action/init@" in text
    assert "github/codeql-action/analyze@" in text
    assert "pypa/gh-action-pip-audit@" in text
    assert "languages: actions, python" in text
    assert "security-extended" in text
    assert "virtual-environment: .venv" in text
    assert "local: true" in text
    assert "internal-be-careful-allow-failure: true" not in text


def test_security_workflow_scopes_code_scanning_permission_to_codeql() -> None:
    text = SECURITY_WORKFLOW.read_text(encoding="utf-8")
    lines = text.replace("\r\n", "\n").splitlines()
    codeql = _block(lines, "codeql", 2)
    permissions = _block(codeql, "permissions", 4)

    assert any(line.strip() == "contents: read" for line in permissions)
    assert any(line.strip() == "security-events: write" for line in permissions)
    assert any(line.strip() == "actions: read" for line in permissions)
    assert "permissions:\n  contents: read" in text


def test_security_workflow_does_not_upload_codeql_results_from_fork_prs() -> None:
    text = SECURITY_WORKFLOW.read_text(encoding="utf-8")

    assert "upload: ${{ github.event.pull_request.head.repo.fork && 'never' || 'always' }}" in text
