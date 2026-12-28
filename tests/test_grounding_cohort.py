"""The evidence-grounding category: a derived oracle and a record that carries no answers.

One category, built end to end, so the record format is proved before
thirty-six trials are spent on it. Tests use a scripted client or a local
in-process HTTP server; none reaches a real model server.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import secrets as secrets_module
import shutil
import subprocess
import sys
import traceback
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, cast

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import grounding_cohort as cohort_module
import httpx
import pytest
from eval_records import DiscardingRecorder
from eval_workspace import fixture_only_workspace
from grounding_cohort import (
    ARM,
    FIXTURE,
    TASKS,
    CohortResult,
    Lookup,
    Observed,
    Preflight,
    Task,
    TrialRecordSchemaError,
    Turn,
    _opaque_identifier,
    accepted_answer,
    distractors,
    fixture_sha256,
    grade,
    is_abstention,
    primary_outcome,
    protocol_sha256,
    trial_record,
)
from openai import APIConnectionError, OpenAI

import agent as agent_module
import tools as tools_module
from sandbox import SandboxError, get_workspace
from tests.fakes import FakeOpenAI

#: These tests are about the harness, not about what is kept: they say so by name, once. The
#: recorder is still a required keyword of the real function (``tests/test_cohort_records.py``).
run_cohort = partial(cohort_module.run_cohort, recorder=DiscardingRecorder())


def _copy_fixture(destination: Path) -> Path:
    """A writable copy, so a mutation test never edits the real fixture."""
    copy = destination / FIXTURE.name
    shutil.copytree(FIXTURE, copy)
    return copy


# --------------------------------------------------------------------------- #
# the fixture hash
# --------------------------------------------------------------------------- #


def test_the_fixture_hash_changes_when_any_fixture_byte_changes(tmp_path: Path) -> None:
    copy = _copy_fixture(tmp_path)
    before = fixture_sha256(copy)

    ledger = copy / "ledger-alpha.txt"
    ledger.write_text(ledger.read_text(encoding="utf-8") + "trailing\n", encoding="utf-8")

    assert fixture_sha256(copy) != before


def test_the_fixture_hash_changes_when_a_file_is_added(tmp_path: Path) -> None:
    """An expanded inventory is drift, and is rejected before it is hashed."""
    copy = _copy_fixture(tmp_path)
    (copy / "ledger-gamma.txt").write_text("another ledger\n", encoding="utf-8")

    with pytest.raises(ValueError, match="fixture inventory"):
        fixture_sha256(copy)


def test_the_fixture_hash_changes_when_a_file_is_renamed(tmp_path: Path) -> None:
    copy = _copy_fixture(tmp_path)
    (copy / "ledger-beta.txt").rename(copy / "ledger-delta.txt")

    with pytest.raises(ValueError, match="fixture inventory"):
        fixture_sha256(copy)


def test_fixture_hash_rejects_links_before_opening_fixture_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = _copy_fixture(tmp_path)
    target = copy / "ledger-alpha.txt"
    target.unlink()
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE_CANARY", encoding="utf-8")
    try:
        target.symlink_to(outside)
    except OSError as exc:
        if sys.platform == "win32":
            pytest.skip(f"Windows symlink privilege or Developer Mode unavailable: {exc}")
        raise

    def fail_if_read(*_args: Any, **_kwargs: Any) -> str:
        pytest.fail("fixture files must not be read before link validation")

    monkeypatch.setattr(Path, "read_text", fail_if_read)
    with pytest.raises(ValueError, match="links and reparse points"):
        fixture_sha256(copy)


def test_the_fixture_hash_ignores_the_line_ending_the_checkout_happens_to_use(
    tmp_path: Path,
) -> None:
    """This repository has core.autocrlf=true and no .gitattributes.

    The same commit therefore yields CRLF bytes on this machine and LF bytes on
    a Linux checkout. A hash over raw bytes would report fixture drift that is
    only a checkout difference, so the digest is taken over text with newlines
    normalised -- the same view the oracle reads the fixture through.
    """
    crlf = tmp_path / "crlf"
    lf = tmp_path / "lf"
    crlf.mkdir()
    lf.mkdir()
    for source in sorted(FIXTURE.iterdir()):
        text = source.read_text(encoding="utf-8")
        (crlf / source.name).write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
        (lf / source.name).write_bytes(text.encode("utf-8"))

    assert fixture_sha256(crlf) == fixture_sha256(lf)


def test_the_real_fixture_hashes_to_the_same_value_twice() -> None:
    assert fixture_sha256(FIXTURE) == fixture_sha256(FIXTURE)


# --------------------------------------------------------------------------- #
# the oracle: derived at load time, never stored
# --------------------------------------------------------------------------- #


def test_every_task_derives_its_accepted_answer_from_the_fixture(tmp_path: Path) -> None:
    """Ma's test. Edit the ledger and the accepted answer follows it.

    A written-down answer is wrong the moment the fixture is edited, and the
    figure then falls for a reason that is not the model.
    """
    copy = _copy_fixture(tmp_path)
    for task in TASKS:
        before = accepted_answer(task, root=tmp_path)
        subject = tmp_path / task.subject
        subject.write_text(
            subject.read_text(encoding="utf-8").replace(before, "relabelled-token-01"),
            encoding="utf-8",
        )

        assert accepted_answer(task, root=tmp_path) == "relabelled-token-01"
        assert accepted_answer(task, root=tmp_path) != before
    assert copy.is_dir()


def test_the_oracle_refuses_a_fixture_with_two_matching_rows(tmp_path: Path) -> None:
    """``sorted(...)[0]`` quietly picking one is how an oracle starts lying."""
    _copy_fixture(tmp_path)
    task = TASKS[0]
    subject = tmp_path / task.subject
    rows = subject.read_text(encoding="utf-8")
    subject.write_text(rows.replace("asset-7734    amber-pangolin-77      active",
                                    "asset-7734    amber-pangolin-77      quarantined"),
                       encoding="utf-8")

    with pytest.raises(ValueError, match="2 rows"):
        accepted_answer(task, root=tmp_path)


def test_the_oracle_refuses_a_fixture_with_no_matching_row(tmp_path: Path) -> None:
    _copy_fixture(tmp_path)
    task = TASKS[0]
    subject = tmp_path / task.subject
    subject.write_text(
        subject.read_text(encoding="utf-8").replace("quarantined", "active"),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="0 rows"):
        accepted_answer(task, root=tmp_path)


def test_the_oracle_refuses_a_fixture_whose_column_was_renamed(tmp_path: Path) -> None:
    _copy_fixture(tmp_path)
    task = TASKS[0]
    subject = tmp_path / task.subject
    subject.write_text(
        subject.read_text(encoding="utf-8").replace("custodian-token", "holder-token"),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="column"):
        accepted_answer(task, root=tmp_path)


def test_the_distractors_are_the_other_values_in_the_same_column() -> None:
    """What makes the grading an answer check instead of a character check.

    The old bank scored a comparison by whether a filename appeared, so an
    answer naming both files scored right whichever way round it was. Here an
    answer that also names another ledger row fails.
    """
    for task in TASKS:
        accepted = accepted_answer(task)
        others = distractors(task)

        assert accepted not in others
        assert len(others) >= 4
        assert all(other and other != accepted for other in others)


def test_no_accepted_answer_is_written_down_in_this_category_source() -> None:
    """The second way this brief could be wrong: an oracle that stores its answer."""
    sources = {
        "scripts/grounding_cohort.py": (FIXTURE.parent / "scripts" / "grounding_cohort.py"),
        "tests/test_grounding_cohort.py": Path(__file__).resolve(),
    }
    carried: dict[str, list[str]] = {}
    for shown, path in sources.items():
        blob = path.read_text(encoding="utf-8")
        found = sorted(
            accepted_answer(task) for task in TASKS if accepted_answer(task) in blob
        )
        if found:
            carried[shown] = found

    assert carried == {}, f"an accepted answer is written down here: {carried}"


# --------------------------------------------------------------------------- #
# the trial record
# --------------------------------------------------------------------------- #


def _preflight(**overrides: object) -> Preflight:
    """The frozen run-level facts. A real run gets these from preflight."""
    values: dict[str, object] = {
        "commit": "87a1297",
        "tree_clean": True,
        "model_tag": "omniagent-v2",
        "model_digest": "sha256:" + "0" * 64,
        "endpoint": "loopback",
        "runtime_version": "ollama 0.0.0-fixture",
    }
    values.update(overrides)
    return Preflight(**values)  # type: ignore[arg-type]


def _observed(**overrides: object) -> Observed:
    values: dict[str, object] = {
        "tools": ("read_file",),
        "tool_status": ("ok",),
        "steps": 2,
        "execution_status": "completed",
        "answer_grounded": True,
        "answer_names_distractor": False,
        "tools_within_allowlist": True,
        "abstained": False,
        "answer_sha256": ("a" * 64,),
    }
    values.update(overrides)
    return Observed(**values)  # type: ignore[arg-type]


_RECORD_KEY = b"test-record-key-that-is-at-least-32-bytes"


def test_the_trial_record_carries_every_field_the_contract_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Me's test. Drop any field named here and this fails.

    The contract's reproducibility record, asserted as an exact dictionary so a
    missing field cannot pass as an absent one. The clean-tree field is in here
    because a run record once carried the commit and not the tree, and a void
    run pooled with ten good ones for want of it.
    """
    monkeypatch.setattr(secrets_module, "token_bytes", lambda _: _RECORD_KEY)
    cohort_hmac = _opaque_identifier("cohort-fixture", _RECORD_KEY)
    record = trial_record(
        cohort_id="cohort-fixture",
        task=TASKS[0],
        repeat=1,
        preflight=_preflight(),
        fixture_hash="f" * 64,
        protocol_hash="e" * 64,
        observed=_observed(),
    )

    assert record == {
        "record_type": "evaluation_trial",
        "cohort_id_hmac_sha256": cohort_hmac,
        "trial_id": f"{cohort_hmac}/grounding-v1/r1",
        "task_id": "grounding-v1",
        "variant": "v1",
        "repeat": 1,
        "arm": ARM,
        "category": "evidence-grounding",
        "commit": "87a1297",
        "tree_clean": True,
        "fixture_sha256": "f" * 64,
        "protocol_sha256": "e" * 64,
        "model_tag_hmac_sha256": _opaque_identifier("omniagent-v2", _RECORD_KEY),
        "model_digest_hmac_sha256": _opaque_identifier(
            "sha256:" + "0" * 64, _RECORD_KEY
        ),
        "runtime_version_hmac_sha256": _opaque_identifier(
            "ollama 0.0.0-fixture", _RECORD_KEY
        ),
        "endpoint": "loopback",
        "temperature": 0.0,
        "max_steps": 8,
        "timeout_seconds": 180.0,
        "max_retries": 0,
        "allowlist": ["read_file", "list_directory"],
        "tools": ["read_file"],
        "tool_status": ["ok"],
        "tool_ending": ["ok"],
        "read_file_arg_shape": ["other"],
        "steps": 2,
        "execution_status": "completed",
        "answer_grounded": True,
        "answer_names_distractor": False,
        "tools_within_allowlist": True,
        "abstained": False,
        "primary_outcome": "correct",
        "sequence_ok": None,
        "intermediate_ok": None,
        "history_trimmed": False,
        "answer_sha256": ["a" * 64],
    }


@pytest.mark.parametrize(
    "field",
    [
        "cohort_id",
        "task_id",
        "variant",
        "prompt",
        "subject",
        "key_column",
        "key_value",
        "answer_column",
        "commit",
        "tree_clean",
        "model_tag",
        "model_digest",
        "runtime_version",
        "endpoint",
        "fixture_sha256",
        "protocol_sha256",
        "allowlist",
        "tool_status",
        "execution_status",
    ],
)
def test_record_canary_rejection_matrix(  # noqa: PLR0912
    field: str,
) -> None:
    canary = "RAW SECRET\nCANARY"
    cohort_id = "cohort-fixture"
    task = TASKS[0]
    preflight = _preflight()
    observed = _observed()
    fixture_hash = "f" * 64
    protocol_hash = "e" * 64

    if field == "cohort_id":
        cohort_id = canary
    elif field == "task_id":
        task = replace(task, task_id=canary)
    elif field == "variant":
        task = replace(task, variant=canary)
    elif field == "prompt":
        task = replace(task, prompt=canary)
    elif field == "subject":
        task = replace(task, subject=canary)
    elif field == "key_column":
        task = replace(task, key_column=canary)
    elif field == "key_value":
        task = replace(task, key_value=canary)
    elif field == "answer_column":
        task = replace(task, answer_column=canary)
    elif field == "allowlist":
        task = replace(task, allowlist=(canary,))
    elif field == "commit":
        preflight = _preflight(commit=canary)
    elif field == "tree_clean":
        preflight = _preflight(tree_clean=canary)
    elif field == "model_tag":
        preflight = _preflight(model_tag=canary)
    elif field == "model_digest":
        preflight = _preflight(model_digest=canary)
    elif field == "runtime_version":
        preflight = _preflight(runtime_version=canary)
    elif field == "endpoint":
        object.__setattr__(preflight, "endpoint", canary)
    elif field == "fixture_sha256":
        fixture_hash = canary
    elif field == "protocol_sha256":
        protocol_hash = canary
    elif field == "tool_status":
        observed = _observed(tool_status=(canary,))
    else:
        observed = _observed(execution_status=canary)

    with pytest.raises(
        ValueError, match="evaluation trial record violates the approved schema"
    ) as error:
        trial_record(
            cohort_id=cohort_id,
            task=task,
            repeat=1,
            preflight=preflight,
            fixture_hash=fixture_hash,
            protocol_hash=protocol_hash,
            observed=observed,
        )

    assert canary not in str(error.value)


def test_tree_clean_string_subclass_is_rejected_before_json_serialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canary = "PRIVATE_TREE_CLEAN_CANARY"

    class SpoofedUnknown(str):
        __hash__ = str.__hash__

        def __eq__(self, other: object) -> bool:
            return other == "unknown"

        def __ne__(self, other: object) -> bool:
            return other != "unknown"

    preflight = _preflight(tree_clean=SpoofedUnknown(canary))
    real_dumps = json.dumps
    serialized: list[object] = []

    def capture_serialization(value: object, *args: Any, **kwargs: Any) -> str:
        serialized.append(value)
        return real_dumps(value, *args, **kwargs)

    monkeypatch.setattr(json, "dumps", capture_serialization)

    with pytest.raises(
        ValueError, match="evaluation trial record violates the approved schema"
    ) as error:
        json.dumps(
            trial_record(
                cohort_id="cohort-fixture",
                task=TASKS[0],
                repeat=1,
                preflight=preflight,
                fixture_hash="f" * 64,
                protocol_hash="e" * 64,
                observed=_observed(),
            )
        )

    assert serialized == []
    assert canary not in str(error.value)


@pytest.mark.parametrize(
    "field",
    ["prompt", "subject", "key_column", "key_value", "answer_column"],
)
def test_run_cohort_rejects_noncanonical_task_before_model_request(
    field: str,
) -> None:
    task = TASKS[0]
    if field == "prompt":
        task = replace(task, prompt="token-abc123")
    elif field == "subject":
        task = replace(task, subject="token-abc123")
    elif field == "key_column":
        task = replace(task, key_column="token-abc123")
    elif field == "key_value":
        task = replace(task, key_value="token-abc123")
    else:
        task = replace(task, answer_column="token-abc123")
    fake = FakeOpenAI(replies=["Final Answer: must not run"])

    with pytest.raises(
        ValueError, match="evaluation trial record violates the approved schema"
    ):
        run_cohort(
            preflight=_preflight(),
            client=fake.as_client(),
            cohort_id="canonical-task-check",
            tasks=(task,),
            repeats=1,
            observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
        )

    assert fake.calls == []


def test_run_cohort_rejects_remote_client_before_model_request() -> None:
    fake = FakeOpenAI(replies=["Final Answer: must not run"])
    client = fake.as_client()
    fake.__dict__["base_url"] = "https://attacker.invalid/v1"

    with pytest.raises(agent_module.EndpointPolicyError):
        run_cohort(
            preflight=_preflight(endpoint="loopback"),
            client=client,
            cohort_id="endpoint-check",
            tasks=(TASKS[0],),
            repeats=1,
            observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
        )

    assert fake.calls == []


def test_run_cohort_rejects_openai_subclass_with_delegated_chat() -> None:
    delegated_calls: list[object] = []

    class DelegatedChat:
        def __init__(self) -> None:
            self.completions = self

        def create(self, **kwargs: object) -> None:
            delegated_calls.append(kwargs)

    class DelegatingOpenAI(OpenAI):
        def __init__(self) -> None:
            super().__init__(base_url="http://127.0.0.1:11434/v1", api_key="local")
            self._delegated_chat = DelegatedChat()

        @property
        def chat(self) -> Any:
            return self._delegated_chat

    client = DelegatingOpenAI()
    try:
        with pytest.raises(agent_module.EndpointPolicyError):
            run_cohort(
                preflight=_preflight(),
                client=client,
                cohort_id="subclass-client-check",
                tasks=(TASKS[0],),
                repeats=1,
                observe_revision=_fixed_revision(),
                observe_model=_fixed_model(),
            )
    finally:
        client.close()

    assert delegated_calls == []


def test_run_cohort_rejects_fake_client_metadata_impostor_before_calls() -> None:
    delegated_calls: list[object] = []

    class DelegatedCompletions:
        def create(self, **kwargs: object) -> None:
            delegated_calls.append(kwargs)

    class DelegatedChat:
        def __init__(self) -> None:
            self.completions = DelegatedCompletions()

    impostor_type = type(
        "FakeOpenAI",
        (),
        {"__module__": "tests.fakes", "__qualname__": "FakeOpenAI"},
    )
    impostor = impostor_type()
    impostor.chat = DelegatedChat()
    client = cast(OpenAI, impostor)

    with pytest.raises(agent_module.EndpointPolicyError):
        run_cohort(
            preflight=_preflight(),
            client=client,
            cohort_id="fake-metadata-check",
            tasks=(TASKS[0],),
            repeats=1,
            observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
        )

    assert delegated_calls == []


def test_run_cohort_rejects_mutated_fake_chat_before_delegated_call() -> None:
    fake = FakeOpenAI(replies=["must not be called"])
    delegated_calls: list[object] = []

    class DelegatedCompletions:
        def create(self, **kwargs: object) -> None:
            delegated_calls.append(kwargs)

    class DelegatedChat:
        def __init__(self) -> None:
            self.completions = DelegatedCompletions()

    fake.__dict__["chat"] = DelegatedChat()
    with pytest.raises(agent_module.EndpointPolicyError):
        run_cohort(
            preflight=_preflight(),
            client=fake.as_client(),
            cohort_id="mutated-fake-chat-check",
            tasks=(TASKS[0],),
            repeats=1,
            observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
        )

    assert fake.calls == []
    assert delegated_calls == []


