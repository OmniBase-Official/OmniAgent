"""Fail a code review that cites lines, code, names or results the reviewed git range does not hold.

    python scripts/check_review_evidence.py REVIEW.md --range BASE..HEAD [--root PATH]
    python scripts/check_review_evidence.py REVIEW.md --commit SHA [--root PATH]

The rules E1 to E10 are in docs/architecture/review-evidence-rules.md. Everything is read from git
objects at BASE and HEAD (``git cat-file``, ``git grep`` on a commit, ``git rev-list``), never from
the work tree. Git runs without any ``GIT_*`` variable (a git hook exports ``GIT_DIR``). No
network, no model, nothing from the review is executed or evaluated.

Exit 0: every rule holds. Exit 1: one line per failed claim (cut at MAX_LINES), each bounded to
MAX_SHOWN characters, ASCII only, with control and format characters shown as ``?``.
Exit 2: a usage, input or git error, never a silent pass. The review text is untrusted: it is
capped at MAX_REVIEW_BYTES, must be UTF-8, and no file content is ever printed.
"""

from __future__ import annotations

import argparse
import itertools
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

GIT = shutil.which("git")
MAX_REVIEW_BYTES = 256 * 1024
MAX_BLOB_BYTES = 4 * 1024 * 1024
MAX_PREFETCH_BYTES = 64 * 1024 * 1024
MAX_CORPUS_FILES = 200
MAX_NAMES = 500
MAX_PATH = 4096
MAX_LINES = 50
MAX_SHOWN = 200
MAX_REV = 256
MAX_SHORT_SHA = 12  # git prints 7 to 12 characters; such a word is read as a SHA anywhere

SEVERITY = ("BLOCKER", "MAJOR", "MINOR", "QUESTION")
# A line-start tag that is one of these fails E2; any other bracketed word is not a tag at all.
OTHER_SEVERITIES = frozenset(
    {"CRIT", "CRITICAL", "HIGH", "MEDIUM", "MED", "LOW", "NIT", "NITPICK", "BLOCKING", "SEVERE",
     "IMPORTANT", "TRIVIAL", "WARNING", "WARN", "ERROR", "INFO"}
)
LABELS = ("MEASURED", "RECORDED", "REPORTED", "UNVERIFIED")
OTHER_LABELS = re.compile(r"\b(?:VERIFIED|CONFIRMED|PROVEN|TESTED|VALIDATED|CHECKED)\b")
LABEL = re.compile(r"\b(" + "|".join(LABELS) + r")\b")
# Fenced blocks with these info words are output or proposed code, never quotes of the diff.
NOT_QUOTES = frozenset(
    {
        "suggestion",
        "console",
        "output",
        "text",
        "log",
        "shell",
        "sh",
        "bash",
        "powershell",
        "pwsh",
        "ps1",
        "cmd",
    }
)
# Fences that hold commands and what they printed: each needs a label before it (E7).
# A comment line of a suggestion fence: read like prose, where a code line is read for records only.
COMMENT_LINE = re.compile(r"^\s*(?:#|//)")
OUTPUT_FENCES = NOT_QUOTES - {"suggestion"}
KNOWN_EXTENSIONS = frozenset(
    {
        "py",
        "pyi",
        "md",
        "toml",
        "yml",
        "yaml",
        "json",
        "jsonl",
        "txt",
        "cfg",
        "ini",
        "sh",
        "ps1",
        "bat",
        "cmd",
        "ipynb",
        "lock",
        "csv",
        "html",
        "css",
        "js",
        "ts",
        "rst",
        "in",
    }
)

