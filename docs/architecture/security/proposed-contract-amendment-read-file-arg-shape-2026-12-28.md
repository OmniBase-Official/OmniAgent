# Proposed contract amendment: one closed word for the shape of each `read_file` argument

**Status: PROPOSED. Not applied.** The owner approves, edits or declines. Nothing edits
`agentic-mvp-contract-2026-11-03.md` until then, and nothing in the code changes until the owner has ruled. The owner
answered "A" to drafting it in the SAE chair's chat on 2026-12-28. This draft authorizes no probe, cohort, model run,
commit or push.

**Owner's ruling (2026-12-28, PM ruling 272).** Approved in principle, with answer A to every question in (h). The contract text is not edited and no code changes until the owner applies the amendment.

**Revision 2 (2026-12-28).** Three review nits are fixed:
1. a case-only variant gets its own word, `exact_but_case`, so the set has 13 words;
2. the length cap runs before parsing, as rule 2;
3. precedence over the paths a turn names is stated as path-major, with two worked examples.

**Read at integration `3788894`** (2026-12-28), from the main checkout, read-only. Evidence labels: MEASURED (I ran
or read it here), RECORDED (an earlier dated run), REPORTED (someone else's claim, not re-run), UNVERIFIED (says what
would settle it). Sections (a) to (h) are written to be publishable. The last section, "Local evidence", is not; it
must be removed before this text goes under `docs/architecture/security/`.

## Why

When `read_file` is refused as `refused_missing` or `refused_path`, the record says how the call ended but not how
the model wrote the path. The contract forbids storing raw tool arguments (§2 logging table; §3 "Do not store ...").
So a run whose reads fail cannot tell these causes apart:
- the model dropped the leading folder;
- it copied a `path:N` tail from `search_text` output (`tools.py:964` prints `shown:number: text`);
- it added a stray line number (` N`, the only tail the existing hint handles, `tools.py:749`);
- it wrote an absolute, walking or hidden form;
- it named some other file.

Each needs a different fix, so the fix cannot be chosen yet. This amendment records one content-free word per
`read_file` call, so that the next run can tell those causes apart without storing the argument.

## (a) The text, before and after

**Contract §3 "Reproducibility record", sixth bullet.**

> **Before:** - tool names, sanitized status/result categories, step count, and execution status;
>
> **After:** - tool names, sanitized status/result categories, step count, and execution status; and, for each
> `read_file` call, one closed word for how its path argument relates to the paths its turn names, computed
> lexically and in memory, never from the file system. The word is the whole record of the argument: the argument,
> any path, its length and any hash of it are never stored;

**Contract §3 "Reproducibility record", the paragraph that begins "Do not store".** It is unchanged. Its words
"raw tool arguments" are not in it (they are in the §2 logging table), and the bullet above states that the word
is not an argument. No other paragraph changes. In particular, the §2 table row "File contents, raw observations, raw
tool arguments, ..." keeps "Never persist".

**Amendment record to append after that paragraph, if approved:**

> **Amendment record, <date> (owner-approved; PM ruling <n>).** The sixth bullet of the list above originally read:
> *"tool names, sanitized status/result categories, step count, and execution status;"*. Each `read_file` call now
> also records one word from a closed set, `read_file_arg_shape`, defined in [the proposed
> amendment](proposed-contract-amendment-read-file-arg-shape-<date>.md). The word is computed lexically from the
> argument and the paths the turn names. It never reads, resolves or probes the file system. The argument, any path,
> its length and any hash of it are never stored. Records of this kind are schema version 3. Runs recorded before
> this amendment keep their own schema version and are reported with the reporter frozen for that version, run from
> their own snapshot trees; later runs are compared with them descriptively only. This relaxes nothing: the §2
> table row on raw tool arguments is unchanged. Everything else in this section is unchanged. This amendment
> authorizes no probe, cohort, model run, commit or push.

## (b) The closed words

