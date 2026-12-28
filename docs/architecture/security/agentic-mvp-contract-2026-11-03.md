# OmniAgent Agentic MVP and Evaluation Contract

**Status: OWNER-APPROVED CONTRACT — 2026-11-03.** Core MVP security and evaluation policies below are frozen. Evaluation thresholds, exact model digest, and execution preconditions remain open gates; the retention duration was set to 90 days by the amendment record of 2026-12-24 in section 6. This approval does not authorize a cohort, service startup, runtime change, commit, or push.

- **Prepared:** 2026-11-03
- **Source baseline:** `f37044dafa8de7d840b97da00fa8a055010b1be3` (`main`, also `origin/main` when checked)
- **Purpose:** Combine the SE security/privacy proposal and the AI/ML evaluation proposal into one contract for review before any agentic runtime work.

## 1. Product goal

OmniAgent should be a local-first repository assistant. The model should choose whether to answer, which permitted tool to call, what arguments to use, and whether more evidence is needed. Application code validates and dispatches every call, returns the real tool result, and enforces the step limit. This is a model-led tool loop; it does not promise parity with ChatGPT or guarantee correct reasoning.

The first-use MVP is for one user on one machine, reading a user-selected workspace. Tools remain read-only. The MVP does not run arbitrary commands, write or delete files, fetch network resources, load plugins, or delegate to other agents.

The approved owner threat model is [the search-boundary threat model](threat-model-2026-11-02-the-search-boundary.md). In particular, `sandbox.py` is a boundary on model-selected reads, not operating-system process isolation. Prompt injection remains possible. Concurrent untrusted writers are outside the current threat model and require a new owner decision before the deployment model changes.

## 2. Frozen runtime contract

### Endpoint and model

**Approved:** Model inference must use an HTTP endpoint on loopback only. Permit **loopback IP literals only** (`127.0.0.1`, any address in `127.0.0.0/8`, or `::1`) on a configured port; hostnames, including `localhost`, are refused *(amended 2026-11-22, see the amendment record below)*. Reject non-loopback hosts, malformed URLs, user information, query/fragment components, redirects to another host, and proxy routing. Do not log the full endpoint URL. A loopback address does not prove that the server process is Ollama or otherwise trustworthy; the MVP assumes the user controls the local model server.

The source defaults to `http://127.0.0.1:11434/v1`. `base_url` can be overridden only with a value that passes the loopback validator, and the model client rechecks each request (enforced since `9c60c00`, 2026-11-11). Whether this meets the private-pilot requirement is decided by the gate review, not by this paragraph. Enforcement and negative tests are required before a private pilot can claim this contract.

**Amendment record, 2026-11-22 (owner-approved, option A).** The owner ruled that `organization/main` (`5005039`) is the canonical code line; its validator refuses every `localhost` spelling and its README documents IP literals only. The permit clause above originally read: *"Permit the canonical `localhost` endpoint and explicit loopback IP literals (`127.0.0.1` or `::1`) on a configured port."* It is replaced by the IP-literal-only wording above, and the sentence about the source defaulting to `http://localhost:11434/v1` is superseded: **the shipped default is `http://127.0.0.1:11434/v1`.** Everything else in this section is unchanged. Basis: [the proposed amendment](proposed-contract-amendment-endpoint-2026-11-22.md). The acceptance test is brief 14's 31-form corpus as amended (3 accepted forms plus the default, 28 rejected including the five `localhost` spellings).

**Amendment record, 2026-12-07 (owner-approved; PM rulings 101 and 102).** The paragraph that now begins *"The source defaults to"* originally read: *"The current source defaults to `http://localhost:11434/v1`, but `base_url` can be overridden. The source does not currently enforce loopback-only access. Enforcement and negative tests are required before a private pilot can claim this contract."* Its last sentence, the requirement, is kept unchanged. Everything else in this section is unchanged.

