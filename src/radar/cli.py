"""The `radar` command: one entry point for collecting and looking at the data.

  radar setup                              folders, keys (.env), key check, database
  radar collect [options]                  run every source that is due (see collect.py)
  radar status                             last runs, problems, next runs, scheduled task
  radar top [SOURCE] [--lang CODE] [-n N]  top games of the newest snapshots in the database
  radar trends [SOURCE] [--days D] [...]   biggest gains: last D days vs the D days before
  radar genres [--by KIND] [--sort COL]    audience by genre, theme, mode, perspective or tag
  radar complaints [show|run] [...]        what players complain about in negative reviews
  radar report [--days D]                  write this week's Markdown report (reports/)
  radar schedule on|off                    register or remove the hourly Windows task

Install it from the cloned repo with `uv tool install --editable .`, or from GitHub with
`uv tool install git+https://github.com/haskotorixus/oyun-radar`. Settings, keys, data and logs
live in the home folder (see config.py). Inside the repo, `uv run radar ...` works too.
"""

import argparse
import sqlite3

from radar import (
    collect, complaints, db, genres, report, schedule, setup, show, status, trends,
)
from radar.config import find_home, home, home_path, load_config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="radar",
        description="Oyun Radar: which games are rising on Twitch, Kick and Steam.",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    setup_parser = commands.add_parser(
        "setup",
        help="get ready to collect: folders, keys, key check, database",
        description="Create the home folder, ask for the Twitch and Kick keys (hidden typing, "
        "saved in .env), check them with one request each and create the database. "
        "Safe to run again: Enter keeps every key that is already set.",
    )
    setup_parser.set_defaults(command_parser=setup_parser)

    collect_parser = commands.add_parser(
        "collect", help="run every source that is due", description=collect.DESCRIPTION
    )
    collect.add_arguments(collect_parser)
    collect_parser.set_defaults(command_parser=collect_parser)

    status_parser = commands.add_parser(
        "status",
        help="last runs, problems, next runs and the scheduled task",
        description="Show whether the collector is doing its job: the last run of each source, "
        "problems, when each source runs next and the state of the scheduled task. "
        "Reads only; asks no API. Exit code 1 if a source has a problem.",
    )
    status_parser.set_defaults(command_parser=status_parser)

    top_parser = commands.add_parser(
        "top",
        help="top games of the newest Twitch, Kick and Steam snapshots",
        description="Print the top games of the newest snapshots in the database. "
        "Reads only; asks no API.",
    )
    top_parser.add_argument("source", nargs="?", choices=show.TOP_SOURCES,
                            help="only this source (default: all three)")
    top_parser.add_argument("--lang", metavar="CODE",
                            help="Twitch and Kick: only this language, "
                            "'all' or a code such as 'tr' (default: the languages in config.toml)")
    top_parser.add_argument("-n", type=collect.positive_int, default=show.TOP_N, metavar="N",
                            help=f"rows per table (default: {show.TOP_N})")
    top_parser.set_defaults(command_parser=top_parser)

    trends_parser = commands.add_parser(
        "trends",
        help="which games gained or lost audience: last D days vs the D days before",
        description="Compare each game's average audience in the last D days with the D days "
        "before, from the snapshots in the database. A snapshot a game is missing from counts "
        "as 0. Until both periods have snapshots, shows the most watched games instead. "
        "Reads only; asks no API.",
    )
    trends_parser.add_argument("source", nargs="?", choices=trends.SOURCES,
                               help="only this source (default: all three)")
    trends_parser.add_argument("--lang", metavar="CODE",
                               help="Twitch and Kick: only this language, 'all' or a code such "
                               "as 'tr' (default: the languages in config.toml)")
    trends_parser.add_argument("--days", type=collect.positive_int, default=trends.DEFAULT_DAYS,
                               metavar="D",
                               help=f"length of each period (default: {trends.DEFAULT_DAYS})")
    trends_parser.add_argument("--falling", action="store_true",
                               help="biggest losses instead of biggest gains")
    trends_parser.add_argument("-n", type=collect.positive_int, default=trends.TOP_N, metavar="N",
                               help=f"rows per table (default: {trends.TOP_N})")
    trends_parser.set_defaults(command_parser=trends_parser)

    genres_parser = commands.add_parser(
        "genres",
        help="audience by genre (or theme, game mode, perspective, Steam tag)",
        description="Sum each game's average audience (as in `radar trends`) over its genres: "
        "Twitch all languages, Twitch + Kick in the local language, and Steam players, each "
        "with its share and its change against the D days before. A game counts in each of "
        "its genres. Genres, themes, modes and perspectives come from IGDB, tags from "
        "SteamSpy. Reads only; asks no API.",
    )
    genres_parser.add_argument("--by", choices=genres.KINDS, default="genre",
                               help="what to group by (default: genre)")
    genres_parser.add_argument("--sort", choices=genres.COLUMNS, default="global",
                               help="column to order by: global (Twitch all languages), local "
                               "(Twitch + Kick in [kick] language, tr) or steam "
                               "(default: global)")
    genres_parser.add_argument("--rising", action="store_true",
                               help="order by the largest gain in percent in the --sort column")
    genres_parser.add_argument("--days", type=collect.positive_int, default=trends.DEFAULT_DAYS,
                               metavar="D",
                               help=f"length of each period (default: {trends.DEFAULT_DAYS})")
    genres_parser.add_argument("-n", type=collect.positive_int, default=genres.TOP_N, metavar="N",
                               help=f"rows (default: {genres.TOP_N})")
    genres_parser.set_defaults(command_parser=genres_parser)

    complaints_parser = commands.add_parser(
        "complaints",
        help="what players complain about in negative Steam reviews (language model API)",
        description="show (the default) prints the newest results; asks no API. run picks "
        "the negative Steam reviews of the last days, estimates the cost, and sends one "
        "batch to the language model API if the monthly budget in config.toml allows it; "
        "run again later to collect the answers. The model only names the complaints and "
        "lists which reviews make them: every count comes from the database.",
    )
    complaints_parser.add_argument("action", nargs="?", choices=complaints.ACTIONS,
                                   default="show", help="show or run (default: show)")
    complaints_parser.add_argument("--dry-run", action="store_true",
                                   help="run: show what would be sent and the estimated cost, "
                                   "send nothing")
    complaints_parser.add_argument("--limit", type=collect.positive_int, metavar="N",
                                   help="run: send only the N games with the most reviews")
    complaints_parser.add_argument("--force", action="store_true",
                                   help="run: send even if the last batch is less than "
                                   "min_days_between_runs old (the budget still applies)")
    complaints_parser.add_argument("--wait", type=float, metavar="MIN",
                                   default=complaints.DEFAULT_WAIT_MINUTES,
                                   help="run: minutes to wait for the answers "
                                   f"(default: {complaints.DEFAULT_WAIT_MINUTES:g})")
    complaints_parser.add_argument("-n", type=collect.positive_int, metavar="N",
                                   default=complaints.SHOW_GAMES,
                                   help=f"show: games to list (default: {complaints.SHOW_GAMES})")
    complaints_parser.add_argument("--game", metavar="NAME",
                                   help="show: every theme of the games whose name contains "
                                   "NAME")
    complaints_parser.set_defaults(command_parser=complaints_parser)

    report_parser = commands.add_parser(
        "report",
        help="write this week's report: games, genres, reviews, gaps (Markdown)",
        description="Write a report of the last D days to reports/YYYY-Www.md in the home "
        "folder, named after this week: biggest gains and losses, genres and Steam tags, "
        "negative reviews, the newest complaint analysis if there is one, and a gap section "
        "for a solo developer, marked as a hypothesis. A second run in the same week replaces "
        "the file, and so does the collector, which writes the report of the whole week after "
        "Monday 00:00. Every number is counted from the database; no API is asked.",
    )
    report_parser.add_argument("--days", type=collect.positive_int, default=trends.DEFAULT_DAYS,
                               metavar="D",
                               help=f"length of each period (default: {trends.DEFAULT_DAYS})")
    report_parser.set_defaults(command_parser=report_parser)

    schedule_parser = commands.add_parser(
        "schedule",
        help="register or remove the hourly Windows task",
        description=f'Register (on) or remove (off) the Task Scheduler task "{schedule.TASK_NAME}" '
        "that runs `radar collect` every hour. Needs a terminal started as administrator; "
        "without one, prints the PowerShell to paste into such a terminal.",
    )
    schedule_parser.add_argument("action", choices=("on", "off"))
    schedule_parser.set_defaults(command_parser=schedule_parser)
    return parser


