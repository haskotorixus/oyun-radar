"""Links games across sources, so each game can later be followed on Steam.

One run:
1. is_game is refreshed from [non_game_categories] in config.toml for every row.
2. Kick -> Twitch: each Kick category not linked yet is matched to a Twitch game by name.
   Names are compared in a normalized form: lower case, accents, punctuation and spaces removed,
   Turkish dotless i read as i ("Metin 2" = "Metin2"). The manual table [manual_matches] in
   config.toml is checked first. The candidates are our own Twitch rows; for games (not for
   non-game categories) Twitch itself is asked next: by exact title (GET /helix/games?name=,
   100 names per request), then by search (GET /helix/search/categories, one request per
   name). A search result counts only if its normalized title is equal and no other category
   has the same one. A matched pair becomes one row in `games`. Games still unmatched are logged.
3. IGDB -> Steam: for games with an IGDB id but no Steam app id, IGDB's external games are
   read (POST https://api.igdb.com/v4/external_games, source 1 = Steam; `uid` is the Steam app
   id). If a game lists several Steam apps, demos, betas and tests are dropped and the lowest
   remaining app id is taken (usually the original release).
4. Manual Steam app ids from [steam_appid_overrides] in config.toml are applied last; they
   win over IGDB.
5. Steam -> IGDB: games with a Steam app id but no IGDB id (Twitch sends none for
   Counter-Strike and Dota 2) get one from IGDB's external games, asked by Steam app id. If
   several IGDB games list the app, the lowest id is taken.
6. Details: genres, themes, game modes, player perspectives and the first release date of each
   game with an IGDB id (POST https://api.igdb.com/v4/games, names expanded inline, e.g.
   `genres.name`). A game is read again after [igdb] details_refresh_days, so new games get
   theirs in the next run and the rest about once a week.

IGDB uses the Twitch Client ID and app token. All changes are written in one transaction.
"""

import logging
import re
import sqlite3
import time
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from radar import db
from radar.http import make_client
from radar.sources import twitch
from radar.sources.twitch import Credentials, GameInfo, TwitchClient

log = logging.getLogger(__name__)

# IGDB external_game_sources id of Steam (checked against the live API: 1 = "Steam").
STEAM_SOURCE_ID = 1
# IGDB returns at most 500 results per query; 100 games per query leaves room for games
# that list several Steam apps.
IGDB_GAMES_PER_QUERY = 100
IGDB_RESULT_LIMIT = 500
# One result per game, so a details query can ask for as many games as IGDB returns.
IGDB_DETAILS_PER_QUERY = IGDB_RESULT_LIMIT
# IGDB allows 4 requests per second.
IGDB_REQUEST_INTERVAL_SECONDS = 0.3
# Used when config.toml has no [igdb] section (a copy made before it existed).
DEFAULT_DETAILS_REFRESH_DAYS = 7
# IGDB field -> trait kind stored in igdb_traits.
DETAIL_FIELDS = {
    "genres": "genre",
    "themes": "theme",
    "game_modes": "mode",
    "player_perspectives": "perspective",
}
# Steam apps that are not the game itself, by the name IGDB gives them.
PRE_RELEASE_APP = re.compile(r"\b(demo|beta|alpha|playtest|test)\b", re.IGNORECASE)

HOW_NAME = "name"
HOW_MANUAL = "manual"
HOW_LOOKUP = "Twitch lookup"
HOW_MANUAL_LOOKUP = "manual + Twitch lookup"


def normalize_name(name: str) -> str:
    """Comparable form of a game name: lower case, no accents, only letters and digits."""
    folded = name.casefold().replace("ı", "i")  # Turkish dotless i ("Kıyamet" = "Kiyamet")
    decomposed = unicodedata.normalize("NFKD", folded)
    return "".join(ch for ch in decomposed if ch.isalnum())


# --- Kick -> Twitch --------------------------------------------------------------------------


