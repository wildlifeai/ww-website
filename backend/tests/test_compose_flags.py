# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Every feature flag reaches the API container that docker compose starts (issue 435).

Compose gives the ``api`` service only the variables its ``environment`` names, so a flag that
is not named there stays at its default in the container, whatever the root ``.env`` says. The
compose files are read as YAML; Docker is not needed.
"""

import re
from pathlib import Path

import yaml

from app.config import Settings

ROOT = Path(__file__).resolve().parents[2]
# In the order AGENTS.md passes them: a later file's entry replaces an earlier one's.
COMPOSE_FILES = ("docker-compose.yml", "docker-compose.dev.yml")
FLAGS = sorted(name for name in Settings.model_fields if name.startswith("FF_"))
# ${NAME}, ${NAME:-default} or ${NAME-default}: the value comes from the shell or the root .env.
FROM_ENV = re.compile(r"\$\{(\w+)(:?-[^}]*)?\}")


def _api_environment(path: Path) -> dict[str, str]:
    """The api service's ``environment`` in one compose file, as name: value, list or map form.

    A bare name passes the variable through, so it reads as ``${NAME}``.
    """
    services = yaml.safe_load(path.read_text(encoding="utf-8")).get("services") or {}
    env = (services.get("api") or {}).get("environment") or {}
    if isinstance(env, dict):
        return {str(k): f"${{{k}}}" if v is None else str(v) for k, v in env.items()}
    out: dict[str, str] = {}
    for item in env:
        name, sep, value = str(item).partition("=")
        out[name] = value if sep else f"${{{name}}}"
    return out


def _merged_environment() -> dict[str, str]:
    merged: dict[str, str] = {}
    for name in COMPOSE_FILES:
        merged.update(_api_environment(ROOT / name))
    return merged


def _source(value: str) -> str:
    """The variable a compose value is read from, or "" for a fixed value."""
    found = FROM_ENV.fullmatch(value)
    return found.group(1) if found else ""


def test_the_flags_are_read_from_config():
    assert "FF_SPECIESNET_ENABLED" in FLAGS
    assert all(name.startswith("FF_") for name in FLAGS)


def test_every_flag_is_named_in_the_api_environment():
    env = _merged_environment()
    missing = [flag for flag in FLAGS if flag not in env]
    assert not missing, f"Add each to the api service's environment in docker-compose.yml as FLAG=${{FLAG:-default}}: {missing}"


def test_every_flag_takes_its_value_from_the_env_file():
    env = _merged_environment()
    pinned = [f"{flag}={env[flag]}" for flag in FLAGS if flag in env and _source(env[flag]) != flag]
    assert not pinned, f"Compose sets these itself, so .env cannot change them; use FLAG=${{FLAG:-default}}: {pinned}"


def test_source_reads_only_the_variable_itself():
    assert _source("${FF_X}") == "FF_X"
    assert _source("${FF_X:-false}") == "FF_X"
    assert _source("${FF_X-true}") == "FF_X"
    assert _source("true") == ""
    assert _source("${FF_X:-false} ") == ""
    assert _source("x${FF_X}") == ""
