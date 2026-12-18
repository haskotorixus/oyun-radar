"""Twitch collector (Helix API): top games and their live viewers and channels.

One run:
1. Get an app access token (client credentials flow).
2. GET /helix/games/top: the most watched categories right now (names only, no counts).
3. All languages: for each top category, page through GET /helix/streams?game_id=... and add up
   viewers and channels. At most `max_pages` pages of 100 streams are read per category, so for
   big games the totals are a lower bound; `pages_fetched` shows how deep we went.
4. Each single language ("tr"): page through every live stream in that language
   (GET /helix/streams?language=tr) and group the streams by category. This also finds
   categories that are popular in that language but not in the global top list.
5. GET /helix/games for the categories found in step 4 that are not in the top list
   (their names and IGDB ids).
6. Save games and measurements to SQLite in one transaction.
"""

import logging
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx

from radar import db
from radar.config import require_env
from radar.http import make_client, request_with_retry, seconds_until_epoch

log = logging.getLogger(__name__)

TOKEN_URL = "https://id.twitch.tv/oauth2/token"
API_BASE = "https://api.twitch.tv/helix"
# IGDB is Twitch's game database; it takes the same Client ID and app token.
IGDB_BASE = "https://api.igdb.com/v4"

# Most items one request may return or ask for (API maximum for /games/top, /streams, /games).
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
class GameInfo:
    twitch_game_id: str
    name: str
    igdb_id: int | None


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
    pages_fetched: int  # pages that held streams
    truncated: bool  # True when the page limit stopped us before the end of the list


@dataclass(frozen=True)
class LanguageScan:
    """Every live stream in one language, grouped by category (keys are Twitch game ids)."""

    language: str
    viewers: dict[str, int]
    channels: dict[str, int]
    game_names: dict[str, str]  # as shown on the streams
    uncategorized_streams: int  # streams with no category set; not counted for any game
    pages_fetched: int  # pages that held streams
    truncated: bool  # True when the page limit stopped the scan early


