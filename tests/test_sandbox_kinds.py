"""Each ``SandboxError`` raise site: its exact text and the kind it carries (proposal A v2, test 1).

The text is a characterization: it was pinned against the sandbox before ``kind`` existed, and
the model must keep seeing exactly these bytes (AGENTS 3.7). The kind is what a tool call's
ending is read from, so it is decided by which ``raise`` ran, never by the text. Sites whose
refusal a verified fixture cannot produce for a well-formed path carry no kind
(``UNCLASSIFIED``), which the dispatcher treats as a fault.

Line numbers are those of ``sandbox.py`` at ``0a11150`` (equal to ``f158116``), as table 1.2 of
the proposal names them. Every workspace is made under ``tmp_path``.
"""

from __future__ import annotations

import errno
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

import sandbox
from sandbox import SandboxError, SandboxErrorKind, Workspace

Call = Callable[[Path, pytest.MonkeyPatch], object]


def _root(tmp: Path) -> Path:
    root = tmp / "ws"
    if not root.exists():
        root.mkdir()
        (root / "a.txt").write_text("0123456789", encoding="ascii")
        (root / "two.txt").write_text("one\ntwo\n", encoding="ascii")
        (root / "a.bin").write_bytes(b"\0abcdef")
        (root / "sub").mkdir()
        (root / "sealed").mkdir()
        (root / "sealed" / "s.txt").write_text("x", encoding="ascii")
        (root / ".env").write_text("x", encoding="ascii")
        (root / "id_rsa").write_text("x", encoding="ascii")
        (root / "key.pem").write_text("x", encoding="ascii")
    return root


def _ws(tmp: Path, **kwargs: object) -> Workspace:
    return Workspace.at(_root(tmp), **kwargs)


def _hard_link(tmp: Path) -> Path:
    root = _root(tmp)
    link = root / "linked.txt"
    try:
        os.link(root / "a.txt", link)
    except (OSError, NotImplementedError):
        pytest.skip("this filesystem cannot make a hard link")
    return link


class _OsFor:
    """The ``os`` module as the sandbox alone sees it during one test: some calls replaced.

    A fake set on the ``os`` module itself is seen by every caller in the process. pytest 9.2's
    output capture calls ``os.fstat`` on its own temporary file at the end of each test, so a
    process-wide fake failed the test there, outside the sandbox (hosted CI, 2026-12-25).
    """

    def __init__(self, **replaced: object) -> None:
        self._replaced = replaced

    def __getattr__(self, name: str) -> object:
        return self._replaced[name] if name in self._replaced else getattr(os, name)


def _sandbox_os(monkeypatch: pytest.MonkeyPatch, **replaced: object) -> None:
    monkeypatch.setattr(sandbox, "os", _OsFor(**replaced))


def _fake_size(monkeypatch: pytest.MonkeyPatch, size: int) -> None:
    """``os.fstat`` reports ``size`` once: a file that grew between the stat and the read."""
    real = os.fstat
    calls = {"n": 0}

    def fstat(descriptor: int) -> os.stat_result:
        facts = real(descriptor)
        calls["n"] += 1
        if calls["n"] > 1:
            return facts
        values = list(facts[:10])
        values[6] = size
        return os.stat_result(values)

    _sandbox_os(monkeypatch, fstat=fstat)


def _refuse(error: type[BaseException]) -> Callable[..., object]:
    def fail(*_: object, **__: object) -> object:
        raise error("refused by the test")

    return fail


@dataclass(frozen=True)
class Site:
    line: int
    name: str
    kind: str
    call: Call
    text: Callable[[Path], str]


def _call_116(tmp: Path, mp: pytest.MonkeyPatch) -> object:
    ws = _ws(tmp)
    _sandbox_os(mp, open=_refuse(PermissionError))
    return ws.read_text("a.txt")


def _call_122(tmp: Path, mp: pytest.MonkeyPatch) -> object:
    ws = _ws(tmp)
    _sandbox_os(mp, fstat=_refuse(OSError))
    return ws.read_text("a.txt")


def _call_124(tmp: Path, _: pytest.MonkeyPatch) -> object:
    with sandbox.open_regular_file(_hard_link(tmp)):
        return None


def _call_name_too_long(tmp: Path, mp: pytest.MonkeyPatch) -> object:
    """POSIX reports a name longer than the filesystem allows as ENAMETOOLONG, which pathlib
    raises from ``is_file`` (Windows' invalid-name error it reads as absent instead)."""
    real = Path.is_file

    def is_file(path: Path) -> bool:
        if len(path.name) > 255:
            raise OSError(errno.ENAMETOOLONG, "File name too long")
        return real(path)

    ws = _ws(tmp)
    mp.setattr(Path, "is_file", is_file)
    return ws.resolve("x" * 300)


