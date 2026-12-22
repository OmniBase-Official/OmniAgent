"""The OmniAgent ReAct engine.

A hand-rolled Reason + Act loop, no agent framework involved. The only
dependency is the ``openai`` client, pointed at a local Ollama server that
speaks the OpenAI-compatible API.

The loop is deliberately small and readable:

    1. Send the conversation (system prompt + scratchpad) to the model.
    2. Stop generation at "Observation:" so the model cannot invent tool output.
    3. Parse "Final Answer:" -> done, or "Action:"/"Action Input:" -> run a tool.
    4. Append the real Observation to the scratchpad and go back to step 1.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import httpcore
import httpx
from openai import APIConnectionError, APIStatusError, OpenAI
from openai.resources.chat import Chat as OpenAIChat
from openai.resources.chat.completions import Completions as OpenAIChatCompletions
from openai.resources.models import Models as OpenAIModels
from openai.types.chat import ChatCompletion, ChatCompletionMessageParam
from pydantic import BaseModel, Field, field_validator

import observability as obs
from sandbox import SandboxError, Workspace, workspace_scope
from tools import (
    FIXED_INTERNAL_CAPABILITY_ALLOWLIST,
    FIXED_PREVIEW_TOOL_ALLOWLIST,
    FIXED_TOOL_ALLOWLIST,
    NO_ARG_INPUTS,
    PREVIEW_TOOLS,
    TOOLS,
    describe_tools,
    inspect_default_model_cli,
    run_tool,
    tool_names,
)

_log = obs.get_logger("agent")
_STANDARD_CHAT_CREATE = OpenAIChatCompletions.create
_STANDARD_MODELS_LIST = OpenAIModels.list

_CONFIG_PRECEDENCE_CAPABILITIES = frozenset({"inspect_config_precedence"})
_MODEL_CLI_CAPABILITIES = frozenset({"inspect_default_model_cli"})

DEFAULT_BASE_URL = "http://127.0.0.1:11434/v1"
DEFAULT_API_KEY = "local-ollama"  # Ollama ignores it; the client demands one.
DEFAULT_MODEL = "qwen2.5-coder:7b"

_ALLOWED_SCHEME = "http"
_ENDPOINT_POLICY_PREFIX = "base_url must name the local loopback endpoint:"


class EndpointPolicyError(ValueError):
    """A configured or requested model endpoint violates the local-only policy."""


def _host_refusal(host: str) -> str | None:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "the host must be a loopback IP literal"
    if address.is_unspecified:
        return "an unspecified bind address is not an approved destination"
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return "IPv4-mapped IPv6 addresses are not approved loopback destinations"
    if not address.is_loopback:
        return "the host is not a loopback address"
    return None


def validate_loopback_url(url: str) -> str:
    """Accept only plain HTTP URLs with an approved loopback host and no secrets."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise EndpointPolicyError(f"{_ENDPOINT_POLICY_PREFIX} it cannot be parsed") from exc
    if parts.scheme != _ALLOWED_SCHEME:
        raise EndpointPolicyError(f"{_ENDPOINT_POLICY_PREFIX} the scheme must be 'http'")
    if parts.username is not None or parts.password is not None:
        raise EndpointPolicyError(f"{_ENDPOINT_POLICY_PREFIX} user information is not allowed")
    if parts.query or parts.fragment:
        raise EndpointPolicyError(f"{_ENDPOINT_POLICY_PREFIX} query and fragment are not allowed")
    if port == 0:
        raise EndpointPolicyError(f"{_ENDPOINT_POLICY_PREFIX} the port must be valid")
    host = parts.hostname
    if not host:
        raise EndpointPolicyError(f"{_ENDPOINT_POLICY_PREFIX} it names no host")
    refusal = _host_refusal(host)
    if refusal is not None:
        raise EndpointPolicyError(f"{_ENDPOINT_POLICY_PREFIX} {refusal}")
    return url


class LoopbackOnlyTransport(httpx.BaseTransport):
    """Recheck every request immediately before it reaches the socket transport."""

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self._inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if not self.uses_direct_http_transport():
            raise EndpointPolicyError(
                "refused before connecting: the socket transport was modified"
            )
        if request.url.scheme != _ALLOWED_SCHEME:
            raise EndpointPolicyError("refused before connecting: only HTTP loopback is allowed")
        refusal = _host_refusal(request.url.host)
        if refusal is not None:
            raise EndpointPolicyError(f"refused before connecting: {refusal}")
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()

    def uses_direct_http_transport(self) -> bool:
        pool = getattr(self._inner, "_pool", None)
        return (
            type(self._inner) is httpx.HTTPTransport
            and type(pool) is httpcore.ConnectionPool
            and getattr(pool, "_uds", None) is None
            and getattr(pool, "_proxy_url", None) is None
            and getattr(pool, "_proxy", None) is None
            and getattr(pool, "_local_address", None) is None
            and getattr(pool, "_socket_options", None) is None
            and type(getattr(pool, "_network_backend", None)) is httpcore.SyncBackend
        )


def build_local_http_client(timeout: float) -> httpx.Client:
    """Build a client with proxy discovery and redirects disabled and a final URL guard."""
    return httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
        transport=LoopbackOnlyTransport(httpx.HTTPTransport()),
    )


def build_openai_client(config: AgentConfig) -> OpenAI:
    """Build the only supported network client for model requests."""
    return OpenAI(
        base_url=config.base_url,
        api_key=config.api_key,
        timeout=config.timeout,
        max_retries=config.client_max_retries,
        http_client=build_local_http_client(config.timeout),
    )


def _validated_client_methods(
    client: object,
) -> tuple[Callable[..., Any], Callable[..., Any]]:
    """Return validated bound completion and model-list methods for a client."""
    base_url = getattr(client, "base_url", None)
    if base_url is None:
        try:
            fake_types = import_module("tests.fakes")
            fake_client_type = fake_types.FakeOpenAI
            fake_chat_type = fake_types.FakeChat
            fake_completions_type = fake_types.FakeCompletions
            fake_models_type = fake_types.FakeModels
        except (ImportError, AttributeError):
            raise EndpointPolicyError("the model client endpoint cannot be verified") from None
        if type(client) is not fake_client_type:
            raise EndpointPolicyError("the model client endpoint cannot be verified")
        fake_client = cast(Any, client)
        chat = fake_client.chat
        completions = fake_client.completions
        models = fake_client.models
        create_method = completions.create
        model_list_method = models.list
        if (
            type(chat) is not fake_chat_type
            or type(completions) is not fake_completions_type
            or type(models) is not fake_models_type
            or chat.completions is not completions
            or getattr(create_method, "__self__", None) is not completions
            or getattr(create_method, "__func__", None) is not fake_completions_type.create
            or getattr(model_list_method, "__self__", None) is not models
            or getattr(model_list_method, "__func__", None) is not fake_models_type.list
        ):
            raise EndpointPolicyError("the fake client request path is not the standard test path")
        return create_method, model_list_method

    validate_loopback_url(str(base_url).rstrip("/"))
    if type(client) is not OpenAI:
        raise EndpointPolicyError("an endpoint-bearing client must be the guarded OpenAI client")
    http_client = client._client  # noqa: SLF001 - SDK exposes no public transport inspection API
    transport = getattr(http_client, "_transport", None)
    mounts = getattr(http_client, "_mounts", None)
    if (
        http_client.trust_env is not False
        or http_client.follow_redirects is not False
        or mounts
        or type(transport) is not LoopbackOnlyTransport
    ):
        raise EndpointPolicyError("the model client transport is not guarded for loopback-only use")
    if not transport.uses_direct_http_transport():
        raise EndpointPolicyError("the model client transport is not guarded for loopback-only use")
    chat = client.chat
    completions = chat.completions
    models = client.models
    create_method = completions.create
    model_list_method = models.list
    if (
        type(chat) is not OpenAIChat
        or type(completions) is not OpenAIChatCompletions
        or type(models) is not OpenAIModels
        or chat._client is not client  # noqa: SLF001 - SDK resources expose no public owner API
        or completions._client is not client  # noqa: SLF001 - SDK resources expose no public owner API
        or models._client is not client  # noqa: SLF001 - SDK resources expose no public owner API
        or getattr(create_method, "__self__", None) is not completions
        or getattr(create_method, "__func__", None) is not _STANDARD_CHAT_CREATE
        or getattr(model_list_method, "__self__", None) is not models
        or getattr(model_list_method, "__func__", None) is not _STANDARD_MODELS_LIST
    ):
        raise EndpointPolicyError(
            "the model client request path is not the standard guarded SDK path"
        )
    return create_method, model_list_method


