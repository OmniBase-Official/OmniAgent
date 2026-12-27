"""The one-shot capability probe, against a fake server and nothing else.

No test opens a socket: ``socket.socket.connect`` is made to fail the test, and the HTTP layer is
replaced below the agent's real safe client. That means the real ``build_local_http_client`` (no
proxy from the environment, no redirects, ``LoopbackOnlyTransport``) and the real OpenAI SDK
(``max_retries=0``) run for every request, and only the last hop, ``httpx.HTTPTransport``, is
answered by ``FakeServer``. The probe is never pointed at a real model server by a test.

The canaries are the ones of the end-to-end canary tests: the prompt, the reply, the argument
values, the text of an error, a response body and a response header must reach no sink (stdout,
stderr, any log record, any file), in any of the forms those tests check.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import socket
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

import agent
import tools
from tests.records_support import make_repo, run_git
from tests.test_canary_end_to_end import _as_bytes, _Tap, _tree
from tests.test_canary_paths import REGISTRY, scan

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import capability_probe as probe

DIGEST = "05ba6fe701c5cb9d8e903c4514b75b70e655ff4936368b1fc2cfeb9356156cbf"
OTHER_DIGEST = "f" * 64
URL = "http://127.0.0.1:11434/v1"
LOCK = probe.LOCK_NAME
COMPLETION_PATH = "/v1/chat/completions"


def _text(role: str) -> str:
    return REGISTRY[role].text


def tags(model: str = "omniagent-v2:latest", digest: str = DIGEST) -> dict[str, Any]:
    return {"models": [{"name": model, "model": model, "digest": digest, "size": 1}]}


def completion(
    *,
    name: str | None = "probe_echo",
    arguments: str = '{"text": "ping"}',
    content: str | None = "",
    finish: str = "tool_calls",
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if name is not None:
        message["tool_calls"] = [
            {"id": "call_1", "type": "function", "function": {"name": name, "arguments": arguments}}
        ]
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 0,
        "model": "omniagent-v2",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


Reply = dict[str, Any] | BaseException | Callable[[httpx.Request], httpx.Response]


class CountingStream(httpx.SyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self.chunks = chunks
        self.bytes_yielded = 0

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self.chunks:
            self.bytes_yielded += len(chunk)
            yield chunk

    def close(self) -> None:
        self.chunks = ()


@dataclass
class FakeServer:
    """Answers the three paths the probe may use, and remembers every request."""

    version: Reply = field(default_factory=lambda: {"version": "0.40.25"})
    models: Reply = field(default_factory=tags)
    reply: Reply = field(default_factory=completion)
    lock_path: Path | None = None
    requests: list[httpx.Request] = field(default_factory=list)
    lock_present_during: list[bool] = field(default_factory=list)
    served: list[bytes] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.lock_present_during.append(bool(self.lock_path and self.lock_path.exists()))
        path = request.url.path
        answer = {"/api/version": self.version, "/api/tags": self.models}.get(path, self.reply)
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer):
            return answer(request)
        response = httpx.Response(200, json=answer, request=request)
        self.served.append(response.content)
        return response

    def completions(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == COMPLETION_PATH]

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


@dataclass
class Outcome:
    code: int
    out: bytes
    err: bytes
    records: bytes
    new_files: dict[str, bytes]
    server: FakeServer
    repo: Path
    clients: list[httpx.Client]


def base_arguments(model: str = "omniagent-v2") -> list[str]:
    return ["--model", model, "--expect-digest", DIGEST, "--base-url", URL]


def run_probe(  # noqa: PLR0913 - one knob per thing a probe test changes
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfdbinary: pytest.CaptureFixture[bytes],
    server: FakeServer | None = None,
    *,
    arguments: list[str] | None = None,
    repository: Callable[[Path], Path] | None = None,
) -> Outcome:
    def no_socket(*_: object, **__: object) -> None:
        pytest.fail("a test opened a socket")

    monkeypatch.setattr(socket.socket, "connect", no_socket)
    server = server or FakeServer()
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda _self, request: server.handle(request)
    )
    repo = make_repo(tmp_path, commit=True)
    server.lock_path = repo / ".git" / LOCK
    clients: list[httpx.Client] = []

    def spying_factory(timeout: float) -> httpx.Client:
        client = agent.build_local_http_client(timeout)
        clients.append(client)
        return client

    tap = _Tap()
    root = logging.getLogger()
    previous = root.level
    root.addHandler(tap)
    root.setLevel(logging.DEBUG)
    before = _tree(tmp_path)
    capfdbinary.readouterr()
    try:
        try:
            code = probe.main(
                base_arguments() if arguments is None else arguments,
                repository=repository(repo) if repository else repo,
                http_client_factory=spying_factory,
            )
        except SystemExit as stop:
            code = int(stop.code or 0)
    finally:
        root.removeHandler(tap)
        root.setLevel(previous)
    out, err = capfdbinary.readouterr()
    after = _tree(tmp_path)
    return Outcome(
        code=code,
        out=out,
        err=err,
        records=tap.data(),
        new_files={p: d for p, d in after.items() if before.get(p) != d},
        server=server,
        repo=repo,
        clients=clients,
    )


@pytest.fixture
def probe_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes]
) -> Callable[..., Outcome]:
    def run(server: FakeServer | None = None, **keywords: Any) -> Outcome:
        return run_probe(tmp_path, monkeypatch, capfdbinary, server, **keywords)

    return run


def lock_of(outcome: Outcome) -> Path:
    return outcome.repo / ".git" / LOCK


def text(outcome: Outcome) -> str:
    return outcome.out.decode("utf-8")


# --------------------------------------------------------------------------- #
# what a good run says
# --------------------------------------------------------------------------- #


def test_a_good_run_sends_exactly_one_completion_and_prints_the_fixed_summary(
    probe_run: Callable[..., Outcome],
) -> None:
    run = probe_run()

    assert run.code == 0
    assert len(run.server.completions()) == 1
    assert run.server.paths() == ["/api/version", "/api/tags", COMPLETION_PATH]
    assert text(run).splitlines() == [
        "ollama_version=0.40.25",
        f"model=omniagent-v2 digest={DIGEST}",
        "digest_matches=yes",
        "structured_call=yes",
        "finish_reason=tool_calls",
        "tool=probe_echo",
        "schema=valid",
    ]
    assert run.err == b""
    assert not lock_of(run).exists()
    assert run.new_files == {}


@pytest.mark.parametrize(
    ("reply", "lines"),
    [
        (
            completion(arguments='{"text": 3}'),
            [
                "structured_call=yes",
                "finish_reason=tool_calls",
                "tool=probe_echo",
                "schema=invalid",
            ],
        ),
        (
            completion(arguments='{"text": "a", "extra": "b"}'),
            [
                "structured_call=yes",
                "finish_reason=tool_calls",
                "tool=probe_echo",
                "schema=invalid",
            ],
        ),
        (
            completion(arguments="not json at all"),
            [
                "structured_call=yes",
                "finish_reason=tool_calls",
                "tool=probe_echo",
                "schema=invalid",
            ],
        ),
        (
            completion(arguments='["text"]'),
            [
                "structured_call=yes",
                "finish_reason=tool_calls",
                "tool=probe_echo",
                "schema=invalid",
            ],
        ),
        (
            completion(arguments="{" + '"text":"' + "x" * 5000 + '"}'),
            [
                "structured_call=yes",
                "finish_reason=tool_calls",
                "tool=probe_echo",
                "schema=invalid",
            ],
        ),
        (
            completion(name="read_file", arguments='{"text": "ping"}'),
            ["structured_call=yes", "finish_reason=tool_calls", "tool=read_file", "schema=invalid"],
        ),
        (
            completion(name=None, content="I will not call it.", finish="stop"),
            ["structured_call=no", "finish_reason=stop", "tool=none", "schema=none"],
        ),
    ],
    ids=[
        "wrong-type",
        "extra-key",
        "not-json",
        "not-an-object",
        "too-long",
        "other-tool",
        "no-call",
    ],
)
def test_the_summary_says_whether_a_valid_call_came_back(
    probe_run: Callable[..., Outcome], reply: dict[str, Any], lines: list[str]
) -> None:
    run = probe_run(FakeServer(reply=reply))

    assert run.code == 0
    assert text(run).splitlines()[3:] == lines
    assert len(run.server.completions()) == 1


def test_text_from_the_server_is_bounded_and_shown_without_control_characters(
    probe_run: Callable[..., Outcome],
) -> None:
    hostile = "tool\x1b[31m\u00e9\n" + "z" * 500
    server = FakeServer(
        version={"version": "0.1\x00\x1b" + "9" * 200},
        reply=completion(name=hostile, finish="stop\r\nforged: line"),
    )

    run = probe_run(server)

    lines = text(run).splitlines()
    assert len(lines) == 7, "a server cannot add a line"
    assert all(len(line) <= 90 for line in lines)
    assert all(char.isascii() and (char.isprintable()) for line in lines for char in line)
    assert lines[0].startswith("ollama_version=0.1??")
    assert "tool=tool?[31m??" in lines[5]
    assert "forged" not in text(run).replace("finish_reason=stop??forged: line", "")


# --------------------------------------------------------------------------- #
# the inputs
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("missing", ["--model", "--expect-digest", "--base-url"])
def test_each_required_input_has_no_default(
    probe_run: Callable[..., Outcome], missing: str
) -> None:
    arguments = base_arguments()
    index = arguments.index(missing)
    del arguments[index : index + 2]

    run = probe_run(arguments=arguments)

    assert run.code == 2
    assert run.server.requests == []
    assert not lock_of(run).exists()
    assert b"bad or missing arguments" in run.err


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com:11434/v1",
        "http://localhost:11434/v1",
        "https://127.0.0.1:11434/v1",
        "http://10.0.0.5:11434/v1",
        "http://0.0.0.0:11434/v1",
        "http://user:secret@127.0.0.1:11434/v1",
        "http://127.0.0.1:11434/v1?x=1",
        "http://[::ffff:127.0.0.1]:11434/v1",
        "ftp://127.0.0.1/v1",
    ],
)
def test_an_endpoint_that_is_not_loopback_http_sends_nothing(
    probe_run: Callable[..., Outcome], url: str
) -> None:
    run = probe_run(
        arguments=["--model", "omniagent-v2", "--expect-digest", DIGEST, "--base-url", url]
    )

    assert run.code == 2
    assert run.server.requests == []
    assert not lock_of(run).exists()
    assert text(run) == "refused: --base-url is not a loopback endpoint\n"


@pytest.mark.parametrize("digest", ["", "abc", "z" * 64, "sha256:" + "a" * 63, " "])
def test_a_digest_that_is_not_a_sha256_is_refused_before_anything_happens(
    probe_run: Callable[..., Outcome], digest: str
) -> None:
    run = probe_run(
        arguments=["--model", "omniagent-v2", "--expect-digest", digest, "--base-url", URL]
    )

    assert run.code == 2
    assert run.server.requests == []
    assert not lock_of(run).exists()


@pytest.mark.parametrize("spelling", [DIGEST, "sha256:" + DIGEST, DIGEST.upper()])
def test_a_digest_may_be_written_with_the_prefix_or_in_capitals(
    probe_run: Callable[..., Outcome], spelling: str
) -> None:
    run = probe_run(
        arguments=["--model", "omniagent-v2", "--expect-digest", spelling, "--base-url", URL]
    )

    assert run.code == 0
    assert len(run.server.completions()) == 1


# --------------------------------------------------------------------------- #
# the lock
# --------------------------------------------------------------------------- #


def test_an_existing_lock_stops_everything_and_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    server = FakeServer()
    held = {"seen": False}

    original = probe.take_lock

    def lock_already_there(directory: Path) -> Path:
        (directory / LOCK).write_text("another run", encoding="utf-8")
        held["seen"] = True
        return original(directory)

    monkeypatch.setattr(probe, "take_lock", lock_already_there)
    run = run_probe(tmp_path, monkeypatch, capfdbinary, server)

    assert held["seen"]
    assert run.code == 1
    assert server.requests == []
    assert (
        lock_of(run).read_text(encoding="utf-8") == "another run"
    ), "someone else's lock was removed"
    assert text(run) == f"refused: {LOCK} exists, so a model run may be in progress\n"


def test_a_failed_lock_token_write_removes_the_new_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_write(_descriptor: int, _data: bytes) -> int:
        raise OSError("synthetic write failure")

    monkeypatch.setattr(os, "write", fail_write)

    with pytest.raises(probe.Stop) as caught:
        probe.take_lock(tmp_path, token=str(tmp_path))

    assert caught.value.code == probe.EXIT_REFUSED
    assert caught.value.line == f"refused: {LOCK} could not be created"
    assert not (tmp_path / LOCK).exists()


def test_the_lock_exists_for_every_request_and_is_gone_afterwards(
    probe_run: Callable[..., Outcome],
) -> None:
    run = probe_run()

    assert run.server.lock_present_during == [True, True, True]
    assert not lock_of(run).exists()


def test_the_lock_is_the_one_of_the_main_checkout_even_from_a_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    def worktree(repo: Path) -> Path:
        tree = repo / ".scratch" / "tree"
        assert run_git(repo, "worktree", "add", "-q", str(tree), "-b", "side").returncode == 0
        return tree

    run = run_probe(tmp_path, monkeypatch, capfdbinary, repository=worktree)

    assert run.code == 0
    assert run.server.lock_present_during == [True, True, True]
    assert not lock_of(run).exists()


@pytest.mark.parametrize(
    "server",
    [
        FakeServer(),
        FakeServer(models=tags(digest=OTHER_DIGEST)),
        FakeServer(models={"models": []}),
        FakeServer(version=httpx.ConnectError("refused")),
        FakeServer(models=httpx.ReadTimeout("slow")),
        FakeServer(reply=httpx.ConnectError("refused")),
        FakeServer(reply=httpx.ReadTimeout("slow")),
        FakeServer(reply=lambda r: httpx.Response(500, request=r, text="boom")),
        FakeServer(reply=KeyboardInterrupt()),
        FakeServer(version=KeyboardInterrupt()),
        FakeServer(models=RuntimeError("anything at all")),
    ],
    ids=[
        "success",
        "digest-mismatch",
        "tag-missing",
        "version-unreachable",
        "tags-timeout",
        "completion-unreachable",
        "completion-timeout",
        "completion-500",
        "ctrl-c-in-completion",
        "ctrl-c-in-version",
        "unexpected-error",
    ],
)
def test_the_lock_is_removed_however_the_run_ends(
    probe_run: Callable[..., Outcome], server: FakeServer
) -> None:
    run = probe_run(server)

    assert not lock_of(run).exists()
    assert True in run.server.lock_present_during


def test_ctrl_c_ends_with_a_fixed_line_and_the_cancelled_code(
    probe_run: Callable[..., Outcome],
) -> None:
    run = probe_run(FakeServer(reply=KeyboardInterrupt()))

    assert run.code == 130
    assert text(run).endswith("cancelled\n")
    assert len(run.server.completions()) == 1


def test_a_lock_that_cannot_be_removed_is_reported_and_fails(
    probe_run: Callable[..., Outcome], monkeypatch: pytest.MonkeyPatch
) -> None:
    def cannot(_self: Path, *_: object, **__: object) -> None:
        raise PermissionError("busy")

    monkeypatch.setattr(Path, "unlink", cannot)

    run = probe_run()

    assert run.code == 3
    assert f"{LOCK} could not be removed" in text(run)
    monkeypatch.undo()
    lock_of(run).unlink()


# --------------------------------------------------------------------------- #
# the checks before the request
# --------------------------------------------------------------------------- #


def test_a_digest_that_differs_sends_no_completion_and_prints_what_was_seen(
    probe_run: Callable[..., Outcome],
) -> None:
    run = probe_run(FakeServer(models=tags(digest=OTHER_DIGEST)))

    assert run.code == 1
    assert run.server.completions() == []
    lines = text(run).splitlines()
    assert lines[0] == "ollama_version=0.40.25"
    assert lines[1] == f"model=omniagent-v2 digest={OTHER_DIGEST}"
    assert lines[-1] == "refused: the digest on the server differs from --expect-digest"


@pytest.mark.parametrize(
    ("models", "code", "line"),
    [
        ({"models": []}, 1, "refused: the model tag is not on the server"),
        (tags(model="qwen2.5-coder:7b"), 1, "refused: the model tag is not on the server"),
        ({"models": "not a list"}, 3, "failed: the server's reply was not understood"),
        ({}, 3, "failed: the server's reply was not understood"),
    ],
    ids=["none", "other-model", "not-a-list", "no-key"],
)
def test_a_missing_model_tag_sends_no_completion(
    probe_run: Callable[..., Outcome], models: dict[str, Any], code: int, line: str
) -> None:
    run = probe_run(FakeServer(models=models))

    assert run.code == code
    assert text(run).splitlines()[-1] == line
    assert run.server.completions() == []
    assert not lock_of(run).exists()


def test_a_tag_with_two_different_digests_is_refused(probe_run: Callable[..., Outcome]) -> None:
    both = {"models": tags()["models"] + tags(model="omniagent-v2", digest=OTHER_DIGEST)["models"]}

    run = probe_run(FakeServer(models=both))

    assert run.code == 1
    assert run.server.completions() == []


def test_the_latest_tag_is_the_same_model_as_the_bare_name(
    probe_run: Callable[..., Outcome],
) -> None:
    run = probe_run(arguments=base_arguments("omniagent-v2:latest"))

    assert run.code == 0
    assert len(run.server.completions()) == 1


def test_a_dry_run_checks_everything_and_sends_no_completion(
    probe_run: Callable[..., Outcome],
) -> None:
    run = probe_run(arguments=[*base_arguments(), "--dry-run"])

    assert run.code == 0
    assert run.server.paths() == ["/api/version", "/api/tags"]
    assert run.server.lock_present_during == [True, True]
    assert text(run).splitlines()[-1] == "dry_run=yes: no completion request was sent"
    assert not lock_of(run).exists()


def test_a_lock_that_cannot_be_removed_is_reported_after_a_dry_run_too(
    probe_run: Callable[..., Outcome], monkeypatch: pytest.MonkeyPatch
) -> None:
    def cannot(_self: Path, *_: object, **__: object) -> None:
        raise PermissionError("busy")

    monkeypatch.setattr(Path, "unlink", cannot)

    run = probe_run(arguments=[*base_arguments(), "--dry-run"])

    assert run.code == 3
    assert f"{LOCK} could not be removed" in text(run)
    monkeypatch.undo()
    lock_of(run).unlink()


def test_a_dry_run_still_stops_on_a_digest_that_differs(
    probe_run: Callable[..., Outcome],
) -> None:
    run = probe_run(
        FakeServer(models=tags(digest=OTHER_DIGEST)), arguments=[*base_arguments(), "--dry-run"]
    )

    assert run.code == 1
    assert run.server.completions() == []


# --------------------------------------------------------------------------- #
# the one request
# --------------------------------------------------------------------------- #


def test_the_request_is_the_fixed_prompt_and_one_harmless_function_and_nothing_else(
    probe_run: Callable[..., Outcome],
) -> None:
    run = probe_run()

    (request,) = run.server.completions()
    body = json.loads(request.content)
    assert set(body) == {"model", "messages", "tools", "temperature", "max_tokens"}
    assert body["model"] == "omniagent-v2"
    assert body["messages"] == [{"role": "user", "content": probe.PROMPT}]
    assert body["temperature"] == 0
    assert body["max_tokens"] == probe.MAX_REPLY_TOKENS
    (tool,) = body["tools"]
    assert tool["function"]["name"] == "probe_echo"
    assert tool["function"]["parameters"]["properties"] == {"text": {"type": "string"}}
    assert tool["function"]["parameters"]["additionalProperties"] is False
    assert "stream" not in body


@pytest.mark.parametrize(
    "reply",
    [
        lambda r: httpx.Response(500, request=r, text="server error"),
        lambda r: httpx.Response(429, request=r, text="busy"),
        lambda r: httpx.Response(503, request=r, text="loading"),
        lambda r: httpx.Response(408, request=r, text="slow"),
    ],
    ids=["500", "429", "503", "408"],
)
def test_a_status_the_sdk_would_retry_is_not_retried(
    probe_run: Callable[..., Outcome], reply: Callable[[httpx.Request], httpx.Response]
) -> None:
    run = probe_run(FakeServer(reply=reply))

    assert len(run.server.completions()) == 1, "the SDK retried"
    assert run.code == 3
    assert text(run).splitlines()[-1].startswith("failed: the server answered HTTP ")


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("x"), httpx.ReadTimeout("x"), httpx.RemoteProtocolError("x")],
    ids=["connect", "timeout", "protocol"],
)
def test_a_connection_error_is_not_retried(
    probe_run: Callable[..., Outcome], error: Exception
) -> None:
    run = probe_run(FakeServer(reply=error))

    assert len(run.server.completions()) == 1
    assert run.code == 3
    assert text(run).count("\n") == 3 + 1


@pytest.mark.parametrize(
    ("error", "line"),
    [
        (httpx.ConnectError("x"), "failed: could not connect to the server"),
        (httpx.ReadTimeout("x"), "failed: the request timed out"),
    ],
    ids=["connect", "timeout"],
)
def test_a_failure_is_one_fixed_line(
    probe_run: Callable[..., Outcome], error: Exception, line: str
) -> None:
    run = probe_run(FakeServer(reply=error))

    assert text(run).splitlines()[-1] == line
    assert run.err == b""


def test_the_timeout_is_finite_and_bounded(probe_run: Callable[..., Outcome]) -> None:
    run = probe_run()

    for request in run.server.requests:
        timeouts = request.extensions["timeout"]
        assert all(0 < value <= probe.TIMEOUT_SECONDS for value in timeouts.values()), timeouts
    assert 0 < probe.TIMEOUT_SECONDS <= 300


def test_a_redirect_is_not_followed(probe_run: Callable[..., Outcome]) -> None:
    def redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            307, request=request, headers={"location": "http://127.0.0.1:9/api/tags"}
        )

    run = probe_run(FakeServer(version=redirect))

    assert run.code == 3
    assert run.server.paths() == ["/api/version"]
    assert run.server.completions() == []


def test_a_proxy_from_the_environment_is_ignored_and_the_agents_safe_client_is_used(
    probe_run: Callable[..., Outcome], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.setenv(name, "http://203.0.113.9:3128")

    run = probe_run()

    assert run.code == 0
    assert len(run.clients) == 1
    (client,) = run.clients
    assert client.trust_env is False
    assert client.follow_redirects is False
    assert not client._mounts
    assert type(client._transport) is agent.LoopbackOnlyTransport
    assert {r.url.host for r in run.server.requests} == {"127.0.0.1"}


def test_the_probe_builds_its_client_with_the_agents_own_function() -> None:
    default = inspect.signature(probe.main).parameters["http_client_factory"].default
    assert default is agent.build_local_http_client


def test_an_oversized_reply_stops_reading_at_one_byte_over_the_limit(
    probe_run: Callable[..., Outcome],
) -> None:
    stream = CountingStream((b"x" * (probe.MAX_BODY_BYTES + 1), b"tail"))
    server = FakeServer(
        version=lambda request: httpx.Response(200, request=request, stream=stream)
    )

    run = probe_run(server)

    assert run.code == probe.EXIT_FAILED
    assert text(run).splitlines()[-1] == "failed: the server's reply was not understood"
    assert stream.bytes_yielded == probe.MAX_BODY_BYTES + 1
    assert server.paths() == ["/api/version"]
    assert not lock_of(run).exists()


def test_a_reply_exactly_at_the_body_limit_is_accepted(
    probe_run: Callable[..., Outcome],
) -> None:
    prefix = b'{"version":"0.40.25","padding":"'
    suffix = b'"}'
    body = prefix + b"x" * (probe.MAX_BODY_BYTES - len(prefix) - len(suffix)) + suffix
    stream = CountingStream((body,))
    server = FakeServer(
        version=lambda request: httpx.Response(200, request=request, stream=stream)
    )

    run = probe_run(server)

    assert len(body) == probe.MAX_BODY_BYTES
    assert run.code == probe.EXIT_OK
    assert stream.bytes_yielded == probe.MAX_BODY_BYTES
    assert server.paths() == ["/api/version", "/api/tags", COMPLETION_PATH]


# --------------------------------------------------------------------------- #
# nothing is executed, nothing is kept
# --------------------------------------------------------------------------- #


def test_the_returned_call_is_never_executed(
    probe_run: Callable[..., Outcome], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "must-not-be-read.txt"
    target.write_text("CONTENT", encoding="utf-8")
    called: list[str] = []

    def never(*args: object, **kwargs: object) -> str:
        called.append("run_tool")
        return "ran"

    monkeypatch.setattr(tools, "run_tool", never)
    monkeypatch.setattr(tools, "dispatch", never)
    monkeypatch.setattr(agent, "dispatch", never)
    reply = completion(name="read_file", arguments=json.dumps({"path": str(target)}))

    run = probe_run(FakeServer(reply=reply))

    assert run.code == 0
    assert called == []
    assert text(run).splitlines()[-2:] == ["tool=read_file", "schema=invalid"]
    assert b"CONTENT" not in run.out + run.err + run.records
    assert "run_tool" not in vars(probe), "the probe has no way to run a tool"
    assert "subprocess" not in vars(probe)


def test_nothing_from_the_prompt_the_reply_the_arguments_or_an_error_reaches_a_sink(
    probe_run: Callable[..., Outcome], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(probe, "PROMPT", f"synthetic text {_text('USERPROMPT')}")
    reply = completion(
        content=_text("THOUGHT"),
        arguments=json.dumps({"text": _text("ARGUMENT")}, ensure_ascii=False),
    )
    server = FakeServer(reply=reply)

    run = probe_run(server)

    assert run.code == 0
    # The canaries went through the path: the request carried the prompt, the reply the rest.
    assert _text("USERPROMPT").encode() in run.server.completions()[0].content
    assert _text("THOUGHT").encode() in run.server.served[-1]
    assert (
        _text("ARGUMENT").encode() in run.server.served[-1] or b"\\u00e9" in run.server.served[-1]
    )
    sinks = {
        "stdout": run.out,
        "stderr": run.err,
        "log-records": run.records,
        "new-files": _as_bytes(run.new_files),
    }
    leaks = [f"{sink}/{found}" for sink, data in sinks.items() for found in scan(data)]
    assert not leaks, "canary leaked (sink/role/form): " + ", ".join(sorted(leaks))
    assert run.new_files == {}


@pytest.mark.parametrize(
    "server",
    [
        lambda: FakeServer(reply=httpx.ConnectError(_text("ERRORTEXT"))),
        lambda: FakeServer(reply=httpx.ReadTimeout(_text("ERRORTEXT"))),
        lambda: FakeServer(
            reply=lambda r: httpx.Response(
                500,
                request=r,
                headers=[(b"x-detail", _text("HEADER").encode())],
                content=_text("BODY").encode(),
            )
        ),
        lambda: FakeServer(version=httpx.ConnectError(_text("ERRORTEXT"))),
        lambda: FakeServer(models=httpx.ReadTimeout(_text("ERRORTEXT"))),
        lambda: FakeServer(
            version=lambda r: httpx.Response(
                503,
                request=r,
                headers=[(b"x-detail", _text("HEADER").encode())],
                content=_text("BODY").encode(),
            )
        ),
        lambda: FakeServer(models=RuntimeError(_text("ERRORTEXT"))),
        lambda: FakeServer(
            version=lambda r: httpx.Response(200, request=r, content=_text("BODY").encode())
        ),
        lambda: FakeServer(version={"version": "1"}, models=tags(model=_text("CAUSE"))),
    ],
    ids=[
        "connect",
        "timeout",
        "http-500-body-and-header",
        "version-unreachable",
        "tags-timeout",
        "version-503-body-and-header",
        "unexpected",
        "version-not-json",
        "other-tag",
    ],
)
def test_no_error_text_body_or_header_reaches_a_sink(
    probe_run: Callable[..., Outcome], server: Callable[[], FakeServer]
) -> None:
    run = probe_run(server())

    assert run.code != 0
    sinks = {
        "stdout": run.out,
        "stderr": run.err,
        "log-records": run.records,
        "new-files": _as_bytes(run.new_files),
    }
    leaks = [f"{sink}/{found}" for sink, data in sinks.items() for found in scan(data)]
    assert not leaks, "canary leaked (sink/role/form): " + ", ".join(sorted(leaks))
    assert not lock_of(run).exists()


def test_the_probe_writes_no_file_and_no_log_handler_is_added(
    probe_run: Callable[..., Outcome],
) -> None:
    before = list(logging.getLogger("omniagent").handlers)

    run = probe_run()

    assert run.new_files == {}
    assert list(logging.getLogger("omniagent").handlers) == before
    assert run.err == b""