**Inputs (all known to the harness, none known to the agent):**
- `A`: the `path` value of a `read_file` call. It is obtained from the step's action input by the same pure parser
  the dispatcher uses (`tools.parse_tool_args`, `tools.py:512`; `read_file`'s bare field is `path`,
  `tools.py:1542`). That parser does no I/O.
- `P`: the paths the turn names, in this order: the turn's `subject` (`_turn_tasks`,
  `scripts/grounding_cohort.py:1514`), then the `subject` of each of the task's `intermediate_facts` (`Lookup`,
  `:253`), duplicates dropped.
- `F`: the one folder of the turn's subject (`_task_dir`, `:384`; fixtures are flat).

**Normalization `N(A)`** mirrors the sandbox's own first step (`sandbox.py:196`, `.strip().strip("\"'")`) and adds
only separator handling:
1. strip whitespace (Python `str.strip()`), then strip `"` and `'` from both ends;
2. replace every `\` with `/`;
3. remove leading `./` repeatedly;
4. collapse runs of `/` into one, except a leading `//`;
5. remove one trailing `/`.

There is no Unicode normalization and no resolution of `..`. Case is compared exactly everywhere except in rule 6,
which folds ASCII letters only. A full-width solidus, a full-width colon, non-ASCII digits, a no-break space or a
zero-width character is therefore not a separator, digit or space. Such an argument lands in `other`.

**The words, in precedence order: the first rule that matches wins.** `D` is 1 to 9 ASCII digits. "Tail" means
`:D` or `:D:` (the colon tail), or one or two groups of `[ \t]+-?D` (the space tail, the same grammar as
`tools.py:749`). `lower(x)` maps ASCII `A`-`Z` to `a`-`z` and leaves every other character as it is.

| # | word | rule |
| --- | --- | --- |
| 1 | `not_read_file` | the call's tool is not `read_file` (keeps the list aligned with `tools`) |
| 2 | `other` | the raw action input is longer than 1,024 code points. This is checked before parsing and before any other work, like rule B's cap |
| 3 | `no_path` | the parser raised, or `N(A)` is empty |
| 4 | `escape_or_hidden` | `N(A)` starts with `/` or `~`; or it starts with a drive letter and `:`; or it contains a NUL; or a segment is `..`; or a segment starts with `.` |
| 5 | `exact` | `N(A) == p` |
| 6 | `exact_but_case` | `N(A) != p` and `lower(N(A)) == lower(p)` |
| 7 | `colon_tail` | `N(A)` is `p` followed by a colon tail |
| 8 | `space_tail` | `N(A)` is `p` followed by a space tail |
| 9 | `folder_dropped` | `p` has a folder part and `N(A)` is `p`'s basename |
| 10 | `dropped_with_tail` | `p` has a folder part and `N(A)` is `p`'s basename followed by either tail |
| 11 | `extra_prefix` | `N(A)` ends with `/` + `p` and is longer than `p` |
| 12 | `subject_folder` | `N(A) == F`, and the turn's subject names a file in `F` (when the subject is the folder itself, rule 5 already matched) |
| 13 | `other_in_folder` | `N(A)` is `F/x`, where `x` is not empty and has no `/` |
| 14 | `other` | anything else (the catch-all) |

Rules 2 and 14 give the same word, so the closed set has **13 words**. A leading `//` (UNC) is caught by rule 4's
leading `/`. A path like `folder/../folder/file` is `escape_or_hidden` even though the sandbox would read it. The
ending recorded next to it then says `ok`, and the pair tells the truth.

**Precedence over `P` is path-major.** Rules 1 to 4 do not depend on `p` and are tried once. Rules 5 to 11 are then
tried path by path: for the first `p` in `P`, rules 5 to 11 in order; if none matches, the same rules for the second
`p`; and so on. The first `p` with any match decides the word. Rules 12 to 14 are tried only when no `p` matched.
The turn's subject is always first in `P`, so a form of the turn's own file outranks an exact match with an
intermediate-fact file.
- **Worked example 1:**
  - the turn's subject is `notes/b.txt` and an intermediate-fact subject is the folder `b.txt` (a subject may name
    a folder alone, `_task_dir`);
  - the argument is `b.txt`;
  - for the first `p`, `notes/b.txt`, rules 5 to 8 fail and rule 9 matches, because `b.txt` is the basename;
  - the word is **`folder_dropped`**, although the argument is exactly the second `p`. Rule 5 is never tried
    against the second `p`.