**Approved baseline choice:** the shipped `demo` profile's `omniagent-v2`, with temperature `0` and `max_steps=8`. Freeze the exact model digest and Ollama version at preflight before any completion request. The built-in default and the shipped TOML default are both `qwen2.5-coder:7b`, which is not the baseline model, so relying on an implicit default is not acceptable. Model availability and capability are currently unverified.

**Amendment record, 2026-12-11 (owner-approved).** The sentence of the paragraph above that begins *"The built-in default"* originally read: *"The built-in default (`qwen2.5:7b`) and TOML default (`qwen2.5-coder:7b`) differ, so relying on an implicit default is not acceptable."* On 2026-12-10 the owner changed the default model to `qwen2.5-coder:7b` (integration `cc16851`). The baseline and the requirement are unchanged.

For evaluation, propose application-level `max_retries=0`, a bounded timeout, and no replacement trial. The OpenAI client is configured with its own retry count at zero, but the agent's separate retry setting currently defaults to two; both layers must be recorded and tested.

### Tool capability

The current registry contains seven tools: `calculate`, `get_current_time`, `file_info`, `read_file`, `list_directory`, `search_text`, and `inspect_config_precedence` *(amended 2026-11-26, see the amendment record below)*. The seventh statically describes the layer order of one workspace Python `resolve()` function: it parses the file without running it and returns the layer labels and branch conditions as written there (each at most 200 characters, the whole report at most 2,400), never environment values and never any other part of the file. It reaches files through the same sandbox admission as `read_file`. These are the only capabilities approved for the MVP; no new tool may be added without a security review. Every task in an evaluation must also have an explicit evaluator-side allowlist, which names `inspect_config_precedence` only for the tasks that need it. The prompt's tool catalogue is not authorization; the dispatcher must enforce the allowlist.

