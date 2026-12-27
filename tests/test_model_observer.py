"""The real model observer, against a fake server and nothing else.

No test opens a socket: ``socket.socket.connect`` fails the test, and only the last hop,
``httpx.HTTPTransport.handle_request``, is answered by ``FakeServer``. The agent's real
``build_local_http_client`` (no proxy from the environment, no redirects, ``LoopbackOnlyTransport``)
runs for every request. No test points the observer at a real model server.
"""

from __future__ import annotations

import gzip
import json
import logging
import socket
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

import agent

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import model_observer as observer_module
from capability_probe import MAX_BODY_BYTES
from grounding_cohort import Preflight, _model_mismatch
from model_observer import (
    BAD_DIGEST,
    BAD_VERSION,
    NO_MODEL_TAG,
    NOT_LOOPBACK,
    NOT_OK,
    NOT_UNDERSTOOD,
    OBSERVER_TIMEOUT_SECONDS,
    REQUEST_FAILED,
    TAG_AMBIGUOUS,
    TAG_MISSING,
    TOO_LARGE,
    LoopbackModelObserver,
    ModelUnobservableError,
)

DIGEST = "05ba6fe701c5cb9d8e903c4514b75b70e655ff4936368b1fc2cfeb9356156cbf"
OTHER_DIGEST = "f" * 64
VERSION = "0.40.25"
TAG = "omniagent-v2"
BASE_URL = "http://127.0.0.1:11434/v1"
#: Not a valid version or digest, so every reply that carries it must be refused.
CANARY = "SERVERCANARY7Q!"

Reply = (
    dict[str, Any] | list[Any] | bytes | BaseException | Callable[[httpx.Request], httpx.Response]
)


def entry(name: str = f"{TAG}:latest", digest: object = DIGEST, **extra: object) -> dict[str, Any]:
    return {"name": name, "model": name, "digest": digest, **extra}


def tags(*entries: dict[str, Any]) -> dict[str, Any]:
    return {"models": list(entries) if entries else [entry()]}


@dataclass
class FakeServer:
    """Answers ``/api/version`` and ``/api/tags`` and remembers every request."""

    version: Reply = field(default_factory=lambda: {"version": VERSION})
    models: Reply = field(default_factory=tags)
    requests: list[httpx.Request] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = {"/api/version": self.version, "/api/tags": self.models}.get(request.url.path)
        if answer is None:
            body = json.dumps({"error": CANARY}).encode()
            return httpx.Response(404, stream=httpx.ByteStream(body), request=request)
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer):
            return answer(request)
        if isinstance(answer, bytes):
            return httpx.Response(200, stream=httpx.ByteStream(answer), request=request)
        return httpx.Response(
            200, stream=httpx.ByteStream(json.dumps(answer).encode()), request=request
        )

    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]


@dataclass
class AdvancingStream(httpx.SyncByteStream):
    chunks: tuple[bytes, ...]
    clock: list[float]
    advance_seconds: float
    yielded: int = 0

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self.chunks:
            self.clock[0] += self.advance_seconds
            self.yielded += 1
            yield chunk


@dataclass
class AdvancingAfterLastChunkStream(httpx.SyncByteStream):
    chunk: bytes
    clock: list[float]
    advance_seconds: float

    def __iter__(self) -> Iterator[bytes]:
        yield self.chunk
        self.clock[0] += self.advance_seconds


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> FakeServer:
    fake = FakeServer()

    def no_socket(_self: socket.socket, _address: object) -> None:
        raise AssertionError("a test opened a socket")

    monkeypatch.setattr(socket.socket, "connect", no_socket)
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda _self, request: fake.handle(request)
    )
    return fake


def observe(model_tag: str = TAG) -> tuple[str, str]:
    return LoopbackModelObserver(BASE_URL, model_tag)()


def refused(reason: str, model_tag: str = TAG) -> None:
    with pytest.raises(ModelUnobservableError) as caught:
        observe(model_tag)
    assert str(caught.value) == reason


