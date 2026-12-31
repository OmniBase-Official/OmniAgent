"""scripts/check_review_evidence.py fails a code review that cites what the reviewed diff lacks.

The rules are in docs/architecture/review-evidence-rules.md (E1 to E10). Each rule has a test that
passes and a test that fails. Every repository is a throwaway under pytest's temporary directory,
built with ``GIT_*`` scrubbed (a git hook exports ``GIT_DIR``); commits take their identity from
``-c`` on the command line, never from a config file. Non-ASCII text is built from code points so
this source stays ASCII.

Static: local git only, no network, no model.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import check_review_evidence as cre

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_review_evidence.py"
GIT = shutil.which("git")
IDENTITY = ("-c", "user.name=review-test", "-c", "user.email=review-test@invalid")

BASE_TOOLS = '''"""Tools."""


def read_file(path):
    return open(path).read()


def list_dir(path):
    return []
'''

HEAD_TOOLS = '''"""Tools."""


def read_file(path):
    if ".." in path:
        raise ValueError("refused")
    return open(path).read()


def list_dir(path):
    return []
'''

HEAD_TEST = """def test_read_file_refuses_dotdot():
    assert True
"""

GOOD = """# Review of {head}

Against base {base}.

- [MAJOR] `pkg/tools.py:5` checks the path by substring. `read_file` reads it:
  ```python
  if ".." in path:
      raise ValueError("refused")
  ```
  Fix:
  ```suggestion
  return sandbox.read(path)
  ```
- [MINOR] `tests/test_tools.py:1-2` covers only one form; see `pkg/tools.py`.
- [QUESTION] Is `list_dir` meant to stay a stub?

MEASURED: `python -m pytest -q` -> 3 passed
UNVERIFIED: the gates pass on Linux.

QA: 2 findings (0/0/1/1) - 0 reproduced - not tested: Linux
"""


def clean_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def git(root: Path, *args: str) -> str:
    assert GIT is not None, "git is required for this test and was not found on PATH"
    done = subprocess.run(  # noqa: S603 - controlled argv; shell=False
        [GIT, "-C", str(root), *IDENTITY, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=clean_env(),
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, f"git {args[0]} failed: {done.returncode}"
    return done.stdout.strip()


def write(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


@dataclass(frozen=True)
class Repo:
    root: Path
    base: str
    head: str

    @property
    def span(self) -> str:
        return f"{self.base}..{self.head}"

    def good(self) -> str:
        # Full SHAs: a short prefix can be all digits, which E1 and E6 do not read as a SHA.
        return GOOD.format(head=self.head, base=self.base)


def build_repo(root: Path) -> Repo:
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "core.autocrlf", "false")
    write(root, "pkg/tools.py", BASE_TOOLS)
    write(root, "old.txt", "gone\nsoon\n")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    base = git(root, "rev-parse", "HEAD")
    write(root, "pkg/tools.py", HEAD_TOOLS)
    write(root, "tests/test_tools.py", HEAD_TEST)
    (root / "old.txt").unlink()
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "head")
    head = git(root, "rev-parse", "HEAD")
    git(root, "branch", "side/branch", base)
    return Repo(root, base, head)


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory) -> Repo:
    """One repository for every test that only reads it (git calls are slow on Windows)."""
    return build_repo(tmp_path_factory.mktemp("shared") / "repo")


@pytest.fixture
def fresh(tmp_path: Path) -> Repo:
    """A repository of its own, for a test that writes to the work tree or adds a commit."""
    return build_repo(tmp_path / "repo")


def failures(repo: Repo, text: str) -> list[cre.Failure]:
    return cre.check(repo.root, repo.span, text)


def rules(found: list[cre.Failure]) -> list[str]:
    return sorted({failure.rule for failure in found})


def run_cli(
    repo: Repo, review: Path, *extra: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - controlled argv; shell=False
        [sys.executable, "-I", str(SCRIPT), str(review), "--root", str(repo.root), *extra],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**(env or clean_env()), "PYTHONIOENCODING": "utf-8"},
        check=False,
        timeout=120,
    )


# --------------------------------------------------------------------------- the good review


def test_the_good_review_passes_every_rule(repo: Repo) -> None:
    assert failures(repo, repo.good()) == []


def test_cli_passes_the_good_review_with_exit_0(repo: Repo, tmp_path: Path) -> None:
    review = tmp_path / "review.md"
    review.write_text(repo.good(), encoding="utf-8")
    done = run_cli(repo, review, "--range", repo.span)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


def test_cli_ignores_a_poisoned_git_dir(repo: Repo, tmp_path: Path) -> None:
    review = tmp_path / "review.md"
    review.write_text(repo.good(), encoding="utf-8")
    poisoned = {**clean_env(), "GIT_DIR": str(tmp_path / "nowhere"), "GIT_WORK_TREE": "/"}
    done = run_cli(repo, review, "--range", repo.span, env=poisoned)
    assert (done.returncode, done.stdout) == (0, "")


def test_cli_single_commit_form_reviews_its_parent_diff(repo: Repo, tmp_path: Path) -> None:
    review = tmp_path / "review.md"
    review.write_text(repo.good(), encoding="utf-8")
    done = run_cli(repo, review, "--commit", repo.head)
    assert (done.returncode, done.stdout) == (0, "")


@pytest.fixture
def root_commit(tmp_path: Path) -> tuple[Path, str]:
    """A repository whose only commit has no parent: its base is the empty tree."""
    root = tmp_path / "root"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "core.autocrlf", "false")
    write(root, "pkg/tools.py", BASE_TOOLS)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "root")
    return root, git(root, "rev-parse", "HEAD")


ROOT_REVIEW = """# Review of {sha}

- [MINOR] `pkg/tools.py:{line}` reads the path without a check:
  ```{info}
  {quote}
  ```