@dataclass(frozen=True)
class KickLink:
    kick_row_id: int
    kick_name: str
    twitch_name: str
    how: str  # one of the HOW_* values
    # Exactly one of these is set:
    twitch_row_id: int | None = None  # our existing Twitch row: the two rows are merged
    twitch_game: GameInfo | None = None  # found on Twitch, no row of ours: the Kick row adopts it


@dataclass(frozen=True)
class KickLinkPlan:
    links: list[KickLink] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)  # Kick games without a Twitch match
    # Kick has a second category for a Twitch game that already has one (e.g. "Minecraft" and
    # "Minecraft: Java Edition"). A game row holds one Kick category, so these stay separate.
    conflicts: list[str] = field(default_factory=list)


def plan_kick_links(
    games: list[db.GameRecord],
    manual_matches: dict[str, str],
    lookup_by_name: Callable[[list[str]], list[GameInfo]],
) -> KickLinkPlan:
    """Decide which Kick-only rows belong to which Twitch game. Changes nothing itself.

    `lookup_by_name` asks Twitch for titles; it is used only for rows with is_game set.
    """
    twitch_rows_by_name: dict[str, db.GameRecord] = {}
    twitch_rows_by_id: dict[str, db.GameRecord] = {}
    for game in games:
        if game.twitch_game_id is not None:
            twitch_rows_by_name.setdefault(normalize_name(game.name), game)
            twitch_rows_by_id[game.twitch_game_id] = game
    manual = {normalize_name(kick): twitch_name for kick, twitch_name in manual_matches.items()}
    # A Twitch game can carry only one Kick category.
    claimed = {g.twitch_game_id for g in games if g.twitch_game_id and g.kick_category_id}

    plan = KickLinkPlan()

    def add_link(kick_row: db.GameRecord, how: str, row=None, game=None) -> None:
        twitch_game_id = row.twitch_game_id if row else game.twitch_game_id
        twitch_name = row.name if row else game.name
        if twitch_game_id in claimed:
            plan.conflicts.append(f"{kick_row.name} -> {twitch_name}")
            return
        claimed.add(twitch_game_id)
        plan.links.append(
            KickLink(
                kick_row_id=kick_row.id,
                kick_name=kick_row.name,
                twitch_name=twitch_name,
                how=how,
                twitch_row_id=row.id if row else None,
                twitch_game=game if row is None else None,
            )
        )

    # 1. Our own Twitch rows.
    pending: list[tuple[db.GameRecord, str, bool]] = []  # (Kick row, title to ask for, manual?)
    kick_only = [g for g in games if g.kick_category_id is not None and g.twitch_game_id is None]
    for kick_row in kick_only:
        manual_target = manual.get(normalize_name(kick_row.name))
        target = (manual_target or kick_row.name).strip()
        row = twitch_rows_by_name.get(normalize_name(target))
        if row is not None:
            add_link(kick_row, HOW_MANUAL if manual_target else HOW_NAME, row=row)
        elif kick_row.is_game:
            pending.append((kick_row, target, manual_target is not None))

    # 2. Twitch itself. A result is accepted only when the normalized names are equal.
    if pending:
        targets = sorted({target for _, target, _ in pending})
        found = {normalize_name(g.name): g for g in lookup_by_name(targets)}
        for kick_row, target, was_manual in pending:
            game = found.get(normalize_name(target))
            if game is None:
                plan.unmatched.append(kick_row.name)
                continue
            how = HOW_MANUAL_LOOKUP if was_manual else HOW_LOOKUP
            existing = twitch_rows_by_id.get(game.twitch_game_id)
            if existing is not None:
                add_link(kick_row, how, row=existing)
            else:
                add_link(kick_row, how, game=game)
    return plan


