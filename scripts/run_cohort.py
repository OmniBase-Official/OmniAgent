"""The thin runner of the first cohort: check it, or run it once (owner ruling 247).

    python scripts/run_cohort.py            # check: no network at all
    python scripts/run_cohort.py --run      # the cohort: 36 model trials on the loopback server

Owner rulings 245 to 247: the first cohort is the ReAct arm only; its model observer is the real
one (``model_observer.LoopbackModelObserver``); this script is the one fixed way to start it, so
the lock, the observer and the recorder are not wired by hand on the day.

Both modes, in this order, and every step refuses with one fixed line:

1. the tree is read from Git and must be a known commit with a clean tree;
2. the bank is loaded against its pin, ``load_bank(pin=FROZEN_BANK_SHA256)``;
3. the records folder must be the one place records may live (``check_records_root``);
4. the preflight is built from the frozen values: the model tag, digest and runtime version of
   ruling 223 below, and the limits ``Preflight`` holds as defaults (temperature 0, ``max_steps``
   8, ``timeout_seconds`` 180.0, ``max_retries`` 0); the tasks are the two public ones and the ten
   of the bank, ``(*TASKS, *bank.tasks)``, three repeats each, 36 trials (the reporter's frozen
   denominators); ``protocol_sha256`` is computed from them.

``check`` (the default) then prints ``protocol_sha256`` and a fixed line, and exits. It builds no
client and opens no connection.

``--run`` first creates ``omniagent-eval.lock`` in the repository's common git directory,
exclusively (the capability probe's ``take_lock``); if it already exists a model run may be in
progress and nothing else happens. It then does the four steps, builds the agent's guarded client
and the real observer on the same loopback endpoint, and the real ``RunRecorder`` with
``observer_kind="real"``, and calls ``run_cohort`` once. It prints only the stop word and the
counts. The lock is removed however the run ends, an error and Ctrl-C included.

A run past its retention date still on disk (``ExpiredRunsError``) starts nothing: the fixed line
names ``scripts/eval_retention.py``, the operator deletes the run there, and this script never
deletes a record itself.

Nothing here prints a path beyond the fixed words for the records folder, a record, a prompt, an
answer or any text from the server or from an exception.

Exit codes: 0 the check passed or the run ran to its end, 1 refused or a precondition failed,
2 bad arguments, 3 a step failed unexpectedly, 4 the run started and stopped early (its records
say why), 130 cancelled.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn, Protocol
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import grounding_cohort
from capability_probe import LOCK_NAME, Stop, shown, take_lock
from cohort_report import PLANNED_TRIALS, REPEATS
from eval_bank import BankError, load_bank
from eval_records import (
    PROJECT,
    ExpiredRunsError,
    Recorder,
    RecordWriteError,
    RootRefusedError,
    RunRecorder,
    check_records_root,
    common_git_directory,
    expected_root,
)
from grounding_cohort import LOOPBACK, TASKS, Bank, Preflight, Task, protocol_sha256, run_cohort
from model_observer import LoopbackModelObserver, ModelUnobservableError
from openai import OpenAI

from agent import AgentConfig, build_openai_client

#: Owner ruling 223: the served model and runtime frozen for the pilot (AIE 05's proposal, 1.1).
#: Owner ruling 269: run 3 moves the runtime from 0.40.25 to 0.40.26 with the same model digest.
#: The capability probe's and model observer's tests keep their own runtime fixture strings.
MODEL_TAG = "omniagent-v2"
MODEL_DIGEST = "sha256:05ba6fe701c5cb9d8e903c4514b75b70e655ff4936368b1fc2cfeb9356156cbf"
RUNTIME_VERSION = "0.40.26"
#: The cohort id every record carries. A plain constant: one cohort, run once. It names run 3
#: (ruling 263), so run 3 shares no cohort id, and so no cohort hmac, with runs 1 and 2, which
#: ran as "pilot-react-baseline" under the old stop rule.
COHORT_ID = "pilot-react-run3"

EXIT_OK, EXIT_REFUSED, EXIT_USAGE, EXIT_FAILED, EXIT_INCOMPLETE, EXIT_CANCELLED = 0, 1, 2, 3, 4, 130

EXPIRED_LINE = (
    "refused: the records folder holds a run past its retention date or dated in the future; "
    "no run was started. Check it with: python scripts/eval_retention.py --root <records folder> "
    "list, delete expired runs with its delete --expired --apply, then start again"
)
_RECORDS_FOLDER = ".scratch/eval-runs of the main checkout"

#: Loggers that can show a request. The SDK's debug log prints the whole request, prompt
#: included, once the root logger or ``OPENAI_LOG`` asks for debug output; the runner never does.
_QUIET_LOGGERS = ("openai", "httpx", "httpcore")


class Observer(Protocol):
    def __call__(self) -> tuple[str, str]: ...


ObserverFactory = Callable[[str, str], Observer]
ClientFactory = Callable[[AgentConfig], OpenAI]
RecorderFactory = Callable[[Path, Path], Recorder]
RevisionSource = Callable[[], tuple[str, bool | str]]


def _real_recorder(root: Path, repository: Path) -> Recorder:
    return RunRecorder(root, observer_kind="real", repository=repository)


def frozen_preflight(commit: str, tree_clean: bool | str) -> Preflight:
    """The preflight of the pilot: ruling 223's model, and the limits ``Preflight`` defaults to."""
    return Preflight(
        commit=commit,
        tree_clean=tree_clean,
        model_tag=MODEL_TAG,
        model_digest=MODEL_DIGEST,
        endpoint=LOOPBACK,
        runtime_version=RUNTIME_VERSION,
    )


