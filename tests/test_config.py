"""Tests for the settings layer.

The point of the layer is precedence, so most of these put the same setting in
two places and check which one wins -- and that the answer says where it came
from, since a wrong precedence that reports itself honestly is far easier to
debug than a silent one.
"""

from __future__ import annotations

import tomllib
import traceback
from pathlib import Path
from typing import Any

import pytest

import main
from agent import DEFAULT_MODEL, AgentConfig, build_openai_client
from config import (
    DEFAULT_CONFIG_NAME,
    ConfigError,
    Settings,
    parse_env_file,
    read_config_file,
    read_env_file,
    render,
    resolve,
)
from main import main as cli_main

CONFIG = """
[defaults]
model = "from-defaults"
max_steps = 4

[profile.demo]
model = "from-profile"
temperature = 0.0

[profile.empty]
"""

MAX_CONFIG_BYTES = 64 * 1024


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / DEFAULT_CONFIG_NAME).write_text(CONFIG, encoding="utf-8")
    return tmp_path


def settings_at(
    cwd: Path, cli: dict[str, Any] | None = None, **kwargs: Any
) -> tuple[Settings, dict[str, str]]:
    kwargs.setdefault("env", {})
    return resolve(cli or {}, cwd=cwd, **kwargs)


# --------------------------------------------------------------------------- #
# precedence
# --------------------------------------------------------------------------- #


def test_built_in_defaults_when_there_is_nothing_else(tmp_path: Path) -> None:
    settings, sources = settings_at(tmp_path)

    assert settings.max_steps == 8
    assert sources["max_steps"] == "built-in"


def test_the_config_file_is_discovered_in_the_working_directory(project: Path) -> None:
    settings, sources = settings_at(project)

    assert settings.model == "from-defaults"
    assert sources["model"] == "file:defaults"


def test_a_profile_beats_the_defaults_section(project: Path) -> None:
    settings, sources = settings_at(project, profile="demo")

    assert settings.model == "from-profile"
    assert sources["model"] == "profile:demo"
    # Settings the profile does not mention still come from [defaults].
    assert (settings.max_steps, sources["max_steps"]) == (4, "file:defaults")


def test_the_environment_beats_the_profile(project: Path) -> None:
    settings, sources = settings_at(
        project, profile="demo", env={"OMNIAGENT_MODEL": "from-env"}
    )

    assert settings.model == "from-env"
    assert sources["model"] == "environment"


def test_the_command_line_beats_the_environment(project: Path) -> None:
    settings, sources = settings_at(
        project, cli={"model": "from-cli"}, profile="demo", env={"OMNIAGENT_MODEL": "from-env"}
    )

    assert settings.model == "from-cli"
    assert sources["model"] == "command line"


def test_an_unused_flag_does_not_outrank_the_file(project: Path) -> None:
    """argparse hands us None for flags the user never typed."""
    settings, sources = settings_at(project, cli={"model": None})

    assert settings.model == "from-defaults"
    assert sources["model"] == "file:defaults"


def test_an_explicit_config_path_is_used(tmp_path: Path) -> None:
    elsewhere = tmp_path / "other.toml"
    elsewhere.write_text('[defaults]\nmodel = "elsewhere"\n', encoding="utf-8")

    settings, sources = settings_at(tmp_path, config_path=elsewhere)

    assert settings.model == "elsewhere"
    assert sources["model"] == "file:defaults"


# --------------------------------------------------------------------------- #
# the .env layer
# --------------------------------------------------------------------------- #


