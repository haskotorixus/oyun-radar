"""Loads settings from config.toml, secrets from .env, and finds the home folder.

The home folder holds config.toml, .env, data/ and logs/. It is the first of:
1. the folder named by the RADAR_HOME environment variable;
2. the project folder, when the program runs from a source checkout (the cloned repo);
3. %LOCALAPPDATA%\\OyunRadar, when it was installed as a command with `uv tool install`.

Paths are worked out from this file's location and the environment, never from the working
directory, so they are correct even when Task Scheduler starts the program from elsewhere.
"""

import os
import tomllib
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

HOME_ENV_VAR = "RADAR_HOME"
INSTALLED_HOME_NAME = "OyunRadar"

PACKAGE_DIR = Path(__file__).resolve().parent
# src/radar/config.py -> src/radar -> src -> project root (only real in a source checkout).
SOURCE_ROOT = PACKAGE_DIR.parents[1]
# A copy of the project's config.toml that ships inside the package, for installed commands.
DEFAULT_CONFIG_PATH = PACKAGE_DIR / "default_config.toml"


class MissingSecretError(RuntimeError):
    """A required key is missing from .env and from the environment."""


def is_source_checkout() -> bool:
    """True when this package runs from the cloned repo (not from an installed copy)."""
    return (SOURCE_ROOT / "pyproject.toml").is_file() and (SOURCE_ROOT / "src" / "radar").is_dir()


def installed_home() -> Path:
    """%LOCALAPPDATA%\\OyunRadar (the home folder of an installed command)."""
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return base / INSTALLED_HOME_NAME


def find_home() -> tuple[Path, str]:
    """The home folder and why it was chosen (for `radar status`)."""
    override = os.environ.get(HOME_ENV_VAR, "").strip()
    if override:
        return Path(override).expanduser().resolve(), f"set by {HOME_ENV_VAR}"
    if is_source_checkout():
        return SOURCE_ROOT, "the cloned repo"
    return installed_home(), "installed command"


def home() -> Path:
    """The folder that holds config.toml, .env, data/ and logs/ (see the module docstring)."""
    return find_home()[0]


def home_path(relative: str | Path) -> Path:
    """Turn a path from config.toml (relative to the home folder) into an absolute path."""
    p = Path(relative)
    return p if p.is_absolute() else home() / p


def env_path() -> Path:
    return home() / ".env"


def config_path() -> Path:
    return home() / "config.toml"


def require_env(name: str) -> str:
    """Return a secret from .env (or the real environment).

    Variables already set in the environment win over .env. If the value is missing or empty,
    the error names the variable but never shows any value.
    """
    load_dotenv(env_path())
    value = os.environ.get(name, "").strip()
    if not value:
        raise MissingSecretError(f"{name} is not set. Add it to .env (see .env.example).")
    return value


def load_config(path: Path | None = None) -> dict[str, Any]:
    """Read config.toml and return its contents as nested dicts.

    Without a path: the home folder's config.toml, or the copy shipped in the package when the
    home folder has none yet (an installed command before `radar setup`).
    """
    if path is None:
        path = config_path()
        if not path.is_file():
            path = DEFAULT_CONFIG_PATH
    with path.open("rb") as f:
        return tomllib.load(f)