FENCE = re.compile(r"^(?P<indent>[ \t]*)(?P<mark>`{3,}|~{3,})[ \t]*(?P<info>[^\s`]*)")
# Block-quote marks before a fence: the fence is read with them stripped, and so are its lines.
QUOTE_MARKS = re.compile(r"^(?:[ \t]*>)+")
QUOTE_MARK = re.compile(r"[ \t]*>")
# A tag candidate may use mixed-case ASCII letters and follow quote marks, a heading mark, a list
# marker and bold. Link-reference definitions are excluded in severity_tag.
TAG = re.compile(
    r"^[ \t]*(?:>[ \t]*)*(?:#{1,6}[ \t]+)?(?:(?:[-*+]|[0-9]{1,3}[.)])[ \t]+)?(?:\*\*)?"
    r"\[(?P<tag>[A-Za-z][A-Za-z_-]{1,15})\]"
)
LINK_REFERENCE_DEFINITION = re.compile(
    r":[ \t]+(?:<[^<>\s]+>|[^\s]+)"
    r"(?:[ \t]+(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|\([^()\r\n]*\)))?[ \t]*$"
)
HEADING = re.compile(r"^[ \t]{0,3}#{1,6}(?:[ \t]|$)")
QA_START = re.compile(r"^[ \t>*_-]*QA:")
QA_LINE = re.compile(
    r"^[ \t>*_-]*QA:\s*(?P<n>[0-9]+)\s+findings?\s*"
    r"\((?P<c>[0-9]+)/(?P<h>[0-9]+)/(?P<m>[0-9]+)/(?P<l>[0-9]+)\)"
    r"\s*-\s*(?P<r>[0-9]+)\s+reproduced\b"
)
SPAN = re.compile(r"`([^`\n]+)`")
CITATION = re.compile(
    r"^(?P<path>.+?):(?P<start>[0-9]{1,9})(?:-(?P<end>[0-9]{1,9}))?(?::[0-9]{1,9})?$"
)
BARE_SPLIT = re.compile(r"[\s()\[\]<>,;\"'|]+")
SHA = re.compile(r"(?<![0-9A-Za-z_])[0-9a-f]{7,40}(?![0-9A-Za-z_])")
# A prose hex word is a SHA only in a SHA context (docs/architecture/review-evidence-rules.md, E6).
HEX_WORD = re.compile(r"(?<![0-9A-Za-z_-])[0-9a-f]{7,40}(?![0-9A-Za-z_-])")
SHA_WORDS = frozenset(
    {"commit", "commits", "sha", "shas", "head", "base", "tip", "parent", "at", "onto", "review",
     "reviewed"}
)
NOT_SHA_WORDS = frozenset(
    {"sha256", "sha-256", "sha512", "sha-512", "hash", "hashes", "digest", "uuid", "session", "id"}
)
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*(?:\(\))?$")
WORD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# E7 fails closed: these words claim a run in any tense, mood or wording; there are no proposal
# words. A proposal carries a label (UNVERIFIED) or is reworded.
RESULT_WORDS = (
    r"(?:pass(?:es|ed|ing)?|fail(?:s|ed|ing|ures?)?|errors?|green|red|clean|succeed(?:s|ed|ing)?)"
)
RUN_RESULT = re.compile(r"\b" + RESULT_WORDS + r"\b", re.IGNORECASE)
RUN_VERB = re.compile(r"\b(?:ran|re-?ran|executed)\b", re.IGNORECASE)
RUN_COUNT = re.compile(r"\b[0-9]+\s+" + RESULT_WORDS + r"\b", re.IGNORECASE)
TEST_NOUN = re.compile(
    r"\b(?:tests?|gates?|suites?|checks?|ruff|mypy|pytest|builds?|ci|runs?|re-?runs?|lint"
    r"|linters?|hooks?|pre-commit|pipelines?|workflows?|jobs?|type[ -]checkers?)\b",
    re.IGNORECASE,
)
EXIT_STATUS = re.compile(
    r"\b(?:exit(?:ed|s)?|return(?:ed|s)?)\s+(?:with\s+)?(?:code|status)\s*[=:]?\s*-?[0-9]+\b"
    r"|\bexit\s*[=:]\s*-?[0-9]+\b"
    r"|\bexited\s+(?:with\s+)?-?[0-9]+\b"
    r"|\breturncode\s*[=:]?\s*-?[0-9]+\b"
    r"|\brc\s*[=:]\s*-?[0-9]+\b",
    re.IGNORECASE,
)
SHORT_EXIT = re.compile(
    r"\b(?:exits?|returned|returns)(?:\s+(?:exit|with))?\s+-?[0-9]+\b", re.IGNORECASE
)
# Read with a test noun only: the other tenses of run ("ran" alone is a claim).
RUN_TENSE = re.compile(
    r"\b(?:re-?run(?:s|ning)?|running)\b"
    r"|(?:\b(?:have|has|had|was|were|been|being)|['\u2019]ve)\s+run\b",
    re.IGNORECASE,
)
# Invisible characters that are not category Cf: the rest of Unicode's Default_Ignorable_Code_Point.
IGNORABLE = re.compile(
    r"[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2065\u3164\ufe00-\ufe0f\uffa0\ufff0-\ufff8"
    r"\U000e0000-\U000e0fff]"
)
# E7 matches text folded by fold(): these Cyrillic, Greek, Armenian and Latin letters look like the
# Latin letter they map to, so a run word or a test noun written with them is still read.
LOOK_ALIKE_LETTERS = str.maketrans(
    {
        # Cyrillic capitals
        "\u0410": "A", "\u0412": "B", "\u0415": "E", "\u0405": "S", "\u0406": "I",
        "\u0408": "J", "\u041a": "K", "\u041c": "M", "\u041d": "H", "\u041e": "O",
        "\u0420": "P", "\u0421": "C", "\u0422": "T", "\u0425": "X", "\u0423": "Y",
        "\u04ae": "Y", "\u051a": "Q", "\u051c": "W", "\u04c0": "I",
        # Cyrillic small letters
        "\u0430": "a", "\u0435": "e", "\u0455": "s", "\u0456": "i", "\u0458": "j",
        "\u043e": "o", "\u0440": "p", "\u0441": "c", "\u0443": "y", "\u0445": "x",
        "\u04af": "y", "\u04bb": "h", "\u0501": "d", "\u051b": "q", "\u051d": "w",
        "\u0475": "v", "\u04cf": "l",
        # Greek capitals
        "\u0391": "A", "\u0392": "B", "\u0395": "E", "\u0396": "Z", "\u0397": "H",
        "\u0399": "I", "\u039a": "K", "\u039c": "M", "\u039d": "N", "\u039f": "O",
        "\u03a1": "P", "\u03a4": "T", "\u03a5": "Y", "\u03a7": "X", "\u03f9": "C",
        # Greek small letters
        "\u03b1": "a", "\u03b9": "i", "\u03ba": "k", "\u03bd": "v", "\u03bf": "o",
        "\u03c1": "p", "\u03c5": "u", "\u03f2": "c", "\u03f3": "j",
        # Armenian small letters
        "\u057d": "u", "\u0585": "o", "\u0570": "h",
        # Latin letters that are not ASCII
        "\u0261": "g", "\u0251": "a",
    }
)
# E7 reads each sentence of a claim unit on its own: one label covers one sentence.
# A stop, then any closing marks, then a space or the end.
SENTENCE_END = re.compile(
    r"[.!?\u2026\u3002\uff0e\uff01\uff1f][)\]\"'\u2019\u201d*_]*(?=\s|$)"
)
ABBREVIATIONS = frozenset({"e.g.", "i.e.", "etc.", "vs.", "cf.", "no."})
OPENING_MARKS = "([\"'\u2018\u201c*_"
LIST_ITEM = re.compile(r"^[ \t]*(?:>[ \t]*)*(?:[-*+]|[0-9]{1,3}[.)])[ \t]+")
# Quote marks, then an optional list marker and bold: what may come before a label or a Fix:.
LINE_LEAD = r"^[ \t]*(?:>[ \t]*)*(?:(?:[-*+]|[0-9]{1,3}[.)])[ \t]+)?(?:\*\*)?"
LABEL_START = re.compile(LINE_LEAD + r"(?:" + "|".join(LABELS) + r")\b")
FIX_START = re.compile(LINE_LEAD + r"(?:suggested\s+)?fix(?:\*\*)?:", re.IGNORECASE)
ARROW = re.compile(r"(?:->|\u2192)\s*\S")
ELISION = frozenset({"...", "\u2026"})


class CheckError(Exception):
    """A fixed-text failure: no review text, path or git output travels in it."""


@dataclass(frozen=True, order=True)
class Failure:
    line: int
    rule: str
    message: str
    snippet: str = ""


