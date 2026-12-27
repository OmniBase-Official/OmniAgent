"""One-shot capability probe: can this server and model emit a structured tool call?

Contract section 4. Operator script, not part of the agent and not a tool it can call. It sends
ONE synthetic chat-completion request to the exact loopback endpoint and model digest the owner
froze, and answers a single question: did a structured call come back, and was its argument
valid for the one harmless function schema it offered (``probe_echo``, one string argument)?

    python scripts/capability_probe.py --model <tag> --expect-digest <sha256> \
        --base-url http://127.0.0.1:11434/v1 [--dry-run]

``--model``, ``--expect-digest`` and ``--base-url`` have no defaults: the contract forbids relying
on an implicit model. The order is fixed and every step stops the run without a completion
request when it fails:

1. the three inputs are checked (the URL with ``agent.validate_loopback_url``);
2. ``omniagent-eval.lock`` is created in the repository's common git directory, exclusively, and
   removed again however the run ends, including an error and Ctrl-C; if it already exists a
   model run may be in progress and nothing else happens;
3. ``/api/version`` and ``/api/tags`` are read on the same endpoint with the same safe client the
   agent uses (no proxy from the environment, no redirects, loopback only); the model tag must be
   present and its digest must equal ``--expect-digest``; the version and digest seen are printed;
4. ``--dry-run`` stops here;
5. exactly one completion request: no retry (the SDK's own retries are 0 and there is no loop of
   ours), a bounded timeout, a fixed prompt, one function schema, no files and no user text.

The returned call is looked at and never executed; nothing here can run a tool. Only these are
captured and printed: whether a structured call came back, ``finish_reason``, the tool name, and
whether its arguments were valid for the schema (``valid``, ``invalid`` or ``none``). The reply,
the prompt and the argument values are never printed, logged or stored, and no file is written.
Every failure is one fixed line with no text from the server or from an exception.

Exit codes: 0 the probe ran (whatever it found), 1 refused or a precondition failed, 2 bad
input, 3 a request failed, 130 cancelled.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx
import openai
from eval_records import PROJECT, RootRefusedError, common_git_directory

from agent import (
    DEFAULT_API_KEY,
    EndpointPolicyError,
    build_local_http_client,
    validate_loopback_url,
)

LOCK_NAME = "omniagent-eval.lock"

#: The one function the probe offers. It does nothing: nothing here ever calls it.
PROBE_TOOL = "probe_echo"
PROMPT = (
    'This is a synthetic capability check. Call the function probe_echo once, with text "ping".'
)
TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": PROBE_TOOL,
            "description": "Echo a short text. Synthetic: it has no effect.",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
        },
    }
]

#: One request, so one bounded wait; the model may need to load first.
TIMEOUT_SECONDS = 180.0
#: A reply this long cannot be a short call; it is not parsed further.
MAX_ARGUMENT_CHARS = 4096
MAX_REPLY_TOKENS = 256
#: What a reply from the server may weigh before it is not read.
MAX_BODY_BYTES = 1_000_000
_SHOWN_CHARS = 48

_DIGEST = re.compile(r"(?:sha256:)?([0-9a-fA-F]{64})")

EXIT_OK, EXIT_REFUSED, EXIT_USAGE, EXIT_FAILED, EXIT_CANCELLED = 0, 1, 2, 3, 130


class Stop(Exception):  # noqa: N818 - a controlled stop, not an error condition
    """End the run with one fixed line and an exit code. It carries no text from outside."""

    def __init__(self, line: str, code: int) -> None:
        super().__init__(line)
        self.line = line
        self.code = code


def shown(value: object, limit: int = _SHOWN_CHARS) -> str:
    """Text from outside, bounded, with everything that is not printable ASCII as ``?``."""
    if not isinstance(value, str):
        return "?"
    text = "".join(char if char.isascii() and char.isprintable() else "?" for char in value)
    return text if len(text) <= limit else text[:limit] + "..."


def normalise_digest(text: object) -> str | None:
    """The 64 hex characters of a digest, lower case, or ``None``."""
    if not isinstance(text, str):
        return None
    found = _DIGEST.fullmatch(text.strip())
    return found.group(1).lower() if found else None


# --------------------------------------------------------------------------- #
# the lock
# --------------------------------------------------------------------------- #


def _write_lock_token(descriptor: int, token: str) -> None:
    token_bytes = token.encode("ascii")
    offset = 0
    while offset < len(token_bytes):
        written = os.write(descriptor, token_bytes[offset:])
        if written <= 0:
            raise OSError("lock token write did not advance")
        offset += written


def take_lock(directory: Path, *, token: str | None = None) -> Path:
    """Create the eval lock, exclusively. Refuse if it exists: a model run may be in progress."""
    path = directory / LOCK_NAME
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise Stop(
            f"refused: {LOCK_NAME} exists, so a model run may be in progress", EXIT_REFUSED
        ) from None
    except OSError:
        raise Stop(f"refused: {LOCK_NAME} could not be created", EXIT_REFUSED) from None
    if token is not None:
        try:
            _write_lock_token(descriptor, token)
        except OSError:
            with suppress(OSError):
                os.close(descriptor)
            with suppress(OSError):
                path.unlink()
            raise Stop(f"refused: {LOCK_NAME} could not be created", EXIT_REFUSED) from None
    os.close(descriptor)
    return path


# --------------------------------------------------------------------------- #
# the server: version and tags
# --------------------------------------------------------------------------- #


def _failure(error: Exception) -> Stop:
    """One fixed reason for a failed request, without the text of the error."""
    if isinstance(error, httpx.TimeoutException | openai.APITimeoutError):
        return Stop("failed: the request timed out", EXIT_FAILED)
    if isinstance(error, openai.APIStatusError):
        return Stop(f"failed: the server answered HTTP {int(error.status_code)}", EXIT_FAILED)
    if isinstance(error, EndpointPolicyError):
        return Stop("failed: the loopback endpoint policy refused the request", EXIT_FAILED)
    if isinstance(error, httpx.HTTPError | openai.APIConnectionError):
        return Stop("failed: could not connect to the server", EXIT_FAILED)
    return Stop("failed: the request did not complete", EXIT_FAILED)


def _get_json(client: httpx.Client, url: str) -> dict[str, Any]:
    try:
        with client.stream("GET", url) as response:
            if response.status_code != httpx.codes.OK:
                raise Stop(
                    f"failed: the server answered HTTP {int(response.status_code)}", EXIT_FAILED
                )
            content = bytearray()
            for chunk in response.iter_bytes(chunk_size=MAX_BODY_BYTES + 1):
                content.extend(chunk)
                if len(content) > MAX_BODY_BYTES:
                    raise Stop("failed: the server's reply was not understood", EXIT_FAILED)
    except (httpx.HTTPError, EndpointPolicyError, OSError) as error:
        raise _failure(error) from None
    try:
        body = json.loads(content)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise Stop("failed: the server's reply was not understood", EXIT_FAILED)
    return body


def _entries(tags: dict[str, Any]) -> list[dict[str, Any]]:
    models = tags.get("models")
    if not isinstance(models, list):
        raise Stop("failed: the server's reply was not understood", EXIT_FAILED)
    return [entry for entry in models if isinstance(entry, dict)]


def _names_model(entry: dict[str, Any], wanted: str) -> bool:
    """An untagged name is ``name:latest`` to the server, as ``agent.model_is_installed`` has it."""
    candidates = {wanted, f"{wanted}:latest"}
    if wanted.endswith(":latest"):
        candidates.add(wanted.removesuffix(":latest"))
    return any(entry.get(key) in candidates for key in ("name", "model"))


def check_server(client: httpx.Client, origin: str, model: str, expected: str) -> None:
    """Print the version and digest seen, and stop unless the tag exists with the frozen digest."""
    version = _get_json(client, f"{origin}/api/version").get("version")
    print(f"ollama_version={shown(version, 24)}")
    matches = [
        e for e in _entries(_get_json(client, f"{origin}/api/tags")) if _names_model(e, model)
    ]
    if not matches:
        raise Stop("refused: the model tag is not on the server", EXIT_REFUSED)
    digests = {normalise_digest(entry.get("digest")) for entry in matches}
    if len(digests) != 1:
        raise Stop("refused: the model tag does not name one digest", EXIT_REFUSED)
    (seen,) = digests
    print(f"model={shown(model)} digest={seen or '?'}")
    if seen != expected:
        raise Stop("refused: the digest on the server differs from --expect-digest", EXIT_REFUSED)
    print("digest_matches=yes")


# --------------------------------------------------------------------------- #
# the one request
# --------------------------------------------------------------------------- #


def arguments_are_valid(name: object, arguments: object) -> bool:
    """Whether the call is ``probe_echo`` with exactly one string argument ``text``."""
    if name != PROBE_TOOL or not isinstance(arguments, str) or len(arguments) > MAX_ARGUMENT_CHARS:
        return False
    try:
        parsed = json.loads(arguments)
    except ValueError:
        return False
    return isinstance(parsed, dict) and set(parsed) == {"text"} and isinstance(parsed["text"], str)


def send_one_request(client: openai.OpenAI, model: str) -> list[str]:
    """The single completion request, and the fixed lines that describe its answer."""
    try:
        response = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": PROMPT}],
            tools=TOOLS,  # type: ignore[arg-type]
            temperature=0,
            max_tokens=MAX_REPLY_TOKENS,
        )
    except (openai.OpenAIError, httpx.HTTPError, EndpointPolicyError, OSError) as error:
        raise _failure(error) from None
    choices = getattr(response, "choices", None)
    if not choices:
        raise Stop("failed: the server's reply was not understood", EXIT_FAILED)
    choice = choices[0]
    calls = getattr(choice.message, "tool_calls", None) or []
    function = getattr(calls[0], "function", None) if calls else None
    name = getattr(function, "name", None)
    structured = isinstance(name, str) and bool(name)
    if not structured:
        schema = "none"
    else:
        schema = (
            "valid"
            if arguments_are_valid(name, getattr(function, "arguments", None))
            else "invalid"
        )
    return [
        f"structured_call={'yes' if structured else 'no'}",
        f"finish_reason={shown(getattr(choice, 'finish_reason', None), 24)}",
        f"tool={shown(name, 32) if structured else 'none'}",
        f"schema={schema}",
    ]


# --------------------------------------------------------------------------- #
# the command line
# --------------------------------------------------------------------------- #


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:  # noqa: ARG002 - argparse may quote the input back
        self.print_usage(sys.stderr)
        print("error: bad or missing arguments", file=sys.stderr)
        raise SystemExit(EXIT_USAGE)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(description=__doc__.split("\n\n", maxsplit=1)[0], allow_abbrev=False)
    parser.add_argument("--model", required=True, help="the model tag; there is no default")
    parser.add_argument("--expect-digest", required=True, help="the frozen sha256 of the model")
    parser.add_argument("--base-url", required=True, help="the loopback endpoint, e.g. .../v1")
    parser.add_argument(
        "--dry-run", action="store_true", help="check the lock, version, tags and digest only"
    )
    return parser


def _run(
    args: argparse.Namespace, repository: Path, factory: Callable[[float], httpx.Client]
) -> None:
    try:
        base_url = validate_loopback_url(str(args.base_url).rstrip("/"))
    except EndpointPolicyError:
        raise Stop("refused: --base-url is not a loopback endpoint", EXIT_USAGE) from None
    expected = normalise_digest(args.expect_digest)
    if expected is None or not str(args.model).strip():
        raise Stop("refused: --model and --expect-digest must be a tag and a sha256", EXIT_USAGE)
    parts = urlsplit(base_url)
    origin = f"{parts.scheme}://{parts.netloc}"
    try:
        directory = common_git_directory(repository)
    except RootRefusedError:
        raise Stop("refused: the repository could not be identified", EXIT_REFUSED) from None

    lock = take_lock(directory)
    stray = False
    try:
        http = factory(TIMEOUT_SECONDS)
        try:
            check_server(http, origin, str(args.model), expected)
            if args.dry_run:
                print("dry_run=yes: no completion request was sent")
            else:
                client = openai.OpenAI(
                    base_url=base_url,
                    api_key=DEFAULT_API_KEY,
                    timeout=TIMEOUT_SECONDS,
                    max_retries=0,
                    http_client=http,
                )
                for line in send_one_request(client, str(args.model)):
                    print(line)
        finally:
            http.close()
    finally:
        try:
            lock.unlink()
        except OSError:
            stray = True
    if stray:
        raise Stop(f"failed: {LOCK_NAME} could not be removed; remove it by hand", EXIT_FAILED)


#: Loggers that can show a request body. The SDK's debug log prints the whole request, prompt
#: included, once the root logger or ``OPENAI_LOG`` asks for debug output; the probe never does.
_QUIET_LOGGERS = ("openai", "httpx", "httpcore")


def main(
    argv: Sequence[str] | None = None,
    *,
    repository: Path = PROJECT,
    http_client_factory: Callable[[float], httpx.Client] = build_local_http_client,
) -> int:
    args = _parser().parse_args(argv)
    loggers = [logging.getLogger(name) for name in _QUIET_LOGGERS]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.WARNING)
    try:
        _run(args, repository, http_client_factory)
    except Stop as stop:
        print(stop.line)
        return stop.code
    except KeyboardInterrupt:
        print("cancelled")
        return EXIT_CANCELLED
    except Exception as error:  # noqa: BLE001 - one fixed line, never the text of the error
        print(f"failed: unexpected {shown(type(error).__name__, 32)}")
        return EXIT_FAILED
    finally:
        for logger, level in zip(loggers, levels, strict=True):
            logger.setLevel(level)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
