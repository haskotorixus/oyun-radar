"""Main entry point: `uv run python -m radar.collect`.

Collectors are added step by step. Available now:
  --init-db                 create the database and its tables
  --source twitch           measure Twitch: top games in all languages, every Turkish stream
  --source kick             measure Kick: every Turkish stream, grouped by category
  --source igdb             link Kick categories to Twitch games, find Steam app ids (IGDB)
  --source steam            measure current Steam players of every game with a Steam app id
  --source reviews          store new Steam reviews (all languages and Turkish) of every game
  --source steamspy         store SteamSpy owners range, price and tags of every game
  --max-pages N             Twitch all-languages: pages of 100 streams per game, this run only
  --max-apps N              Steam reviews: only the first N apps, for a quick test
"""

import argparse
import json
import logging
import sqlite3
import sys
from typing import Any

from radar import db
from radar.config import load_config, project_path
from radar.sources import igdb, kick, steam, steamspy, twitch

SOURCES = ("twitch", "kick", "igdb", "steam", "reviews", "steamspy")

# How many rows the verification table shows per language.
TOP_N = 10


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="radar.collect",
        description="Collect game data from Twitch, Kick and Steam into SQLite.",
    )
    parser.add_argument(
        "--init-db",
        action="store_true",
        help="create the database and its tables (safe to run more than once)",
    )
    parser.add_argument(
        "--source",
        choices=SOURCES,
        help="collect from this source now",
    )
    parser.add_argument(
        "--max-pages",
        type=positive_int,
        metavar="N",
        help="Twitch, all-languages measurement: pages of 100 streams to read per game "
        "(overrides max_stream_pages_per_game in config.toml for this run)",
    )
    parser.add_argument(
        "--max-apps",
        type=positive_int,
        metavar="N",
        help="Steam reviews: read only the first N Steam apps (for a quick test)",
    )
    return parser.parse_args(argv)


def positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # httpx logs every request at INFO level; keep only its warnings.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def open_database(config: dict[str, Any]) -> sqlite3.Connection:
    """Open data/radar.db and make sure all tables exist."""
    conn = db.connect(project_path(config["paths"]["db"]))
    db.init_db(conn)
    return conn


def init_database() -> None:
    config = load_config()
    conn = open_database(config)
    try:
        tables = db.list_tables(conn)
    finally:
        conn.close()

    print(f"Database ready: {project_path(config['paths']['db'])}")
    print(f"Tables ({len(tables)}): {', '.join(tables)}")


def run_twitch(max_pages: int | None) -> None:
    config = load_config()
    credentials = twitch.Credentials.from_env()
    conn = open_database(config)
    try:
        result = twitch.collect(conn, config, credentials, max_pages=max_pages)
        print(
            f"\nTwitch snapshot {result.collected_at}: {result.games} categories, "
            f"{result.rows_written} rows written, {result.requests_sent} requests"
        )
        for language in config["twitch"]["languages"]:
            if language == twitch.ALL_LANGUAGES:
                print_twitch_top(conn, result.collected_at, language, result.max_pages)
            else:
                print_twitch_top(conn, result.collected_at, language, result.max_scan_pages)
        print(
            "\n+ = page limit reached: the real viewer and channel counts may be higher."
            "\n* = not in Twitch's global top list; found by the single-language scan."
        )
    finally:
        conn.close()


def print_twitch_top(
    conn: sqlite3.Connection, collected_at: str, language: str, page_limit: int
) -> None:
    """Print the top games of one snapshot, read back from the database."""
    shown: list[db.TwitchRankingRow] = []
    left_out: list[db.TwitchRankingRow] = []  # non-games ranked above the last game shown
    for row in db.twitch_snapshot_ranking(conn, collected_at, language):
        if len(shown) == TOP_N:
            break
        (shown if row.is_game else left_out).append(row)

    if language == twitch.ALL_LANGUAGES:
        label = "all languages, per game"
    else:
        label = f"language={language}, all live streams"
    print(f"\nTop {TOP_N} games on Twitch ({label})")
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


def run_kick() -> None:
    config = load_config()
    credentials = kick.Credentials.from_env()
    conn = open_database(config)
    try:
        result = kick.collect(conn, config, credentials)
        print(
            f"\nKick snapshot {result.collected_at}: {result.streams} live streams "
            f"(language={result.language}) in {result.categories} categories, "
            f"{result.rows_written} rows written, {result.requests_sent} requests"
        )
        print_kick_top(conn, result.collected_at, result.language)
        if result.truncated:
            print("\n+ = page limit reached: the real viewer and channel counts are higher.")
    finally:
        conn.close()


def print_kick_top(conn: sqlite3.Connection, collected_at: str, language: str) -> None:
    """Print the top games of one Kick snapshot, read back from the database."""
    shown: list[db.KickRankingRow] = []
    left_out: list[db.KickRankingRow] = []  # non-games ranked above the last game shown
    for row in db.kick_snapshot_ranking(conn, collected_at, language):
        if len(shown) == TOP_N:
            break
        (shown if row.is_game else left_out).append(row)

    print(f"\nTop {TOP_N} games on Kick (language={language}, all live streams)")
    print(f"{'#':>4}  {'Game':<40} {'Viewers':>10} {'Channels':>10}")
    for row in shown:
        mark = "+" if row.channels_capped else " "
        print(f"{row.rank:>4}  {row.name[:40]:<40} {row.viewers:>10,} {row.channels:>10,}{mark}")
    if left_out:
        names = ", ".join(row.name for row in left_out)
        print(f"      Non-game categories not listed: {names}")