def validate_openai_client_endpoint(client: object) -> str:
    """Verify a client and its request methods, then return only its classification."""
    _validated_client_methods(client)
    return "loopback"


def _same_bound_method(first: Callable[..., Any], second: Callable[..., Any]) -> bool:
    return (
        getattr(first, "__self__", None) is getattr(second, "__self__", None)
        and getattr(first, "__func__", None) is getattr(second, "__func__", None)
    )

SYSTEM_PROMPT_TEMPLATE = """You are OmniAgent, a careful reasoning assistant that solves tasks by \
thinking step by step and calling tools.

AVAILABLE TOOLS
{tools}

RESPONSE FORMAT -- you MUST follow it exactly.

To use a tool, reply with exactly three lines and then STOP:

Thought: <why you need the tool, one short sentence>
Action: <exactly one of: {tool_names}>
Action Input: <the raw input for the tool, on ONE line, no quotes, no code fences>

The system will then run the tool and send you back a line starting with:

Observation: <the real result>

You may repeat the Thought / Action / Action Input cycle as many times as you \
need. When you have enough information, reply with exactly two lines:

Thought: <one short sentence explaining that you are done>
Final Answer: <the complete answer, written for the user>

HARD RULES
1. Never write an "Observation:" line yourself. The system writes it. Stop \
immediately after "Action Input:".
2. Emit at most ONE Action per reply.
3. Every reply must begin with "Thought:".
4. Every reply must contain either an "Action:" line or a "Final Answer:" line, \
never both.
5. Use "calculate" for EVERY arithmetic step, even easy ones. Do not compute in \
your head.
6. Use "get_current_time" whenever the answer depends on the current date, day \
or time. You have no other way of knowing it.
7. "Action Input" is the raw argument only -- write `2 + 2`, not \
`calculate(2 + 2)`. For a tool that takes no arguments, write `none`.
8. If an Observation starts with "Error:", read it and change your approach. \
   If a full-file read is refused as too long, use read_file with a JSON object \
   containing path, start_line, and end_line for the relevant section. Do not \
   repeat the same full-file read or claim to have read content the tool refused.
9. If the question needs no tool at all, answer immediately with Thought + \
Final Answer.
10. A short follow-up question is still a question. "Now divide that by 3" or \
"And README.md?" gets the same Thought/Action/Action Input treatment as anything \
else -- never a bare sentence, and never arithmetic done in your head just \
because the conversation has warmed up.
11. For multi-part requests, continue until all parts are answered. If tools or \
    budget run out, say what remains unverified. Cover every deliverable and do \
    not guess unsupported details.
12. For code/config questions, inspect the identifier's declaration and uses. For \
    CLI precedence, inspect `resolve()`'s ordered layer additions and merge loop; \
    list every layer in source order, including optional layers. Use paths from `.` \
    and do not repeat completed reads.

WORKED EXAMPLE

Question: What is 15% of 240, and what day is it today?
Thought: I need the percentage first, so I will use the calculator.
Action: calculate
Action Input: 240 * 0.15
Observation: 240 * 0.15 = 36
Thought: Now I need today's date.
Action: get_current_time
Action Input: none
Observation: Local time: 2026-01-05 09:12:44 (Monday, UTC+0700) | UTC: 2026-01-05 02:12:44
Thought: I have both pieces of information.
Final Answer: 15% of 240 is 36, and today is Monday, 5 January 2026.

WORKED EXAMPLE -- A FOLLOW-UP

Question: Now halve that percentage.
Thought: That refers to the 36 from before, and halving it is arithmetic, so I \
use the calculator.
Action: calculate
Action Input: 36 / 2
Observation: 36 / 2 = 18
Thought: I have the answer.
Final Answer: Half of 36 is 18.
"""

# Parsing patterns. DOTALL on the tail captures multi-line inputs/answers.
_FINAL_ANSWER_RE = re.compile(r"Final\s*Answer\s*:\s*(.*)", re.IGNORECASE | re.DOTALL)
_THOUGHT_RE = re.compile(
    r"Thought\s*:\s*(.*?)(?=\n\s*(?:Action|Final\s*Answer|Observation)\s*:|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_ACTION_RE = re.compile(r"Action\s*:\s*([^\n]+)", re.IGNORECASE)

#: Lines that begin a new ReAct block, and therefore end a Final Answer. The
#: capture for the answer is DOTALL, so without this it runs to the end of the
#: reply: in a session where history had accumulated, the agent answered a
#: question with the raw text "Thought: I need to calculate 2480 * 15% and then
#: multiply that result by 3.\nAction: calculate" -- an earlier question's plan,
#: recycled, and shown to the user as prose.
_BLOCK_START_RE = re.compile(
    r"^[^\S\n]*(?:Thought|Action|Action\s*Input|Observation|Final\s*Answer)\s*:",
    re.IGNORECASE | re.MULTILINE,
)
_ACTION_INPUT_RE = re.compile(
    r"Action\s*Input\s*:\s*(.*?)(?=\n\s*(?:Thought|Action|Observation|Final\s*Answer)\s*:|\Z)",
    re.IGNORECASE | re.DOTALL,
)
# "calculate(2 + 2)" written on the Action line instead of split across two lines.
_INLINE_CALL_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*\((.*)\)\s*$", re.DOTALL)

_BRACKET_PAIRS = {"()", "<>", "[]"}

#: Shortest string that can still be a quoted or bracketed wrapper.
_MIN_WRAPPED_LENGTH = 2

#: Ollama answers an unknown model tag with a 404.
_HTTP_NOT_FOUND = 404

#: Status codes worth trying again: the server is busy or briefly unwell, not
#: wrong. A 404 for a missing model tag will never fix itself, so it is absent.
_RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})


def _is_wrapped(value: str) -> bool:
    """True when the value is long enough to carry a matching pair of delimiters."""
    return len(value) >= _MIN_WRAPPED_LENGTH



# --------------------------------------------------------------------------- #
# message constructors
# --------------------------------------------------------------------------- #
# The OpenAI client types each role as its own TypedDict, so a plain
# {"role": ..., "content": ...} dict does not type-check. These three keep the
# call sites readable without scattering casts around.


#: Stands in for an earlier tool interaction dropped to fit the window.
_ELIDED = "[earlier tool interaction omitted]"

#: Marks the newest message when even that had to be cut back.
_CLIPPED = "\n[clipped to fit the context window]"

#: Characters per token. Crude on purpose: the point is to stay clear of the
#: limit, not to match the tokeniser, which we cannot run from here anyway.
_CHARS_PER_TOKEN = 4

#: Per-message overhead the chat format adds around the content.
_MESSAGE_OVERHEAD_TOKENS = 4


def _estimate_tokens(message: ChatCompletionMessageParam) -> int:
    content = message.get("content") or ""
    return len(str(content)) // _CHARS_PER_TOKEN + _MESSAGE_OVERHEAD_TOKENS


#: Stands in for a reply the loop threw away for breaking format. Short on
#: purpose: it has to carry no facts of its own.
_DISCARDED_REPLY = "(this reply was discarded: it did not follow the required format)"

#: Appended when one observation had to be shortened. Worded so it cannot be
#: mistaken for part of the tool's own output, and carrying no count of its
#: own: capped, a file read ended "34 of 258 lines shown" while the answer to
#: "how many lines does it have" sat 33 lines further up, so this note was
#: handing the model two wrong candidates at the moment it had to pick a
#: number. The full observation is in the log either way.
#:
#: It also has to say what cannot be concluded from it. Told only that output
#: was dropped, the model read agent.py three times, saw the capped head each
#: time, and answered that the word 'budget' is not used anywhere in the file
#: -- it is on the line that computes the context budget. Truncation that does
#: not carry its own consequence turns into a confident false negative.
OBSERVATION_CAPPED_NOTE = (
    "\n[observation capped: the rest of this output was not shown, so nothing here "
    "rules out what the hidden part contains. To decide whether something appears "
    "in a file, search the whole file instead of reading the start of it.]"
)