def show(text: str, limit: int = MAX_SHOWN) -> str:
    """ASCII only, control and format characters as ``?``, cut at ``limit``: safe to print."""

    def char(item: str) -> str:
        if not item.isprintable():
            return "?"
        return item if item.isascii() else item.encode("ascii", "backslashreplace").decode()

    text = "".join(map(char, text))
    return text if len(text) <= limit else text[:limit] + "..."


def path_refusal(path: str) -> str | None:
    """Why ``path`` is not a plain repository-relative POSIX path, or None when it is one."""
    if not path:
        return "empty"
    if not path.isprintable():
        return "unprintable"
    if len(path) > MAX_PATH:
        return "too long"
    if "\\" in path:
        return "backslash"
    if path.startswith("/"):
        return "absolute"
    if re.match(r"^[A-Za-z]:", path):
        return "drive letter"
    if ":" in path:
        return "colon"
    parts = path.removeprefix("./").split("/")
    if parts and parts[-1] == "":
        parts.pop()
    if not parts or any(part in {"", ".", ".."} for part in parts):
        return "dot or empty segment"
    return None


def plain(path: str) -> str:
    """A path that passed path_refusal, without a leading ``./`` or a trailing ``/``."""
    return path.removeprefix("./").rstrip("/")


# --------------------------------------------------------------------------- git