def run_igdb() -> None:
    config = load_config()
    credentials = twitch.Credentials.from_env()  # IGDB uses the Twitch app credentials
    conn = open_database(config)
    try:
        result = igdb.collect(conn, config, credentials)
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
        print(f"Requests: {result.requests_sent}")

        summary = db.link_summary(conn)
        print(f"\nGames in the database (is_game = 1): {summary.games}")
        print(f"  with a Steam app id:            {summary.with_steam}")
        print(f"  known to IGDB, not on Steam:    {summary.igdb_without_steam}")
        print(f"  no IGDB id:                     {summary.without_igdb}"
              f" (of which {summary.kick_only} Kick categories not linked to Twitch)")

        print_audience(conn, "Most watched games with a Steam app id", "g.steam_appid IS NOT NULL")
        print_audience(
            conn, "Most watched games without a Steam app id", "g.steam_appid IS NULL"
        )
        print_audience(
            conn,
            "Most watched Kick categories not linked to Twitch",
            "g.kick_category_id IS NOT NULL AND g.twitch_game_id IS NULL",
        )
    finally:
        conn.close()


def print_audience(conn: sqlite3.Connection, title: str, where: str) -> None:
    """Print games matching `where`, ordered by viewers in the latest Twitch + Kick snapshots."""
    print(f"\n{title} (latest Twitch all-languages + Kick viewers)")
    print(f"  {'Game':<40} {'Twitch':>8} {'Kick':>8} {'IGDB':>8} {'Steam':>8}")
    for row in db.games_by_audience(conn, where=where, limit=TOP_N):
        igdb_id = str(row.igdb_id) if row.igdb_id is not None else "-"
        steam = str(row.steam_appid) if row.steam_appid is not None else "-"
        print(
            f"  {row.name[:40]:<40} {row.twitch_viewers:>8,} {row.kick_viewers:>8,} "
            f"{igdb_id:>8} {steam:>8}"
        )


def run_steam() -> None:
    config = load_config()
    conn = open_database(config)
    try:
        result = steam.collect(conn, config)
        print(
            f"\nSteam snapshot {result.collected_at}: {result.apps} apps asked, "
            f"{result.rows_written} rows written, {result.requests_sent} requests"
        )
        if result.missing:
            print(f"  no player count from Steam for {len(result.missing)} app ids: "
                  f"{', '.join(map(str, result.missing))}")

        # Extra apps from config.toml have no games row: name them after their game.
        extra_names = {
            int(appid): f"{name} (extra app)"
            for name, ids in config.get("steam_extra_apps", {}).items()
            for appid in ids
        }
        print(f"\nTop {TOP_N} games on Steam (current players)")
        print(f"{'#':>4}  {'Game':<40} {'Players':>10} {'App id':>10}")
        for row in db.steam_snapshot_ranking(conn, result.collected_at, TOP_N):
            name = row.name or extra_names.get(row.steam_appid, "?")
            print(f"{row.rank:>4}  {name[:40]:<40} {row.current_players:>10,} {row.steam_appid:>10}")
    finally:
        conn.close()


def run_reviews(max_apps: int | None) -> None:
    config = load_config()
    conn = open_database(config)
    try:
        result = steam.collect_reviews(conn, config, max_apps=max_apps)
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
    finally:
        conn.close()


def run_steamspy() -> None:
    config = load_config()
    conn = open_database(config)
    try:
        result = steamspy.collect(conn, config)
        print(
            f"\nSteamSpy {result.collected_on}: {result.apps} apps asked, "
            f"{result.rows_written} rows written, {result.requests_sent} requests"
        )
        if result.missing:
            print(f"  no data from SteamSpy for {len(result.missing)} app ids: "
                  f"{', '.join(map(str, result.missing))}")

        rows = db.steamspy_rows(conn, result.collected_on)  # read back from the database
        rows.sort(key=lambda r: (-steamspy.owners_lower_bound(r.owners_range), r.steam_appid))
        print(f"\nTop {TOP_N} games by estimated owners (SteamSpy)")
        print(f"{'Game':<34} {'Owners':>28} {'Price':>8}  Top tags")
        for row in rows[:TOP_N]:
            name = row.name or f"app {row.steam_appid}"
            price = "-" if row.price is None else ("free" if row.price == 0 else f"${row.price / 100:.2f}")
            tags = ", ".join(list(json.loads(row.tags))[:3])
            print(f"{name[:34]:<34} {row.owners_range:>28} {price:>8}  {tags}")
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    # A game name the console cannot show becomes "?" instead of crashing the program.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    setup_logging()
    args = parse_args(argv)

    if not args.init_db and args.source is None:
        print(f"Nothing to do. Use --init-db, or --source ({' | '.join(SOURCES)}) to collect.")
        return 0
    if args.init_db:
        init_database()
    if args.source == "twitch":
        run_twitch(args.max_pages)
    elif args.source == "kick":
        run_kick()
    elif args.source == "igdb":
        run_igdb()
    elif args.source == "steam":
        run_steam()
    elif args.source == "reviews":
        run_reviews(args.max_apps)
    elif args.source == "steamspy":
        run_steamspy()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