def cap_observation(observation: str, max_tokens: int) -> str:
    """Shorten one observation so it cannot crowd out the rest of the prompt.

    The budget trimmer only acts once the whole prompt exceeds the window. An
    observation can sit far below that and still dominate: asked for a line
    count, the fine-tune read the whole 257-line file, and that one observation
    took 71% of a 5,091-token prompt against a 16,384-token window. Nothing was
    over budget, so nothing was trimmed -- and the model then continued the
    file's text instead of the format. One empty reply, one Thought lifted
    verbatim from the file's own docstring, and a call to get_current_time that
    nobody had asked for, whose result reached the final answer.

    The head is kept, because that is where a tool puts the summary line that
    often answers the question on its own.
    """
    limit = max_tokens * _CHARS_PER_TOKEN
    if len(observation) <= limit:
        return observation

    lines = observation.splitlines()
    kept: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > limit:
            break
        kept.append(line)
        used += len(line) + 1

    if not kept:
        # One unbroken line: a minified file, or a long error. Cut it anyway.
        return observation[:limit] + OBSERVATION_CAPPED_NOTE

    return "\n".join(kept) + OBSERVATION_CAPPED_NOTE


def _system(content: str) -> ChatCompletionMessageParam:
    return {"role": "system", "content": content}


def _user(content: str) -> ChatCompletionMessageParam:
    return {"role": "user", "content": content}


def _assistant(content: str) -> ChatCompletionMessageParam:
    return {"role": "assistant", "content": content}


class AgentConfig(BaseModel):
    """Runtime configuration for a single agent instance.

    There are two retry layers and they are different knobs.
    ``client_max_retries`` is the OpenAI SDK's own HTTP retry layer and is
    fixed at zero, so one application attempt is exactly one request.
    ``max_retries`` is this agent's loop of extra attempts after a retryable
    model-server failure (default 2; an evaluation sets it to 0 explicitly).
    Setting one never changes the other.
    """

    model: str = Field(default=DEFAULT_MODEL, description="Ollama model tag.")
    base_url: str = Field(default=DEFAULT_BASE_URL, description="Local OpenAI-compatible endpoint.")
    api_key: str = Field(default=DEFAULT_API_KEY, description="Placeholder; Ollama ignores it.")
    temperature: float = Field(default=0.1, ge=0.0, le=2.0)
    max_steps: int = Field(default=8, ge=1, le=50, description="Max ReAct iterations per question.")
    timeout: float = Field(
        default=180.0, gt=0, allow_inf_nan=False, description="Per-request timeout in seconds."
    )
    task_timeout: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        description="Seconds for one whole run(); None means no limit.",
    )
    verbose: bool = Field(default=False, description="Stream the reasoning trace to the console.")
    client_max_retries: Literal[0] = Field(
        default=0, description="OpenAI SDK HTTP retries; fixed at zero."
    )
    max_retries: int = Field(
        default=2,
        ge=0,
        le=10,
        description="Application-level extra attempts after a retryable model-server failure.",
    )
    retry_backoff: float = Field(
        default=1.0,
        ge=0.0,
        allow_inf_nan=False,
        description="Seconds before the first retry; doubled for each attempt after it.",
    )
    max_repeated_actions: int = Field(
        default=2,
        ge=1,
        le=10,
        description="How often the same failing Action may repeat before the agent intervenes.",
    )
    context_window: int = Field(
        default=8192,
        ge=1024,
        description=(
            "Tokens the model has been configured for. The OpenAI API cannot be asked, "
            "so this is what the server was told -- for Ollama, the Modelfile's num_ctx."
        ),
    )
    reply_reserve: int = Field(
        default=512,
        ge=64,
        description="Tokens held back from the prompt so the reply has room.",
    )

    max_observation_tokens: int = Field(
        default=600,
        ge=64,
        description=(
            "Tokens any single tool observation may add to the prompt. Sized against "
            "the baseline prompt rather than the window: system prompt plus question "
            "measures about 1,400 tokens, so 600 keeps one observation a minority "
            "voice. The window is not the binding constraint -- share of prompt is."
        ),
    )

    @field_validator("base_url")
    @classmethod
    def _base_url_is_loopback(cls, value: str) -> str:
        return validate_loopback_url(value)


class Step(BaseModel):
    """One iteration of the loop, kept for inspection and testing."""

    thought: str = ""
    action: str | None = None
    ignored_actions: tuple[str, ...] = ()
    action_input: str | None = None
    observation: str | None = None
    final_answer: str | None = None
    raw: str = ""


class AgentBusyError(RuntimeError):
    """``run`` or ``reset`` on an agent whose run is still in progress."""


_AGENT_BUSY = "This agent is already running a question; use one agent per concurrent caller."


class _DeadlineError(Exception):
    """Internal: the run's deadline passed; ``run`` turns it into an answer."""


class AgentError(RuntimeError):
    """Raised when the loop cannot continue (e.g. the model is unreachable)."""


def model_is_installed(requested: str, available: Iterable[str]) -> bool:
    """Whether a model tag names one of the server's models.

    Ollama stores an untagged model as ``name:latest`` but accepts ``name``,
    so a plain string comparison refuses a model that is in fact installed --
    which is exactly what happens to a model you just built yourself.
    """
    wanted = requested.strip()
    if not wanted:
        return False
    candidates = {wanted, f"{wanted}:latest"}
    if wanted.endswith(":latest"):
        candidates.add(wanted.removesuffix(":latest"))
    return any(name in candidates for name in available)


def _normalise_action_name(raw_name: str) -> tuple[str, str | None]:
    """Return the tool name and optional inline input from an Action value."""
    name = raw_name.strip().strip("`*[] ").rstrip(".")
    inline = _INLINE_CALL_RE.match(name)
    if inline:
        return inline.group(1), inline.group(2)
    return name, None


def _line_action_value(line: str) -> str | None:
    """Return an Action value if the line prefix contains only formatting marks."""
    index = 0
    while index < len(line):
        char = line[index]
        if char in " \t>*_`#+-":
            index += 1
            continue
        if "0" <= char <= "9":
            while index < len(line) and "0" <= line[index] <= "9":
                index += 1
            if index == len(line) or line[index] not in ".)":
                return None
            index += 1
            continue
        break

    if line[index : index + 6].casefold() != "action":
        return None
    index += 6
    if index < len(line) and (line[index].isalnum() or line[index] == "_"):
        return None
    while index < len(line) and line[index] in " \t":
        index += 1
    if index == len(line) or line[index] != ":":
        return None
    return line[index + 1 :]


def _preview_input_path(action_input: str | None) -> str | None:
    """Return a literal JSON path, or ``None`` when the tool input is unclear."""
    if action_input is None:
        return None
    try:
        payload = json.loads(action_input)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    path = payload.get("path")
    return path if isinstance(path, str) and path else None


def _ignored_action_names(text: str, dispatched_action: str | None = None) -> tuple[str, ...]:
    """Collect ordered, unique line-anchored tool names other than the dispatch."""
    names: list[str] = []
    seen: set[str] = set()
    cursor = 0
    while cursor < len(text):
        line_end = cursor
        while line_end < len(text) and text[line_end] not in "\r\n":
            line_end += 1
        raw_value = _line_action_value(text[cursor:line_end])
        if raw_value is not None:
            name, _inline_input = _normalise_action_name(raw_value)
            if (
                name
                and name != dispatched_action
                and not _names_the_marker(name)
                and name not in seen
            ):
                seen.add(name)
                names.append(name)

        if line_end == len(text):
            break
        cursor = line_end + 1
        if text[line_end] == "\r" and cursor < len(text) and text[cursor] == "\n":
            cursor += 1
    return tuple(names)


def _parse(text: str) -> Step:
    """Turn one raw model reply into a structured :class:`Step`."""
    step = Step(raw=text)

    thought = _THOUGHT_RE.search(text)
    if thought:
        step.thought = thought.group(1).strip()

    final = _FINAL_ANSWER_RE.search(text)
    if final:
        answer = _answer_only(final.group(1))
        if answer:
            step.final_answer = answer
            step.ignored_actions = _ignored_action_names(text)
            return step
        # A Final Answer marker followed straight by another block is not an
        # answer, so nothing is presented as one. Falling through honours what
        # the model was actually doing -- carrying on -- and a reply with no
        # Action either reaches the loop's format correction instead.

    action = _ACTION_RE.search(text)
    if not action:
        step.ignored_actions = _ignored_action_names(text)
        return step

    name, inline_input = _normalise_action_name(action.group(1))
    raw_input_match = _ACTION_INPUT_RE.search(text)
    raw_input = raw_input_match.group(1) if raw_input_match else ""

    # Tolerate "Action: calculate(2 + 2)" by unpacking the call itself.
    if inline_input is not None and not raw_input.strip():
        raw_input = inline_input

    if _names_the_marker(name):
        # The model put the marker in the slot it has been taught to put a verb
        # in. Measured on the demo path: "Thought: I have found where 'budget'
        # is used in agent.py\nAction: Final Answer" dispatched a tool called
        # "Final Answer", logged tool.unknown, and spent a step on nothing.
        # With no Action Input there is no answer to take, so this falls
        # through to the loop's format correction rather than promoting the
        # Thought, which would be inventing one.
        answer = _answer_only(raw_input)
        if answer:
            step.final_answer = answer
        step.ignored_actions = _ignored_action_names(text)
        return step

    step.action = name
    step.ignored_actions = _ignored_action_names(text, name)
    step.action_input = _clean_action_input(raw_input)
    return step