def _call_158(tmp: Path, _: pytest.MonkeyPatch) -> object:
    return Workspace.at(_root(tmp) / "a.txt")


def _call_189(tmp: Path, _: pytest.MonkeyPatch) -> object:
    root = _root(tmp)
    return Workspace.at(root, denied_paths=frozenset({root / "sealed"})).resolve("sealed/s.txt")


def _call_197(tmp: Path, _: pytest.MonkeyPatch) -> object:
    _hard_link(tmp)
    return _ws(tmp).resolve("linked.txt")


def _call_281(tmp: Path, mp: pytest.MonkeyPatch) -> object:
    ws = _ws(tmp, max_file_bytes=5)
    _fake_size(mp, 1)
    return ws.read_text("a.txt")


def _call_321(tmp: Path, mp: pytest.MonkeyPatch) -> object:
    ws = _ws(tmp, max_file_bytes=5)
    _fake_size(mp, 1)
    return ws.read_text_range("a.txt", 1, 2)


def _call_367(tmp: Path, mp: pytest.MonkeyPatch) -> object:
    mp.setattr(sandbox, "MAX_DESCRIBE_BYTES", 5)
    return _ws(tmp).describe("a.txt")


def _call_382(tmp: Path, mp: pytest.MonkeyPatch) -> object:
    mp.setattr(sandbox, "MAX_DESCRIBE_BYTES", 5)
    ws = _ws(tmp)
    _fake_size(mp, 1)
    return ws.describe("a.txt")


def _call_387(tmp: Path, mp: pytest.MonkeyPatch) -> object:
    mp.setattr(sandbox, "MAX_DESCRIBE_LINE_BYTES", 3)
    return _ws(tmp).describe("two.txt")


def _call_415(tmp: Path, mp: pytest.MonkeyPatch) -> object:
    mp.setattr(sandbox, "MAX_LIST_DIR_ENTRIES", 1)
    return _ws(tmp).list_dir(".")


def _call_438(tmp: Path, mp: pytest.MonkeyPatch) -> object:
    mp.setattr(sandbox, "MAX_LIST_DIR_OUTPUT_BYTES", 5)
    return _ws(tmp).list_dir(".")


def _plain(call: Callable[[Workspace], object], **kwargs: object) -> Call:
    return lambda tmp, _: call(_ws(tmp, **kwargs))


PATH = "refused_path"
MISSING = "refused_missing"
DIRECTORY = "refused_directory"
RANGE = "refused_range"
UNCLASSIFIED = "unclassified"
NOT_READABLE = "that file is not readable by the agent"

