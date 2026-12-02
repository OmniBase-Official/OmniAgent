"""The ``torch`` requirement keeps a floor of at least 2.10.0 (brief 63).

``torch>=2.4`` let a fresh install pick a build with published code-execution advisories in
checkpoint loading (fixed in 2.6.0 and 2.10.0). The training extras are not installed by the
tests, so this reads ``pyproject.toml`` only, with the standard library.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"
FLOOR = (2, 10, 0)
TORCH = re.compile(r"\s*torch(?![\w.-])(.*)", re.IGNORECASE)
LOWER = re.compile(r"\s*(?:>=|==|~=|>)\s*(\d+(?:\.\d+)*)")


def lower_bound(requirement: str) -> tuple[int, ...] | None:
    """The highest lower bound a requirement states, padded to three parts, or None."""
    match = TORCH.fullmatch(requirement.split(";", 1)[0])
    assert match is not None, f"not a torch requirement: {requirement!r}"
    bounds = [
        tuple(int(part) for part in found.group(1).split("."))
        for specifier in match.group(1).split(",")
        if (found := LOWER.match(specifier))
    ]
    return max((*bound, 0, 0)[: max(len(bound), 3)] for bound in bounds) if bounds else None


def torch_requirements() -> list[str]:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    lists = [project.get("dependencies", []), *project.get("optional-dependencies", {}).values()]
    return [item for items in lists for item in items if TORCH.fullmatch(item.split(";", 1)[0])]


def test_every_torch_requirement_starts_at_the_floor() -> None:
    found = torch_requirements()

    assert found, "no torch requirement was found, so nothing was checked"
    low = [item for item in found if (lower_bound(item) or (0,)) < FLOOR]
    assert low == [], f"torch must start at 2.10.0 or later: {low}"


@pytest.mark.parametrize(
    ("requirement", "enough"),
    [
        ("torch>=2.10.0", True),
        ("torch>=2.10", True),
        ("torch >= 2.14.1, <3", True),
        ("Torch==2.14.1+cu126", True),
        ("torch>=2.10.0; sys_platform == 'linux'", True),
        ("torch>=2.4", False),
        ("torch>=2.9.1", False),
        ("torch>2.9", False),
        ("torch", False),
        ("torch<3", False),
    ],
)
def test_the_bound_is_read_from_the_requirement(requirement: str, enough: bool) -> None:
    assert ((lower_bound(requirement) or (0,)) >= FLOOR) is enough


def test_a_package_whose_name_only_starts_with_torch_is_not_torch() -> None:
    assert TORCH.fullmatch("torchvision>=0.1") is None
    assert TORCH.fullmatch("torch-geometric") is None