- **Worked example 2:**
  - the turn's subject is `notes/a.txt`, an intermediate-fact subject is `notes/b.txt`, and the argument is
    `notes/b.txt:3`;
  - for the first `p`, rules 5 to 11 all fail; for the second `p`, rule 7 matches;
  - the word is **`colon_tail`**. It is not `other_in_folder`, because rules 12 and 13 are reached only when no `p`
    matched.

**Why case gets its own word (review nit 1).**
- The cost of folding case into `other`: on Windows the sandbox resolves through a case-insensitive file system, so
  `Notes/B.txt` reads the file named `notes/b.txt`. The record would then show (`other`, `ok`), which hides a
  near-exact form behind the catch-all. On a case-sensitive system the same argument ends `refused_missing`, and
  the pair (`exact_but_case`, `refused_missing`) states the cause directly.
- The fold is ASCII-only on purpose. Full Unicode `casefold()` maps look-alikes onto ASCII: the Kelvin sign K
  (U+212A) folds to `k`, and `ß` folds to `ss`. Such an argument would be called a case variant, although the file
  system does not treat it as one.
- Rule 6 is still lexical, a string comparison with `p`, and calls nothing.

**Rejected candidates:**
- `other_file_in_workspace`, and `directory` computed by resolution. Both can only be decided by asking the file
  system whether something exists, which is the existence oracle of (c). Their lexical replacements are
  `other_in_folder` and `subject_folder`.
- `outside_or_refused_path`. "Refused" is the sandbox's verdict, and the existing `tool_ending` already records it.
  The lexical part is `escape_or_hidden`.

**Where it is computed.** It is computed in the harness, in `_run_trial` (`scripts/grounding_cohort.py:1579`), from
each step's action input while the trace is in memory, next to the line that builds `endings` (`:1621`). The agent
never computes it, because it does not know `P`. The action input is dropped once the word exists, as it is today.

## (c) Privacy

- **What the record holds:** one word per call, and nothing else about the argument. It holds no argument, no path,
  no length and no hash. A hash of a path drawn from a small fixture namespace can be reversed by trying every
  candidate, so storing one would be storing the argument. The words are ASCII and pass the existing record text
  check (`scripts/eval_records.py:238`).
- **No file content.** No rule reads a file. The inputs are `A`, which the model wrote, and `P` and `F`, which the
  task fixes.
- **No existence oracle.** The word is a pure function of `(A, P, F)` and calls nothing that touches the file system:
  no `exists`, `is_file`, `stat`, `open`, `resolve` or sandbox method. Two calls with the same argument in two
  workspaces, one where the file exists and one where it does not, get the same word. So the word carries no bit
  about existence. What the reader learns about existence comes from the call's own `tool_ending`, which is
  recorded today.
  - **The pair (word, ending)** says no more than the ending alone already does for that call. For example,
    `other_in_folder` with `ok` says that the model read some other file in the task folder. `ok` alone already
    says that a file was read, and the record never says which file.
  - **The sandbox's own merge is kept.** Denied, hidden and credential-named files share `refused_path`
    (`sandbox.py`, the comment at the denied check), and this amendment does not split that word. Rule 4 is
    lexical, so a hidden-looking argument gets `escape_or_hidden` whether or not such a file exists.
- **The words that could have been an oracle**, and how the definition avoids it: `other_file_in_workspace` and a
  resolved `directory`. Both are rejected above. `subject_folder` is safe because it compares strings with the
  task's own folder name. It never checks that a folder is there. `exact_but_case` is safe for the same reason. It
  compares the argument with `p` after an ASCII-only case fold and never asks the file system whether a file of that
  spelling exists. Whether the file system treats the two spellings as one file shows only in the call's own ending
  (`ok` on a case-insensitive system, `refused_missing` on a case-sensitive one).
