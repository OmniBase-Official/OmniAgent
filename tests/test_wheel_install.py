"""Build, inspect and run isolated wheel and source-distribution installs."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_PRIVATE_MEMBER_NAMES = {
    ".env",
    ".env.example",
    "agents.md",
    "claude.md",
    "codex.md",
    "cursor.md",
    "next_chat.md",
}
_PRIVATE_MEMBER_DIRECTORIES = {
    ".claude",
    ".codex",
    "data",
    "docs",
    "models",
    "notebooks",
    "questions",
    "scripts",
    "tests",
}
# Directories the real source distribution may ship although the wheel must not.
# setuptools adds `tests/` to an sdist by default, and the owner decided on 2026-12-23 to keep
# it there. Remove `tests` from this set and
# test_real_sdist_ships_no_private_members_beyond_the_allowed_ones goes red; a MANIFEST.in
# line `prune tests` would keep it green if that decision is ever reversed.
_SDIST_ALLOWED_DIRECTORIES = frozenset({"tests"})


def _project_metadata() -> dict[str, Any]:
    return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _copy_build_inputs(source: Path) -> tuple[dict[str, Any], list[str]]:
    source.mkdir()
    for filename in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copy2(REPO_ROOT / filename, source / filename)
    (source / ".env").write_text("PACKAGE_SENTINEL=not-a-secret\n", encoding="utf-8")
    (source / "AGENTS.md").write_text("Local instructions fixture.\n", encoding="utf-8")
    private_docs = source / "docs"
    private_docs.mkdir()
    (private_docs / "internal.md").write_text("Private documentation fixture.\n", encoding="utf-8")

    project = _project_metadata()
    modules: list[str] = project["tool"]["setuptools"]["py-modules"]
    for module in modules:
        shutil.copy2(REPO_ROOT / f"{module}.py", source / f"{module}.py")
    return project, modules


def _build_sdist(source: Path, output: Path) -> Path:
    output.mkdir()
    build_command = (
        "import sys; from setuptools.build_meta import build_sdist; "
        "build_sdist(sys.argv[1])"
    )
    result = subprocess.run(  # noqa: S603 - fixed setuptools command and temporary output path
        [sys.executable, "-c", build_command, str(output)],
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "project.license" not in result.stdout + result.stderr
    return next(output.glob("omniagent-*.tar.gz"))


def _build_wheel(source: Path, output: Path) -> Path:
    output.mkdir()
    result = subprocess.run(  # noqa: S603 - fixed pip wheel command and temporary source tree
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "--wheel-dir",
            str(output),
            str(source),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "project.license" not in result.stdout + result.stderr
    return next(output.glob("omniagent-*.whl"))


def _contains_private_member(
    member: str, allowed_directories: frozenset[str] = frozenset()
) -> bool:
    parts = PurePosixPath(member).parts
    lowered_parts = {part.lower() for part in parts}
    basenames = {PurePosixPath(part).name.lower() for part in parts}
    return bool(
        basenames & _PRIVATE_MEMBER_NAMES
        or lowered_parts & (_PRIVATE_MEMBER_DIRECTORIES - allowed_directories)
        or any(part.startswith(".env.") for part in basenames)
    )


def _install_artifact(artifact: Path, install_dir: Path) -> None:
    temp_dir = install_dir.parent / f"pip-temp-{install_dir.name}"
    temp_dir.mkdir()
    environment = os.environ.copy()
    environment["TMP"] = str(temp_dir)
    environment["TEMP"] = str(temp_dir)
    environment["TMPDIR"] = str(temp_dir)
    subprocess.run(  # noqa: S603 - fixed pip command and local build artifact
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-deps",
            "--no-build-isolation",
            "--target",
            str(install_dir),
            str(artifact),
        ],
        env=environment,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _run_installed_cli(
    install_dir: Path,
    runner_dir: Path,
) -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str]]:
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(install_dir)
    runner_code = "; ".join(
        [
            "import main",
            "print(main.__file__)",
            "raise SystemExit(main.main(['--help']))",
        ]
    )
    module_result = subprocess.run(  # noqa: S603 - fixed import and help command
        [sys.executable, "-c", runner_code],
        cwd=runner_dir,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    script_names = ("omniagent.exe", "omniagent") if os.name == "nt" else ("omniagent",)
    script_candidates = [
        install_dir / directory / name
        for directory in ("bin", "Scripts")
        for name in script_names
    ]
    script = next(candidate for candidate in script_candidates if candidate.is_file())
    command_result = subprocess.run(  # noqa: S603 - generated local console script with fixed args
        [str(script), "--help"],
        cwd=runner_dir,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return module_result, command_result


def test_project_installs_the_omniagent_cli_entrypoint() -> None:
    project = _project_metadata()

    assert project["project"]["scripts"]["omniagent"] == "main:main"
    assert project["project"]["license"] == "MIT"
    assert project["project"]["license-files"] == ["LICENSE"]


def test_training_extra_uses_the_dependabot_patched_transformers_version() -> None:
    project = _project_metadata()

    assert "transformers==5.25.0" in project["project"]["optional-dependencies"]["training"]


@pytest.mark.parametrize(
    "member",
    [".env", "nested/.env.fixture", "AGENTS.md", ".codex/skills/local.md", "docs/internal.md"],
)
def test_private_source_members_are_identified(member: str) -> None:
    assert _contains_private_member(member)


def _assert_wheel_contents(wheel: Path, modules: list[str]) -> None:
    with zipfile.ZipFile(wheel) as archive:
        wheel_members = archive.namelist()
        entry_points_files = [
            member for member in wheel_members if member.endswith(".dist-info/entry_points.txt")
        ]
        assert len(entry_points_files) == 1
        entry_points = archive.read(entry_points_files[0]).decode("utf-8")
    assert "omniagent = main:main" in entry_points
    assert {f"{module}.py" for module in modules} <= set(wheel_members)
    assert not any(_contains_private_member(member) for member in wheel_members)


def _sdist_members(sdist: Path) -> list[str]:
    with tarfile.open(sdist, mode="r:gz") as archive:
        return [member.name for member in archive.getmembers() if member.isfile()]


def _assert_sdist_contents(sdist: Path, modules: list[str]) -> None:
    sdist_members = _sdist_members(sdist)
    sdist_basenames = {PurePosixPath(member).name for member in sdist_members}
    assert {f"{module}.py" for module in modules} <= sdist_basenames
    assert {"pyproject.toml", "README.md", "LICENSE"} <= sdist_basenames
    assert not any(_contains_private_member(member) for member in sdist_members)


def _copy_repository_files(source: Path) -> list[str]:
    """Copy the files git lists for the repository (tracked, or untracked and not ignored).

    This is the tree a clean checkout builds from, including `tests/` and any `MANIFEST.in`,
    and it keeps the build from writing an egg-info folder into the repository.
    """
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is unavailable, so the repository file list cannot be read")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    listing = subprocess.run(  # noqa: S603 - fixed read-only git command on the repository
        [git, "-C", str(REPO_ROOT), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        env=environment,
        check=False,
        capture_output=True,
        timeout=30,
    )
    if listing.returncode != 0:
        pytest.skip("the repository is not a git checkout, so its file list cannot be read")
    source.mkdir()
    copied: list[str] = []
    for raw in listing.stdout.split(b"\0"):
        if not raw:
            continue
        relative = PurePosixPath(raw.decode("utf-8", errors="replace"))
        if relative.is_absolute() or ".." in relative.parts:
            continue
        origin = REPO_ROOT.joinpath(*relative.parts)
        if not origin.is_file():
            continue
        target = source.joinpath(*relative.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(origin, target)
        copied.append(relative.as_posix())
    return copied


def _assert_installed_exporter(wheel_install: Path, runner_dir: Path) -> None:
    log_path = runner_dir / "fixture.jsonl"
    prompt = "You are a fixture agent."
    records = [
        {"event": "agent.created", "session_id": "fixture", "system_prompt": prompt},
        {
            "event": "agent.turn.start",
            "session_id": "fixture",
            "turn": 1,
            "question": "How much is two plus two?",
        },
        {
            "event": "agent.llm.response",
            "session_id": "fixture",
            "turn": 1,
            "step": 1,
            "reply": "Thought: calculate.\nAction: calculate\nAction Input: 2 + 2",
        },
        {
            "event": "agent.tool.result",
            "session_id": "fixture",
            "turn": 1,
            "step": 1,
            "ok": True,
            "observation": "2 + 2 = 4",
        },
        {
            "event": "agent.llm.response",
            "session_id": "fixture",
            "turn": 1,
            "step": 2,
            "reply": "Thought: done.\nFinal Answer: 4",
        },
        {"event": "agent.turn.end", "session_id": "fixture", "turn": 1, "answer": "4"},
    ]
    log_path.write_text(
        "\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8"
    )
    dataset_path = runner_dir / "fixture-dataset.jsonl"
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(wheel_install)
    runner_code = "; ".join(
        [
            "import export_dataset, dataset_provenance, sys",
            "print(export_dataset.__file__)",
            "print(dataset_provenance.__file__)",
            "raise SystemExit(export_dataset.main(sys.argv[1:]))",
        ]
    )
    result = subprocess.run(  # noqa: S603 - fixed exporter command and temporary fixture files
        [
            sys.executable,
            "-c",
            runner_code,
            str(log_path),
            "--output",
            str(dataset_path),
            "--stats",
        ],
        cwd=runner_dir,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert str(wheel_install) in result.stdout
    assert dataset_path.is_file()
    assert dataset_path.with_name(dataset_path.name + ".provenance.json").is_file()


def test_wheel_and_sdist_are_clean_installable_artifacts(tmp_path: Path) -> None:
    if importlib.util.find_spec("setuptools") is None:
        pytest.skip("setuptools build tools are unavailable in this environment")

    # This tree is synthetic: it proves that private root-level files lying next to the project
    # are not picked up. It has no `tests/` and no MANIFEST.in, so it cannot see either; the real
    # file list is checked by test_real_sdist_ships_no_private_members_beyond_the_allowed_ones.
    source = tmp_path / "source"
    project, modules = _copy_build_inputs(source)
    wheel = _build_wheel(source, tmp_path / "wheel")
    sdist = _build_sdist(source, tmp_path / "sdist")
    assert project["project"]["name"] == "omniagent"
    _assert_wheel_contents(wheel, modules)
    _assert_sdist_contents(sdist, modules)

    sdist_source_dir = tmp_path / "sdist-source"
    sdist_source_dir.mkdir()
    with tarfile.open(sdist, mode="r:gz") as archive:
        archive.extractall(sdist_source_dir, filter="data")
    unpacked_source = sdist_source_dir / f"omniagent-{project['project']['version']}"
    sdist_wheel = _build_wheel(unpacked_source, tmp_path / "sdist-wheel")

    runner_dir = tmp_path / "runner"
    runner_dir.mkdir()
    installed_dirs: dict[str, Path] = {}
    for kind, artifact in (("wheel", wheel), ("sdist", sdist_wheel)):
        install_dir = tmp_path / f"install-{kind}"
        install_dir.mkdir()
        _install_artifact(artifact, install_dir)
        module_result, command_result = _run_installed_cli(install_dir, runner_dir)
        assert "usage: omniagent" in module_result.stdout
        assert str(install_dir) in module_result.stdout
        assert "usage: omniagent" in command_result.stdout
        installed_dirs[kind] = install_dir
    _assert_installed_exporter(installed_dirs["wheel"], runner_dir)


def test_real_sdist_ships_no_private_members_beyond_the_allowed_ones(tmp_path: Path) -> None:
    if importlib.util.find_spec("setuptools") is None:
        pytest.skip("setuptools build tools are unavailable in this environment")

    source = tmp_path / "source"
    copied = _copy_repository_files(source)
    assert {"pyproject.toml", "agent.py", "tests/test_wheel_install.py"} <= set(copied)
    sdist = _build_sdist(source, tmp_path / "sdist")

    members = _sdist_members(sdist)
    assert any(PurePosixPath(member).name == "agent.py" for member in members)
    private = [
        member for member in members if _contains_private_member(member, _SDIST_ALLOWED_DIRECTORIES)
    ]
    assert not private, f"private members in the real sdist (first 20): {private[:20]}"
