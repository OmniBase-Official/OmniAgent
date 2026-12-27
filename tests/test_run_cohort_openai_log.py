"""The runner suppresses the OpenAI SDK's environment-triggered debug output in a subprocess."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
PROMPT_CANARY = "PROMPTCANARY_OPENAI_LOG_25"

_DRIVER = r"""
import sys
from pathlib import Path

import httpx

from tests.records_support import make_repo
from tests.test_eval_bank import _bank_dir
from tests.test_run_cohort import FakeServer

import grounding_cohort
import run_cohort as runner
from eval_bank import bank_sha256

root = Path(sys.argv[1])
canary = "PROMPTCANARY_OPENAI_LOG_25"

def mark(tasks, _files):
    for task in tasks:
        task["prompt"] = f"Reference {canary}. {task['prompt']}"

bank = _bank_dir(root, mark)
grounding_cohort.FROZEN_BANK_SHA256 = bank_sha256(bank)
repository = make_repo(root)
server = FakeServer()
httpx.HTTPTransport.handle_request = lambda _self, request: server.handle(request)
code = runner.main(
    ["--run"],
    repository=repository,
    bank_directory=bank,
    observe_revision=lambda: ("87a1297", True),
)
sent = [
    request.content.decode("utf-8")
    for request in server.requests
    if request.url.path == "/v1/chat/completions"
]
print(f"code={code} request_canary_seen={str(any(canary in body for body in sent)).lower()}")
"""


def test_openai_log_debug_does_not_print_a_prompt_canary(tmp_path: Path) -> None:
    environment = os.environ.copy()
    environment["OPENAI_LOG"] = "debug"
    result = subprocess.run(  # noqa: S603 - fixed driver and argv, no shell is used
        [sys.executable, "-c", _DRIVER, str(tmp_path)],
        cwd=PROJECT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, "the isolated runner process failed"
    assert "code=0 request_canary_seen=true" in result.stdout
    assert PROMPT_CANARY not in result.stdout
    assert PROMPT_CANARY not in result.stderr