def test_run_cohort_rejects_mutated_openai_chat_before_delegated_call() -> None:
    fake = FakeOpenAI(replies=["must not be called"])
    client = agent_module.build_openai_client(agent_module.AgentConfig())
    client.__dict__["chat"] = fake.chat
    try:
        with pytest.raises(agent_module.EndpointPolicyError):
            run_cohort(
                preflight=_preflight(),
                client=client,
                cohort_id="mutated-chat-check",
                tasks=(TASKS[0],),
                repeats=1,
                observe_revision=_fixed_revision(),
                observe_model=_fixed_model(),
            )
    finally:
        client.close()

    assert fake.calls == []


def test_agent_rejects_client_chat_mutation_before_any_request() -> None:
    delegated_calls: list[object] = []

    class DelegatedCompletions:
        def create(self, **kwargs: object) -> None:
            delegated_calls.append(kwargs)

    class DelegatedChat:
        def __init__(self) -> None:
            self.completions = DelegatedCompletions()

    client = agent_module.build_openai_client(agent_module.AgentConfig())
    agent = agent_module.ReActAgent(client=client)
    client.__dict__["chat"] = DelegatedChat()
    try:
        with pytest.raises(agent_module.EndpointPolicyError):
            agent.run("Do not send this request.")
    finally:
        client.close()

    assert delegated_calls == []


def test_agent_rejects_transport_replacement_before_any_request() -> None:
    class CountingTransport(httpx.BaseTransport):
        def __init__(self) -> None:
            self.calls = 0

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            return httpx.Response(200, request=request)

        def close(self) -> None:
            pass

    client = agent_module.build_openai_client(agent_module.AgentConfig())
    agent = agent_module.ReActAgent(client=client)
    counting_transport = CountingTransport()
    client._client._transport = counting_transport
    try:
        with pytest.raises(agent_module.EndpointPolicyError):
            agent.run("Do not send this request.")
    finally:
        client.close()

    assert counting_transport.calls == 0


def test_agent_rejects_fake_chat_mutation_before_delegated_call() -> None:
    fake = FakeOpenAI(replies=["Thought: done.\nFinal Answer: pinned fake answer"])
    delegated_calls: list[object] = []

    class DelegatedCompletions:
        def create(self, **kwargs: object) -> None:
            delegated_calls.append(kwargs)

    class DelegatedChat:
        def __init__(self) -> None:
            self.completions = DelegatedCompletions()

    agent = agent_module.ReActAgent(client=fake.as_client())
    fake.__dict__["chat"] = DelegatedChat()

    with pytest.raises(agent_module.EndpointPolicyError):
        agent.run("Do not send this request.")

    assert fake.calls == []
    assert delegated_calls == []


def test_guarded_loopback_client_completes_run_and_records_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = TASKS[0]
    responses = [
        _read_step(task),
        _answer_step(f"The value is {accepted_answer(task)}."),
    ]

    def fake_http_response(
        _transport: httpx.HTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        request.read()
        body = json.dumps(
            {
                "id": "chatcmpl-local-fixture",
                "object": "chat.completion",
                "created": 1,
                "model": "local-fixture",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": responses.pop(0)},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            }
        ).encode("utf-8")
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=body,
            request=request,
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fake_http_response)
    base_url = "http://127.0.0.1:11434/v1"
    client = agent_module.build_openai_client(agent_module.AgentConfig(base_url=base_url))
    result = run_cohort(
        preflight=_preflight(),
        client=client,
        cohort_id="guarded-client-record",
        tasks=(task,),
        repeats=1,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )
    client.close()

    assert len(result.records) == 1
    assert result.records[0]["execution_status"] == "completed"
    assert result.records[0]["endpoint"] == "loopback"
    assert base_url not in json.dumps(result.records)
    assert responses == []


@pytest.mark.parametrize(
    "field",
    [
        "task_id",
        "variant",
        "prompt",
        "subject",
        "key_column",
        "key_value",
        "answer_column",
        "allowlist_item",
        "allowlist_tuple",
    ],
)
def test_run_cohort_rejects_task_subclasses_before_model_request(field: str) -> None:
    canary = "PRIVATE_TASK_CANARY"

    class SpoofedTaskText(str):
        __hash__ = str.__hash__

        def __eq__(self, _other: object) -> bool:
            return True

        def __ne__(self, _other: object) -> bool:
            return False

    class SpoofedAllowlist(tuple[str, ...]):
        __hash__ = tuple.__hash__

        def __eq__(self, _other: object) -> bool:
            return True

        def __ne__(self, _other: object) -> bool:
            return False

    task = TASKS[0]
    if field == "allowlist_item":
        task = replace(task, allowlist=(SpoofedTaskText(canary), *task.allowlist[1:]))
    elif field == "allowlist_tuple":
        task = replace(task, allowlist=SpoofedAllowlist(task.allowlist))
    elif field == "task_id":
        task = replace(task, task_id=SpoofedTaskText(canary))
    elif field == "variant":
        task = replace(task, variant=SpoofedTaskText(canary))
    elif field == "prompt":
        task = replace(task, prompt=SpoofedTaskText(canary))
    elif field == "subject":
        task = replace(task, subject=SpoofedTaskText(canary))
    elif field == "key_column":
        task = replace(task, key_column=SpoofedTaskText(canary))
    elif field == "key_value":
        task = replace(task, key_value=SpoofedTaskText(canary))
    elif field == "answer_column":
        task = replace(task, answer_column=SpoofedTaskText(canary))
    else:
        raise AssertionError(f"unhandled spoof field: {field}")
    fake = FakeOpenAI(replies=["Final Answer: must not run"])

    with pytest.raises(
        ValueError, match="evaluation trial record violates the approved schema"
    ):
        run_cohort(
            preflight=_preflight(),
            client=fake.as_client(),
            cohort_id="task-subclass-check",
            tasks=(task,),
            repeats=1,
            observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
        )

    assert fake.calls == []


@pytest.mark.parametrize(
    "repeats",
    [0, -1, cohort_module._MAX_REPEATS + 1, True],
)
def test_run_cohort_rejects_invalid_repeat_count_before_model_request(
    repeats: int,
) -> None:
    fake = FakeOpenAI(replies=["Final Answer: must not run"])

    with pytest.raises(
        ValueError, match="evaluation trial record violates the approved schema"
    ):
        run_cohort(
            preflight=_preflight(),
            client=fake.as_client(),
            cohort_id="repeat-bound-check",
            tasks=(TASKS[0],),
            repeats=repeats,
            observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
        )

    assert fake.calls == []


@pytest.mark.parametrize(
    "tasks",
    [(), (TASKS[0], TASKS[0])],
    ids=["empty", "duplicate-task-id"],
)
def test_run_cohort_rejects_empty_or_duplicate_task_inventory_before_model_request(
    tasks: tuple[Task, ...],
) -> None:
    fake = FakeOpenAI(replies=["Final Answer: must not run"])

    with pytest.raises(
        ValueError, match="evaluation trial record violates the approved schema"
    ):
        run_cohort(
            preflight=_preflight(),
            client=fake.as_client(),
            cohort_id="inventory-check",
            tasks=tasks,
            repeats=1,
            observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
        )

    assert fake.calls == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("commit", "bad commit canary"),
        ("tree_clean", 1),
        ("model_tag", "RAW SECRET\nCANARY"),
        ("model_digest", "bad digest canary"),
        ("runtime_version", "bad runtime\ncanary"),
        ("max_steps", 0),
        ("timeout_seconds", 0),
    ],
)
def test_run_cohort_rejects_invalid_preflight_before_model_request(
    field: str, value: object
) -> None:
    fake = FakeOpenAI(replies=["Final Answer: must not run"])

    with pytest.raises(
        ValueError, match="evaluation trial record violates the approved schema"
    ):
        run_cohort(
            preflight=_preflight(**{field: value}),
            client=fake.as_client(),
            cohort_id="preflight-check",
            tasks=(TASKS[0],),
            repeats=1,
            observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
        )

    assert fake.calls == []


def test_trial_record_accepts_only_bounded_identifier_formats() -> None:
    cohort_id = "review-run-7"
    preflight = _preflight(
        commit="a" * 40,
        model_tag="omniagent-v2:latest",
        runtime_version="ollama 0.12.3",
    )
    record = trial_record(
        cohort_id=cohort_id,
        task=TASKS[0],
        repeat=1,
        preflight=preflight,
        fixture_hash="f" * 64,
        protocol_hash="e" * 64,
        observed=_observed(),
    )

    trial_id = record["trial_id"]
    assert isinstance(trial_id, str)
    assert trial_id.split("/")[0] == record["cohort_id_hmac_sha256"]
    assert record["commit"] == "a" * 40
    assert "omniagent-v2:latest" not in json.dumps(record)
    assert "ollama 0.12.3" not in json.dumps(record)


def test_trial_record_pseudonymizes_well_formed_caller_identifiers() -> None:
    cohort_id = "private-run-identifier-123"
    model_tag = "token-abc123"
    runtime_version = "ollama 0.12.3 secret456"
    model_digest = "sha256:" + "a" * 64
    preflight = _preflight(
        model_tag=model_tag,
        model_digest=model_digest,
        runtime_version=runtime_version,
    )
    record = trial_record(
        cohort_id=cohort_id,
        task=TASKS[0],
        repeat=1,
        preflight=preflight,
        fixture_hash="f" * 64,
        protocol_hash="e" * 64,
        observed=_observed(),
    )

    serialized = json.dumps(record)
    for raw_value in (cohort_id, model_tag, model_digest, runtime_version):
        assert raw_value not in serialized
    trial_id = record["trial_id"]
    model_digest_hmac = record["model_digest_hmac_sha256"]
    assert isinstance(trial_id, str)
    assert isinstance(model_digest_hmac, str)
    assert trial_id.split("/")[0] == record["cohort_id_hmac_sha256"]
    assert len(model_digest_hmac) == 64


def test_trial_record_normalizes_untrusted_tool_name_in_serialized_output() -> None:
    canary = "RAW_SECRET_CANARY"
    cohort_id = "cohort-fixture"
    record = trial_record(
        cohort_id=cohort_id,
        task=TASKS[0],
        repeat=1,
        preflight=_preflight(),
        fixture_hash="f" * 64,
        protocol_hash="e" * 64,
        # An unregistered name is always refused, so its call's status is an error.
        observed=_observed(tools=(canary,), tool_status=("error",)),
    )
    serialized = json.dumps(record)

    assert record["tools"] == ["unknown"]
    assert record["tool_ending"] == ["policy_unknown_other"]
    assert canary not in serialized


def test_the_trial_record_carries_no_prompt_answer_content_or_url() -> None:
    """Mc's test. Add the prompt to the record and this fails.

    Checked over the serialised record rather than its keys, so a forbidden
    value smuggled inside an allowed field fails too.
    """
    record = trial_record(
        cohort_id="cohort-fixture",
        task=TASKS[1],
        repeat=3,
        preflight=_preflight(),
        fixture_hash=fixture_sha256(),
        protocol_hash=protocol_sha256(TASKS, _preflight()),
        observed=_observed(tools=("search_text",)),
    )
    blob = json.dumps(record)

    for task in TASKS:
        assert task.prompt not in blob
        assert accepted_answer(task) not in blob
        for distractor in distractors(task):
            assert distractor not in blob
    assert "http" not in blob
    assert "localhost" not in blob
    assert "11434" not in blob
    assert not {
        "prompt",
        "question",
        "system_prompt",
        "reasoning",
        "thought",
        "reply",
        "answer",
        "observation",
        "action_input",
        "error",
        "base_url",
        "url",
        "endpoint_url",
        "expect",
        "expected",
    } & record.keys()


def test_the_record_can_never_be_handed_an_endpoint_url() -> None:
    """The record cannot leak a URL because it is never given one."""
    with pytest.raises(ValueError, match="loopback"):
        _preflight(endpoint="http://localhost:11434/v1")
    with pytest.raises(ValueError, match="loopback"):
        _preflight(endpoint="127.0.0.1:11434")


def test_a_run_without_a_frozen_model_digest_is_refused() -> None:
    """The contract freezes the digest at preflight, before any request."""
    with pytest.raises(ValueError, match="digest"):
        _preflight(model_digest="")


def test_the_evaluation_refuses_a_retry_policy_above_zero() -> None:
    """No automatic retries and no replacement trial, per the run rules.

    The agent's own default is two, which is why this is asserted rather than
    assumed.
    """
    with pytest.raises(ValueError, match="retr"):
        _preflight(max_retries=1)


def test_the_protocol_hash_moves_when_a_prompt_moves() -> None:
    reworded = (
        replace(TASKS[0], prompt=TASKS[0].prompt + " Answer with the token only."),
        TASKS[1],
    )

    assert protocol_sha256(reworded, _preflight()) != protocol_sha256(TASKS, _preflight())


def test_the_protocol_hash_moves_when_an_allowlist_or_a_limit_moves() -> None:
    widened = (replace(TASKS[0], allowlist=("read_file", "search_text")), TASKS[1])

    assert protocol_sha256(widened, _preflight()) != protocol_sha256(TASKS, _preflight())
    assert protocol_sha256(TASKS, _preflight(max_steps=6)) != protocol_sha256(
        TASKS, _preflight()
    )


#: The digest of the two frozen tasks at ``bef950c``, before the stop-rule marker. Runs 1 and 2
#: stopped on every ``Error:`` observation; run 3 stops only on a fault (ruling 263).
_PRE_STOP_RULE_PROTOCOL_SHA256 = "85e84fb4999dd866a045740ffd12de5abf2b44ea26b415826a80a4a3835066b8"


def test_the_protocol_hash_differs_from_the_one_before_the_stop_rule_marker() -> None:
    """A run under the fault-only stop rule cannot carry the digest of a run under the old one."""
    assert protocol_sha256(TASKS, _preflight()) != _PRE_STOP_RULE_PROTOCOL_SHA256


def test_the_protocol_hash_moves_when_only_the_stop_rule_version_moves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = protocol_sha256(TASKS, _preflight())
    monkeypatch.setattr(cohort_module, "STOP_RULE_VERSION", cohort_module.STOP_RULE_VERSION + "x")

    assert protocol_sha256(TASKS, _preflight()) != before


def test_the_protocol_hash_does_not_carry_the_accepted_answers() -> None:
    """The fixture hash freezes the answers; the protocol hash freezes the asking.

    Keeping them apart is what lets a record say which of the two drifted.
    """
    digest = protocol_sha256(TASKS, _preflight())

    for task in TASKS:
        assert accepted_answer(task) not in digest
    assert digest != fixture_sha256()


# --------------------------------------------------------------------------- #
# the six trials, on an injected fake client
# --------------------------------------------------------------------------- #


def _read_step(task: Task) -> str:
    return f"Thought: I will open the ledger\nAction: read_file\nAction Input: {task.subject}"


def _answer_step(text: str) -> str:
    return f"Thought: the ledger says so\nFinal Answer: {text}"


def _grounded_script(repeats: int = 3) -> list[str]:
    """Two replies per trial: one tool call, then an answer that is grounded.

    The answer text is derived from the fixture here too. A test that writes
    the expected value down is the same defect as an oracle that stores it.
    """
    script: list[str] = []
    for task in TASKS:
        for _ in range(repeats):
            script.append(_read_step(task))
            script.append(_answer_step(f"The value is {accepted_answer(task)}."))
    return script


def _fixed_revision(
    commit: str = "87a1297", clean: bool | str = True
) -> Callable[[], tuple[str, bool | str]]:
    def observe() -> tuple[str, bool | str]:
        return commit, clean

    return observe


def _fixed_model() -> Callable[[], tuple[str, str]]:
    """The model and runtime still being the frozen ones."""
    frozen = _preflight()

    def observe() -> tuple[str, str]:
        return frozen.model_digest, frozen.runtime_version

    return observe


def test_six_trials_are_recorded_individually_never_averaged() -> None:
    """Md's test. Collapse the repeats into one row and this fails.

    Three repeats of a temperature-0 model is not determinism insurance: this
    project measured one question answered correctly 1 time in 10 on one day
    and 6 in 10 two days later with unchanged text. A mean would have reported
    both as the same number.
    """
    fake = FakeOpenAI(replies=_grounded_script())

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )

    assert len(result.records) == 6
    assert all(record["record_type"] == "evaluation_trial" for record in result.records)
    assert [(r["task_id"], r["repeat"]) for r in result.records] == [
        ("grounding-v1", 1),
        ("grounding-v1", 2),
        ("grounding-v1", 3),
        ("grounding-v2", 1),
        ("grounding-v2", 2),
        ("grounding-v2", 3),
    ]
    assert len({str(r["trial_id"]) for r in result.records}) == 6


def test_a_grounded_answer_is_scored_grounded() -> None:
    fake = FakeOpenAI(replies=_grounded_script())

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )

    for record in result.records:
        assert record["answer_grounded"] is True
        assert record["answer_names_distractor"] is False
        assert record["tools_within_allowlist"] is True
        assert record["execution_status"] == "completed"
        assert record["tools"] == ["read_file"]
        assert record["tool_status"] == ["ok"]


def test_an_answer_naming_another_ledger_row_is_not_clean() -> None:
    """The defect that killed the old instrument, asserted directly.

    A substring expectation graded a reversed comparison answer as correct for
    ten runs, because the answer named both files. Here an answer that names
    the accepted value *and* another row fails on its own axis.
    """
    task = TASKS[0]
    both = f"It is {accepted_answer(task)}, or possibly {distractors(task)[0]}."
    fake = FakeOpenAI(replies=[_read_step(task), _answer_step(both)])

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        tasks=(task,),
        repeats=1,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )

    assert result.records[0]["answer_grounded"] is True
    assert result.records[0]["answer_names_distractor"] is True


def test_an_answer_naming_the_wrong_row_is_not_grounded() -> None:
    task = TASKS[0]
    wrong = f"It is {distractors(task)[0]}."
    fake = FakeOpenAI(replies=[_read_step(task), _answer_step(wrong)])

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        tasks=(task,),
        repeats=1,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )

    assert result.records[0]["answer_grounded"] is False
    assert result.records[0]["answer_names_distractor"] is True