QA: 1 findings (0/0/0/1) - 0 reproduced - not tested: nothing
"""


def test_f7_root_commit_is_reviewed_against_the_empty_tree(root_commit: tuple[Path, str]) -> None:
    root, sha = root_commit

    def check(line: int, info: str, quote: str) -> list[str]:
        text = ROOT_REVIEW.format(sha=sha, line=line, info=info, quote=quote)
        return rules(cre.check(root, None, text, commit=sha))

    assert check(5, "python", "return open(path).read()") == []
    assert check(5, "diff", "+    return open(path).read()") == []
    assert check(5, "diff", "-    return open(path).read()") == ["E5"]
    assert check(10, "python", "return open(path).read()") == ["E4"]


# --------------------------------------------------------------------------- E1 head named


def test_e1_review_that_never_names_the_head_fails(repo: Repo) -> None:
    text = repo.good().replace(f"Review of {repo.head}", "Review")
    assert rules(failures(repo, text)) == ["E1"]


# --------------------------------------------------------------------------- E2 severity tags


@pytest.mark.parametrize("tag", ["HIGH", "CRITICAL", "NIT", "BLOCKING"])
def test_e2_tag_outside_the_four_fails(repo: Repo, tag: str) -> None:
    text = repo.good().replace("- [QUESTION]", f"- [{tag}]")
    assert rules(failures(repo, text)) == ["E2"]


def test_e2_markdown_link_and_checkbox_are_not_tags(repo: Repo) -> None:
    text = repo.good() + "\n[NOTE](https://example.invalid) and\n- [ ] todo\n- [x] done\n"
    assert failures(repo, text) == []


@pytest.mark.parametrize(
    "line",
    [
        "[Foo][bar] is a reference link.",
        "[Foo][] is a collapsed reference link.",
        "- [Foo][] text",
        "> [Foo][bar] quoted link",
        "- **[Foo][bar]** bold link",
        "> - **[Foo][]** quoted bold link",
    ],
)
def test_reflink_reference_text_is_not_a_severity_tag(repo: Repo, line: str) -> None:
    assert failures(repo, minimal(repo, line)) == []


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("- [BLOCKER] [see note] text", ["E3", "E9"]),
        ("- [CRIT] [x] text", ["E2"]),
    ],
)
def test_space_before_bracketed_prose_does_not_hide_a_tag(
    repo: Repo, line: str, expected: list[str]
) -> None:
    assert rules(failures(repo, minimal(repo, line))) == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("- [BLOCKER][1] nothing cited here", ["E3", "E9"]),
        ("- [Blocker][1] nothing cited here", ["E2"]),
        ("- [BLOCKER](x) nothing cited here", ["E3", "E9"]),
        ("- [Blocker](x) nothing cited here", ["E2"]),
        ("- [CRIT][x] text", ["E2"]),
        ("- [CRIT](x) text", ["E2"]),
    ],
)
def test_known_severity_glued_to_link_is_still_a_tag(
    repo: Repo, line: str, expected: list[str]
) -> None:
    assert rules(failures(repo, minimal(repo, line))) == expected


@pytest.mark.parametrize("line", ["[NOTE]: ./docs/x.md", "# [WIP] draft"])
def test_r5_bracketed_word_that_is_no_severity_is_not_a_tag(repo: Repo, line: str) -> None:
    assert failures(repo, repo.good() + f"\n{line}\n") == []


@pytest.mark.parametrize("lead", ["Reviewing", "The diff ends in"])
def test_r5_head_named_after_any_word_satisfies_e1(repo: Repo, lead: str) -> None:
    text = repo.good().replace(f"# Review of {repo.head}", f"# {lead} {repo.head}")
    assert failures(repo, text) == []


# --------------------------------------------------------------------------- E3 finding cites


QA_NONE = "QA: 0 findings (0/0/0/0) - 0 reproduced - not tested: nothing"


def minimal(repo: Repo, body: str, qa: str = QA_NONE) -> str:
    """A review that names the head and holds only ``body`` and a QA line."""
    return f"# Review of {repo.head}\n\n{body}\n\n{qa}\n"


TAG_FORMS = [
    "- [{tag}] nothing cited here",
    "- [{tag}]: nothing cited here",
    "### [{tag}] nothing cited here",
    "> [{tag}] nothing cited here",
    "> - **[{tag}]** nothing cited here",
    "1. [{tag}]: nothing cited here",
]


@pytest.mark.parametrize("form", TAG_FORMS)
def test_f1_uncited_blocker_in_every_form_fails_e3(repo: Repo, form: str) -> None:
    assert rules(failures(repo, minimal(repo, form.format(tag="BLOCKER")))) == ["E3", "E9"]


@pytest.mark.parametrize("form", TAG_FORMS)
def test_f1_uncited_question_in_every_form_passes(repo: Repo, form: str) -> None:
    assert failures(repo, minimal(repo, form.format(tag="QUESTION"))) == []


@pytest.mark.parametrize("form", TAG_FORMS)
def test_f1_unknown_tag_in_every_form_fails_e2(repo: Repo, form: str) -> None:
    assert rules(failures(repo, minimal(repo, form.format(tag="HIGH")))) == ["E2"]


@pytest.mark.parametrize(
    "line",
    [
        "[CRIT] nothing cited here",
        "- [URGENT] nothing cited here",
        "- [SECURITY] nothing cited here",
        "- [HIGHEST] nothing cited here",
        "[TODO]: tidy later",
    ],
)
def test_n2_unknown_line_start_tag_fails_e2(repo: Repo, line: str) -> None:
    assert rules(failures(repo, minimal(repo, line))) == ["E2"]


def test_n4_mixed_case_severity_candidate_fails_e2(repo: Repo) -> None:
    assert rules(failures(repo, minimal(repo, "- [Blocker] nothing cited here"))) == ["E2"]


@pytest.mark.parametrize("line", ["[NOTE]: https://example.invalid/x", "[NOTE]: <./docs/x.md>"])
def test_f1_link_reference_definition_is_not_a_tag(repo: Repo, line: str) -> None:
    assert failures(repo, minimal(repo, line)) == []


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("- [BLOCKER]: Sandbox (junction escape)", ["E3", "E9"]),
        ("- [MAJOR]: Regression (see below)", ["E3", "E9"]),
        ("- [MINOR]: Typo", ["E3", "E9"]),
        ('- [BLOCKER]: parser "drops the guard"', ["E3", "E9"]),
        ('- [MAJOR]: docs/x.md "stale"', ["E3", "E9"]),
        ("[MAJOR]: <https://example.invalid/x>", ["E3", "E9"]),
        ("- [HIGH]: Typo", ["E2"]),
        ("[CRIT]: ./docs/x.md", ["E2"]),
    ],
)
def test_v3_known_severity_word_is_never_a_link_reference_definition(
    repo: Repo, line: str, expected: list[str]
) -> None:
    assert rules(failures(repo, minimal(repo, line))) == expected


def test_v3_uncited_definition_shaped_finding_fails_e3_when_the_qa_line_counts_it(
    repo: Repo,
) -> None:
    qa = "QA: 1 findings (1/0/0/0) - 0 reproduced - not tested: nothing"
    text = minimal(repo, "- [BLOCKER]: Sandbox (junction escape)", qa=qa)
    assert rules(failures(repo, text)) == ["E3"]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("- [BLOCKER]: https://example.invalid nothing cited here", ["E3", "E9"]),
        ("- [BLOCKER]:https://x nothing cited here", ["E3", "E9"]),
        ("[NOTE]: ./docs/x.md \"Docs\"", []),
        ("[NOTE]: <./docs/x.md> 'Docs'", []),
    ],
    ids=[
        "known-url-with-tail",
        "known-tight-url-with-tail",
        "double-quoted-title",
        "single-quoted-title",
    ],
)
def test_s4_link_reference_definition_needs_target_optional_title_and_eol(
    repo: Repo, line: str, expected: list[str]
) -> None:
    assert rules(failures(repo, minimal(repo, line))) == expected




def test_e3_finding_without_a_citation_fails(repo: Repo) -> None:
    text = repo.good().replace("`tests/test_tools.py:1-2` covers", "the test covers")
    assert rules(failures(repo, text)) == ["E3"]


def test_e3_citation_after_the_finding_ends_does_not_count(repo: Repo) -> None:
    text = (
        repo.good()
        .replace("- [QUESTION] Is `list_dir` meant to stay a stub?\n", "")
        .replace("`tests/test_tools.py:1-2` covers", "the test covers")
        .replace("on Linux.", "on Linux; see `tests/test_tools.py:1`.")
    )
    assert rules(failures(repo, text)) == ["E3"]


def test_e3_fullwidth_digit_is_not_a_citation(repo: Repo) -> None:
    text = repo.good().replace("`tests/test_tools.py:1-2`", "`tests/test_tools.py:\uff11`")
    assert "E3" in rules(failures(repo, text))


# --------------------------------------------------------------------------- E4 cited lines


@pytest.mark.parametrize(
    ("citation", "reason"),
    [
        ("pkg/tools.py:12", "past the end"),
        ("pkg/tools.py:0", "line 0"),
        ("pkg/tools.py:9-3", "ends before"),
        ("pkg/nope.py:1", "no such file"),
        ("pkg:1", "not a file"),
    ],
)
def test_e4_citation_that_does_not_exist_fails(repo: Repo, citation: str, reason: str) -> None:
    text = repo.good().replace("`pkg/tools.py:5`", f"`{citation}`")
    found = failures(repo, text)
    assert rules(found) == ["E4"]
    assert reason in found[0].message


def test_e4_last_line_of_the_file_passes(repo: Repo) -> None:
    text = repo.good().replace("`pkg/tools.py:5`", "`pkg/tools.py:11`")
    assert failures(repo, text) == []


def test_e4_file_deleted_by_the_diff_is_cited_at_the_base(repo: Repo) -> None:
    assert failures(repo, repo.good().replace("`pkg/tools.py:5`", "`old.txt:2`")) == []
    assert rules(failures(repo, repo.good().replace("`pkg/tools.py:5`", "`old.txt:3`"))) == ["E4"]


def test_e4_bare_citation_outside_backticks_is_checked(repo: Repo) -> None:
    text = repo.good().replace("`pkg/tools.py:5` checks", "pkg/tools.py:99 checks")
    assert rules(failures(repo, text)) == ["E4"]


def test_e4_host_and_port_are_not_citations(repo: Repo) -> None:
    text = repo.good() + "\nThe model listens on 127.0.0.1:11434 and localhost:11434.\n"
    assert failures(repo, text) == []


def test_e4_working_tree_is_never_read(fresh: Repo) -> None:
    write(fresh.root, "extra.py", "a\nb\nc\n")
    write(fresh.root, "pkg/tools.py", HEAD_TOOLS + "\n" * 30)
    for citation in ("extra.py:1", "pkg/tools.py:30"):
        text = fresh.good().replace("`pkg/tools.py:5`", f"`{citation}`")
        assert rules(failures(fresh, text)) == ["E4"], citation


REFUSED = [
    ("../pkg/tools.py", "dot or empty segment"),
    ("pkg/../pkg/tools.py", "dot or empty segment"),
    ("pkg/./tools.py", "dot or empty segment"),
    ("pkg//tools.py", "dot or empty segment"),
    ("/pkg/tools.py", "absolute"),
    ("//server/share/tools.py", "absolute"),
    ("C:/pkg/tools.py", "drive letter"),
    ("c:pkg/tools.py", "drive letter"),
    ("C:\\pkg\\tools.py", "backslash"),
    ("\\\\server\\share\\tools.py", "backslash"),
    ("pkg\\tools.py", "backslash"),
    ("pkg/a:b.py", "colon"),
    ("pkg/a\x00b.py", "unprintable"),
    ("pkg/tools\u200b.py", "unprintable"),
]


@pytest.mark.parametrize(("path", "reason"), REFUSED)
def test_e4_refused_path_forms(repo: Repo, path: str, reason: str) -> None:
    text = repo.good().replace("`pkg/tools.py:5`", f"`{path}:5`")
    found = failures(repo, text)
    assert rules(found) == ["E4"]
    assert found[0].message == f"path form refused ({reason})"


@pytest.mark.parametrize(
    ("path", "reason"),
    [*REFUSED, ("", "empty"), ("a/" * 3000, "too long"), ("./", "dot or empty segment")],
)
def test_path_refusal_names_every_rejected_form(path: str, reason: str) -> None:
    assert cre.path_refusal(path) == reason


@pytest.mark.parametrize("path", ["pkg/tools.py", "./pkg/tools.py", ".gitignore", "a/b/"])
def test_path_refusal_accepts_plain_relative_paths(path: str) -> None:
    assert cre.path_refusal(path) is None


# --------------------------------------------------------------------------- E5 quoted code


def test_e5_quote_not_in_the_code_fails(repo: Repo) -> None:
    text = repo.good().replace('raise ValueError("refused")', 'raise ValueError("denied")')
    assert rules(failures(repo, text)) == ["E5"]


def test_e5_quote_from_the_working_tree_only_fails(fresh: Repo) -> None:
    write(fresh.root, "pkg/tools.py", HEAD_TOOLS.replace("refused", "denied"))
    text = fresh.good().replace('raise ValueError("refused")', 'raise ValueError("denied")')
    assert rules(failures(fresh, text)) == ["E5"]


def test_e5_quote_with_an_elision_passes_and_wrong_order_fails(repo: Repo) -> None:
    quote = '  if ".." in path:\n      raise ValueError("refused")\n'
    elided = '  def read_file(path):\n  ...\n  return open(path).read()\n'
    assert failures(repo, repo.good().replace(quote, elided)) == []
    swapped = '  return open(path).read()\n  ...\n  def read_file(path):\n'
    assert rules(failures(repo, repo.good().replace(quote, swapped))) == ["E5"]


def test_e5_diff_quote_is_matched_side_by_side(repo: Repo) -> None:
    good = '  ```diff\n   def read_file(path):\n  +    if ".." in path:\n  ```\n'
    bad = '  ```diff\n   def read_file(path):\n  -    if ".." in path:\n  ```\n'
    block = '  ```python\n  if ".." in path:\n      raise ValueError("refused")\n  ```\n'
    assert failures(repo, repo.good().replace(block, good)) == []
    assert rules(failures(repo, repo.good().replace(block, bad))) == ["E5"]


def test_e5_cited_files_come_first_when_the_corpus_is_cut(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cre, "MAX_CORPUS_FILES", 1)
    block = '  ```python\n  if ".." in path:\n      raise ValueError("refused")\n  ```\n'
    quote = "  ```python\n  def test_read_file_refuses_dotdot():\n  ```\n"
    text = repo.good().replace(block, quote).replace("`pkg/tools.py:5`", "`tests/test_tools.py:1`")
    assert failures(repo, text) == []


def test_e5_suggestion_and_output_blocks_are_not_quotes(repo: Repo) -> None:
    # W2: an output fence needs a label in the sentence before it; E5 still does not read it.
    extra = (
        "\nREPORTED: the tool printed:\n\n```console\nnot in any file\n```\n\n"
        "```suggestion\nalso new code\n```\n"
    )
    assert failures(repo, repo.good() + extra) == []


def test_e10_unclosed_fence_fails(repo: Repo) -> None:
    text = repo.good() + "\n```console\nhides the rest\n- [MAJOR] nothing cited\n"
    assert "E10" in rules(failures(repo, text))


# --------------------------------------------------------------------------- E6 names


def test_e6_unknown_sha_fails(repo: Repo) -> None:
    text = repo.good() + "\nSee commit 0bad1dea5.\n"
    assert rules(failures(repo, text)) == ["E6"]


def test_e6_commit_outside_the_reviewed_history_fails(fresh: Repo) -> None:
    write(fresh.root, "side.txt", "x\n")
    git(fresh.root, "checkout", "-q", "side/branch")
    git(fresh.root, "add", "side.txt")
    git(fresh.root, "commit", "-q", "-m", "side")
    side = git(fresh.root, "rev-parse", "HEAD")
    assert rules(failures(fresh, fresh.good() + f"\nAs in commit {side}.\n")) == ["E6"]
    assert failures(fresh, fresh.good() + f"\nThe base {fresh.base} is fine.\n") == []


@pytest.mark.parametrize(
    "name",
    ["read_files", "pkg/nope.py", "tests/test_tools.py::test_nope", "sandbox.read", "nope/branch"],
)
def test_e6_name_absent_at_the_reviewed_commit_fails(repo: Repo, name: str) -> None:
    assert rules(failures(repo, repo.good() + f"\nAlso `{name}`.\n")) == ["E6"]


@pytest.mark.parametrize(
    "name",
    [
        "read_file()",
        "pkg/tools.py",
        "old.txt",
        "pkg/",
        "tests/test_tools.py::test_read_file_refuses_dotdot",
        "side/branch",
        "ValueError",
    ],
)
def test_e6_name_present_at_the_reviewed_commit_passes(repo: Repo, name: str) -> None:
    assert failures(repo, repo.good() + f"\nAlso `{name}`.\n") == []


def test_e6_name_only_in_the_working_tree_fails(fresh: Repo) -> None:
    write(fresh.root, "pkg/tools.py", HEAD_TOOLS + "\ndef working_tree_only():\n    pass\n")
    text = fresh.good() + "\nAlso `working_tree_only`.\n"
    assert rules(failures(fresh, text)) == ["E6"]


@pytest.mark.parametrize(
    ("kind", "extra"),
    [
        ("SHAs", "See commit 0bad1dea5 and commit 0bad1dea6."),
        ("paths", "Also `pkg/`, `old.txt` and `tests/test_tools.py`."),
        ("names", "Also `ValueError` and `open`."),
        ("test ids", " ".join(f"`tests/test_tools.py::{name}`" for name in "abcd")),
        ("hex words", "Hashes: sha256 b02f067e3968d63d and sha256 c02f067e3968d63d."),
    ],
)
def test_f2_too_many_names_is_a_usage_error_not_a_cut(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, kind: str, extra: str
) -> None:
    monkeypatch.setattr(cre, "MAX_NAMES", 3)
    with pytest.raises(cre.CheckError, match=f"more than 3 distinct {kind}"):
        failures(repo, repo.good() + f"\n{extra}\n")


def test_f2_names_at_the_cap_are_all_checked(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cre, "MAX_NAMES", 3)
    assert rules(failures(repo, repo.good() + "\nAlso `fabricated_name`.\n")) == ["E6"]


def test_f2_cli_exits_2_with_a_bounded_line(repo: Repo, tmp_path: Path) -> None:
    many = "".join(f"`name_{n}` " for n in range(cre.MAX_NAMES + 1))
    review = tmp_path / "review.md"
    review.write_text(repo.good() + f"\n{many}\n", encoding="utf-8")
    done = run_cli(repo, review, "--range", repo.span)
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr.strip() == (
        f"check_review_evidence: the review holds more than {cre.MAX_NAMES} distinct names to check"
    )


@pytest.mark.parametrize(
    "line",
    [
        "See commit 0bad1dea5 for it.",
        "Pinned `0bad1dea5` here.",
        "Diff 0bad1dea5..HEAD here.",
        "See commit 0bad1dea5f00d for it.",
        "Pinned `0bad1dea5f00d` here.",
        "Diff 0bad1dea5f00d..HEAD here.",
    ],
)
def test_f3_hex_word_in_a_sha_context_is_checked(repo: Repo, line: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{line}\n")) == ["E6"]


@pytest.mark.parametrize(
    "line",
    [
        "sha256 before b02f067e3968d63d, after b02f067e3968d63d.",
        "Session c055139b6061 started me.",
        "UUID 550e8400-e29b-41d4.",
        "Built at 550e8400-e29b-41d4-a716-446655440000.",
        "The commit sha256 `b02f067e3968d63d` matches.",
        "A sha256 of b02f067e3968d63dec6aebe6c66a91fb7a771a869f27a72621a991ee358d1c1c.",
    ],
)
def test_f3_hex_word_outside_a_sha_context_is_not_a_sha(repo: Repo, line: str) -> None:
    assert failures(repo, repo.good() + f"\n{line}\n") == []


@pytest.mark.parametrize(
    "line",
    [
        "The bug came in with 0bad1dea5.",
        "See commit id 0bad1dea5.",
        "Introduced by 0bad1dea5.",
        "Fixed in 0bad1dea5 last week.",
    ],
)
def test_r4_short_hex_word_in_any_phrasing_is_looked_up(repo: Repo, line: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{line}\n")) == ["E6"]


@pytest.mark.parametrize(
    "line",
    ["Session id 0bad1dea5 again.", "The sha256 b02f067e3968 matches.", "A hash 0bad1dea5 here."],
)
def test_r4_short_hex_word_right_after_a_not_sha_word_is_not_a_sha(
    repo: Repo, line: str
) -> None:
    assert failures(repo, repo.good() + f"\n{line}\n") == []


# --------------------------------------------------------------------------- E7 run claims


@pytest.mark.parametrize(
    "line",
    [
        "I ran the suite and it is fine.",
        "All tests pass now.",
        "pytest exit code 0.",
        "512 passed in the full run.",
    ],
)
def test_e7_run_claim_without_a_label_fails(repo: Repo, line: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{line}\n")) == ["E7"]


@pytest.mark.parametrize(
    "line",
    [
        "MEASURED: the suite is green.",
        "MEASURED: `python -m pytest` and it was fine.",
        "RECORDED: `python -m pytest` ran yesterday ->",
    ],
)
def test_e7_measured_without_command_and_output_fails(repo: Repo, line: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{line}\n")) == ["E7"]


def test_e7_measured_with_an_output_block_passes(repo: Repo) -> None:
    extra = "\nMEASURED: `python -m ruff check .`\n\n```console\nAll checks passed!\n```\n"
    assert failures(repo, repo.good() + extra) == []


@pytest.mark.parametrize(
    "line",
    [
        "REPORTED: SE 12 says all tests pass.",
        "UNVERIFIED: I did not run the suite; ran nothing.",
    ],
)
def test_e7_reported_or_unverified_claim_needs_no_output(repo: Repo, line: str) -> None:
    assert failures(repo, repo.good() + f"\n{line}\n") == []


@pytest.mark.parametrize(
    "text",
    [
        "MEASURED: `python -m pytest -q` on the shared\n  tree -> 3 passed",
        "MEASURED: `python -m ruff check .` and\n  `python -m mypy` gave:\n\n```console\nok\n```",
        "- MEASURED: `python -m pytest -q`\n  on the shared tree -> 3 passed",
    ],
)
def test_f8_measured_claim_wrapped_onto_the_next_line_passes(repo: Repo, text: str) -> None:
    assert failures(repo, repo.good() + f"\n{text}\n") == []


@pytest.mark.parametrize(
    "text",
    [
        "Fix: return exit code 2 so the tests fail loudly (UNVERIFIED).",
        "  Fix: raise CheckError (exit=2) and the gates stay green (UNVERIFIED).",
        "- **Fix:** UNVERIFIED: the suite fails until the guard is back.",
        "- **Fix:** make the suite fail until the guard is back (UNVERIFIED).",
        "UNVERIFIED: the tests should pass once the guard is back.",
        "The script should exit 2 on a bad range.",
        "The rules use the `MEASURED:` and `VERIFIED:` prefixes.",
    ],
)
def test_f8_fix_text_status_words_and_spanned_labels_are_not_claims(
    repo: Repo, text: str
) -> None:
    assert failures(repo, repo.good() + f"\n{text}\n") == []


@pytest.mark.parametrize(
    "text",
    [
        "Fix: applied in the next commit; all tests pass now.",
        "- **Fix:** done, and the full suite is green (ran pytest).",
        "Fix: guarded; 3890 passed.",
        "Fix: add a guard; all tests pass now.",
    ],
)
def test_r1_run_result_after_fix_still_needs_a_label(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


@pytest.mark.parametrize(
    "text",
    [
        "Fix: guarded; 3890 passed and the error stays out of the log.",
        "Fix: applied; the suite is green and the guard stays in place.",
        "Fix: applied; all 3951 tests passed and no caller needs a change.",
        "- **Fix:** done; all tests pass now and the helper makes one git call.",
        "Fix: applied; ran pytest and nothing else needs to move.",
    ],
)
def test_s2_fix_unit_words_after_run_result_do_not_make_it_a_proposal(
    repo: Repo, text: str
) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


@pytest.mark.parametrize(
    "text",
    [
        "All tests I could run passed.",
        "Every test that can run passed.",
        "The mypy check, which can fail on Linux, passed on Windows.",
        "The tests that would fail before the fix now pass.",
        "The suite would fail before the fix and now passes.",
        "Ruff, which will fail on a bad import, is clean.",
    ],
)
def test_s1_modal_run_word_does_not_hide_a_later_run_claim(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


def test_s1_modal_proposal_passes_only_with_a_label(repo: Repo) -> None:
    text = repo.good() + "\nUNVERIFIED: the suite should pass after cleanup.\n"
    assert failures(repo, text) == []


@pytest.mark.parametrize(
    "text",
    [
        "UNVERIFIED: the tests should not pass with the guard removed.",
        "Make sure the tests pass before you push (UNVERIFIED).",
        "Add a guard so that the tests fail loudly (UNVERIFIED).",
        "UNVERIFIED: the tests need to pass on Linux too.",
    ],
    ids=["negated-modal", "make-sure", "so-that", "infinitive-to"],
)
def test_s3_negated_modal_infinitive_and_instruction_cues_pass_only_with_a_label(
    repo: Repo, text: str
) -> None:
    assert failures(repo, repo.good() + f"\n{text}\n") == []


@pytest.mark.parametrize(
    "text",
    [
        "After the change all tests pass.",
        "With this change the suite is green.",
        "I can confirm all 3923 tests passed.",
        "Every test you would expect passed.",
        "If anything the suite is green now.",
        "Fix: applied, and with that change all tests pass now.",
    ],
)
def test_n1_plain_run_claims_need_labels_despite_unrelated_proposal_words(
    repo: Repo, text: str
) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


@pytest.mark.parametrize(
    "text",
    [
        "RECORDED: `python -m ruff check .` -> clean. The full pytest run: 3890 passed.",
        "MEASURED: `python -m ruff check .` -> clean. MEASURED: the suite is green.",
    ],
)
def test_r2_each_run_claim_in_a_unit_needs_its_own_label(repo: Repo, text: str) -> None:
    found = failures(repo, repo.good() + f"\n{text}\n")
    assert rules(found) == ["E7"]
    assert "ruff check" not in found[0].snippet


@pytest.mark.parametrize(
    "text",
    [
        "MEASURED: `python -m ruff check .` -> clean. UNVERIFIED: pytest passes on Linux.",
        "MEASURED: `python -m pytest -q` -> 3 passed. That is the whole suite.",
        "UNVERIFIED: the gates pass, e.g. ruff is clean.",
    ],
)
def test_r2_labelled_sentences_in_one_unit_pass(repo: Repo, text: str) -> None:
    assert failures(repo, repo.good() + f"\n{text}\n") == []


SHORT_EXITS = [
    "pytest exits 0 on the tip.",
    "The suite exit 0 everywhere.",
    "pytest returned exit 0.",
]


@pytest.mark.parametrize("text", SHORT_EXITS)
def test_r3_short_exit_status_after_a_suite_noun_is_a_claim(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


@pytest.mark.parametrize(
    "text",
    [
        "The script exits 2 on a bad range.",
        "The checker returns exit 2 for a name it cannot find.",
    ],
)
def test_n3_descriptive_script_exit_status_is_not_a_claim(repo: Repo, text: str) -> None:
    assert failures(repo, repo.good() + f"\n{text}\n") == []


@pytest.mark.parametrize(
    "text",
    [
        "Fix: the checker should exit 2 with a bounded line.",
        "Fix: exit 2 with a bounded line.",
        "The checker must exit 2 with a bounded line.",
        "A bad range gives exit 2 and a bounded line.",
    ],
)
def test_r3_short_exit_status_without_a_test_noun_is_not_a_claim(repo: Repo, text: str) -> None:
    assert failures(repo, repo.good() + f"\n{text}\n") == []


def test_f8_fix_line_inside_a_finding_starts_its_own_unit(repo: Repo) -> None:
    # The finding line carries a label and no full stop; a Fix: line starts its own unit, so the
    # label does not cover the run claim on the Fix: line.
    fix = "  Fix: exit code 2 with a bounded line.\n"
    finding = "see `pkg/tools.py` (UNVERIFIED)\n"
    text = repo.good().replace("see `pkg/tools.py`.\n", finding + fix)
    assert rules(failures(repo, text)) == ["E7"]
    labelled = "  Fix: exit code 2 with a bounded line (UNVERIFIED).\n"
    assert failures(repo, repo.good().replace("see `pkg/tools.py`.\n", finding + labelled)) == []


@pytest.mark.parametrize(
    "text",
    [
        "MEASURED: `python -m pytest`\n  and it was fine.",
        "I ran the suite\n  and it is fine.",
        "MEASURED: `python -m pytest` -> 3 passed\nRECORDED: the suite was green.",
        "The tests\n  passed.",
    ],
)
def test_f8_wrapped_claims_that_lack_evidence_still_fail(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


# E7 fails closed (owner's choice, 2026-12-29): a run word in a sentence with a test noun is a
# claim in any tense, mood or wording, and needs a label. There are no proposal words.


@pytest.mark.parametrize(
    "text",
    [
        "All existing tests continue to pass.",
        "The tests still continue to pass after the change.",
        "I got all the tests to pass.",
        "The suite is back to green.",
        "The tests went from failing to green.",
        "Ruff is back to clean on the tip.",
        "The full suite appears to pass on Windows.",
        "Fix: applied; all tests continue to pass.",
        "Fix: guarded; the suite went back to green.",
    ],
)
def test_v1_run_word_after_to_is_a_claim(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


@pytest.mark.parametrize(
    "text",
    [
        "I rewrote the loop so that it is faster and the full suite passed.",
        "I updated the fixture so that the suite ran and all tests passed.",
        "I checked the gates to make sure nothing broke and all tests passed.",
        "I changed the parser so that all tests pass now.",
        "I fixed the import so that the tests passed.",
        "I updated the test so that pytest ran.",
        "I updated the test so that pytest executed.",
    ],
)
def test_v2_run_word_after_so_that_or_make_sure_is_a_claim(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


@pytest.mark.parametrize(
    "text",
    ["All 3951 tests are passing.", "The suite is passing now.", "All tests succeeded."],
)
def test_v4_ing_and_succeed_forms_are_run_words(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


@pytest.mark.parametrize(
    "text",
    [
        "The build that would fail before now returned 0.",
        "pytest which must pass exits 0 on the tip.",
        "The run that can fail on Linux returned 0 on Windows.",
    ],
)
def test_v5_exit_status_after_a_modal_is_a_claim(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


@pytest.mark.parametrize(
    "text",
    [
        "`python -m pytest` passed on the tip.",
        "`pytest -q` is green.",
        "`ruff check .` came back clean.",
    ],
)
def test_test_noun_inside_a_span_still_makes_a_run_claim(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


@pytest.mark.parametrize(
    "text",
    [
        "Green across all gates on the tip.",
        "Passing: every test in the module.",
        "The tests, after the long refactor of the parser, its helpers and the loader, passed.",
        "CI is red on the branch.",
        "The build succeeds on Windows.",
        "The last run was clean.",
    ],
)
def test_run_word_anywhere_in_a_sentence_with_a_test_noun_is_a_claim(
    repo: Repo, text: str
) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


@pytest.mark.parametrize(
    "text",
    [
        "Fix: return exit code 2 so the tests fail loudly.",
        "  Fix: raise CheckError (exit=2) and the gates stay green.",
        "- **Fix:** the suite fails until the guard is back.",
        "- **Fix:** make the suite fail until the guard is back.",
        "The tests should pass once the guard is back.",
        "The suite should pass after cleanup.",
        "The tests should not pass with the guard removed.",
        "Make sure the tests pass before you push.",
        "Add a guard so that the tests fail loudly.",
        "The tests need to pass on Linux too.",
        "The tests may fail on Linux.",
        "Remove the guard and the test fails.",
        "Fix: applied; exit=0 on the tip.",
        "Fix: exit code 2 with a bounded line.",
    ],
)
def test_unlabelled_proposal_is_a_claim(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


@pytest.mark.parametrize(
    "text",
    [
        "Execute the script with --range to see it.",
        "The checker does not execute review text.",
        "Please execute the suite before merging.",
        "The checker never runs review text.",
        "The test reads the file twice.",
        "`tests/test_tools.py:1-2` covers only one form.",
        "The diff is clean and small.",
        "The fix passes the path to the sandbox.",
    ],
)
def test_v6_text_without_a_run_word_is_not_a_claim(repo: Repo, text: str) -> None:
    assert failures(repo, repo.good() + f"\n{text}\n") == []


# W8 (SE 17, sixth read): one row per E7 guard that no other row caught when it was removed.


@pytest.mark.parametrize(
    "text",
    [
        "The loop ran out of memory.",
        "The script executed twice.",
        "I reran the module.",
        "The suites passed.",
        "pytest exited with 0.",
        "pytest exit = 0.",
        "pytest exit code -1.",
    ],
    ids=[
        "ran-alone", "executed-alone", "reran", "plural-noun", "exited-with", "exit-spaces",
        "negative",
    ],
)
def test_w8_each_e7_guard_has_a_row_of_its_own(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


# W1 (owner's choice, 2026-12-29): a run word, count or status inside an inline span is read like
# one outside it; only a label inside a span stays a name.


@pytest.mark.parametrize(
    "text",
    [
        "`python -m pytest -q` -> `3890 passed, 8 skipped`",
        "The suite: `3890 passed, 8 skipped`.",
        "`ruff check .` printed `All checks passed!` on the tip.",
        "pytest returned `exit code 0` on the tip.",
        "The guard returns `exit code 2` here.",
        "Fix: guarded; `3890 passed`.",
        "The suite is `all green` on the tip.",
        "I `ran the module` twice.",
        "`UNVERIFIED: the suite passed.`",
    ],
)
def test_w1_run_result_inside_a_span_is_a_claim(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


# W3: every tense of the run verb and every common exit-status wording is a claim.


@pytest.mark.parametrize(
    "text",
    [
        "I have run the full suite on the tip.",
        "I've run the tests on the tip.",
        "The suite was run on the tip and nothing broke.",
        "The tests were run on Linux.",
        "I have rerun the gates on the tip.",
        "I re-run the tests after every change.",
        "The suite reruns on every push.",
        "After running the suite nothing broke.",
        "pytest returns 0 on the tip.",
        "pytest exits with 0 on the tip.",
        "pytest exits with code 0 on the tip.",
        "pytest returned status 0 on the tip.",
        "pytest finished with return code 0.",
        "The suite gave rc=0.",
        "The script finished with returncode 0.",
        "The script gave rc = 0.",
        "The script exited with code 0.",
        "The script exit code: 0.",
        "The loop has run out of items.",  # loud by design: "run" is a test noun
    ],
)
def test_w3_run_tenses_and_exit_wordings_are_claims(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


@pytest.mark.parametrize(
    "text",
    [
        "The running total is kept in a dict.",
        "Run the script with --range to see it.",
        "The script returns 2 on a bad range.",
        "The loop keeps running until the queue is empty.",
    ],
)
def test_w3_run_tense_or_short_exit_without_a_test_noun_is_not_a_claim(
    repo: Repo, text: str
) -> None:
    assert failures(repo, repo.good() + f"\n{text}\n") == []


# W5: failures and errors are run result words; linters, hooks, pipelines, workflows, jobs, reruns
# and the type checker are test nouns. "The checker" alone is not one (N3 and R3 keep passing).


@pytest.mark.parametrize(
    "text",
    [
        "pytest reported no failures on the tip.",
        "The suite has zero failures.",
        "mypy shows no errors.",
        "The type checker is clean on the tip.",
        "The linters are green.",
        "Lint is clean.",
        "pre-commit passed on the tip.",
        "The hooks passed.",
        "The pipeline passed on main.",
        "The workflow passed on main.",
        "The job failed on Linux.",
        "The rerun passed.",
        "The re-runs failed.",
        "The module shows 3 errors.",
    ],
)
def test_w5_failure_words_and_more_test_nouns_are_claims(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


@pytest.mark.parametrize(
    "text",
    ["The error message is bounded.", "No failure mode is left open in the parser."],
)
def test_w5_failure_word_without_a_test_noun_is_not_a_claim(repo: Repo, text: str) -> None:
    assert failures(repo, repo.good() + f"\n{text}\n") == []


# W4 (owner's choice, 2026-12-29): a test noun in the sentence right before, in the same claim
# unit, also makes a run result word a claim.


@pytest.mark.parametrize(
    "text",
    [
        "I checked the suite on the tip. It passed.",
        "Gates on the tip: ruff, mypy and pytest. All three passed.",
        "MEASURED: `python -m pytest -q` -> 3 passed. It stayed green after the rebase.",
        "The tests are long. The script returns 0 now.",
        "I read the suite. It kept running.",
    ],
)
def test_w4_test_noun_in_the_sentence_before_makes_a_claim(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


@pytest.mark.parametrize(
    "text",
    [
        "The tests are long.\n\nThe diff is clean.",
        "I read the suite on the tip. It reads two files. The diff is clean.",
    ],
)
def test_w4_noun_two_sentences_back_or_in_another_unit_is_not_read(
    repo: Repo, text: str
) -> None:
    assert failures(repo, repo.good() + f"\n{text}\n") == []


# W6, X2: E7 matches after format characters are dropped, NFKC, and Cyrillic and Greek letters
# that look Latin are read as the Latin letter.


@pytest.mark.parametrize(
    "text",
    [
        "All tests pa\u200bssed.",
        "All tests pas\u00adsed.",
        "All tests pa\u2060ssed.",
        "All tests \uff50\uff41\uff53\uff53\uff45\uff44.",
        "\uff54\uff45\uff53\uff54\uff53 passed.",
        "All tests p\u0430ssed.",
        "All t\u0435sts passed.",
        "All tests \u03c1assed.",
        "The \u0421\u0406 passed.",
        "All \u0422\u0415\u0405\u0422\u0405 passed.",
        "All tests \u0440\u0430\u0455\u0455\u0435\u0501.",
        "\u041c\u0415\u0410SURED: `python -m pytest -q` -> 3 passed",
        "\u03a1\u03a5\u03a4\u0395ST passed.",
        "All tests are \u03f2lean.",
        "All tests fai\u04cfed.",
        "The suite is c\u04cfean.",
        "C\u04c0 is red on the branch.",
        "The s\u057dite passed on the tip.",
        "All tests are \u0261reen.",
        "The suite p\u0251ssed.",
        "\u03f9I is red on the branch.",
    ],
    ids=[
        "zero-width-space", "soft-hyphen", "word-joiner", "fullwidth-result", "fullwidth-noun",
        "cyrillic-a", "cyrillic-e", "greek-rho", "whole-cyrillic-ci", "whole-cyrillic-tests",
        "whole-cyrillic-result", "look-alike-label-is-no-label", "greek-capitals",
        "greek-lunate-sigma", "palochka-l", "palochka-l-clean", "palochka-capital-i",
        "armenian-u", "script-g", "latin-alpha", "greek-capital-lunate-sigma",
    ],
)
def test_w6_hidden_or_look_alike_letters_do_not_hide_a_claim(repo: Repo, text: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{text}\n")) == ["E7"]


# Y2: NFKC changes some keys (U+03F2 becomes final sigma), so the table is read before NFKC too;
# every entry must be read, or it is dead.


@pytest.mark.parametrize(
    "key", sorted(cre.LOOK_ALIKE_LETTERS), ids=lambda key: f"U+{key:04X}"
)
def test_y2_every_look_alike_entry_is_read(key: int) -> None:
    assert cre.fold(chr(key)) == cre.LOOK_ALIKE_LETTERS[key]


# Y4: a sentence also ends at a stop followed by closing marks, and at the wide stops, so the label
# of the next sentence does not cover it.


@pytest.mark.parametrize(
    "claim",
    [
        "**The tests passed.**",
        "_The tests passed._",
        "(The tests passed.)",
        "[The tests passed.]",
        '"The tests passed."',
        "\u201cThe tests passed.\u201d",
        "'The tests passed.'",
        "\u2018The tests passed.\u2019",
        "The tests passed\uff0e",
        "The tests passed\u3002",
        "The tests passed\u2026",
        "The tests passed\uff01",
        "Did the tests pass\uff1f",
    ],
    ids=[
        "bold", "italic", "parenthesis", "bracket", "double-quote", "curly-quote", "single-quote",
        "curly-single-quote", "fullwidth-stop", "ideographic-stop", "ellipsis", "fullwidth-bang",
        "fullwidth-question",
    ],
)
def test_y4_sentence_end_before_closing_marks_or_a_wide_stop(repo: Repo, claim: str) -> None:
    text = repo.good() + f"\n{claim} UNVERIFIED: the docs build on Linux.\n"
    assert rules(failures(repo, text)) == ["E7"]


@pytest.mark.parametrize(
    "text",
    [
        "**UNVERIFIED: the tests passed.** UNVERIFIED: the docs build on Linux.",
        "UNVERIFIED: the gates pass, e.g.) ruff is clean.",
        "UNVERIFIED: the gates pass (e.g. ruff is clean).",
        "UNVERIFIED: the gates pass [i.e. ruff is clean].",
        "UNVERIFIED: the gates pass \u201ce.g. ruff is clean\u201d.",
        'UNVERIFIED: the gates pass "e.g. ruff is clean".',
        "UNVERIFIED: the gates pass 'e.g. ruff is clean'.",
        "UNVERIFIED: the gates pass \u2018e.g. ruff is clean\u2019.",
        "UNVERIFIED: the gates pass *e.g. ruff is clean on the tip*.",
        "UNVERIFIED: the gates pass _e.g. ruff is clean on the tip_.",
    ],
    ids=[
        "label-inside-bold", "abbreviation-before-mark", "abbreviation-after-parenthesis",
        "abbreviation-after-bracket", "abbreviation-after-quote", "abbreviation-after-double-quote",
        "abbreviation-after-single-quote", "abbreviation-after-curly-single-quote",
        "abbreviation-after-star", "abbreviation-after-underscore",
    ],
)
def test_y4_labelled_sentences_and_abbreviations_still_pass(repo: Repo, text: str) -> None:
    assert failures(repo, repo.good() + f"\n{text}\n") == []


def test_sentence_that_ends_inside_parentheses_is_still_cut(repo: Repo) -> None:
    text = repo.good() + "\nThe tests passed (it was quick.) UNVERIFIED: the docs build on Linux.\n"
    assert rules(failures(repo, text)) == ["E7"]


# Y3: invisible characters that are not category Cf (the rest of Default_Ignorable_Code_Point) are
# dropped too, for E7 and E8 alike.


@pytest.mark.parametrize(
    "mark",
    ["\u034f", "\ufe0f", "\U000e0100", "\u180b", "\u17b4", "\u3164", "\u115f", "\uffa0"],
    ids=["cgj", "vs16", "vs17", "mongolian-fvs1", "khmer-aq", "hangul-filler", "choseong-filler",
         "halfwidth-filler"],
)
def test_y3_invisible_mark_does_not_hide_a_claim_or_a_label(repo: Repo, mark: str) -> None:
    assert rules(failures(repo, repo.good() + f"\nAll tests pas{mark}sed.\n")) == ["E7"]
    assert rules(failures(repo, repo.good() + f"\nVERI{mark}FIED: it holds.\n")) == ["E8"]


IGNORABLE_ENDS = [
    0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180B, 0x180F, 0x2065, 0x3164, 0xFE00, 0xFE0F, 0xFFA0,
    0xFFF0, 0xFFF8, 0xE0000, 0xE0FFF,
]


@pytest.mark.parametrize(
    "point", IGNORABLE_ENDS, ids=[f"U+{point:04X}" for point in IGNORABLE_ENDS]
)
def test_y3_fold_drops_each_end_of_every_ignorable_range(point: int) -> None:
    assert cre.fold(f"pas{chr(point)}sed") == "passed"


# Y6: an independent copy of the look-alike table, written out here and not imported, so dropping
# or changing one entry of LOOK_ALIKE_LETTERS turns its own row red.
LOOK_ALIKES = [
    ("\u0410", "A"), ("\u0412", "B"), ("\u0415", "E"), ("\u0405", "S"), ("\u0406", "I"),
    ("\u0408", "J"), ("\u041a", "K"), ("\u041c", "M"), ("\u041d", "H"), ("\u041e", "O"),
    ("\u0420", "P"), ("\u0421", "C"), ("\u0422", "T"), ("\u0425", "X"), ("\u0423", "Y"),
    ("\u04ae", "Y"), ("\u051a", "Q"), ("\u051c", "W"), ("\u04c0", "I"), ("\u0430", "a"),
    ("\u0435", "e"), ("\u0455", "s"), ("\u0456", "i"), ("\u0458", "j"), ("\u043e", "o"),
    ("\u0440", "p"), ("\u0441", "c"), ("\u0443", "y"), ("\u0445", "x"), ("\u04af", "y"),
    ("\u04bb", "h"), ("\u0501", "d"), ("\u051b", "q"), ("\u051d", "w"), ("\u0475", "v"),
    ("\u04cf", "l"), ("\u0391", "A"), ("\u0392", "B"), ("\u0395", "E"), ("\u0396", "Z"),
    ("\u0397", "H"), ("\u0399", "I"), ("\u039a", "K"), ("\u039c", "M"), ("\u039d", "N"),
    ("\u039f", "O"), ("\u03a1", "P"), ("\u03a4", "T"), ("\u03a5", "Y"), ("\u03a7", "X"),
    ("\u03f9", "C"), ("\u03b1", "a"), ("\u03b9", "i"), ("\u03ba", "k"), ("\u03bd", "v"),
    ("\u03bf", "o"), ("\u03c1", "p"), ("\u03c5", "u"), ("\u03f2", "c"), ("\u03f3", "j"),
    ("\u057d", "u"), ("\u0585", "o"), ("\u0570", "h"), ("\u0261", "g"), ("\u0251", "a"),
]


@pytest.mark.parametrize(
    ("letter", "latin"), LOOK_ALIKES, ids=[f"U+{ord(letter):04X}" for letter, _ in LOOK_ALIKES]
)
def test_y6_each_look_alike_letter_folds_to_its_latin_letter(letter: str, latin: str) -> None:
    assert cre.fold(letter) == latin


def test_y6_the_table_holds_no_letter_the_copy_does_not() -> None:
    assert {chr(key) for key in cre.LOOK_ALIKE_LETTERS} == {letter for letter, _ in LOOK_ALIKES}


@pytest.mark.parametrize(
    "text",
    [
        "The word \u043f\u0440\u0438\u0432\u0435\u0442 is Cyrillic only.",
        "The letter \u03bb names the parser.",
        "The parser reads \u0e44\u0e17\u0e22 text.",
        "MEASURED: `python -m pytest -q` -> 3 p\u0430ssed",
        "Latency is 5\u00b5s here.",
        "Latency is 5\u03bcs here.",
    ],
    ids=[
        "cyrillic-word", "greek-letter", "thai-word", "labelled-look-alike", "micro-sign",
        "greek-mu",
    ],
)
def test_w6_one_script_words_units_and_labelled_look_alikes_pass(repo: Repo, text: str) -> None:
    assert failures(repo, repo.good() + f"\n{text}\n") == []


# W7: the free text after the reproduced count on a QA line is read for run claims.


@pytest.mark.parametrize(
    "qa",
    [
        "QA: 0 findings (0/0/0/0) - 0 reproduced - not tested: nothing, all tests passed",
        "QA: 0 findings (0/0/0/0) - 0 reproduced - the suite is green - not tested: Linux",
        "QA: 0 findings (0/0/0/0) - 0 reproduced - not tested: Linux. The gates passed.",
    ],
)
def test_w7_run_claim_on_the_qa_line_needs_a_label(repo: Repo, qa: str) -> None:
    assert rules(failures(repo, minimal(repo, "Nothing to report.", qa))) == ["E7"]


@pytest.mark.parametrize(
    "qa",
    [
        QA_NONE,
        "QA: 0 findings (0/0/0/0) - 0 reproduced - not tested: Linux pytest, submodules",
        "QA: 0 findings (0/0/0/0) - 0 reproduced - not tested: nothing; UNVERIFIED: tests pass",
    ],
)
def test_w7_qa_line_without_an_unlabelled_claim_passes(repo: Repo, qa: str) -> None:
    assert failures(repo, minimal(repo, "Nothing to report.", qa)) == []


# W2 (owner's choice, 2026-12-29): every console, output, text or log fence needs one of the four
# labels in the last prose sentence before it, whatever the fence holds.


@pytest.mark.parametrize(
    "body",
    [
        "Gates on the tip:\n\n```console\n3890 passed, 8 skipped\n```",
        "Gates on the tip:\n\n```text\nruff: All checks passed!\npytest: 3890 passed\n```",
        "```output\nok\n```",
        "The log:\n```log\nok\n```",
        "MEASURED: `python -m pytest -q` -> output below. The run gave:\n\n```console\nok\n```",
        "REPORTED: SE 16 saw:\n\n```text\nok\n```\n\n```log\nmore\n```",
        "The tool said `MEASURED output`:\n\n```console\nok\n```",
    ],
    ids=[
        "console", "text", "after-heading", "log-no-blank", "label-in-earlier-sentence",
        "after-another-fence", "label-in-span",
    ],
)
def test_w2_output_fence_without_a_label_before_it_fails_e7(repo: Repo, body: str) -> None:
    assert rules(failures(repo, minimal(repo, body))) == ["E7"]


# Y5 (owner's choice, 2026-12-30): a fence inside a block quote is a fence, so the output-fence
# label rule and E5 read it like any other.


@pytest.mark.parametrize(
    ("body", "rule"),
    [
        ("Gates:\n\n> ```console\n> Success: no issues found in 12 source files\n> ```", "E7"),
        ("Gates:\n\n> > ```console\n> > ok\n> > ```", "E7"),
        (
            (
                "The guard is in `read_file`:\n\n> ```python\n> def read_file(path):\n"
                ">     return sandbox.read_safely(path)\n> ```"
            ),
            "E5",
        ),
        ("The test reads:\n\n> ```python\n> > def test_read_file_refuses_dotdot():\n> ```", "E5"),
    ],
    ids=["quoted-console", "nested-quote", "quoted-python", "quote-mark-inside-body"],
)
def test_y5_fence_inside_a_block_quote_is_read(repo: Repo, body: str, rule: str) -> None:
    assert rules(failures(repo, minimal(repo, body))) == [rule]


@pytest.mark.parametrize(
    "body",
    [
        "> MEASURED: `python -m pytest -q` gave:\n>\n> ```console\n> 3 passed\n> ```",
        "The test reads:\n\n> ```python\n> def test_read_file_refuses_dotdot():\n> ```",
    ],
    ids=["labelled-quoted-console", "quoted-real-code"],
)
def test_y5_labelled_or_real_quoted_fence_passes(repo: Repo, body: str) -> None:
    assert failures(repo, minimal(repo, body)) == []


# Z2: a fence in a block quote ends where the quote ends (CommonMark), so it cannot swallow the rest
# of the review.


@pytest.mark.parametrize(
    "body",
    [
        "REPORTED: SE 16 saw:\n\n> ```console\n> 3 passed\n\nREPORTED: more prose here.",
        "REPORTED: SE 16 saw:\n\n> > ```console\n> > 3 passed\n> back to one level.",
    ],
    ids=["quote-ends", "quote-gets-shallower"],
)
def test_z2_quoted_fence_ends_with_its_block_quote(repo: Repo, body: str) -> None:
    assert failures(repo, minimal(repo, body)) == []


def test_z2_unlabelled_quoted_fence_that_the_quote_ends_still_fails_e7(repo: Repo) -> None:
    body = "Gates:\n\n> ```console\n> 3 passed\n\nREPORTED: more prose here."
    assert rules(failures(repo, minimal(repo, body))) == ["E7"]


# Q1 (owner's choice, 2026-12-30): a suggestion fence whose body claims a run needs a label in the
# sentence before it; a suggestion fence of code only does not.


@pytest.mark.parametrize(
    "body",
    [
        "Gates on the tip:\n\n```suggestion\n3890 passed, 8 skipped\n```",
        "Fix:\n\n```suggestion\n# all tests pass now\nreturn sandbox.read(path)\n```",
        "Gates:\n\n```suggestion\n3890 pa\u200bssed\n```",
        "Fix:\n\n```suggestion\n// the suite is green again\nreturn sandbox.read(path);\n```",
        "Fix:\n\n```suggestion\nreturn sandbox.read(path)  # exit code 0 on the tip\n```",
    ],
    ids=["run-record", "claim-in-a-comment", "folded-body", "slash-comment", "record-after-code"],
)
def test_q1_suggestion_fence_that_claims_a_run_needs_a_label(repo: Repo, body: str) -> None:
    assert rules(failures(repo, minimal(repo, body))) == ["E7"]


@pytest.mark.parametrize(
    "body",
    [
        "UNVERIFIED: after this the suite reads:\n\n```suggestion\n3890 passed\n```",
        "Fix:\n\n```suggestion\nif not passed_guard(path):\n    raise ValueError\n```",
        'Try this:\n\n```suggestion\nif not ok:\n    pytest.fail("bad input")\n```',
        "Try this:\n\n```suggestion\nerrors = check(paths)\n```",
        "Try this:\n\n```suggestion\nx = compute(1)\n```",
    ],
    ids=["labelled", "code-only", "pytest-fail-code", "errors-check-code", "plain-code"],
)
def test_q1_labelled_or_code_only_suggestion_fence_passes(repo: Repo, body: str) -> None:
    assert failures(repo, minimal(repo, body)) == []


# Z3 (owner's choice, 2026-12-30): each code line of a suggestion fence is read on its own for a
# run record, so a number that ends one line and a result word that starts the next are no count.


@pytest.mark.parametrize(
    "body",
    [
        "Try this:\n\n```suggestion\nretries = 3\nerrors = collect(paths)\n```",
        "Try this:\n\n```suggestion\nlimit = 2\npassed = run(limit)\n```",
    ],
    ids=["count-then-errors", "count-then-passed"],
)
def test_z3_suggestion_code_lines_are_read_one_at_a_time(repo: Repo, body: str) -> None:
    assert failures(repo, minimal(repo, body)) == []


def test_z3_run_record_on_a_later_code_line_still_fails_e7(repo: Repo) -> None:
    body = "Gates on the tip:\n\n```suggestion\nx = compute(1)\n3890 passed, 8 skipped\n```"
    assert rules(failures(repo, minimal(repo, body))) == ["E7"]


def test_w2_output_fence_on_the_first_line_fails_e7(repo: Repo) -> None:
    assert rules(failures(repo, "```console\nok\n```\n" + repo.good())) == ["E7"]


# X1 (owner's choice, 2026-12-30): a shell fence also holds command output, so it needs a label in
# the sentence before it like any output fence; only a suggestion fence does not.


@pytest.mark.parametrize("info", ["shell", "sh", "bash", "powershell", "pwsh", "ps1", "cmd"])
def test_x1_shell_fence_without_a_label_before_it_fails_e7(repo: Repo, info: str) -> None:
    body = f"Gates:\n\n```{info}\n$ python -m pytest\n313 passed\n```"
    assert rules(failures(repo, minimal(repo, body))) == ["E7"]


@pytest.mark.parametrize(
    "body",
    [
        "MEASURED: `python -m pytest -q` gave:\n\n```console\n3 passed\n```",
        "REPORTED: SE 16 saw:\n\n```text\n3 passed\n```",
        "UNVERIFIED: run this:\n\n```powershell\npython -m pytest\n```",
        "- UNVERIFIED: the log should read:\n  ```text\n  ok\n  ```",
    ],
    ids=["measured", "reported", "labelled-shell-fence", "list-item"],
)
def test_w2_labelled_output_fence_or_shell_fence_passes(repo: Repo, body: str) -> None:
    assert failures(repo, minimal(repo, body)) == []


# --------------------------------------------------------------------------- E8 labels


@pytest.mark.parametrize("label", ["VERIFIED", "CONFIRMED", "PROVEN", "TESTED"])
def test_e8_label_outside_the_four_fails(repo: Repo, label: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{label}: the docs match.\n")) == ["E8"]


# X4 (owner's choice, 2026-12-30): E8 reads the line folded as E7 does.


@pytest.mark.parametrize(
    "label",
    [
        "\uff36\uff25\uff32\uff29\uff26\uff29\uff25\uff24",
        "V\u0415RIFI\u0415D",
        "VERI\u200bFIED",
    ],
    ids=["fullwidth", "cyrillic-e", "zero-width"],
)
def test_x4_disguised_label_outside_the_four_fails_e8(repo: Repo, label: str) -> None:
    assert rules(failures(repo, repo.good() + f"\n{label}: it holds.\n")) == ["E8"]


# --------------------------------------------------------------------------- E9 QA line


@pytest.mark.parametrize(
    "qa",
    [
        "QA: 3 findings (0/0/1/1) - 0 reproduced - not tested: Linux",
        "QA: 2 findings (1/0/1/1) - 0 reproduced - not tested: Linux",
        "QA: 2 findings (0/0/0/1) - 0 reproduced - not tested: Linux",
        "QA: 2 findings (0/0/1/0) - 0 reproduced - not tested: Linux",
        "QA: 2 findings (0/0/1/1) - 5 reproduced - not tested: Linux",
        "QA: two findings",
    ],
)
def test_e9_qa_line_that_does_not_match_the_findings_fails(repo: Repo, qa: str) -> None:
    text = repo.good().replace(
        "QA: 2 findings (0/0/1/1) - 0 reproduced - not tested: Linux", qa
    )
    assert rules(failures(repo, text)) == ["E9"]


def test_e9_blocker_counts_as_critical_or_high(repo: Repo) -> None:
    text = repo.good().replace("- [MAJOR]", "- [BLOCKER]")
    for qa in ("(1/0/0/1)", "(0/1/0/1)"):
        assert failures(repo, text.replace("(0/0/1/1)", qa)) == [], qa


def test_e9_missing_qa_line_fails(repo: Repo) -> None:
    text = repo.good().replace("QA: 2 findings (0/0/1/1) - 0 reproduced - not tested: Linux", "")
    assert rules(failures(repo, text)) == ["E9"]


def git_launches(repo: Repo, text: str, monkeypatch: pytest.MonkeyPatch) -> int:
    """How many git processes one check of ``text`` starts."""
    calls: list[str] = []
    real = cre.Git.run

    def counting(
        self: cre.Git, *args: str, stdin: bytes = b"", ok: tuple[int, ...] = (0,)
    ) -> bytes:
        calls.append(args[0])
        return real(self, *args, stdin=stdin, ok=ok)

    with monkeypatch.context() as patch:
        patch.setattr(cre.Git, "run", counting)
        failures(repo, text)
    return len(calls)


def test_f6_git_launches_do_not_grow_with_distinct_bogus_citations(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    def review(count: int) -> str:
        return repo.good() + "".join(f"\nSee `pkg/bogus_{n}.py:1`.\n" for n in range(count))

    assert git_launches(repo, review(40), monkeypatch) == git_launches(repo, review(5), monkeypatch)


def test_f6_git_launches_do_not_grow_with_distinct_named_paths(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    def review(count: int) -> str:
        return repo.good() + "".join(f"\nAlso `pkg/named_{n}.py`.\n" for n in range(count))

    assert git_launches(repo, review(40), monkeypatch) == git_launches(repo, review(5), monkeypatch)


def test_f6_git_launches_do_not_grow_with_distinct_real_files(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = minimal(repo, "See `old.txt:1`.")
    three = minimal(repo, "See `old.txt:1`, `tests/test_tools.py:2` and `pkg/tools.py:3`.")
    assert failures(repo, three) == []
    assert git_launches(repo, three, monkeypatch) == git_launches(repo, one, monkeypatch)


# --------------------------------------------------------------------------- untrusted input


def test_empty_review_fails_e1_and_e9(repo: Repo) -> None:
    assert rules(failures(repo, "")) == ["E1", "E9"]


def test_crlf_review_passes(repo: Repo) -> None:
    assert failures(repo, repo.good().replace("\n", "\r\n")) == []


def test_bom_and_lone_cr_review_passes(repo: Repo) -> None:
    assert failures(repo, "\ufeff" + repo.good().replace("\n", "\r")) == []


def test_huge_review_is_refused_with_exit_2(repo: Repo, tmp_path: Path) -> None:
    review = tmp_path / "review.md"
    review.write_bytes(repo.good().encode() + b"x" * cre.MAX_REVIEW_BYTES)
    done = run_cli(repo, review, "--range", repo.span)
    assert done.returncode == 2
    assert done.stdout == ""
    assert "larger than" in done.stderr


def test_invalid_utf8_review_is_refused_with_exit_2(repo: Repo, tmp_path: Path) -> None:
    review = tmp_path / "review.md"
    review.write_bytes(repo.good().encode() + b"\nAlso `bad\xffname`.\n")
    done = run_cli(repo, review, "--range", repo.span)
    assert (done.returncode, done.stdout) == (2, "")
    assert "UTF-8" in done.stderr


def test_odd_unicode_is_shown_as_question_marks(repo: Repo, tmp_path: Path) -> None:
    text = repo.good().replace("`pkg/tools.py:5`", "`pkg/tools\u200b.py:5` \u202e")
    review = tmp_path / "review.md"
    review.write_text(text, encoding="utf-8")
    done = run_cli(repo, review, "--range", repo.span)
    assert done.returncode == 1
    assert done.stdout.isascii()
    assert "tools?.py" in done.stdout
    assert "path form refused (unprintable)" in done.stdout


def test_output_lines_are_bounded_and_capped(repo: Repo, tmp_path: Path) -> None:
    long_path = "a/" * 3000 + "x.py:1"
    many = "".join(f"\nSee `missing_name_{n}`.\n" for n in range(cre.MAX_LINES + 20))
    review = tmp_path / "review.md"
    review.write_text(repo.good() + f"\n`{long_path}`\n" + many, encoding="utf-8")
    done = run_cli(repo, review, "--range", repo.span)
    lines = done.stdout.splitlines()
    assert done.returncode == 1
    assert len(lines) == cre.MAX_LINES + 1
    assert lines[-1].startswith("... and ")
    assert max(len(line) for line in lines) <= cre.MAX_SHOWN + 40


def test_show_replaces_control_and_format_characters() -> None:
    assert cre.show("a\x00b\x1bc\u200bd\u202ee\tf") == "a?b?c?d?e?f"
    assert cre.show("x" * (cre.MAX_SHOWN + 50)).endswith("...")
    assert cre.show("\u0e01").isascii()


def git_bytes(root: Path, *args: str, stdin: bytes = b"") -> bytes:
    assert GIT is not None, "git is required for this test and was not found on PATH"
    done = subprocess.run(  # noqa: S603 - controlled argv; shell=False
        [GIT, "-C", str(root), *IDENTITY, *args],
        input=stdin,
        capture_output=True,
        env=clean_env(),
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, f"git {args[0]} failed: {done.returncode}"
    return done.stdout


def test_f5_changed_file_name_that_is_not_utf8_exits_2(fresh: Repo, tmp_path: Path) -> None:
    blob = git_bytes(fresh.root, "hash-object", "-w", "--stdin", stdin=b"x\n").strip()
    listing = git_bytes(fresh.root, "ls-tree", fresh.head)
    entry = b"100644 blob " + blob + b"\tbad\xff.txt\n"
    tree = git_bytes(fresh.root, "mktree", stdin=listing + entry)
    bad = git_bytes(fresh.root, "commit-tree", tree.strip().decode(), "-p", fresh.head, "-m", "bad")
    review = tmp_path / "review.md"
    review.write_text(fresh.good(), encoding="utf-8")
    done = run_cli(fresh, review, "--range", f"{fresh.head}..{bad.strip().decode()}")
    assert (done.returncode, done.stdout) == (2, "")
    assert done.stderr == "check_review_evidence: a changed file name is not UTF-8\n"


# --------------------------------------------------------------------------- usage errors


@pytest.mark.parametrize(
    ("span", "reason"),
    [
        ("--all..HEAD", "malformed"),
        ("a b..HEAD", "malformed"),
        ("nope..HEAD", "does not name a commit"),
        ("HEAD", "joined by"),
        ("HEAD...HEAD~1", "joined by"),
    ],
)
def test_bad_range_exits_2_without_echoing_it(
    repo: Repo, tmp_path: Path, span: str, reason: str
) -> None:
    review = tmp_path / "review.md"
    review.write_text(repo.good(), encoding="utf-8")
    done = run_cli(repo, review, f"--range={span}")
    assert done.returncode == 2
    assert done.stdout == ""
    assert reason in done.stderr
    assert span not in done.stderr


def test_missing_review_file_exits_2(repo: Repo, tmp_path: Path) -> None:
    done = run_cli(repo, tmp_path / "absent.md", "--range", repo.span)
    assert (done.returncode, done.stdout) == (2, "")