- **No sealed answer.** `P` holds paths the task already names; it is not the answer key. The word says how the
  model's argument relates to those paths, never what the paths are. A record reader with task ids can already see
  the task definitions, so the word reveals nothing new about them.

## (d) Where it lives (the SE's files; every function named here was opened at `3788894`)

**`scripts/eval_records.py`.**
- `SCHEMA_VERSION` 2 to 3 (`:47`); `SUPPORTED_SCHEMA_VERSIONS` adds 3 (`:49`).
- `EVALUATION_TRIAL_KEYS_V3 = EVALUATION_TRIAL_KEYS_V2 | {"read_file_arg_shape"}` next to `:147`.
- A new `READ_FILE_ARG_SHAPES` frozenset of the 13 words, next to `TOOL_ENDINGS` (`:153`).
- `_SCHEMA_TABLES[3]` (`:182`), with version 2's statuses and stop reasons.
- `_check_read_file_arg_shape`, modelled on `_check_tool_ending` (`:679`). It checks for a list of `tools`'s length,
  with every item a word from the set, and `not_read_file` exactly where `tools[i] != "read_file"`.
- `check_evaluation_trial` (`:692`) calls it when the table has the key. `_manifest` (`:934`) already writes
  `SCHEMA_VERSION`.

**`scripts/grounding_cohort.py`.**
- A new pure function `read_file_arg_shape(action_input: str | None, paths: tuple[str, ...], folder: str) -> str`.
- A new `Observed.read_file_arg_shape: tuple[str, ...] | None = None` (`class Observed`, `:1035`). `None` is read
  fail closed: `not_read_file` where the tool is not `read_file`, `other` where it is, as `_validated_endings` does
  for endings (`:948`).
- `_run_trial` (`:1579`) fills it per turn with that turn's `P` and `F`.
- `_validated_observation` (`:875`) checks it.
- `trial_record` (`:1133`) emits it.
- `protocol_sha256` (`:1066`) is **unchanged** (see (e)).

**`scripts/cohort_report.py`.**
- `SCHEMA_VERSION_READ` 2 to 3 (`:182`), with the one-line refusal text for other versions.
- `Trial` (`:402`) and `trial_from_line` (`:458`) parse the new list.
- New lines below `_ending_count_lines` (`:1156`), descriptive only:
  - `read_file calls by argument shape: exact n, colon_tail n, ...` (all 13 words, zero counts shown);
  - one line per non-zero `tool_ending` of `read_file`, giving its shape counts (the cross table).
- **No new gate, no trigger, no interval, no denominator.** No threshold for these words was frozen before any run.
  Choosing one now would be choosing it after seeing results (§3 "Scoring and reporting").

**Tests:** `tests/test_eval_records_v2.py` (or a new `test_eval_records_v3.py`), `tests/test_grounding_cohort.py`,
`tests/test_cohort_records.py`, `tests/test_cohort_report.py`, and a new `tests/test_read_file_arg_shape.py`.
`tests/test_read_file_path_forms.py` stays as it is: the dispatcher's behaviour does not change.

**No change** to `tools.py`, `sandbox.py`, `agent.py` or any prompt or tool text. The model sees exactly what it
sees today.

## (e) Comparability

- **Runs 1 and 2: not comparable.** They ran under the earlier stop rule (`STOP_RULE_VERSION`, `:604`, enters the
  protocol hash), schema version 1 and the frozen reporter of that version. Nothing here changes that.
- **Run 3 and any run before this amendment: comparable descriptively only, and never word for word.**
  - Those runs recorded no argument. No word can be computed for their calls after the fact, and no word from a
    later run says anything about how an earlier call was written. A count of shapes in a later run is evidence about
    that run's calls only.
  - The record schema (3 against 2) and the reporter (v3 against v2) differ, so the reports are not produced by the
    same code.
  - Even with the same commit for everything the model sees, the same model digest, runtime pin, fixture hash and
    protocol hash, the model's choices are not known to repeat between runs. "The same setup" is a reason to read the
    endings side by side, never a proof that the same arguments were written.