class Git:
    def __init__(self, root: Path) -> None:
        if GIT is None:
            raise CheckError("git was not found on PATH")
        self.git = GIT
        self.root = root
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}

    def run(self, *args: str, stdin: bytes = b"", ok: tuple[int, ...] = (0,)) -> bytes:
        try:
            done = subprocess.run(  # noqa: S603 - controlled argv; shell=False
                [self.git, "-C", str(self.root), *args],
                input=stdin,
                capture_output=True,
                env=self.env,
                check=False,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise CheckError("git could not be run") from error
        if done.returncode not in ok:
            raise CheckError(f"git {args[0]} failed")
        return done.stdout

    def commit(self, rev: str) -> str:
        if not rev or rev.startswith("-") or len(rev) > MAX_REV or not rev.isprintable():
            raise CheckError("a revision is malformed")
        if any(char.isspace() for char in rev):
            raise CheckError("a revision is malformed")
        try:
            out = self.run("rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
        except CheckError:
            raise CheckError("a revision does not name a commit") from None
        return out.decode().strip()

    def parent_or_empty_tree(self, sha: str) -> tuple[str, bool]:
        out = self.run("rev-parse", "--verify", "--quiet", f"{sha}^1^{{commit}}", ok=(0, 1))
        if out.strip():
            return out.decode().strip(), True
        empty = self.run("hash-object", "-t", "tree", "--stdin")
        return empty.decode().strip(), False

    def batch_check(self, specs: Iterable[str]) -> dict[str, tuple[str, str, int] | str]:
        """spec -> (sha, type, size), or "missing" / "ambiguous". Specs hold no whitespace."""
        wanted = sorted(set(specs))
        if not wanted:
            return {}
        listing = "".join(spec + "\n" for spec in wanted).encode("utf-8", "surrogateescape")
        lines = self.run("cat-file", "--batch-check", stdin=listing).decode("utf-8", "replace")
        answers: dict[str, tuple[str, str, int] | str] = {}
        for spec, line in zip(wanted, lines.splitlines(), strict=False):
            fields = line.split(" ")
            if len(fields) != len(("sha", "type", "size")) or not fields[2].isdigit():
                answers[spec] = "ambiguous" if line.endswith(" ambiguous") else "missing"
            else:
                answers[spec] = (fields[0], fields[1], int(fields[2]))
        return answers

    def blob(self, sha: str) -> bytes:
        return self.run("cat-file", "blob", sha)

    def blobs(self, shas: list[str]) -> dict[str, bytes]:
        """Every blob in ``shas`` from one ``git cat-file --batch``."""
        if not shas:
            return {}
        out = self.run("cat-file", "--batch", stdin="".join(sha + "\n" for sha in shas).encode())
        found: dict[str, bytes] = {}
        position = 0
        try:
            for _ in shas:
                end = out.index(b"\n", position)
                header = out[position:end].decode("ascii").split(" ")
                position = end + 1
                if len(header) != len(("sha", "type", "size")) or not header[2].isdigit():
                    continue  # "<sha> missing": nothing follows the header
                size = int(header[2])
                found[header[0]] = out[position : position + size]
                position += size + 1
        except (ValueError, UnicodeDecodeError):
            raise CheckError("git cat-file --batch gave malformed output") from None
        return found

    def changed(self, base: str, head: str) -> list[str]:
        out = self.run("diff", "--name-only", "-z", "--no-renames", base, head)
        try:
            return sorted({name.decode("utf-8") for name in out.split(b"\0") if name})
        except UnicodeDecodeError:
            # A name the review could not spell; never a traceback, never a guess at its bytes.
            raise CheckError("a changed file name is not UTF-8") from None

    def history(self, revs: list[str]) -> set[str]:
        return set(self.run("rev-list", *revs, "--").decode().split())

    def words(self, rev: str, names: set[str]) -> set[str]:
        if not names:
            return set()
        patterns = "".join(name + "\n" for name in sorted(names)).encode()
        out = self.run(
            "grep", "-h", "-o", "-w", "-F", "-I", "-f", "-", rev, "--", stdin=patterns, ok=(0, 1)
        )
        return set(out.decode("utf-8", "replace").split())

    def refs(self) -> set[str]:
        return set(
            self.run("for-each-ref", "--format=%(refname)").decode("utf-8", "replace").split()
        )


# --------------------------------------------------------------------------- parsing


@dataclass
class Fence:
    line: int
    info: str
    indent: str
    body: list[str] = field(default_factory=list)
    closed: bool = False


@dataclass
class Finding:
    line: int
    tag: str
    lines: list[int] = field(default_factory=list)


@dataclass
class Parsed:
    lines: list[str]
    prose: dict[int, str]  # line number -> text, for lines outside every fence
    fences: list[Fence]
    findings: list[Finding]
    unknown_tags: list[tuple[int, str]]


def split_lines(text: str) -> list[str]:
    return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")


def severity_tag(line: str) -> str | None:
    """Return a tag candidate while excluding prose links and headings.

    A known severity word is always a tag, so a definition-shaped finding still needs a citation.
    """
    match = TAG.match(line)
    if not match:
        return None
    tag = match["tag"]
    normalized_tag = tag.upper()
    if normalized_tag in SEVERITY or normalized_tag in OTHER_SEVERITIES:
        return tag
    suffix = line[match.end() :]
    if LINK_REFERENCE_DEFINITION.match(suffix):
        return None
    if HEADING.match(line) or suffix.startswith(("[", "(")):
        return None
    return tag


def quote_depth(line: str) -> int:
    """How many block-quote marks ``line`` starts with."""
    quoted = QUOTE_MARKS.match(line)
    return quoted.group(0).count(">") if quoted else 0


def unquote(line: str, depth: int) -> str:
    """``line`` without up to ``depth`` leading block-quote marks."""
    for _ in range(depth):
        mark = QUOTE_MARK.match(line)
        if not mark:
            break
        line = line[mark.end() :]
    return line


def split_fences(lines: list[str]) -> tuple[dict[int, str], list[Fence]]:
    """The prose lines (line number -> text) and the fenced blocks, a fence in a block quote too."""
    prose: dict[int, str] = {}
    fences: list[Fence] = []
    open_fence: Fence | None = None
    close_mark = ""
    depth = 0
    for number, line in enumerate(lines, 1):
        if open_fence is not None and quote_depth(line) < depth:
            open_fence.closed = True  # its block quote ends here, and CommonMark ends the fence too
            open_fence = None
        if open_fence is not None:
            inner = unquote(line, depth)
            stripped = inner.strip()
            if stripped and set(stripped) == {close_mark[0]} and len(stripped) >= len(close_mark):
                open_fence.closed = True
                open_fence = None
            else:
                open_fence.body.append(inner)
            continue
        depth = quote_depth(line)
        match = FENCE.match(unquote(line, depth))
        if match:
            open_fence = Fence(number, match["info"].lower(), match["indent"])
            close_mark = match["mark"]
            fences.append(open_fence)
            continue
        prose[number] = line
    return prose, fences


def parse(text: str) -> Parsed:
    lines = split_lines(text)
    prose, fences = split_fences(lines)

    findings: list[Finding] = []
    unknown: list[tuple[int, str]] = []
    current: Finding | None = None
    indent = 0
    blank_before = False
    for number, line in enumerate(lines, 1):
        in_prose = number in prose
        tag = severity_tag(line) if in_prose else None
        if tag and tag not in SEVERITY:
            unknown.append((number, tag))
            current = None
            continue
        if tag:
            current = Finding(number, tag, [number])
            findings.append(current)
            indent = len(line) - len(line.lstrip())
            blank_before = False
            continue
        if current is None:
            continue
        if in_prose and (HEADING.match(line) or QA_START.match(line)):
            current = None
            continue
        if in_prose and not line.strip():
            blank_before = True
            continue
        if in_prose and blank_before and len(line) - len(line.lstrip()) <= indent:
            current = None
            continue
        current.lines.append(number)
    return Parsed(lines, prose, fences, findings, unknown)


def spans(line: str) -> list[str]:
    return SPAN.findall(line)


def citation(token: str) -> tuple[str, int, int] | None:
    match = CITATION.match(token)
    if not match:
        return None
    start = int(match["start"])
    end = int(match["end"]) if match["end"] else start
    return match["path"], start, end


def looks_like_path(token: str) -> bool:
    if "://" in token:
        return False
    if "/" in token or "\\" in token:
        return True
    if re.match(r"^\.[A-Za-z]", token):
        return True
    extension = token.rsplit(".", 1)[-1] if "." in token else ""
    return extension.lower() in KNOWN_EXTENSIONS


def citations_on(line: str) -> list[tuple[str, int, int, str]]:
    """Every ``path:line[-end]`` on a prose line: whole inline spans, and bare path-like tokens."""
    found: list[tuple[str, int, int, str]] = []
    for span in spans(line):
        if not any(char.isspace() for char in span):
            cited = citation(span)
            if cited:
                found.append((*cited, span))
    for word in BARE_SPLIT.split(SPAN.sub(" ", line)):
        token = word.rstrip(".:!?")
        cited = citation(token)
        if cited and looks_like_path(cited[0]):
            found.append((*cited, token))
    return found


# --------------------------------------------------------------------------- the checker


@dataclass
class Version:
    """One file at one reviewed commit."""

    kind: str
    size: int
    sha: str
    text: list[str] | None = None


class Checker:
    def __init__(self, git: Git, base: str, head: str, base_is_commit: bool) -> None:
        self.git = git
        self.base = base
        self.head = head
        self.base_is_commit = base_is_commit
        self.revs = (head, base)
        self.failures: list[Failure] = []
        self._versions: dict[tuple[str, str], Version | None] = {}

    def fail(self, line: int, rule: str, message: str, snippet: str = "") -> None:
        self.failures.append(Failure(line, rule, message, snippet))

    # -- file versions, from git objects only
    def load(self, paths: Iterable[str]) -> None:
        wanted = {(rev, path) for rev in self.revs for path in paths} - set(self._versions)
        answers = self.git.batch_check(f"{rev}:{path}" for rev, path in wanted)
        for rev, path in wanted:
            answer = answers.get(f"{rev}:{path}", "missing")
            if isinstance(answer, str):
                self._versions[(rev, path)] = None
            else:
                self._versions[(rev, path)] = Version(answer[1], answer[2], answer[0])

    def version(self, rev: str, path: str) -> Version | None:
        self.load([path])
        return self._versions[(rev, path)]

    def text(self, version: Version) -> list[str] | None:
        if version.kind != "blob" or version.size > MAX_BLOB_BYTES:
            return None
        if version.text is None:
            version.text = as_lines(self.git.blob(version.sha))
        return version.text

    def prefetch(self, paths: Iterable[str]) -> None:
        """Read the blobs of ``paths`` at both commits in one git call, up to MAX_PREFETCH_BYTES."""
        wanted = list(dict.fromkeys(paths))
        self.load(wanted)
        pending: list[Version] = []
        total = 0
        for path in wanted:
            for rev in self.revs:
                version = self._versions[(rev, path)]
                if version is None or version.kind != "blob" or version.text is not None:
                    continue
                if version.size > MAX_BLOB_BYTES or total + version.size > MAX_PREFETCH_BYTES:
                    continue  # text() reads it later, one blob at a time, if it is needed
                pending.append(version)
                total += version.size
        data = self.git.blobs(sorted({version.sha for version in pending}))
        for version in pending:
            if version.sha in data:
                version.text = as_lines(data[version.sha])

    # -- E4
    def check_citation(self, number: int, path: str, start: int, end: int, raw: str) -> str | None:
        refused = path_refusal(path)
        if refused:
            self.fail(number, "E4", f"path form refused ({refused})", raw)
            return None
        name = plain(path)
        versions = [v for v in (self.version(rev, name) for rev in self.revs) if v is not None]
        if not versions:
            self.fail(number, "E4", "no such file at the reviewed commits", raw)
            return None
        blobs = [v for v in versions if v.kind == "blob"]
        if not blobs:
            self.fail(number, "E4", "not a file at the reviewed commits", raw)
            return None
        if start == 0:
            self.fail(number, "E4", "line 0 does not exist", raw)
            return name
        if end < start:
            self.fail(number, "E4", "range ends before it starts", raw)
            return name
        counts = [len(t) for t in (self.text(v) for v in blobs) if t is not None]
        if not counts:
            self.fail(number, "E4", "file too large to check", raw)
            return name
        if end > max(counts):
            self.fail(number, "E4", f"past the end of the file ({max(counts)} lines)", raw)
        return name

    # -- E5
    def check_quote(self, fence: Fence, corpus: list[str]) -> None:
        body = [line.removeprefix(fence.indent) for line in fence.body]
        sides: list[tuple[list[str], tuple[str, ...]]]
        if fence.info == "diff":
            head_side, base_side = diff_sides(body)
            sides = [(head_side, (self.head,)), (base_side, (self.base,))]
        else:
            sides = [(body, self.revs)]
        for side, revs in sides:
            chunks = chunked(side)
            if not chunks:
                continue
            if not any(self.found_in(chunks, rev, corpus) for rev in revs):
                first = next(line for chunk in chunks for line in chunk if line)
                self.fail(
                    fence.line,
                    "E5",
                    "quoted code is not in the changed or cited files at the reviewed commits",
                    first,
                )
                return

    def found_in(self, chunks: list[list[str]], rev: str, corpus: list[str]) -> bool:
        for path in corpus:
            version = self.version(rev, path)
            text = self.text(version) if version is not None else None
            if text is not None and contains_in_order([line.strip() for line in text], chunks):
                return True
        return False


def as_lines(data: bytes) -> list[str]:
    lines = data.decode("utf-8", "replace").replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def diff_sides(body: list[str]) -> tuple[list[str], list[str]]:
    head: list[str] = []
    base: list[str] = []
    for line in body:
        if line.startswith(("@@", "+++ ", "--- ", "diff --git", "index ")):
            continue
        marker, rest = line[:1], line[1:]
        if marker == "+":
            head.append(rest)
        elif marker == "-":
            base.append(rest)
        else:
            content = rest if marker == " " else line
            head.append(content)
            base.append(content)
    return head, base


def chunked(body: list[str]) -> list[list[str]]:
    """Stripped quote lines split at ``...`` lines, each chunk without blank ends."""
    chunks: list[list[str]] = [[]]
    for line in body:
        stripped = line.strip()
        if stripped in ELISION:
            chunks.append([])
        else:
            chunks[-1].append(stripped)
    trimmed = []
    for chunk in chunks:
        while chunk and not chunk[0]:
            chunk.pop(0)
        while chunk and not chunk[-1]:
            chunk.pop()
        if chunk:
            trimmed.append(chunk)
    return trimmed


def contains_in_order(text: list[str], chunks: list[list[str]]) -> bool:
    position = 0
    for chunk in chunks:
        size = len(chunk)
        for index in range(position, len(text) - size + 1):
            if text[index] == chunk[0] and text[index : index + size] == chunk:
                position = index + size
                break
        else:
            return False
    return True


def resolve_range(git: Git, rev_range: str | None, commit: str | None) -> tuple[str, str, bool]:
    if commit is not None:
        head = git.commit(commit)
        base, base_is_commit = git.parent_or_empty_tree(head)
        return base, head, base_is_commit
    if rev_range is None or rev_range.count("..") != 1 or "..." in rev_range:
        raise CheckError("the range must be two commits joined by '..'")
    left, right = rev_range.split("..")
    return git.commit(left), git.commit(right), True


def check(root: Path, rev_range: str | None, text: str, commit: str | None = None) -> list[Failure]:
    git = Git(root)
    base, head, base_is_commit = resolve_range(git, rev_range, commit)
    checker = Checker(git, base, head, base_is_commit)
    parsed = parse(text)
    run_rules(checker, parsed)
    return sorted(set(checker.failures))


def run_rules(checker: Checker, parsed: Parsed) -> None:
    git = checker.git
    names = names_within_cap(parsed)
    citations = [
        (number, *cited) for number, line in parsed.prose.items() for cited in citations_on(line)
    ]
    cited = sorted({plain(c[1]) for c in citations if path_refusal(c[1]) is None})
    named = sorted({plain(path) for path in names.paths if path_refusal(path) is None})
    tested = sorted({plain(t[1]) for t in names.test_ids if path_refusal(t[1]) is None})
    changed = git.changed(checker.base, checker.head)
    # One batch-check answers every path the review or the range names, and one cat-file --batch
    # reads every cited file, so the number of git processes does not grow with the review.
    checker.load([*cited, *named, *changed])
    checker.prefetch([*cited, *tested])

    # E2: line-start tags are the four of AGENTS.md section 4.
    for number, tag in parsed.unknown_tags:
        checker.fail(number, "E2", "severity tag is not BLOCKER, MAJOR, MINOR or QUESTION", tag)

    # E4 for every citation; E3 for every finding that must cite.
    cited_paths: set[str] = set()
    cited_lines: set[int] = set()
    for number, path, start, end, raw in citations:
        cited_lines.add(number)
        name = checker.check_citation(number, path, start, end, raw)
        if name:
            cited_paths.add(name)
    for finding in parsed.findings:
        if finding.tag != "QUESTION" and not any(n in cited_lines for n in finding.lines):
            checker.fail(
                finding.line,
                "E3",
                "finding cites no path:line",
                parsed.lines[finding.line - 1].strip(),
            )

    # E10 then E5: every fence is closed; every quote fence is in the code.
    rest = set(changed) - cited_paths
    corpus = [*sorted(cited_paths), *sorted(rest)][:MAX_CORPUS_FILES]
    if any(fence.closed and fence.info not in NOT_QUOTES for fence in parsed.fences):
        checker.prefetch(corpus)
    for fence in parsed.fences:
        if not fence.closed:
            checker.fail(fence.line, "E10", "code fence is never closed", fence.info)
        elif fence.info not in NOT_QUOTES:
            checker.check_quote(fence, corpus)

    check_names(checker, names)
    check_claims(checker, parsed)
    check_qa(checker, parsed)


@dataclass
class Names:
    """What a review names, each with the first review line that names it."""

    shas: dict[str, int] = field(default_factory=dict)
    paths: dict[str, tuple[int, str]] = field(default_factory=dict)
    words: dict[str, tuple[int, str]] = field(default_factory=dict)
    test_ids: list[tuple[int, str, str, str]] = field(default_factory=list)
    hex_words: set[str] = field(default_factory=set)  # for E1 only: any context


def collect_names(parsed: Parsed) -> Names:
    names = Names()
    for number, line in parsed.prose.items():
        for token in shas_on(line):
            names.shas.setdefault(token, number)
        unspanned = SPAN.sub(lambda match: f" {match.group(1)} ", line)
        names.hex_words.update(w for w in HEX_WORD.findall(unspanned) if mixed_hex(w))
        for span in spans(line):
            if any(char.isspace() for char in span) or citation(span) or SHA.fullmatch(span):
                continue
            if span.startswith("-") or "://" in span:
                continue
            if "::" in span:
                path, _, rest = span.partition("::")
                for name in rest.split("::"):
                    names.test_ids.append((number, path, re.sub(r"\[.*\]$", "", name), span))
                names.paths.setdefault(path, (number, span))
            elif looks_like_path(span):
                names.paths.setdefault(span, (number, span))
            elif IDENTIFIER.match(span):
                for part in span.removesuffix("()").split("."):
                    names.words.setdefault(part, (number, span))
    return names


def mixed_hex(token: str) -> bool:
    return bool(re.search(r"[0-9]", token) and re.search(r"[a-f]", token))


def not_sha_word(words: list[str], index: int) -> bool:
    """Whether ``words[index]`` rules a hex word out; ``id`` right after ``commit`` does not."""
    if words[index] == "id" and index > 0 and words[index - 1] == "commit":
        return False
    return words[index] in NOT_SHA_WORDS


def in_sha_context(before: str, after: str, *, in_span: bool, short: bool) -> bool:
    """Whether a hex word with ``before`` and ``after`` around it on its line names a commit.

    A short word (7 to 12 characters, the lengths git prints) is a SHA unless the word right
    before it is a not-SHA word; a longer one needs a SHA context and no not-SHA word among the
    two words before it.
    """
    words = re.findall(r"[a-z0-9][a-z0-9-]*", before.lower())
    if short:
        return not (words and not_sha_word(words, len(words) - 1))
    if any(not_sha_word(words, index) for index in range(max(len(words) - 2, 0), len(words))):
        return False
    words = words[-2:]
    if in_span or before.endswith("..") or after.startswith(".."):
        return True
    return any(word in SHA_WORDS or word.endswith("-review") for word in words)


def shas_on(line: str) -> list[str]:
    found = [
        match.group(1)
        for match in SPAN.finditer(line)
        if HEX_WORD.fullmatch(match.group(1))
        and mixed_hex(match.group(1))
        and in_sha_context(
            line[: match.start()],
            line[match.end() :],
            in_span=True,
            short=len(match.group(1)) <= MAX_SHORT_SHA,
        )
    ]
    masked = SPAN.sub(lambda match: " " * len(match.group(0)), line)
    for match in HEX_WORD.finditer(masked):
        before, after = masked[: match.start()], masked[match.end() :]
        short = len(match.group(0)) <= MAX_SHORT_SHA
        if mixed_hex(match.group(0)) and in_sha_context(before, after, in_span=False, short=short):
            found.append(match.group(0))
    return found


def names_within_cap(parsed: Parsed) -> Names:
    """What the review names, or a CheckError when any list is longer than MAX_NAMES."""
    names = collect_names(parsed)
    counts = (
        ("SHAs", len(names.shas)),
        ("paths", len(names.paths)),
        ("names", len(names.words)),
        ("test ids", len({(path, name) for _, path, name, _ in names.test_ids})),
        ("hex words", len(names.hex_words)),
    )
    for kind, count in counts:
        if count > MAX_NAMES:
            # Never judge a name that was not looked up: refuse the review instead of cutting it.
            raise CheckError(f"the review holds more than {MAX_NAMES} distinct {kind} to check")
    return names


def check_names(checker: Checker, names: Names) -> None:
    """E1 and E6: SHAs, paths, branches, identifiers and test ids exist at the reviewed commits."""
    check_shas(checker, names.shas, names.hex_words)
    check_paths(checker, names.paths)
    check_test_ids(checker, names.test_ids)
    check_words(checker, names.words)


def check_shas(checker: Checker, shas: dict[str, int], hex_words: set[str]) -> None:
    git = checker.git
    answers = git.batch_check({*shas, *hex_words})
    revs = [checker.head, checker.base] if checker.base_is_commit else [checker.head]
    history = git.history(revs)
    named_head = False
    for token, number in shas.items():
        answer = answers.get(token, "missing")
        if isinstance(answer, str):
            checker.fail(number, "E6", f"SHA is {answer} in the repository", token)
            continue
        sha, kind, _ = answer
        named_head = named_head or sha == checker.head
        if kind == "commit" and sha not in history:
            checker.fail(number, "E6", "commit is not in the reviewed history", token)
    # E1: any hex word that resolves to HEAD names it, whatever comes before it.
    named_head = named_head or any(
        not isinstance(answer, str) and answer[0] == checker.head
        for answer in (answers.get(word, "missing") for word in hex_words)
    )
    if not named_head:
        checker.fail(0, "E1", f"review never names the reviewed head commit {checker.head[:12]}")


def check_paths(checker: Checker, paths: dict[str, tuple[int, str]]) -> None:
    refs = checker.git.refs()
    for raw, (number, span) in paths.items():
        refused = path_refusal(raw)
        if refused:
            checker.fail(number, "E6", f"path form refused ({refused})", span)
            continue
        if any(checker.version(rev, plain(raw)) is not None for rev in checker.revs):
            continue
        if any(f"refs/{kind}/{raw}" in refs for kind in ("heads", "remotes", "tags")):
            continue
        message = "no such file, directory or branch at the reviewed commits"
        checker.fail(number, "E6", message, span)


def check_test_ids(checker: Checker, test_ids: list[tuple[int, str, str, str]]) -> None:
    for number, path, name, span in test_ids:
        if path_refusal(path) or not WORD.match(name):
            continue  # check_paths reports the path; a malformed name cannot be in the file
        pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])")
        versions = [checker.version(rev, plain(path)) for rev in checker.revs]
        texts = [checker.text(version) for version in versions if version is not None]
        if not any(t is not None and any(pattern.search(line) for line in t) for t in texts):
            message = "test name is not in that file at the reviewed commits"
            checker.fail(number, "E6", message, span)


