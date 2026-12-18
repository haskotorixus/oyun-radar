"""Steam data from the public Steam Web API: current players and reviews.

Both measure the same apps: the steam_appid of every game (is_game = 1), plus
[steam_extra_apps] in config.toml for games with a second live Steam app (e.g. GTA V Legacy
and Enhanced). Each run writes its rows in one transaction; an error stops the run before
anything is written.

Current players
---------------
GET https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/?appid=...
needs no key. Steam's documentation lists only the `appid` parameter, not the answer, so the
following is what the live API returns:
- known app: HTTP 200, {"response": {"player_count": 1234, "result": 1}}
- app id Steam does not know: HTTP 404, {"response": {"result": 42}}
Apps without a count are skipped and logged. Any other failure (after the shared retries for
429 and 5xx) stops the run, and nothing is written. Steam publishes no rate limit for this
call; requests are kept players_request_interval_seconds apart. All rows of one run share one
collected_at.

Reviews
-------
GET https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/?input_json={...}
(the older store.steampowered.com/appreviews endpoint is deprecated). Parameters used:
filter 1 = Recent (newest first), purchase_type 1 = All (not only Steam purchases),
languages = ["all"] or e.g. ["turkish"], num_per_page 100, cursor "*" then the returned one.
The list ends with an empty page; a missing or repeated cursor also ends it. An unknown app
gives an empty answer.

Each app is read once per language in review_languages. A pass stops at the first review that
was stored before this run, or after reviews_per_game_per_day reviews. ("Before this run"
matters: the Turkish pass must not stop at a Turkish review the "all" pass stored a moment
ago.) A review found by both passes is stored once (recommendationid is the primary key).
Anonymous calls share a rate limit whose size Steam does not publish; requests are kept
reviews_request_interval_seconds apart.
"""

import json
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from radar import db
from radar.http import make_client, request_with_retry

log = logging.getLogger(__name__)

PLAYERS_URL = "https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/"
RESULT_OK = 1

REVIEWS_URL = "https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/"
FILTER_RECENT = 1  # k_EUserReviewsAppReviewsFilter_Recent: newest first
PURCHASE_TYPE_ALL = 1  # k_EUserReviewsPurchaseType_All
REVIEWS_PER_PAGE = 100  # the maximum


class Pacer:
    """Keeps requests at least `interval` seconds apart (no pause before the first one)."""

    def __init__(self, interval: float, sleep: Callable[[float], None]) -> None:
        self._interval = interval
        self._sleep = sleep
        self._first = True

    def wait(self) -> None:
        if not self._first:
            self._sleep(self._interval)
        self._first = False


def appids_to_measure(conn: sqlite3.Connection, config: dict[str, Any]) -> list[int]:
    """Steam app ids of all games plus the extra apps from config.toml, ascending."""
    return sorted(set(db.steam_appids_of_games(conn)) | set(extra_appids(config)))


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
    pacer = Pacer(float(config["steam"]["players_request_interval_seconds"]), sleep)
    max_retries = config["http"]["max_retries"]
    appids = appids_to_measure(conn, config)
    collected_at = db.utc_now()
    log.info("Steam: measuring current players of %d apps", len(appids))

    own_http_client = http_client is None
    if http_client is None:
        http_client = make_client(config)
    counts: dict[int, int] = {}
    missing: list[int] = []
    try:
        for number, appid in enumerate(appids):
            pacer.wait()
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


# --- Reviews -------------------------------------------------------------------------------