SITES = (
    Site(116, "open refused", UNCLASSIFIED, _call_116, lambda _: NOT_READABLE),
    Site(122, "fstat refused", UNCLASSIFIED, _call_122, lambda _: NOT_READABLE),
    Site(124, "second link at open", UNCLASSIFIED, _call_124, lambda _: NOT_READABLE),
    Site(
        158,
        "workspace root",
        UNCLASSIFIED,
        _call_158,
        lambda tmp: f"workspace root is not a directory: {(_root(tmp) / 'a.txt').resolve()}",
    ),
    Site(170, "no path", PATH, _plain(lambda ws: ws.resolve("  ")), lambda _: "no path given"),
    Site(
        172,
        "null byte",
        PATH,
        _plain(lambda ws: ws.resolve("a\0.txt")),
        lambda _: "path contains a null byte",
    ),
    Site(
        174,
        "UNC",
        PATH,
        _plain(lambda ws: ws.resolve("\\\\server\\share\\a.txt")),
        lambda _: "UNC and network paths are not allowed",
    ),
    Site(
        184,
        "outside",
        PATH,
        _plain(lambda ws: ws.resolve("../outside.txt")),
        lambda tmp: (
            f"path is outside the workspace ({_root(tmp).resolve()}); "
            "only files under it can be read"
        ),
    ),
    Site(189, "denied", PATH, _call_189, lambda _: NOT_READABLE),
    Site(
        191,
        "hidden",
        PATH,
        _plain(lambda ws: ws.resolve(".env")),
        lambda _: "hidden files and directories (anything starting with '.') are not readable",
    ),
    Site(
        195,
        "credential name",
        PATH,
        _plain(lambda ws: ws.resolve("id_rsa")),
        lambda _: "that file looks like a credential and is not readable",
    ),
    Site(
        195,
        "credential suffix",
        PATH,
        _plain(lambda ws: ws.resolve("key.pem")),
        lambda _: "that file looks like a credential and is not readable",
    ),
    Site(
        196,
        "name too long",
        MISSING,
        _call_name_too_long,
        lambda _: "no such file: " + "x" * 300,
    ),
    Site(
        197,
        "hard link",
        UNCLASSIFIED,
        _call_197,
        lambda _: "hard-linked files are not readable by the agent",
    ),
    Site(
        269,
        "read: directory",
        DIRECTORY,
        _plain(lambda ws: ws.read_text("sub")),
        lambda _: "sub is a directory; use list_directory",
    ),
    Site(
        271,
        "read: missing",
        MISSING,
        _plain(lambda ws: ws.read_text("absent.txt")),
        lambda _: "no such file: absent.txt",
    ),
    Site(
        275,
        "read: over the byte limit",
        UNCLASSIFIED,
        _plain(lambda ws: ws.read_text("a.txt"), max_file_bytes=5),
        lambda _: "a.txt is 10 bytes, over the 5-byte limit",
    ),
    Site(
        281,
        "read: grew past the byte limit",
        UNCLASSIFIED,
        _call_281,
        lambda _: "a.txt is 6 bytes, over the 5-byte limit",
    ),
    Site(
        286,
        "read: binary",
        UNCLASSIFIED,
        _plain(lambda ws: ws.read_text("a.bin")),
        lambda _: "a.bin looks like a binary file",
    ),
    Site(
        301,
        "range: not integers",
        RANGE,
        _plain(lambda ws: ws.read_text_range("a.txt", "1", 2)),  # type: ignore[arg-type]
        lambda _: "line numbers must be integers",
    ),
    Site(
        303,
        "range: start or order",
        RANGE,
        _plain(lambda ws: ws.read_text_range("a.txt", 0, 1)),
        lambda _: "line range must start at 1 or later and end after its start",
    ),
    Site(
        305,
        "range: too many lines",
        RANGE,
        _plain(lambda ws: ws.read_text_range("a.txt", 1, 101)),
        lambda _: "line range is too large (max 100 lines)",
    ),
    Site(
        309,
        "range: directory",
        DIRECTORY,
        _plain(lambda ws: ws.read_text_range("sub", 1, 2)),
        lambda _: "sub is a directory; use list_directory",
    ),
    Site(
        311,
        "range: missing",
        MISSING,
        _plain(lambda ws: ws.read_text_range("absent.txt", 1, 2)),
        lambda _: "no such file: absent.txt",
    ),
    Site(
        315,
        "range: over the byte limit",
        UNCLASSIFIED,
        _plain(lambda ws: ws.read_text_range("a.txt", 1, 2), max_file_bytes=5),
        lambda _: "a.txt is 10 bytes, over the 5-byte limit",
    ),
    Site(
        321,
        "range: grew past the byte limit",
        UNCLASSIFIED,
        _call_321,
        lambda _: "a.txt is 6 bytes, over the 5-byte limit",
    ),
    Site(
        326,
        "range: binary",
        UNCLASSIFIED,
        _plain(lambda ws: ws.read_text_range("a.bin", 1, 2)),
        lambda _: "a.bin looks like a binary file",
    ),
    Site(
        331,
        "range: beyond the end",
        RANGE,
        _plain(lambda ws: ws.read_text_range("two.txt", 5, 6)),
        lambda _: "line 5 is beyond the end of two.txt (2 lines)",
    ),
    Site(
        345,
        "range: over the character limit",
        RANGE,
        _plain(lambda ws: ws.read_text_range("two.txt", 1, 2), max_read_chars=10),
        lambda _: (
            "requested lines from two.txt exceed the 10-character limit; "
            "request a narrower range"
        ),
    ),
    Site(
        361,
        "describe: directory",
        DIRECTORY,
        _plain(lambda ws: ws.describe("sub")),
        lambda _: "sub is a directory; use list_directory",
    ),
    Site(
        363,
        "describe: missing",
        MISSING,
        _plain(lambda ws: ws.describe("absent.txt")),
        lambda _: "no such file: absent.txt",
    ),
    Site(
        367,
        "describe: over the byte limit",
        UNCLASSIFIED,
        _call_367,
        lambda _: "a.txt is 10 bytes, over the 5-byte describe limit",
    ),
    Site(
        382,
        "describe: over the work limit",
        UNCLASSIFIED,
        _call_382,
        lambda _: "a.txt exceeded the 5-byte describe work limit",
    ),
    Site(
        387,
        "describe: a line over the limit",
        UNCLASSIFIED,
        _call_387,
        lambda _: "two.txt has a line over the 3-byte describe line limit",
    ),
    Site(
        408,
        "list: not a directory",
        DIRECTORY,
        _plain(lambda ws: ws.list_dir("a.txt")),
        lambda _: "not a directory: a.txt",
    ),
    Site(
        415,
        "list: too many entries",
        UNCLASSIFIED,
        _call_415,
        lambda _: (". exceeds the 1-entry directory listing limit; no partial listing is returned"),
    ),
    Site(
        438,
        "list: output over the limit",
        UNCLASSIFIED,
        _call_438,
        lambda _: (
            ". exceeds the 5-byte directory listing output limit; no partial listing is returned"
        ),
    ),
)


