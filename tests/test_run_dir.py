"""Tests for the directory a training run keeps to itself.

`models/runs/` was one directory for every run and
`models/<name>-manifest.json` was one file, so each training overwrote the
record of the one before it. That is why `models/runs/` looked empty of
history while two fine-tunes existed.

The manifest's required fields are enforced rather than documented: a manifest
that cannot say which base model, how many examples or which strategy produced
a model is not a record of anything, and the failure should happen when it is
written rather than when someone reads it back a month later.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import run_dir
from run_dir import STAMP_FORMAT, new_run_dir, write_manifest

# tzinfo because ruff DTZ001 refuses a naive datetime, and the generator passes
# an aware one; the plan's snippet omitted it.
WHEN = datetime(2026, 10, 6, 7, 30, 0, tzinfo=UTC)
REQUIRED = {"base_model": "Qwen/Qwen2.5-1.5B-Instruct", "examples": 153, "strategy": "qlora-4bit"}


def test_a_run_directory_is_named_for_its_timestamp(tmp_path: Path) -> None:
    run = new_run_dir(tmp_path, WHEN)

    assert run.name == "20261006T073000"
    assert run.is_dir()


def test_two_runs_in_the_same_second_do_not_collide(tmp_path: Path) -> None:
    first, second = new_run_dir(tmp_path, WHEN), new_run_dir(tmp_path, WHEN)

    assert first != second
    assert second.name.endswith("-2")


def test_a_directory_created_after_the_exists_check_gets_the_next_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stamp_dir = tmp_path / WHEN.strftime(STAMP_FORMAT)
    stamp_dir.mkdir()
    original_exists = Path.exists
    reported_absent = False

    def exists_once(path: Path) -> bool:
        nonlocal reported_absent
        if path == stamp_dir and not reported_absent:
            reported_absent = True
            return False
        return original_exists(path)

    monkeypatch.setattr(Path, "exists", exists_once)

    run = new_run_dir(tmp_path, WHEN)

    assert run == tmp_path / f"{WHEN.strftime(STAMP_FORMAT)}-2"


def test_existing_stamp_and_second_suffix_advance_to_third_suffix(tmp_path: Path) -> None:
    stamp = WHEN.strftime(STAMP_FORMAT)
    (tmp_path / stamp).mkdir()
    (tmp_path / f"{stamp}-2").mkdir()

    run = new_run_dir(tmp_path, WHEN)

    assert run == tmp_path / f"{stamp}-3"


def test_a_file_as_run_root_is_refused_without_retrying_forever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "not-a-directory"
    root.write_text("file", encoding="utf-8")
    original_mkdir = Path.mkdir
    calls = 0

    def counted_mkdir(
        path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False
    ) -> None:
        nonlocal calls
        calls += 1
        if calls > 3:
            raise RuntimeError("directory creation loop exceeded")
        original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "mkdir", counted_mkdir)

    # Windows raises FileExistsError; Linux raises NotADirectoryError for this path.
    with pytest.raises((FileExistsError, NotADirectoryError)):
        new_run_dir(root, WHEN)


def test_a_third_run_in_the_same_second_keeps_counting(tmp_path: Path) -> None:
    for _ in range(2):
        new_run_dir(tmp_path, WHEN)

    assert new_run_dir(tmp_path, WHEN).name.endswith("-3")


def test_stamp_format_names_runs_by_second() -> None:
    assert STAMP_FORMAT == "%Y%m%dT%H%M%S"


def test_a_manifest_names_all_missing_fields_in_required_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_dir, "REQUIRED_FIELDS", ("strategy", "base_model", "examples"))
    run = new_run_dir(tmp_path, WHEN)

    with pytest.raises(KeyError) as caught:
        write_manifest(run, {})

    assert "strategy, base_model, examples" in str(caught.value)


def test_a_manifest_is_ascii_json_with_a_final_newline(tmp_path: Path) -> None:
    run = new_run_dir(tmp_path, WHEN)
    fields = {**REQUIRED, "base_model": "Qwen-é"}

    content = write_manifest(run, fields).read_bytes()
    assert content.isascii()
    decoded = content.decode("utf-8")

    assert decoded.endswith("\n")
    written = json.loads(decoded)
    assert written["run"] == run.name
    assert written["base_model"] == "Qwen-é"


def test_new_run_dir_creates_missing_parent_directories(tmp_path: Path) -> None:
    root = tmp_path / "missing" / "nested" / "runs"

    run = new_run_dir(root, WHEN)

    assert root.is_dir()
    assert run.is_dir()


def test_a_manifest_without_the_required_fields_is_refused(tmp_path: Path) -> None:
    with pytest.raises(KeyError):
        write_manifest(new_run_dir(tmp_path, WHEN), {"examples": 109})


def test_the_manifest_is_written_inside_the_run(tmp_path: Path) -> None:
    run = new_run_dir(tmp_path, WHEN)

    path = write_manifest(run, REQUIRED)

    assert path == run / "manifest.json"
    assert json.loads(path.read_text("utf-8"))["examples"] == 153


def test_the_manifest_keeps_the_fields_it_was_given(tmp_path: Path) -> None:
    run = new_run_dir(tmp_path, WHEN)

    written = json.loads(write_manifest(run, {**REQUIRED, "final_loss": 0.4586}).read_text("utf-8"))

    assert written["base_model"] == "Qwen/Qwen2.5-1.5B-Instruct"
    assert written["strategy"] == "qlora-4bit"
    assert written["final_loss"] == 0.4586


def test_the_manifest_records_which_run_it_belongs_to(tmp_path: Path) -> None:
    """Otherwise a manifest copied to the flat path cannot say where it came from."""
    run = new_run_dir(tmp_path, WHEN)

    written = json.loads(write_manifest(run, REQUIRED).read_text("utf-8"))

    assert written["run"] == "20261006T073000"


def test_manifest_run_name_cannot_be_overridden_by_fields(tmp_path: Path) -> None:
    run = new_run_dir(tmp_path, WHEN)

    manifest = write_manifest(run, {**REQUIRED, "run": "caller-value"})
    written = json.loads(manifest.read_text("utf-8"))

    assert written["run"] == run.name


def test_manifest_cannot_be_overwritten_by_a_second_call(tmp_path: Path) -> None:
    run = new_run_dir(tmp_path, WHEN)
    path = write_manifest(run, REQUIRED)

    with pytest.raises(FileExistsError):
        write_manifest(run, {**REQUIRED, "final_loss": 0.0})

    assert json.loads(path.read_text("utf-8"))["run"] == run.name


def test_unencodable_manifest_fields_leave_no_file_and_allow_a_retry(tmp_path: Path) -> None:
    run = new_run_dir(tmp_path, WHEN)
    path = run / "manifest.json"

    with pytest.raises(TypeError):
        write_manifest(run, {**REQUIRED, "bad": object()})

    assert not path.exists()
    assert json.loads(write_manifest(run, REQUIRED).read_text("utf-8"))["run"] == run.name
