# Review evidence rules

**Status:** proposed by SAE 07 on 2026-12-28 at the owner's request ("a rule set and a script that
checks the evidence in an AI code review against the real git diff"). The owner chose this folder
(Q1 = A) and OmniAgent only (Q2 = A). It is not wired into a hook or CI: running it is advice until
someone wires it in (see "What it does not prove").

These rules add to [`AGENTS.md`](../../AGENTS.md) section 4 (the review standard and its four
severity tags) and section 8 (the four evidence labels and the `QA:` line). They do not restate
them. Each rule below is **enforced** by `scripts/check_review_evidence.py` or marked **advice
only**.

```
python scripts/check_review_evidence.py REVIEW.md --range BASE..HEAD [--root PATH]
python scripts/check_review_evidence.py REVIEW.md --commit SHA      # SHA against its first parent
```

Exit 0: every enforced rule holds. Exit 1: one line per failed claim, `line N: E<k> <why>:
"<snippet>"`, cut at 50 lines, each line at most about 200 characters, ASCII only, control and
format characters shown as `?`. Exit 2: a usage, input or git error (the review is over 256 KiB,
not UTF-8, unreadable, names more than 500 distinct SHAs, paths, identifiers, test ids or hex words, the
range changes a file whose name is not UTF-8, or the range does not name two commits). The name cap refuses the whole review; it never skips a name.

The checker reads git objects at BASE and HEAD only (`git cat-file`, `git grep` on a commit,
`git rev-list`), never the work tree, and runs git with every `GIT_*` variable removed. It has no
network and no model, and it never executes or evaluates review text. It prints no file content.

## How to write a review the checker can read

- A **finding** is a line that starts with `[BLOCKER]`, `[MAJOR]`, `[MINOR]` or `[QUESTION]`,
  optionally after quote marks (`>`), a heading mark (`#` to `######`), a list marker (`-`, `*`,
  `+`, `1.`, `1)`) and bold (`**`), in that order, and optionally followed by a colon. It stays a
  finding whatever follows the colon, even a URL, and when a link is glued to it (E2). A finding runs
  until the next finding, a heading, the `QA:` line, or a blank line followed by a line indented no
  deeper than the tag.
- A **citation** is `path:line` or `path:start-end` (an optional `:column` is ignored), written as
  a whole inline code span (`` `tools.py:42` ``) or as a bare word that looks like a path (it holds
  a `/` or a known extension such as `.py`, `.md`, `.toml`). Paths are repository-relative with
  `/`.
- A **claim unit** is a paragraph or a list item: a prose line and the prose lines that follow it, joined
  with spaces, so a claim may wrap. A unit ends at a blank line, a fence or the `QA:` line, and a new one
  starts at a heading, a list item, a finding tag, a line that starts with an evidence label, and a line
  that starts with `Fix:` (each after optional quote marks, list marker and bold). Each `QA:` line
  is a claim unit of its own, so its free text (`not tested: ...`) is read too. A label covers its
  own sentence only (E7); give each run claim its own label.
- Quote code from the diff in a **fenced block**. A fence inside a block quote is a fence too: its
  opening line is read without its `>` marks, and each of its lines without at most as many `>`
  marks as the opening line has. It ends at its closing line, or at the first line with fewer `>`
  marks than the opening line (where its block quote ends), which is then read as usual. A fence whose info word is `suggestion` holds
  proposed code; `console`, `output`, `text`, `log`, `shell`, `sh`, `bash`, `powershell`, `pwsh`,
  `ps1` or `cmd` hold command output. Neither kind is checked as a quote. Every output fence (all of
  these except `suggestion`) needs a label in the sentence right before it (E7), and so does a
  `suggestion` fence whose body claims a run. A line that is only `...`
  marks an elision. In a `diff` block, `-` lines are matched against BASE and `+` lines against HEAD.
