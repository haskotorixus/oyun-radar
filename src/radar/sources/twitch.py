"""Twitch collector (Helix API): top games and their live viewers and channels.

One run:
1. Get an app access token (client credentials flow).
2. GET /helix/games/top: the most watched categories right now (names only, no counts).
3. For each category and language ("all" and "tr"), page through GET /helix/streams and add up
   viewers and channels. At most `max_pages` pages of 100 streams are read per category, so for
   big games the totals are a lower bound; `pages_fetched` shows how deep we went.
4. Save games and measurements to SQLite in one transaction.
"""

import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from radar import db
from radar.config import require_env
from radar.http import make_client, request_with_retry, seconds_until_epoch

log = logging.getLogger(__name__)

TOKEN_URL = "https://id.twitch.tv/oauth2/token"
API_BASE = "https://api.twitch.tv/helix"

# Most items one request may return (API maximum for /games/top and /streams).
PAGE_SIZE = 100
# Safety stop for /games/top paging, in case the API keeps sending cursors.
MAX_TOP_GAME_PAGES = 20
# When fewer rate-limit points than this are left, wait until the bucket refills.
RATELIMIT_MIN_REMAINING = 5
MAX_RATELIMIT_WAIT_SECONDS = 60.0

# Language value meaning "no language filter".
ALL_LANGUAGES = "all"


class TwitchAuthError(RuntimeError):
    """Twitch refused the app credentials from .env."""


@dataclass(frozen=True)
class Credentials:
    client_id: str
    # repr=False: printing or logging this object never shows the secret.
    client_secret: str = field(repr=False)

    @classmethod
    def from_env(cls) -> "Credentials":
        return cls(require_env("TWITCH_CLIENT_ID"), require_env("TWITCH_CLIENT_SECRET"))


@dataclass(frozen=True)
class TopGame:
    twitch_game_id: str
    name: str
    igdb_id: int | None
    rank: int  # position in /games/top, 1 = most watched


@dataclass(frozen=True)
class StreamTotals:
    viewers: int
    channels: int
    pages_fetched: int
    truncated: bool  # True when more pages existed than we read


@dataclass(frozen=True)
class CollectResult:
    collected_at: str
    games: int
    rows_written: int
    max_pages: int
    requests_sent: int


