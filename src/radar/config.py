"""Loads settings from config.toml, secrets from .env, and resolves project paths."""

import os
import tomllib
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

# src/radar/config.py -> src/radar -> src -> project root.
# Computed from this file's location so paths are correct even when Task Scheduler
# starts the program from another working directory.
PROJECT_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.toml"
ENV_PATH = PROJECT_ROOT / ".env"


class MissingSecretError(RuntimeError):
    """A required key is missing from .env and from the environment."""


def require_env(name: str) -> str:
    """Return a secret from .env (or the real environment).

    Variables already set in the environment win over .env. If the value is missing or empty,
    the error names the variable but never shows any value.
    """
    load_dotenv(ENV_PATH)
    value = os.environ.get(name, "").strip()
    if not value:
        raise MissingSecretError(f"{name} is not set. Add it to .env (see .env.example).")
    return value


def load_config(path: Path | None = None) -> dict[str, Any]:
    """Read config.toml (or the given file) and return its contents as nested dicts."""
    config_path = path or DEFAULT_CONFIG_PATH
    with config_path.open("rb") as f:
        return tomllib.load(f)


def project_path(relative: str | Path) -> Path:
    """Turn a path from config.toml (relative to the project folder) into an absolute path."""
    p = Path(relative)
    return p if p.is_absolute() else PROJECT_ROOT / p
