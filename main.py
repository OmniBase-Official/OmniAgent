"""OmniAgent CLI entry point.

Starts an interactive REPL (or answers a single question with --ask) backed by
the local ReAct loop in ``agent.py``. Nothing here talks to the internet: every
request goes to the Ollama server at the loopback IP address.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import unicodedata
from pathlib import Path

import observability as obs
from agent import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    AgentError,
    ReActAgent,
    model_is_installed,
)
from config import DEFAULT_CONFIG_NAME, LOG_LEVELS, ConfigError, render, resolve
from patch_approval import PatchProposal
from sandbox import SandboxError, without_own_transcripts, workspace_scope
from tools import FIXED_TOOL_ALLOWLIST, TOOLS, run_tool

BANNER = r"""
  ___                  _    _                 _
 / _ \ _ __ ___  _ __ (_)  / \   __ _  ___ _ __ | |_
| | | | '_ ` _ \| '_ \| | / _ \ / _` |/ _ \ '_ \| __|
| |_| | | | | | | | | | |/ ___ \ (_| |  __/ | | | |_
 \___/|_| |_| |_|_| |_|_/_/   \_\__, |\___|_| |_|\__|
                                |___/
  local-only ReAct agent  -  no cloud, no framework
"""

HELP_TEXT = """
Commands:
  /help     show this help
  /tools    list the tools the agent can call
  /tool     run a deterministic tool directly: /tool list_directory .
  /reset    clear the conversation history
  /quit     exit (also: /exit, or Ctrl-C)

Anything else is sent to the agent as a question.
"""


class Style:
    """ANSI colours, disabled when the output is not an interactive terminal."""

    enabled = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None

    @classmethod
    def _wrap(cls, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if cls.enabled else text

    @classmethod
    def dim(cls, text: str) -> str:
        return cls._wrap("2", text)

    @classmethod
    def cyan(cls, text: str) -> str:
        return cls._wrap("36", text)

    @classmethod
    def green(cls, text: str) -> str:
        return cls._wrap("32", text)

    @classmethod
    def red(cls, text: str) -> str:
        return cls._wrap("31", text)

    @classmethod
    def bold(cls, text: str) -> str:
        return cls._wrap("1", text)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line.

    Every setting defaults to None so that an unused flag does not outrank the
    config file; config.resolve() applies the real defaults.
    """
    parser = argparse.ArgumentParser(
        prog="omniagent",
        description="A local-only ReAct agent running on Ollama.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--ask", metavar="QUESTION", help="Answer one question and exit.")
    mode.add_argument(
        "--tool",
        choices=sorted(FIXED_TOOL_ALLOWLIST),
        help="Run one available tool directly without an LLM request.",
    )
    parser.add_argument(
        "--tool-input",
        default="",
        metavar="INPUT",
        help="Raw input for --tool; omit it for tools with optional or no arguments.",
    )
    parser.add_argument(
        "--approve-patches",
        action="store_true",
        help="Allow the interactive REPL to preview and explicitly approve one-file patches.",
    )
    parser.add_argument(
        "--config", type=Path, help=f"Config file to read (default: ./{DEFAULT_CONFIG_NAME})."
    )
    parser.add_argument("--profile", help="Named [profile.NAME] section to apply.")
    parser.add_argument(
        "--print-config",
        action="store_true",
        help="Show every resolved setting and where it came from, then exit.",
    )

    settings = parser.add_argument_group("settings (override the config file)")
    settings.add_argument("--model", help=f"Ollama model tag (default: {DEFAULT_MODEL}).")
    settings.add_argument(
        "--base-url", help=f"OpenAI-compatible endpoint (default: {DEFAULT_BASE_URL})."
    )
    settings.add_argument("--max-steps", type=int, help="Max ReAct iterations (default: 8).")
    settings.add_argument(
        "--temperature", type=float, help="Sampling temperature (default: 0.1)."
    )
    settings.add_argument(
        "--max-retries",
        type=int,
        help="Application retries after a transient failure (default: 2); "
        "the SDK's own HTTP retries are fixed at 0.",
    )
    settings.add_argument(
        "--timeout", type=float, help="Per-request timeout in seconds (default: 180)."
    )
    settings.add_argument(
        "--task-timeout", type=float, help="Seconds for one whole question (default: no limit)."
    )
    settings.add_argument(
        "--workspace", type=Path, help="Directory the file tools may read inside."
    )
    settings.add_argument(
        "--log-file",
        type=Path,
        help="Disabled: persistent log files are not allowed by the privacy policy.",
    )
    settings.add_argument(
        "--log-level", choices=LOG_LEVELS, help="Minimum level for the log (default: INFO)."
    )
    settings.add_argument(
        "--log-console",
        action="store_true",
        default=None,
        help="Also stream the JSON logs to stderr (stdout keeps the readable trace).",
    )
    trace_flags = settings.add_mutually_exclusive_group()
    trace_flags.add_argument(
        "--quiet",
        action="store_true",
        default=None,
        help="Hide the Thought/Action/Observation trace (the default).",
    )
    trace_flags.add_argument(
        "--verbose",
        action="store_true",
        default=None,
        help="Show the Thought/Action/Observation trace.",
    )
    args = parser.parse_args(argv)
    if args.tool_input and args.tool is None:
        parser.error("--tool-input requires --tool.")
    if args.approve_patches and (
        args.ask is not None or args.tool is not None or args.print_config
    ):
        parser.error("--approve-patches is available only in the interactive REPL.")
    return args


def cli_settings(args: argparse.Namespace) -> dict[str, object]:
    """The settings the user actually passed, as config.resolve() wants them."""
    supplied: dict[str, object] = {
        name: getattr(args, name)
        for name in (
            "model",
            "base_url",
            "max_steps",
            "temperature",
            "max_retries",
            "timeout",
            "task_timeout",
            "workspace",
            "log_file",
            "log_level",
            "log_console",
        )
        if getattr(args, name) is not None
    }
    if args.verbose is not None:
        supplied["verbose"] = args.verbose
    elif args.quiet is not None:
        supplied["verbose"] = not args.quiet
    return supplied


def preflight(agent: ReActAgent) -> bool:
    """Verify the local server is up and the requested model is present."""
    try:
        available = agent.check_connection()
    except AgentError as exc:
        print(Style.red(f"[!] {exc}"))
        return False

    print(Style.dim(f"    endpoint : {agent.config.base_url}"))
    print(Style.dim(f"    model    : {agent.config.model}"))

    if available and not model_is_installed(agent.config.model, available):
        print(
            Style.red(
                f"[!] Model '{agent.config.model}' is not installed on this Ollama server."
            )
        )
        print(Style.dim(f"    installed: {', '.join(available) or '(none)'}"))
        print(Style.dim(f"    fix      : ollama pull {agent.config.model}"))
        return False
    return True


def _empty_answer_category(agent: ReActAgent) -> str:
    """Name the category of an empty turn, and nothing the model wrote.

    The tool name the model chose is untrusted output, so it is used only to
    decide *which* fixed sentence to print and is never part of one.
    """
    last = agent.last_trace[-1] if agent.last_trace else None
    if last is not None and last.action not in agent.allowed_tools:
        return "the model asked for a tool that is not allowed for this task."
    return "the agent ended its turn without producing one."


def answer(agent: ReActAgent, question: str) -> int:
    try:
        result = agent.run(question)
    except KeyboardInterrupt:
        # A local 7B model can think for a long time; Ctrl-C during a step
        # should drop back to the prompt, not print a traceback.
        obs.event("cli.interrupted", level=logging.WARNING, question=question)
        print(Style.dim("\n(cancelled)"))
        return 130
    except AgentError as exc:
        obs.event("cli.aborted", level=logging.ERROR, reason=str(exc), exc_info=True)
        print(Style.red(f"\n[!] {exc}"))
        return 1
    if not result.strip():
        # The agent ends a turn with "" when the model asks for a tool outside
        # this task's allowlist (agent.run, guard G2e). Printing that as an
        # answer and exiting 0 reads as success to a script. The line below
        # carries no model text: the model asked for something it was refused,
        # and its words are not ours to repeat.
        obs.event("cli.empty_answer", level=logging.WARNING)
        print(Style.red(f"\n[!] No answer: {_empty_answer_category(agent)}"))
        return 1
    print(Style.green("\nOmniAgent: ") + result + "\n")
    return 0


def direct_tool(name: str, tool_input: str) -> int:
    """Run a deterministic, allow-listed tool without starting the model."""
    result = run_tool(name, tool_input)
    if result.startswith("Error:"):
        print(Style.red(f"\nOmniAgent: {result}\n"))
        return 2
    print(Style.green("\nOmniAgent: ") + result + "\n")
    return 0


def _visible_diff(diff: str) -> str:
    """Render terminal control and formatting characters visibly in a preview."""
    rendered: list[str] = []
    for char in diff:
        if char == "\n":
            rendered.append(char)
        elif unicodedata.category(char).startswith("C"):
            rendered.append(f"\\u{ord(char):04x}")
        else:
            rendered.append(char)
    return "".join(rendered)


def _review_patch(agent: ReActAgent, proposal: PatchProposal) -> None:
    """Show the complete staged diff and apply only an exact human approval."""
    print(Style.dim(f"\nPatch proposal for {proposal.path}"))
    print(Style.dim(f"SHA-256: {proposal.digest}"))
    print(_visible_diff(proposal.diff), end="")
    try:
        approval = input(
            Style.cyan(f"Type exactly 'apply {proposal.digest}' to apply this patch: ")
        )
    except (EOFError, KeyboardInterrupt):
        print(Style.dim("\nPatch proposal discarded."))
        return
    workspace = agent.workspace
    if workspace is None:
        print(Style.dim("Patch proposal discarded.\n"))
        return
    try:
        workspace.apply_approved_patch(proposal, approval.strip())
    except SandboxError:
        print(Style.dim("Patch proposal discarded or no longer applicable.\n"))
        return
    print(Style.green("Patch applied.\n"))


def repl(agent: ReActAgent) -> int:
    print(Style.dim(HELP_TEXT))
    while True:
        try:
            user_input = input(Style.cyan("You > ")).strip()
        except (EOFError, KeyboardInterrupt):
            print(Style.dim("\nBye."))
            return 0

        if not user_input:
            continue

        command = user_input.lower()
        if command in {"/quit", "/exit", "quit", "exit"}:
            print(Style.dim("Bye."))
            return 0
        if command == "/help":
            print(Style.dim(HELP_TEXT))
            continue
        if command == "/tools":
            for tool in TOOLS.values():
                print(f"  {Style.bold(tool.signature)}\n    {tool.description}")
            print()
            continue
        if command.startswith("/tool "):
            request = user_input[len("/tool ") :].strip()
            name, separator, tool_input = request.partition(" ")
            if not name:
                print(Style.red("Usage: /tool <name> [input]"))
                continue
            direct_tool(name, tool_input if separator else "")
            continue
        if command == "/tool":
            print(Style.red("Usage: /tool <name> [input]"))
            continue
        if command == "/reset":
            agent.reset()
            print(Style.dim("History cleared."))
            continue

        answer(agent, user_input)
        proposal = agent.take_patch_proposal()
        if proposal is not None:
            _review_patch(agent, proposal)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    # Keep the box-drawing banner and any non-ASCII output readable on Windows.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    try:
        settings, sources = resolve(
            cli_settings(args), config_path=args.config, profile=args.profile
        )
    except ConfigError as exc:
        print(Style.red(f"[!] {exc}"))
        return 2

    if args.print_config:
        print(render(settings, sources))
        return 0

    # Structured logging must be live before the agent is built, so that even
    # construction and preflight end up in the log.
    session_id = obs.configure(
        level=settings.log_level,
        log_file=settings.log_file,
        console=settings.log_console,
    )

    try:
        # Not just the active log: any earlier transcript replays an earlier
        # conversation into the context and into the dataset just as well.
        # Asked where 'budget' was used in agent.py, the agent answered a
        # sentence it found in a previous run's transcript, verbatim.
        workspace = without_own_transcripts(settings.workspace, settings.log_file)
    except SandboxError as exc:
        print(Style.red(f"[!] {exc}"))
        return 1
    with workspace_scope(workspace):
        print(Style.cyan(BANNER))
        if args.profile:
            print(Style.dim(f"    profile  : {args.profile}"))
        print(Style.dim(f"    workspace: {workspace.root}"))
        if settings.log_file is not None or settings.log_console:
            print(Style.dim(f"    session  : {session_id}"))
            if settings.log_file is not None:
                print(Style.dim(f"    log      : {settings.log_file}"))

        if args.tool is not None:
            return direct_tool(args.tool, args.tool_input)

        agent = ReActAgent(
            config=settings.agent_config(),
            printer=lambda text: print(Style.dim(text)),
            workspace=workspace,
            patch_staging_enabled=args.approve_patches,
        )
        if not preflight(agent):
            return 1

        if args.ask:
            return answer(agent, args.ask)
        return repl(agent)


if __name__ == "__main__":
    raise SystemExit(main())