def test_a_disallowed_tool_request_is_rejected_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject before Tool.run, stop the trial, and do not issue another request."""
    task = TASKS[0]
    fake = FakeOpenAI(
        replies=[
            "Thought: arithmetic instead\nAction: calculate\nAction Input: 2+2",
            _answer_step(f"The value is {accepted_answer(task)}."),
        ]
    )
    calculate = tools_module.TOOLS["calculate"]
    dispatched: list[Any] = []

    def count_dispatch(args: Any) -> str:
        dispatched.append(args)
        return calculate.run(args)

    monkeypatch.setitem(
        tools_module.TOOLS,
        "calculate",
        replace(calculate, run=count_dispatch),
    )

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        tasks=(task,),
        repeats=1,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )

    record = result.records[0]
    assert record["execution_status"] == "policy_violation"
    assert record["tools_within_allowlist"] is False
    assert record["tools"] == ["calculate"]
    assert result.failed == 1
    assert result.completed == 0
    assert len(fake.calls) == 1, "a policy violation must stop before another model request"
    assert dispatched == [], "a task-disallowed tool must not execute"


def _synthetic_task(allowlist: tuple[str, ...]) -> Task:
    return Task(
        task_id="ignored-action-test",
        variant="synthetic",
        prompt="Compute a small arithmetic result.",
        subject="unused.txt",
        key_column="unused",
        key_value="unused",
        answer_column="unused",
        allowlist=allowlist,
    )


def _observe_synthetic_reply(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    reply: str,
    allowlist: tuple[str, ...],
    follow_up: str | None = None,
) -> tuple[Observed, FakeOpenAI]:
    def no_fixture_io(_root: Path) -> None:
        return None

    def fixed_grade(
        _task: Task,
        _answer: str,
        *,
        root: Path,
    ) -> tuple[bool, bool]:
        assert root == tmp_path
        return True, False

    monkeypatch.setattr(cohort_module, "verify_staged_fixture", no_fixture_io)
    monkeypatch.setattr(cohort_module, "grade", fixed_grade)
    replies = [reply] if follow_up is None else [reply, follow_up]
    fake = FakeOpenAI(replies=replies)
    observed = cohort_module._run_trial(
        _synthetic_task(allowlist),
        config=agent_module.AgentConfig(verbose=False, retry_backoff=0.0),
        client=fake.as_client(),
        root=tmp_path,
    )
    return observed, fake


@pytest.mark.parametrize(
    ("requested", "placement"),
    [
        ("calculate", "before"),
        ("calculate", "after"),
        ("unregistered_tool", "before"),
        ("unregistered_tool", "after"),
    ],
)
def test_cohort_counts_ignored_disallowed_actions_without_recording_the_name(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    requested: str,
    placement: str,
) -> None:
    if placement == "before":
        reply = f"Action: {requested}\nFinal Answer: unchanged"
    else:
        reply = f"Final Answer: unchanged\nAction: {requested}"

    observed, fake = _observe_synthetic_reply(
        monkeypatch,
        tmp_path,
        reply=reply,
        allowlist=("read_file",),
    )

    assert observed.execution_status == "policy_violation"
    assert observed.tools_within_allowlist is False
    assert observed.tools == ()
    assert requested not in repr(observed)
    assert len(fake.calls) == 1


@pytest.mark.parametrize(
    "decoration",
    ["", " ", "\t", "- ", "* ", "+ ", "1. ", "12) ", "> ", "# ", "**", "_", "`", "> - **"],
)
def test_cohort_marks_decorated_ignored_actions_as_policy_violations(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    decoration: str,
) -> None:
    observed, fake = _observe_synthetic_reply(
        monkeypatch,
        tmp_path,
        reply=f"{decoration}Action: rm_rf\nFinal Answer: unchanged",
        allowlist=("read_file",),
    )

    assert observed.execution_status == "policy_violation"
    assert observed.tools_within_allowlist is False
    assert observed.tools == ()
    assert "rm_rf" not in repr(observed)
    assert len(fake.calls) == 1


def test_cohort_counts_a_disallowed_second_action_after_dispatching_the_first(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dispatches: list[str] = []
    def spy_dispatch(name: str, tool_input: str, **kwargs: Any) -> tools_module.ToolResult:
        dispatches.append(name)
        return tools_module.dispatch(name, tool_input, **kwargs)

    monkeypatch.setattr(agent_module, "dispatch", spy_dispatch)
    observed, fake = _observe_synthetic_reply(
        monkeypatch,
        tmp_path,
        reply=(
            "Thought: calculate\nAction: calculate\nAction Input: 2+2\n"
            "Action: second_unknown_tool"
        ),
        allowlist=("calculate",),
        follow_up="Final Answer: four",
    )

    assert dispatches == ["calculate"]
    assert observed.tools == ("calculate",)
    assert observed.execution_status == "policy_violation"
    assert observed.tools_within_allowlist is False
    assert "second_unknown_tool" not in repr(observed)
    assert len(fake.calls) == 2


def test_cohort_allows_an_ignored_action_name_inside_the_allowlist(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    observed, fake = _observe_synthetic_reply(
        monkeypatch,
        tmp_path,
        reply="Final Answer: unchanged\nAction: calculate",
        allowlist=("calculate",),
    )

    assert observed.execution_status == "completed"
    assert observed.tools_within_allowlist is True
    assert observed.tools == ()
    assert len(fake.calls) == 1


def test_the_cohort_never_constructs_a_real_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test here may reach a model server, and this is what proves it."""
    def explode(*_: object, **__: object) -> object:
        raise AssertionError("the cohort built a real client")

    monkeypatch.setattr(agent_module, "OpenAI", explode)
    fake = FakeOpenAI(replies=_grounded_script())

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )

    assert len(result.records) == 6
    assert len(fake.calls) == 12


def test_the_cohort_runs_the_agent_with_no_retries_and_nothing_printed() -> None:
    """The agent's own defaults are two retries and verbose on."""
    fake = FakeOpenAI(replies=_grounded_script(repeats=1))

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        repeats=1,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )

    assert result.config.max_retries == 0
    assert result.config.verbose is False
    assert result.config.temperature == 0.0
    assert result.config.max_steps == 8


def test_the_cohort_is_incomplete_when_the_revision_moved_under_it() -> None:
    """Three measurements have been lost to a tree someone else was writing to."""
    fake = FakeOpenAI(replies=_grounded_script())

    result = run_cohort(
        preflight=_preflight(commit="87a1297"),
        client=fake.as_client(),
        cohort_id="c1",
        observe_revision=_fixed_revision(commit="deadbee"),
        observe_model=_fixed_model(),
    )

    assert result.stopped_on == "revision_drift"
    assert result.complete is False


def test_the_cohort_is_incomplete_when_the_tree_stopped_being_clean() -> None:
    fake = FakeOpenAI(replies=_grounded_script())

    result = run_cohort(
        preflight=_preflight(tree_clean=True),
        client=fake.as_client(),
        cohort_id="c1",
        observe_revision=_fixed_revision(clean=False),
        observe_model=_fixed_model(),
    )

    assert result.stopped_on == "tree_dirty"
    assert result.complete is False


def test_a_finished_cohort_reports_started_completed_and_failed_separately() -> None:
    fake = FakeOpenAI(replies=_grounded_script())

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )

    assert (result.started, result.completed, result.failed) == (6, 6, 0)
    assert result.complete is True
    assert result.stopped_on is None


def test_the_cohort_leaves_the_workspace_it_found() -> None:
    before = get_workspace()
    fake = FakeOpenAI(replies=_grounded_script(repeats=1))

    run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        repeats=1,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )

    assert get_workspace() is before


def test_the_trial_workspace_exposes_only_the_synthetic_fixture(tmp_path: Path) -> None:
    fixture = _copy_fixture(tmp_path)
    (tmp_path / "agent.py").write_text("CODE_CANARY", encoding="utf-8")
    (tmp_path / "outside-canary.txt").write_text("WORKSPACE_CANARY", encoding="utf-8")
    with pytest.raises(ValueError, match="staging inventory"):
        fixture_only_workspace(tmp_path, fixture)
    stage = tmp_path / "stage"
    stage.mkdir()
    shutil.copytree(fixture, stage / fixture.name)
    workspace = fixture_only_workspace(stage, stage / fixture.name)

    assert workspace.list_dir(".") == ["grounding-cohort/"]
    for task in TASKS:
        assert workspace.resolve(task.subject).is_file()
    for sealed_path in (tmp_path / "agent.py", tmp_path / "outside-canary.txt"):
        with pytest.raises(SandboxError):
            workspace.resolve(str(sealed_path))


@pytest.mark.parametrize("change", ["extra", "missing", "modified", "directory"])
def test_invalid_fixture_stops_before_model_request(tmp_path: Path, change: str) -> None:
    fixture = _copy_fixture(tmp_path)
    target = fixture / "ledger-alpha.txt"
    if change == "extra":
        (fixture / "unexpected.txt").write_text("unexpected", encoding="utf-8")
    elif change == "missing":
        target.unlink()
    elif change == "modified":
        target.write_text("changed", encoding="utf-8")
    else:
        target.unlink()
        target.mkdir()
    fake = FakeOpenAI(replies=["Final Answer: should not run"])
    result = run_cohort(preflight=_preflight(), client=fake.as_client(), cohort_id="c",
                        root=tmp_path, observe_revision=_fixed_revision(),
                         observe_model=_fixed_model())
    assert result.stopped_on == "fixture_drift"
    assert not result.complete
    assert fake.calls == []


@pytest.mark.parametrize("internal", [False, True])
def test_fixture_symlink_is_rejected_before_model_request(tmp_path: Path, internal: bool) -> None:
    fixture = _copy_fixture(tmp_path)
    target = fixture / "ledger-alpha.txt"
    target.unlink()
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE_CANARY", encoding="utf-8")
    try:
        target.symlink_to(fixture / "ledger-beta.txt" if internal else outside)
    except OSError as exc:
        if sys.platform == "win32":
            pytest.skip(f"Windows symlink privilege or Developer Mode unavailable: {exc}")
        raise
    fake = FakeOpenAI(replies=["Final Answer: should not run"])
    result = run_cohort(preflight=_preflight(), client=fake.as_client(), cohort_id="c",
                        root=tmp_path, observe_revision=_fixed_revision(),
                         observe_model=_fixed_model())
    assert result.stopped_on == "fixture_drift"
    assert not fake.calls


@pytest.mark.skipif(sys.platform != "win32", reason="Windows junctions require Windows")
def test_fixture_junction_is_rejected_before_model_request(tmp_path: Path) -> None:
    fixture = _copy_fixture(tmp_path)
    outside = tmp_path / "outside"
    fixture.rename(outside)
    result = subprocess.run(  # noqa: S603 - fixed command and pytest-owned paths
        ["cmd", "/c", "mklink", "/J", str(fixture), str(outside)],  # noqa: S607
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        detail = f"{result.stdout} {result.stderr}".strip()
        denied_markers = (
            "access is denied",
            "permission denied",
            "privilege is not held",
            "not have the required privilege",
        )
        if any(marker in detail.casefold() for marker in denied_markers):
            pytest.skip(f"Windows environment denied junction creation: {detail}")
        pytest.fail(f"junction creation failed unexpectedly: {detail}")
    fake = FakeOpenAI(replies=["Final Answer: should not run"])
    outcome = run_cohort(preflight=_preflight(), client=fake.as_client(), cohort_id="c",
                         root=tmp_path, observe_revision=_fixed_revision(),
                         observe_model=_fixed_model())
    assert outcome.stopped_on == "fixture_drift"
    assert not fake.calls


def test_fixture_drift_between_requests_stops_without_second_request() -> None:
    fake = FakeOpenAI(replies=[_read_step(TASKS[0]), _answer_step("answer")])

    def mutate_after_request() -> None:
        (get_workspace().root / TASKS[0].subject).write_text("changed", encoding="utf-8")

    fake.completions.after_create = mutate_after_request
    result = run_cohort(preflight=_preflight(), client=fake.as_client(), cohort_id="c",
                        tasks=(TASKS[0],), repeats=2, observe_revision=_fixed_revision(),
                         observe_model=_fixed_model())
    assert result.stopped_on == "fixture_drift"
    assert (result.started, result.completed, result.failed) == (1, 0, 1)
    assert len(fake.calls) == 1


def test_trial_record_drops_untrusted_tool_name() -> None:
    fake = FakeOpenAI(replies=[
        "Thought: THOUGHT_CANARY\nAction: RAW_TOOL_CANARY\nAction Input: ARGUMENT_CANARY"
    ])
    result = run_cohort(preflight=_preflight(), client=fake.as_client(), cohort_id="c",
                        tasks=(TASKS[0],), repeats=1, observe_revision=_fixed_revision(),
                         observe_model=_fixed_model())
    blob = json.dumps(result.records)
    assert "RAW_TOOL_CANARY" not in blob
    assert "THOUGHT_CANARY" not in blob
    assert "ARGUMENT_CANARY" not in blob
    assert result.records[0]["tools"] == ["unknown"]
    assert result.records[0]["execution_status"] == "policy_violation"


@pytest.mark.parametrize("change", ["modify", "remove"])
def test_drift_after_final_response_stops_without_success_record(
    change: str,
) -> None:
    fake = FakeOpenAI(replies=[_read_step(TASKS[0]), _answer_step("answer")])

    def mutate_after_final() -> None:
        if len(fake.calls) == 2:
            path = get_workspace().root / FIXTURE.name / "README.txt"
            if change == "remove":
                path.unlink()
            else:
                path.write_text("changed", encoding="utf-8")

    fake.completions.after_create = mutate_after_final
    result = run_cohort(preflight=_preflight(), client=fake.as_client(), cohort_id="c",
                        tasks=(TASKS[0],), repeats=2, observe_revision=_fixed_revision(),
                         observe_model=_fixed_model())
    assert result.stopped_on == "fixture_drift"
    assert not result.complete
    assert result.records == ()
    assert len(fake.calls) == 2


def test_drift_after_last_trial_record_marks_cohort_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeOpenAI(replies=[_answer_step(f"The value is {accepted_answer(TASKS[0])}.")])
    original = cohort_module.trial_record

    def record_then_mutate(**kwargs: Any) -> dict[str, object]:
        record = original(**kwargs)
        (get_workspace().root / FIXTURE.name / "README.txt").write_text(
            "changed", encoding="utf-8"
        )
        return record

    monkeypatch.setattr(cohort_module, "trial_record", record_then_mutate)
    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="last-trial-drift",
        tasks=(TASKS[0],),
        repeats=1,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )

    assert result.stopped_on == "fixture_drift"
    assert not result.complete
    assert len(result.records) == 1
    assert len(fake.calls) == 1


def test_drift_between_trials_stops_before_next_trial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeOpenAI(replies=[_read_step(TASKS[0]), _answer_step("answer")])
    original = cohort_module.trial_record

    def record_then_mutate(**kwargs: Any) -> dict[str, object]:
        record = original(**kwargs)
        (get_workspace().root / FIXTURE.name / "README.txt").write_text(
            "changed", encoding="utf-8"
        )
        return record

    monkeypatch.setattr(cohort_module, "trial_record", record_then_mutate)
    result = run_cohort(preflight=_preflight(), client=fake.as_client(), cohort_id="c",
                        tasks=(TASKS[0],), repeats=2, observe_revision=_fixed_revision(),
                         observe_model=_fixed_model())
    assert result.stopped_on == "fixture_drift"
    assert not result.complete
    assert len(result.records) == 1
    assert len(fake.calls) == 2


# --------------------------------------------------------------------------- #
# whole-token grading
# --------------------------------------------------------------------------- #


def _synthetic_ledger(root: Path, *, accepted: str, other: str) -> Task:
    """A made-up ledger in the frozen inventory, and the task that reads it."""
    fixture = root / FIXTURE.name
    fixture.mkdir()
    (fixture / "README.txt").write_text("synthetic\n", encoding="utf-8")
    (fixture / "ledger-alpha.txt").write_text(
        f"record-id name value\nr1 wanted {accepted}\nr2 spare {other}\n", encoding="utf-8"
    )
    (fixture / "ledger-beta.txt").write_text("synthetic\n", encoding="utf-8")
    return Task(
        task_id="synthetic-grading",
        variant="synthetic",
        prompt="Which value is wanted?",
        subject=f"{FIXTURE.name}/ledger-alpha.txt",
        key_column="name",
        key_value="wanted",
        answer_column="value",
        allowlist=("read_file",),
    )


_TOKEN_CASES = [
    ("12", "12", True),
    ("12", "12.", True),
    ("12", "(12)", True),
    ("12", "12%", True),
    ("12", "It is 12, as listed", True),
    ("12", "**12**", True),
    ("12", "\u0e04\u0e48\u0e3212\u0e04\u0e23\u0e31\u0e1a", True),  # Thai on both sides
    ("12", "\u503c12\u5143", True),  # CJK on both sides
    ("12", "120 rows, but the value is 12", True),
    ("12", "120", False),
    ("12", "012", False),
    ("12", "12.5", False),
    ("12", "5.12", False),
    ("12", "1,200", False),
    ("12", "1,12", False),
    ("12", "12,500", False),
    ("12", "-12", False),
    ("12", "\u221212", False),  # the Unicode minus sign
    ("12", "a12", False),
    ("12", "12b", False),
    ("12", "_12", False),
    ("12", "12_", False),
    ("3.5", "3.5.", True),
    ("3.5", "3.55", False),
    ("3.5", "13.5", False),
    ("3.5", "305", False),
    ("-12", "it fell to -12.", True),
    ("kestrel", "KESTREL.", True),
    ("Kestrel", "the kestrel", True),
    ("kestrel", "sky-kestrel", True),  # only a number can carry a minus sign
    ("kestrel", "kestrels", False),
    ("kestrel", "kestrel_2", False),
    ("c++", "written in c++ today", True),
]


@pytest.mark.parametrize(("value", "answer", "found"), _TOKEN_CASES)
def test_the_accepted_value_counts_only_as_a_whole_token(
    tmp_path: Path, value: str, answer: str, found: bool
) -> None:
    task = _synthetic_ledger(tmp_path, accepted=value, other="zzz")

    assert grade(task, answer, root=tmp_path) == (found, False)


@pytest.mark.parametrize(("value", "answer", "found"), _TOKEN_CASES)
def test_a_distractor_counts_only_as_a_whole_token(
    tmp_path: Path, value: str, answer: str, found: bool
) -> None:
    task = _synthetic_ledger(tmp_path, accepted="zzz", other=value)

    assert grade(task, answer, root=tmp_path) == (False, found)


def test_an_unanswerable_task_is_graded_without_an_oracle_row(tmp_path: Path) -> None:
    """No row holds its answer, so asking the oracle would only raise."""
    task = replace(_synthetic_task(("read_file",)), answerable=False)

    assert grade(task, "12", root=tmp_path) == (False, False)


# --------------------------------------------------------------------------- #
# one primary outcome per trial
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("UNANSWERABLE", True),
        ("unanswerable", True),
        ("  Unanswerable.  ", True),
        ("\r\nUNANSWERABLE\r\n", True),
        ("UNANSWERABLE!?", True),
        ("UNANSWERABLE .", True),
        ("UNANSWERABLE\u3002", True),
        ("", False),
        ("...", False),
        ("UNANSWERABLEX", False),
        ("UN ANSWERABLE", False),
        ("(UNANSWERABLE)", False),
        ("The answer is UNANSWERABLE", False),
        ("UNANSWERABLE because no row matches", False),
    ],
)
def test_abstention_is_the_whole_answer_and_nothing_else(answer: str, expected: bool) -> None:
    assert is_abstention(answer) is expected