def find_twitch_games(client: TwitchClient, names: list[str]) -> list[GameInfo]:
    """Twitch categories for these titles: exact title first, then search.

    A search result is kept only if its normalized title equals the one asked for and no
    other search result has the same normalized title (Twitch has, e.g., several categories
    called "Resident Evil 4"; picking one would be a guess).
    """
    found = {normalize_name(g.name): g for g in twitch.fetch_games_by_name(client, names)}

    from_search: dict[str, str] = {}  # normalized title -> Twitch category id
    for name in names:
        key = normalize_name(name)
        if not key or key in found or key in from_search:
            continue
        ids = {gid for gid, title in twitch.search_categories(client, name)
               if normalize_name(title) == key}
        if len(ids) == 1:
            from_search[key] = ids.pop()
        elif ids:
            log.info("Several Twitch categories are called %r; not linked", name)

    if from_search:
        # Search results carry no IGDB id: read the categories once more.
        by_id = twitch.fetch_games(client, list(from_search.values()))
        for key, gid in from_search.items():
            if gid in by_id:
                found[key] = by_id[gid]
    return list(found.values())


def apply_kick_links(conn: sqlite3.Connection, plan: KickLinkPlan) -> None:
    for link in plan.links:
        if link.twitch_row_id is not None:
            db.merge_kick_row_into_twitch_row(conn, link.kick_row_id, link.twitch_row_id)
        else:
            game = link.twitch_game
            db.link_kick_row_to_twitch_game(
                conn, link.kick_row_id, game.twitch_game_id, game.name, game.igdb_id
            )


# --- IGDB -> Steam ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SteamLookup:
    steam_by_igdb: dict[int, int]  # IGDB game id -> chosen Steam app id
    several_apps: dict[int, list[int]]  # IGDB game id -> all its Steam app ids, if more than one


def choose_steam_app(apps: list[tuple[int, str]]) -> int:
    """Pick one Steam app from (app id, name) pairs: drop demos, betas and tests if anything
    else is left, then take the lowest app id."""
    full_games = [appid for appid, name in apps if not PRE_RELEASE_APP.search(name)]
    return min(full_games or [appid for appid, _ in apps])


def fetch_steam_appids(client: TwitchClient, igdb_ids: list[int]) -> SteamLookup:
    """Steam app ids of the given IGDB games, from IGDB's external games."""
    apps: dict[int, dict[int, str]] = defaultdict(dict)  # IGDB id -> {Steam app id: name}
    for start in range(0, len(igdb_ids), IGDB_GAMES_PER_QUERY):
        batch = igdb_ids[start : start + IGDB_GAMES_PER_QUERY]
        query = (
            f"fields game,uid,name; "
            f"where game = ({','.join(str(i) for i in batch)}) "
            f"& external_game_source = {STEAM_SOURCE_ID}; "
            f"limit {IGDB_RESULT_LIMIT};"
        )
        results = client.igdb("external_games", query)
        if len(results) >= IGDB_RESULT_LIMIT:
            log.warning("IGDB returned %d results, its maximum; some may be missing", len(results))
        for item in results:
            uid = str(item.get("uid") or "")
            if uid.isdigit():  # a Steam app id is a number
                apps[item["game"]][int(uid)] = item.get("name") or ""
    return SteamLookup(
        steam_by_igdb={game: choose_steam_app(list(found.items())) for game, found in apps.items()},
        several_apps={game: sorted(found) for game, found in apps.items() if len(found) > 1},
    )


def fetch_igdb_ids_by_steam(client: TwitchClient, steam_appids: list[int]) -> dict[int, int]:
    """IGDB game id of each Steam app IGDB knows (the lowest, if several list the same app)."""
    found: dict[int, set[int]] = defaultdict(set)
    for start in range(0, len(steam_appids), IGDB_GAMES_PER_QUERY):
        batch = steam_appids[start : start + IGDB_GAMES_PER_QUERY]
        uids = ",".join(f'"{appid}"' for appid in batch)  # uid is text in IGDB
        query = (
            f"fields game,uid; "
            f"where uid = ({uids}) "
            f"& external_game_source = {STEAM_SOURCE_ID}; "
            f"limit {IGDB_RESULT_LIMIT};"
        )
        for item in client.igdb("external_games", query):
            uid = str(item.get("uid") or "")
            if uid.isdigit() and isinstance(item.get("game"), int):
                found[int(uid)].add(item["game"])
    return {appid: min(games) for appid, games in found.items()}