- A **SHA** is a word of 7 to 40 lowercase hex characters with at least one digit and one letter,
  not joined by `-` to another word (so no UUID part). A word of 7 to 12 characters (the lengths git
  prints) is a SHA wherever it stands, unless the word right before it is a not-SHA word. A longer
  word is a SHA only in a SHA context: it is a whole inline span, or it touches `..` (a range such
  as `0bad1dea5..HEAD`), or one of the two words before it on its line is `commit`, `commits`,
  `SHA`, `SHAs`, `head`, `base`, `tip`, `parent`, `at`, `onto`, `review`, `reviewed` or ends in
  `-review`; and it is not one when either of those two words is a not-SHA word. The not-SHA words
  are `sha256`, `sha-256`, `sha512`, `sha-512`, `hash`, `hashes`, `digest`, `uuid`, `session` and
  `id`, except `id` right after `commit`. A 64-character sha256 is never a SHA. Any other hex word
  is prose and is not checked. Write a hash prefix right after `sha256` or `hash`.
- Put file paths, branch names, functions and test ids in inline code spans; an inline span with a
  space in it is read as prose or a command, never as a name.

## The rules

| Id | Rule | Enforced? |
| --- | --- | --- |
| E1 | The review names the HEAD commit it reviewed: some mixed hex word of 7 to 40 characters, in prose or a span and after any word, resolves to HEAD. | Enforced |
| E2 | A line-start tag candidate is an ASCII-letter-leading word of 2 to 16 characters using ASCII letters, `_` or `-` after the first letter; digits are not part of the candidate, so `[P1]` and `[SEV1]` are outside this rule. The four section 4 tags are recognized case-insensitively and must match exactly. The other severity words `CRIT`, `CRITICAL`, `HIGH`, `MEDIUM`, `MED`, `LOW`, `NIT`, `NITPICK`, `BLOCKING`, `SEVERE`, `IMPORTANT`, `TRIVIAL`, `WARNING`, `WARN`, `ERROR` and `INFO` fail E2 even after a heading mark or when glued to a Markdown link. A known severity glued to a Markdown link is still a tag. For an unknown candidate word, a heading mark or an immediate `[` or `(` link suffix is an exception. A task checkbox is not a tag candidate. A known severity word (the four tags and the other severity words) is always a tag, never a link-reference definition, so a definition-shaped finding such as `- [MINOR]: Typo` still needs a citation. For an unknown candidate word, a link-reference definition is an exception when its suffix is `:` plus horizontal whitespace, one `<...>` or non-space destination, an optional title in double quotes, single quotes or parentheses, then end of line; trailing prose is not a title and does not make a definition. | Enforced |
| E3 | Every `[BLOCKER]`, `[MAJOR]` and `[MINOR]` finding carries at least one citation. `[QUESTION]` may carry none. | Enforced |
| E4 | Every citation anywhere in the review names a file at HEAD or BASE, and its lines exist in that file at HEAD or at BASE (a line the diff removed is at BASE). `..` and `.` segments, absolute paths, drive letters, UNC paths, backslashes and colons in the path are refused before git is asked. | Enforced |
| E5 | Every fenced block that is not a `suggestion` or an output block appears line by line (indentation and trailing spaces ignored, `...` lines skipped, in order) in one file at HEAD or BASE, taken from the files the range changes and the files the review cites. | Enforced |
| E6 | Every SHA (a hex word in a SHA context, above) resolves to exactly one object, and a commit is in the history of HEAD or BASE. Every path in an inline span is a file or directory at HEAD or BASE, or a branch or tag. Every identifier in an inline span (`name`, `name()`, `mod.name`) occurs as a whole word in the tree at HEAD or BASE. A test id `path::name` names a test that occurs in that file. | Enforced |
| E7 | Each sentence of a claim unit (below) that claims a run result carries one of the four section 8 labels in that sentence; one label does not cover the next sentence. A sentence ends at a stop (`.`, `!`, `?`, U+2026, U+3002, U+FF0E, U+FF01 or U+FF1F), then any closing marks (`)`, `]`, `"`, `'`, U+2019, U+201D, `*` or `_`), then a space or the end, outside inline spans and not when the word that ends at the stop, without any opening marks (`(`, `[`, `"`, `'`, U+2018, U+201C, `*` or `_`) before it, is `e.g.`, `i.e.`, `etc.`, `vs.`, `cf.` or `no.`; a `;` does not end it. E7 fails closed: a sentence claims a run result in any tense, mood or wording, and no word makes it a proposal. A sentence claims one when it holds `ran`, `reran`, `re-ran` or `executed`; a number followed by a run result word; an explicit exit status: `exit`, `exits`, `exited`, `return`, `returns` or `returned`, then an optional `with`, then `code` or `status`, then `N` with an optional `=` or `:` before it, or `exit=N` or `exit: N`, `exited N` or `exited with N`, `returncode N` (an optional `=` or `:` before `N`), or `rc=N` or `rc: N` (spaces allowed around `=` and `:`); or a run result word (`pass`, `passes`, `passed`, `passing`, `fail`, `fails`, `failed`, `failing`, `failure`, `failures`, `error`, `errors`, `green`, `red`, `clean`, `succeed`, `succeeds`, `succeeded` or `succeeding`), a short exit status (`exit`, `exits`, `returned` or `returns`, then an optional `exit` or `with`, then `N`) or a run tense (`rerun`, `reruns`, `rerunning`, `re-run`, `re-runs`, `re-running`, `running`, or `run` right after `have`, `has`, `had`, `was`, `were`, `been`, `being` or `'ve`, with a straight or curly apostrophe) anywhere in a sentence that holds a test noun (`test`, `tests`, `gate`, `gates`, `suite`, `suites`, `check`, `checks`, `ruff`, `mypy`, `pytest`, `build`, `builds`, `CI`, `run`, `runs`, `rerun`, `reruns`, `re-run`, `re-runs`, `lint`, `linter`, `linters`, `hook`, `hooks`, `pre-commit`, `pipeline`, `pipelines`, `workflow`, `workflows`, `job`, `jobs`, `type checker` or `type checkers`, the last two also with a hyphen; `checker` alone is not one), or whose sentence right before it in the same claim unit holds one. A run word, a count, a status or a test noun inside an inline span counts like one outside it. Every word matches in any case, after invisible characters are dropped (Unicode category Cf, such as a zero-width space or a soft hyphen, and the other Default_Ignorable_Code_Point characters U+034F, U+115F, U+1160, U+17B4, U+17B5, U+180B to U+180F, U+2065, U+3164, U+FE00 to U+FE0F, U+FFA0, U+FFF0 to U+FFF8 and U+E0000 to U+E0FFF) and the sentence is NFKC-normalized (so fullwidth letters match), and `N` is a whole number, optionally negative. Each letter that looks Latin is read as that Latin letter, both before and after NFKC: Cyrillic `А` as `A`, `В` as `B`, `Е` as `E`, `Ѕ` as `S`, `І` as `I`, `Ј` as `J`, `К` as `K`, `М` as `M`, `Н` as `H`, `О` as `O`, `Р` as `P`, `С` as `C`, `Т` as `T`, `Х` as `X`, `У` as `Y`, `Ү` as `Y`, `Ԛ` as `Q`, `Ԝ` as `W`, `Ӏ` as `I`, `а` as `a`, `е` as `e`, `ѕ` as `s`, `і` as `i`, `ј` as `j`, `о` as `o`, `р` as `p`, `с` as `c`, `у` as `y`, `х` as `x`, `ү` as `y`, `һ` as `h`, `ԁ` as `d`, `ԛ` as `q`, `ԝ` as `w`, `ѵ` as `v`, `ӏ` as `l`; Greek `Α` as `A`, `Β` as `B`, `Ε` as `E`, `Ζ` as `Z`, `Η` as `H`, `Ι` as `I`, `Κ` as `K`, `Μ` as `M`, `Ν` as `N`, `Ο` as `O`, `Ρ` as `P`, `Τ` as `T`, `Υ` as `Y`, `Χ` as `X`, `Ϲ` as `C`, `α` as `a`, `ι` as `i`, `κ` as `k`, `ν` as `v`, `ο` as `o`, `ρ` as `p`, `υ` as `u`, `ϲ` as `c`, `ϳ` as `j`; Armenian `ս` as `u`, `օ` as `o`, `հ` as `h`; Latin `ɡ` as `g`, `ɑ` as `a`. Labels are read from the text as written, so a label written with look-alike or fullwidth letters is not a label. A `Fix:` unit is read like any other unit. A label inside an inline span is a name, and a fenced block is not prose. Write a proposal with a label (`UNVERIFIED: the tests should pass after this.`). A sentence labelled `MEASURED` or `RECORDED` carries a `command` in an inline span and its output: text after `->` (or an arrow) in that sentence, or an output fence on the next non-blank line after the unit. Every `console`, `output`, `text`, `log`, `shell`, `sh`, `bash`, `powershell`, `pwsh`, `ps1` or `cmd` fence, whatever it holds, needs one of the four labels in the last sentence of the claim unit on the last non-blank line before it; a fence with no prose line right before it fails. A `suggestion` fence that claims a run needs a label the same way; one that claims no run does not. Its comment lines (those that start with `#` or `//` after optional spaces), joined with spaces and folded, are read under the rules above; its other lines, each read on its own and folded, claim a run only with a run record: `ran`, `reran`, `re-ran` or `executed`, a number followed by a run result word, or an explicit exit status. So ordinary code such as `pytest.fail(...)` or `errors = check(paths)` is no claim. E7 is reported at the fence line. | Enforced |
| E8 | No other evidence label is used outside inline spans: `VERIFIED`, `CONFIRMED`, `PROVEN`, `TESTED`, `VALIDATED`, `CHECKED` fail. E8 reads each line folded as E7 reads a sentence (invisible characters dropped, NFKC, look-alike letters read as Latin), so a fullwidth, look-alike or invisibly split `VERIFIED` fails too. A label word inside backticks is a name, for E7 and E8 alike. | Enforced |
| E9 | The review has a `QA: <n> findings (C/H/M/L) - <n> reproduced` line; the last one counts. `n` is the number of BLOCKER, MAJOR and MINOR findings, `C + H` the BLOCKERs, `M` the MAJORs, `L` the MINORs, and `reproduced` is at most `n`. | Enforced |
| E10 | Every code fence is closed, so an open fence cannot hide the rest of the review from E1 to E9. | Enforced |
| A1 | A finding states the impact and a concrete fix; a security finding names the actor (section 4). | Advice only |
| A2 | The severity is honest. The checker counts tags; it cannot judge them. | Advice only |
| A3 | A `MEASURED` result is true. The checker sees that a command and its output are written down; only re-running the command shows that the output is real. A second reader re-runs it. | Advice only |
| A4 | Code quoted in an inline span with spaces is in the diff. Quote more than a name in a fenced block, where E5 checks it. | Advice only |
| A5 | The finding is correct. Every citation can exist and the reasoning can still be wrong. | Advice only |