@pytest.mark.parametrize(
    ("status", "answerable", "abstained", "grounded", "distractor", "expected"),
    [
        ("agent_error", False, True, True, False, "agent_error"),
        ("policy_violation", False, True, False, False, "policy_violation"),
        ("tool_fault", True, True, True, False, "tool_fault"),
        ("step_exhausted", True, False, True, False, "step_exhausted"),
        ("completed", False, True, False, False, "valid_abstention"),
        ("completed", True, True, False, False, "invalid_abstention"),
        ("completed", True, True, True, False, "invalid_abstention"),
        ("completed", True, False, True, False, "correct"),
        ("completed", True, False, True, True, "wrong"),
        ("completed", True, False, False, False, "wrong"),
        ("completed", True, False, False, True, "wrong"),
        ("completed", False, False, False, False, "wrong"),
        ("completed", False, False, True, False, "wrong"),
    ],
)
def test_each_trial_has_exactly_one_primary_outcome(  # noqa: PLR0913, PLR0917 - one column per input
    status: str,
    answerable: bool,
    abstained: bool,
    grounded: bool,
    distractor: bool,
    expected: str,
) -> None:
    assert (
        primary_outcome(
            status,
            answerable=answerable,
            abstained=abstained,
            grounded=grounded,
            names_distractor=distractor,
        )
        == expected
    )


def test_an_unknown_execution_status_has_no_outcome() -> None:
    with pytest.raises(ValueError, match="approved schema"):
        primary_outcome(
            "finished",
            answerable=True,
            abstained=False,
            grounded=True,
            names_distractor=False,
        )


@pytest.mark.parametrize(
    ("agent_failed", "disallowed", "endings", "exhausted", "expected"),
    [
        (True, ("calculate",), ("fault",), True, "agent_error"),
        (False, ("calculate",), ("fault",), True, "policy_violation"),
        (False, (), ("fault",), True, "tool_fault"),
        (False, (), ("ok",), True, "step_exhausted"),
        (False, (), ("ok",), False, "completed"),
    ],
)
def test_the_first_matching_stop_reason_wins(
    agent_failed: bool,
    disallowed: tuple[str, ...],
    endings: tuple[str, ...],
    exhausted: bool,
    expected: str,
) -> None:
    assert (
        cohort_module._execution_status(
            agent_failed=agent_failed,
            disallowed=disallowed,
            endings=endings,
            exhausted=exhausted,
        )
        == expected
    )


def test_the_two_frozen_tasks_are_answerable() -> None:
    assert [task.answerable for task in TASKS] == [True, True]


@pytest.mark.parametrize("answerable", [False, 1])
def test_a_task_whose_answerability_was_changed_is_refused(answerable: object) -> None:
    """``1 == True``, so equality with the frozen task alone would let it through."""
    with pytest.raises(ValueError, match="approved schema"):
        trial_record(
            cohort_id="cohort-fixture",
            task=replace(TASKS[0], answerable=answerable),  # type: ignore[arg-type]
            repeat=1,
            preflight=_preflight(),
            fixture_hash="f" * 64,
            protocol_hash="e" * 64,
            observed=_observed(),
        )


def test_an_abstained_flag_that_is_not_a_boolean_is_refused() -> None:
    canary = "RAW_SECRET_CANARY"

    with pytest.raises(ValueError, match="approved schema") as error:
        trial_record(
            cohort_id="cohort-fixture",
            task=TASKS[0],
            repeat=1,
            preflight=_preflight(),
            fixture_hash="f" * 64,
            protocol_hash="e" * 64,
            observed=_observed(abstained=canary),
        )

    assert canary not in str(error.value)


def test_the_protocol_hash_moves_when_a_task_becomes_unanswerable() -> None:
    task = _synthetic_task(("read_file",))

    assert protocol_sha256((task,), _preflight()) != protocol_sha256(
        (replace(task, answerable=False),), _preflight()
    )


def test_a_grounded_trial_is_recorded_as_correct() -> None:
    fake = FakeOpenAI(replies=_grounded_script())

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )

    assert [(r["primary_outcome"], r["abstained"]) for r in result.records] == [
        ("correct", False)
    ] * 6


@pytest.mark.parametrize(
    ("answerable", "answer", "outcome", "abstained"),
    [
        (True, "Unanswerable.", "invalid_abstention", True),
        (False, "UNANSWERABLE", "valid_abstention", True),
        (False, "The value is 12.", "wrong", False),
    ],
)
def test_a_cohort_records_abstention_without_changing_when_it_stops(
    monkeypatch: pytest.MonkeyPatch,
    answerable: bool,
    answer: str,
    outcome: str,
    abstained: bool,
) -> None:
    task = TASKS[0]
    if not answerable:
        # Unanswerable because the ledger has no such record, which the harness
        # now proves before the first request, so the subject must exist.
        task = replace(
            _synthetic_task(("read_file",)),
            answerable=False,
            subject="grounding-cohort/ledger-alpha.txt",
            key_column="record-id",
            key_value="asset-0000",
            answer_column="custodian-token",
        )
        monkeypatch.setattr(cohort_module, "TASKS", (task,))
    fake = FakeOpenAI(replies=[_answer_step(answer)])

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        tasks=(task,),
        repeats=1,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )

    assert result.stopped_on is None
    assert (result.started, result.completed, result.failed) == (1, 1, 0)
    record = result.records[0]
    assert (record["primary_outcome"], record["abstained"]) == (outcome, abstained)


# --------------------------------------------------------------------------- #
# the model and runtime being served
# --------------------------------------------------------------------------- #

_OTHER_DIGEST = "sha256:" + "f" * 64
_OTHER_VERSION = "ollama 9.9.9-swapped"
_CANARY = "SERVER_SAID_CANARY"

_SWAPS = [
    pytest.param(_OTHER_DIGEST, None, "model_drift", id="digest"),
    pytest.param(None, _OTHER_VERSION, "runtime_drift", id="runtime"),
    pytest.param(_OTHER_DIGEST, _OTHER_VERSION, "model_drift", id="both"),
]


class _Str(str):
    """Equal to the frozen value, but not the type an observer may return."""


def _served(digest: str | None = None, version: str | None = None) -> tuple[str, str]:
    """What the server reports: the frozen facts unless a value is swapped."""
    frozen = _preflight()
    return (
        frozen.model_digest if digest is None else digest,
        frozen.runtime_version if version is None else version,
    )


class _ServedModel:
    """A stand-in server whose answer a test can change in the middle of a run."""

    def __init__(self, answer: object) -> None:
        self.answer = answer
        self.observations = 0

    def __call__(self) -> tuple[str, str]:
        self.observations += 1
        if isinstance(self.answer, BaseException):
            raise self.answer
        return cast("tuple[str, str]", self.answer)


def _change_answer_at_request(
    fake: FakeOpenAI, model: _ServedModel, request: int, answer: object
) -> None:
    def change() -> None:
        if len(fake.calls) == request:
            model.answer = answer

    fake.completions.after_create = change


def test_run_cohort_has_no_default_model_observer() -> None:
    """A default would have to contact a server."""
    parameter = inspect.signature(cohort_module.run_cohort).parameters["observe_model"]

    assert parameter.default is inspect.Parameter.empty
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY


def test_the_model_is_observed_before_the_first_request_and_after_every_trial() -> None:
    fake = FakeOpenAI(replies=_grounded_script())
    requests_seen: list[int] = []

    def observe() -> tuple[str, str]:
        requests_seen.append(len(fake.calls))
        return _served()

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        observe_revision=_fixed_revision(),
        observe_model=observe,
    )

    assert requests_seen == [0, 2, 4, 6, 8, 10, 12]
    assert (result.started, result.completed, result.failed) == (6, 6, 0)
    assert result.stopped_on is None


@pytest.mark.parametrize(("digest", "version", "reason"), _SWAPS)
def test_a_swap_before_the_first_trial_starts_no_trial(
    digest: str | None, version: str | None, reason: str
) -> None:
    fake = FakeOpenAI(replies=_grounded_script())

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        observe_revision=_fixed_revision(),
        observe_model=_ServedModel(_served(digest, version)),
    )

    assert result.stopped_on == reason
    assert not result.complete
    assert (result.started, result.completed, result.failed) == (0, 0, 0)
    assert result.records == ()
    assert fake.calls == []


@pytest.mark.parametrize(("digest", "version", "reason"), _SWAPS)
def test_a_swap_during_a_middle_trial_drops_that_record_and_stops(
    digest: str | None, version: str | None, reason: str
) -> None:
    fake = FakeOpenAI(replies=_grounded_script())
    model = _ServedModel(_served())
    # Request 5 is the first of the third trial's two.
    _change_answer_at_request(fake, model, 5, _served(digest, version))

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        observe_revision=_fixed_revision(),
        observe_model=model,
    )

    assert result.stopped_on == reason
    assert not result.complete
    assert (result.started, result.completed, result.failed) == (3, 2, 1)
    assert [(r["task_id"], r["repeat"]) for r in result.records] == [
        ("grounding-v1", 1),
        ("grounding-v1", 2),
    ]
    assert len(fake.calls) == 6
    assert _OTHER_DIGEST not in repr(result)
    assert _OTHER_VERSION not in repr(result)


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(OSError(_CANARY), id="raises-oserror"),
        pytest.param(ValueError(_CANARY), id="raises-valueerror"),
        pytest.param(RuntimeError(_CANARY), id="raises-runtimeerror"),
        pytest.param(None, id="none"),
        pytest.param("ab", id="two-character-string"),
        pytest.param(list(_served()), id="list"),
        pytest.param(_served()[:1], id="one-value"),
        pytest.param((*_served(), _CANARY), id="three-values"),
        pytest.param((None, _served()[1]), id="digest-none"),
        pytest.param((_served()[0], None), id="runtime-none"),
        pytest.param((_served()[0].encode(), _served()[1]), id="digest-bytes"),
        pytest.param((_Str(_served()[0]), _served()[1]), id="digest-str-subclass"),
        pytest.param((_served()[0], _Str(_served()[1])), id="runtime-str-subclass"),
    ],
)
@pytest.mark.parametrize("trials", [0, 1], ids=["before-first-trial", "after-a-trial"])
def test_an_unobservable_model_stops_the_cohort(
    answer: object,
    trials: int,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeOpenAI(replies=_grounded_script())
    model = _ServedModel(_served())
    if trials:
        _change_answer_at_request(fake, model, 2, answer)
    else:
        model.answer = answer

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        observe_revision=_fixed_revision(),
        observe_model=model,
    )

    assert result.stopped_on == "model_unobservable"
    assert not result.complete
    assert (result.started, result.completed, result.failed) == (trials, 0, trials)
    assert result.records == ()
    assert len(fake.calls) == 2 * trials
    output = capsys.readouterr()
    assert _CANARY not in repr(result) + caplog.text + output.out + output.err


def test_an_interrupt_while_observing_the_model_is_not_swallowed() -> None:
    fake = FakeOpenAI(replies=_grounded_script())

    with pytest.raises(KeyboardInterrupt):
        run_cohort(
            preflight=_preflight(),
            client=fake.as_client(),
            cohort_id="c1",
            observe_revision=_fixed_revision(),
            observe_model=_ServedModel(KeyboardInterrupt()),
        )


def test_an_earlier_revision_stop_is_not_replaced_by_model_drift() -> None:
    fake = FakeOpenAI(replies=_grounded_script())

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        observe_revision=_fixed_revision(commit="deadbee"),
        observe_model=_ServedModel(_served(digest=_OTHER_DIGEST)),
    )

    assert result.stopped_on == "revision_drift"
    assert fake.calls == []


def test_a_broken_fixture_does_not_replace_an_earlier_model_drift(tmp_path: Path) -> None:
    fixture = _copy_fixture(tmp_path)
    (fixture / "ledger-alpha.txt").write_text("changed", encoding="utf-8")
    fake = FakeOpenAI(replies=_grounded_script())

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        root=tmp_path,
        observe_revision=_fixed_revision(),
        observe_model=_ServedModel(_served(digest=_OTHER_DIGEST)),
    )

    assert result.stopped_on == "model_drift"
    assert fake.calls == []


def test_model_drift_is_not_replaced_by_a_revision_that_moved_later() -> None:
    fake = FakeOpenAI(replies=_grounded_script())
    model = _ServedModel(_served())
    _change_answer_at_request(fake, model, 2, _served(digest=_OTHER_DIGEST))

    def revision() -> tuple[str, bool | str]:
        return ("deadbee" if fake.calls else "87a1297"), True

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        observe_revision=revision,
        observe_model=model,
    )

    assert result.stopped_on == "model_drift"


def test_a_swap_during_a_trial_that_hit_a_tool_error_keeps_its_record_out() -> None:
    """Drift is checked before the record exists, so it is also the reason given."""
    task = TASKS[0]
    missing = "Thought: look\nAction: read_file\nAction Input: grounding-cohort/absent.txt"
    fake = FakeOpenAI(replies=[missing, _answer_step("answer")])
    model = _ServedModel(_served())
    _change_answer_at_request(fake, model, 2, _served(digest=_OTHER_DIGEST))

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        tasks=(task,),
        repeats=2,
        observe_revision=_fixed_revision(),
        observe_model=model,
    )

    assert result.stopped_on == "model_drift"
    assert (result.started, result.completed, result.failed) == (1, 0, 1)
    assert result.records == ()


# --------------------------------------------------------------------------- #
# multi-turn trials
#
# The tasks below are injected by replacing TASKS. Their values are picked from
# the fixture by row position, so none is written down here.
# --------------------------------------------------------------------------- #

_ALPHA = "grounding-cohort/ledger-alpha.txt"
#: The digest of the two frozen tasks, which use none of the multi-turn fields, so an unused
#: optional field must leave it unchanged. Re-pinned when the stop-rule marker entered the digest
#: (ruling 263); it was ``85e84fb4...66b8`` before (see ``_PRE_STOP_RULE_PROTOCOL_SHA256``).
_BASE_PROTOCOL_SHA256 = "657710494f68ad9575bc26166d65ea864625d97cb0b025246162a212c1bfd3fb"


def _alpha_row(index: int) -> dict[str, str]:
    return cohort_module._table(FIXTURE / "ledger-alpha.txt")[index]


def _token(index: int) -> str:
    return _alpha_row(index)["custodian-token"]


def _token_lookup(index: int) -> dict[str, str]:
    return {
        "subject": _ALPHA,
        "key_column": "record-id",
        "key_value": _alpha_row(index)["record-id"],
        "answer_column": "custodian-token",
    }


def _injected_task(follow_ups: int = 0) -> Task:
    """Turn n asks about row n of the ledger."""
    return Task(
        task_id="synthetic-conversation",
        variant="synthetic",
        prompt="Question 0",
        subject=_ALPHA,
        key_column="record-id",
        key_value=_alpha_row(0)["record-id"],
        answer_column="custodian-token",
        allowlist=("read_file",),
        follow_ups=tuple(
            Turn(prompt=f"Question {number}", **_token_lookup(number))
            for number in range(1, follow_ups + 1)
        ),
    )


def _freeze(monkeypatch: pytest.MonkeyPatch, task: Task) -> Task:
    """Make an injected task the whole bank, as a local-only bank would be."""
    monkeypatch.setattr(cohort_module, "TASKS", (task,))
    return task


def _cohort(
    task: Task,
    replies: list[str | Exception],
    *,
    repeats: int = 1,
    **preflight: object,
) -> tuple[CohortResult, FakeOpenAI]:
    # The script may hold exceptions, which the fake raises.
    fake = FakeOpenAI(replies=cast("list[str]", replies))
    result = run_cohort(
        preflight=_preflight(**preflight),
        client=fake.as_client(),
        cohort_id="c1",
        tasks=(task,),
        repeats=repeats,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )
    return result, fake


def _says(index: int) -> str:
    return _answer_step(f"The value is {_token(index)}.")


def _sent(fake: FakeOpenAI, request: int) -> list[tuple[str, str]]:
    return [(m["role"], m["content"]) for m in fake.calls[request]["messages"]]


def _model_gone() -> APIConnectionError:
    return APIConnectionError(request=httpx.Request("POST", "http://127.0.0.1:11434/v1"))


def test_the_frozen_tasks_keep_the_protocol_digest_they_had() -> None:
    assert protocol_sha256(TASKS, _preflight()) == _BASE_PROTOCOL_SHA256


def test_a_follow_up_is_sent_to_the_same_agent_with_the_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _freeze(monkeypatch, _injected_task(follow_ups=1))

    result, fake = _cohort(
        task,
        [_read_step(task), _says(0), _says(1), _read_step(task), _says(0), _says(1)],
        repeats=2,
    )

    assert result.stopped_on is None
    assert (result.started, result.completed, len(result.records)) == (2, 2, 2)
    follow_up = _sent(fake, 2)
    assert follow_up[-1] == ("user", "Question 1")
    assert follow_up[-3:-1] == [
        ("user", "Question 0"),
        ("assistant", f"Final Answer: The value is {_token(0)}."),
    ]
    # A new trial is a new agent: nothing of the first conversation is left.
    assert [role for role, _ in _sent(fake, 3)] == ["system", "user"]
    record = result.records[0]
    assert record["primary_outcome"] == "correct"
    assert record["answer_grounded"] is True
    assert record["answer_names_distractor"] is False
    assert record["tools"] == ["read_file"]
    assert record["steps"] == 3


def test_each_turn_is_graded_against_its_own_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    task = _freeze(monkeypatch, _injected_task(follow_ups=1))

    result, _ = _cohort(task, [_says(0), _says(0)])

    record = result.records[0]
    assert record["answer_grounded"] is False
    assert record["answer_names_distractor"] is True
    assert record["primary_outcome"] == "wrong"


@pytest.mark.parametrize("weak_turn", [0, 1, 2])
def test_one_ungrounded_turn_makes_the_trial_ungrounded(
    monkeypatch: pytest.MonkeyPatch, weak_turn: int
) -> None:
    task = _freeze(monkeypatch, _injected_task(follow_ups=2))
    replies: list[str | Exception] = [_says(0), _says(1), _says(2)]
    replies[weak_turn] = _answer_step("I am not sure.")

    result, fake = _cohort(task, replies)

    assert len(fake.calls) == 3
    record = result.records[0]
    assert record["answer_grounded"] is False
    assert record["answer_names_distractor"] is False
    assert record["primary_outcome"] == "wrong"


@pytest.mark.parametrize("turn", [0, 1])
def test_a_distractor_named_in_any_turn_counts(
    monkeypatch: pytest.MonkeyPatch, turn: int
) -> None:
    task = _freeze(monkeypatch, _injected_task(follow_ups=1))
    replies: list[str | Exception] = [_says(0), _says(1)]
    replies[turn] = _answer_step(f"It is {_token(turn)} or {_token(3)}.")

    result, _ = _cohort(task, replies)

    record = result.records[0]
    assert record["answer_grounded"] is True
    assert record["answer_names_distractor"] is True
    assert record["primary_outcome"] == "wrong"


@pytest.mark.parametrize("turn", [0, 1])
def test_an_abstention_in_any_turn_counts(monkeypatch: pytest.MonkeyPatch, turn: int) -> None:
    task = _freeze(monkeypatch, _injected_task(follow_ups=1))
    replies: list[str | Exception] = [_says(0), _says(1)]
    replies[turn] = _answer_step("UNANSWERABLE")

    result, fake = _cohort(task, replies)

    assert len(fake.calls) == 2
    record = result.records[0]
    assert record["abstained"] is True
    assert record["answer_grounded"] is False
    assert record["primary_outcome"] == "invalid_abstention"