- **The protocol hash should not change.** It hashes how the trials are asked (`protocol_sha256`, `:1066`: prompts,
  tasks, allowlists, limits, stop rule). This amendment changes only what is recorded about a call, never what the
  model is asked or allowed. An unchanged hash is how a reader shows that the model-facing protocol stayed the
  same, and the manifest's `schema_version` marks the record change. If the owner wants the record format inside the
  hash anyway, that is question 2.
- **A tool-hint change** (alternative C below) would change what the model sees. A run after it is comparable with
  nothing before it, and it would also change the protocol hash only if the hint text entered it, which today it
  does not (UNVERIFIED that no other hash covers tool text: settle by reading every caller of `protocol_sha256`).

## (f) The SE's test plan

**Write first, each failing on today's code for the stated reason:**
1. `test_read_file_arg_shape.py`: a table of `(action input, P, F) -> word` with at least one row per word. It also
   holds the precedence conflicts:
   - `F/file:3`: `colon_tail`, not `other_in_folder`;
   - `file:3` where `p` has a folder: `dropped_with_tail`;
   - `F` where the subject is `F` itself: `exact`;
   - `F/../F/file`: `escape_or_hidden`;
   - a second `p` from `intermediate_facts`: `exact`;
   - `Notes/B.txt` for `notes/b.txt`: `exact_but_case`; `NOTES/b.txt:3`: `other` (rule 6 folds case for the exact
     form only, and the tails compare exactly);
   - worked examples 1 and 2 of (b): `folder_dropped` and `colon_tail`;
   - a 1,025-code-point input that is invalid JSON: `other`, not `no_path` (the cap runs before the parser).
2. **No-I/O guard.** With `Path.exists`, `Path.is_file`, `Path.stat`, `os.stat`, `open`, `Workspace.resolve` and
   `Workspace.read_text` patched to raise, every row of test 1 still returns its word.
3. **Schema v3, in `eval_records`:**
   - a v3 trial without the key is refused;
   - a word outside the set is refused;
   - a list of another length than `tools` is refused;
   - `not_read_file` at a `read_file` position, or a shape word at a non-`read_file` position, is refused;
   - a v2 run and a v1 run are still read against their own tables.
4. **Harness, with a fake model:**
   - a trial whose `read_file` argument carries a canary token gives a record whose serialized bytes and
     `trials.jsonl` line contain neither the token nor the argument;
   - the list is aligned with `tools` across follow-up turns;
   - `Observed` without the field is read fail closed.
5. **Reporter:**
   - a v3 run is read, and a v2 run gets the one-line refusal;
   - the new count lines appear with zero counts shown;
   - the report of an existing v3 fixture is byte-identical outside the new lines, so no gate, metric or trigger
     moved.

**Mutation targets** (one guard at a time, AGENTS 5.1 and 5.2: saved copy, hash, mutate, specific red, restore,
hash again):
- each of rules 3 to 13: delete the rule, and the row of test 1 for that word goes red, naming that word;
- the precedence: swap rules 7 and 13, and the `F/file:3` row goes red; make rules 5 to 11 rule-major instead of path-major, and worked example 1 goes red;
- the cap: remove rule 2, and the 1,025-code-point row goes red; move it after parsing, and a 1,025-code-point input that is invalid JSON gives `no_path` instead of `other` and goes red;
- normalization steps 1 to 5, one at a time;
- the no-I/O guard: add an `exists()` call to the function, and test 2 goes red;
- the closed-set check in `_check_read_file_arg_shape`: let any string through, and test 3's "word outside the set"
  goes red;
- the alignment check: test 3's length and position rows go red;
- the harness privacy guard: make `_run_trial` put the action input itself in `Observed`, with the eval_records
  check bypassed in that test so that only the harness guard is under test. Test 4's canary assertion goes red.