def test_a_dotenv_file_supplies_settings(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("OMNIAGENT_MODEL=from-dotenv\n", encoding="utf-8")

    settings, sources = settings_at(tmp_path)

    assert settings.model == "from-dotenv"
    assert sources["model"] == ".env file"


def test_the_real_environment_beats_the_dotenv_file(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("OMNIAGENT_MODEL=from-dotenv\n", encoding="utf-8")

    settings, sources = settings_at(tmp_path, env={"OMNIAGENT_MODEL": "from-env"})

    assert settings.model == "from-env"
    assert sources["model"] == "environment"


def test_the_dotenv_file_beats_the_profile(project: Path) -> None:
    (project / ".env").write_text("OMNIAGENT_MODEL=from-dotenv\n", encoding="utf-8")

    settings, _ = settings_at(project, profile="demo")

    assert settings.model == "from-dotenv"


def test_an_empty_real_variable_lets_the_dotenv_value_through(tmp_path: Path) -> None:
    """`OMNIAGENT_MODEL=` means "not set", consistently at every layer."""
    (tmp_path / ".env").write_text("OMNIAGENT_MODEL=from-dotenv\n", encoding="utf-8")

    settings, sources = settings_at(tmp_path, env={"OMNIAGENT_MODEL": ""})

    assert settings.model == "from-dotenv"
    assert sources["model"] == ".env file"


def test_dotenv_loading_can_be_turned_off(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("OMNIAGENT_MODEL=from-dotenv\n", encoding="utf-8")

    settings, _ = settings_at(tmp_path, use_env_file=False)

    assert settings.model != "from-dotenv"


def test_read_env_file_keeps_missing_and_directory_behavior(tmp_path: Path) -> None:
    assert read_env_file(tmp_path / "missing.env") == {}

    directory = tmp_path / "dotenv-directory"
    directory.mkdir()
    assert read_env_file(directory) == {}


def test_env_file_is_bounded_and_accepts_the_exact_limit(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    prefix = b"KEY=value"
    path.write_bytes(prefix + b" " * (MAX_CONFIG_BYTES - len(prefix)))

    assert read_env_file(path) == {"KEY": "value"}

    # One byte over the limit. The reader holds all MAX_CONFIG_BYTES + 1 bytes,
    # so a canary sits at the head and another ends at the last byte: an echo
    # of the start or of the tail of the content would carry one of them.
    head_canary = b"OVER_LIMIT_HEAD_CANARY_Q7X"
    tail_canary = b"OVER_LIMIT_TAIL_CANARY_K4W"
    head = prefix + b"\n" + head_canary + b"\n"
    padding = b" " * (MAX_CONFIG_BYTES + 1 - len(head) - len(tail_canary))
    path.write_bytes(head + padding + tail_canary)
    assert path.stat().st_size == MAX_CONFIG_BYTES + 1
    assert path.read_bytes().endswith(tail_canary)
    for canary in (head_canary, tail_canary):
        assert canary.decode("ascii") not in str(path)
    with pytest.raises(ConfigError) as caught:
        read_env_file(path)

    message = str(caught.value)
    assert f"{MAX_CONFIG_BYTES}-byte config limit" in message
    assert str(path) in message
    assert head_canary.decode("ascii") not in message
    assert tail_canary.decode("ascii") not in message
    assert prefix.decode("ascii") not in message


def test_env_file_checks_the_open_descriptor_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / ".env"
    path.write_text("KEY=value\n", encoding="utf-8")
    monkeypatch.setattr("config.stat.S_ISREG", lambda _mode: False)

    with pytest.raises(ConfigError, match="not a regular file"):
        read_env_file(path)


def test_env_reader_preserves_bom_and_cr_line_endings(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_bytes(
        b"\xef\xbb\xbfFIRST=one\rSECOND=two\r\nTHIRD=three\r\n"
    )

    assert read_env_file(path) == {
        "\ufeffFIRST": "one",
        "SECOND": "two",
        "THIRD": "three",
    }


@pytest.mark.parametrize("reader_name", ["env", "config"])
def test_config_readers_refuse_invalid_utf8_without_echoing_bytes(
    tmp_path: Path, reader_name: str
) -> None:
    path = tmp_path / (".env" if reader_name == "env" else "bad.toml")
    canary = b"UTF8_CONTENT_CANARY"
    path.write_bytes(canary + b"\xff")
    reader = read_env_file if reader_name == "env" else read_config_file

    with pytest.raises(ConfigError) as caught:
        reader(path)

    message = str(caught.value)
    assert str(path) in message
    assert "is not valid UTF-8" in message
    assert "UTF8_CONTENT_CANARY" not in message
    assert "\xff" not in message
    assert "can't decode" not in message
    # The text form a UnicodeDecodeError gives: the byte as hex and its offset.
    residue = message.replace(str(path), "")
    assert "0xff" not in residue.lower()
    assert "position" not in residue.lower()
    assert caught.value.__suppress_context__


def test_print_config_reports_invalid_utf8_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "bad.toml"
    path.write_bytes(b"PRINT_CONFIG_CANARY\xff")

    assert cli_main(["--config", str(path), "--print-config"]) == 2

    output = capsys.readouterr()
    assert "is not valid UTF-8" in output.out
    assert "Traceback" not in output.out + output.err
    assert "PRINT_CONFIG_CANARY" not in output.out + output.err
    residue = (output.out + output.err).replace(str(path), "")
    assert "0xff" not in residue.lower()
    assert "position" not in residue.lower()


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("KEY=value", {"KEY": "value"}),
        ("  KEY = value  ", {"KEY": "value"}),
        ("export KEY=value", {"KEY": "value"}),
        ('KEY="quoted value"', {"KEY": "quoted value"}),
        ("KEY='single'", {"KEY": "single"}),
        ("# a comment", {}),
        ("", {}),
        ("no equals sign", {}),
        ("KEY=", {"KEY": ""}),
        ("KEY=a=b", {"KEY": "a=b"}),
    ],
)
def test_dotenv_parsing(line: str, expected: dict[str, str]) -> None:
    assert parse_env_file(line) == expected


def test_dotenv_does_not_expand_or_execute_anything() -> None:
    """A .env is data. No substitution, no shelling out."""
    parsed = parse_env_file("A=$(whoami)\nB=${HOME}\nC=`id`\n")

    assert parsed == {"A": "$(whoami)", "B": "${HOME}", "C": "`id`"}


def test_an_empty_environment_value_is_ignored(tmp_path: Path) -> None:
    _, sources = settings_at(tmp_path, env={"OMNIAGENT_MODEL": ""})

    assert sources["model"] == "built-in"


# --------------------------------------------------------------------------- #
# refusing bad configuration
# --------------------------------------------------------------------------- #


def test_an_unknown_profile_is_refused_and_lists_the_real_ones(project: Path) -> None:
    with pytest.raises(ConfigError, match="no profile named 'nope'") as caught:
        settings_at(project, profile="nope")

    assert "demo" in str(caught.value)


def test_a_profile_without_a_config_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="needs a config file"):
        settings_at(tmp_path, profile="demo")


def test_a_missing_explicit_config_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="no such config file"):
        settings_at(tmp_path, config_path=tmp_path / "nope.toml")


def test_invalid_toml_is_refused(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("this is not = = toml\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="not valid TOML"):
        settings_at(tmp_path, config_path=bad)


def test_a_config_file_at_the_byte_limit_is_read(tmp_path: Path) -> None:
    path = tmp_path / "bounded.toml"
    prefix = b"[defaults]\nmax_steps = 4\n"
    path.write_bytes(prefix + b" " * (MAX_CONFIG_BYTES - len(prefix)))

    assert read_config_file(path) == {"defaults": {"max_steps": 4}}


def test_an_oversized_config_is_refused_before_toml_parsing(tmp_path: Path) -> None:
    path = tmp_path / "oversized.toml"
    marker = b"CONFIG_CONTENT_CANARY"
    path.write_bytes(b"not = = " + b"x" * MAX_CONFIG_BYTES + marker)

    with pytest.raises(ConfigError) as caught:
        read_config_file(path)

    error = str(caught.value)
    assert str(path) in error
    assert f"{MAX_CONFIG_BYTES}-byte" in error
    assert marker.decode("ascii") not in error


def test_a_non_regular_config_path_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as caught:
        read_config_file(tmp_path)

    assert str(tmp_path) in str(caught.value)
    assert "regular file" in str(caught.value)
    assert f"{MAX_CONFIG_BYTES}-byte" in str(caught.value)


def test_config_reader_checks_the_open_descriptor_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "regular.toml"
    path.write_text("[defaults]\nmax_steps = 4\n", encoding="utf-8")
    monkeypatch.setattr("config.stat.S_ISREG", lambda _mode: False)

    with pytest.raises(ConfigError, match="regular file"):
        read_config_file(path)


def test_an_unknown_setting_in_the_file_is_refused(tmp_path: Path) -> None:
    path = tmp_path / DEFAULT_CONFIG_NAME
    path.write_text('[defaults]\nmodle = "typo"\n', encoding="utf-8")

    with pytest.raises(ConfigError, match="unknown setting") as caught:
        settings_at(tmp_path)

    assert "modle" in str(caught.value)
    assert "model" in str(caught.value), "the error should list what is valid"


def test_an_unknown_setting_in_a_profile_is_refused(tmp_path: Path) -> None:
    path = tmp_path / DEFAULT_CONFIG_NAME
    path.write_text("[profile.x]\nnonsense = 1\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="unknown setting"):
        settings_at(tmp_path, profile="x")


def test_an_out_of_range_value_is_refused_naming_its_source(tmp_path: Path) -> None:
    path = tmp_path / DEFAULT_CONFIG_NAME
    path.write_text("[defaults]\nmax_steps = 999\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="invalid settings") as caught:
        settings_at(tmp_path)

    assert "max_steps" in str(caught.value)
    assert "file:defaults" in str(caught.value)


def test_a_bad_log_level_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not one of"):
        settings_at(tmp_path, env={"OMNIAGENT_LOG_LEVEL": "LOUD"})


def test_a_log_level_is_normalised_to_upper_case(tmp_path: Path) -> None:
    settings, _ = settings_at(tmp_path, env={"OMNIAGENT_LOG_LEVEL": "debug"})

    assert settings.log_level == "DEBUG"


def test_a_non_table_section_is_refused(tmp_path: Path) -> None:
    path = tmp_path / DEFAULT_CONFIG_NAME
    path.write_text('defaults = "not a table"\n', encoding="utf-8")

    with pytest.raises(ConfigError, match="must be a table"):
        settings_at(tmp_path)


def test_an_empty_profile_is_allowed(project: Path) -> None:
    settings, sources = settings_at(project, profile="empty")

    assert settings.model == "from-defaults"
    assert sources["model"] == "file:defaults"


# --------------------------------------------------------------------------- #
# types and conversion
# --------------------------------------------------------------------------- #


def test_environment_strings_are_coerced_to_the_right_types(tmp_path: Path) -> None:
    settings, _ = settings_at(
        tmp_path,
        env={
            "OMNIAGENT_MAX_STEPS": "11",
            "OMNIAGENT_TEMPERATURE": "0.4",
            "OMNIAGENT_LOG_CONSOLE": "true",
        },
    )

    assert settings.max_steps == 11
    assert settings.temperature == pytest.approx(0.4)
    assert settings.log_console is True
    assert settings.log_file is None


@pytest.mark.parametrize(
    ("cli", "env", "toml"),
    [
        ({}, {"OMNIAGENT_LOG_FILE": "logs/run.jsonl"}, None),
        ({"log_file": "logs/run.jsonl"}, {}, None),
        ({}, {}, '[defaults]\nlog_file = "logs/run.jsonl"\n'),
    ],
)
def test_persistent_log_requests_fail_with_actionable_config_error(
    tmp_path: Path, cli: dict[str, object], env: dict[str, str], toml: str | None
) -> None:
    config_path = None
    if toml is not None:
        config_path = tmp_path / "omniagent.toml"
        config_path.write_text(toml, encoding="utf-8")

    with pytest.raises(ConfigError, match="persistent log files are disabled"):
        resolve(cli, env=env, config_path=config_path, cwd=tmp_path)


def test_persistent_log_request_from_env_file_is_rejected(
    tmp_path: Path,
) -> None:
    (tmp_path / ".env").write_text(
        "OMNIAGENT_LOG_FILE=logs/run.jsonl\n", encoding="utf-8"
    )

    with pytest.raises(ConfigError, match="persistent log files are disabled"):
        resolve(env={}, cwd=tmp_path)


def test_persistent_log_request_from_profile_is_rejected(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "omniagent.toml"
    config_path.write_text(
        '[profile.demo]\nlog_file = "logs/run.jsonl"\n', encoding="utf-8"
    )

    with pytest.raises(ConfigError, match="persistent log files are disabled"):
        resolve(profile="demo", env={}, config_path=config_path, cwd=tmp_path)


def test_print_config_rejects_a_cli_log_file_before_rendering(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli_main(["--print-config", "--log-file", "logs/run.jsonl"]) == 2
    assert "persistent log files are disabled" in capsys.readouterr().out


def test_the_agent_config_carries_the_resolved_values(project: Path) -> None:
    settings, _ = settings_at(project, profile="demo", cli={"max_retries": 7})
    agent_config = settings.agent_config()

    assert agent_config.model == "from-profile"
    assert agent_config.max_steps == 4
    assert agent_config.max_retries == 7
    assert agent_config.temperature == pytest.approx(0.0)


def test_the_workspace_defaults_to_the_current_directory(tmp_path: Path) -> None:
    settings, _ = settings_at(tmp_path)

    assert settings.workspace == Path.cwd()


# --------------------------------------------------------------------------- #
# reporting
# --------------------------------------------------------------------------- #


def test_the_rendered_table_never_shows_the_api_key(tmp_path: Path) -> None:
    settings, sources = settings_at(tmp_path, env={"OMNIAGENT_API_KEY": "sk-do-not-print"})
    rendered = render(settings, sources)

    assert "sk-do-not-print" not in rendered
    assert "***redacted***" in rendered


def test_the_rendered_table_covers_every_setting(tmp_path: Path) -> None:
    settings, sources = settings_at(tmp_path)
    rendered = render(settings, sources)

    for field in Settings.model_fields:
        assert field in rendered


def test_the_rendered_table_names_each_source(project: Path) -> None:
    # Override a field each layer owns, leaving max_steps to [defaults] and
    # several others to the built-ins, so every source appears exactly once.
    settings, sources = settings_at(
        project, profile="demo", cli={"timeout": 60.0}, env={"OMNIAGENT_LOG_LEVEL": "DEBUG"}
    )
    rendered = render(settings, sources)

    assert sources["max_steps"] == "file:defaults"
    assert "command line" in rendered
    assert "environment" in rendered
    assert "profile:demo" in rendered
    assert "file:defaults" in rendered
    assert "built-in" in rendered


# --------------------------------------------------------------------------- #
# the three defaults (brief 21, ported from brief 16)
# --------------------------------------------------------------------------- #


def test_the_default_model_is_the_code_default_and_says_it_is_built_in(tmp_path: Path) -> None:
    settings, sources = settings_at(tmp_path)

    assert settings.model == DEFAULT_MODEL
    assert sources["model"] == "built-in"


def test_a_named_model_reports_the_layer_that_named_it(project: Path) -> None:
    """A recorder must be able to ask "named, or defaulted?" and get a true answer."""
    _, from_cli = settings_at(project, cli={"model": "x:1b"})
    _, from_env = settings_at(project, env={"OMNIAGENT_MODEL": "y:1b"})
    _, from_file = settings_at(project)

    assert from_cli["model"] == "command line"
    assert from_env["model"] == "environment"
    assert from_file["model"] == "file:defaults"


def test_model_help_describes_the_code_default(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main.parse_args(["--help"])

    assert caught.value.code == 0
    assert f"(default: {DEFAULT_MODEL})" in capsys.readouterr().out


def test_retry_layers_are_visible_and_independent(project: Path) -> None:
    settings, sources = settings_at(project, cli={"max_retries": 7})
    agent_config = settings.agent_config()

    assert settings.max_retries == 7
    assert sources["max_retries"] == "command line"
    assert settings.client_max_retries == 0
    assert sources["client_max_retries"] == "built-in"
    assert agent_config.max_retries == 7
    assert agent_config.client_max_retries == 0


def test_the_http_retry_layer_is_fixed_at_zero(project: Path) -> None:
    with pytest.raises(ConfigError, match="client_max_retries"):
        settings_at(project, cli={"client_max_retries": 1})


def test_the_sdk_client_is_built_with_the_http_retry_layer_off() -> None:
    client = build_openai_client(AgentConfig(max_retries=5))

    assert client.max_retries == AgentConfig().client_max_retries == 0


def test_agent_config_is_quiet_by_default_on_its_own() -> None:
    """Read straight off ``AgentConfig``, not through ``Settings.agent_config()``,
    which copies ``Settings.verbose`` over it and so hides this default."""
    assert AgentConfig().verbose is False


def test_settings_are_quiet_by_default(tmp_path: Path) -> None:
    settings, sources = settings_at(tmp_path)

    assert settings.verbose is False
    assert sources["verbose"] == "built-in"
    assert settings.agent_config().verbose is False


def test_verbose_cli_flags_override_the_default() -> None:
    assert main.cli_settings(main.parse_args([])).get("verbose") is None
    assert main.cli_settings(main.parse_args(["--verbose"]))["verbose"] is True
    assert main.cli_settings(main.parse_args(["--quiet"]))["verbose"] is False


def test_verbose_and_quiet_cannot_be_used_together(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as caught:
        main.parse_args(["--verbose", "--quiet"])

    assert caught.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


#: Nesting a few thousand deep overflows tomllib's recursive-descent reader. Both shapes stay
#: small files; no size cap applies before the read, and none is needed for the depth.
DEEP_TOML = {
    "nested-arrays": CONFIG + "deep = " + "[" * 3000 + "]" * 3000 + "\n",
    "nested-inline-tables": CONFIG + "deep = " + "{a=" * 3000 + "1" + "}" * 3000 + "\n",
}
DEEP_TOML_SHAPE = pytest.mark.parametrize("shape", list(DEEP_TOML))


@DEEP_TOML_SHAPE
def test_each_deep_toml_shape_overflows_the_reader_at_its_own_call(shape: str) -> None:
    """Without this, the refusals below could pass because nothing ever overflowed."""
    with pytest.raises(RecursionError) as caught:
        tomllib.loads(DEEP_TOML[shape])

    assert "loads" in [frame.name for frame in traceback.extract_tb(caught.value.__traceback__)]


@DEEP_TOML_SHAPE
def test_a_config_file_nested_too_deeply_is_refused_with_a_fixed_message(
    tmp_path: Path, shape: str
) -> None:
    path = tmp_path / "deep.toml"
    path.write_text(DEEP_TOML[shape], encoding="utf-8")

    with pytest.raises(ConfigError) as refused:
        settings_at(tmp_path, config_path=path)

    assert str(refused.value) == f"{path} cannot be read: nesting is too deep"
    assert "RecursionError" not in str(refused.value)


@DEEP_TOML_SHAPE
def test_the_program_prints_a_clean_message_for_a_discovered_config_file_nested_too_deeply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    shape: str,
) -> None:
    """The file is found in the working directory, so a repository the user opened can
    carry it. Before the fix the program died with a traceback thousands of lines long."""
    (tmp_path / DEFAULT_CONFIG_NAME).write_text(DEEP_TOML[shape], encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert cli_main(["--print-config"]) == 2

    captured = capsys.readouterr()
    assert "cannot be read: nesting is too deep" in captured.out
    assert "RecursionError" not in captured.out + captured.err