def _is_config_precedence_request(question: str) -> bool:
    """Route explicit config resolver/precedence questions to static inspection."""
    normalized = question.casefold()
    resolver = "config.resolve" in normalized or "resolve()" in normalized
    config = "config" in normalized or "configuration" in normalized
    precedence = any(
        term in normalized
        for term in ("precedence", "override", "overrides", "layer order", "priority order")
    )
    return precedence and (resolver or config)


def _is_model_cli_compound_request(question: str) -> bool:
    """Recognize the demo that needs both default-model and precedence evidence."""
    normalized = question.casefold()
    has_default_model = "default model" in normalized
    has_cli = "cli" in normalized or "command line" in normalized
    has_override = "override" in normalized or "overrides" in normalized
    return has_default_model and has_cli and has_override


def _names_the_marker(action: str) -> bool:
    """Whether an Action names the final-answer marker rather than a tool."""
    return "".join(c for c in action.lower() if c.isalnum()) == "finalanswer"


def _answer_only(captured: str) -> str:
    """The answer, cut before any further block the model wrote after it.

    A newline does not end an answer -- answers run to several lines -- but a
    line opening with Thought, Action, Observation or another Final Answer does.
    """
    nxt = _BLOCK_START_RE.search(captured)
    return (captured[: nxt.start()] if nxt else captured).strip()


def _clean_action_input(raw: str) -> str:
    """Strip the decorations small models like to add around tool arguments."""
    value = raw.strip()
    if value.startswith("```"):
        value = re.sub(r"^```[a-zA-Z0-9_+-]*\n?", "", value)
        value = re.sub(r"\n?```$", "", value).strip()
    value = value.strip("`").strip()
    if _is_wrapped(value) and value[0] in "\"'":
        value = value[1:-1].strip()
    if value.lower() in NO_ARG_INPUTS:
        return ""
    # Small models like to wrap the placeholder: "(none)", "<none>", "[none]".
    if (
        _is_wrapped(value)
        and value[0] + value[-1] in _BRACKET_PAIRS
        and value[1:-1].strip().lower() in NO_ARG_INPUTS
    ):
        return ""
    return value


PREVIEW_PATCH_GUIDANCE = """CODING TASK GUIDANCE

- For named paths, inspect each file directly with read_file before searching broadly. Use the
  exact path spelling from the successful read_file call for preview_patch.
- When a request names multiple paths, read every named path before previewing any file.
- When paths are not named, inspect only one relevant directory listing before reading a candidate.
  Do not search the workspace root with a generic query.
- After an observation, do not repeat the same tool call. Use its result or ask a focused question.
- Use old_text exactly as it appears in read_file output and replace only the requested lines.
  Make new_text implement the requested outcome, compare each preview with the request, and
  correct mismatches before presenting it. If unsure, ask instead of guessing.
- If multiple files, functions, or behaviors could match, ask which target the user means. If
  repeated text is in multiple functions, include the complete named function in old_text so it
  appears only once in the whole file.
- If the requested old and new text are identical, explain that no change is needed without
  requesting a preview. If tests or instructions conflict, explain the conflict and ask which
  expected behavior to follow before previewing.
- For test-guided requests without paths, list the root and test directory once, read one matching
  test, follow its import to the source module, then read the source before previewing.
- For multi-file requests, make one successful preview for every requested file before finalizing.
  Keep replacements minimal.
- You have no command-running tool. Do not claim tests ran or passed unless a tool ran them.
- When asked to run tests, explicitly say that tests were not run.
- A preview is not an applied change. Explain what remains for the user to review or test.
"""

_PREVIEW_RUT_STOP_ANSWER = (
    "I stopped because the same tool call repeated without progress. "
    "Please clarify the target or provide more detail."
)
_PREVIEW_DUPLICATE_TEXT_HINT = (
    "The selected old_text is missing or repeated. Re-read the target and include the complete "
    "named function in old_text so it appears once in the whole file."
)
_PREVIEW_FAILURE_STOP_ANSWER = (
    "I could not produce a valid preview after repeated attempts. "
    "I did not run any tests. Please confirm the file path and intended change."
)
_PREVIEW_TEST_NOT_RUN_ANSWER = (
    "I did not run any tests. This preview-only mode cannot execute commands."
)
_TEST_GUIDED_REQUEST_RE = re.compile(r"\btest(?:s|[- ]guided|[- ]driven)?\b", re.IGNORECASE)
_TEST_READ_REQUIRED = (
    "Error: preview_patch was not run because a relevant test must be read first."
)
_TEST_EXECUTION_REQUEST_RE = re.compile(
    r"\b(?:run|execute|rerun|re-run)\b.{0,80}\b(?:pytest|tests?|test suite)\b",
    re.IGNORECASE | re.DOTALL,
)
_TEST_NOT_RUN_RE = re.compile(
    r"\b(?:not|never|didn't|did not|wasn't|was not|haven't|have not)\b"
    r".{0,24}\b(?:run|execute|rerun|re-run)\b",
    re.IGNORECASE,
)
_TEST_SUCCESS_CLAIM_RE = re.compile(
    r"\b(?:pytest|tests?|test suite)\b.{0,48}\b(?:passed|succeeded|green)\b|"
    r"\b(?:passed|succeeded|green)\b.{0,48}\b(?:pytest|tests?|test suite)\b",
    re.IGNORECASE,
)