def pilot_tasks(bank: Bank) -> tuple[Task, ...]:
    """The two public evidence-grounding tasks, then the bank's ten, in the bank's order."""
    return (*TASKS, *bank.tasks)


@dataclass(frozen=True)
class Prepared:
    preflight: Preflight
    bank: Bank
    tasks: tuple[Task, ...]
    records_root: Path
    protocol_sha256: str


def prepare(
    *, repository: Path, bank_directory: Path | None, observe_revision: RevisionSource
) -> Prepared:
    """Steps 1 to 4 of both modes. No client, no connection."""
    commit, clean = observe_revision()
    if commit == "unknown" or clean is not True:
        raise Stop("refused: the tree is not a known commit with a clean tree", EXIT_REFUSED)
    try:
        bank = load_bank(bank_directory, pin=grounding_cohort.FROZEN_BANK_SHA256)
    except BankError:
        raise Stop("refused: the bank does not load against its pin", EXIT_REFUSED) from None
    try:
        root = check_records_root(expected_root(repository), repository=repository)
    except RootRefusedError:
        raise Stop(f"refused: the records folder is not {_RECORDS_FOLDER}", EXIT_REFUSED) from None
    preflight = frozen_preflight(commit, clean)
    tasks = pilot_tasks(bank)
    if len(tasks) * REPEATS != PLANNED_TRIALS:
        raise Stop(f"refused: the pilot is not {PLANNED_TRIALS} trials", EXIT_REFUSED)
    return Prepared(
        preflight=preflight,
        bank=bank,
        tasks=tasks,
        records_root=root,
        protocol_sha256=protocol_sha256(tasks, preflight),
    )


def check(prepared: Prepared) -> None:
    print(f"protocol_sha256={prepared.protocol_sha256}")
    print(
        f"check OK: {len(prepared.tasks)} tasks x {REPEATS} repeats = {PLANNED_TRIALS} trials; "
        f"clean commit, bank pin and records folder accepted; no request was sent"
    )


@dataclass(frozen=True)
class Wiring:
    observer_factory: ObserverFactory
    client_factory: ClientFactory
    recorder_factory: RecorderFactory