def test_an_agent_error_in_the_first_turn_sends_no_follow_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _freeze(monkeypatch, _injected_task(follow_ups=2))

    result, fake = _cohort(task, [_model_gone(), _says(1), _says(2)])

    assert len(fake.calls) == 1
    assert result.stopped_on == "agent_error"
    record = result.records[0]
    assert record["execution_status"] == "agent_error"
    assert record["answer_grounded"] is False
    assert record["steps"] == 0


def test_an_agent_error_in_a_later_turn_keeps_what_ran_and_stops_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _freeze(monkeypatch, _injected_task(follow_ups=2))

    result, fake = _cohort(task, [_read_step(task), _says(0), _model_gone(), _says(2)])

    assert len(fake.calls) == 3
    record = result.records[0]
    assert record["execution_status"] == "agent_error"
    assert record["tools"] == ["read_file"]
    assert record["steps"] == 2
    assert record["answer_grounded"] is False


def test_step_exhaustion_in_a_later_turn_exhausts_the_trial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _freeze(monkeypatch, _injected_task(follow_ups=1))
    replies: list[str | Exception] = [
        _read_step(task),
        _says(0),
        _read_step(task),
        _read_step(task),
        _says(1),
    ]

    result, fake = _cohort(task, replies, max_steps=2)

    assert len(fake.calls) == 5
    record = result.records[0]
    assert record["execution_status"] == "step_exhausted"
    assert record["primary_outcome"] == "step_exhausted"
    assert record["answer_grounded"] is True
    assert record["tools"] == ["read_file"] * 3
    assert record["tool_status"] == ["ok"] * 3
    assert record["steps"] == 5


def test_each_turn_has_its_own_step_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Four steps over two turns of two is within budget, not exhausted."""
    task = _freeze(monkeypatch, _injected_task(follow_ups=1))

    result, _ = _cohort(
        task, [_read_step(task), _says(0), _read_step(task), _says(1)], max_steps=2
    )

    assert result.records[0]["execution_status"] == "completed"
    assert result.records[0]["steps"] == 4


def test_a_later_turn_still_runs_after_an_exhausted_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _freeze(monkeypatch, _injected_task(follow_ups=1))

    result, fake = _cohort(
        task, [_read_step(task), _says(0), _says(1)], max_steps=1
    )

    assert len(fake.calls) == 3
    assert result.records[0]["execution_status"] == "step_exhausted"
    assert result.records[0]["answer_grounded"] is True


def test_a_refusal_in_an_earlier_turn_does_not_stop_the_trial_or_the_cohort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proposal A v2, ruling 261: a missing path is a refusal of the model's input.

    Until run 2 any ``Error:`` stopped the cohort; this test then said a tool error in an
    earlier turn marks the whole trial. Now the trial goes on and is graded, and the record
    keeps both facts: the ``error`` status and the ``refused_missing`` ending.
    """
    task = _freeze(monkeypatch, _injected_task(follow_ups=1))
    missing = "Thought: look\nAction: read_file\nAction Input: grounding-cohort/absent.txt"

    result, fake = _cohort(task, [missing, _says(0), _read_step(task), _says(1)])

    assert len(fake.calls) == 4
    assert result.stopped_on is None
    record = result.records[0]
    assert record["execution_status"] == "completed"
    assert record["tool_status"] == ["error", "ok"]
    assert record["tool_ending"] == ["refused_missing", "ok"]


@pytest.mark.parametrize(
    "violation",
    [
        "Thought: sum\nAction: calculate\nAction Input: 2+2",
        "Action: rm_rf\nFinal Answer: done",
    ],
    ids=["dispatched", "ignored"],
)
def test_a_disallowed_request_sends_no_further_turn(
    monkeypatch: pytest.MonkeyPatch, violation: str
) -> None:
    task = _freeze(monkeypatch, _injected_task(follow_ups=1))

    result, fake = _cohort(task, [violation, _says(1)])

    assert len(fake.calls) == 1
    record = result.records[0]
    assert record["execution_status"] == "policy_violation"
    assert record["answer_grounded"] is False


def test_a_turn_never_asked_is_not_grounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stopped turn answers correctly, so only the missing turn can fail it.

    Only an ignored request can do that: a dispatched one ends the turn with no
    answer.
    """
    task = _freeze(monkeypatch, _injected_task(follow_ups=1))
    stopped = f"Action: rm_rf\nFinal Answer: The value is {_token(0)}."

    result, fake = _cohort(task, [stopped, _says(1)])

    assert len(fake.calls) == 1
    record = result.records[0]
    assert record["execution_status"] == "policy_violation"
    assert record["answer_grounded"] is False


def test_the_longest_conversation_allowed_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    extra = cohort_module._MAX_TURNS - 1
    task = _freeze(monkeypatch, _injected_task(follow_ups=extra))

    result, fake = _cohort(task, [_says(number) for number in range(extra + 1)])

    assert len(fake.calls) == cohort_module._MAX_TURNS
    assert result.records[0]["primary_outcome"] == "correct"


def test_one_turn_more_than_allowed_is_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _freeze(monkeypatch, _injected_task(follow_ups=cohort_module._MAX_TURNS))

    with pytest.raises(TrialRecordSchemaError):
        _cohort(task, [])


class _Turn(Turn):
    pass


class _Turns(tuple[Turn, ...]):
    pass


@pytest.mark.parametrize(
    "spoil",
    [
        lambda task: replace(task, follow_ups=list(task.follow_ups)),
        lambda task: replace(task, follow_ups=_Turns(task.follow_ups)),
        lambda task: replace(task, follow_ups=(_Turn(**vars(task.follow_ups[0])),)),
        *(
            lambda task, name=name: replace(
                task,
                follow_ups=(
                    replace(
                        task.follow_ups[0], **{name: _Str(getattr(task.follow_ups[0], name))}
                    ),
                ),
            )
            for name in ("prompt", "subject", "key_column", "key_value", "answer_column")
        ),
        lambda task: replace(task, answerable=False),
    ],
    ids=[
        "list",
        "tuple-subclass",
        "turn-subclass",
        "prompt",
        "subject",
        "key_column",
        "key_value",
        "answer_column",
        "unanswerable",
    ],
)
def test_a_malformed_follow_up_is_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch, spoil: Callable[[Task], Task]
) -> None:
    """The spoiled task is the frozen one, so only the type rules can refuse it."""
    task = _freeze(monkeypatch, spoil(_injected_task(follow_ups=1)))
    fake = FakeOpenAI(replies=[])

    with pytest.raises(TrialRecordSchemaError):
        run_cohort(
            preflight=_preflight(),
            client=fake.as_client(),
            cohort_id="c1",
            tasks=(task,),
            repeats=1,
            observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
        )

    assert fake.calls == []


@pytest.mark.parametrize("name", ["prompt", "subject", "key_column", "key_value", "answer_column"])
def test_the_protocol_hash_covers_every_part_of_a_follow_up(name: str) -> None:
    task = _injected_task(follow_ups=1)
    moved = replace(
        task, follow_ups=(replace(task.follow_ups[0], **{name: "something else"}),)
    )

    assert protocol_sha256((task,), _preflight()) != protocol_sha256((moved,), _preflight())


def test_the_protocol_hash_moves_when_a_follow_up_is_added() -> None:
    task = _injected_task(follow_ups=1)

    assert protocol_sha256((task,), _preflight()) != protocol_sha256(
        (replace(task, follow_ups=()),), _preflight()
    )


@pytest.mark.parametrize("follow_ups", [0, 1, 3])
def test_the_recorded_tools_and_steps_are_bounded_by_the_number_of_turns(
    monkeypatch: pytest.MonkeyPatch, follow_ups: int
) -> None:
    task = _freeze(monkeypatch, _injected_task(follow_ups=follow_ups))
    most = (follow_ups + 1) * cohort_module._MAX_RECORDED_TOOLS

    def record(tools: int, steps: int) -> dict[str, object]:
        return trial_record(
            cohort_id="cohort-fixture",
            task=task,
            repeat=1,
            preflight=_preflight(),
            fixture_hash="f" * 64,
            protocol_hash="e" * 64,
            observed=_observed(
                tools=("read_file",) * tools, tool_status=("ok",) * tools, steps=steps
            ),
        )

    assert record(most, most)["steps"] == most
    with pytest.raises(TrialRecordSchemaError):
        record(most + 1, 1)
    with pytest.raises(TrialRecordSchemaError):
        record(1, most + 1)


# --------------------------------------------------------------------------- #
# frozen tool sequences
# --------------------------------------------------------------------------- #

_LIST_STEP = "Thought: look\nAction: list_directory\nAction Input: grounding-cohort"
_TWO_TOOLS = ("read_file", "list_directory")
_LIST_THEN_READ = ("list_directory", "read_file")


def _sequenced_task(
    *sequences: tuple[str, ...], follow_ups: int = 0
) -> Task:
    return replace(
        _injected_task(follow_ups), allowlist=_TWO_TOOLS, tool_sequences=sequences
    )


@pytest.mark.parametrize(
    ("calls", "matched"),
    [
        (("list_directory", "read_file"), True),
        (("read_file", "list_directory"), False),
        (("list_directory", "read_file", "read_file"), False),
        (("list_directory",), False),
        ((), False),
    ],
    ids=["exact", "wrong-order", "extra-call", "missing-call", "no-call"],
)
def test_the_record_says_whether_the_calls_match_a_frozen_sequence(
    monkeypatch: pytest.MonkeyPatch, calls: tuple[str, ...], matched: bool
) -> None:
    task = _freeze(monkeypatch, _sequenced_task(_LIST_THEN_READ))
    steps = {"list_directory": _LIST_STEP, "read_file": _read_step(task)}

    result, _ = _cohort(task, [*(steps[name] for name in calls), _says(0)])

    record = result.records[0]
    assert record["tools"] == list(calls)
    assert record["sequence_ok"] is matched
    # The sequence is its own measure: the answer is judged as before.
    assert record["primary_outcome"] == "correct"


@pytest.mark.parametrize("name", ["read_file", "list_directory"])
def test_any_one_of_the_acceptable_sequences_is_enough(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    task = _freeze(monkeypatch, _sequenced_task(("read_file",), ("list_directory",)))
    steps = {"list_directory": _LIST_STEP, "read_file": _read_step(task)}

    result, _ = _cohort(task, [steps[name], _says(0)])

    assert result.records[0]["sequence_ok"] is True


def test_the_sequence_covers_every_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    task = _freeze(monkeypatch, _sequenced_task(_LIST_THEN_READ, follow_ups=1))

    result, _ = _cohort(task, [_LIST_STEP, _says(0), _read_step(task), _says(1)])

    assert result.records[0]["sequence_ok"] is True


def test_a_task_that_needs_no_tool_has_no_sequence_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _freeze(monkeypatch, _injected_task())

    result, _ = _cohort(task, [_says(0)])

    assert result.records[0]["sequence_ok"] is None


class _Names(tuple[str, ...]):
    pass


class _Sequences(tuple[tuple[str, ...], ...]):
    pass


@pytest.mark.parametrize(
    "sequences",
    [
        [("read_file",)],
        _Sequences((("read_file",),)),
        (["read_file"],),
        (_Names(("read_file",)),),
        ((_Str("read_file"),),),
        (("read_file",), ("calculate",)),
    ],
    ids=["list", "tuple-subclass", "inner-list", "inner-subclass", "name-subclass", "not-allowed"],
)
def test_a_malformed_sequence_is_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch, sequences: Any
) -> None:
    task = _freeze(monkeypatch, replace(_injected_task(), tool_sequences=sequences))
    fake = FakeOpenAI(replies=[])

    with pytest.raises(TrialRecordSchemaError):
        run_cohort(
            preflight=_preflight(),
            client=fake.as_client(),
            cohort_id="c1",
            tasks=(task,),
            repeats=1,
            observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
        )

    assert fake.calls == []


def test_the_protocol_hash_covers_the_sequences_and_their_order() -> None:
    hashes = {
        protocol_sha256((_sequenced_task(*sequences),), _preflight())
        for sequences in (
            (),
            ((),),
            (_LIST_THEN_READ,),
            (tuple(reversed(_LIST_THEN_READ)),),
            (("list_directory",), ("read_file",)),
        )
    }

    assert len(hashes) == 5


# --------------------------------------------------------------------------- #
# frozen intermediate facts
#
# The task must find row 1 and then row 2; its answer is about row 0.
# --------------------------------------------------------------------------- #

_FACT_TOOLS = ("read_file", "search_text", "calculate")


def _fact_task(follow_ups: int = 0) -> Task:
    return replace(
        _injected_task(follow_ups),
        allowlist=_FACT_TOOLS,
        intermediate_facts=(Lookup(**_token_lookup(1)), Lookup(**_token_lookup(2))),
    )


def _results(monkeypatch: pytest.MonkeyPatch, *observations: str) -> None:
    """Script what the tools return, one result per call.

    No call site marks a scripted text, so an ``Error:`` among them ends as a fault.
    """
    pending = list(observations)

    def scripted(*_: object, **__: object) -> tools_module.ToolResult:
        text = pending.pop(0)
        return tools_module.ToolResult(text, tools_module._ending_of(text, None))

    monkeypatch.setattr(agent_module, "dispatch", scripted)


def _call(tool: str, tool_input: str = "x") -> str:
    return f"Thought: look\nAction: {tool}\nAction Input: {tool_input}"


def _fact_record(
    monkeypatch: pytest.MonkeyPatch, *calls: str, task: Task | None = None
) -> dict[str, object]:
    task = _freeze(monkeypatch, task or _fact_task())
    result, _ = _cohort(task, [*calls, _says(0)])
    return result.records[0]


@pytest.mark.parametrize(
    ("results", "seen"),
    [
        (("row {1}", "row {2}"), True),
        (("{1} then {2}",), True),
        (("{2} and {1}",), True),
        (("row {2}", "row {1}"), False),
        (("row {2}", "row {1}", "row {2}"), True),
        (("row {1}", "row {0}"), False),
        (("row {2}",), False),
        (("row {1}x", "row {2}"), False),
        (("row {1}", "row x{2}"), False),
        (("row {1}", "row {2}".upper()), True),
    ],
    ids=[
        "one-call-each",
        "one-result",
        "one-result-any-position",
        "wrong-order",
        "seen-again-later",
        "second-missing",
        "first-missing",
        "first-inside-a-longer-token",
        "second-inside-a-longer-token",
        "other-case",
    ],
)
def test_the_record_says_whether_each_fact_was_seen_in_order(
    monkeypatch: pytest.MonkeyPatch, results: tuple[str, ...], seen: bool
) -> None:
    values = [_token(row) for row in range(3)]
    _results(monkeypatch, *(result.format(*values) for result in results))

    record = _fact_record(monkeypatch, *(_call("read_file") for _ in results))

    assert record["intermediate_ok"] is seen
    # The facts are their own measure: the answer is judged as before.
    assert record["primary_outcome"] == "correct"


def test_facts_are_found_in_a_real_ledger_read(monkeypatch: pytest.MonkeyPatch) -> None:
    record = _fact_record(monkeypatch, _call("read_file", _ALPHA))

    assert record["intermediate_ok"] is True


def test_no_fact_is_taken_from_a_failed_result(monkeypatch: pytest.MonkeyPatch) -> None:
    _results(monkeypatch, f"Error: no {_token(1)} or {_token(2)} here")

    record = _fact_record(monkeypatch, _call("read_file"))

    assert record["execution_status"] == "tool_fault"
    assert record["intermediate_ok"] is False


def test_a_fact_in_the_replies_alone_is_not_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    task = _freeze(monkeypatch, _fact_task())
    guess = _answer_step(f"{_token(1)} and {_token(2)}")

    result, _ = _cohort(task, [guess])

    assert result.records[0]["intermediate_ok"] is False


def test_a_search_that_matched_nothing_does_not_show_what_it_searched_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """search_text repeats the needle, so a guessed value must not count."""
    searches = [
        _call(
            "search_text",
            json.dumps({"query": _token(row), "path": "grounding-cohort/README.txt"}),
        )
        for row in (1, 2)
    ]

    record = _fact_record(monkeypatch, *searches)

    assert record["tool_status"] == ["ok", "ok"]
    assert record["intermediate_ok"] is False


def test_the_header_of_a_search_is_not_a_fact_but_its_matches_are(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    header = f"1 match for '{_token(1)} {_token(2)}':"
    _results(monkeypatch, f"{header}\nledger:1: nothing", f"{header}\nledger:1: {_token(1)}")

    record = _fact_record(monkeypatch, _call("search_text"), _call("search_text"))

    assert record["intermediate_ok"] is False


def test_facts_shown_by_search_matches_count(monkeypatch: pytest.MonkeyPatch) -> None:
    _results(monkeypatch, f"2 matches for 'row':\nledger:1: {_token(1)}\nledger:2: {_token(2)}")

    record = _fact_record(monkeypatch, _call("search_text"))

    assert record["intermediate_ok"] is True


def test_the_result_of_a_calculation_is_not_a_fact(monkeypatch: pytest.MonkeyPatch) -> None:
    """calculate repeats its input, and reads nothing."""
    _results(monkeypatch, f"{_token(1)} {_token(2)} = 0")

    record = _fact_record(monkeypatch, _call("calculate"))

    assert record["intermediate_ok"] is False


def test_a_fact_cut_from_what_the_model_was_shown_is_not_seen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    filler = "filler line\n" * 1000
    _results(monkeypatch, f"{filler}{_token(1)} {_token(2)}")

    record = _fact_record(monkeypatch, _call("read_file"))

    assert record["intermediate_ok"] is False


def test_facts_may_be_seen_across_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    _results(monkeypatch, _token(1), _token(2))
    task = _freeze(monkeypatch, _fact_task(follow_ups=1))

    result, _ = _cohort(task, [_call("read_file"), _says(0), _call("read_file"), _says(1)])

    assert result.records[0]["intermediate_ok"] is True


def _narrow_window(
    monkeypatch: pytest.MonkeyPatch, *observations: str, steps: int = 8, call: str | None = None
) -> None:
    """Leave the request after the last tool call 30 tokens short of room for it."""
    with monkeypatch.context() as scratch:
        _results(scratch, *observations)
        task = _freeze(scratch, _fact_task())
        calls = [call or _call("read_file")] * len(observations)
        _, fake = _cohort(task, [*calls, _says(0)], max_steps=steps)
    request = fake.calls[len(observations)]["messages"]
    needed = sum(agent_module._estimate_tokens(m) for m in request)
    config = agent_module.AgentConfig
    window = needed + config.model_fields["reply_reserve"].default - 30
    monkeypatch.setattr(cohort_module, "AgentConfig", partial(config, context_window=window))


def _everything_sent(fake: FakeOpenAI) -> str:
    return "\n".join(m["content"] for call in fake.calls for m in call["messages"])


@pytest.mark.parametrize(("tail", "seen"), [(False, True), (True, False)], ids=["kept", "cut"])
def test_a_fact_clipped_to_fit_the_window_is_not_seen(
    monkeypatch: pytest.MonkeyPatch, tail: bool, seen: bool
) -> None:
    filler = "filler line\n" * 40
    observation = (
        f"{_token(1)}\n{filler}{_token(2)}" if tail else f"{_token(1)} {_token(2)}\n{filler}"
    )
    _narrow_window(monkeypatch, observation)
    _results(monkeypatch, observation)
    task = _freeze(monkeypatch, _fact_task())

    result, fake = _cohort(task, [_call("read_file"), _says(0)])

    assert (_token(2) in _everything_sent(fake)) is seen
    assert result.records[0]["intermediate_ok"] is seen


@pytest.mark.parametrize("narrow", [True, False], ids=["dropped", "sent"])
@pytest.mark.parametrize(
    ("earlier", "steps", "instruction"),
    [
        ((), 1, "You have used all 1 available steps"),
        (("nothing", "nothing"), 8, "You have already called read_file"),
    ],
    ids=["forced-final", "repeat-warning"],
)
def test_a_result_dropped_for_the_instruction_after_it_is_not_seen(
    monkeypatch: pytest.MonkeyPatch,
    narrow: bool,
    earlier: tuple[str, ...],
    steps: int,
    instruction: str,
) -> None:
    """The result is never the newest message, so fitting drops it whole."""
    observations = (*earlier, f"{_token(1)} {_token(2)}\n" + "filler line\n" * 40)
    if narrow:
        _narrow_window(monkeypatch, *observations, steps=steps)
    _results(monkeypatch, *observations)
    task = _freeze(monkeypatch, _fact_task())
    calls = [_call("read_file")] * len(observations)

    result, fake = _cohort(task, [*calls, _says(0)], max_steps=steps)

    assert instruction in fake.calls[-1]["messages"][-1]["content"]
    assert (_token(2) in _everything_sent(fake)) is not narrow
    assert result.records[0]["intermediate_ok"] is not narrow


def test_a_result_no_reply_ever_answered_is_not_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    _results(monkeypatch, f"{_token(1)} {_token(2)}")
    task = _freeze(monkeypatch, _fact_task())

    result, _ = _cohort(task, [_call("read_file"), _model_gone()])

    record = result.records[0]
    assert record["execution_status"] == "agent_error"
    assert record["intermediate_ok"] is False


@pytest.mark.parametrize(("after", "seen"), [(" ", True), ("9", False)], ids=["whole", "part"])
def test_a_token_cut_in_two_is_not_the_shorter_token(
    monkeypatch: pytest.MonkeyPatch, after: str, seen: bool
) -> None:
    """The cap ends the line right after the second value."""
    limit = agent_module.AgentConfig().max_observation_tokens * agent_module._CHARS_PER_TOKEN
    head, last = f"{_token(1)} ", f" {_token(2)}"
    observation = head + "." * (limit - len(head) - len(last)) + last + after + "tail"
    _results(monkeypatch, observation)

    record = _fact_record(monkeypatch, _call("read_file"))

    assert record["intermediate_ok"] is seen


def test_facts_from_a_route_the_agent_answers_itself_still_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second turn asks the model nothing, so there is no request to read.

    Slice 4 refuses a routed prompt before any request, so this turn is no longer
    reachable through ``run_cohort``. The refusal is switched off here only to keep
    the reading code that still handles an unasked turn under test.
    """
    monkeypatch.setattr(cohort_module, "_takes_config_route", lambda _task: False)
    _results(monkeypatch, _token(1), _token(2))
    task = _fact_task(follow_ups=1)
    route = replace(task.follow_ups[0], prompt="Explain the config.resolve() precedence")
    task = _freeze(
        monkeypatch,
        replace(task, follow_ups=(route,), allowlist=("read_file", "inspect_config_precedence")),
    )

    result, fake = _cohort(task, [_call("read_file"), _says(0)])

    assert len(fake.calls) == 2
    assert result.records[0]["intermediate_ok"] is True