def check_words(checker: Checker, words: dict[str, tuple[int, str]]) -> None:
    wanted = set(words)
    present: set[str] = set()
    for rev in checker.revs:
        present |= checker.git.words(rev, wanted)
    for word in sorted(wanted - present):
        number, span = words[word]
        checker.fail(number, "E6", "name does not occur at the reviewed commits", span)


def claim_units(parsed: Parsed) -> list[tuple[list[int], str]]:
    """Paragraphs and list items as (their line numbers, their lines joined by spaces).

    A unit starts after a blank line, a fence or a QA line, and at a heading, a list item, a
    finding tag, an evidence label and a ``Fix:`` line; other prose lines continue the unit.
    """
    units: list[tuple[list[int], str]] = []
    current: list[int] = []

    def close() -> None:
        if current:
            joined = " ".join(parsed.lines[n - 1].strip() for n in current)
            units.append((list(current), joined))
            current.clear()

    for number in range(1, len(parsed.lines) + 1):
        line = parsed.prose.get(number)
        if line is None or not line.strip() or QA_START.match(line):
            close()
            continue
        heading = HEADING.match(line)
        starts = heading or LIST_ITEM.match(line) or TAG.match(line)
        if starts or LABEL_START.match(line) or FIX_START.match(line):
            close()
        current.append(number)
        if heading:
            close()
    close()
    return units


