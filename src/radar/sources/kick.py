"""Kick collector (official public API v2): live viewers and channels per category.

One run:
1. Get an app access token (client credentials flow) from Kick's OAuth server.
2. Page through every live stream in one language (GET /public/v2/livestreams?language_code=tr,
   up to 1000 streams per page) and group the streams by category.
3. Save categories (to `games`) and measurements (to `kick_snapshots`) in one transaction.

Kick publishes no rate limit, so requests are spaced at least `request_interval_seconds` apart.
Only the official public API is used.
"""

import logging
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from radar import db
from radar.config import require_env
from radar.http import make_client, request_with_retry

log = logging.getLogger(__name__)

TOKEN_URL = "https://id.kick.com/oauth/token"
LIVESTREAMS_URL = "https://api.kick.com/public/v2/livestreams"

# Most streams one request may return (API maximum for v2 livestreams).
PAGE_SIZE = 1000


class KickAuthError(RuntimeError):
    """Kick refused the app credentials from .env."""


@dataclass(frozen=True)
class Credentials:
    client_id: str
    # repr=False: printing or logging this object never shows the secret.
    client_secret: str = field(repr=False)

    @classmethod
    def from_env(cls) -> "Credentials":
        return cls(require_env("KICK_CLIENT_ID"), require_env("KICK_CLIENT_SECRET"))


@dataclass(frozen=True)
class LanguageScan:
    """Every live stream in one language, grouped by category (keys are Kick category ids)."""

    language: str
    viewers: dict[int, int]
    channels: dict[int, int]
    category_names: dict[int, str]
    streams_without_category: int
    pages_fetched: int  # pages that held streams
    truncated: bool  # True when the page limit stopped the scan early


@dataclass(frozen=True)
class CollectResult:
    collected_at: str
    language: str
    streams: int
    categories: int
    rows_written: int
    truncated: bool
    requests_sent: int