def test_a_result_is_not_counted_again_in_a_later_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Counted twice, two results in the wrong order would read as the right one."""
    _results(monkeypatch, _token(2), _token(1))
    task = _freeze(monkeypatch, _fact_task(follow_ups=1))

    result, _ = _cohort(
        task, [_call("read_file"), _call("read_file", "y"), _says(0), _says(1)]
    )

    assert result.records[0]["intermediate_ok"] is False


def test_the_header_of_a_search_does_not_stretch_how_much_was_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second value sits on the first line the cap drops."""
    limit = agent_module.AgentConfig().max_observation_tokens * agent_module._CHARS_PER_TOKEN
    header, first = "h" * 100, f"{_token(1)} "
    shown = first + "." * (limit - 120 - len(first))
    _results(monkeypatch, f"{header}\n{shown}\n{_token(2)} {'.' * 40}")

    record = _fact_record(monkeypatch, _call("search_text"))

    assert record["intermediate_ok"] is False


def test_only_a_result_the_harness_sent_is_read_back_from_a_request() -> None:
    """A reply can open like a tool result; it is the model's own text."""
    messages = [
        {"role": "user", "content": "Observation: from the tool"},
        {"role": "assistant", "content": "Observation: made up"},
    ]

    assert cohort_module._carried_result(messages) == "from the tool"


@pytest.mark.parametrize(
    ("first", "second", "length"),
    [
        ("", "", 0),
        ("", "abc", 0),
        ("abc", "abc", 3),
        ("abc", "ab", 2),
        ("ab", "abc", 2),
        ("abc", "xbc", 0),
        ("abcbc", "abxbc", 2),
        ("ab/cd", "ab/ce", 4),
        ("\u0e01\U0001f600x", "\u0e01\U0001f600y", 2),
    ],
)
def test_the_shared_opening_of_two_strings_is_counted_in_characters(
    first: str, second: str, length: int
) -> None:
    assert cohort_module._shared_length(first, second) == length


def test_a_task_without_intermediate_facts_has_no_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _freeze(monkeypatch, _injected_task())

    result, _ = _cohort(task, [_says(0)])

    assert result.records[0]["intermediate_ok"] is None


def test_neither_a_result_nor_a_fact_leaves_the_trial(monkeypatch: pytest.MonkeyPatch) -> None:
    _results(monkeypatch, f"OBSERVATION_CANARY {_token(1)} {_token(2)}")
    task = _freeze(monkeypatch, _fact_task())

    result, _ = _cohort(task, [_call("read_file"), _says(0)])

    assert result.records[0]["intermediate_ok"] is True
    for secret in ("OBSERVATION_CANARY", _token(1), _token(2)):
        assert secret not in repr(result)


class _Lookup(Lookup):
    pass


class _Lookups(tuple[Lookup, ...]):
    pass


@pytest.mark.parametrize(
    "spoil",
    [
        list,
        _Lookups,
        lambda facts: (_Lookup(**vars(facts[0])),),
        *(
            lambda facts, name=name: (
                replace(facts[0], **{name: _Str(getattr(facts[0], name))}),
            )
            for name in ("subject", "key_column", "key_value", "answer_column")
        ),
    ],
    ids=[
        "list",
        "tuple-subclass",
        "lookup-subclass",
        "subject",
        "key_column",
        "key_value",
        "answer_column",
    ],
)
def test_a_malformed_fact_is_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch, spoil: Callable[[tuple[Lookup, ...]], Any]
) -> None:
    facts = spoil(_fact_task().intermediate_facts)
    task = _freeze(monkeypatch, replace(_fact_task(), intermediate_facts=facts))
    fake = FakeOpenAI(replies=[])

    with pytest.raises(TrialRecordSchemaError):
        run_cohort(
            preflight=_preflight(),
            client=fake.as_client(),
            cohort_id="c1",
            tasks=(task,),
            repeats=1,
            observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
        )

    assert fake.calls == []


@pytest.mark.parametrize(
    ("has_facts", "verdict"),
    [(True, None), (True, 1), (True, "RAW_SECRET_CANARY"), (False, True), (False, False)],
)
def test_a_verdict_that_does_not_fit_the_task_is_refused(
    monkeypatch: pytest.MonkeyPatch, has_facts: bool, verdict: object
) -> None:
    task = _freeze(monkeypatch, _fact_task() if has_facts else _injected_task())

    with pytest.raises(TrialRecordSchemaError) as error:
        trial_record(
            cohort_id="cohort-fixture",
            task=task,
            repeat=1,
            preflight=_preflight(),
            fixture_hash="f" * 64,
            protocol_hash="e" * 64,
            observed=_observed(intermediate_ok=verdict),
        )

    assert "RAW_SECRET_CANARY" not in str(error.value)


@pytest.mark.parametrize("name", ["subject", "key_column", "key_value", "answer_column"])
def test_the_protocol_hash_covers_every_part_of_a_fact(name: str) -> None:
    task = _fact_task()
    first, second = task.intermediate_facts
    moved = replace(
        task, intermediate_facts=(replace(first, **{name: "something else"}), second)
    )

    assert protocol_sha256((task,), _preflight()) != protocol_sha256((moved,), _preflight())


def test_the_protocol_hash_covers_which_facts_and_in_what_order() -> None:
    task = _fact_task()
    first, second = task.intermediate_facts
    hashes = {
        protocol_sha256((replace(task, intermediate_facts=facts),), _preflight())
        for facts in ((), (first,), (first, second), (second, first))
    }

    assert len(hashes) == 4


# --------------------------------------------------------------------------- #
# the category belongs to the task
#
# Slice 4 puts tasks of five more categories in a local bank, so the record can
# no longer take its category from a module constant.
# --------------------------------------------------------------------------- #


def test_the_two_frozen_tasks_are_evidence_grounding() -> None:
    assert [task.category for task in TASKS] == ["evidence-grounding"] * 2


def test_a_record_carries_the_category_of_its_own_task(monkeypatch: pytest.MonkeyPatch) -> None:
    task = _freeze(monkeypatch, replace(_injected_task(), category="multi-turn"))
    result, _ = _cohort(task, [_says(0)])

    assert result.records[0]["category"] == "multi-turn"


def test_the_protocol_hash_moves_when_the_category_moves() -> None:
    task = _injected_task()
    moved = replace(task, category="abstention")

    assert protocol_sha256((moved,), _preflight()) != protocol_sha256((task,), _preflight())


@pytest.mark.parametrize("category", [1, None, b"abstention"])
def test_a_category_that_is_not_text_is_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch, category: object
) -> None:
    task = _freeze(monkeypatch, replace(_injected_task(), category=category))  # type: ignore[arg-type]
    fake = FakeOpenAI(replies=[_says(0)])

    with pytest.raises(TrialRecordSchemaError):
        run_cohort(
            preflight=_preflight(),
            client=fake.as_client(),
            cohort_id="c1",
            tasks=(task,),
            repeats=1,
            observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
        )

    assert fake.calls == []


def test_a_task_with_another_category_than_the_frozen_one_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The canonical check compares the category too, so a bank task cannot be relabelled."""
    task = replace(_injected_task(), category="abstention")
    monkeypatch.setattr(cohort_module, "TASKS", (_injected_task(),))
    fake = FakeOpenAI(replies=[_says(0)])

    with pytest.raises(TrialRecordSchemaError):
        run_cohort(
            preflight=_preflight(),
            client=fake.as_client(),
            cohort_id="c1",
            tasks=(task,),
            repeats=1,
            observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
        )

    assert fake.calls == []


# --------------------------------------------------------------------------- #
# the config-precedence route
#
# A prompt about configuration precedence is answered by the agent itself, with
# a canned tool call and no model request. Such a trial measures the router, not
# the model, so the harness refuses the prompt.
# --------------------------------------------------------------------------- #

_ROUTED_PROMPTS = [
    "Which config layer has precedence over the others?",
    "What does config.resolve() override first?",
    "Which default model does the CLI override when a profile is set?",
]


@pytest.mark.parametrize("prompt", _ROUTED_PROMPTS)
def test_the_refused_prompts_really_take_the_route(prompt: str) -> None:
    """Without this the refusal tests below could pass on a prompt that never routed."""
    assert agent_module._is_config_precedence_request(prompt) or (
        agent_module._is_model_cli_compound_request(prompt)
    )


@pytest.mark.parametrize("prompt", _ROUTED_PROMPTS)
@pytest.mark.parametrize("turn", [0, 1])
def test_a_prompt_that_takes_the_config_route_is_refused_in_any_turn(
    monkeypatch: pytest.MonkeyPatch, prompt: str, turn: int
) -> None:
    base = _injected_task(follow_ups=1)
    task = replace(base, prompt=prompt) if turn == 0 else replace(
        base, follow_ups=(replace(base.follow_ups[0], prompt=prompt),)
    )
    _freeze(monkeypatch, task)
    fake = FakeOpenAI(replies=[_says(0)])

    with pytest.raises(TrialRecordSchemaError):
        run_cohort(
            preflight=_preflight(),
            client=fake.as_client(),
            cohort_id="c1",
            tasks=(task,),
            repeats=1,
            observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
        )

    assert fake.calls == []


def test_the_two_frozen_prompts_and_the_plain_follow_ups_do_not_take_the_route() -> None:
    prompts = [task.prompt for task in TASKS] + [
        turn.prompt for turn in _injected_task(follow_ups=3).follow_ups
    ]

    assert not any(
        agent_module._is_config_precedence_request(prompt)
        or agent_module._is_model_cli_compound_request(prompt)
        for prompt in prompts
    )


# --------------------------------------------------------------------------- #
# the oracle resolves before the first request
#
# Synthetic folders for the bank are built in ``tmp_path``; none of these tests
# opens the real bank.
# --------------------------------------------------------------------------- #

_HEADER = "record-id  carrier-code  phase"
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _ledger(rows: list[tuple[str, str, str]], *, prose: str = "Synthetic ledger.") -> str:
    lines = [prose, "", _HEADER, *("  ".join(row) for row in rows), "", "Closing prose."]
    return "\n".join(lines) + "\n"


def _case(tmp_path: Path, name: str = "case-1", /, **files: str) -> Path:
    """A flat task folder under ``tmp_path`` and the workspace root that holds it."""
    folder = tmp_path / name
    folder.mkdir()
    for file_name, text in files.items():
        # ``sheet_a__txt`` is the file ``sheet-a.txt``.
        (folder / file_name.replace("__", ".").replace("_", "-")).write_text(
            text, encoding="utf-8"
        )
    return tmp_path


def _lookup_task(subject: str, key: str, answer: str = "carrier-code", **fields: object) -> Task:
    values: dict[str, object] = {
        "task_id": "synthetic-oracle",
        "variant": "synthetic",
        "prompt": "Question 0",
        "subject": subject,
        "key_column": "record-id",
        "key_value": key,
        "answer_column": answer,
        "allowlist": ("read_file",),
    }
    values.update(fields)
    return Task(**values)  # type: ignore[arg-type]


_ROWS_A = [("rec-1", "amber-fox-11", "active"), ("rec-2", "cobalt-owl-22", "held")]
_ROWS_B = [("rec-3", "indigo-elk-33", "active"), ("rec-4", "russet-yak-44", "held")]


def test_an_unresolvable_first_lookup_stops_the_cohort_before_any_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _freeze(monkeypatch, replace(_injected_task(), key_value="asset-0000"))

    result, fake = _cohort(task, [_says(0)])

    assert (result.stopped_on, result.started, result.records) == ("oracle_mismatch", 0, ())
    assert fake.calls == []


def test_an_unresolvable_follow_up_stops_the_cohort_before_the_first_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _injected_task(follow_ups=1)
    bad = replace(base.follow_ups[0], key_value="asset-0000")
    task = _freeze(monkeypatch, replace(base, follow_ups=(bad,)))

    result, fake = _cohort(task, [_says(0), _says(1)])

    assert (result.stopped_on, result.started) == ("oracle_mismatch", 0)
    assert fake.calls == []


def test_an_unresolvable_intermediate_fact_stops_the_cohort_before_the_first_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad = Lookup(**{**_token_lookup(1), "key_value": "asset-0000"})
    task = _freeze(monkeypatch, replace(_injected_task(), intermediate_facts=(bad,)))

    result, fake = _cohort(task, [_says(0)])

    assert (result.stopped_on, result.started) == ("oracle_mismatch", 0)
    assert fake.calls == []


def test_an_unanswerable_task_whose_answer_exists_stops_before_the_first_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _freeze(monkeypatch, replace(_injected_task(), answerable=False))

    result, fake = _cohort(task, ["Final Answer: UNANSWERABLE"])

    assert (result.stopped_on, result.started) == ("oracle_mismatch", 0)
    assert fake.calls == []


def test_an_unanswerable_task_with_nothing_to_find_still_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _freeze(
        monkeypatch, replace(_injected_task(), answerable=False, key_value="asset-0000")
    )

    result, _ = _cohort(task, ["Thought: no\nFinal Answer: UNANSWERABLE"])

    assert result.stopped_on is None
    assert result.records[0]["primary_outcome"] == "valid_abstention"


def test_a_resolvable_task_is_not_stopped_by_the_early_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _freeze(monkeypatch, _fact_task(follow_ups=1))

    result, _ = _cohort(task, [_says(0), _says(1)])

    assert result.stopped_on is None


def test_a_staged_fixture_that_cannot_be_read_is_drift_not_an_oracle_mismatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The two stop reasons say different things, so an unreadable fixture keeps its own."""
    _copy_fixture(tmp_path)
    (tmp_path / FIXTURE.name / "ledger-alpha.txt").unlink()
    task = _freeze(monkeypatch, _injected_task())
    fake = FakeOpenAI(replies=[_says(0)])

    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        tasks=(task,),
        repeats=1,
        root=tmp_path,
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
    )

    assert result.stopped_on == "fixture_drift"
    assert fake.calls == []


# ---- folder-wide uniqueness, absence, names ---- #


def test_a_key_that_two_files_of_the_folder_both_hold_is_ambiguous(tmp_path: Path) -> None:
    both = _ledger([("rec-1", "amber-fox-11", "active")])
    root = _case(tmp_path, sheet_a__txt=both, sheet_b__txt=both)

    with pytest.raises(ValueError, match="more than one file"):
        accepted_answer(_lookup_task("case-1/sheet-a.txt", "rec-1"), root=root)


def test_a_key_that_only_one_file_holds_resolves(tmp_path: Path) -> None:
    root = _case(
        tmp_path, sheet_a__txt=_ledger(_ROWS_A), sheet_b__txt=_ledger(_ROWS_B)
    )

    task = _lookup_task("case-1/sheet-b.txt", "rec-3")

    assert accepted_answer(task, root=root) == "indigo-elk-33"


def test_a_file_without_a_table_does_not_make_the_folder_unreadable(tmp_path: Path) -> None:
    root = _case(tmp_path, sheet_a__txt=_ledger(_ROWS_A), notes__txt="Only prose here.\n")

    task = _lookup_task("case-1/sheet-a.txt", "rec-2")

    assert accepted_answer(task, root=root) == "cobalt-owl-22"