def sentences(parsed: Parsed, lines: list[int], unit: str) -> list[tuple[int, str]]:
    """``unit`` cut after each stop that ends a sentence (SENTENCE_END), outside inline spans and
    not after an abbreviation, as (review line the sentence starts on, sentence)."""
    masked = SPAN.sub(lambda match: "`" + "x" * (len(match.group(0)) - 2) + "`", unit)
    cuts = [0]
    for stop in SENTENCE_END.finditer(masked):
        word = masked[: stop.start() + 1].rsplit(maxsplit=1)[-1].lower()  # ends at the stop
        word = word.lstrip(OPENING_MARKS)  # "(e.g." is the abbreviation "e.g."
        if word not in ABBREVIATIONS:
            cuts.append(stop.end())
    cuts.append(len(unit))
    # claim_units joins the stripped lines with one space: where each review line begins.
    starts: list[tuple[int, int]] = []
    offset = 0
    for number in lines:
        starts.append((offset, number))
        offset += len(parsed.lines[number - 1].strip()) + 1
    found: list[tuple[int, str]] = []
    for begin, end in itertools.pairwise(cuts):
        text = unit[begin:end].strip()
        if text:
            line = max(number for start, number in starts if start <= begin)
            found.append((line, text))
    return found


def fold(text: str) -> str:
    """``text`` with every invisible character (Unicode category Cf and IGNORABLE) dropped,
    NFKC-normalized, and each letter of LOOK_ALIKE_LETTERS read as its Latin letter before and after
    NFKC (NFKC turns some of them into letters outside the table), so an invisible character, a
    fullwidth letter or a look-alike cannot hide a word from E7 or E8."""
    shown = "".join(char for char in text if unicodedata.category(char) != "Cf")
    kept = IGNORABLE.sub("", shown)
    read = kept.translate(LOOK_ALIKE_LETTERS)
    return unicodedata.normalize("NFKC", read).translate(LOOK_ALIKE_LETTERS)


