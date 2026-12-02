"""``timeout`` and ``retry_backoff`` must be finite (brief 62).

``gt=0`` and ``ge=0`` let infinity through: a request that never times out, or a retry backoff
that sleeps for ever. Every layer that can set them is checked: the two constructors, the
command line (``--timeout`` only; ``retry_backoff`` has no flag), the environment, ``.env`` and
the config file.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from agent import AgentConfig
from config import ConfigError, Settings, resolve
from main import cli_settings, parse_args

FIELDS = ["timeout", "retry_backoff"]
NOT_FINITE = ["inf", "-inf", "nan"]


@pytest.mark.parametrize("text", NOT_FINITE)
@pytest.mark.parametrize("field", FIELDS)
def test_neither_constructor_accepts_a_value_that_is_not_finite(field: str, text: str) -> None:
    for model in (AgentConfig, Settings):
        with pytest.raises(ValidationError):
            model.model_validate({field: float(text)})


@pytest.mark.parametrize("text", NOT_FINITE)
@pytest.mark.parametrize("field", FIELDS)
def test_the_environment_cannot_set_a_value_that_is_not_finite(
    tmp_path: Path, field: str, text: str
) -> None:
    env = {f"OMNIAGENT_{field.upper()}": text}

    with pytest.raises(ConfigError):
        resolve({}, env=env, cwd=tmp_path, use_env_file=False)


@pytest.mark.parametrize("text", NOT_FINITE)
@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize(
    ("name", "template"),
    [(".env", "OMNIAGENT_{upper}={text}\n"), ("omniagent.toml", "[defaults]\n{field} = {text}\n")],
)
def test_no_file_can_set_a_value_that_is_not_finite(
    tmp_path: Path, name: str, template: str, field: str, text: str
) -> None:
    content = template.format(upper=field.upper(), field=field, text=text)
    (tmp_path / name).write_text(content, encoding="utf-8")
    config_path = tmp_path / name if name.endswith(".toml") else None

    with pytest.raises(ConfigError):
        resolve({}, env={}, cwd=tmp_path, config_path=config_path)


@pytest.mark.parametrize("text", NOT_FINITE)
def test_the_timeout_flag_cannot_set_a_value_that_is_not_finite(tmp_path: Path, text: str) -> None:
    flag = cli_settings(parse_args([f"--timeout={text}"]))

    with pytest.raises(ConfigError):
        resolve(flag, env={}, cwd=tmp_path, use_env_file=False)


@pytest.mark.parametrize(
    ("field", "value", "accepted"),
    [
        ("timeout", 0.0, False),
        ("timeout", -1.0, False),
        ("timeout", 0.001, True),
        ("timeout", 1e9, True),
        ("retry_backoff", 0.0, True),
        ("retry_backoff", -1.0, False),
        ("retry_backoff", 1e9, True),
    ],
)
def test_the_finite_bounds_are_unchanged(field: str, value: float, accepted: bool) -> None:
    for model in (AgentConfig, Settings):
        if accepted:
            assert getattr(model.model_validate({field: value}), field) == value
        else:
            with pytest.raises(ValidationError):
                model.model_validate({field: value})
