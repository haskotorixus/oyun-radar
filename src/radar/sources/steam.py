"""Steam current player counts, from the public Steam Web API.

GET https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/?appid=...
needs no key. Steam's documentation lists only the `appid` parameter, not the answer, so the
following is what the live API returns:
- known app: HTTP 200, {"response": {"player_count": 1234, "result": 1}}
- app id Steam does not know: HTTP 404, {"response": {"result": 42}}
Apps without a count are skipped and logged. Any other failure (after the shared retries for
429 and 5xx) stops the run, and nothing is written.

Which apps: the steam_appid of every game (is_game = 1), plus [steam_extra_apps] in
config.toml for games with a second live Steam app (e.g. GTA V Legacy and Enhanced).
Steam publishes no rate limit for this call; requests are kept players_request_interval_seconds
apart. All rows of one run share one collected_at and are written in one transaction.
"""

import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from radar import db
from radar.http import make_client, request_with_retry

log = logging.getLogger(__name__)

PLAYERS_URL = "https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/"
RESULT_OK = 1


def extra_appids(config: dict[str, Any]) -> list[int]:
    """All app ids listed in [steam_extra_apps] in config.toml."""
    return [int(appid) for ids in config.get("steam_extra_apps", {}).values() for appid in ids]


def fetch_current_players(
    http_client: httpx.Client,
    appid: int,
    *,
    max_retries: int = 3,
    sleep: Callable[[float], None] = time.sleep,
) -> int | None:
    """Players in one Steam app right now, or None if Steam has no count for it."""
    response = request_with_retry(
        http_client, "GET", PLAYERS_URL, params={"appid": appid},
        max_retries=max_retries, sleep=sleep,
    )
    if response.status_code == 404:  # Steam does not know this app id
        return None
    response.raise_for_status()
    body = response.json().get("response", {})
    if body.get("result") != RESULT_OK or "player_count" not in body:
        return None
    return int(body["player_count"])


@dataclass(frozen=True)
class CollectResult:
    collected_at: str
    apps: int  # app ids asked for
    rows_written: int
    missing: list[int]  # app ids Steam gave no count for
    requests_sent: int


def collect(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    *,
    http_client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> CollectResult:
    """Measure current players of every game's Steam app and save one snapshot."""
    interval = float(config["steam"]["players_request_interval_seconds"])
    max_retries = config["http"]["max_retries"]
    appids = sorted(set(db.steam_appids_of_games(conn)) | set(extra_appids(config)))
    collected_at = db.utc_now()
    log.info("Steam: measuring current players of %d apps", len(appids))

    own_http_client = http_client is None
    if http_client is None:
        http_client = make_client(config)
    counts: dict[int, int] = {}
    missing: list[int] = []
    try:
        for number, appid in enumerate(appids):
            if number:
                sleep(interval)
            players = fetch_current_players(
                http_client, appid, max_retries=max_retries, sleep=sleep
            )
            if players is None:
                missing.append(appid)
            else:
                counts[appid] = players
            if (number + 1) % 50 == 0:
                log.info("Steam: %d of %d apps done", number + 1, len(appids))
    finally:
        if own_http_client:
            http_client.close()

    rows = [db.SteamSnapshotRow(collected_at, appid, n) for appid, n in counts.items()]
    with conn:  # one transaction: the whole snapshot or nothing
        written = db.insert_steam_snapshots(conn, rows)

    if missing:
        log.warning("Steam has no player count for app ids: %s", ", ".join(map(str, missing)))
    log.info("Steam snapshot %s: %d rows written", collected_at, written)
    return CollectResult(
        collected_at=collected_at,
        apps=len(appids),
        rows_written=written,
        missing=missing,
        requests_sent=len(appids),
    )