class ReActAgent:
    """A ReAct agent backed by a local Ollama model."""

    def __init__(  # noqa: PLR0913 - tool/capability policies remain explicit
        self,
        config: AgentConfig | None = None,
        printer: Callable[[str], None] = print,
        client: OpenAI | None = None,
        allowed_tools: Collection[str] | None = None,
        before_model_request: Callable[[], None] | None = None,
        *,
        allowed_capabilities: Collection[str] | None = None,
        workspace: Workspace | None = None,
        preview_tools: Collection[str] = (),
    ) -> None:
        """Build an agent.

        :param client: an already-built OpenAI client. Tests inject a fake one;
            leaving it out builds a client pointed at the configured local
            endpoint.
        """
        self.config = config or AgentConfig()
        self._print = printer
        self._before_model_request = before_model_request
        self.workspace = workspace
        self.preview_tools = FIXED_PREVIEW_TOOL_ALLOWLIST & frozenset(preview_tools)
        self.allowed_tools = (
            frozenset(FIXED_TOOL_ALLOWLIST if allowed_tools is None else allowed_tools)
            & FIXED_TOOL_ALLOWLIST
        ) | self.preview_tools
        requested_capabilities = allowed_capabilities
        if requested_capabilities is None:
            requested_capabilities = (
                FIXED_INTERNAL_CAPABILITY_ALLOWLIST if allowed_tools is None else ()
            )
        self.allowed_capabilities = (
            frozenset(requested_capabilities) & FIXED_INTERNAL_CAPABILITY_ALLOWLIST
        )
        if client is not None:
            self.client = client
        else:
            self.client = build_openai_client(self.config)
        self._completion_create, self._models_list = _validated_client_methods(self.client)
        # What a message or log may say about the endpoint: its classification,
        # never the configured URL.
        self._endpoint_class = validate_openai_client_endpoint(self.client)
        prompt_tools = (
            FIXED_TOOL_ALLOWLIST | self.preview_tools if self.preview_tools else None
        )
        self.system_prompt = SYSTEM_PROMPT_TEMPLATE.format(
            tools=describe_tools(prompt_tools),
            tool_names=tool_names(prompt_tools),
        )
        if self.preview_tools:
            self.system_prompt = f"{self.system_prompt}\n\n{PREVIEW_PATCH_GUIDANCE}"
        # Long-term memory: only user questions and final answers, so the
        # scratchpad from an earlier turn never pollutes the next one.
        self.history: list[ChatCompletionMessageParam] = []
        self.last_trace: list[Step] = []
        self._turn = 0
        # Not reentrant on purpose: a nested run would rewrite the outer run's trace.
        self._run_lock = threading.Lock()
        self._deadline: float | None = None

        obs.event(
            "agent.created",
            logger=_log,
            # INFO, not DEBUG: this record carries the system prompt the dataset
            # exporter replays, so a log written at the default level has to
            # contain it or none of the run is usable for training.
            level=logging.INFO,
            # api_key is redacted by the formatter, which this proves.
            config=self.config.model_dump(),
            tools=[*TOOLS, *(name for name in PREVIEW_TOOLS if name in self.preview_tools)],
            # The exporter replays this verbatim as the system turn, and the
            # digest tells runs made with different prompts apart.
            system_prompt=self.system_prompt,
            system_prompt_sha256=hashlib.sha256(
                self.system_prompt.encode("utf-8")
            ).hexdigest(),
        )

    # -- public API -------------------------------------------------------- #

    def reset(self) -> None:
        """Forget the conversation history. Refused while a run is in progress."""
        with self._exclusive():
            obs.event("agent.reset", logger=_log, level=logging.DEBUG, turns=self._turn)
            self.history.clear()
            self.last_trace.clear()

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        """Hold this agent for one caller, or raise :class:`AgentBusyError` at once."""
        if not self._run_lock.acquire(blocking=False):
            raise AgentBusyError(_AGENT_BUSY)
        try:
            yield
        finally:
            self._run_lock.release()

    def _create_completion(self, **kwargs: Any) -> Any:
        """Revalidate the client path before dispatching the pinned method."""
        current_create, _ = _validated_client_methods(self.client)
        if not _same_bound_method(current_create, self._completion_create):
            raise EndpointPolicyError("the model completion method changed after validation")
        return self._completion_create(**kwargs)

    def _list_models(self) -> Any:
        """Revalidate the client path before dispatching the pinned model-list method."""
        _, current_list = _validated_client_methods(self.client)
        if not _same_bound_method(current_list, self._models_list):
            raise EndpointPolicyError("the model-list method changed after validation")
        return self._models_list()

    def check_connection(self) -> list[str]:
        """Return the model tags the local server offers, or raise AgentError."""
        try:
            available = [m.id for m in self._list_models().data]
        except APIConnectionError as exc:
            obs.event(
                "agent.connection.unreachable",
                logger=_log,
                level=logging.ERROR,
                exc_info=True,
            )
            raise AgentError(
                f"Cannot reach the local model server (endpoint: {self._endpoint_class}). "
                "Is Ollama running? Start it with 'ollama serve'."
            ) from exc
        except APIStatusError as exc:
            obs.event(
                "agent.connection.error",
                logger=_log,
                level=logging.ERROR,
                status_code=exc.status_code,
                exc_info=True,
            )
            raise AgentError(
                f"Model server returned HTTP {exc.status_code}."
            ) from exc

        obs.event(
            "agent.connection.ok",
            logger=_log,
            model=self.config.model,
            model_installed=model_is_installed(self.config.model, available),
            available=available,
        )
        return available

    def run(self, question: str) -> str:
        """Answer one question, running the ReAct loop until it settles.

        One run at a time per agent: while a run is in progress, from another thread or
        from inside this one, ``run`` and ``reset`` raise :class:`AgentBusyError`.

        With ``config.task_timeout`` set, no model request starts after the deadline, a
        retry backoff that would end at or after it is not slept, and the answer is a fixed
        sentence saying the limit was reached. A tool call already running is not
        interrupted. A request in flight is bounded by its own timeout, which the HTTP
        client applies to each network wait rather than to the request as a whole, and a
        final answer that arrives late is still returned.
        """
        with self._exclusive():
            self._turn += 1
            if self.workspace is not None:
                with workspace_scope(self.workspace), obs.bind(turn=self._turn):
                    return self._run_within_deadline(question)
            with obs.bind(turn=self._turn):
                return self._run_within_deadline(question)

    # -- the whole-run deadline -------------------------------------------- #

    def _run_within_deadline(self, question: str) -> str:
        if self.config.task_timeout is None:
            return self._run_turn(question)
        started = time.perf_counter()
        self._deadline = self._monotonic() + self.config.task_timeout
        try:
            return self._run_turn(question)
        except _DeadlineError:
            return self._finish_at_deadline(question, started)
        finally:
            self._deadline = None

    def _monotonic(self) -> float:
        """The clock the run deadline is read from; tests replace it."""
        return time.monotonic()

    def _past_deadline(self, ahead: float = 0.0) -> bool:
        """Whether the deadline has passed, or will have ``ahead`` seconds from now."""
        return self._deadline is not None and self._monotonic() + ahead >= self._deadline

    def _request_limits(self) -> dict[str, float]:
        """Nothing extra without a deadline; with one, a timeout no longer than what is left."""
        if self._deadline is None:
            return {}
        remaining = self._deadline - self._monotonic()
        if remaining <= 0:
            raise _DeadlineError
        return {"timeout": min(self.config.timeout, remaining)}

    def _finish_at_deadline(self, question: str, started: float) -> str:
        steps = len(self.last_trace)
        obs.event(
            "agent.task.deadline",
            logger=_log,
            level=logging.WARNING,
            duration_ms=round((time.perf_counter() - started) * 1000, 2),
            step_count=steps,
        )
        answer = (
            f"I reached the task time limit of {self.config.task_timeout:g} seconds "
            "before reaching an answer."
        )
        return self._finish(question, answer, started, steps)

    def _run_turn(self, question: str) -> str:
        self.last_trace = []
        attempts: Counter[tuple[str, str]] = Counter()
        started = time.perf_counter()
        obs.event(
            "agent.turn.start",
            logger=_log,
            question=question,
            max_steps=self.config.max_steps,
            history_messages=len(self.history),
        )

        wants_model_cli = _is_model_cli_compound_request(question)
        if wants_model_cli or _is_config_precedence_request(question):
            return self._run_config_inspection_route(question, started, wants_model_cli)

        scratchpad: list[ChatCompletionMessageParam] = [_user(question)]
        repeated_preview_calls: set[tuple[str, str]] = set()
        read_paths: set[Path] = set()
        preview_failures = 0

        for iteration in range(1, self.config.max_steps + 1):
            with obs.bind(step=iteration):
                reply = self._complete(scratchpad)
                step = _parse(reply)
                self.last_trace.append(step)
                self._log_policy_violations(step, len(self.last_trace))
                self._trace(iteration, step)

                if step.final_answer is None and step.action is None:
                    # A reply that broke format is not kept verbatim. Asked for
                    # a line count, the model opened with "sandbox.py has 204
                    # lines." -- no Final Answer prefix, and the number invented
                    # before a single tool had run. Appended as-is it became the
                    # model's own premise, and it repeated 204 for the rest of
                    # the turn even after read_file put the real 257 in front of
                    # it. The turn is kept so the exchange still alternates; the
                    # content is not, because the nudge below states the format
                    # in full and the fabrication has no job left to do.
                    scratchpad.append(_assistant(_DISCARDED_REPLY))
                else:
                    scratchpad.append(_assistant(reply))

                if step.final_answer is not None:
                    obs.event(
                        "agent.step.final_answer",
                        logger=_log,
                        thought=step.thought,
                        answer=step.final_answer,
                    )
                    return self._finish(question, step.final_answer, started, iteration)

                if step.action is None:
                    # The model broke format. Tell it exactly what is missing.
                    obs.event(
                        "agent.format.violation",
                        logger=_log,
                        level=logging.WARNING,
                        reply=reply,
                    )
                    nudge = (
                        "Your last reply did not follow the required format. Reply with "
                        "either:\n"
                        "Thought: ...\nAction: <tool name>\nAction Input: <input>\n"
                        "or:\nThought: ...\nFinal Answer: <answer>"
                    )
                    scratchpad.append(_user(nudge))
                    step.observation = "(format correction sent)"
                    continue

                signature = (step.action or "", step.action_input or "")
                if self.preview_tools and signature in repeated_preview_calls:
                    obs.event(
                        "agent.step.final_answer",
                        logger=_log,
                        thought=step.thought,
                        answer=_PREVIEW_RUT_STOP_ANSWER,
                    )
                    return self._finish(
                        question, _PREVIEW_RUT_STOP_ANSWER, started, iteration
                    )

                observation, preview_gate_rejected = self._invoke_turn_tool(
                    step,
                    read_paths,
                    repeated_preview_calls,
                    test_guided=_TEST_GUIDED_REQUEST_RE.search(question) is not None,
                )
                if (
                    self.preview_tools
                    and step.action == "preview_patch"
                    and "old text must appear exactly once" in observation
                ):
                    observation = f"{observation}\n{_PREVIEW_DUPLICATE_TEXT_HINT}"
                    step.observation = observation
                if step.action not in self.allowed_tools:
                    return ""
                preview_failures, should_stop = self._update_preview_failures(
                    step, observation, preview_gate_rejected, preview_failures
                )
                if should_stop:
                    obs.event(
                        "agent.step.final_answer",
                        logger=_log,
                        thought=step.thought,
                        answer=_PREVIEW_FAILURE_STOP_ANSWER,
                    )
                    return self._finish(
                        question, _PREVIEW_FAILURE_STOP_ANSWER, started, iteration
                    )
                # The rut check below still sees the whole thing; only what the
                # model is asked to read again is capped.
                shown = cap_observation(observation, self.config.max_observation_tokens)
                scratchpad.append(_user(f"Observation: {shown}"))

                intervention = self._check_for_a_rut(step, observation, attempts)
                if intervention is not None:
                    scratchpad.append(_user(intervention))
                    if self.preview_tools:
                        repeated_preview_calls.add(signature)

        # Out of steps: ask for the best answer it can give from what it has.
        obs.event(
            "agent.budget.exhausted",
            logger=_log,
            level=logging.WARNING,
            max_steps=self.config.max_steps,
        )
        fallback = self._force_final_answer(scratchpad, question)
        return self._finish(question, fallback, started, self.config.max_steps)

    def _run_config_inspection_route(
        self, question: str, started: float, wants_model_cli: bool
    ) -> str:
        missing_capabilities = set(_CONFIG_PRECEDENCE_CAPABILITIES - self.allowed_tools)
        if wants_model_cli:
            missing_capabilities.update(
                _MODEL_CLI_CAPABILITIES - self.allowed_capabilities
            )
        step = Step(
            thought="Use static configuration precedence inspection.",
            action="inspect_config_precedence",
            action_input="config.py",
        )
        self.last_trace.append(step)
        self._trace(1, step)
        if missing_capabilities:
            answer = (
                "Error: this task does not allow required inspection capabilities: "
                + ", ".join(sorted(missing_capabilities))
            )
            step.observation = answer
            self._trace_observation(answer)
            obs.event(
                "agent.fast_route.result",
                logger=_log,
                status="rejected",
                step_count=1,
            )
            return self._finish(question, answer, started, 1)

        observation = self._invoke_tool(step, trace_observation=False)
        answer = observation
        if wants_model_cli and not answer.startswith("Error:"):
            model_cli = inspect_default_model_cli()
            answer = f"{model_cli}\n\n{observation}"
        step.observation = answer
        self._trace_observation(answer)
        obs.event(
            "agent.fast_route.result",
            logger=_log,
            status="error" if answer.startswith("Error:") else "completed",
            step_count=1,
        )
        return self._finish(question, answer, started, 1)

    def _check_for_a_rut(
        self, step: Step, observation: str, attempts: Counter[tuple[str, str]]
    ) -> str | None:
        """Notice the model retrying an identical failing Action, and say so.

        Small models will happily send the same broken Action Input until the
        step budget runs out. Repeating the Observation does not help them --
        telling them it is a repeat does.

        A *succeeding* call repeated verbatim is a rut too, and used not to be
        caught. Asked which of two files was longer, both fine-tuned models read
        the same file nine times -- every read succeeded, so nothing intervened,
        and the whole step budget went on re-reading text already in the
        conversation. The threshold is higher for successes, because reading one
        file twice while working through a comparison is reasonable; a third
        identical call is not.
        """
        failed = observation.startswith("Error:")
        threshold = (
            self.config.max_repeated_actions if failed else self.config.max_repeated_actions + 1
        )

        signature = (step.action or "", step.action_input or "")
        attempts[signature] += 1
        count = attempts[signature]
        if count < threshold:
            return None

        obs.event(
            "agent.loop.repeated_action",
            logger=_log,
            level=logging.WARNING,
            status="repeated_action",
            step_count=len(self.last_trace),
            tool_name=signature[0],
        )
        if failed:
            return (
                f"You have now tried {signature[0]} with exactly that input {count} times "
                "and it failed the same way each time. Do not send it again. Either fix "
                "the input based on the error, use a different tool, or give your "
                "Final Answer explaining what you could not do."
            )
        return (
            f"You have already called {signature[0]} with exactly that input {count} times "
            "and it succeeded every time -- the result is already above, so calling it "
            "again tells you nothing new. Use what you have: either a different tool, or "
            "your Final Answer."
        )

    def _invoke_turn_tool(
        self,
        step: Step,
        read_paths: set[Path],
        repeated_preview_calls: set[tuple[str, str]],
        *,
        test_guided: bool,
    ) -> tuple[str, bool]:
        """Enforce preview grounding and track successful reads for this turn."""
        preview_gate_rejected = False
        preview_path = (
            _preview_input_path(step.action_input)
            if step.action == "preview_patch"
            else None
        )
        preview_key = (
            None if preview_path is None else self._preview_path_key(preview_path)
        )
        test_read_block = self._test_guided_preview_block(
            step, read_paths, preview_key, test_guided
        )
        if test_read_block is not None:
            step.observation = test_read_block
            return test_read_block, True
        if self.preview_tools and step.action == "preview_patch":
            if preview_key is None or preview_key not in read_paths:
                preview_gate_rejected = True
                observation = (
                    "Error: preview_patch was not run because its target must be read first."
                )
                if (
                    preview_path is not None
                    and preview_key is not None
                    and "read_file" in self.allowed_tools
                ):
                    read_step = Step(
                        thought="Read the requested preview target.",
                        action="read_file",
                        action_input=json.dumps({"path": preview_path}),
                    )
                    read_result = self._invoke_tool(read_step, trace_observation=False)
                    if not read_result.startswith("Error:"):
                        read_key = self._preview_path_key(preview_path)
                        if read_key is not None:
                            read_paths.add(read_key)
                            repeated_preview_calls.clear()
                        observation += (
                            " I read the target file. Use its contents to prepare an exact "
                            "replacement before retrying.\n"
                            f"read_file result:\n{read_result}"
                        )
                    else:
                        observation += f"\nread_file result: {read_result}"
                step.observation = observation
                self._trace_observation(observation)
            else:
                observation = self._invoke_tool(step)
        else:
            observation = self._invoke_tool(step)

        if (
            self.preview_tools
            and step.action == "read_file"
            and not observation.startswith("Error:")
        ):
            read_path = _preview_input_path(step.action_input)
            if read_path is not None:
                read_key = self._preview_path_key(read_path)
                if read_key is not None:
                    read_paths.add(read_key)
                    repeated_preview_calls.clear()
        return observation, preview_gate_rejected

    def _test_guided_preview_block(
        self,
        step: Step,
        read_paths: set[Path],
        target_path: Path | None,
        test_guided: bool,
    ) -> str | None:
        """Refuse an ungrounded test-guided preview and read its relevant files."""
        if (
            not self.preview_tools
            or step.action != "preview_patch"
            or not test_guided
            or self._has_read_test_file(read_paths, target_path)
        ):
            return None
        observation = _TEST_READ_REQUIRED
        read_results: list[tuple[str, str]] = []
        if target_path is not None and self._is_test_path(target_path):
            target_result = self._read_preview_file_for_turn(target_path, read_paths)
            if target_result is not None:
                read_results.append(("test file", target_result))
        else:
            test_result = self._read_matching_test_for_preview(target_path, read_paths)
            if test_result is not None:
                read_results.append(("matching test", test_result))
                if target_path is not None:
                    target_result = self._read_preview_file_for_turn(target_path, read_paths)
                    if target_result is not None:
                        read_results.append(("preview target", target_result))
        if read_results:
            observation += (
                " I read relevant workspace files. Use the test's expected behavior and "
                "implementation before retrying."
            )
            for label, content in read_results:
                observation += f"\n{label}:\n{content}"
        self._trace_observation(observation)
        return observation

    def _read_matching_test_for_preview(
        self, target_path: Path | None, read_paths: set[Path]
    ) -> str | None:
        """Read one conventional test candidate for an ungrounded preview request."""
        if target_path is None:
            return None
        for candidate in self._matching_test_paths(target_path):
            result = self._read_workspace_file_for_preview(candidate, read_paths)
            if result is not None:
                return result
        return None

    def _read_preview_file_for_turn(
        self, target_path: Path, read_paths: set[Path]
    ) -> str | None:
        """Read the resolved preview target through the ordinary read tool."""
        if self.workspace is None:
            return None
        try:
            relative = target_path.relative_to(self.workspace.root)
        except ValueError:
            return None
        return self._read_workspace_file_for_preview(relative.as_posix(), read_paths)

    def _read_workspace_file_for_preview(
        self, candidate: str, read_paths: set[Path]
    ) -> str | None:
        """Read one sandbox-resolved workspace file and record its tool step."""
        key = self._preview_path_key(candidate)
        if key is None:
            return None
        if key in read_paths:
            return None
        read_step = Step(
            thought="Read a workspace file required for preview grounding.",
            action="read_file",
            action_input=json.dumps({"path": candidate}),
        )
        result = self._invoke_tool(read_step, trace_observation=False)
        if result.startswith("Error:"):
            return None
        read_paths.add(key)
        read_step.observation = result
        self.last_trace.append(read_step)
        return result

    def _preview_path_key(self, candidate: str) -> Path | None:
        """Resolve preview gating paths through the configured workspace."""
        if self.workspace is None:
            return None
        try:
            return self.workspace.resolve(candidate)
        except (OSError, RuntimeError, SandboxError, ValueError):
            return None

    def _has_read_test_file(self, read_paths: set[Path], target_path: Path | None) -> bool:
        """Whether this turn read a conventional test named for the preview target."""
        if self.workspace is None or target_path is None:
            return False
        if target_path in read_paths and self._is_test_path(target_path):
            return True
        target_stem = target_path.stem.casefold()
        for path in read_paths:
            try:
                relative = path.relative_to(self.workspace.root)
            except ValueError:
                continue
            test_name = relative.stem.casefold()
            if test_name in {f"test_{target_stem}", f"{target_stem}_test"}:
                return True
        return False

    def _is_test_path(self, path: Path) -> bool:
        """Whether a workspace path follows a conventional test-file naming rule."""
        if self.workspace is None:
            return False
        try:
            relative = path.relative_to(self.workspace.root)
        except ValueError:
            return False
        if any(part.casefold() in {"test", "tests"} for part in relative.parts):
            return True
        name = relative.stem.casefold()
        return name.startswith("test_") or name.endswith("_test")

    def _matching_test_paths(self, target_path: Path) -> tuple[str, ...]:
        """Build a small set of conventional test paths for one resolved target."""
        if self.workspace is None:
            return ()
        stem = target_path.stem
        suffix = target_path.suffix
        return (
            f"tests/test_{stem}{suffix}",
            f"tests/{stem}_test{suffix}",
            f"test_{stem}{suffix}",
            f"{stem}_test{suffix}",
        )

    def _update_preview_failures(
        self,
        step: Step,
        observation: str,
        preview_gate_rejected: bool,
        failures: int,
    ) -> tuple[int, bool]:
        """Count actual preview tool failures and indicate the stop threshold."""
        if (
            not self.preview_tools
            or step.action != "preview_patch"
            or preview_gate_rejected
        ):
            return failures, False
        updated = failures + 1 if observation.startswith("Error:") else 0
        return updated, updated >= self.config.max_repeated_actions

    def _invoke_tool(self, step: Step, *, trace_observation: bool = True) -> str:
        """Run the tool a step asked for, logging the call and its result."""
        tool_name = step.action or ""
        permitted = tool_name in self.allowed_tools
        obs.event(
            "agent.tool.call",
            logger=_log,
            status="requested",
            step_count=len(self.last_trace),
            tool_name=tool_name,
        )

        started = time.perf_counter()
        if permitted:
            observation = run_tool(
                tool_name,
                step.action_input or "",
                allowed_tools=self.allowed_tools,
                preview_tools=self.preview_tools,
            )
        else:
            observation = "Error: tool is not allowed for this task."
        duration_ms = round((time.perf_counter() - started) * 1000, 2)

        step.observation = observation
        failed = observation.startswith("Error:")
        obs.event(
            "agent.tool.result",
            logger=_log,
            level=logging.WARNING if failed else logging.INFO,
            status=("rejected" if not permitted else "failed" if failed else "completed"),
            tool_name=tool_name,
            step_count=len(self.last_trace),
            duration_ms=duration_ms,
        )
        if trace_observation:
            self._trace_observation(observation)
        return observation

    def _log_policy_violations(self, step: Step, step_count: int) -> None:
        """Record out-of-policy action names through the fixed telemetry schema."""
        action_names = (() if step.action is None else (step.action,)) + step.ignored_actions
        for tool_name in action_names:
            if tool_name not in self.allowed_tools:
                obs.event(
                    "agent.tool.policy_violation",
                    logger=_log,
                    level=logging.WARNING,
                    status="rejected",
                    step_count=step_count,
                    tool_name=tool_name,
                )

    def _finish(self, question: str, answer: str, started: float, steps: int) -> str:
        if (
            self.preview_tools
            and _TEST_EXECUTION_REQUEST_RE.search(question)
            and not _TEST_NOT_RUN_RE.search(answer)
        ):
            answer = (
                _PREVIEW_TEST_NOT_RUN_ANSWER
                if _TEST_SUCCESS_CLAIM_RE.search(answer)
                else f"{answer.rstrip()}\n\n{_PREVIEW_TEST_NOT_RUN_ANSWER}"
            )
        obs.event(
            "agent.turn.end",
            logger=_log,
            answer=answer,
            step_count=steps,
            duration_ms=round((time.perf_counter() - started) * 1000, 2),
        )
        return self._remember(question, answer)

    # -- internals --------------------------------------------------------- #

    def _messages(
        self, scratchpad: list[ChatCompletionMessageParam]
    ) -> list[ChatCompletionMessageParam]:
        return self._fit(_system(self.system_prompt), self.history, scratchpad)

    def _fit(
        self,
        system: ChatCompletionMessageParam,
        history: list[ChatCompletionMessageParam],
        scratchpad: list[ChatCompletionMessageParam],
    ) -> list[ChatCompletionMessageParam]:
        """Shrink the conversation so the server never has to.

        When a request exceeds the context window, Ollama drops tokens from the
        front -- which is where the system prompt lives. Asked how many lines a
        file had, a 7B model on a 4096-token context replied "The current date
        and time is Friday, 2 October 2026": the file read had filled the
        window, and the format instructions and the question had both been cut
        away with it.

        So the trimming happens here, where the parts can be told apart. What
        goes, in order: whole earlier turns, then older tool interactions of this
        turn, then -- only if nothing else is left -- the tail of the newest
        message. The system prompt and the question are never dropped.
        """
        budget = self.config.context_window - self.config.reply_reserve
        kept_history = list(history)
        pad: list[dict[str, Any]] = [dict(message) for message in scratchpad]

        def assembled() -> list[dict[str, Any]]:
            return [dict(system), *(dict(m) for m in kept_history), *pad]

        def total() -> int:
            return sum(
                _estimate_tokens(cast("ChatCompletionMessageParam", m)) for m in assembled()
            )

        original = total()
        if original <= budget:
            return [system, *kept_history, *scratchpad]

        # 1. Earlier turns go first, oldest pair at a time: they are the least
        #    relevant thing in the request.
        while kept_history and total() > budget:
            del kept_history[: min(2, len(kept_history))]

        # 2. Then this turn's older tool requests and outputs, keeping the
        #    question at index 0 and the newest message intact. Large Action
        #    Inputs can be just as wasteful as large Observations.
        for index in range(1, max(1, len(pad) - 1)):
            if total() <= budget:
                break
            content = str(pad[index].get("content", ""))
            role = pad[index].get("role")
            is_tool_request = role == "assistant" and "Action:" in content
            is_tool_output = role == "user" and content.startswith("Observation:")
            if (is_tool_request or is_tool_output) and len(content) > len(_ELIDED):
                pad[index]["content"] = _ELIDED

        # 3. Last resort: shorten the newest message. Better a clipped
        #    observation than a request the server silently mangles.
        if total() > budget and pad:
            over = total() - budget
            content = str(pad[-1].get("content", ""))
            keep = max(0, len(content) - (over * _CHARS_PER_TOKEN) - len(_CLIPPED))
            if keep < len(content):
                pad[-1]["content"] = content[:keep] + _CLIPPED

        final = total()
        obs.event(
            "agent.context.trimmed",
            logger=_log,
            level=logging.WARNING,
            estimated_tokens_before=original,
            estimated_tokens_after=final,
            budget=budget,
            context_window=self.config.context_window,
            earlier_turns_dropped=len(history) - len(kept_history),
            still_over=final > budget,
        )
        return cast("list[ChatCompletionMessageParam]", assembled())

    def _complete(self, scratchpad: list[ChatCompletionMessageParam], stop: bool = True) -> str:
        messages = self._messages(scratchpad)
        obs.event(
            "agent.llm.request",
            logger=_log,
            model=self.config.model,
            temperature=self.config.temperature,
            message_count=len(messages),
            stop_enabled=stop,
        )

        started = time.perf_counter()
        response = self._create_with_retries(messages, stop=stop)
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        content = (response.choices[0].message.content or "").strip()
        usage = response.usage
        obs.event(
            "agent.llm.response",
            logger=_log,
            model=self.config.model,
            duration_ms=duration_ms,
            # The reply being read is not in the trace yet.
            step_count=len(self.last_trace) + 1,
            reply_chars=len(content),
            finish_reason=response.choices[0].finish_reason,
            prompt_tokens=usage.prompt_tokens if usage else None,
            completion_tokens=usage.completion_tokens if usage else None,
            reply=content,
        )
        return content

    def _create_with_retries(
        self, messages: list[ChatCompletionMessageParam], *, stop: bool
    ) -> ChatCompletion:
        """Call the model, retrying the failures that are worth retrying.

        A busy or still-loading Ollama is the normal case here -- the first
        request after an idle period routinely times out while the model is
        paged in. A 404 for a missing model tag is not retried, because no
        amount of waiting will create it.
        """
        attempts = self.config.max_retries + 1
        for attempt in range(1, attempts + 1):
            if self._before_model_request is not None:
                self._before_model_request()
            limits = self._request_limits()
            try:
                return cast(
                    ChatCompletion,
                    self._create_completion(
                        model=self.config.model,
                        messages=messages,
                        temperature=self.config.temperature,
                        stop=["\nObservation:", "Observation:"] if stop else None,
                        **limits,
                    ),
                )
            except APIConnectionError as exc:
                self._handle_attempt_failure(exc, attempt, attempts, retryable=True)
            except APIStatusError as exc:
                self._handle_attempt_failure(
                    exc, attempt, attempts, retryable=exc.status_code in _RETRYABLE_STATUS
                )

        raise AssertionError("unreachable: the retry loop either returns or raises")

    def _handle_attempt_failure(
        self,
        exc: APIConnectionError | APIStatusError,
        attempt: int,
        attempts: int,
        *,
        retryable: bool,
    ) -> None:
        """Log an attempt, then either sleep for the next one or give up."""
        if self._past_deadline():
            raise _DeadlineError from exc
        status_code = exc.status_code if isinstance(exc, APIStatusError) else None

        if retryable and attempt < attempts:
            delay = self.config.retry_backoff * (2 ** (attempt - 1))
            if self._past_deadline(delay):
                raise _DeadlineError from exc
            obs.event(
                "agent.llm.retry",
                logger=_log,
                level=logging.WARNING,
                attempt=attempt,
                of=attempts,
                delay_seconds=round(delay, 3),
                status_code=status_code,
                reason=type(exc).__name__,
            )
            if delay:
                time.sleep(delay)
            return

        if isinstance(exc, APIConnectionError):
            obs.event(
                "agent.llm.unreachable",
                logger=_log,
                level=logging.ERROR,
                attempts=attempt,
                exc_info=True,
            )
            raise AgentError(
                f"Lost the connection to the local model server "
                f"(endpoint: {self._endpoint_class}) after {attempt} "
                f"attempt{'s' if attempt > 1 else ''}. Is Ollama still running?"
            ) from exc

        obs.event(
            "agent.llm.error",
            logger=_log,
            level=logging.ERROR,
            status_code=status_code,
            model=self.config.model,
            attempts=attempt,
            retryable=retryable,
            exc_info=True,
        )
        hint = ""
        if status_code == _HTTP_NOT_FOUND:
            hint = f" Pull the model first: 'ollama pull {self.config.model}'."
        raise AgentError(f"Model server error (HTTP {status_code}).{hint}") from exc

    def _force_final_answer(
        self, scratchpad: list[ChatCompletionMessageParam], question: str
    ) -> str:
        # The question is restated here because by this point it is the oldest
        # message in the scratchpad, behind every step that has been taken, and
        # the model answers the most recent thing instead. Asked for
        # 2 ** 11 - 48 with four questions behind it, the agent had the right
        # figure out of calculate at step 2, drifted onto the previous
        # question's file, and the forced reply came back "agent.py contains
        # 909 lines of code".
        #
        # Not the change measured and reverted on 2026-10-03: that one restated
        # the question after every observation and cost two arithmetic answers.
        # This message exists only once the budget is already gone.
        scratchpad.append(
            _user(
                f"You have used all {self.config.max_steps} available steps. "
                f"The question you are answering is: {question}\n"
                "Reply now with 'Thought:' followed by 'Final Answer:' only, "
                "answering that question with what you already know. If the "
                "Observations do not support one or more requested details, state "
                "exactly which details remain unverified instead of guessing. Do "
                "not request another tool."
            )
        )
        reply = self._complete(scratchpad, stop=False)
        step = _parse(reply)
        self.last_trace.append(step)
        self._log_policy_violations(step, len(self.last_trace))
        if step.final_answer:
            return step.final_answer
        # Plain prose with no markers is still usable, which is what this path
        # is for. A reply that opens a ReAct block is not: told to answer from
        # the Observations, the model replied "Thought: The question asks for 2
        # to the power of 11 minus 48.\nAction: calculate" -- a tool request at
        # the one step where tools are refused -- and the loop printed it to
        # the user as the answer. The reply is kept in Step.raw and in the log;
        # the caller gets the admission, which is what actually happened.
        if reply.strip() and not _BLOCK_START_RE.search(reply):
            return reply.strip()
        return "I ran out of reasoning steps before reaching an answer."

    def _remember(self, question: str, answer: str) -> str:
        self.history.append(_user(question))
        # Stored in the shape the next turn is required to reply in. The
        # history held plain prose, and the longer it grew the harder it pulled
        # the model into answering conversationally -- which the format guard
        # then rejected, taking the content with it. Both settled drifts begin
        # exactly there: asked for 2 ** 11 - 48 with four questions behind it
        # the model opened with "2 to the power of 11 is 2048, and that minus
        # 48 is 2000", and asked for the weather with seven behind it, "I don't
        # have a built-in way to look up current weather conditions". Right,
        # and in the second case the honest answer, both discarded for want of
        # a prefix -- after which the turn wandered onto the previous
        # question's subject and answered that instead.
        #
        # Every past turn now demonstrates the format rather than arguing
        # against it. Nothing unverified is reintroduced, and the answer handed
        # back to the caller is unchanged.
        self.history.append(_assistant(f"Final Answer: {answer}"))
        return answer

    def _trace(self, iteration: int, step: Step) -> None:
        if not self.config.verbose:
            return
        self._print(f"\n  [step {iteration}]")
        if step.thought:
            self._print(f"  Thought      : {step.thought}")
        if step.action:
            self._print(f"  Action       : {step.action}")
            self._print(f"  Action Input : {step.action_input or '(none)'}")
        if not step.thought and not step.action and step.final_answer is None:
            self._print(f"  (unparsed reply) {step.raw[:200]}")

    def _trace_observation(self, observation: str) -> None:
        if self.config.verbose:
            # The same cap the prompt gets, from the same setting, so the trace
            # cannot disagree with what the model was actually given. One
            # read_file scrolled 257 numbered lines past a demo screen while
            # the model saw the first 35; the log keeps the whole observation.
            shown = cap_observation(observation, self.config.max_observation_tokens)
            self._print(f"  Observation  : {shown}")