def preflight(digest: str = DIGEST, version: str = VERSION) -> Preflight:
    return Preflight(
        commit="87a1297",
        tree_clean=True,
        model_tag=TAG,
        model_digest=f"sha256:{digest}",
        endpoint="loopback",
        runtime_version=version,
    )


# --------------------------------------------------------------------------- #
# what a served model looks like
# --------------------------------------------------------------------------- #


def test_the_observer_returns_the_preflight_form_of_digest_and_version(server: FakeServer) -> None:
    assert observe() == (f"sha256:{DIGEST}", VERSION)
    assert server.paths() == ["/api/version", "/api/tags"]
    assert {request.method for request in server.requests} == {"GET"}
    assert {request.url.host for request in server.requests} == {"127.0.0.1"}
    assert {request.url.port for request in server.requests} == {11434}


def test_a_matching_server_passes_the_cohort_check(server: FakeServer) -> None:
    assert _model_mismatch(preflight(), LoopbackModelObserver(BASE_URL, TAG)) is None


def test_a_fast_observer_call_finishes_within_its_total_deadline(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(observer_module, "monotonic", lambda: 0.0)

    assert LoopbackModelObserver(BASE_URL, TAG, timeout_seconds=2.0)() == (
        f"sha256:{DIGEST}",
        VERSION,
    )
    assert server.paths() == ["/api/version", "/api/tags"]


def test_streaming_across_both_gets_is_stopped_by_one_total_deadline(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]
    monkeypatch.setattr(observer_module, "monotonic", lambda: clock[0])

    def response(request: httpx.Request) -> httpx.Response:
        chunks: tuple[bytes, ...]
        if request.url.path == "/api/version":
            chunks = (b'{"version":', f'"{VERSION}"'.encode(), b"}")
        else:
            chunks = (b'{"models":[', json.dumps(entry()).encode() + b"]}")
        return httpx.Response(
            200,
            stream=AdvancingStream(chunks, clock, 0.6),
            request=request,
        )

    server.version = response
    server.models = response
    observer = LoopbackModelObserver(BASE_URL, TAG, timeout_seconds=2.0)

    with pytest.raises(ModelUnobservableError) as caught:
        observer()

    assert str(caught.value) == REQUEST_FAILED
    assert server.paths() == ["/api/version", "/api/tags"]


def test_total_deadline_refusal_maps_to_model_unobservable(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]
    monkeypatch.setattr(observer_module, "monotonic", lambda: clock[0])

    def response(request: httpx.Request) -> httpx.Response:
        chunks = (b'{"version":', f'"{VERSION}"'.encode(), b"}")
        return httpx.Response(
            200,
            stream=AdvancingStream(chunks, clock, 0.75),
            request=request,
        )

    server.version = response
    observer = LoopbackModelObserver(BASE_URL, TAG, timeout_seconds=2.0)

    assert _model_mismatch(preflight(), observer) == "model_unobservable"
    assert server.paths() == ["/api/version"]


def test_gzip_empty_blocks_are_checked_as_raw_chunks_before_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(observer_module, "monotonic", lambda: clock[0])
    header = bytes.fromhex("1f8b08000000000002ff")
    empty_nonfinal_block = bytes.fromhex("000000ffff")
    empty_final_block = bytes.fromhex("010000ffff")
    trailer = bytes.fromhex("0000000000000000")
    chunks = (header, *(empty_nonfinal_block for _ in range(1_000)), empty_final_block, trailer)
    assert gzip.decompress(b"".join(chunks)) == b""
    stream = AdvancingStream(chunks, clock, 0.003)
    request = httpx.Request("GET", "http://127.0.0.1:11434/api/version")
    response = httpx.Response(
        200,
        headers={"content-encoding": "gzip"},
        stream=stream,
        request=request,
    )

    with pytest.raises(ModelUnobservableError) as caught:
        observer_module._bounded_body(response, deadline=2.0)

    assert str(caught.value) == REQUEST_FAILED
    assert stream.yielded < len(chunks)


@pytest.mark.parametrize(
    ("content_encoding", "should_read"),
    [(None, True), ("identity", True), ("gzip", False)],
)
def test_only_absent_or_identity_content_encoding_is_read(
    server: FakeServer, content_encoding: str | None, should_read: bool
) -> None:
    body = json.dumps({"version": VERSION}).encode()
    stream = AdvancingStream((body,), [0.0], 0.0)

    def encoded(request: httpx.Request) -> httpx.Response:
        headers = {} if content_encoding is None else {"content-encoding": content_encoding}
        return httpx.Response(
            200,
            headers=headers,
            stream=stream,
            request=request,
        )

    server.version = encoded

    if should_read:
        assert observe() == (f"sha256:{DIGEST}", VERSION)
        assert stream.yielded == 1
    else:
        refused(REQUEST_FAILED)
        assert stream.yielded == 0


def test_requests_advertise_identity_and_use_the_remaining_read_timeout(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]
    started: list[float] = []
    monkeypatch.setattr(observer_module, "monotonic", lambda: clock[0])

    def answer(
        body: bytes, advance_seconds: float = 0.0
    ) -> Callable[[httpx.Request], httpx.Response]:
        def reply(request: httpx.Request) -> httpx.Response:
            started.append(clock[0])
            stream = AdvancingAfterLastChunkStream(body, clock, advance_seconds)
            return httpx.Response(200, stream=stream, request=request)

        return reply

    server.version = answer(json.dumps({"version": VERSION}).encode(), 0.5)
    server.models = answer(json.dumps(tags()).encode())

    assert LoopbackModelObserver(BASE_URL, TAG, timeout_seconds=2.0)() == (
        f"sha256:{DIGEST}",
        VERSION,
    )

    assert len(server.requests) == 2
    for request, request_started in zip(server.requests, started, strict=True):
        assert request.headers["accept-encoding"] == "identity"
        timeout = request.extensions["timeout"]
        assert isinstance(timeout, dict)
        assert timeout["read"] <= 2.0 - request_started


def test_endless_drip_is_stopped_before_all_raw_chunks_are_pulled(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]
    monkeypatch.setattr(observer_module, "monotonic", lambda: clock[0])
    stream = AdvancingStream((b"x",) * 1_000, clock, 0.01)

    def drip(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream, request=request)

    server.version = drip

    with pytest.raises(ModelUnobservableError) as caught:
        LoopbackModelObserver(BASE_URL, TAG, timeout_seconds=2.0)()

    assert str(caught.value) == REQUEST_FAILED
    assert stream.yielded < 1_000


def test_deadline_is_checked_after_the_last_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(observer_module, "monotonic", lambda: clock[0])
    stream = AdvancingAfterLastChunkStream(
        json.dumps({"version": VERSION}).encode(), clock, 2.1
    )
    response = httpx.Response(
        200,
        stream=stream,
        request=httpx.Request("GET", "http://127.0.0.1:11434/api/version"),
    )

    with pytest.raises(ModelUnobservableError) as caught:
        observer_module._bounded_body(response, deadline=2.0)

    assert str(caught.value) == REQUEST_FAILED


def test_a_changed_digest_is_model_drift(server: FakeServer) -> None:
    server.models = tags(entry(digest=OTHER_DIGEST))

    assert _model_mismatch(preflight(), LoopbackModelObserver(BASE_URL, TAG)) == "model_drift"


def test_a_changed_runtime_is_runtime_drift(server: FakeServer) -> None:
    server.version = {"version": "0.40.26"}

    assert _model_mismatch(preflight(), LoopbackModelObserver(BASE_URL, TAG)) == "runtime_drift"


def test_every_call_asks_the_server_again_with_a_fresh_bounded_client(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[tuple[float, httpx.Client]] = []
    real = agent.build_local_http_client

    def recording(timeout: float) -> httpx.Client:
        client = real(timeout)
        built.append((timeout, client))
        return client

    monkeypatch.setattr(observer_module, "build_local_http_client", recording)
    observer = LoopbackModelObserver(BASE_URL, TAG)

    observer()
    server.models = tags(entry(digest=OTHER_DIGEST))
    assert observer() == (f"sha256:{OTHER_DIGEST}", VERSION)

    assert len(server.requests) == 4
    assert [timeout for timeout, _ in built] == [OBSERVER_TIMEOUT_SECONDS] * 2
    assert all(client.is_closed for _, client in built)
    assert all(client.follow_redirects is False for _, client in built)


@pytest.mark.parametrize(
    ("frozen", "served"),
    [
        (TAG, f"{TAG}:latest"),
        (TAG, TAG),
        (f"{TAG}:latest", TAG),
        (f"{TAG}:latest", f"{TAG}:latest"),
    ],
)
def test_an_untagged_name_is_name_latest_as_the_probe_has_it(
    server: FakeServer, frozen: str, served: str
) -> None:
    server.models = tags(entry(name=served), entry(name="other-model:latest", digest=OTHER_DIGEST))

    assert observe(frozen) == (f"sha256:{DIGEST}", VERSION)


def test_the_model_field_alone_names_the_tag(server: FakeServer) -> None:
    server.models = {"models": [{"model": f"{TAG}:latest", "digest": DIGEST}]}

    assert observe() == (f"sha256:{DIGEST}", VERSION)


def test_a_prefixed_upper_case_digest_is_normalised(server: FakeServer) -> None:
    server.models = tags(entry(digest=f"sha256:{DIGEST.upper()}"))

    assert observe() == (f"sha256:{DIGEST}", VERSION)


# --------------------------------------------------------------------------- #
# fail closed
# --------------------------------------------------------------------------- #


def test_a_missing_tag_is_refused_and_the_cohort_calls_it_unobservable(server: FakeServer) -> None:
    server.models = tags(entry(name=f"{TAG}:7b"), entry(name="other-model:latest"))

    refused(TAG_MISSING)
    assert _model_mismatch(preflight(), LoopbackModelObserver(BASE_URL, TAG)) == (
        "model_unobservable"
    )


def test_an_empty_tag_list_is_a_missing_tag(server: FakeServer) -> None:
    server.models = {"models": []}

    refused(TAG_MISSING)


@pytest.mark.parametrize("digests", [(DIGEST, DIGEST), (DIGEST, OTHER_DIGEST)])
def test_two_entries_for_the_tag_are_refused_even_with_one_digest(
    server: FakeServer, digests: tuple[str, str]
) -> None:
    server.models = tags(entry(name=TAG, digest=digests[0]), entry(digest=digests[1]))

    refused(TAG_AMBIGUOUS)


@pytest.mark.parametrize("digest", [None, 7, "", "abc", "sha256:" + "0" * 63, "sha512:" + "0" * 64])
def test_a_digest_that_is_not_a_sha256_is_refused(server: FakeServer, digest: object) -> None:
    server.models = tags(entry(digest=digest))

    refused(BAD_DIGEST)


@pytest.mark.parametrize(
    "version", [None, 40, 0.4, ["0.40.25"], "", " 0.40.25", "0.40.25\n", "v" * 65, "0.40\u200b25"]
)
def test_a_version_that_is_not_a_short_plain_string_is_refused(
    server: FakeServer, version: object
) -> None:
    server.version = {"version": version}

    refused(BAD_VERSION)


def test_a_missing_version_field_is_refused(server: FakeServer) -> None:
    server.version = {"name": VERSION}

    refused(BAD_VERSION)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"[]",
        b'"0.40.25"',
        b"\xff\xfe",
        pytest.param(b"[" * 100_000, id="deeply-nested"),
    ],
)
def test_a_version_reply_that_is_not_a_json_object_is_refused(
    server: FakeServer, body: bytes
) -> None:
    server.version = body

    refused(NOT_UNDERSTOOD)


