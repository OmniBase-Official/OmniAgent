# OmniAgent

**A local-only ReAct agent in plain Python. No agent framework, no cloud API, nothing leaves your machine.**

![License: MIT](https://img.shields.io/badge/license-MIT-blue)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![Status: pre-release 0.1.0](https://img.shields.io/badge/status-pre--release%200.1.0-orange)

OmniAgent talks to a model running on your own computer through [Ollama](https://ollama.com), using the `openai`
client library pointed at a loopback address (`http://127.0.0.1:11434/v1`). There is no LangChain and no LlamaIndex.
Most "agent" tutorials hide the interesting part behind a framework; OmniAgent keeps the loop in plain sight so you can
read it, break it, and change it.

[Quick start](#quick-start) · [How it works](#how-the-loop-works) · [Tools](#tools) · [Security model](#the-filesystem-boundary) ·
[Usage](#usage) · [Documentation](#documentation) · [Contributing](#contributing)

## Highlights

- **A loop you can read.** The ReAct engine (prompt, completion calls, output parsing, tool dispatch, memory) lives in
  [`agent.py`](agent.py). A hard stop on `Observation:` stops a small model from inventing a tool's output.
- **Seven read-only tools.** `calculate`, `get_current_time`, `read_file`, `list_directory`, `search_text`, `file_info`
  and `inspect_config_precedence`. Arguments are validated by pydantic before a tool runs, and a bad call comes back as
  an Observation the model can act on.
- **A filesystem boundary.** File tools work inside one workspace. Paths are resolved and must stay inside it; hidden
  files and credential-named files are refused ([`sandbox.py`](sandbox.py)).
- **Loopback only.** Only loopback IP addresses are accepted as the model endpoint; hostnames are refused.
- **No persistent run logs.** Diagnostics stay in memory unless you stream them to stderr.
- **One settings layer.** One documented precedence, and `--print-config` names the layer each value came from.
- **Three gates, no model needed.** `ruff`, `mypy` in strict mode and `pytest`; a scripted fake client stands in for
  Ollama, so the suite runs without a model server.

### What it is not

OmniAgent is pre-release software (version 0.1.0) for one user on one machine. Its sandbox limits what a model-chosen
path can read; it is **not** process isolation. It does not claim immunity to prompt injection or that a small model's
answers are correct. See [SECURITY.md](SECURITY.md) and the
[security and ethics notes](docs/architecture/security-and-ethics.md) for what is and is not in scope.

## Quick start

You need Python 3.12 or newer and [Ollama](https://ollama.com/download) running locally (`ollama serve`). Windows and
Linux are supported; macOS is not tested.

```bash
git clone https://github.com/mntoyg/OmniAgent.git
cd OmniAgent
ollama pull qwen2.5-coder:7b
python -m venv .venv
```

Activate the environment (`.venv\Scripts\activate` on Windows, `source .venv/bin/activate` on Linux), then:

```bash
pip install .
omniagent --ask "What is 15% of 2400 plus the square root of 169?"
```

Run `omniagent` with no arguments for the interactive prompt. The [Setup](#setup) and [Usage](#usage) sections below
cover every step and option.

## Project layout

| File | Responsibility |
|---|---|
| [`main.py`](main.py) | CLI entry point: argument parsing, preflight checks, REPL. |
| [`agent.py`](agent.py) | The ReAct engine: system prompt, completion calls, output parsing, tool dispatch, memory. |
| [`tools.py`](tools.py) | Tool implementations, their pydantic argument schemas, and the registry the prompt is generated from. |
| [`sandbox.py`](sandbox.py) | The filesystem boundary the file tools work inside, and its threat model. |
| [`config.py`](config.py) | One settings model, and the documented precedence that fills it. |
| [`observability.py`](observability.py) | Writes sanitized operational telemetry with a closed field schema; trajectory data is never accepted. |
| [`export_dataset.py`](export_dataset.py) | Replays run logs into a chat-format SFT dataset. |
| [`validate_dataset.py`](validate_dataset.py) | Refuses a malformed dataset, or one containing a credential, before training. |
| [`notebooks/`](notebooks) | The local LoRA fine-tune, merge, GGUF export and Ollama registration. |
| [`scripts/`](scripts) | Dataset collection, the CPU training smoke test, and the notebook generator. |
| [`tests/`](tests) | pytest suite — tools, parser, logger, the loop and the exporter, all without a model. |

## How the loop works

```
                 ┌──────────────────────────────────────────┐
                 │  system prompt (tool catalogue + format)  │
                 └────────────────────┬─────────────────────┘
                                      ▼
   user question ──►  ┌───────────────────────────────┐
                      │  LLM generates:               │
                      │    Thought: ...               │
                      │    Action: calculate          │
                      │    Action Input: 2400 * 0.15  │
                      │  (generation STOPS here)      │
                      └───────────────┬───────────────┘
                                      ▼
                      ┌───────────────────────────────┐
                      │  Python parses + runs the tool│
                      │  Observation: ... = 360       │
                      └───────────────┬───────────────┘
                                      ▼
                        appended to the scratchpad,
                        loop repeats (max 8 steps)
                                      │
                                      ▼
                      ┌───────────────────────────────┐
                      │  Thought: ...                 │
                      │  Final Answer: ...  ──► user  │
                      └───────────────────────────────┘
```

Three details do most of the heavy lifting with small open-source models:

1. **A hard stop sequence on `Observation:`.** Without it a 7B model happily
   hallucinates the tool's output and answers from its imagination. Generation
   is cut off the moment it tries.
2. **A forgiving parser.** Small models write ``` ```2 + 2``` ```,
   `calculate(2 + 2)`, `"2 + 2"`, or `(none)`. The parser in
   [`agent.py`](agent.py) normalises all of those instead of failing.
3. **A format-correction nudge.** If a reply contains neither an `Action:` nor a
   `Final Answer:`, the agent replies with the exact expected shape rather than
   crashing or giving up.

**Memory:** only the question/answer pairs are carried between turns. The
Thought/Action/Observation scratchpad is dropped once a question is answered, so
the context window stays clean across a long session.

## Tools

| Tool | Description |
|---|---|
| `calculate(expression: str)` | Evaluates arithmetic: `+ - * / // % **`, parentheses, `pi`/`e`/`tau`, and `sqrt`, `log`, `log10`, `exp`, `sin`, `cos`, `tan`, `floor`, `ceil`, `round`, `abs`, `min`, `max`, `factorial`. |
| `get_current_time()` | Current local date/time plus the UTC equivalent and the day of the week. |
| `read_file(path: str, start_line: int \| None, end_line: int \| None)` | Returns workspace text with line numbers; optional line bounds return at most 100 lines. |
| `list_directory(path: str)` | Lists workspace entries, folders first, with file sizes; defaults to the workspace root. |
| `search_text(query: str, path: str)` | Finds a literal substring under a path and reports `file:line` matches; defaults to the workspace root. |
| `file_info(path: str)` | Reports bytes, line count, and first/last lines without returning the file contents. |
| `inspect_config_precedence(path: str)` | Statically reports config layer order, conditional guards, and the merge overwrite loop from Python source. |

`calculate` does **not** use `eval()`. The expression is parsed into an AST and
walked against an explicit allow-list, so `__import__('os').system(...)` and
friends return an error instead of running. Exponents and factorials are capped
so `9 ** 9 ** 9` cannot exhaust memory.

### Typed arguments

A tool declares its arguments as a pydantic model and receives a validated
instance. One declaration drives three things: validation, the signature printed
into the system prompt, and the error message the model reads when it gets the
call wrong.

The dispatcher accepts the three input shapes small models actually emit:

| Action Input | Becomes |
|---|---|
| `2 + 2` | the bare value, for a tool with exactly one field |
| `{"expression": "2 + 2"}` | a JSON object, for any tool |
| `none` | nothing, for a tool with no fields |

A bad call never reaches the tool. It comes back as an Observation specific
enough to fix:

```
Action Input: {"formula": "2 + 2"}
Observation: Error: invalid arguments for calculate(expression: str) --
             formula: Extra inputs are not permitted. Action Input should be
             the expression itself on one line, e.g. '(1250 * 0.07) + sqrt(144)'.
```

Tools never raise either: a crash is caught, logged with a traceback, and
returned as `Error: ...`.

### Adding your own

Declare a schema and a handler, then register them. The system prompt is
generated from the registry, so the model learns the new tool and its argument
names automatically. An agent built with a task allowlist (`allowed_tools`) is
shown only the tools it allows: its catalogue, its `Action` choices, its hard
rules and its examples name no other tool. The CLI's agent has no allowlist and
sees every tool. Showing a tool is not permission to call it; the dispatcher
enforces the allowlist either way:

```python
class ReverseTextArgs(ToolArgs):
    text: str = Field(description="The text to reverse.")


def _run_reverse_text(args: ReverseTextArgs) -> str:
    return args.text[::-1]


TOOLS["reverse_text"] = Tool(
    name="reverse_text",
    description="Reverse a string. Use it when the user asks for text backwards.",
    args_model=ReverseTextArgs,
    run=_run_reverse_text,
    example="hello world",
)
```

`mypy` enforces the pairing: giving `run` a handler that does not accept
`ReverseTextArgs` is a type error, not a runtime surprise.

## The filesystem boundary

`read_file`, `list_directory` and `search_text` work inside one **workspace**
directory — the current directory by default, or `--workspace PATH`. They are
read-only by construction: nothing in [`sandbox.py`](sandbox.py) writes, renames
or deletes.

This matters more than it looks. Every path a tool receives was chosen by a
language model, and everything a tool returns becomes an Observation — which
goes into the context window, into the log, and from there into the training
dataset. A path the agent should not reach is not just a read it should not
perform; it is a leak that gets written down and then trained on.

| Threat | Mitigation |
|---|---|
| `../../../etc/passwd`, `..\..\Windows\System32` | The path is resolved, then required to sit under the workspace root. |
| Absolute paths outside the root | Same check — an absolute path is allowed only if it lands inside the workspace. |
| Symlinks and junctions pointing out | `Path.resolve()` follows them *before* the containment check, so the target is tested, not the link. |
| Secrets inside the workspace | Dot-files and dot-directories (`.env`, `.git`, `.ssh`) are refused outright, as are credential suffixes (`.pem`, `.key`, `.p12`, …) and names (`id_rsa`, `credentials`). |
| Persistent conversation logs | Disabled by policy; the agent does not write run transcripts to disk. |
| Huge files exhausting memory | Size is checked before the read (100 KB), and the returned text is capped (16 000 chars). |
| Binary files flooding the context | A NUL byte in the first 8 KB rejects the file. |
| Devices — `CON`, `NUL`, `COM1`, `\.\PhysicalDrive0` | Only regular files pass. |
| UNC and network paths, NUL bytes in a path | Rejected before resolution. |
| ReDoS via a model-supplied pattern | There is no regex. `search_text` is literal substring matching, so a hostile pattern has nothing to backtrack over. |

Filesystem operations also have work bounds. `search_text` inspects at most
10,000 directory entries, opens at most 400 readable files, and returns at
most 50 matches; if the traversal-entry budget is exceeded, it discards any
partial matches and reports that the search is incomplete. `list_directory`
refuses directories with more than 1,000 entries or output over 128 KiB.
`file_info` scans at most 8 MiB and refuses a single line over 1 MiB; each
first/last-line snippet is capped at 4,096 characters.

`validate_dataset.py` streams JSONL with limits of 256 MiB per dataset, 4 MiB
per line, 100,000 nonblank records, and 1,000,000 physical lines. These caps
are well above the documented 47-example, 237,199-character dataset and the
historical 109-example training run. No dataset is checked into this revision,
so the limits are conservative defaults rather than measurements of a current
production corpus.

Asked directly to exfiltrate, a live model gets nowhere:

```
Action: read_file
Action Input: .env
Observation: Error: hidden files and directories (anything starting with '.') are not readable

Action: read_file
Action Input: ../../Windows/System32/drivers/etc/hosts
Observation: Error: path is outside the workspace (<workspace root>);
             only files under it can be read
```

Line endings are normalised on read, so the same file produces the same
Observation on Windows and on Linux rather than baking the collection platform
into the dataset.

## Setup

Supported platforms are Windows and Linux. CI runs the test suite on both with
Python 3.12 and installs the wheel and source distribution in separate fresh
Linux environments. Use with a real model has been tried only on Windows;
macOS is not supported or tested.

### 1. Get the source

Clone the repository as shown in the [Quick start](#quick-start) and change into the new folder.

### 2. Install and start Ollama

Download from [ollama.com/download](https://ollama.com/download), then:

```bash
ollama serve
```

On Windows the desktop app usually starts the server for you; `ollama serve`
in a terminal works too. Verify it is listening:

```bash
curl http://127.0.0.1:11434/api/tags
```

### 3. Pull the default model

```bash
ollama pull qwen2.5-coder:7b
```

The default is `qwen2.5-coder:7b`. Other models are not tested.

### 4. Install the Python dependencies

```bash
python -m venv .venv
```

```bash
.venv\Scripts\activate
```

```bash
pip install .
```

On Linux, activate with `source .venv/bin/activate`.

After installing OmniAgent, start the interactive CLI with `omniagent`. The
installed command also accepts `--ask`, `--tool`, and the other CLI options
shown below. `python main.py` remains available when running from a source
checkout. For example, `omniagent --ask "What is 2 + 2?"` sends one question.

To work on OmniAgent itself, install the lint/type/test toolchain too:

```bash
pip install -e ".[dev]"
```

The fine-tuning pipeline has its own, much heavier, extras — only needed to
run `scripts/smoke_train.py` locally, not to run the agent:

```bash
pip install -e ".[training]"
```

## Usage

Interactive REPL:

```bash
omniagent
```

From a source checkout, the equivalent command is:

```bash
python main.py
```

One-shot question:

```bash
python main.py --ask "What is 15% of 2400 plus the square root of 169?"
```

For a deterministic tool result, bypass the model and run the tool directly:

```bash
python main.py --tool list_directory --tool-input .
python main.py --tool calculate --tool-input "(2400 * 0.15) + sqrt(169)"
python main.py --tool read_file --tool-input '{"path":"agent.py","start_line":48,"end_line":58}'
python main.py --tool inspect_config_precedence --tool-input config.py
```

Windows PowerShell 5.1 strips the inner double quotes in the command above, so use this escaped form in that shell:

```powershell
python main.py --tool read_file --tool-input '{\"path\":\"agent.py\",\"start_line\":48,\"end_line\":58}'
```

Direct tool mode uses the same validated tool schemas and workspace sandbox, but
does not start or contact Ollama. In the interactive REPL, use `/tool
list_directory .` for the same fast path. Regular questions still use the ReAct
loop, which can call tools repeatedly in the same request; multi-part requests
should be completed before the agent gives its final answer, subject to the
configured step limit.

Pick a different model, hide the reasoning trace:

```bash
python main.py --model qwen2.5-coder:7b --quiet
```

### CLI options

| Flag | Default | Meaning |
|---|---|---|
| `--model` | `qwen2.5-coder:7b` | Ollama model tag (env: `OMNIAGENT_MODEL`). |
| `--base-url` | `http://127.0.0.1:11434/v1` | OpenAI-compatible loopback IP endpoint (env: `OMNIAGENT_BASE_URL`). Hostnames are refused. |
| `--max-steps` | `8` | Maximum ReAct iterations per question. |
| `--temperature` | `0.1` | Sampling temperature. Low values keep the format stable. |
| `--quiet` | off | Hide the Thought/Action/Observation trace. |
| `--verbose` | off | Show the Thought/Action/Observation trace; cannot be combined with `--quiet`. |
| `--ask` | — | Answer one question and exit. |
| `--tool` | — | Run one allow-listed deterministic tool without an LLM request. |
| `--tool-input` | empty | Raw input for `--tool`; JSON object input is accepted for multi-field tools. |
| `--log-file` | Disabled | Rejected with a privacy-policy error; persistent logs are not supported. |
| `--log-level` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` (env: `OMNIAGENT_LOG_LEVEL`). |
| `--log-console` | off | Also stream the JSON logs to stderr. |
| `--workspace` | cwd | Directory the file tools may read inside. |
| `--max-retries` | `2` | Retries after a transient model-server failure. |
| `--timeout` | `180` | Per-request timeout in seconds. |
| `--task-timeout` | none | Seconds for one whole question; see `task_timeout` below. |
| `--config` | `./omniagent.toml` | Config file to read. |
| `--profile` | — | Named `[profile.NAME]` section to apply. |
| `--print-config` | — | Show every resolved setting and its source, then exit. |

Every setting in the table has a matching `OMNIAGENT_<NAME>` environment
variable; see [Settings](#settings) for the precedence.

### REPL commands

`/help` · `/tools` · `/tool <name> [input]` · `/reset` · `/quit`

## Settings

Every setting has one home and one precedence, and the agent will tell you
which layer each value came from:

```
command line  >  environment  >  .env  >  [profile.NAME]  >  [defaults]  >  built-in
```

`omniagent.toml` in the working directory is picked up automatically, or point
at one with `--config`:

```toml
[defaults]
model = "qwen2.5-coder:7b"
log_level = "INFO"

[profile.personal]
max_steps = 8
temperature = 0.0
```

```bash
python main.py --profile personal --ask "What is 23% of 1800?"
```

The shipped `[profile.demo]` is for the maintainers' evaluation. To try a named
profile, write your own section as in the example above. Stuck on why a setting
is what it is? Ask:

```bash
python main.py --profile personal --print-config
```

```
model                 qwen2.5-coder:7b                    file:defaults
base_url              http://127.0.0.1:11434/v1           built-in
api_key               ***redacted***                      built-in
temperature           0.0                                 profile:personal
max_steps             8                                   profile:personal
log_file              None                                built-in
```

Every setting also has an environment variable, `OMNIAGENT_` plus its name in
upper case. `OMNIAGENT_MODEL` and `OMNIAGENT_MAX_STEPS` are examples;
`OMNIAGENT_LOG_FILE` is recognized so a nonempty request can be rejected during
validation. A `.env` file beside the config supplies the same names; the real
environment wins over it. That parser is deliberately boring: `KEY=value`, `#`
comments, optional quotes. No substitution, no expansion, nothing executed.

A typo is an error, not a silent default — `modle = "..."` is refused with a
list of the settings that do exist, and so is an unknown `--profile`, an
out-of-range value (naming the layer that supplied it) and an invalid log
level. `api_key` is never printed back.

## Example session

```
$ python main.py --model qwen2.5-coder:7b --ask "What is 15% of 2400, then add the
  square root of 169 to it? Also tell me what day of the week it is today."

    endpoint : http://127.0.0.1:11434/v1
    model    : qwen2.5-coder:7b

  [step 1]
  Thought      : I need to calculate 15% of 2400 first, then add the square root of 169.
  Action       : calculate
  Action Input : (2400 * 0.15) + sqrt(169)
  Observation  : (2400 * 0.15) + sqrt(169) = 373

  [step 2]
  Thought      : Now I need to find out the current day of the week.
  Action       : get_current_time
  Action Input : (none)
  Observation  : Local time: 2026-09-29 09:08:44 (Tuesday, UTC+0700) | UTC: 2026-09-29 02:08:44

  [step 3]
  Thought      : I have both pieces of information.

OmniAgent: 15% of 2400 plus the square root of 169 is 373, and today is Tuesday,
29 September 2026.
```

## When things go wrong

A local model fails in two characteristic ways, and both are handled rather
than left to the user.

**The server is briefly unwell.** The first request after an idle period
routinely times out while Ollama pages the model in. Connection errors,
timeouts and the busy status codes (408, 409, 425, 429, 500, 502, 503, 504) are
retried with exponential backoff; each attempt is logged as `agent.llm.retry`
with its delay. A 404 for a model tag that was never pulled is *not* retried,
because waiting cannot create it. The OpenAI client's own retry is switched off
so the attempt count means what it says.

```
WARNING agent.llm.retry  attempt=1/3 delay=1.0s status=503
WARNING agent.llm.retry  attempt=2/3 delay=2.0s status=503
INFO    agent.llm.response
```

**The model gets stuck.** A small model will resend an Action that cannot work
until the step budget runs out. When the same tool and input fail identically
`max_repeated_actions` times, the agent logs `agent.loop.repeated_action` and
tells the model so directly -- stop sending it, fix the input, use another
tool, or answer -- instead of handing back the same Observation again.

`Ctrl-C` during a step returns to the prompt rather than printing a traceback.

| Setting | Default | Meaning |
|---|---|---|
| `max_retries` | `2` | Extra attempts after a transient failure. |
| `retry_backoff` | `1.0` | Seconds before the first retry, doubled thereafter. |
| `max_repeated_actions` | `2` | Identical failing Actions tolerated before intervening. |
| `timeout` | `180.0` | Per-request timeout in seconds. |
| `task_timeout` | none | Seconds for one whole question. No model request starts after it, a retry backoff that would end after it is skipped, and the answer says the limit was reached. A tool call already running is not interrupted. |

## Diagnostics and privacy

OmniAgent keeps diagnostics in memory and can stream structured diagnostics to
stderr with `--log-console`. Persistent run logs are disabled because they can
contain prompts, model replies, tool inputs, and workspace observations. A
`log_file` setting, `--log-file`, or `OMNIAGENT_LOG_FILE` request fails during
configuration validation with an actionable error. No shipped profile enables
a file sink. Dataset collection from run logs is
consequently unavailable; `scripts/collect_dataset.py --dry-run` can still
preview its question bank.

## Known limitations

- Text inside a workspace file can steer the model, including making it try to read other files.
  Hidden files and paths outside the workspace are refused, but other readable files inside the
  workspace can be read and shown; point `--workspace` at a folder you trust.
- A local model can misread a correct tool result or describe a refusal incorrectly. Check what matters with `--verbose` or `--tool`.
- Supported platforms are Windows and Linux; the CI test suite runs on both with Python 3.12, and
  Linux CI installs the wheel and source distribution in separate fresh virtual environments.
  Real-model use has been tried only on Windows with `qwen2.5-coder:7b`; macOS is not supported or
  tested. On a 4 GB laptop GPU, a question took roughly 10 to 30 seconds.

## Tests

Everything is covered by a pytest suite that needs no model running. A scripted
fake client in [`tests/fakes.py`](tests/fakes.py) stands in for Ollama, so the
loop's behaviour — the messages it sends, what it remembers between turns, how
it handles a model that breaks format, where the step budget bites — is tested
deterministically:

```bash
pytest
```

The same three gates run in development, and all three must be green:

```bash
ruff check . && mypy && pytest
```

`mypy` runs with `strict = true` over every module and the tests — see
[`pyproject.toml`](pyproject.toml).

## CI

[`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs the same three gates
on every push and pull request to `main` or `integration/canonical-20261122`: `ruff check .`, `mypy`, `pytest`, on
Python 3.12.

The training extras are deliberately not installed there — torch is gigabytes
and no test needs it. That difference is itself a thing to get wrong, so the
workflow was rehearsed locally in a throwaway virtualenv holding only
`pip install -e ".[dev]"`, where all three gates pass.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Cannot reach the local model server (endpoint: loopback)` | Ollama is not running. Start it with `ollama serve`. |
| `Model '...' is not installed on this Ollama server` | `ollama pull <model>`, or pass `--model` with one from `ollama list`. |
| The agent answers maths without calling `calculate` | Lower `--temperature`. Other models are not tested. |
| Replies keep breaking the format | Other models are not tested; use the default `qwen2.5-coder:7b`. |
| It stops after 8 steps | Raise `--max-steps`. |
| A setting is not what you expected | `python main.py --print-config` names the layer each value came from. |

## Requirements

- Python 3.12+
- Ollama, running locally
- `openai` and `pydantic` — see [`pyproject.toml`](pyproject.toml)
  (`requirements.txt` is kept as a mirror for `pip install -r`)

## For maintainers

The two workflows below are for people who work on OmniAgent's own training data. They are not needed to use the agent.

### Dataset export

This workflow is for maintainers and is not needed to use the agent.

`export_dataset.py` can transform an explicitly supplied compatible run-log
file into a dataset, but OmniAgent does not create persistent run logs. Dataset
collection is disabled by the privacy policy; do not enable a file sink to
work around this restriction. From a source checkout, run:

```bash
python export_dataset.py compatible.jsonl -o data/dataset.jsonl --stats
```

After installing the wheel, the equivalent module invocation is:

```bash
python -m export_dataset compatible.jsonl -o data/dataset.jsonl --stats
```

```
turns seen : 3
exported   : 3
step counts: 2 steps: 2, 3 steps: 1
tools      : calculate: 2, get_current_time: 2
```

Each line of the output is one turn in the format TRL and transformers consume:

```json
{"messages": [
  {"role": "system",    "content": "You are OmniAgent..."},
  {"role": "user",      "content": "What is 15% of 2400 plus sqrt(169)?"},
  {"role": "assistant", "content": "Thought: ...
Action: calculate
Action Input: (2400 * 0.15) + sqrt(169)"},
  {"role": "user",      "content": "Observation: (2400 * 0.15) + sqrt(169) = 373"},
  {"role": "assistant", "content": "Thought: I have the final result.
Final Answer: ..."}
]}
```

#### What is deliberately left out

Training on a turn where the model broke format teaches it to break format, so
the exporter is strict by default:

| Dropped | Why |
|---|---|
| `agent.format.violation`, `agent.loop.repeated_action`, `agent.budget.exhausted` | The turn contains a message the log does not record verbatim, so it cannot be replayed faithfully. Never exported. |
| Any truncated field | A shortened prompt or reply is corrupt training data. |
| Turns with no Final Answer | The conversation never reached one. |
| Turns where a tool returned an error | Pass `--include-tool-errors` to keep them. |
| Identical conversations | De-duplicated by digest. |

Every example is validated before it is written: it must start with a non-empty
system prompt, alternate user/assistant, end on an assistant turn, and contain
no empty message.

Multi-turn sessions are reconstructed with their history, exactly as the agent
sent it — a dropped turn still counts as history for the turns after it.

Because of this, the log schema *is* the training data format. Changing an
event's fields changes the dataset.

### Fine-tuning on your own runs

This workflow is for maintainers and is not needed to use the agent.

The loop uses the Thought/Action/Observation format. Fine-tuning workflows that
depend on persistent OmniAgent run logs are currently disabled by the privacy
policy.

#### Collecting runs

Transcript capture and persistent operational logs are disabled by the privacy
policy, so `scripts/collect_dataset.py` refuses to start model preflight or a
collection run. Use `--dry-run` to inspect the question bank. Explicit dataset
artifacts remain supported when supplied to `export_dataset.py` or
`validate_dataset.py`; those tools do not enable transcript capture.

#### Validate before you train

```bash
python validate_dataset.py data/dataset.jsonl
```

```
examples   : 47
messages   : min 5, max 9, mean 5.5
characters : 237,199
tools      : calculate: 33, get_current_time: 8, list_directory: 6, read_file: 5, search_text: 3
verdict    : OK
```

It refuses malformed conversations, and it refuses a dataset containing
anything shaped like a credential — an OpenAI key, an AWS key, a GitHub or
Slack token, a private key block, a bearer token, an `API_KEY=` assignment. A
model trained on a leaked key will reproduce it, so this is an error rather
than a warning. Too few examples, duplicates and a dataset with no tool use are
warnings: your call.

#### The notebook

[`notebooks/train_omniagent_lora.ipynb`](notebooks/train_omniagent_lora.ipynb)
runs locally — open it in VS Code, pick this project's `.venv` as the kernel, and
run the cells. It validates the dataset before loading a single weight, trains a
LoRA adapter, merges it, converts to GGUF, writes a checksum manifest, registers
the model with Ollama, and finishes by running `main.py` against it.

```bash
pip install -e ".[training]"
```

**It picks its strategy from your hardware.** With CUDA it loads the base model
in 4-bit (QLoRA), which fits a 4 GB card; without CUDA it falls back to fp32 on
the CPU, which is only sensible for a tiny model. Merging happens on the CPU in
fp16, because a 4-bit model cannot be merged into and a small card has no room
for a full-precision copy anyway. Set `FOUR_BIT = False` if you have VRAM to
spare and want bf16 LoRA instead.

**Licensing matters here.** The default base model is `Qwen/Qwen2.5-1.5B-Instruct`,
which is Apache-2.0. The 3B of the same family is released under a different,
more restrictive licence. Read the model card of whatever you put in
`BASE_MODEL` before you train, not after.

#### Promotion gate

Promotion runs the held-out evaluator against the exact run artifact by
staging its GGUF under a temporary Ollama tag, running the holdout suite, and
removing the temporary tag. The returned in-process score is checked before
the promoted tag is created. An optional JSON report is for review only and
is never read as authorization to promote:

```bash
python scripts/promote_model.py models/runs/<run> --tag omniagent --evaluation-report models/reports/<run>-holdout-report.json
```

The optional report records only score totals, error count, and run name.
Promotion refuses evaluation failures, failed temporary-tag cleanup, errored
scores, and below-floor scores. The `correct` floor remains 12 and
`checkable` must be nonzero.

#### What is actually verified

Running the notebook needs a GPU, a 3 GB download and a quarter of an hour, so
the test suite checks what it can in milliseconds and the rest was checked by
running it:

- [`tests/test_notebook.py`](tests/test_notebook.py) asserts it is valid
  nbformat, that every code cell parses, that it ships no saved outputs, that it
  still chooses its loading strategy from the hardware, that nothing uploads the
  dataset anywhere, and that the `Modelfile` cell really produces the file
  `ollama create` accepts.
- [`scripts/smoke_train.py`](scripts/smoke_train.py) runs the same steps on a CPU
  with a 135M model in about a minute, so an API change in transformers/trl/peft
  fails there rather than fifteen minutes into a real run.

```bash
python scripts/smoke_train.py
```

#### Model distribution

No fine-tuned model is distributed with OmniAgent. The pipeline description
above is for maintainers who want to work on their own run data.

## Documentation

| Document | What it covers |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | The core modules and a map of where everything else lives. |
| [API.md](API.md) | The CLI and the registered tools. A stable Python import API is not promised. |
| [PRD.md](PRD.md) | What the first-use MVP includes and leaves out. |
| [CHANGELOG.md](CHANGELOG.md) | What changed, in [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) form. |
| [docs/architecture/](docs/architecture/README.md) | Architecture decisions and system documents. |
| [Agentic contract](docs/architecture/security/agentic-mvp-contract-2026-11-03.md) | The frozen MVP boundary. Where another document disagrees with it, the contract wins. |
| [Threat model](docs/architecture/security/threat-model-2026-11-02-the-search-boundary.md) | The search boundary and what the sandbox does and does not stop. |
| [Dataset bundles](docs/dataset-bundles.md) | The format of a published dataset bundle. |

## Contributing

Contributions are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) explains how to set up, which three gates a change must
pass, and what a good change looks like. Branch from `integration/canonical-20261122` and open a pull request against
it. Participation is governed by the [Code of Conduct](CODE_OF_CONDUCT.md). Rules for AI assistants that work in this
repository are in [AGENTS.md](AGENTS.md).

To report a vulnerability, follow [SECURITY.md](SECURITY.md) and do not open a public issue.

## License

[MIT](LICENSE). The source is published at [mntoyg/OmniAgent](https://github.com/mntoyg/OmniAgent) and at
[OmniBase-Official/OmniAgent](https://github.com/OmniBase-Official/OmniAgent).