def records_a_run(text: str) -> bool:
    """Whether ``text`` holds a run record: a run verb, a count with a run result word, or an
    explicit exit status (each a claim with no test noun)."""
    return bool(RUN_VERB.search(text) or RUN_COUNT.search(text) or EXIT_STATUS.search(text))


def suggestion_claims_a_run(body: list[str]) -> bool:
    """Whether a suggestion fence claims a run: its comment lines are read like prose, its code
    lines only for a run record, so ordinary code such as ``pytest.fail(...)`` is no claim. Each
    code line is read on its own: ``retries = 3`` above ``errors = ...`` is no count."""
    comments = [line for line in body if COMMENT_LINE.match(line)]
    code = [line for line in body if not COMMENT_LINE.match(line)]
    return claims_a_run(fold(" ".join(comments))) or any(
        records_a_run(fold(line)) for line in code
    )


def claims_a_run(text: str, before: str = "") -> bool:
    """Whether a sentence claims a run result under E7.

    ``text`` is the sentence with only the backticks removed: a run word, a count, an exit status
    or a test noun inside an inline span counts like one outside it. ``before`` is the sentence
    right before it in the same claim unit, read the same way; a test noun there counts too.
    """
    if records_a_run(text):
        return True
    if not TEST_NOUN.search(text) and not TEST_NOUN.search(before):
        return False
    return bool(RUN_RESULT.search(text) or SHORT_EXIT.search(text) or RUN_TENSE.search(text))