class TwitchClient:
    """Sends authenticated Helix requests and follows Twitch's rate-limit headers."""

    def __init__(
        self,
        http_client: httpx.Client,
        credentials: Credentials,
        *,
        max_retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._http = http_client
        self._credentials = credentials
        self._max_retries = max_retries
        self._sleep = sleep
        self._token: str | None = None  # kept in memory only, never written anywhere
        self.requests_sent = 0

    def get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        """GET a Helix endpoint (e.g. "/streams") and return the JSON body."""
        if self._token is None:
            self._token = self._fetch_token()
        response = self._send(path, params)
        if response.status_code == 401:
            # App tokens expire and come without a refresh token: ask for a new one, once.
            log.info("Twitch token was rejected; requesting a new one")
            self._token = self._fetch_token()
            response = self._send(path, params)
        response.raise_for_status()
        self._respect_rate_limit(response)
        return response.json()

    def _send(self, path: str, params: dict[str, Any]) -> httpx.Response:
        self.requests_sent += 1
        return request_with_retry(
            self._http,
            "GET",
            API_BASE + path,
            params=params,
            headers={
                "Client-Id": self._credentials.client_id,
                "Authorization": f"Bearer {self._token}",
            },
            max_retries=self._max_retries,
            sleep=self._sleep,
        )

    def _fetch_token(self) -> str:
        self.requests_sent += 1
        response = request_with_retry(
            self._http,
            "POST",
            TOKEN_URL,
            # Form body, not URL parameters, so the secret can never show up in a logged URL.
            data={
                "client_id": self._credentials.client_id,
                "client_secret": self._credentials.client_secret,
                "grant_type": "client_credentials",
            },
            max_retries=self._max_retries,
            sleep=self._sleep,
        )
        if response.status_code in (400, 401, 403):
            raise TwitchAuthError(
                f"Twitch rejected the app credentials (HTTP {response.status_code}). "
                "Check TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET in .env."
            )
        response.raise_for_status()
        return response.json()["access_token"]

    def _respect_rate_limit(self, response: httpx.Response) -> None:
        """Pause when the rate-limit bucket is nearly empty, until Twitch refills it."""
        remaining = response.headers.get("Ratelimit-Remaining", "")
        if not remaining.isdigit() or int(remaining) >= RATELIMIT_MIN_REMAINING:
            return
        wait = seconds_until_epoch(response.headers.get("Ratelimit-Reset"))
        if wait is None or wait <= 0:
            return
        wait = min(wait + 1.0, MAX_RATELIMIT_WAIT_SECONDS)
        log.info("Twitch rate limit nearly used up (%s left); waiting %.0f s", remaining, wait)
        self._sleep(wait)


def fetch_top_games(client: TwitchClient, count: int) -> list[TopGame]:
    """The `count` most watched categories right now, in Twitch's order."""
    games: list[TopGame] = []
    seen: set[str] = set()
    params: dict[str, Any] = {"first": PAGE_SIZE}
    for _ in range(MAX_TOP_GAME_PAGES):
        body = client.get("/games/top", params)
        for item in body.get("data", []):
            if len(games) == count:
                break
            if item["id"] in seen:  # paging can repeat an item when the order shifts
                continue
            seen.add(item["id"])
            games.append(
                TopGame(
                    twitch_game_id=item["id"],
                    name=item["name"],
                    igdb_id=parse_igdb_id(item.get("igdb_id")),
                    rank=len(games) + 1,
                )
            )
        cursor = body.get("pagination", {}).get("cursor")
        if len(games) == count or not cursor:
            break
        params["after"] = cursor
    return games


def parse_igdb_id(value: Any) -> int | None:
    """Twitch sends the IGDB id as text, and as "" when it does not know it."""
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def sum_streams(
    client: TwitchClient, game_id: str, language: str, max_pages: int
) -> StreamTotals:
    """Add up viewers and channels of one game's live streams, reading at most `max_pages`.

    Twitch also sends a cursor with the last page, so the end of the list is often found by
    one extra request that comes back empty. That empty page is not counted in
    `pages_fetched`: it counts only pages that held streams.
    """
    params: dict[str, Any] = {"game_id": game_id, "first": PAGE_SIZE}
    if language != ALL_LANGUAGES:
        params["language"] = language

    seen_ids: set[str] = set()
    viewers = 0
    requests = 0
    pages_with_streams = 0
    more = True
    while more and requests < max_pages:
        body = client.get("/streams", params)
        requests += 1
        data = body.get("data", [])
        if data:
            pages_with_streams += 1
        for stream in data:
            # Twitch warns that paging can return the same stream twice; count it once.
            if stream["id"] in seen_ids:
                continue
            seen_ids.add(stream["id"])
            viewers += int(stream.get("viewer_count") or 0)
        # A page may hold fewer than 100 streams and still have more after it (Twitch hides
        # some streams), so only a missing cursor or an empty page means "the end".
        cursor = body.get("pagination", {}).get("cursor")
        more = bool(cursor) and bool(data)
        if more:
            params["after"] = cursor
    return StreamTotals(
        viewers=viewers,
        channels=len(seen_ids),
        pages_fetched=pages_with_streams,
        truncated=more,
    )


def build_snapshot_rows(
    games: list[TopGame],
    totals: dict[tuple[str, str], StreamTotals],
    languages: list[str],
    collected_at: str,
) -> list[db.TwitchSnapshotRow]:
    """Turn measurements into table rows and give each language its own rank.

    "all": Twitch's own order from /games/top (not distorted by our page limit).
    Other languages: ordered by the viewers we measured in that language; a category with no
    live streams in that language gets rank NULL.
    """
    rows = []
    for language in languages:
        if language == ALL_LANGUAGES:
            ranks = {g.twitch_game_id: g.rank for g in games}
        else:
            ranks = rank_by_viewers(games, totals, language)
        for game in games:
            t = totals[(game.twitch_game_id, language)]
            rows.append(
                db.TwitchSnapshotRow(
                    collected_at=collected_at,
                    twitch_game_id=game.twitch_game_id,
                    language=language,
                    viewers=t.viewers,
                    channels=t.channels,
                    rank=ranks.get(game.twitch_game_id),
                    pages_fetched=t.pages_fetched,
                )
            )
    return rows


def rank_by_viewers(
    games: list[TopGame], totals: dict[tuple[str, str], StreamTotals], language: str
) -> dict[str, int]:
    """Rank 1..n by viewers (then channels, then Twitch's order); skip games with no streams."""
    live = [g for g in games if totals[(g.twitch_game_id, language)].channels > 0]
    live.sort(
        key=lambda g: (
            -totals[(g.twitch_game_id, language)].viewers,
            -totals[(g.twitch_game_id, language)].channels,
            g.rank,
        )
    )
    return {g.twitch_game_id: position for position, g in enumerate(live, start=1)}


def collect(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    credentials: Credentials,
    *,
    max_pages: int | None = None,
    http_client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> CollectResult:
    """Measure the top Twitch games in every configured language and save the result.

    `max_pages` overrides `max_stream_pages_per_game` from config.toml for this run only.
    Everything is fetched first and written in one transaction, so a failure part-way
    leaves the database unchanged.
    """
    settings = config["twitch"]
    pages = max_pages if max_pages is not None else settings["max_stream_pages_per_game"]
    languages = list(settings["languages"])
    non_games = {name.casefold() for name in config["non_game_categories"]["names"]}
    collected_at = db.utc_now()

    own_http_client = http_client is None
    if http_client is None:
        http_client = make_client(config)
    try:
        client = TwitchClient(
            http_client, credentials, max_retries=config["http"]["max_retries"], sleep=sleep
        )
        games = fetch_top_games(client, settings["top_games"])
        log.info(
            "Twitch: %d top games; languages %s; up to %d page(s) per game and language",
            len(games), ", ".join(languages), pages,
        )
        totals: dict[tuple[str, str], StreamTotals] = {}
        for done, game in enumerate(games, start=1):
            for language in languages:
                totals[(game.twitch_game_id, language)] = sum_streams(
                    client, game.twitch_game_id, language, pages
                )
            if done % 10 == 0 or done == len(games):
                log.info(
                    "Twitch: %d/%d games measured (%d requests so far)",
                    done, len(games), client.requests_sent,
                )
    finally:
        if own_http_client:
            http_client.close()

    game_rows = [
        db.TwitchGameRow(
            twitch_game_id=g.twitch_game_id,
            name=g.name,
            igdb_id=g.igdb_id,
            is_game=g.name.casefold() not in non_games,
        )
        for g in games
    ]
    snapshot_rows = build_snapshot_rows(games, totals, languages, collected_at)

    with conn:  # one transaction: all of this run's Twitch data, or none of it
        db.upsert_twitch_games(conn, game_rows, collected_at)
        written = db.insert_twitch_snapshots(conn, snapshot_rows)

    return CollectResult(
        collected_at=collected_at,
        games=len(games),
        rows_written=written,
        max_pages=pages,
        requests_sent=client.requests_sent,
    )