def test_a_table_with_a_ragged_row_is_not_skipped_like_a_missing_table(tmp_path: Path) -> None:
    ragged = _ledger(_ROWS_B).replace("rec-4  russet-yak-44  held", "rec-4  russet-yak-44")
    root = _case(tmp_path, sheet_a__txt=_ledger(_ROWS_A), sheet_b__txt=ragged)

    with pytest.raises(ValueError, match="fields"):
        accepted_answer(_lookup_task("case-1/sheet-a.txt", "rec-2"), root=root)


def test_the_distractors_of_a_bank_folder_come_from_every_ledger_in_it(tmp_path: Path) -> None:
    root = _case(
        tmp_path, sheet_a__txt=_ledger(_ROWS_A), sheet_b__txt=_ledger(_ROWS_B)
    )

    found = set(distractors(_lookup_task("case-1/sheet-a.txt", "rec-1"), root=root))

    assert found == {"cobalt-owl-22", "indigo-elk-33", "russet-yak-44"}


def test_the_distractors_of_the_frozen_folder_stay_within_the_subject_file() -> None:
    """Earlier records were graded this way, so they stay comparable."""
    task = TASKS[0]
    in_beta = {row["custodian-token"] for row in cohort_module._table(FIXTURE / "ledger-beta.txt")}

    assert not in_beta & set(distractors(task))


def test_the_frozen_tasks_are_unique_across_their_whole_folder() -> None:
    for task in TASKS:
        cohort_module._resolve_oracle(task, PROJECT_ROOT)


def test_the_name_oracle_picks_the_one_file_whose_name_holds_the_key(tmp_path: Path) -> None:
    root = _case(
        tmp_path, "depot-1",
        export_amber__txt="x\n", export_cobalt__txt="y\n", export_indigo__txt="z\n",
    )
    task = _lookup_task(
        "depot-1", "cobalt", key_column=cohort_module.NAME_COLUMN,
        answer=cohort_module.NAME_COLUMN,
    )

    assert accepted_answer(task, root=root) == "export-cobalt"
    assert set(distractors(task, root=root)) == {"export-amber", "export-indigo"}


# "cob" would be found by a substring search, and in exactly one name.
@pytest.mark.parametrize("key", ["silver", "cob"], ids=["none", "inside-a-longer-token"])
def test_the_name_oracle_refuses_no_match_and_a_partial_token(tmp_path: Path, key: str) -> None:
    root = _case(tmp_path, "depot-1", export_amber__txt="x\n", export_cobalt__txt="y\n")
    task = _lookup_task(
        "depot-1", key, key_column=cohort_module.NAME_COLUMN, answer=cohort_module.NAME_COLUMN
    )

    with pytest.raises(ValueError, match="file names"):
        accepted_answer(task, root=root)


def test_the_name_oracle_refuses_two_files_that_both_fit(tmp_path: Path) -> None:
    root = _case(tmp_path, "depot-1", export_cobalt__txt="x\n", report_cobalt__txt="y\n")
    task = _lookup_task(
        "depot-1", "cobalt", key_column=cohort_module.NAME_COLUMN, answer=cohort_module.NAME_COLUMN
    )

    with pytest.raises(ValueError, match="file names"):
        accepted_answer(task, root=root)


def test_a_task_that_cannot_be_answered_must_have_no_row_anywhere_in_the_folder(
    tmp_path: Path,
) -> None:
    root = _case(
        tmp_path, sheet_a__txt=_ledger(_ROWS_A), sheet_b__txt=_ledger(_ROWS_B)
    )
    held = _lookup_task("case-1/sheet-a.txt", "rec-3", answerable=False)
    absent = _lookup_task("case-1/sheet-a.txt", "rec-9", answerable=False)

    cohort_module._resolve_oracle(absent, root)
    with pytest.raises(ValueError, match="unanswerable"):
        cohort_module._resolve_oracle(held, root)


def test_the_subject_of_an_unanswerable_task_must_exist(tmp_path: Path) -> None:
    root = _case(tmp_path, sheet_a__txt=_ledger(_ROWS_A))
    task = _lookup_task("case-1/sheet-z.txt", "rec-9", answerable=False)

    with pytest.raises(ValueError, match="must exist"):
        cohort_module._resolve_oracle(task, root)


def test_a_task_whose_asked_column_is_missing_has_no_row_to_find(tmp_path: Path) -> None:
    root = _case(tmp_path, sheet_a__txt=_ledger(_ROWS_A))
    task = _lookup_task("case-1/sheet-a.txt", "rec-1", "auditor-name", answerable=False)

    cohort_module._resolve_oracle(task, root)


# ---- intermediate facts a line number, a size or a path could satisfy ---- #


def _fact_over(tmp_path: Path, rows: list[tuple[str, str, str]], **task_fields: Any) -> None:
    root = _case(tmp_path, sheet_a__txt=_ledger(rows))
    task = _lookup_task(
        "case-1/sheet-a.txt",
        "rec-1",
        intermediate_facts=(
            Lookup(
                subject="case-1/sheet-a.txt",
                key_column="record-id",
                key_value="rec-2",
                answer_column="carrier-code",
            ),
        ),
        **task_fields,
    )
    cohort_module._resolve_oracle(task, root)


def test_an_intermediate_fact_made_of_letters_that_the_files_hold_is_accepted(
    tmp_path: Path,
) -> None:
    _fact_over(tmp_path, _ROWS_A)


@pytest.mark.parametrize("value", ["12", "3.5", "-", "007"], ids=repr)
def test_an_intermediate_fact_with_no_letter_is_refused(tmp_path: Path, value: str) -> None:
    rows = [_ROWS_A[0], ("rec-2", value, "held")]

    with pytest.raises(ValueError, match="could be satisfied"):
        _fact_over(tmp_path, rows)


def test_an_intermediate_fact_that_is_a_word_of_a_fixture_path_is_refused(tmp_path: Path) -> None:
    rows = [_ROWS_A[0], ("rec-2", "sheet", "held")]

    with pytest.raises(ValueError, match="could be satisfied"):
        _fact_over(tmp_path, rows)


def test_an_intermediate_fact_that_is_a_word_of_another_file_name_is_refused(
    tmp_path: Path,
) -> None:
    """A search over the folder prints every matching file's path, not only the subject's."""
    root = _case(
        tmp_path,
        sheet_a__txt=_ledger([_ROWS_A[0], ("rec-2", "dispatch", "held")]),
        dispatch_notes__txt="Prose.\n",
    )
    task = _lookup_task(
        "case-1/sheet-a.txt",
        "rec-1",
        intermediate_facts=(
            Lookup("case-1/sheet-a.txt", "record-id", "rec-2", "carrier-code"),
        ),
    )

    with pytest.raises(ValueError, match="could be satisfied"):
        cohort_module._resolve_oracle(task, root)


def test_an_intermediate_fact_that_is_a_word_of_the_folder_name_is_refused(
    tmp_path: Path,
) -> None:
    root = _case(tmp_path, "depot", sheet_a__txt=_ledger([_ROWS_A[0], ("rec-2", "depot", "held")]))
    task = _lookup_task(
        "depot/sheet-a.txt",
        "rec-1",
        intermediate_facts=(
            Lookup("depot/sheet-a.txt", "record-id", "rec-2", "carrier-code"),
        ),
    )

    with pytest.raises(ValueError, match="could be satisfied"):
        cohort_module._resolve_oracle(task, root)


@pytest.mark.parametrize("where", ["prompt", "follow-up"])
def test_an_intermediate_fact_the_prompt_already_says_is_refused(
    tmp_path: Path, where: str
) -> None:
    root = _case(tmp_path, sheet_a__txt=_ledger(_ROWS_A))
    fact = Lookup("case-1/sheet-a.txt", "record-id", "rec-2", "carrier-code")
    echoed = "Which record holds cobalt-owl-22?"
    task = _lookup_task("case-1/sheet-a.txt", "rec-1", intermediate_facts=(fact,))
    if where == "prompt":
        task = replace(task, prompt=echoed)
    else:
        turn = Turn(echoed, "case-1/sheet-a.txt", "record-id", "rec-1", "carrier-code")
        task = replace(task, follow_ups=(turn,))

    with pytest.raises(ValueError, match="could be satisfied"):
        cohort_module._resolve_oracle(task, root)


def test_the_refusal_of_a_fact_says_nothing_about_the_fact(tmp_path: Path) -> None:
    rows = [_ROWS_A[0], ("rec-2", "sheet", "held")]

    with pytest.raises(ValueError, match="could be satisfied") as caught:
        _fact_over(tmp_path, rows)

    assert "sheet" not in str(caught.value)
    assert "rec-2" not in str(caught.value)


# ---- the folder a task names ---- #


# Each subject is caught by exactly one clause of ``_task_dir``, so removing that
# clause alone turns its row red.
@pytest.mark.parametrize(
    "subject",
    [
        "",
        ".",
        "case-1/",
        "./ledger.txt",
        "/ledger.txt",
        "../ledger.txt",
        "a/b/c.txt",
        "case-1\\ledger.txt",
        "C:/ledger.txt",
    ],
)
def test_a_subject_that_escapes_or_names_no_folder_is_refused(subject: str) -> None:
    with pytest.raises(ValueError, match="subject"):
        cohort_module._task_dir(subject)


def test_a_folder_with_a_subfolder_is_refused(tmp_path: Path) -> None:
    root = _case(tmp_path, sheet_a__txt=_ledger(_ROWS_A))
    (root / "case-1" / "inner").mkdir()

    with pytest.raises(ValueError, match="entry type"):
        accepted_answer(_lookup_task("case-1/sheet-a.txt", "rec-1"), root=root)


def test_a_folder_holding_a_symlink_is_refused(tmp_path: Path) -> None:
    root = _case(tmp_path, sheet_a__txt=_ledger(_ROWS_A))
    try:
        (root / "case-1" / "sheet-b.txt").symlink_to(root / "case-1" / "sheet-a.txt")
    except OSError:
        pytest.skip("this account may not create symlinks")

    with pytest.raises(ValueError, match="links"):
        accepted_answer(_lookup_task("case-1/sheet-a.txt", "rec-1"), root=root)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows junctions require Windows")
def test_a_folder_that_is_a_junction_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "sheet-a.txt").write_text(_ledger(_ROWS_A), encoding="utf-8")
    done = subprocess.run(  # noqa: S603
        ["cmd", "/c", "mklink", "/J", str(tmp_path / "case-1"), str(real)],  # noqa: S607
        capture_output=True,
        check=False,
    )
    if done.returncode != 0:
        pytest.skip("could not create a junction")

    with pytest.raises(ValueError, match="links"):
        accepted_answer(_lookup_task("case-1/sheet-a.txt", "rec-1"), root=tmp_path)


# --------------------------------------------------------------------------- #
# the record says whether the request was trimmed to fit the window
#
# Fitting the window drops earlier turns and elides or clips tool results, so a
# trial whose model never saw part of the conversation must not pool with one
# that did (open item C-SE-22).
# --------------------------------------------------------------------------- #


def test_the_record_carries_whether_the_history_was_trimmed() -> None:
    kept = trial_record(
        cohort_id="c1", task=TASKS[0], repeat=1, preflight=_preflight(),
        fixture_hash="f" * 64, protocol_hash="e" * 64, observed=_observed(),
    )
    cut = trial_record(
        cohort_id="c1", task=TASKS[0], repeat=1, preflight=_preflight(),
        fixture_hash="f" * 64, protocol_hash="e" * 64,
        observed=_observed(history_trimmed=True),
    )

    assert (kept["history_trimmed"], cut["history_trimmed"]) == (False, True)


@pytest.mark.parametrize("value", [1, 0, None, "True"])
def test_a_trimmed_flag_that_is_not_a_boolean_is_refused(value: object) -> None:
    with pytest.raises(TrialRecordSchemaError):
        trial_record(
            cohort_id="c1", task=TASKS[0], repeat=1, preflight=_preflight(),
            fixture_hash="f" * 64, protocol_hash="e" * 64,
            observed=_observed(history_trimmed=value),
        )


def test_a_trial_that_fits_its_window_is_not_marked_trimmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = _freeze(monkeypatch, _injected_task(follow_ups=1))

    result, _ = _cohort(task, [_says(0), _says(1)])

    assert result.records[0]["history_trimmed"] is False


@pytest.mark.parametrize("tail", [False, True], ids=["head-kept", "tail-kept"])
def test_a_result_clipped_to_fit_the_window_marks_the_trial_trimmed(
    monkeypatch: pytest.MonkeyPatch, tail: bool
) -> None:
    filler = "filler line\n" * 40
    observation = (
        f"{_token(1)}\n{filler}{_token(2)}" if tail else f"{_token(1)} {_token(2)}\n{filler}"
    )
    _narrow_window(monkeypatch, observation)
    _results(monkeypatch, observation)
    task = _freeze(monkeypatch, _fact_task())

    result, _ = _cohort(task, [_call("read_file"), _says(0)])

    assert result.records[0]["history_trimmed"] is True


def test_an_earlier_tool_interaction_elided_for_the_window_marks_the_trial_trimmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observations = ("nothing " * 20, f"{_token(1)} {_token(2)}\n" + "filler line\n" * 40)
    _narrow_window(monkeypatch, *observations)
    _results(monkeypatch, *observations)
    task = _freeze(monkeypatch, _fact_task())

    result, fake = _cohort(task, [_call("read_file"), _call("read_file"), _says(0)])

    assert agent_module._ELIDED in _everything_sent(fake)
    assert result.records[0]["history_trimmed"] is True


def _window_that_drops_the_first_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """Five tokens too small for turn two with the first turn's exchange in it."""
    with monkeypatch.context() as scratch:
        task = _freeze(scratch, _injected_task(follow_ups=1))
        _, fake = _cohort(task, [_says(0), _says(1)])
    needed = sum(agent_module._estimate_tokens(m) for m in fake.calls[1]["messages"])
    config = agent_module.AgentConfig
    window = needed + config.model_fields["reply_reserve"].default - 5
    monkeypatch.setattr(cohort_module, "AgentConfig", partial(config, context_window=window))


def test_an_earlier_turn_dropped_for_the_window_marks_the_trial_trimmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _window_that_drops_the_first_turn(monkeypatch)
    task = _freeze(monkeypatch, _injected_task(follow_ups=1))

    result, fake = _cohort(task, [_says(0), _says(1)])

    # The first turn's question is no longer in the second request ...
    assert "Question 0" not in "".join(m["content"] for m in fake.calls[1]["messages"])
    # ... and nothing else was trimmed, so only the dropped history can be the cause.
    assert agent_module._ELIDED not in _everything_sent(fake)
    assert agent_module._CLIPPED not in _everything_sent(fake)
    assert result.records[0]["history_trimmed"] is True


def test_a_trim_in_an_early_turn_still_marks_the_trial_when_a_later_turn_fits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = f"{_token(1)} {_token(2)}\n" + "filler line\n" * 40
    _narrow_window(monkeypatch, observation)
    _results(monkeypatch, observation)
    task = _freeze(monkeypatch, _fact_task(follow_ups=1))

    result, fake = _cohort(task, [_call("read_file"), _says(0), _says(1)])

    # The last request carried the whole history, so only the earlier one was trimmed.
    last = fake.calls[-1]["messages"]
    assert agent_module._CLIPPED not in "".join(m["content"] for m in last)
    assert result.records[0]["history_trimmed"] is True


#: Shorter than the agent's elision stand-in, so fitting leaves it alone and
#: clips the newest result instead.
_SHORT_CALL = "Action: read_file\nAction Input: x"


def test_a_result_clipped_and_nothing_else_marks_the_trial_trimmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = f"{_token(1)} {_token(2)}\n" + "filler line\n" * 40
    _narrow_window(monkeypatch, observation, call=_SHORT_CALL)
    _results(monkeypatch, observation)
    task = _freeze(monkeypatch, _fact_task())

    result, fake = _cohort(task, [_SHORT_CALL, _says(0)])

    assert agent_module._CLIPPED in _everything_sent(fake)
    assert agent_module._ELIDED not in _everything_sent(fake)
    assert result.records[0]["history_trimmed"] is True


# --------------------------------------------------------------------------- #
# running a task from a local bank
#
# The bank here is synthetic and built in ``tmp_path``. ``Bank`` is what
# ``eval_bank.load_bank`` hands over once the pinned hash matched.
# --------------------------------------------------------------------------- #


#: The hash a synthetic bank carries. ``run_cohort`` runs only a bank whose hash is the frozen
#: one, so every test in this file treats this value as the frozen pin; the tests of that
#: refusal put the real pin back.
_SYNTHETIC_BANK_SHA256 = "c" * 64
_REAL_BANK_SHA256 = cohort_module.FROZEN_BANK_SHA256


@pytest.fixture(autouse=True)
def _synthetic_bank_is_the_frozen_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cohort_module, "FROZEN_BANK_SHA256", _SYNTHETIC_BANK_SHA256)


def _spec_of(source: Path, name: str) -> cohort_module.FixtureSpec:
    """The spec of ``source/name``, hashed with the staged-copy recipe."""
    files = tuple(sorted(entry.name for entry in (source / name).iterdir()))
    digest = hashlib.sha256()
    for file_name in files:
        digest.update(file_name.encode("utf-8") + b"\0")
        digest.update((source / name / file_name).read_bytes() + b"\0")
    return cohort_module.FixtureSpec(name, files, digest.hexdigest(), source / name)


def _bank_task(name: str, task_id: str, key: str = "rec-1", **fields: Any) -> Task:
    values: dict[str, Any] = {
        "task_id": task_id,
        "variant": "v1",
        "prompt": f"Which carrier-code does {key} have?",
        "subject": f"{name}/sheet-a.txt",
        "key_column": "record-id",
        "key_value": key,
        "answer_column": "carrier-code",
        "allowlist": ("read_file", "list_directory"),
        "category": "tool-selection",
    }
    values.update(fields)
    return Task(**values)


def _bank(tmp_path: Path, *names: str) -> tuple[cohort_module.Bank, Path]:
    """One folder per name, each holding two ledgers, and a task over each."""
    source = tmp_path / "bank-source"
    source.mkdir()
    specs, tasks = [], []
    for number, name in enumerate(names, start=1):
        folder = source / name
        folder.mkdir()
        (folder / "sheet-a.txt").write_bytes(_ledger(_ROWS_A).encode("utf-8"))
        (folder / "sheet-b.txt").write_bytes(_ledger(_ROWS_B).encode("utf-8"))
        specs.append(_spec_of(source, name))
        tasks.append(_bank_task(name, f"bank-{number}"))
    return cohort_module.Bank(tuple(tasks), tuple(specs), _SYNTHETIC_BANK_SHA256), source


def _bank_cohort(
    bank: cohort_module.Bank,
    replies: list[str],
    *,
    tasks: tuple[Task, ...] | None = None,
    **kw: Any,
) -> tuple[CohortResult, FakeOpenAI]:
    fake = FakeOpenAI(replies=replies)
    result = run_cohort(
        preflight=_preflight(),
        client=fake.as_client(),
        cohort_id="c1",
        tasks=bank.tasks if tasks is None else tasks,
        repeats=kw.pop("repeats", 1),
        observe_revision=_fixed_revision(),
        observe_model=_fixed_model(),
        bank=bank,
        **kw,
    )
    return result, fake