def fetch_review_page(
    http_client: httpx.Client,
    appid: int,
    language: str,
    cursor: str,
    *,
    max_retries: int = 3,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[list[dict[str, Any]], str | None]:
    """One page of an app's reviews in one language, newest first: (reviews, next cursor)."""
    query = {
        "appid": appid,
        "filter": FILTER_RECENT,
        "languages": [language],
        "purchase_type": PURCHASE_TYPE_ALL,
        "num_per_page": REVIEWS_PER_PAGE,
        "cursor": cursor,
    }
    response = request_with_retry(
        http_client, "GET", REVIEWS_URL, params={"input_json": json.dumps(query)},
        max_retries=max_retries, sleep=sleep,
    )
    response.raise_for_status()
    body = response.json().get("response", {})
    return body.get("reviews", []), body.get("cursor")


def parse_review(item: dict[str, Any], appid: int) -> db.ReviewRow:
    minutes = (item.get("author") or {}).get("playtime_at_review")
    return db.ReviewRow(
        recommendationid=str(item["recommendationid"]),
        steam_appid=appid,
        created_at=datetime.fromtimestamp(int(item["timestamp_created"]), UTC).isoformat(),
        language=item.get("language") or "",
        voted_up=bool(item.get("voted_up")),
        playtime_hours=round(minutes / 60, 1) if minutes is not None else None,
        text=item.get("review") or "",
    )


@dataclass(frozen=True)
class ReviewPass:
    """What one app gave in one language."""

    steam_appid: int
    language: str  # the language asked for: "all" or e.g. "turkish"
    reviews: list[db.ReviewRow]  # not stored before this run, newest first
    pages: int
    reached_known: bool  # stopped at a review stored before this run
    capped: bool  # stopped at reviews_per_game_per_day


def read_new_reviews(
    http_client: httpx.Client,
    appid: int,
    language: str,
    known: set[str],
    limit: int,
    pacer: Pacer,
    *,
    max_retries: int = 3,
    sleep: Callable[[float], None] = time.sleep,
) -> ReviewPass:
    """Page through one app's newest reviews until a known one, the limit, or the end."""
    reviews: list[db.ReviewRow] = []
    seen: set[str] = set()
    cursor = "*"
    pages = 0
    while True:
        pacer.wait()
        items, next_cursor = fetch_review_page(
            http_client, appid, language, cursor, max_retries=max_retries, sleep=sleep
        )
        pages += 1
        for item in items:
            review = parse_review(item, appid)
            if review.recommendationid in known:
                return ReviewPass(appid, language, reviews, pages, reached_known=True, capped=False)
            if review.recommendationid in seen:  # the same review on two pages
                continue
            seen.add(review.recommendationid)
            reviews.append(review)
            if len(reviews) >= limit:
                return ReviewPass(appid, language, reviews, pages, reached_known=False, capped=True)
        if not items or not next_cursor or next_cursor == cursor:
            return ReviewPass(appid, language, reviews, pages, reached_known=False, capped=False)
        cursor = next_cursor


@dataclass(frozen=True)
class ReviewsResult:
    apps: int
    passes: list[ReviewPass]
    rows_written: int  # new rows in `reviews` (a review found by two passes counts once)
    total_stored: int  # rows in `reviews` after this run
    requests_sent: int


def collect_reviews(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    *,
    max_apps: int | None = None,
    http_client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> ReviewsResult:
    """Read new Steam reviews of every game, in each review language, and store them.

    `max_apps` limits the run to the first N app ids, for a quick test.
    """
    steam_config = config["steam"]
    languages = steam_config["review_languages"]
    limit = int(steam_config["reviews_per_game_per_day"])
    pacer = Pacer(float(steam_config["reviews_request_interval_seconds"]), sleep)
    max_retries = config["http"]["max_retries"]
    appids = appids_to_measure(conn, config)
    if max_apps is not None:
        appids = appids[:max_apps]
    log.info("Steam reviews: %d apps, languages %s", len(appids), ", ".join(languages))

    own_http_client = http_client is None
    if http_client is None:
        http_client = make_client(config)
    passes: list[ReviewPass] = []
    try:
        for number, appid in enumerate(appids, start=1):
            known = db.review_ids_of_app(conn, appid)  # stored before this run
            for language in languages:
                passes.append(read_new_reviews(
                    http_client, appid, language, known, limit, pacer,
                    max_retries=max_retries, sleep=sleep,
                ))
            if number % 25 == 0:
                log.info("Steam reviews: %d of %d apps done", number, len(appids))
    finally:
        if own_http_client:
            http_client.close()

    with conn:  # one transaction: every new review of this run, or none
        written = db.insert_reviews(conn, [r for p in passes for r in p.reviews])

    capped = [p for p in passes if p.capped]
    if capped:
        log.info(
            "Steam reviews: daily limit of %d reached in %d passes (more new reviews exist)",
            limit, len(capped),
        )
    total = db.review_count(conn)
    log.info("Steam reviews: %d new rows written, %d stored in total", written, total)
    return ReviewsResult(
        apps=len(appids),
        passes=passes,
        rows_written=written,
        total_stored=total,
        requests_sent=sum(p.pages for p in passes),
    )
