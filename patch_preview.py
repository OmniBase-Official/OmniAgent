"""Build bounded, non-writing previews for one replacement in a workspace file."""

from __future__ import annotations

import difflib
import hashlib
import unicodedata
from pathlib import Path, PureWindowsPath

from sandbox import SandboxError, Workspace, open_regular_file

MAX_PATCH_REPLACEMENT_CHARS = 8_192
MAX_PATCH_PREVIEW_CHARS = 40_000
MAX_PATCH_PATH_CHARS = 1_000


class PatchPreviewError(ValueError):
    """A patch proposal is ambiguous, unsupported, or too large to preview."""


def _path_has_link(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or (is_junction is not None and is_junction())


def _is_display_control(char: str) -> bool:
    category = unicodedata.category(char)
    return category.startswith("C") or category in {"Zl", "Zp"}


def _resolve_preview_path(workspace: Workspace, candidate: str) -> Path:
    if (
        not candidate
        or len(candidate) > MAX_PATCH_PATH_CHARS
        or "\0" in candidate
    ):
        raise SandboxError("patch preview path is empty or too long")
    windows_path = PureWindowsPath(candidate)
    path = Path(candidate)
    if path.is_absolute() or windows_path.is_absolute() or windows_path.drive:
        raise SandboxError("patch preview requires a workspace-relative path")
    if ":" in candidate:
        raise SandboxError("patch preview path contains unsupported characters")
    if any(part == ".." for part in (*path.parts, *windows_path.parts)):
        raise SandboxError("patch preview does not allow parent-directory paths")

    current = workspace.root
    for part in path.parts:
        if part in {"", "."}:
            continue
        current /= part
        if _path_has_link(current):
            raise SandboxError("patch preview does not allow symbolic links or junctions")

    resolved = workspace.resolve(candidate)
    relative = resolved.relative_to(workspace.root).as_posix()
    if any(_is_display_control(char) for char in relative):
        raise SandboxError("patch preview cannot display this file name")
    return resolved


def _read_base(workspace: Workspace, candidate: str) -> tuple[Path, bytes, str]:
    path = _resolve_preview_path(workspace, candidate)
    if path.is_dir():
        raise SandboxError(f"{workspace.display(path)} is a directory; use list_directory")
    if not path.is_file():
        raise SandboxError(f"no such file: {workspace.display(path)}")

    max_file_bytes = workspace.max_file_bytes
    with open_regular_file(path) as (handle, size):
        if size > max_file_bytes:
            raise SandboxError(
                f"{workspace.display(path)} is {size} bytes, over the {max_file_bytes}-byte limit"
            )
        content = handle.read(max_file_bytes + 1)
        if len(content) > max_file_bytes:
            raise SandboxError(
                f"{workspace.display(path)} is more than {max_file_bytes} bytes, "
                f"over the {max_file_bytes}-byte limit"
            )
    if b"\0" in content:
        raise PatchPreviewError("patch target looks like a binary file")
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        raise PatchPreviewError("patch target is not valid UTF-8") from None
    return path, content, content.decode("utf-8")


def _visible_diff_text(text: str) -> str:
    rendered: list[str] = []
    for char in text:
        if char == "\n":
            rendered.append(char)
        elif _is_display_control(char):
            rendered.append(f"\\u{ord(char):04x}")
        else:
            rendered.append(char)
    return "".join(rendered)


def preview_patch(
    workspace: Workspace,
    path: str,
    old_text: str,
    new_text: str,
) -> str:
    """Return a single-file diff after one exact, unique in-memory replacement."""
    if not old_text or old_text == new_text:
        raise PatchPreviewError("patch must replace non-empty text with different text")
    if len(old_text) > MAX_PATCH_REPLACEMENT_CHARS:
        raise PatchPreviewError(
            f"old text exceeds the {MAX_PATCH_REPLACEMENT_CHARS}-character limit"
        )
    if len(new_text) > MAX_PATCH_REPLACEMENT_CHARS:
        raise PatchPreviewError(
            f"new text exceeds the {MAX_PATCH_REPLACEMENT_CHARS}-character limit"
        )

    target, base_bytes, base_text = _read_base(workspace, path)
    start = base_text.find(old_text)
    if start < 0 or base_text.find(old_text, start + 1) >= 0:
        raise PatchPreviewError("old text must appear exactly once in the current file")
    replacement_text = base_text[:start] + new_text + base_text[start + len(old_text) :]
    relative = target.relative_to(workspace.root).as_posix()
    diff_lines = difflib.unified_diff(
        base_text.splitlines(keepends=True),
        replacement_text.splitlines(keepends=True),
        fromfile=f"a/{relative}",
        tofile=f"b/{relative}",
        lineterm="\n",
    )
    rendered_diff: list[str] = []
    for line in diff_lines:
        rendered_diff.append(line)
        if line and not line.endswith("\n"):
            rendered_diff.append("\\ No newline at end of file\n")
    diff = "".join(rendered_diff)
    if not diff:
        raise PatchPreviewError("replacement did not produce a preview")
    base_digest = hashlib.sha256(base_bytes).hexdigest()
    preview = (
        "Preview only. No files have been changed. Control characters are escaped.\n"
        f"Base SHA-256: {base_digest}\n"
        + _visible_diff_text(diff)
    )
    if len(preview) > MAX_PATCH_PREVIEW_CHARS:
        raise PatchPreviewError(
            f"patch preview exceeds the {MAX_PATCH_PREVIEW_CHARS}-character limit"
        )
    return preview
