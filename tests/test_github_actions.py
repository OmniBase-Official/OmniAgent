"""Regression checks for the security-sensitive GitHub Actions contract."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
CI_WORKFLOW = WORKFLOWS / "ci.yml"
WAKATIME_WORKFLOW = WORKFLOWS / "waka-readme.yml"


def _workflow_files() -> list[Path]:
    return sorted((*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")))


def _job_block(content: str, job_name: str) -> str:
    lines = content.splitlines()
    start = lines.index(f"  {job_name}:")
    end = next(
        (
            index
            for index in range(start + 1, len(lines))
            if lines[index].startswith("  ") and not lines[index].startswith("    ")
        ),
        len(lines),
    )
    return "\n".join(lines[start:end])


def test_workflows_pin_actions_and_disable_persisted_checkout_credentials() -> None:
    workflows = _workflow_files()
    assert workflows

    for workflow in workflows:
        lines = workflow.read_text(encoding="utf-8").splitlines()
        action_refs = [
            line.strip()
            .removeprefix("- ")
            .removeprefix("uses: ")
            .split(" #", maxsplit=1)[0]
            for line in lines
            if line.strip().removeprefix("- ").startswith("uses:")
        ]
        checkout_lines = [
            index
            for index, line in enumerate(lines)
            if line.strip().removeprefix("- ").startswith("uses: actions/checkout@")
        ]

        assert action_refs
        assert all("@" in ref for ref in action_refs)
        assert all(
            len(ref.rsplit("@", maxsplit=1)[1]) == 40
            and all(char in "0123456789abcdef" for char in ref.rsplit("@", maxsplit=1)[1])
            for ref in action_refs
        )
        assert checkout_lines
        for index in checkout_lines:
            checkout_step = lines[index : index + 5]
            assert any(line.strip() == "persist-credentials: false" for line in checkout_step)
        assert "pull_request_target:" not in workflow.read_text(encoding="utf-8")


def test_ci_workflow_does_not_receive_secrets() -> None:
    content = CI_WORKFLOW.read_text(encoding="utf-8")

    assert "${{ secrets." not in content
    assert "permissions:\n  contents: read" in content


def test_wakatime_privileged_jobs_are_main_only_and_time_bounded() -> None:
    content = WAKATIME_WORKFLOW.read_text(encoding="utf-8")

    for job_name in ("update-readme", "propose-readme"):
        job = _job_block(content, job_name)
        assert "if: github.ref == 'refs/heads/main'" in job
        assert "timeout-minutes:" in job


def test_wakatime_pr_guard_rejects_non_readme_changes() -> None:
    content = WAKATIME_WORKFLOW.read_text(encoding="utf-8")
    non_readme_guard = (
        "git diff --quiet origin/main...origin/wakatime-stats -- . "
        "':(exclude)README.md'"
    )

    assert non_readme_guard in content
    assert "git diff --quiet origin/main...origin/wakatime-stats -- README.md" in content