def open_existing_database(config: dict) -> sqlite3.Connection | None:
    """The database in the home folder, or None (with a message) if there is none yet."""
    db_path = home_path(config["paths"]["db"])
    if not db_path.is_file():
        print(f"No database yet at {db_path}. Run `radar setup` first.")
        return None
    return db.connect(db_path)


def run_top(args: argparse.Namespace) -> int:
    """Print the newest snapshots. Exit code 1 if there is nothing to show yet."""
    if args.source == "steam" and args.lang:
        args.command_parser.error("--lang is for twitch and kick; Steam has no language")
    config = load_config()
    conn = open_existing_database(config)
    if conn is None:
        return 1
    try:
        sources = (args.source,) if args.source else show.TOP_SOURCES
        printed = show.show_latest(conn, config, sources, args.lang, args.n)
    finally:
        conn.close()
    return 0 if printed else 1


def run_trends(args: argparse.Namespace) -> int:
    """Print the trend tables. Exit code 1 if there is nothing to show yet."""
    if args.source == "steam" and args.lang:
        args.command_parser.error("--lang is for twitch and kick; Steam has no language")
    config = load_config()
    conn = open_existing_database(config)
    if conn is None:
        return 1
    try:
        sources = (args.source,) if args.source else trends.SOURCES
        printed = trends.show_trends(
            conn, config, sources, args.lang, args.n, args.days, args.falling
        )
    finally:
        conn.close()
    return 0 if printed else 1