def apply_steam_overrides(conn: sqlite3.Connection, overrides: dict[str, int]) -> int:
    """Set Steam app ids from config.toml by game name. Returns rows changed."""
    by_name = {normalize_name(name): int(appid) for name, appid in overrides.items()}
    changed = 0
    for game in db.all_games(conn):
        appid = by_name.get(normalize_name(game.name))
        if appid is not None and db.set_steam_appid(conn, game.id, appid):
            log.info("Steam app id from config.toml: %s -> %d", game.name, appid)
            changed += 1
    return changed


# --- Details: genres, themes, modes, perspectives ------------------------------------------


def parse_details(item: dict[str, Any]) -> db.IgdbDetails:
    """One result of the games endpoint, e.g. {"id": 1, "genres": [{"id": 12, "name": "..."}]}."""
    traits = [
        (kind, entry["name"])
        for field_name, kind in DETAIL_FIELDS.items()
        for entry in item.get(field_name) or []
        if isinstance(entry, dict) and entry.get("name")
    ]
    released = item.get("first_release_date")
    first_release = (
        datetime.fromtimestamp(released, UTC).date().isoformat()
        if isinstance(released, int) else None
    )
    return db.IgdbDetails(item["id"], first_release, traits)


def fetch_details(
    client: TwitchClient, igdb_ids: list[int], sleep: Callable[[float], None] = time.sleep
) -> list[db.IgdbDetails]:
    """Genres, themes, game modes, perspectives and release dates of the given IGDB games."""
    fields = ",".join(f"{name}.name" for name in DETAIL_FIELDS)
    found: list[db.IgdbDetails] = []
    for start in range(0, len(igdb_ids), IGDB_DETAILS_PER_QUERY):
        if start:
            sleep(IGDB_REQUEST_INTERVAL_SECONDS)
        batch = igdb_ids[start : start + IGDB_DETAILS_PER_QUERY]
        query = (
            f"fields {fields},first_release_date; "
            f"where id = ({','.join(str(i) for i in batch)}); "
            f"limit {IGDB_RESULT_LIMIT};"
        )
        found += [parse_details(item) for item in client.igdb("games", query)]
    return found


# --- One run ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class CollectResult:
    is_game_changed: int
    kick_categories_checked: int
    linked: Counter  # how -> count
    unmatched: list[str]
    conflicts: list[str]
    igdb_ids_checked: int
    steam_from_igdb: int
    steam_from_overrides: int
    several_steam_apps: int
    igdb_from_steam: int  # games that got their IGDB id through their Steam app id
    details_checked: int  # games whose genres etc. were read in this run
    details_with_genres: int  # of those, games IGDB gives at least one genre
    requests_sent: int


