"""Console tables, read back from the database. They only print; they change nothing.

- show_<source>(conn, config, result): after a manual `--source` run; `result` is what that
  source's collect() returned.
- show_latest(conn, config, ...): `radar top`, the newest Twitch, Kick and Steam snapshots.
"""

import json
import sqlite3
from datetime import datetime
from typing import Any

from radar import db
from radar.sources import igdb, kick, steam, steamspy, twitch

# How many rows each table shows (unless a limit is given).
TOP_N = 10


def local_time(stored: str) -> str:
    """A UTC time from the database as local time, e.g. 2026-12-19 19:43."""
    return datetime.fromisoformat(stored).astimezone().strftime("%Y-%m-%d %H:%M")


# --- Twitch --------------------------------------------------------------------------------


def show_twitch(conn: sqlite3.Connection, config: dict[str, Any], result: twitch.CollectResult) -> None:
    print(
        f"\nTwitch snapshot {result.collected_at}: {result.games} categories, "
        f"{result.rows_written} rows written, {result.requests_sent} requests"
    )
    for language in config["twitch"]["languages"]:
        if language == twitch.ALL_LANGUAGES:
            print_twitch_top(conn, result.collected_at, language, result.max_pages)
        else:
            print_twitch_top(conn, result.collected_at, language, result.max_scan_pages)
    print_twitch_notes()


def print_twitch_notes() -> None:
    print(
        "\n+ = page limit reached: the real viewer and channel counts may be higher."
        "\n* = not in Twitch's global top list; found by the single-language scan."
    )


def print_twitch_top(
    conn: sqlite3.Connection, collected_at: str, language: str, page_limit: int,
    limit: int = TOP_N,
) -> None:
    """Print the top games of one snapshot."""
    shown: list[db.TwitchRankingRow] = []
    left_out: list[db.TwitchRankingRow] = []  # non-games ranked above the last game shown
    for row in db.twitch_snapshot_ranking(conn, collected_at, language):
        if len(shown) == limit:
            break
        (shown if row.is_game else left_out).append(row)

    if language == twitch.ALL_LANGUAGES:
        label = "all languages, per game"
    else:
        label = f"language={language}, all live streams"
    print(f"\nTop {limit} games on Twitch ({label})")
    print(f"{'#':>4}  {'Game':<40} {'Viewers':>10} {'Channels':>10}  Pages")
    for row in shown:
        limit_mark = "+" if row.pages_fetched >= page_limit else " "
        top_mark = " " if row.in_top_list else "*"
        print(
            f"{row.rank:>4}  {row.name[:38] + ' ' + top_mark:<40} {row.viewers:>10,} "
            f"{row.channels:>10,}{limit_mark} {row.pages_fetched:>4}"
        )
    if left_out:
        names = ", ".join(row.name for row in left_out)
        print(f"      Non-game categories not listed: {names}")


# --- Kick ----------------------------------------------------------------------------------


def show_kick(conn: sqlite3.Connection, config: dict[str, Any], result: kick.CollectResult) -> None:
    print(
        f"\nKick snapshot {result.collected_at}: {result.streams} live streams "
        f"(language={result.language}) in {result.categories} categories, "
        f"{result.rows_written} rows written, {result.requests_sent} requests"
    )
    print_kick_top(conn, result.collected_at, result.language)


def print_kick_top(
    conn: sqlite3.Connection, collected_at: str, language: str, limit: int = TOP_N
) -> None:
    """Print the top games of one snapshot."""
    shown: list[db.KickRankingRow] = []
    left_out: list[db.KickRankingRow] = []  # non-games ranked above the last game shown
    for row in db.kick_snapshot_ranking(conn, collected_at, language):
        if len(shown) == limit:
            break
        (shown if row.is_game else left_out).append(row)

    print(f"\nTop {limit} games on Kick (language={language}, all live streams)")
    print(f"{'#':>4}  {'Game':<40} {'Viewers':>10} {'Channels':>10}")
    for row in shown:
        mark = "+" if row.channels_capped else " "
        print(f"{row.rank:>4}  {row.name[:40]:<40} {row.viewers:>10,} {row.channels:>10,}{mark}")
    if left_out:
        names = ", ".join(row.name for row in left_out)
        print(f"      Non-game categories not listed: {names}")
    if any(row.channels_capped for row in shown):
        print("\n+ = page limit reached: the real viewer and channel counts are higher.")


# --- IGDB (linking) ------------------------------------------------------------------------