def _raised(site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SandboxError:
    with pytest.raises(SandboxError) as caught:
        site.call(tmp_path, monkeypatch)
    return caught.value


@pytest.mark.parametrize("site", SITES, ids=lambda site: f"{site.line}-{site.name}")
def test_every_raise_site_keeps_its_exact_text(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = _raised(site, tmp_path, monkeypatch)
    assert str(error) == site.text(tmp_path)
    assert error.args == (site.text(tmp_path),)


@pytest.mark.parametrize("site", SITES, ids=lambda site: f"{site.line}-{site.name}")
def test_every_raise_site_carries_its_kind(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = _raised(site, tmp_path, monkeypatch)
    assert type(error.kind) is SandboxErrorKind
    assert error.kind == site.kind


def test_the_kinds_are_a_closed_set_that_defaults_to_unclassified() -> None:
    assert {kind.value for kind in SandboxErrorKind} == {
        "refused_path",
        "refused_missing",
        "refused_directory",
        "refused_range",
        "unclassified",
    }
    assert SandboxError("x").kind is SandboxErrorKind.UNCLASSIFIED


@pytest.mark.parametrize("wrong", ["refused_path", "refused_missing", None, 1, object()])
def test_a_kind_that_is_not_a_member_fails_closed(wrong: object) -> None:
    error = SandboxError("x", kind=wrong)  # type: ignore[arg-type]
    assert error.kind is SandboxErrorKind.UNCLASSIFIED


def test_the_kind_is_keyword_only_and_leaves_the_text_and_args_alone() -> None:
    error = SandboxError("no such file: a.txt", kind=SandboxErrorKind.REFUSED_MISSING)
    assert str(error) == "no such file: a.txt"
    assert error.args == ("no such file: a.txt",)
    positional = SandboxError("x", SandboxErrorKind.REFUSED_PATH)
    assert positional.kind is SandboxErrorKind.UNCLASSIFIED
    assert positional.args == ("x", SandboxErrorKind.REFUSED_PATH)


def test_an_os_error_other_than_a_too_long_name_still_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only ENAMETOOLONG is turned into a refusal (SAE 02, finding 1 on the CI fix).

    Any other OS error from the existence probe, here a permission error a staging defect
    could cause, must leave ``resolve`` as it is, so a real fault never passes as a refusal.
    The fake raises only for the one path under test; every other ``is_file`` call is real.
    """
    ws = _ws(tmp_path)
    target = (_root(tmp_path) / "a.txt").resolve()
    real = Path.is_file

    def is_file(path: Path) -> bool:
        if path == target:
            raise OSError(errno.EACCES, "Permission denied")
        return real(path)

    monkeypatch.setattr(Path, "is_file", is_file)
    # OSError(EACCES, ...) is a PermissionError: the very error, not a SandboxError (ValueError).
    with pytest.raises(PermissionError) as caught:
        ws.resolve("a.txt")
    assert caught.value.errno == errno.EACCES
    assert not isinstance(caught.value, SandboxError)


@pytest.mark.parametrize("call", [_call_116, _call_122], ids=["open", "fstat"])
def test_a_faked_os_call_reaches_the_sandbox_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: Call
) -> None:
    """The way pytest 9.2's capture does, a caller outside the sandbox uses the real ``os``."""
    with pytest.raises(SandboxError):
        call(tmp_path, monkeypatch)
    with tempfile.TemporaryFile(dir=tmp_path) as handle:
        assert os.fstat(handle.fileno()).st_size == 0
        descriptor = os.open(tmp_path / "ws" / "a.txt", os.O_RDONLY)
        os.close(descriptor)