def run(
    *,
    repository: Path,
    bank_directory: Path | None,
    observe_revision: RevisionSource,
    wiring: Wiring,
) -> int:
    """Take the lock, run the cohort once, remove the lock. Returns the exit code."""
    try:
        directory = common_git_directory(repository)
    except RootRefusedError:
        raise Stop("refused: the repository could not be identified", EXIT_REFUSED) from None
    lock_path = directory / LOCK_NAME
    lock_was_present = lock_path.exists()
    lock_token = f"{uuid4().hex}:{os.getpid()}"
    lock: Path | None = None
    lock_attempt_refused = False
    removed = False
    try:
        try:
            lock = take_lock(directory, token=lock_token)
        except Stop:
            lock_attempt_refused = True
            raise
        code = _run_locked(
            repository=repository,
            bank_directory=bank_directory,
            observe_revision=observe_revision,
            wiring=wiring,
        )
    finally:
        cleanup_path = lock
        # The token comparison alone decides ownership. These guards only skip an unnecessary read.
        if cleanup_path is None and not lock_was_present and not lock_attempt_refused:
            try:
                if lock_path.read_bytes() == lock_token.encode("ascii"):
                    cleanup_path = lock_path
            except OSError:
                pass
        if cleanup_path is not None:
            try:
                cleanup_path.unlink()
                removed = True
            except FileNotFoundError:
                if lock is None:
                    removed = True
                else:
                    print(f"failed: {LOCK_NAME} was already gone")
            except OSError:
                # Printed here, so it is seen even when an exception is on its way out.
                print(f"failed: {LOCK_NAME} could not be removed; remove it by hand")
    return code if removed else EXIT_FAILED


def _run_locked(
    *,
    repository: Path,
    bank_directory: Path | None,
    observe_revision: RevisionSource,
    wiring: Wiring,
) -> int:
    prepared = prepare(
        repository=repository, bank_directory=bank_directory, observe_revision=observe_revision
    )
    preflight = prepared.preflight
    config = AgentConfig(
        model=preflight.model_tag,
        temperature=preflight.temperature,
        max_steps=preflight.max_steps,
        timeout=preflight.timeout_seconds,
        max_retries=preflight.max_retries,
    )
    try:
        observer = wiring.observer_factory(config.base_url, preflight.model_tag)
    except ModelUnobservableError:
        raise Stop("refused: the model observer could not be built", EXIT_REFUSED) from None
    try:
        recorder = wiring.recorder_factory(prepared.records_root, repository)
    except RecordWriteError:
        raise Stop(f"refused: the records folder is not {_RECORDS_FOLDER}", EXIT_REFUSED) from None
    client = wiring.client_factory(config)
    try:
        result = run_cohort(
            preflight=preflight,
            client=client,
            cohort_id=COHORT_ID,
            observe_model=observer,
            recorder=recorder,
            tasks=prepared.tasks,
            repeats=REPEATS,
            observe_revision=observe_revision,
            bank=prepared.bank,
        )
    except ExpiredRunsError:
        raise Stop(EXPIRED_LINE, EXIT_REFUSED) from None
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            close()
    print(
        f"stopped_on={result.stopped_on or 'none'} started={result.started} "
        f"completed={result.completed} failed={result.failed}"
    )
    return EXIT_OK if result.complete else EXIT_INCOMPLETE


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:  # noqa: ARG002 - argparse may quote the input back
        self.print_usage(sys.stderr)
        print("error: bad arguments", file=sys.stderr)
        raise SystemExit(EXIT_USAGE)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(description=__doc__.split("\n\n", maxsplit=1)[0], allow_abbrev=False)
    parser.add_argument(
        "--run", action="store_true", help="run the cohort; without it, check and send nothing"
    )
    return parser


def main(  # noqa: PLR0913 - every seam a test needs, all keyword-only
    argv: Sequence[str] | None = None,
    *,
    repository: Path = PROJECT,
    bank_directory: Path | None = None,
    observe_revision: RevisionSource = grounding_cohort._observe_revision,  # noqa: SLF001
    observer_factory: ObserverFactory = LoopbackModelObserver,
    client_factory: ClientFactory = build_openai_client,
    recorder_factory: RecorderFactory = _real_recorder,
) -> int:
    args = _parser().parse_args(argv)
    loggers = [logging.getLogger(name) for name in _QUIET_LOGGERS]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.WARNING)
    try:
        if not args.run:
            check(
                prepare(
                    repository=repository,
                    bank_directory=bank_directory,
                    observe_revision=observe_revision,
                )
            )
            return EXIT_OK
        return run(
            repository=repository,
            bank_directory=bank_directory,
            observe_revision=observe_revision,
            wiring=Wiring(observer_factory, client_factory, recorder_factory),
        )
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


if __name__ == "__main__":
    sys.exit(main())
