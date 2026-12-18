"""SteamSpy estimates per Steam app: owners range, price and user tags.

GET https://steamspy.com/api.php?request=appdetails&appid=...  (no key)

Fields used (from SteamSpy's documentation): `owners` is a range such as
"1,000,000 .. 2,000,000", `price` is the current US price in cents (sent as text), `tags` is
an object of tag -> votes. What the live API sends beyond the documentation:
- an app with no tags gives `tags: []`
- an app id SteamSpy does not know gives HTTP 200 with `name: null` and `price: null`
Unknown apps, and apps answered with appid 999999 (data hidden at the developer's request),
are skipped and logged. Any other error stops the run, and nothing is written.

The apps are the same as for Steam (games plus [steam_extra_apps]). SteamSpy allows one
request per second (requests are kept [steamspy] request_interval_seconds apart) and refreshes
its data once a day, so the run is weekly. Rows are keyed by UTC date; a second run on the
same day replaces that day's rows.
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
from radar.http import Pacer, make_client, request_with_retry
from radar.sources.steam import appids_to_measure

log = logging.getLogger(__name__)

API_URL = "https://steamspy.com/api.php"
HIDDEN_APPID = 999999  # SteamSpy's marker for data hidden at the developer's request


def utc_today() -> str:
    return datetime.now(UTC).date().isoformat()


def parse_price(value: Any) -> int | None:
    """SteamSpy sends the price in cents as text ("1999"); None if missing."""
    if value is None or str(value).strip() == "":
        return None
    return int(value)


def parse_appdetails(body: dict[str, Any], appid: int, collected_on: str) -> db.SteamSpyRow | None:
    """One stored row from an appdetails answer, or None if SteamSpy has no data for the app."""
    if body.get("name") is None or body.get("appid") == HIDDEN_APPID:
        return None
    tags = body.get("tags")
    tags = tags if isinstance(tags, dict) else {}  # no tags arrive as []
    ordered = dict(sorted(tags.items(), key=lambda item: (-item[1], item[0])))
    return db.SteamSpyRow(
        collected_on=collected_on,
        steam_appid=appid,
        owners_range=str(body.get("owners") or ""),
        price=parse_price(body.get("price")),
        tags=json.dumps(ordered, ensure_ascii=False),
    )


def fetch_appdetails(
    http_client: httpx.Client,
    appid: int,
    *,
    max_retries: int = 3,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    response = request_with_retry(
        http_client, "GET", API_URL, params={"request": "appdetails", "appid": appid},
        max_retries=max_retries, sleep=sleep,
    )
    response.raise_for_status()
    return response.json()


@dataclass(frozen=True)
class CollectResult:
    collected_on: str
    apps: int
    rows_written: int
    missing: list[int]  # app ids SteamSpy has no data for (unknown or hidden)
    requests_sent: int


def collect(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    *,
    http_client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> CollectResult:
    """Read SteamSpy data of every game's Steam app and store one row per app for today."""
    pacer = Pacer(float(config["steamspy"]["request_interval_seconds"]), sleep)
    max_retries = config["http"]["max_retries"]
    appids = appids_to_measure(conn, config)
    collected_on = utc_today()
    log.info("SteamSpy: reading %d apps", len(appids))

    own_http_client = http_client is None
    if http_client is None:
        http_client = make_client(config)
    rows: list[db.SteamSpyRow] = []
    missing: list[int] = []
    try:
        for number, appid in enumerate(appids, start=1):
            pacer.wait()
            body = fetch_appdetails(http_client, appid, max_retries=max_retries, sleep=sleep)
            row = parse_appdetails(body, appid, collected_on)
            if row is None:
                missing.append(appid)
            else:
                rows.append(row)
            if number % 50 == 0:
                log.info("SteamSpy: %d of %d apps done", number, len(appids))
    finally:
        if own_http_client:
            http_client.close()

    with conn:  # one transaction: every row of this run, or none
        written = db.upsert_steamspy(conn, rows)

    if missing:
        log.warning("SteamSpy has no data for app ids: %s", ", ".join(map(str, missing)))
    log.info("SteamSpy %s: %d rows written", collected_on, written)
    return CollectResult(
        collected_on=collected_on,
        apps=len(appids),
        rows_written=written,
        missing=missing,
        requests_sent=len(appids),
    )


def owners_lower_bound(owners_range: str) -> int:
    """The lower end of an owners range: "1,000,000 .. 2,000,000" -> 1000000 (0 if unreadable)."""
    low = owners_range.split("..")[0].replace(",", "").strip()
    return int(low) if low.isdigit() else 0
