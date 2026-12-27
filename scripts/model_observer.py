"""The real model observer of a cohort: the digest and runtime version served now.

Owner ruling 246. ``run_cohort`` asks ``observe_model()`` for ``(model_digest, runtime_version)``
before the first request and after every trial, and stops the run (``model_unobservable``,
``model_drift`` or ``runtime_drift``) unless both equal the frozen preflight. This module is that
callable for a real run. A fake observer makes a run a rehearsal (records gate G2 requires
``observer_kind == "real"``), so the runner wires this one.

It reads two things, read-only, from the same loopback server the cohort's client talks to:
``GET /api/version`` and ``GET /api/tags``. It reuses the capability probe's pieces: the agent's
loopback-only client (``agent.build_local_http_client``: no proxy from the environment, no
redirects, every request re-checked against the loopback policy), the probe's reading of the tag
list (``_entries``, ``_names_model``) and its digest form (``normalise_digest``). It differs from
the probe in one place on purpose: the probe reads a whole reply and then checks its size, while
this observer stops reading at ``MAX_BODY_BYTES``, because it runs after every trial and not once.

Fail closed: any problem raises :class:`ModelUnobservableError`, which ``run_cohort`` turns into
``model_unobservable``. That covers an endpoint that is not loopback (refused when the observer is
built, before any I/O), an HTTP status other than 200 (a redirect included: it is not followed), a
timeout, a connection failure, a reply too large or not a JSON object, a tag that is missing or
named by more than one entry, a digest that is not a sha256, and a version that is not a short
plain string. There is no retry. Every error text is one of the fixed reasons below and never holds
anything the server sent. The deadline is checked before each request and between raw body chunks.
While headers or a single chunk are being received, each socket read may wait up to the time that
remained when the request started. A server that keeps sending bytes slowly can delay the call well
past the deadline, so there is no hard bound. Nothing here prints or logs.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx
from capability_probe import MAX_BODY_BYTES, Stop, _entries, _names_model, normalise_digest

from agent import EndpointPolicyError, build_local_http_client, validate_loopback_url

#: One bounded wait per request. The two paths answer from memory, so a server that needs longer
#: than this is not in a state a trial should be recorded against.
OBSERVER_TIMEOUT_SECONDS = 30.0

#: The form ``grounding_cohort`` accepts for a frozen runtime version (``_SAFE_RUNTIME_VERSION``).
_RUNTIME_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .:+/_-]{0,63}\Z")

# The fixed reasons. None of them carries a value from the server.
NOT_LOOPBACK = "the endpoint is not a loopback endpoint"
NO_MODEL_TAG = "no model tag was given"
REQUEST_FAILED = "the request did not complete"
NOT_OK = "the server did not answer 200"
TOO_LARGE = "the reply is too large"
NOT_UNDERSTOOD = "the reply was not understood"
BAD_VERSION = "the runtime version is not a short plain string"
TAG_MISSING = "the model tag is not on the server"
TAG_AMBIGUOUS = "the model tag is named by more than one entry"
BAD_DIGEST = "the model digest is not a sha256"


class ModelUnobservableError(RuntimeError):
    """The served model could not be confirmed. The message is one of the fixed reasons."""


def _bounded_body(response: httpx.Response, deadline: float) -> bytes:
    """Read a 200 reply in raw chunks, checking its deadline and size between chunks."""
    if response.status_code != httpx.codes.OK:
        raise ModelUnobservableError(NOT_OK)
    if monotonic() >= deadline:
        raise ModelUnobservableError(REQUEST_FAILED)
    body = bytearray()
    for chunk in response.iter_raw():
        if monotonic() >= deadline:
            raise ModelUnobservableError(REQUEST_FAILED)
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise ModelUnobservableError(TOO_LARGE)
    if monotonic() >= deadline:
        raise ModelUnobservableError(REQUEST_FAILED)
    return bytes(body)


def _read_json(client: httpx.Client, url: str, deadline: float) -> dict[str, Any]:
    """GET ``url`` and read within the shared deadline and body-size limit.

    The deadline is checked before each request and between raw body chunks. While headers or a
    single chunk are being received, each socket read may wait up to the time that remained when
    the request started. A server that keeps sending bytes slowly can delay the call well past the
    deadline, so there is no hard bound.
    """
    try:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ModelUnobservableError(REQUEST_FAILED)
        with client.stream(
            "GET", url, headers={"Accept-Encoding": "identity"}, timeout=remaining
        ) as response:
            content_encoding = response.headers.get("content-encoding")
            if content_encoding is not None and content_encoding.strip().lower() != "identity":
                raise ModelUnobservableError(REQUEST_FAILED)
            body = _bounded_body(response, deadline)
    except (httpx.HTTPError, EndpointPolicyError, OSError):
        raise ModelUnobservableError(REQUEST_FAILED) from None
    try:
        parsed: object = json.loads(body)
    except (ValueError, RecursionError):
        raise ModelUnobservableError(NOT_UNDERSTOOD) from None
    if not isinstance(parsed, dict):
        raise ModelUnobservableError(NOT_UNDERSTOOD)
    return parsed


class LoopbackModelObserver:
    """``observe_model`` for ``run_cohort``: ``(model_digest, runtime_version)`` as served now.

    ``model_digest`` has the form ``Preflight.model_digest`` holds, ``sha256:`` and 64 lower-case
    hex characters. ``runtime_version`` is the ``version`` field of ``/api/version`` as served.
    ``base_url`` is the cohort client's own base URL (``.../v1``); only its origin is used.
    """

    def __init__(
        self, base_url: str, model_tag: str, *, timeout_seconds: float = OBSERVER_TIMEOUT_SECONDS
    ) -> None:
        try:
            url = validate_loopback_url(str(base_url).rstrip("/"))
        except EndpointPolicyError:
            raise ModelUnobservableError(NOT_LOOPBACK) from None
        if not isinstance(model_tag, str) or not model_tag.strip():
            raise ModelUnobservableError(NO_MODEL_TAG)
        parts = urlsplit(url)
        self._origin = f"{parts.scheme}://{parts.netloc}"
        self._model_tag = model_tag
        self._timeout = timeout_seconds

    def __call__(self) -> tuple[str, str]:
        deadline = monotonic() + self._timeout
        client = build_local_http_client(self._timeout)
        try:
            version = _read_json(client, f"{self._origin}/api/version", deadline).get("version")
            if type(version) is not str or not _RUNTIME_VERSION.fullmatch(version):
                raise ModelUnobservableError(BAD_VERSION)
            tags = _read_json(client, f"{self._origin}/api/tags", deadline)
        finally:
            client.close()
        try:
            entries = _entries(tags)
            # A name that is a list or an object cannot be looked up in the probe's set of names.
            matches = [entry for entry in entries if _names_model(entry, self._model_tag)]
        except (Stop, TypeError):
            raise ModelUnobservableError(NOT_UNDERSTOOD) from None
        if not matches:
            raise ModelUnobservableError(TAG_MISSING)
        if len(matches) != 1:
            raise ModelUnobservableError(TAG_AMBIGUOUS)
        digest = normalise_digest(matches[0].get("digest"))
        if digest is None:
            raise ModelUnobservableError(BAD_DIGEST)
        return f"sha256:{digest}", version