def run_genres(args: argparse.Namespace) -> int:
    """Print the genre table. Exit code 1 if there is nothing to show yet."""
    config = load_config()
    conn = open_existing_database(config)
    if conn is None:
        return 1
    try:
        shown = genres.show_genres(
            conn, config, args.by, args.sort, args.rising, args.n, args.days
        )
    finally:
        conn.close()
    return 0 if shown else 1


def run_complaints(args: argparse.Namespace) -> int:
    """`radar complaints show|run`; see complaints.py."""
    run_only = ("--dry-run", args.dry_run), ("--limit", args.limit), ("--force", args.force)
    if args.action == "show":
        used = [flag for flag, value in run_only if value]
        if used:
            args.command_parser.error(f"{', '.join(used)} only go with `run`")
    elif args.game:
        args.command_parser.error("--game only goes with `show`")
    config = load_config()
    conn = open_existing_database(config)
    if conn is None:
        return 1
    try:
        db.init_db(conn)  # adds the complaint tables to a database made by an older version
        if args.action == "run":
            return complaints.run_complaints(
                conn, config, dry_run=args.dry_run, limit=args.limit, force=args.force,
                wait_minutes=args.wait,
            )
        shown = complaints.show_complaints(conn, config, args.n, args.game)
    finally:
        conn.close()
    return 0 if shown else 1


def run_report(args: argparse.Namespace) -> int:
    """Write the report file. Exit code 1 if there is nothing to report yet."""
    config = load_config()
    conn = open_existing_database(config)
    if conn is None:
        return 1
    try:
        db.init_db(conn)  # adds the newer tables to a database made by an older version
        path = report.write_report(conn, config, args.days)
    finally:
        conn.close()
    if path is None:
        print(f"No snapshots in the last {trends.span(args.days)}: nothing to report yet.")
        return 1
    print(f"Wrote {path}")
    return 0


def run_status() -> int:
    config = load_config()
    return status.show_status(
        config, find_home(), home_path(config["paths"]["db"]), schedule.task_info()
    )


def main(argv: list[str] | None = None) -> int:
    collect.replace_unprintable_output()
    args = build_parser().parse_args(argv)
    if args.command == "collect":
        collect.check_arguments(args.command_parser, args)
        return collect.run(args)
    if args.command == "setup":
        return setup.run_setup()
    if args.command == "status":
        return run_status()
    if args.command == "schedule":
        return schedule.schedule_on(home()) if args.action == "on" else schedule.schedule_off()
    if args.command == "trends":
        return run_trends(args)
    if args.command == "genres":
        return run_genres(args)
    if args.command == "complaints":
        return run_complaints(args)
    if args.command == "report":
        return run_report(args)
    return run_top(args)


if __name__ == "__main__":
    raise SystemExit(main())