def show_igdb(conn: sqlite3.Connection, config: dict[str, Any], result: igdb.CollectResult) -> None:
    linked = sum(result.linked.values())
    how = ", ".join(f"{name}: {count}" for name, count in result.linked.most_common())
    if result.is_game_changed:
        print(f"\nis_game updated from config.toml for {result.is_game_changed} rows")
    print(f"\nKick -> Twitch: {result.kick_categories_checked} unlinked Kick categories checked")
    print(f"  linked now:  {linked}" + (f" ({how})" if how else ""))
    print(f"  games not matched: {len(result.unmatched)}")
    if result.conflicts:
        print(f"  second Kick categories of an already linked game: {len(result.conflicts)}"
              " (kept separate, see log)")
    print(
        f"IGDB -> Steam: {result.igdb_ids_checked} games checked, "
        f"{result.steam_from_igdb} Steam app ids found, "
        f"{result.steam_from_overrides} set from config.toml"
        + (f"; {result.several_steam_apps} list several Steam apps (lowest id taken)"
           if result.several_steam_apps else "")
    )
    if result.igdb_from_steam:
        print(f"Steam -> IGDB: {result.igdb_from_steam} games got an IGDB id by their Steam app id")
    print(f"IGDB details: {result.details_checked} games read (genres, themes, modes, "
          f"perspectives), {result.details_with_genres} of them with a genre")
    print(f"Requests: {result.requests_sent}")

    summary = db.link_summary(conn)
    print(f"\nGames in the database (is_game = 1): {summary.games}")
    print(f"  with a Steam app id:            {summary.with_steam}")
    print(f"  known to IGDB, not on Steam:    {summary.igdb_without_steam}")
    print(f"  no IGDB id:                     {summary.without_igdb}"
          f" (of which {summary.kick_only} Kick categories not linked to Twitch)")

    print_audience(conn, "Most watched games with a Steam app id", "g.steam_appid IS NOT NULL")
    print_audience(conn, "Most watched games without a Steam app id", "g.steam_appid IS NULL")
    print_audience(
        conn,
        "Most watched Kick categories not linked to Twitch",
        "g.kick_category_id IS NOT NULL AND g.twitch_game_id IS NULL",
    )


def print_audience(conn: sqlite3.Connection, title: str, where: str) -> None:
    """Print games matching `where`, ordered by viewers in the latest Twitch + Kick snapshots."""
    print(f"\n{title} (latest Twitch all-languages + Kick viewers)")
    print(f"  {'Game':<40} {'Twitch':>8} {'Kick':>8} {'IGDB':>8} {'Steam':>8}")
    for row in db.games_by_audience(conn, where=where, limit=TOP_N):
        igdb_id = str(row.igdb_id) if row.igdb_id is not None else "-"
        steam_appid = str(row.steam_appid) if row.steam_appid is not None else "-"
        print(
            f"  {row.name[:40]:<40} {row.twitch_viewers:>8,} {row.kick_viewers:>8,} "
            f"{igdb_id:>8} {steam_appid:>8}"
        )


# --- Steam players -------------------------------------------------------------------------


def show_steam(conn: sqlite3.Connection, config: dict[str, Any], result: steam.CollectResult) -> None:
    print(
        f"\nSteam snapshot {result.collected_at}: {result.apps} apps asked, "
        f"{result.rows_written} rows written, {result.requests_sent} requests"
    )
    if result.missing:
        print(f"  no player count from Steam for {len(result.missing)} app ids: "
              f"{', '.join(map(str, result.missing))}")
    print_steam_top(conn, config, result.collected_at)


def print_steam_top(
    conn: sqlite3.Connection, config: dict[str, Any], collected_at: str, limit: int = TOP_N
) -> None:
    """Print the top games of one snapshot."""
    # Extra apps from config.toml have no games row: name them after their game.
    extra_names = {
        int(appid): f"{name} (extra app)"
        for name, ids in config.get("steam_extra_apps", {}).items()
        for appid in ids
    }
    print(f"\nTop {limit} games on Steam (current players)")
    print(f"{'#':>4}  {'Game':<40} {'Players':>10} {'App id':>10}")
    for row in db.steam_snapshot_ranking(conn, collected_at, limit):
        name = row.name or extra_names.get(row.steam_appid, "?")
        print(f"{row.rank:>4}  {name[:40]:<40} {row.current_players:>10,} {row.steam_appid:>10}")


# --- Steam reviews -------------------------------------------------------------------------