@pytest.mark.parametrize(
    "models",
    [
        [],
        {"models": "omniagent-v2"},
        {"models": None},
        {"other": []},
        {"models": [{"name": ["omniagent-v2:latest"], "digest": DIGEST}]},
    ],
)
def test_a_tag_list_that_is_not_understood_is_refused(server: FakeServer, models: Reply) -> None:
    server.models = models

    refused(NOT_UNDERSTOOD)


def test_a_reply_over_the_size_bound_is_refused(server: FakeServer) -> None:
    body = json.dumps({"version": VERSION}).encode()
    server.version = body + b" " * (MAX_BODY_BYTES + 1 - len(body))

    refused(TOO_LARGE)


def test_a_reply_of_exactly_the_size_bound_is_read(server: FakeServer) -> None:
    body = json.dumps({"version": VERSION}).encode()
    server.version = body + b" " * (MAX_BODY_BYTES - len(body))

    assert observe() == (f"sha256:{DIGEST}", VERSION)


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_a_redirect_is_not_followed(server: FakeServer, status: int) -> None:
    def redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status, headers={"location": "http://127.0.0.1:11434/api/elsewhere"}, request=request
        )

    server.version = redirect

    refused(NOT_OK)
    assert server.paths() == ["/api/version"]


@pytest.mark.parametrize("status", [204, 404, 500, 503])
def test_a_status_other_than_200_is_refused(server: FakeServer, status: int) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"version": VERSION}, request=request)

    server.models = answer

    refused(NOT_OK)


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout("slow"),
        httpx.ConnectTimeout("slow"),
        httpx.ConnectError("refused"),
        httpx.RemoteProtocolError("broken"),
        OSError("gone"),
    ],
)
def test_a_failed_request_is_refused_without_a_retry(
    server: FakeServer, error: BaseException
) -> None:
    server.version = error

    refused(REQUEST_FAILED)
    assert server.paths() == ["/api/version"]


