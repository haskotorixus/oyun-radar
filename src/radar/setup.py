"""`radar setup`: get a computer (or a new home folder) ready to collect.

1. Folders: creates the home folder with data/ and logs/, and copies the default config.toml
   into it when it has none.
2. Keys: asks for the Twitch and Kick keys, and (optional, for `radar complaints`) the language
   model's id and API key, and saves them in .env. Typing is hidden, Enter keeps a key that is
   already set, and no key is ever printed or logged.
3. Check: one small request each shows whether the keys work (the language model check is a
   free model lookup that uses no tokens).
4. Database: creates data/radar.db with its tables.
Then it explains `radar schedule on`, or runs it when the terminal is an administrator one.
"""

import getpass
import os
import re
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values, set_key

from radar import collect, config as radar_config, llm, schedule
from radar.http import make_client
from radar.sources import kick, twitch

# Keys are letters, digits and a few signs; this also keeps .env free of spaces and quotes.
KEY_PATTERN = re.compile(r"[A-Za-z0-9._~+/=-]+")
ENV_HEADER = "# Oyun Radar keys, written by `radar setup`. Never commit or share this file.\n"


def try_twitch(
    http_client: httpx.Client, client_id: str, secret: str, config: dict[str, Any]
) -> None:
    client = twitch.TwitchClient(http_client, twitch.Credentials(client_id, secret),
                                 max_retries=1, sleep=lambda _: None)
    client.get("/games/top", {"first": 1})


def try_kick(
    http_client: httpx.Client, client_id: str, secret: str, config: dict[str, Any]
) -> None:
    client = kick.KickClient(http_client, kick.Credentials(client_id, secret),
                             max_retries=1, sleep=lambda _: None)
    client.get(kick.LIVESTREAMS_URL, {"language_code": config["kick"]["language"], "limit": 1})


def try_llm(http_client: httpx.Client, model: str, api_key: str, config: dict[str, Any]) -> None:
    llm.LlmClient(http_client, api_key, max_retries=1, sleep=lambda _: None).check_model(model)


@dataclass(frozen=True)
class Platform:
    name: str
    id_var: str
    secret_var: str
    hint: str  # where the keys come from
    try_keys: Callable[[httpx.Client, str, str, dict[str, Any]], None]
    optional: bool = False  # setup succeeds without it


PLATFORMS = (
    Platform("Twitch", "TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET",
             "create an app at https://dev.twitch.tv/console (IGDB uses the same keys)",
             try_twitch),
    Platform("Kick", "KICK_CLIENT_ID", "KICK_CLIENT_SECRET",
             "create an app in Kick's developer settings (client credentials flow)", try_kick),
    Platform("Language model", llm.MODEL_VAR, llm.KEY_VAR,
             "optional, only `radar complaints run` needs it: the model id you chose and an "
             "API key from https://console.anthropic.com/settings/keys", try_llm, optional=True),
)
KEY_NAMES = tuple(name for p in PLATFORMS for name in (p.id_var, p.secret_var))


def read_hidden(prompt: str) -> str:
    """Hidden typing in a console; a plain line when input is piped (it is not shown then)."""
    if sys.stdin.isatty():
        return getpass.getpass(prompt)
    print(prompt, end="", flush=True)
    line = sys.stdin.readline()
    print()
    return line.strip()


def ask_key(name: str, is_set: bool, ask_secret: Callable[[str], str]) -> str | None:
    """A new value for one key, or None to keep it as it is."""
    hint = "set; Enter keeps it" if is_set else "not set; Enter skips it"
    for _ in range(3):
        value = ask_secret(f"  {name} ({hint}): ").strip()
        if not value:
            return None
        if KEY_PATTERN.fullmatch(value):
            return value
        print("  That does not look like a key (spaces, quotes and # are not allowed). Again:")
    print(f"  {name} left as it was.")
    return None


def save_keys(env_file: Path, ask_secret: Callable[[str], str]) -> int:
    """Ask for each key and write the new ones to .env. Returns how many changed."""
    current = dotenv_values(env_file) if env_file.is_file() else {}
    changed = 0
    for platform in PLATFORMS:
        print(f"  {platform.name}: {platform.hint}")
        for name in (platform.id_var, platform.secret_var):
            value = ask_key(name, bool(current.get(name)), ask_secret)
            if value is None or value == current.get(name):
                continue
            if not env_file.is_file():
                env_file.write_text(ENV_HEADER, encoding="utf-8")
            set_key(env_file, name, value, quote_mode="never")
            changed += 1
    return changed