def show_reviews(conn: sqlite3.Connection, config: dict[str, Any], result: steam.ReviewsResult) -> None:
    print(
        f"\nSteam reviews: {result.apps} apps, {len(result.passes)} passes, "
        f"{result.requests_sent} requests"
    )
    for language in config["steam"]["review_languages"]:
        passes = [p for p in result.passes if p.language == language]
        found = sum(len(p.reviews) for p in passes)
        capped = sum(p.capped for p in passes)
        print(f"  language={language}: {found:,} new reviews found"
              + (f", daily limit reached for {capped} apps" if capped else ""))
    print(f"  new rows written: {result.rows_written:,} "
          f"(a review found in both passes is stored once)")
    print(f"  reviews stored in total: {result.total_stored:,}")

    names = db.steam_app_names(conn)
    for language in config["steam"]["review_languages"]:
        passes = sorted(
            (p for p in result.passes if p.language == language and p.reviews),
            key=lambda p: (-len(p.reviews), p.steam_appid),
        )[:TOP_N]
        if not passes:
            continue
        print(f"\nMost new reviews (language={language})")
        print(f"{'Game':<40} {'New':>6} {'Positive':>9}")
        for p in passes:
            positive = sum(r.voted_up for r in p.reviews) / len(p.reviews)
            name = names.get(p.steam_appid, f"app {p.steam_appid}")
            mark = "+" if p.capped else " "
            print(f"{name[:40]:<40} {len(p.reviews):>5}{mark} {positive:>8.0%}")
    if any(p.capped for p in result.passes):
        print("\n+ = daily limit reached: more new reviews exist.")


# --- SteamSpy ------------------------------------------------------------------------------


def show_steamspy(conn: sqlite3.Connection, config: dict[str, Any], result: steamspy.CollectResult) -> None:
    print(
        f"\nSteamSpy {result.collected_on}: {result.apps} apps asked, "
        f"{result.rows_written} rows written, {result.requests_sent} requests"
    )
    if result.missing:
        print(f"  no data from SteamSpy for {len(result.missing)} app ids: "
              f"{', '.join(map(str, result.missing))}")

    rows = db.steamspy_rows(conn, result.collected_on)
    rows.sort(key=lambda r: (-steamspy.owners_lower_bound(r.owners_range), r.steam_appid))
    print(f"\nTop {TOP_N} games by estimated owners (SteamSpy)")
    print(f"{'Game':<34} {'Owners':>28} {'Price':>8}  Top tags")
    for row in rows[:TOP_N]:
        name = row.name or f"app {row.steam_appid}"
        if row.price is None:
            price = "-"
        else:
            price = "free" if row.price == 0 else f"${row.price / 100:.2f}"
        tags = ", ".join(list(json.loads(row.tags))[:3])
        print(f"{name[:34]:<34} {row.owners_range:>28} {price:>8}  {tags}")


# --- Latest snapshots (radar top) ----------------------------------------------------------

TOP_SOURCES = ("twitch", "kick", "steam")


def show_latest(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    sources: tuple[str, ...] = TOP_SOURCES,
    language: str | None = None,
    limit: int = TOP_N,
) -> int:
    """Print the top games of the newest snapshot of each source (Twitch and Kick: in each
    configured language, or only in `language`). Returns how many tables were printed."""
    printed = 0
    if "twitch" in sources:
        twitch_printed = 0
        for lang in [language] if language else config["twitch"]["languages"]:
            collected_at = db.latest_snapshot_time(conn, "twitch_snapshots", lang)
            if collected_at is None:
                print(f"\nNo Twitch snapshot (language={lang}) in the database yet.")
                continue
            if lang == twitch.ALL_LANGUAGES:
                page_limit = config["twitch"]["max_stream_pages_per_game"]
            else:
                page_limit = config["twitch"]["max_pages_per_language_scan"]
            print(f"\nTwitch snapshot {local_time(collected_at)} (local time)")
            print_twitch_top(conn, collected_at, lang, page_limit, limit)
            twitch_printed += 1
        if twitch_printed:
            print_twitch_notes()
        printed += twitch_printed
    if "kick" in sources:
        lang = language or config["kick"]["language"]
        collected_at = db.latest_snapshot_time(conn, "kick_snapshots", lang)
        if collected_at is None:
            print(f"\nNo Kick snapshot (language={lang}) in the database yet.")
        else:
            print(f"\nKick snapshot {local_time(collected_at)} (local time)")
            print_kick_top(conn, collected_at, lang, limit)
            printed += 1
    if "steam" in sources:
        collected_at = db.latest_snapshot_time(conn, "steam_snapshots")
        if collected_at is None:
            print("\nNo Steam snapshot in the database yet.")
        else:
            print(f"\nSteam snapshot {local_time(collected_at)} (local time)")
            print_steam_top(conn, config, collected_at, limit)
            printed += 1
    return printed