**Boundary cases for test 1:**
- empty input, whitespace only, `None`, `{}` and `{"path": ""}`;
- CRLF and LF before, after and inside the path;
- quotes and backticks;
- Unicode look-alikes: U+FF0F full-width solidus, U+FF1A full-width colon, U+2215 division slash, Arabic-Indic
  digits, U+00A0 as the tail separator, U+200B inside, U+202E, a combining mark on the basename;
- drive letters `C:\x`, `C:x` and `c:/x`;
- UNC `\\server\share` and `//server/share`;
- `..` at the start, in the middle and at the end;
- an absolute `/F/file`, `~/F/file` and `.hidden/x`;
- a case-only difference (`exact_but_case`), and the Kelvin sign U+212A or `ß` in place of an ASCII letter (`other`, because the fold is ASCII-only);
- `p:0`, `p:-1`, `p:3:5`, `p 3 4`, `p 3 4 5`;
- arguments of 1,024 and 1,025 code points, and one of 100,000;
- a JSON object input and a bare input.

## (g) Alternatives and a recommendation

| | option | what it settles | cost |
| --- | --- | --- | --- |
| A | **This amendment (13 words)** | tells the forms apart: case-only variant, dropped folder, colon tail, space tail, both together, extra prefix, escape or hidden, other file in the folder | schema v3, harness and reporter slices, about five test files; a new run is needed before it says anything |
| B | Two words only, `exact` or `not_exact` | whether the model wrote the path the task names, nothing about how it went wrong | same schema bump and almost the same test work, much less information; a later split needs schema v4 |
| C | Change the tool hint first (`:N` tails, a dropped folder) | nothing about the cause; it may hide the symptom | changes the model-facing tool, so the next run is comparable with nothing before it. A "did you mean" for a dropped folder means searching the workspace for a basename, which is a new existence-revealing path the hint rules (`_error_with_hint` docstring, `tools.py:775`) avoid today |
| D | Record nothing; review by property only how each prompt names its path | whether prompts name paths from the workspace root, a cause on the task side | no code; touches sealed prompts (booleans only), says nothing about what the model wrote |
| E | Store a hash of the argument | everything | rejected: a path from a small fixture namespace is reversible by trial, so this stores the argument, against §2 |

**Recommendation: A, with D in parallel if the owner wants a task-side check now, and C only after a run under A
shows which form dominates.** A is the only option that answers the question without storing the argument or
changing what the model sees. B costs nearly as much and answers less. C changes the system before the cause is
known.

## (h) Questions for the owner (each option names who would carry it out)

1. **The word set.**
   - A: approve the 13 words as written. The SE implements; the SAE chair second-reads.
   - B: approve two words only, `exact` and `not_exact`. The SE implements.
   - C: decline; record nothing. No code; the AIE chair runs the property-only review (option D) on your word.
2. **The protocol hash.**
   - A: unchanged, as proposed. The SE leaves `protocol_sha256` alone.
   - B: add a record-format marker to it. The SE implements; every later run differs in hash from run 3.
3. **The reporter.**
   - A: reporter v3 reads schema 3 only; schema 2 runs stay with the frozen v2 reporter. The SE implements.
   - B: reporter v3 reads both 2 and 3. The SE implements; the v2 code path stays inside the new reporter.
4. **Publishing this draft.**
   - A: PM 10 screens it, removes the local evidence section, and publishes it as a proposed amendment under
     `docs/architecture/security/`. A push needs your word.
   - B: keep it local.
5. **A tool-hint change.**
   - A: wait for a run under this amendment. No action now.
   - B: change the hint now. The SE implements, and the next run is comparable with nothing before it.

## What this draft does not establish

- That the 13 words separate every form a model writes. The catch-all `other` may stay large; only a run can show
  that (UNVERIFIED).
- That multi-step tasks' intermediate-fact subjects always sit in the turn's folder. `F` is taken from the turn
  subject only (UNVERIFIED: settle by reading the frozen task definitions' `_task_folder` checks, not the bank).
- Whether any other hash or freeze covers tool text (see (e)).
- Any code: nothing was written, run or mutation-checked for this draft.