class KickClient:
    """Sends authenticated requests to Kick, at most one every `interval` seconds."""

    def __init__(
        self,
        http_client: httpx.Client,
        credentials: Credentials,
        *,
        interval: float = 1.0,
        max_retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = http_client
        self._credentials = credentials
        self._interval = interval
        self._max_retries = max_retries
        self._sleep = sleep
        self._clock = clock
        self._last_request_at: float | None = None
        self._token: str | None = None  # kept in memory only, never written anywhere
        self.requests_sent = 0

    def get(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        """GET a Kick API URL and return the JSON body."""
        if self._token is None:
            self._token = self._fetch_token()
        response = self._send("GET", url, params=params, headers=self._auth_headers())
        if response.status_code == 401:
            # App tokens expire and come without a refresh token: ask for a new one, once.
            log.info("Kick token was rejected; requesting a new one")
            self._token = self._fetch_token()
            response = self._send("GET", url, params=params, headers=self._auth_headers())
        response.raise_for_status()
        return response.json()

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    def _fetch_token(self) -> str:
        response = self._send(
            "POST",
            TOKEN_URL,
            # Form body, not URL parameters, so the secret can never show up in a logged URL.
            data={
                "grant_type": "client_credentials",
                "client_id": self._credentials.client_id,
                "client_secret": self._credentials.client_secret,
            },
        )
        if response.status_code in (400, 401, 403):
            raise KickAuthError(
                f"Kick rejected the app credentials (HTTP {response.status_code}). "
                "Check KICK_CLIENT_ID and KICK_CLIENT_SECRET in .env."
            )
        response.raise_for_status()
        return response.json()["access_token"]

    def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        self._wait_for_turn()
        self.requests_sent += 1
        return request_with_retry(
            self._http, method, url, max_retries=self._max_retries, sleep=self._sleep, **kwargs
        )

    def _wait_for_turn(self) -> None:
        """Keep at least `interval` seconds between the starts of two requests."""
        if self._last_request_at is not None:
            wait = self._interval - (self._clock() - self._last_request_at)
            if wait > 0:
                self._sleep(wait)
        self._last_request_at = self._clock()


def scan_language(client: KickClient, language: str, max_pages: int) -> LanguageScan:
    """Read every live stream in one language and add them up per category.

    The list ends when a response has no `next_cursor`. Streams can start or end while we
    page, so the same stream may show up twice: it is counted once (by its id).
    """
    params: dict[str, Any] = {"language_code": language, "limit": PAGE_SIZE}

    seen_ids: set[str] = set()
    viewers: dict[int, int] = defaultdict(int)
    channels: dict[int, int] = defaultdict(int)
    names: dict[int, str] = {}
    without_category = 0
    pages_with_streams = 0
    requests = 0
    more = True
    while more and requests < max_pages:
        body = client.get(LIVESTREAMS_URL, params)
        requests += 1
        data = body.get("data") or []
        if data:
            pages_with_streams += 1
        for stream in data:
            if stream["id"] in seen_ids:
                continue
            seen_ids.add(stream["id"])
            category = stream.get("category") or {}
            category_id = category.get("id")
            if not category_id:
                without_category += 1
                continue
            viewers[category_id] += int(stream.get("viewer_count") or 0)
            channels[category_id] += 1
            names.setdefault(category_id, category.get("name") or "")
        cursor = (body.get("pagination") or {}).get("next_cursor")
        more = bool(cursor)
        if more:
            params["cursor"] = cursor
    return LanguageScan(
        language=language,
        viewers=dict(viewers),
        channels=dict(channels),
        category_names=names,
        streams_without_category=without_category,
        pages_fetched=pages_with_streams,
        truncated=more,
    )


def rank_by_viewers(scan: LanguageScan) -> dict[int, int]:
    """Rank 1..n by viewers (then channels, then category id so the order is always the same)."""
    ordered = sorted(
        scan.channels, key=lambda cid: (-scan.viewers[cid], -scan.channels[cid], cid)
    )
    return {category_id: position for position, category_id in enumerate(ordered, start=1)}


def build_rows(scan: LanguageScan, collected_at: str) -> list[db.KickSnapshotRow]:
    """One row per category, in rank order."""
    ranks = rank_by_viewers(scan)
    return [
        db.KickSnapshotRow(
            collected_at=collected_at,
            kick_category_id=category_id,
            language=scan.language,
            viewers=scan.viewers[category_id],
            channels=scan.channels[category_id],
            channels_capped=scan.truncated,
            rank=rank,
        )
        for category_id, rank in sorted(ranks.items(), key=lambda item: item[1])
    ]


def collect(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    credentials: Credentials,
    *,
    http_client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> CollectResult:
    """Measure every live Kick stream in the configured language and save the result.

    Everything is fetched first and written in one transaction, so a failure part-way
    leaves the database unchanged.
    """
    settings = config["kick"]
    language = settings["language"]
    non_games = {name.casefold() for name in config["non_game_categories"]["names"]}
    collected_at = db.utc_now()

    own_http_client = http_client is None
    if http_client is None:
        http_client = make_client(config)
    try:
        client = KickClient(
            http_client,
            credentials,
            interval=settings["request_interval_seconds"],
            max_retries=config["http"]["max_retries"],
            sleep=sleep,
            clock=clock,
        )
        scan = scan_language(client, language, settings["max_pages"])
    finally:
        if own_http_client:
            http_client.close()

    streams = sum(scan.channels.values())
    log.info(
        "Kick %s: %d live streams in %d categories (%d streams without a category), %d page(s)",
        language, streams, len(scan.channels), scan.streams_without_category, scan.pages_fetched,
    )
    if scan.truncated:
        log.warning(
            "Kick %s: page limit (%d) reached; counts are lower bounds (channels_capped = 1). "
            "Raise max_pages in config.toml.",
            language, settings["max_pages"],
        )

    categories = [
        db.KickCategoryRow(
            kick_category_id=category_id,
            name=name,
            is_game=name.casefold() not in non_games,
        )
        for category_id, name in scan.category_names.items()
    ]
    rows = build_rows(scan, collected_at)

    with conn:  # one transaction: all of this run's Kick data, or none of it
        db.upsert_kick_categories(conn, categories, collected_at)
        written = db.insert_kick_snapshots(conn, rows)

    return CollectResult(
        collected_at=collected_at,
        language=language,
        streams=streams,
        categories=len(categories),
        rows_written=written,
        truncated=scan.truncated,
        requests_sent=client.requests_sent,
    )