def effective_keys(env_file: Path) -> dict[str, str]:
    """The keys the collector will use: the environment wins over .env (see config.py)."""
    from_file = dotenv_values(env_file) if env_file.is_file() else {}
    keys = {}
    for name in KEY_NAMES:
        from_env = os.environ.get(name, "").strip()
        if from_env:
            print(f"  note: {name} is also set in the environment, and that value wins over .env")
        keys[name] = from_env or (from_file.get(name) or "").strip()
    return keys


def check_platform(platform: Platform, keys: dict[str, str], config: dict[str, Any]) -> str:
    """'ok', or what went wrong, in one line that never contains a key."""
    client_id, secret = keys.get(platform.id_var), keys.get(platform.secret_var)
    if platform.optional and not client_id and not secret:
        return NOT_SET
    if not client_id or not secret:
        return f"not checked: {platform.id_var} and {platform.secret_var} are both needed"
    try:
        with make_client(config) as http_client:
            platform.try_keys(http_client, client_id, secret, config)
    except (twitch.TwitchAuthError, kick.KickAuthError, llm.LlmError) as exc:
        return f"rejected: {exc}"
    except httpx.HTTPError as exc:
        return f"could not be checked: {collect.describe_error(exc)}"
    return "ok"


NOT_SET = "not set (optional)"


def ask_yes(question: str, ask: Callable[[str], str]) -> bool:
    try:
        answer = ask(f"{question} [Y/n] ")
    except EOFError:  # input is piped and has ended: take that as no
        print()
        return False
    return answer.strip().lower() in ("", "y", "yes", "e", "evet")


def run_setup(
    *,
    ask_secret: Callable[[str], str] = read_hidden,
    ask: Callable[[str], str] = input,
    check: Callable[[Platform, dict[str, str], dict[str, Any]], str] = check_platform,
    admin: Callable[[], bool] = schedule.is_admin,
    turn_on_schedule: Callable[[Path], int] = schedule.schedule_on,
) -> int:
    """Exit code 0 when the keys work and the database is ready, else 1."""
    home, why = radar_config.find_home()
    print(f"Oyun Radar setup\nHome folder: {home} ({why})")

    print("\n1/4 Folders")
    home.mkdir(parents=True, exist_ok=True)
    config_file = radar_config.config_path()
    if config_file.is_file():
        print(f"  kept     {config_file}")
    else:
        shutil.copyfile(radar_config.DEFAULT_CONFIG_PATH, config_file)
        print(f"  created  {config_file} (default settings; edit it to change limits and names)")
    config = radar_config.load_config()
    for folder in (radar_config.home_path(config["paths"]["logs"]),
                   radar_config.home_path(config["paths"]["db"]).parent):
        print(f"  {'kept    ' if folder.is_dir() else 'created '} {folder}")
        folder.mkdir(parents=True, exist_ok=True)

    print("\n2/4 Keys (.env)\n  Typing is hidden. Keys are saved only in .env and never shown.")
    env_file = radar_config.env_path()
    changed = save_keys(env_file, ask_secret)
    print(f"  {changed} key(s) saved in {env_file}" if changed else "  .env not changed")

    print("\n3/4 Checking the keys (one small request each)")
    keys = effective_keys(env_file)
    results = {p.name: check(p, keys, config) for p in PLATFORMS}
    for name, result in results.items():
        print(f"  {name}: {result}")

    print("\n4/4 Database")
    conn = collect.open_database(config)
    conn.close()
    print(f"  ready    {radar_config.home_path(config['paths']['db'])}")

    print("\nNext\n  radar collect        collect now (the first full run takes about half an hour)")
    print("  radar status         see what ran and what runs next")
    if admin() and ask_yes("\nSwitch on the hourly task now?", ask):
        turn_on_schedule(home)
    else:
        print("  radar schedule on    collect every hour on its own "
              "(in a terminal started as administrator)")
    optional = {p.name for p in PLATFORMS if p.optional}
    return 0 if all(result == "ok" or (name in optional and result == NOT_SET)
                    for name, result in results.items()) else 1
