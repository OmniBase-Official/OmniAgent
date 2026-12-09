"""Build bounded, single-file patch proposals for the interactive CLI."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from sandbox import SandboxError, Workspace

MAX_PATCH_DIFF_CHARS = 400_000
_MIN_DIFF_LINES = 3
_HUNK_HEADER = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:[^\n]*)\n$"
)
_NO_NEWLINE = "\\ No newline at end of file\n"


def _split_lf_lines(text: str) -> list[str]:
    """Split only on LF, preserving Unicode line separators as file content."""
    if not text:
        return []
    parts = text.split("\n")
    lines = [f"{part}\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


class PatchProposalError(ValueError):
    """A model-supplied patch cannot be staged safely."""


@dataclass(frozen=True)
class PatchProposal:
    """One reviewed diff and the exact base version it was built against."""

    path: str
    resolved_path: Path
    diff: str
    digest: str
    base_sha256: str
    replacement: bytes


@dataclass
class _HunkBody:
    lines: list[str]
    cursor: int
    source_lines: list[str]
    source_cursor: int
    old_count: int
    new_count: int
    output: list[str]


def _diff_lines(path: str, diff: str) -> list[str]:
    if (
        not diff
        or len(diff) > MAX_PATCH_DIFF_CHARS
        or "\r" in diff
        or not diff.endswith("\n")
    ):
        raise PatchProposalError("diff must be bounded unified text with LF line endings")
    lines = _split_lf_lines(diff)
    if (
        len(lines) < _MIN_DIFF_LINES
        or lines[0] != f"--- a/{path}\n"
        or lines[1] != f"+++ b/{path}\n"
    ):
        raise PatchProposalError("diff must name exactly one existing path")
    return lines


def _base_lines(base: bytes) -> tuple[list[str], bool]:
    try:
        source_text = base.decode("utf-8")
    except UnicodeDecodeError:
        raise PatchProposalError("patch target must be UTF-8 text") from None
    crlf = "\r\n" in source_text
    normalized = source_text.replace("\r\n", "\n")
    without_crlf = source_text.replace("\r\n", "")
    if "\r" in without_crlf or (crlf and "\n" in without_crlf):
        raise PatchProposalError("mixed line endings are not supported")
    return _split_lf_lines(normalized), crlf


def _hunk_range(line: str) -> tuple[int, int, int, int]:
    match = _HUNK_HEADER.fullmatch(line)
    if match is None:
        raise PatchProposalError("diff contains unsupported unified-diff metadata")
    try:
        old_start = int(match.group(1))
        old_count = int(match.group(2) or "1")
        new_start = int(match.group(3))
        new_count = int(match.group(4) or "1")
    except ValueError:
        raise PatchProposalError("diff hunk range is invalid") from None
    return old_start, old_count, new_start, new_count


def _apply_hunk_body(body: _HunkBody) -> None:
    old_seen = 0
    new_seen = 0
    while old_seen < body.old_count or new_seen < body.new_count:
        if body.cursor >= len(body.lines):
            raise PatchProposalError("diff hunk is incomplete")
        operation = body.lines[body.cursor]
        body.cursor += 1
        if not operation or operation[0] not in " +-":
            raise PatchProposalError("diff hunk contains an unsupported line")
        kind = operation[0]
        text = operation[1:]
        if body.cursor < len(body.lines) and body.lines[body.cursor] == _NO_NEWLINE:
            text = text[:-1]
            body.cursor += 1
        if kind in " -":
            if (
                body.source_cursor >= len(body.source_lines)
                or body.source_lines[body.source_cursor] != text
            ):
                raise PatchProposalError("diff does not apply to the current file")
            body.source_cursor += 1
            old_seen += 1
        if kind in " +":
            body.output.append(text)
            new_seen += 1
        if old_seen > body.old_count or new_seen > body.new_count:
            raise PatchProposalError("diff hunk contains more lines than its range")


def _apply_hunk(
    lines: list[str],
    cursor: int,
    source_lines: list[str],
    source_cursor: int,
    output: list[str],
) -> tuple[int, int]:
    old_start, old_count, new_start, new_count = _hunk_range(lines[cursor])
    offset = old_start - 1 if old_count else old_start
    if (
        offset < source_cursor
        or offset > len(source_lines)
        or old_count > len(source_lines) - offset
    ):
        raise PatchProposalError("diff hunks are out of order or outside the base file")
    expected_new_offset = len(output) + offset - source_cursor
    expected_new_start = expected_new_offset + 1 if new_count else expected_new_offset
    if new_start != expected_new_start:
        raise PatchProposalError("diff hunk ranges do not match their position")
    output.extend(source_lines[source_cursor:offset])
    body = _HunkBody(
        lines=lines,
        cursor=cursor + 1,
        source_lines=source_lines,
        source_cursor=offset,
        old_count=old_count,
        new_count=new_count,
        output=output,
    )
    _apply_hunk_body(body)
    return body.cursor, body.source_cursor


def _encode_replacement(output: list[str], crlf: bool, max_bytes: int) -> bytes:
    replacement_text = "".join(output)
    if crlf:
        replacement_text = replacement_text.replace("\n", "\r\n")
    try:
        replacement = replacement_text.encode("utf-8")
    except UnicodeEncodeError:
        raise PatchProposalError("diff result is not valid UTF-8 text") from None
    if len(replacement) > max_bytes or b"\0" in replacement:
        raise PatchProposalError("diff result exceeds the workspace text-file limit")
    return replacement


def _parse_diff(path: str, diff: str, base: bytes, max_bytes: int) -> bytes:
    lines = _diff_lines(path, diff)
    source_lines, crlf = _base_lines(base)
    output: list[str] = []
    cursor = 2
    source_cursor = 0
    hunk_count = 0
    while cursor < len(lines):
        cursor, source_cursor = _apply_hunk(
            lines, cursor, source_lines, source_cursor, output
        )
        hunk_count += 1

    if hunk_count == 0:
        raise PatchProposalError("diff must contain at least one hunk")
    output.extend(source_lines[source_cursor:])
    return _encode_replacement(output, crlf, max_bytes)


def stage_patch(workspace: Workspace, raw_input: str) -> PatchProposal:
    """Validate one JSON unified diff and bind it to the current file hash."""
    if len(raw_input) > MAX_PATCH_DIFF_CHARS * 3:
        raise PatchProposalError("patch proposal exceeds the size limit")
    try:
        payload = json.loads(raw_input)
    except (json.JSONDecodeError, RecursionError):
        raise PatchProposalError(
            "Action Input must be JSON with path and diff strings"
        ) from None
    if (
        type(payload) is not dict
        or set(payload) != {"path", "diff"}
        or type(payload.get("path")) is not str
        or type(payload.get("diff")) is not str
    ):
        raise PatchProposalError("Action Input must be JSON with path and diff strings")
    path = payload["path"]
    diff = payload["diff"]
    if len(diff) > MAX_PATCH_DIFF_CHARS:
        raise PatchProposalError("diff exceeds the size limit")
    try:
        resolved_path, base = workspace.read_patch_target(path)
    except (SandboxError, OSError):
        raise PatchProposalError(
            "patch target was refused by the workspace sandbox"
        ) from None
    replacement = _parse_diff(path, diff, base, workspace.max_file_bytes)
    if replacement == base:
        raise PatchProposalError("patch does not change the target file")
    try:
        digest = hashlib.sha256(diff.encode("utf-8")).hexdigest()
    except UnicodeEncodeError:
        raise PatchProposalError("diff must contain valid UTF-8 text") from None
    return PatchProposal(
        path=path,
        resolved_path=resolved_path,
        diff=diff,
        digest=digest,
        base_sha256=hashlib.sha256(base).hexdigest(),
        replacement=replacement,
    )