@pytest.mark.parametrize(
    "base_url",
    [
        "http://example.com:11434/v1",
        "http://10.0.0.1:11434/v1",
        "https://127.0.0.1:11434/v1",
        "http://user:secret@127.0.0.1:11434/v1",
        "http://127.0.0.1:11434/v1?x=1",
        "file:///etc/passwd",
        "",
    ],
)
def test_a_non_loopback_endpoint_is_refused_before_any_io(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch, base_url: str
) -> None:
    def never(_timeout: float) -> httpx.Client:
        raise AssertionError("a client was built for a refused endpoint")

    monkeypatch.setattr(observer_module, "build_local_http_client", never)

    with pytest.raises(ModelUnobservableError) as caught:
        LoopbackModelObserver(base_url, TAG)

    assert str(caught.value) == NOT_LOOPBACK
    assert server.requests == []


@pytest.mark.parametrize("model_tag", ["", "   "])
def test_an_empty_model_tag_is_refused(server: FakeServer, model_tag: str) -> None:
    with pytest.raises(ModelUnobservableError) as caught:
        LoopbackModelObserver(BASE_URL, model_tag)

    assert str(caught.value) == NO_MODEL_TAG
    assert server.requests == []


def test_no_server_text_reaches_an_error_a_print_or_a_log(
    server: FakeServer, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    failures: list[str] = []

    def answer(status: int) -> Callable[[httpx.Request], httpx.Response]:
        def reply(request: httpx.Request) -> httpx.Response:
            body = json.dumps({"version": CANARY, "error": CANARY}).encode()
            return httpx.Response(
                status,
                headers={"x-canary": CANARY},
                stream=httpx.ByteStream(body),
                request=request,
            )

        return reply

    for version, models in (
        (answer(500), tags()),
        (answer(200), tags()),
        ({"version": VERSION}, {"models": [entry(name=CANARY, digest=CANARY)]}),
        ({"version": VERSION}, {"models": [entry(digest=CANARY)]}),
        ({"version": VERSION}, CANARY.encode()),
    ):
        server.version, server.models = version, models
        with pytest.raises(ModelUnobservableError) as caught:
            observe()
        failures.append(repr(caught.value) + str(caught.value.__cause__))

    output = capsys.readouterr()
    assert CANARY not in "".join(failures)
    assert (output.out, output.err) == ("", "")
    assert not [record for record in caplog.records if CANARY in record.getMessage()]
    assert not [record for record in caplog.records if record.name == observer_module.__name__]