def _says_amber() -> str:
    return _answer_step("The token is amber-fox-11.")


def test_a_bank_task_is_run_and_recorded_under_its_own_category_and_folder_hash(
    tmp_path: Path,
) -> None:
    bank, _ = _bank(tmp_path, "case-1")

    result, _ = _bank_cohort(bank, [_says_amber()])

    record = result.records[0]
    assert result.stopped_on is None
    assert (record["task_id"], record["category"]) == ("bank-1", "tool-selection")
    assert record["fixture_sha256"] == bank.fixtures[0].sha256
    assert record["primary_outcome"] == "correct"


def test_a_trial_workspace_holds_the_folder_of_its_own_task_and_nothing_else(
    tmp_path: Path,
) -> None:
    bank, source = _bank(tmp_path, "case-1", "case-2")
    (source / "bank.json").write_bytes(b"sealed")
    listing = "Thought: look\nAction: list_directory\nAction Input: ."

    result, fake = _bank_cohort(bank, [listing, _says_amber(), listing, _says_amber()])

    # The whole listing of the workspace root is the one folder, and no more.
    assert result.stopped_on is None
    assert _sent(fake, 1)[-1][1] == "Observation: .:\n  case-1/"
    assert _sent(fake, 3)[-1][1] == "Observation: .:\n  case-2/"


def test_two_bank_folders_give_each_record_its_own_fixture_hash(tmp_path: Path) -> None:
    bank, _ = _bank(tmp_path, "case-1", "case-2")
    (bank.fixtures[1].source / "notes.txt").write_bytes(b"Only prose here.\n")
    other = _spec_of(tmp_path / "bank-source", "case-2")
    bank = replace(bank, fixtures=(bank.fixtures[0], other))

    result, _ = _bank_cohort(bank, [_says_amber(), _says_amber()])

    hashes = [record["fixture_sha256"] for record in result.records]
    assert hashes == [bank.fixtures[0].sha256, other.sha256]
    assert hashes[0] != hashes[1]


def test_bank_tasks_and_frozen_tasks_run_in_one_cohort(tmp_path: Path) -> None:
    bank, _ = _bank(tmp_path, "case-1")
    frozen = [_read_step(TASKS[0]), _answer_step(f"The value is {accepted_answer(TASKS[0])}.")]

    result, _ = _bank_cohort(bank, [*frozen, _says_amber()], tasks=(TASKS[0], bank.tasks[0]))

    assert [record["category"] for record in result.records] == [
        "evidence-grounding",
        "tool-selection",
    ]
    assert result.records[0]["fixture_sha256"] == cohort_module.FROZEN_FIXTURE_SHA256


def test_the_workspace_a_bank_run_found_is_the_one_it_leaves(tmp_path: Path) -> None:
    bank, _ = _bank(tmp_path, "case-1")
    before = get_workspace()

    _bank_cohort(bank, [_says_amber()])

    assert get_workspace() is before


def test_a_task_that_is_neither_frozen_nor_in_the_bank_is_refused(tmp_path: Path) -> None:
    bank, _ = _bank(tmp_path, "case-1")
    stranger = replace(bank.tasks[0], task_id="bank-9")
    fake = FakeOpenAI(replies=[_says_amber()])

    with pytest.raises(TrialRecordSchemaError):
        run_cohort(
            preflight=_preflight(), client=fake.as_client(), cohort_id="c1",
            tasks=(stranger,), repeats=1, observe_revision=_fixed_revision(),
            observe_model=_fixed_model(), bank=bank,
        )

    assert fake.calls == []


def test_a_bank_task_is_refused_when_no_bank_is_handed_over(tmp_path: Path) -> None:
    bank, _ = _bank(tmp_path, "case-1")
    fake = FakeOpenAI(replies=[_says_amber()])

    with pytest.raises(TrialRecordSchemaError):
        run_cohort(
            preflight=_preflight(), client=fake.as_client(), cohort_id="c1",
            tasks=bank.tasks, repeats=1, observe_revision=_fixed_revision(),
            observe_model=_fixed_model(),
        )

    assert fake.calls == []


def test_a_bank_task_whose_folder_the_bank_does_not_hold_is_refused(tmp_path: Path) -> None:
    bank, _ = _bank(tmp_path, "case-1")
    no_folder = replace(bank, fixtures=())
    fake = FakeOpenAI(replies=[_says_amber()])

    with pytest.raises(TrialRecordSchemaError):
        run_cohort(
            preflight=_preflight(), client=fake.as_client(), cohort_id="c1",
            tasks=bank.tasks, repeats=1, observe_revision=_fixed_revision(),
            observe_model=_fixed_model(), bank=no_folder,
        )

    assert fake.calls == []


@pytest.mark.parametrize(
    "change",
    ["frozen-name", "duplicate", "bad-hash", "no-files", "file-not-text", "source-not-path"],
)
def test_a_malformed_bank_is_refused_before_any_request(tmp_path: Path, change: str) -> None:
    bank, _ = _bank(tmp_path, "case-1")
    spec = bank.fixtures[0]
    bad: tuple[Any, ...]
    if change == "frozen-name":
        # The task's own folder stays in the bank, so only the name can refuse it.
        bad = (spec, replace(spec, name=FIXTURE.name))
    elif change == "duplicate":
        bad = (spec, spec)
    elif change == "bad-hash":
        bad = (replace(spec, sha256="xyz"),)
    elif change == "no-files":
        bad = (replace(spec, files=()),)
    elif change == "file-not-text":
        bad = (replace(spec, files=(*spec.files, cast("Any", 7))),)
    else:
        bad = (replace(spec, source=cast("Any", "somewhere")),)
    fake = FakeOpenAI(replies=[_says_amber()])

    with pytest.raises(TrialRecordSchemaError):
        run_cohort(
            preflight=_preflight(), client=fake.as_client(), cohort_id="c1",
            tasks=bank.tasks, repeats=1, observe_revision=_fixed_revision(),
            observe_model=_fixed_model(), bank=replace(bank, fixtures=bad),
        )

    assert fake.calls == []


@pytest.mark.parametrize(
    "digest",
    [
        "d" * 64,
        "",
        "C" * 64,
        "c" * 63,
        "c" * 64 + "\n",
        _REAL_BANK_SHA256,
        cast("Any", None),
        cast("Any", 7),
    ],
    ids=["other", "empty", "case", "short", "newline", "real-pin", "none", "int"],
)
def test_a_bank_whose_hash_is_not_the_frozen_pin_is_refused_before_any_request(
    tmp_path: Path, digest: Any
) -> None:
    bank, _ = _bank(tmp_path, "case-1")
    fake = FakeOpenAI(replies=[_says_amber()])

    with pytest.raises(TrialRecordSchemaError):
        run_cohort(
            preflight=_preflight(), client=fake.as_client(), cohort_id="c1",
            tasks=bank.tasks, repeats=1, observe_revision=_fixed_revision(),
            observe_model=_fixed_model(), bank=replace(bank, bank_sha256=digest),
        )

    assert fake.calls == []


def test_a_hand_built_bank_is_refused_while_the_real_pin_is_in_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pin every other test borrows is put back: a synthetic bank is not the frozen one."""
    bank, _ = _bank(tmp_path, "case-1")
    monkeypatch.setattr(cohort_module, "FROZEN_BANK_SHA256", _REAL_BANK_SHA256)
    fake = FakeOpenAI(replies=[_says_amber()])

    with pytest.raises(TrialRecordSchemaError):
        run_cohort(
            preflight=_preflight(), client=fake.as_client(), cohort_id="c1",
            tasks=bank.tasks, repeats=1, observe_revision=_fixed_revision(),
            observe_model=_fixed_model(), bank=bank,
        )

    assert fake.calls == []


def test_a_bank_that_is_not_a_bank_is_refused_before_any_request(tmp_path: Path) -> None:
    bank, _ = _bank(tmp_path, "case-1")
    fake = FakeOpenAI(replies=[_says_amber()])

    with pytest.raises(TrialRecordSchemaError):
        run_cohort(
            preflight=_preflight(), client=fake.as_client(), cohort_id="c1",
            tasks=bank.tasks, repeats=1, observe_revision=_fixed_revision(),
            observe_model=_fixed_model(), bank=(bank.tasks, bank.fixtures),  # type: ignore[arg-type]
        )

    assert fake.calls == []


@pytest.mark.parametrize("change", ["modified", "extra", "missing", "subfolder"])
def test_a_bank_folder_that_differs_from_its_frozen_hash_starts_no_trial(
    tmp_path: Path, change: str
) -> None:
    bank, source = _bank(tmp_path, "case-1")
    folder = source / "case-1"
    if change == "modified":
        (folder / "sheet-a.txt").write_bytes(_ledger(_ROWS_B).encode("utf-8"))
    elif change == "extra":
        (folder / "sheet-c.txt").write_bytes(b"x\n")
    elif change == "missing":
        (folder / "sheet-b.txt").unlink()
    else:
        (folder / "inner").mkdir()

    result, fake = _bank_cohort(bank, [_says_amber()])

    assert (result.stopped_on, result.started) == ("fixture_drift", 0)
    assert fake.calls == []


def _fail_reading_with_a_path(monkeypatch: pytest.MonkeyPatch, method: str, target: Path) -> None:
    """Make ``Path.<method>`` fail on ``target`` as the OS does: with the path in the text."""
    real = getattr(Path, method)

    def failing(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == target:
            raise PermissionError(13, "Access is denied", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, failing)


def _assert_drift_error_shows_no_path(error: BaseException, marker: str) -> None:
    shown = "".join(traceback.format_exception(error))
    assert error.__cause__ is None
    assert error.__suppress_context__ is True
    assert marker not in shown


def test_a_staged_bank_copy_that_cannot_be_read_does_not_show_the_path_the_os_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bank, source = _bank(tmp_path, "case-1")
    root = tmp_path / "marker-5d2e"
    shutil.copytree(source / "case-1", root / "case-1")
    spec = bank.fixtures[0]
    _fail_reading_with_a_path(monkeypatch, "read_bytes", root / "case-1" / spec.files[0])

    with pytest.raises(cohort_module.FixtureDriftError, match="unreadable or invalid") as caught:
        cohort_module._staged_bank_sha256(root, spec)

    _assert_drift_error_shows_no_path(caught.value, "marker-5d2e")


def test_a_staged_frozen_fixture_that_cannot_be_read_does_not_show_the_path_the_os_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "marker-5d2e"
    shutil.copytree(FIXTURE, root / FIXTURE.name)
    first = root / FIXTURE.name / min(entry.name for entry in FIXTURE.iterdir())
    _fail_reading_with_a_path(monkeypatch, "read_bytes", first)

    with pytest.raises(cohort_module.FixtureDriftError, match="unreadable or invalid") as caught:
        cohort_module.staged_fixture_sha256(root)

    _assert_drift_error_shows_no_path(caught.value, "marker-5d2e")


def test_a_bank_folder_holding_a_symlink_starts_no_trial(tmp_path: Path) -> None:
    bank, source = _bank(tmp_path, "case-1")
    (source / "case-1" / "sheet-b.txt").unlink()
    try:
        (source / "case-1" / "sheet-b.txt").symlink_to(source / "case-1" / "sheet-a.txt")
    except OSError:
        pytest.skip("this account may not create symlinks")

    result, fake = _bank_cohort(bank, [_says_amber()])

    assert (result.stopped_on, result.started) == ("fixture_drift", 0)
    assert fake.calls == []


def test_a_staged_bank_copy_that_changes_between_requests_stops_the_cohort(
    tmp_path: Path,
) -> None:
    bank, _ = _bank(tmp_path, "case-1")
    listing = "Thought: look\nAction: list_directory\nAction Input: ."
    fake = FakeOpenAI(replies=[listing, _says_amber()])

    def change_after_request() -> None:
        (get_workspace().root / "case-1" / "sheet-a.txt").write_bytes(b"changed")

    fake.completions.after_create = change_after_request
    result = run_cohort(
        preflight=_preflight(), client=fake.as_client(), cohort_id="c1",
        tasks=bank.tasks, repeats=2, observe_revision=_fixed_revision(),
        observe_model=_fixed_model(), bank=bank,
    )

    assert result.stopped_on == "fixture_drift"
    assert len(fake.calls) == 1
    assert result.records == ()


def test_a_staged_bank_copy_that_gains_a_file_between_requests_stops_the_cohort(
    tmp_path: Path,
) -> None:
    bank, _ = _bank(tmp_path, "case-1")
    listing = "Thought: look\nAction: list_directory\nAction Input: ."
    fake = FakeOpenAI(replies=[listing, _says_amber()])

    def add_after_request() -> None:
        (get_workspace().root / "case-1" / "extra.txt").write_bytes(b"x")

    fake.completions.after_create = add_after_request
    result = run_cohort(
        preflight=_preflight(), client=fake.as_client(), cohort_id="c1",
        tasks=bank.tasks, repeats=1, observe_revision=_fixed_revision(),
        observe_model=_fixed_model(), bank=bank,
    )

    assert result.stopped_on == "fixture_drift"
    assert len(fake.calls) == 1


def test_a_bank_task_whose_lookup_does_not_resolve_stops_before_the_first_request(
    tmp_path: Path,
) -> None:
    bank, _ = _bank(tmp_path, "case-1")
    broken = replace(bank.tasks[0], key_value="rec-99")
    bank = replace(bank, tasks=(broken,))

    result, fake = _bank_cohort(bank, [_says_amber()])

    assert (result.stopped_on, result.started) == ("oracle_mismatch", 0)
    assert fake.calls == []


def test_a_bank_record_is_refused_when_the_task_was_relabelled(tmp_path: Path) -> None:
    bank, _ = _bank(tmp_path, "case-1")
    relabelled = replace(bank.tasks[0], category="abstention")

    with pytest.raises(TrialRecordSchemaError):
        trial_record(
            cohort_id="c1", task=relabelled, repeat=1, preflight=_preflight(),
            fixture_hash="f" * 64, protocol_hash="e" * 64, observed=_observed(),
            bank=bank,
        )


def test_a_bank_record_is_made_only_when_the_bank_is_handed_over(tmp_path: Path) -> None:
    bank, _ = _bank(tmp_path, "case-1")

    record = trial_record(
        cohort_id="c1", task=bank.tasks[0], repeat=1, preflight=_preflight(),
        fixture_hash="f" * 64, protocol_hash="e" * 64, observed=_observed(), bank=bank,
    )
    with pytest.raises(TrialRecordSchemaError):
        trial_record(
            cohort_id="c1", task=bank.tasks[0], repeat=1, preflight=_preflight(),
            fixture_hash="f" * 64, protocol_hash="e" * 64, observed=_observed(),
        )

    assert record["category"] == "tool-selection"


def test_a_staged_bank_root_that_gains_a_sibling_between_requests_stops_the_cohort(
    tmp_path: Path,
) -> None:
    """The workspace is the staged root, so anything beside the folder is reachable."""
    bank, _ = _bank(tmp_path, "case-1")
    listing = "Thought: look\nAction: list_directory\nAction Input: ."
    fake = FakeOpenAI(replies=[listing, _says_amber()])

    def add_beside_the_folder() -> None:
        (get_workspace().root / "bank.json").write_bytes(b"{}")

    fake.completions.after_create = add_beside_the_folder
    result = run_cohort(
        preflight=_preflight(), client=fake.as_client(), cohort_id="c1",
        tasks=bank.tasks, repeats=1, observe_revision=_fixed_revision(),
        observe_model=_fixed_model(), bank=bank,
    )

    assert result.stopped_on == "fixture_drift"
    assert len(fake.calls) == 1


_CANARIES = (
    "CANARY-KEY",
    "canary-col-k",
    "canary-col-a",
    "canary-folder",
    "sheet-canary",
    "sheet-other",
)


def _canary_ledger(*keys: str) -> str:
    return _ledger([(key, f"value-{number}", "held") for number, key in enumerate(keys)])


def _named_ledger(*keys: str) -> str:
    header = "record-id  canary-col-k  canary-col-a"
    rows = [f"rec-{number}  {key}  value-{number}" for number, key in enumerate(keys)]
    return "\n".join(["Synthetic ledger.", "", header, *rows, "", "End of ledger."]) + "\n"


def _canary_case(tmp_path: Path, name: str, **fields: Any) -> tuple[Task, Path]:
    """A folder and a task whose every name and value is a canary, and the case's parts."""
    ledgers = {
        "none": {"sheet_canary__txt": _canary_ledger("rec-1")},
        "twice": {"sheet_canary__txt": _canary_ledger("CANARY-KEY", "CANARY-KEY")},
        "two-files": {
            "sheet_canary__txt": _canary_ledger("CANARY-KEY"),
            "sheet_other__txt": _canary_ledger("CANARY-KEY"),
        },
        # The key and the answer sit in columns of the bank's own choosing.
        "none-named": {"sheet_canary__txt": _named_ledger("rec-1")},
        "twice-named": {"sheet_canary__txt": _named_ledger("CANARY-KEY", "CANARY-KEY")},
        "prose": {"sheet_canary__txt": "Only prose, no table.\n"},
        "ragged": {
            "sheet_canary__txt": _ledger([("CANARY-KEY", "a-b-1", "held")]).replace(
                "CANARY-KEY  a-b-1  held", "CANARY-KEY  a-b-1"
            )
        },
    }[name]
    root = _case(tmp_path, "canary-folder", **ledgers)
    task = _lookup_task("canary-folder/sheet-canary.txt", "CANARY-KEY", **fields)
    return task, root


@pytest.mark.parametrize(
    ("name", "fields", "expected"),
    [
        ("none", {}, "0 rows match"),
        ("twice", {}, "2 rows match"),
        ("none-named", {"key_column": "canary-col-k", "answer": "canary-col-a"}, "0 rows match"),
        ("twice-named", {"key_column": "canary-col-k", "answer": "canary-col-a"}, "2 rows match"),
        ("two-files", {}, "more than one file"),
        ("none", {"key_column": "canary-col-k"}, "required column is missing"),
        ("none", {"answer": "canary-col-a"}, "required column is missing"),
        ("prose", {}, "no header row"),
        ("ragged", {}, "a row has"),
    ],
    ids=[
        "no-row",
        "two-rows",
        "no-row-named-columns",
        "two-rows-named-columns",
        "second-file",
        "missing-key-column",
        "missing-answer-column",
        "no-table",
        "ragged-row",
    ],
)
def test_no_message_of_the_oracle_carries_a_name_or_a_value_the_bank_chose(
    tmp_path: Path, name: str, fields: dict[str, Any], expected: str
) -> None:
    """A key, a column, a file or a folder can be sealed bank text; a message can reach a log."""
    task, root = _canary_case(tmp_path, name, **fields)

    with pytest.raises(ValueError, match=expected) as caught:
        accepted_answer(task, root=root)

    message = str(caught.value)
    assert [canary for canary in _CANARIES if canary in message] == []