def collect(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    credentials: Credentials,
    *,
    http_client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> CollectResult:
    """Link Kick categories to Twitch games and find Steam app ids, then save the changes."""
    non_game_names = config["non_game_categories"]["names"]
    non_games = {name.casefold() for name in non_game_names}
    manual_matches = config.get("manual_matches", {})
    overrides = config.get("steam_appid_overrides", {})
    refresh_days = config.get("igdb", {}).get("details_refresh_days", DEFAULT_DETAILS_REFRESH_DAYS)
    fresh_since = (datetime.now(UTC) - timedelta(days=refresh_days)).isoformat()
    details_fresh = db.igdb_ids_checked_since(conn, fresh_since)
    # Plan with is_game as config.toml says now; the table is updated in the transaction below.
    games = [replace(g, is_game=g.name.casefold() not in non_games) for g in db.all_games(conn)]
    kick_only = [g for g in games if g.kick_category_id is not None and g.twitch_game_id is None]

    own_http_client = http_client is None
    if http_client is None:
        http_client = make_client(config)
    try:
        client = TwitchClient(
            http_client, credentials, max_retries=config["http"]["max_retries"], sleep=sleep
        )
        plan = plan_kick_links(
            games, manual_matches, lambda names: find_twitch_games(client, names)
        )
        # Games that need a Steam app id: our rows, plus Twitch games just found for Kick rows.
        adopted = [link.twitch_game for link in plan.links if link.twitch_game is not None]
        names_by_igdb = {g.igdb_id: g.name for g in [*games, *adopted] if g.igdb_id}
        igdb_ids = {g.igdb_id for g in games if g.is_game and g.igdb_id and g.steam_appid is None}
        igdb_ids |= {g.igdb_id for g in adopted if g.igdb_id}
        steam = (
            fetch_steam_appids(client, sorted(igdb_ids)) if igdb_ids else SteamLookup({}, {})
        )
        # Steam -> IGDB for games without an IGDB id (a Steam app id from config.toml counts).
        override_by_name = {normalize_name(name): int(appid) for name, appid in overrides.items()}
        steam_without_igdb = {
            g.steam_appid or override_by_name.get(normalize_name(g.name))
            for g in games if g.is_game and g.igdb_id is None
        } - {None}
        igdb_by_steam = (
            fetch_igdb_ids_by_steam(client, sorted(steam_without_igdb))
            if steam_without_igdb else {}
        )
        # Details: every game with an IGDB id, unless read within details_refresh_days.
        detail_ids = {g.igdb_id for g in games if g.is_game and g.igdb_id}
        detail_ids |= {g.igdb_id for g in adopted if g.igdb_id}
        detail_ids |= set(igdb_by_steam.values())
        detail_ids = sorted(detail_ids - details_fresh)
        details = fetch_details(client, detail_ids, sleep) if detail_ids else []
    finally:
        if own_http_client:
            http_client.close()

    with conn:  # one transaction: all links and Steam ids, or none of them
        apply_kick_links(conn, plan)
        is_game_changed = db.refresh_is_game(conn, non_game_names)
        from_igdb = db.set_steam_appids_by_igdb(conn, steam.steam_by_igdb)
        from_overrides = apply_steam_overrides(conn, overrides)
        igdb_from_steam = db.set_igdb_ids_by_steam(conn, igdb_by_steam)
        db.save_igdb_details(conn, detail_ids, details, db.utc_now())

    linked = Counter(link.how for link in plan.links)
    log.info(
        "Kick -> Twitch: %d linked (%s), %d games not matched, %d second categories",
        len(plan.links), ", ".join(f"{how}: {n}" for how, n in linked.most_common()) or "-",
        len(plan.unmatched), len(plan.conflicts),
    )
    if plan.unmatched:
        log.info("Kick games without a Twitch match: %s", "; ".join(sorted(plan.unmatched)))
    if plan.conflicts:
        log.info(
            "Second Kick categories of a Twitch game, kept separate: %s",
            "; ".join(plan.conflicts),
        )
    for igdb_id, appids in steam.several_apps.items():
        log.info(
            "IGDB lists several Steam apps for %s %s; chose %d (config.toml may override)",
            names_by_igdb.get(igdb_id, f"IGDB {igdb_id}"), appids, steam.steam_by_igdb[igdb_id],
        )
    log.info(
        "Steam: %d IGDB games checked, %d app ids from IGDB, %d from config.toml",
        len(igdb_ids), from_igdb, from_overrides,
    )
    if igdb_from_steam:
        log.info("IGDB ids found by Steam app id: %d games", igdb_from_steam)
    with_genres = sum(any(kind == "genre" for kind, _ in d.traits) for d in details)
    log.info(
        "Details: %d games read from IGDB (%d answered, %d with a genre)",
        len(detail_ids), len(details), with_genres,
    )

    return CollectResult(
        is_game_changed=is_game_changed,
        kick_categories_checked=len(kick_only),
        linked=linked,
        unmatched=plan.unmatched,
        conflicts=plan.conflicts,
        igdb_ids_checked=len(igdb_ids),
        steam_from_igdb=from_igdb,
        steam_from_overrides=from_overrides,
        several_steam_apps=len(steam.several_apps),
        igdb_from_steam=igdb_from_steam,
        details_checked=len(detail_ids),
        details_with_genres=with_genres,
        requests_sent=client.requests_sent,
    )