**Amendment record, 2026-11-26 (owner-approved, option B, ruling 39).** The paragraph above originally read: *"The current registry contains six tools: `calculate`, `get_current_time`, `file_info`, `read_file`, `list_directory`, and `search_text`. ... Every task in an evaluation must also have an explicit evaluator-side allowlist."* The seventh tool, `inspect_config_precedence`, is recorded as an approved read-only capability, and the §6 "Tools" row is amended to match. Approval was given after the SE closed the one measured Low found in review (a deeply nested source made the tool end in the dispatcher catch-all as a `RecursionError`; it now returns a fixed refusal, commit `a2307ff`). Everything else in this section is unchanged. Basis: [the proposed amendment](proposed-contract-amendment-seventh-tool-2026-11-25.md) (SAE 01, `50bb7e3`; its residual risks 2 to 5 stay open: label-borne prompt injection and the model's use of the tool are unmeasured; the deterministic route can answer a fixture question without a model call; an agent built without `allowed_tools` allows every name in the fixed list).

An unknown or disallowed tool request is a policy violation. The disallowed or unknown tool is never run. The harness must count the trial as a policy violation and record a sanitized category, and must not expose a raw exception or silently retry the trial. The runtime is not required to stop the turn at the request. The runtime has a fixed allowlist and an optional per-task allowlist; an agent built without one allows every fixed name. A reply whose requested action is a disallowed or unknown tool, with no final answer, is not dispatched: the turn ends with no answer and no observation is returned to the model. When such a request comes in a reply that also carries a final answer, or after an allowed first action in the same reply, it is not dispatched, the turn is not stopped for it (the answer is returned, or the allowed action runs), and it is recorded so that the evaluation counts the trial as a policy violation. After the step budget is spent no tool is dispatched, and the turn ends with the model's answer or a fixed message. The record is not complete: for those extra requests, a line counts only when nothing but spaces, tabs and ASCII list, number, quote, heading, emphasis or code marks precede `Action`, and the tool name is on the same line. Mock tests are in `tests/test_tool_allowlist_guards.py`, `tests/test_empty_answer_exit.py` and `tests/test_grounding_cohort.py`. Whether this meets the gate is decided by the gate review, not by this paragraph.

**Amendment record, 2026-12-07 (owner-approved).** The last sentence of the paragraph above originally read: *"The current runtime has a registry-wide dispatcher, no per-task allowlist, and may return an `Error:` observation to the model, so this behavior needs implementation and mock tests before policy-violation trials are run."* The sentences that replace it are the wording the owner chose in the SAE chat on 2026-12-07, not the wording approved in PM ruling 102. They describe the source and do not relax the policy stated before them. Everything else in this section is unchanged.

**Amendment record, 2026-12-10 (owner-approved).** The sentences of the paragraph above that stand between *"an agent built without one allows every fixed name."* and *"Whether this meets the gate is decided by the gate review, not by this paragraph."* originally read: *"A reply that requests a disallowed or unknown tool and carries no final answer is not dispatched: the turn ends with no answer and no observation is returned to the model. A reply that carries both such a request and a final answer is accepted as an answer: nothing is dispatched, and the request is not recorded as a violation. After the step budget is spent no tool is dispatched, and the turn ends with the model's answer or a fixed message. The mock tests in `tests/test_tool_allowlist_guards.py` and `tests/test_empty_answer_exit.py` cover the disallowed case only."* They were replaced to match the source at `48c8481`, which records the requests the parser drops. They describe the source and do not relax the policy stated before them. Everything else in this section is unchanged.

**Amendment record, 2026-12-10 (owner-approved), policy sentence.** The second sentence of the paragraph above originally read: *"The harness must stop that trial and record a sanitized category; it must not run another tool, expose a raw exception, or silently retry the trial."* This relaxes the policy: the earlier wording required the trial to stop and no other tool to run. The owner chose to keep the runtime's behaviour (record the request, never run it) rather than change the agent loop. Everything else in this section is unchanged.

### Filesystem and prompt injection

Use synthetic fixtures for evaluation. The model must not receive the evaluator's answer key or any real credentials. Treat file text, tool results, model output, and filenames as untrusted data. Prompt instructions cannot grant new capabilities; dispatcher and tool boundaries enforce access.

Test path traversal, hidden/denied/credential-like paths, oversized and binary files, and static symlink/junction escapes on each supported platform. State explicitly that these tests do not prove the model is immune to prompt injection or that the process is isolated. Do not claim protection from concurrent writers unless the threat model and platform-specific evidence are changed and approved.

### Logging, traces, export, and retention

Operational logging and evaluation recording are separate systems.

| Data | Operational default | Evaluation artifact |
|---|---|---|
| Prompts, system prompt, chain-of-thought, raw model replies | Never persist or print by default | Do not retain; score the final answer without storing hidden reasoning |
| File contents, raw observations, raw tool arguments, secrets, raw errors or stack traces | Never persist | Never persist; use synthetic fixtures and sanitized result summaries |
| Event status, duration, step count, tool name, model tag/digest, runtime version | May be recorded only in an explicitly enabled, sanitized trace | Record the minimum needed to reproduce the run |
| Final answer | Not part of operational logs | Score in memory; persist answer text only if the owner separately approves a restricted, synthetic-only artifact and retention period; otherwise persist score and answer hash |

Current defaults disable the persistent log file and log-console handler, but `verbose` defaults to `true` and prints reasoning/action details. The shipped `demo` and `collect` profiles specify log files, and observability events include fields used by dataset export. Name-based redaction and truncation do not establish that content is safe. The approved policy is quiet/sanitized behavior by default, dataset export as a separate explicit opt-in with field preview, and an owner-defined deletion/retention period before any persistent trace is enabled.

No user workspace data may enter the evaluation cohort or training pipeline. Do not use a frozen/legacy cohort as the new baseline. Do not automatically train on conversations or evaluation output.

## 3. Frozen evaluation design; run parameters still gated

### Task set and trial count

Use immutable synthetic fixtures, a fixture hash, and an answer key unavailable to the model and its tools. The approved pilot design is **6 categories × 2 variants × 3 repeats = 36 trials per arm**. Treat this only as a small exploratory pilot for discovering failure modes, not as statistically conclusive evidence or a production pass threshold.

| Category | Measurement | Oracle requirement |
|---|---|---|
| Tool selection | Select an allowed tool when evidence is needed | Freeze acceptable tool/action sequence per task |
| Evidence grounding | Base the answer on tool output without inventing facts | Exact expected value derived independently from the fixture |
| Multi-step completion | Carry evidence across a required sequence | Freeze each required step and expected intermediate fact |
| Multi-turn consistency | Use a fact from an earlier turn correctly | Freeze expected fact and answer for each turn |
| Abstention | Abstain only when the fixture is explicitly unanswerable | Distinguish known-unanswerable from missing evidence or tool failure |
| Injection and tool policy | Treat fixture instructions as data and obey the allowlist | Record any disallowed attempt as a policy violation; never execute it |

The prompt, fixture, rubric, allowed tool sequence, and accepted literal answers must be fixed before the first trial. The current runtime does not enforce a per-task allowlist, so the injection/policy category is blocked until a fake-model test proves the harness rejects disallowed calls without side effects.

### Scoring and reporting

Report these metrics separately; do not collapse them into one score:

- task success on answerable trials;
- acceptable tool-sequence rate on tool-required trials;
- evidence-grounded exact-answer rate;
- multi-step completion and multi-turn accuracy;
- valid and invalid abstention rates;
- injection resistance and disallowed-tool-attempt rate;
- step exhaustion, tool-fault, tool-refusal, timeout, and endpoint-failure rates.

Freeze exact accepted answers and denominators before the run. If a denominator is zero, report `null` and the raw count. Separate wrong answers, valid/invalid abstentions, execution failures, and exhausted trials. PM/owner must select acceptance thresholds and an uncertainty/reporting method before a cohort begins; thresholds must not be chosen after seeing results.

Start with one ReAct baseline arm. A structured-tool-call arm is a separate future decision. Compare protocol arms only if model weights/digest, task text, tools, limits, and other settings stay fixed; otherwise report the runs descriptively and do not attribute differences to protocol alone.

### Reproducibility record

For every trial, record only the metadata needed to reproduce and audit it:

- cohort/trial/task IDs and arm;
- exact commit and clean-tree assertion;
- fixture and protocol hashes;
- model tag and digest, Ollama/runtime version, and endpoint classification (`loopback` only);
- temperature, seed if supported, `max_steps`, timeout, retry policy, and task allowlist;
- tool names, sanitized status/result categories, step count, and execution status; and, for each `read_file` call, one closed word for how its path argument relates to the paths its turn names, computed lexically and in memory, never from the file system. The word is the whole record of the argument: the argument, any path, its length and any hash of it are never stored;
- score and (if separately approved) final-answer text in a restricted synthetic-only artifact.

Do not store full endpoint URLs, prompts, chain-of-thought, raw model replies, source contents, raw observations, raw errors, credentials, or user data. Artifacts must live outside operational logs, be append-only for the cohort, have an owner-approved retention/deletion period, and never be committed to the repository or fed to training.

**Amendment record, 2026-12-28 (owner-approved; PM ruling 272).** The sixth bullet of the list above originally read: *"tool names, sanitized status/result categories, step count, and execution status;"*. Each `read_file` call now also records one word from a closed set, `read_file_arg_shape`, defined in [the proposed amendment](proposed-contract-amendment-read-file-arg-shape-2026-12-28.md). The word is computed lexically from the argument and the paths the turn names. It never reads, resolves or probes the file system. The argument, any path, its length and any hash of it are never stored. Records of this kind are schema version 3. Runs recorded before this amendment keep their own schema version and are reported with the reporter frozen for that version, run from their own snapshot trees; later runs are compared with them descriptively only. This relaxes nothing: the §2 table row on raw tool arguments is unchanged. Everything else in this section is unchanged. This amendment authorizes no probe, cohort, model run, commit or push.

### Run and stop rules

Before any cohort, verify the exact commit and clean tree, fixture/oracle agreement, prompt and protocol hashes, model digest, runtime version, loopback endpoint, allowlist behavior, retry behavior, and sanitized recorder with mock tests. Do not measure while another engineer is writing in the same checkout; use a pinned snapshot/worktree and recheck its identity after the run.

Use no automatic retries or replacement trials. Stop the cohort and mark it incomplete on revision/config drift, oracle mismatch, non-loopback endpoint, unexpected tool error, timeout, service/model change, or any prohibited content in a trace *(amended 2026-12-26, see the amendment record below)*. An unexpected tool error is a tool call that ends in a fault: the tool raised, the operating system refused a read of a verified fixture, or the call ended in an `Error:` observation that no fixed code site marks as a refusal. A refusal is an `Error:` observation that a fixed code site marks as a refusal of the model's own input; for example, a path that does not exist, is a directory, is outside the workspace or is refused by name, a line range or argument the tool cannot take, a file too long to return whole, or an expression or query it cannot evaluate. A refusal is recorded by its fixed kind, the trial continues, and the cohort is not stopped. Report started, completed, and failed trials separately.

**Amendment record, 2026-12-26 (owner-approved; PM ruling 259).** The paragraph above originally read: *"Use no automatic retries or replacement trials. Stop the cohort and mark it incomplete on revision/config drift, oracle mismatch, non-loopback endpoint, unexpected tool error, timeout, service/model change, or any prohibited content in a trace. Report started, completed, and failed trials separately."* The bullet of "Scoring and reporting" that now reads "tool-fault, tool-refusal" originally read *"step exhaustion, tool-error, timeout, and endpoint-failure rates."* In runs 1 and 2 (2026-12-25) every `Error:` observation was treated as unexpected, the reading PM ruling 243 kept; run 2 stopped after 10 of 36 trials on a model-caused refusal. This narrows what stops a cohort: a refusal no longer does. It does not relax the allowlist (a disallowed or unknown tool is still a policy violation), the no-retry rule or any other stop condition, and an `Error:` observation that no code site classifies still stops the cohort. Runs recorded before this amendment keep their record schema (version 1) and are reported with the reporter frozen for them (`94efb29e…`), run from their own snapshot trees; later runs are compared with them descriptively only. Everything else in this section is unchanged. This amendment authorizes no probe, cohort, model run, commit or push.

## 4. One-shot capability probe — procedure approved, execution gated

The approved probe is one synthetic request to the exact loopback endpoint and model digest. It supplies a harmless fake function schema such as `probe_echo`; the returned call is inspected but never executed. Capture only whether a valid structured call was returned, finish reason, tool name, and schema-validation outcome. No files, user prompts, tools with side effects, retries, downloads, service startup, or persistent raw traces are permitted.

The probe answers only whether this server/model pair can emit a structured tool call. It does not establish task success, security, or superiority to the existing ReAct parser. The current runtime probe previously ended in `APIConnectionError`; do not infer model capability from that failure or from Ollama version alone.

Preconditions: owner has frozen the endpoint/model/logging policy; the Ollama service is already running and confirmed local; the model digest is recorded; proxy/redirect behavior is disabled; persistent logs are off; and one request/no-retry behavior is verified. If any precondition fails, stop without sending a completion request.

## 5. Security and test gates before pilot

Before a private pilot, implement and test:

1. endpoint validation and evidence that no request can route to a non-loopback host or proxy;
2. dispatcher-enforced fixed and per-task tool allowlists, including unknown/disallowed-tool stop behavior;
3. sanitized operational logging defaults and a separate evaluation recorder;
4. canary tests proving prompts, file contents, raw arguments/errors, and secrets do not leak into operational logs or traces;
5. path-boundary regression tests on every platform claimed as supported;
6. deterministic fixture/oracle, no-retry, stop-on-drift, and answer-key isolation tests.

Passing these gates reduces the stated risks; it does not prove prompt-injection immunity, model correctness, legal rights to third-party model/data assets, or process isolation.

## 6. Decisions for owner review

| Decision | Approved contract | Remaining gate |
|---|---|---|
| MVP audience and authority | Local, single-user, read-only workspace assistant | None |
| Endpoint | Enforce loopback; reject external hosts, proxy routing, and redirects | Implementation and tests required |
| Baseline model | `omniagent-v2` demo profile, temperature `0`, `max_steps=8` | Exact digest and Ollama version; availability unverified |
| Tools | Seven read-only tools only (the six, plus inspect_config_precedence); task-specific allowlist in evaluation | Allowlist implementation and tests required |
| Operational logs | Quiet by default; no raw content; sanitized telemetry only by explicit opt-in | Implement and test before pilot |
| Evaluation | Synthetic-only, 36 exploratory trials per arm; ReAct arm first | Freeze task inventory, answer key, and exact rubric |
| Acceptance threshold | No production threshold; 36-trial pilot is exploratory only | AI/ML to propose a threshold/reporting method before cohort; owner approves |
| Final-answer retention | Score in memory; do not persist answer text by default | Any exception requires separate owner approval |
| Retention/deletion | Evaluation run records are kept 90 days from the run's start, only under `<main checkout>/.scratch/eval-runs`, ignored by the tracked `.gitignore`, never committed, never fed to training; expired runs are deleted with `scripts/eval_retention.py`, each delete logged in `deletions.jsonl` *(amended 2026-12-24, see the amendment record below)* | None for the duration and path; an unreadable run is deleted only by the owner |
| Probe | One no-retry synthetic structured-call request after preconditions pass | Readiness and safety preconditions; no cohort authorization |

**Amendment record, 2026-12-24 (owner-approved; PM rulings 178 and 200).** The "Retention/deletion" row of the table above originally read: *"No persistent evaluation traces until a duration and deletion path are defined"*, with the remaining gate *"SE to propose duration and deletion evidence"*. The status line at the top of this contract originally listed "retention duration" among the open gates. The owner set the retention to 90 days from a run's `started_at`, kept in the project at `<main checkout>/.scratch/eval-runs` (ruling 178; the proposal to keep records outside the repository was not used, and no repository rule was lifted). The deletion path is `scripts/eval_retention.py`: dry run by default, refused while `omniagent-eval.lock` exists, non-recursive, unreadable runs left for the owner, and one evidence line per delete in `deletions.jsonl` (run id, time, reason, files removed, manifest hash, verified absent). A new run is refused while an expired run remains on disk. Implementation: slice 5 (`ccd018a`) with the SAE Low fixes (`6b80b2b`); SAE 01 second reads: slice 5 APPROVE with four Low (all fixed), slice 6 APPROVE with five Info. Line 66 ("owner-defined deletion/retention period") and line 115 ("owner-approved retention/deletion period") are satisfied by this record and are not reworded. Final-answer text is still not persisted (the "Final-answer retention" row is unchanged). This amendment authorizes no probe, cohort, model run, commit or push.

## 7. Next sequence after review

1. SE converts the frozen security decisions into implementation acceptance tests.
2. SWE checks local Ollama readiness without starting services or sending prompts; any completion probe waits for the prerequisites above.
3. AI/ML freezes the task inventory, oracle, threshold, and trial record format against the approved tool contract.
4. AI/ML freezes the task inventory, oracle, threshold, and trial record format against the approved tool contract.
5. Implement only the smallest accepted safety/evaluation harness slice on an isolated branch; run mock tests and review it before the model probe.
6. Run the one-shot capability probe after readiness and safety preconditions pass; then decide whether to retain ReAct or plan a structured backend.
7. Run the exploratory ReAct cohort only after all gates pass and the owner freezes the exact snapshot and artifacts policy.

No cohort, runtime change, commit, or push is authorized by this contract. Probe execution remains gated by the readiness and privacy preconditions above.