@dataclass(frozen=True)
class CollectResult:
    collected_at: str
    games: int  # categories stored (top list + those found only by language scans)
    rows_written: int
    max_pages: int  # per game, all-languages measurement
    max_scan_pages: int  # per language scan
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
        """GET a Helix endpoint (e.g. "/streams") and return the JSON body.

        A list value (e.g. {"id": ["1", "2"]}) is sent as a repeated parameter.
        """
        response = self._authorized("GET", API_BASE + path, params=params)
        self._respect_rate_limit(response)
        return response.json()

    def igdb(self, endpoint: str, query: str) -> list[dict[str, Any]]:
        """POST an IGDB query (Apicalypse text, e.g. "fields uid; where game = 1;") and
        return the result list. `endpoint` is e.g. "external_games"."""
        response = self._authorized("POST", f"{IGDB_BASE}/{endpoint}", content=query.encode())
        return response.json()

    def _authorized(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Send a request with the app token; get a token first, and a new one after a 401."""
        if self._token is None:
            self._token = self._fetch_token()
        response = self._send(method, url, **kwargs)
        if response.status_code == 401:
            # App tokens expire and come without a refresh token: ask for a new one, once.
            log.info("Twitch token was rejected; requesting a new one")
            self._token = self._fetch_token()
            response = self._send(method, url, **kwargs)
        response.raise_for_status()
        return response

    def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        self.requests_sent += 1
        return request_with_retry(
            self._http,
            method,
            url,
            headers={
                "Client-Id": self._credentials.client_id,
                "Authorization": f"Bearer {self._token}",
            },
            max_retries=self._max_retries,
            sleep=self._sleep,
            **kwargs,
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


# --- Fetching ------------------------------------------------------------------------------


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


def fetch_games(client: TwitchClient, game_ids: list[str]) -> dict[str, GameInfo]:
    """Names and IGDB ids for the given categories, asking for 100 at a time.

    Twitch silently leaves out ids it does not know, so the result may be smaller.
    """
    return {g.twitch_game_id: g for g in _lookup_games(client, "id", game_ids)}


def fetch_games_by_name(client: TwitchClient, names: list[str]) -> list[GameInfo]:
    """Look categories up by title, 100 at a time.

    Twitch ignores case but otherwise wants the exact title, leaves out names it does not
    know, and does not say which name a result belongs to. It can also return a category
    whose title differs from the one asked for, so callers should check the names.
    """
    return _lookup_games(client, "name", names)


def search_categories(client: TwitchClient, query: str, first: int = 20) -> list[tuple[str, str]]:
    """(id, name) of categories whose title words start like the query (GET /search/categories).

    Loose by design ("Raft" also finds "Raftcraft"); the results carry no IGDB id.
    """
    body = client.get("/search/categories", {"query": query, "first": first})
    return [(item["id"], item["name"]) for item in body.get("data", [])]


def _lookup_games(client: TwitchClient, param: str, values: list[str]) -> list[GameInfo]:
    found: list[GameInfo] = []
    for start in range(0, len(values), PAGE_SIZE):
        body = client.get("/games", {param: values[start : start + PAGE_SIZE]})
        for item in body.get("data", []):
            found.append(
                GameInfo(
                    twitch_game_id=item["id"],
                    name=item["name"],
                    igdb_id=parse_igdb_id(item.get("igdb_id")),
                )
            )
    return found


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
    one extra request that comes back empty. Empty pages are not counted in `pages_fetched`.
    """
    params: dict[str, Any] = {"game_id": game_id, "first": PAGE_SIZE}
    if language != ALL_LANGUAGES:
        params["language"] = language

    seen_ids: set[str] = set()
    viewers = 0
    pages_with_streams = 0
    more = False
    for data, more in _stream_pages(client, params, max_pages):
        if data:
            pages_with_streams += 1
        for stream in data:
            # Twitch warns that paging can return the same stream twice; count it once.
            if stream["id"] in seen_ids:
                continue
            seen_ids.add(stream["id"])
            viewers += int(stream.get("viewer_count") or 0)
    return StreamTotals(
        viewers=viewers,
        channels=len(seen_ids),
        pages_fetched=pages_with_streams,
        truncated=more,
    )


def scan_language(client: TwitchClient, language: str, max_pages: int) -> LanguageScan:
    """Read every live stream in one language and add them up per category."""
    params: dict[str, Any] = {"language": language, "first": PAGE_SIZE}

    seen_ids: set[str] = set()
    viewers: dict[str, int] = defaultdict(int)
    channels: dict[str, int] = defaultdict(int)
    game_names: dict[str, str] = {}
    uncategorized = 0
    pages_with_streams = 0
    more = False
    for data, more in _stream_pages(client, params, max_pages):
        if data:
            pages_with_streams += 1
        for stream in data:
            if stream["id"] in seen_ids:
                continue
            seen_ids.add(stream["id"])
            game_id = stream.get("game_id") or ""
            if not game_id:  # the streamer set no category
                uncategorized += 1
                continue
            viewers[game_id] += int(stream.get("viewer_count") or 0)
            channels[game_id] += 1
            game_names.setdefault(game_id, stream.get("game_name") or "")
    return LanguageScan(
        language=language,
        viewers=dict(viewers),
        channels=dict(channels),
        game_names=game_names,
        uncategorized_streams=uncategorized,
        pages_fetched=pages_with_streams,
        truncated=more,
    )


def _stream_pages(
    client: TwitchClient, params: dict[str, Any], max_pages: int
) -> Iterator[tuple[list[dict[str, Any]], bool]]:
    """Yield (streams, more) for each page of /streams, following cursors.

    The list ends when a response has no cursor. Twitch notes that a page near the end can be
    empty and still carry a cursor, so an empty page alone does not stop the loop.
    `more` is True after the last page we read if the list went on beyond `max_pages`.
    """
    requests = 0
    more = True
    while more and requests < max_pages:
        body = client.get("/streams", params)
        requests += 1
        cursor = body.get("pagination", {}).get("cursor")
        more = bool(cursor)
        if more:
            params["after"] = cursor
        yield body.get("data", []), more


# --- Turning measurements into rows --------------------------------------------------------


def rows_for_all_languages(
    games: list[TopGame], totals: dict[str, StreamTotals], collected_at: str
) -> list[db.TwitchSnapshotRow]:
    """One row per top game. Rank = Twitch's own order (not distorted by our page limit)."""
    return [
        db.TwitchSnapshotRow(
            collected_at=collected_at,
            twitch_game_id=game.twitch_game_id,
            language=ALL_LANGUAGES,
            viewers=totals[game.twitch_game_id].viewers,
            channels=totals[game.twitch_game_id].channels,
            rank=game.rank,
            pages_fetched=totals[game.twitch_game_id].pages_fetched,
        )
        for game in games
    ]


def rows_for_language_scan(
    games: list[TopGame], scan: LanguageScan, collected_at: str
) -> list[db.TwitchSnapshotRow]:
    """One row per top game (0 when nobody streams it in this language) and one per category
    found only in this language.

    Rank = order by viewers in this language; a category with no live streams gets NULL.
    `pages_fetched` is the page count of the whole language scan.
    """
    ranks = rank_by_viewers(scan)
    top_ids = [g.twitch_game_id for g in games]
    top_set = set(top_ids)
    found_only_here = sorted((gid for gid in ranks if gid not in top_set), key=ranks.get)
    return [
        db.TwitchSnapshotRow(
            collected_at=collected_at,
            twitch_game_id=game_id,
            language=scan.language,
            viewers=scan.viewers.get(game_id, 0),
            channels=scan.channels.get(game_id, 0),
            rank=ranks.get(game_id),
            pages_fetched=scan.pages_fetched,
        )
        for game_id in top_ids + found_only_here
    ]


def rank_by_viewers(scan: LanguageScan) -> dict[str, int]:
    """Rank 1..n by viewers (then channels, then game id so the order is always the same)."""
    ordered = sorted(
        scan.channels, key=lambda gid: (-scan.viewers[gid], -scan.channels[gid], gid)
    )
    return {game_id: position for position, game_id in enumerate(ordered, start=1)}


# --- One run -------------------------------------------------------------------------------


def collect(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    credentials: Credentials,
    *,
    max_pages: int | None = None,
    http_client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> CollectResult:
    """Measure Twitch in every configured language and save the result.

    `max_pages` overrides `max_stream_pages_per_game` from config.toml for this run only.
    Everything is fetched first and written in one transaction, so a failure part-way
    leaves the database unchanged.
    """
    settings = config["twitch"]
    pages = max_pages if max_pages is not None else settings["max_stream_pages_per_game"]
    scan_pages = settings["max_pages_per_language_scan"]
    languages = list(settings["languages"])
    non_games = {name.casefold() for name in config["non_game_categories"]["names"]}
    collected_at = db.utc_now()

    snapshot_rows: list[db.TwitchSnapshotRow] = []
    # Categories found only by a language scan: id -> name as shown on the streams.
    extra_names: dict[str, str] = {}

    own_http_client = http_client is None
    if http_client is None:
        http_client = make_client(config)
    try:
        client = TwitchClient(
            http_client, credentials, max_retries=config["http"]["max_retries"], sleep=sleep
        )
        games = fetch_top_games(client, settings["top_games"])
        top_ids = {g.twitch_game_id for g in games}

        if ALL_LANGUAGES in languages:
            log.info(
                "Twitch all languages: measuring %d top games, up to %d page(s) each",
                len(games), pages,
            )
            totals: dict[str, StreamTotals] = {}
            for done, game in enumerate(games, start=1):
                totals[game.twitch_game_id] = sum_streams(
                    client, game.twitch_game_id, ALL_LANGUAGES, pages
                )
                if done % 20 == 0 or done == len(games):
                    log.info(
                        "Twitch all languages: %d/%d games measured (%d requests so far)",
                        done, len(games), client.requests_sent,
                    )
            snapshot_rows += rows_for_all_languages(games, totals, collected_at)

        for language in languages:
            if language == ALL_LANGUAGES:
                continue
            scan = scan_language(client, language, scan_pages)
            new_here = [gid for gid in scan.channels if gid not in top_ids]
            log.info(
                "Twitch %s: %d live streams in %d categories (%d outside the top list, "
                "%d streams without a category), %d page(s)",
                language, sum(scan.channels.values()), len(scan.channels), len(new_here),
                scan.uncategorized_streams, scan.pages_fetched,
            )
            if scan.truncated:
                log.warning(
                    "Twitch %s: page limit (%d) reached; the smallest streams were not counted. "
                    "Raise max_pages_per_language_scan in config.toml.",
                    language, scan_pages,
                )
            snapshot_rows += rows_for_language_scan(games, scan, collected_at)
            for game_id in new_here:
                extra_names.setdefault(game_id, scan.game_names.get(game_id, ""))

        extra_info = fetch_games(client, sorted(extra_names)) if extra_names else {}
    finally:
        if own_http_client:
            http_client.close()

    game_rows = [GameInfo(g.twitch_game_id, g.name, g.igdb_id) for g in games]
    for game_id, stream_name in extra_names.items():
        # If Twitch does not return the category, keep the name seen on the streams.
        game_rows.append(extra_info.get(game_id) or GameInfo(game_id, stream_name, None))

    with conn:  # one transaction: all of this run's Twitch data, or none of it
        db.upsert_twitch_games(
            conn,
            [
                db.TwitchGameRow(
                    twitch_game_id=g.twitch_game_id,
                    name=g.name,
                    igdb_id=g.igdb_id,
                    is_game=g.name.casefold() not in non_games,
                )
                for g in game_rows
            ],
            collected_at,
        )
        written = db.insert_twitch_snapshots(conn, snapshot_rows)

    return CollectResult(
        collected_at=collected_at,
        games=len(game_rows),
        rows_written=written,
        max_pages=pages,
        max_scan_pages=scan_pages,
        requests_sent=client.requests_sent,
    )