def check_claims(checker: Checker, parsed: Parsed) -> None:
    """E7 and E8: run claims carry a label, MEASURED/RECORDED carry command and output."""
    fence_starts = {fence.line: fence for fence in parsed.fences}
    for number, line in parsed.prose.items():
        if QA_START.match(line):
            continue
        for label in OTHER_LABELS.findall(fold(SPAN.sub(" ", line))):  # folded as for E7
            checker.fail(
                number,
                "E8",
                "evidence label is not MEASURED, RECORDED, REPORTED or UNVERIFIED",
                label,
            )
    units = claim_units(parsed)
    for number, line in parsed.prose.items():
        if QA_START.match(line):  # its free text, such as "not tested:", may claim a run
            units.append(([number], line.strip()))
    for lines, unit in units:
        last = lines[-1]
        before = ""
        for first, text in sentences(parsed, lines, unit):
            prose = SPAN.sub(" ", text)  # a label inside backticks is a name
            labels = set(LABEL.findall(prose))
            opened = fold(SPAN.sub(r" \1 ", text))
            claims = claims_a_run(opened, before)
            before = opened
            if not claims and not labels & {"MEASURED", "RECORDED"}:
                continue
            if not labels:
                checker.fail(first, "E7", "run claim carries no evidence label", text)
                continue
            if not labels & {"MEASURED", "RECORDED"}:
                continue
            commands = [span for span in spans(text) if not citation(span)]
            masked = SPAN.sub("`x`", text)
            output = bool(ARROW.search(masked)) or next_is_output(parsed, last, fence_starts)
            if not commands or not output:
                message = "MEASURED or RECORDED claim lacks a `command` and its output"
                checker.fail(first, "E7", message, text)
    check_output_fences(checker, parsed, units)


def check_output_fences(
    checker: Checker, parsed: Parsed, units: list[tuple[list[int], str]]
) -> None:
    """E7: a fence that shows command output, or a suggestion fence whose body claims a run,
    carries a label in the sentence before it."""
    unit_of = {number: (lines, unit) for lines, unit in units for number in lines}
    for fence in parsed.fences:
        if fence.info in OUTPUT_FENCES:
            message = "output fence has no evidence label in the sentence before it"
        elif fence.info == "suggestion" and suggestion_claims_a_run(fence.body):
            message = "suggestion fence claims a run and has no evidence label before it"
        else:
            continue
        introduced = sentence_before(parsed, fence.line, unit_of)
        if not LABEL.search(SPAN.sub(" ", introduced)):
            checker.fail(fence.line, "E7", message, introduced)


def sentence_before(
    parsed: Parsed, number: int, unit_of: dict[int, tuple[list[int], str]]
) -> str:
    """The last sentence of the claim unit that holds the last non-blank line before line
    ``number``; empty when that line is not prose (it is in another fence) or there is none."""
    for earlier in range(number - 1, 0, -1):
        if not parsed.lines[earlier - 1].strip():
            continue
        found = unit_of.get(earlier)
        if found is None:
            return ""
        told = sentences(parsed, *found)
        return told[-1][1] if told else ""
    return ""


def next_is_output(parsed: Parsed, number: int, fence_starts: dict[int, Fence]) -> bool:
    for following in range(number + 1, len(parsed.lines) + 1):
        if following in fence_starts:
            return fence_starts[following].info in OUTPUT_FENCES
        if parsed.lines[following - 1].strip():
            return False
    return False


def check_qa(checker: Checker, parsed: Parsed) -> None:
    """E9: the QA line of AGENTS.md section 8 matches the findings."""
    qa_lines = [(n, line) for n, line in parsed.prose.items() if QA_START.match(line)]
    if not qa_lines:
        checker.fail(0, "E9", "review has no QA: line")
        return
    number, line = qa_lines[-1]
    match = QA_LINE.match(line)
    if not match:
        checker.fail(
            number,
            "E9",
            "QA: line is not 'QA: <n> findings (C/H/M/L) - <n> reproduced'",
            line.strip(),
        )
        return
    tags = [finding.tag for finding in parsed.findings]
    blockers, majors, minors = (tags.count(tag) for tag in ("BLOCKER", "MAJOR", "MINOR"))
    n, c, h, m, low, reproduced = (int(match[key]) for key in "nchmlr")
    wrong = (
        n != blockers + majors + minors
        or c + h != blockers
        or m != majors
        or low != minors
        or reproduced > n
    )
    if wrong:
        checker.fail(
            number,
            "E9",
            f"QA: counts do not match the findings ({blockers} BLOCKER, "
            f"{majors} MAJOR, {minors} MINOR)",
            line.strip(),
        )


# --------------------------------------------------------------------------- CLI


def read_review(path: Path) -> str:
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_REVIEW_BYTES + 1)
    except OSError as error:
        raise CheckError("the review file could not be read") from error
    if len(data) > MAX_REVIEW_BYTES:
        raise CheckError(f"the review is larger than {MAX_REVIEW_BYTES} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise CheckError("the review is not valid UTF-8") from None


def render(failure: Failure) -> str:
    where = f"line {failure.line}" if failure.line else "review"
    snippet = f': "{failure.snippet}"' if failure.snippet else ""
    return show(f"{where}: {failure.rule} {failure.message}{snippet}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Exit 1 if a code review cites what the reviewed git range does not hold."
    )
    parser.add_argument("review", type=Path, help="The review, as a UTF-8 markdown file.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--range", dest="rev_range", help="BASE..HEAD, the reviewed diff.")
    target.add_argument("--commit", help="One commit; its diff against its first parent.")
    parser.add_argument("--root", type=Path, default=Path(), help="Repository (default: here).")
    args = parser.parse_args(argv)
    try:
        text = read_review(args.review)
        found = check(args.root, args.rev_range, text, args.commit)
    except CheckError as error:
        print(f"check_review_evidence: {error}", file=sys.stderr)
        return 2
    for failure in found[:MAX_LINES]:
        print(render(failure))
    if len(found) > MAX_LINES:
        print(f"... and {len(found) - MAX_LINES} more")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