## Should a finding cite a changed file?

The SE second read (2026-12-28) asked whether E3 should need at least one citation inside the
files the range changes. SAE 07 recommends **no, not as an enforced rule**; it stays under A5.

- **What it would catch:** a finding that cites a real but unrelated line only to satisfy E3.
- **What it would cost:** true findings about what a diff misses would fail, because they cite
  files the range does not touch by nature: an unchanged caller the change breaks, a test or a
  document that should have changed and did not, a contract the change contradicts. Each would need
  an extra citation of some changed line, which adds noise, not evidence.
- **A cheaper option, if the owner wants one later:** require that the review as a whole cites at
  least one changed file, which catches a review of the wrong range. That is a behaviour change and
  needs the owner's word.

## What it does not prove

- It proves that cited lines, quoted code and named things **exist** at the reviewed commits. It
  does not prove that a finding is right, that a severity is honest or that a measured output is
  real (A2, A3, A5).
- It reads only what it can parse. A path in prose without a span or an extension, a SHA that is
  all digits or all letters or not in a SHA context, a run claim worded outside the E7 lists (for
  example "the tests are OK", "all tests work" or "the checker is happy"), and a quote in a `text` or
  `suggestion` fence are not checked.
- A run record split over two code lines of a `suggestion` fence (for example `3890` on one line
  and `passed` on the next) is no claim, because each code line is read on its own.
- A letter that looks Latin but is not in the E7 look-alike table (for example a Cherokee letter,
  or an Armenian letter other than the three listed) is not read as Latin, so it can still hide a
  run word or a test noun.
- An identifier that occurs anywhere in the tree passes E6, even when the review puts it in the
  wrong file. Only a test id ties a name to one file.
- E5 searches at most 200 files, each at most 4 MiB, and only the files the range changes or the
  review cites; a quote from any other file fails.
- File paths with spaces cannot be cited.
- It is not run by any hook or CI job, so it enforces nothing until someone runs it. The Codex
  review bot's PR comments can be checked by saving one as a file and running the script on it.
