"""Main program: `radar collect`, or `uv run python -m radar.collect` from the cloned repo.

Without options it runs every source that is due, in this order:

  twitch    live viewers and channels               every live_interval_hours
  kick      live viewers and channels (Turkish)     every live_interval_hours
  igdb      link Kick to Twitch, find Steam app ids every live_interval_hours (after both)
  steam     current Steam players                   every live_interval_hours (after igdb)
  reviews   new Steam reviews                       every reviews_interval_hours
  steamspy  owners range, price, tags               every steamspy_interval_days
  report    the weekly report of the week that ended  first call after Monday 00:00 local time

A source is due when its last successful run started at least its interval ago, minus
grace_minutes (so it does not skip a turn when the scheduler fires a little early, or when it
started late in the previous call behind slower sources). The report has no grace: it is due
from Monday 00:00 (local time) of the week after its last successful run, and covers the week
that ended then. A failed run does not count: a source whose scheduled run failed stays due,
and runs again at the next call. Each source runs on its own: an error is logged and recorded,
and the next source still runs. Every source, run or skipped, gets a row in `runs`.

Options:
  --init-db        create the database and its tables, then stop
  --force          run every source now, due or not
  --source NAME    run one source now, due or not, and print its top-10 tables
  --max-pages N    with --source twitch: pages of 100 streams per game (a test run)
  --max-apps N     with --source reviews: only the first N Steam apps (a test run)

Test runs (--max-pages, --max-apps) are not recorded in `runs`, so they do not delay the
schedule. Logs go to the console and to logs/collect-YYYY-MM-DD.log. The exit code is 1 if any
source failed, else 0.
"""

import argparse
import logging
import re
import sqlite3
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from radar import db, report, show
from radar.config import home_path, load_config
from radar.sources import igdb, kick, steam, steamspy, twitch

log = logging.getLogger("radar.collect")


# --- Sources -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Options:
    """Limits for a test run; None means the normal, full run."""

    max_pages: int | None = None  # Twitch all-languages: pages per game
    max_apps: int | None = None  # Steam reviews: first N apps


@dataclass(frozen=True)
class Source:
    name: str
    interval: Callable[[dict[str, Any]], timedelta]  # from config.toml [schedule]
    collect: Callable[[sqlite3.Connection, dict[str, Any], Options], Any]
    rows: Callable[[Any], int]  # rows written (or changed), from collect()'s result
    show: Callable[[sqlite3.Connection, dict[str, Any], Any], None]
    # When the source is due again after a successful run that started at the given time, if
    # not `interval` later.
    due_after: Callable[[datetime], datetime] | None = None
    grace: bool = True  # due grace_minutes early (see the module docstring)


def live_interval(config: dict[str, Any]) -> timedelta:
    return timedelta(hours=config["schedule"]["live_interval_hours"])


def reviews_interval(config: dict[str, Any]) -> timedelta:
    return timedelta(hours=config["schedule"]["reviews_interval_hours"])


def steamspy_interval(config: dict[str, Any]) -> timedelta:
    return timedelta(days=config["schedule"]["steamspy_interval_days"])


def weekly(config: dict[str, Any]) -> timedelta:
    return timedelta(days=7)


def write_weekly_report(conn: sqlite3.Connection, config: dict[str, Any], options: Options):
    path = report.write_last_week(conn, config)
    if path is None:
        log.info("report: the week that ended has no snapshots, so there is no report")
    else:
        log.info("report: wrote %s", path)
    return path


def show_report(conn: sqlite3.Connection, config: dict[str, Any], path: Path | None) -> None:
    print(f"Wrote {path}" if path else "The week that ended has no snapshots: no report.")


def igdb_changes(result: igdb.CollectResult) -> int:
    """Rows changed: links, is_game updates, Steam app ids and IGDB ids in `games`, and games
    whose IGDB details (igdb_games) were stored."""
    return (sum(result.linked.values()) + result.is_game_changed
            + result.steam_from_igdb + result.steam_from_overrides + result.igdb_from_steam
            + result.details_checked)


SOURCES: tuple[Source, ...] = (
    Source(
        "twitch", live_interval,
        lambda conn, config, o: twitch.collect(
            conn, config, twitch.Credentials.from_env(), max_pages=o.max_pages),
        lambda r: r.rows_written, show.show_twitch,
    ),
    Source(
        "kick", live_interval,
        lambda conn, config, o: kick.collect(conn, config, kick.Credentials.from_env()),
        lambda r: r.rows_written, show.show_kick,
    ),
    Source(
        "igdb", live_interval,  # IGDB uses the Twitch app credentials
        lambda conn, config, o: igdb.collect(conn, config, twitch.Credentials.from_env()),
        igdb_changes, show.show_igdb,
    ),
    Source(
        "steam", live_interval,
        lambda conn, config, o: steam.collect(conn, config),
        lambda r: r.rows_written, show.show_steam,
    ),
    Source(
        "reviews", reviews_interval,
        lambda conn, config, o: steam.collect_reviews(conn, config, max_apps=o.max_apps),
        lambda r: r.rows_written, show.show_reviews,
    ),
    Source(
        "steamspy", steamspy_interval,
        lambda conn, config, o: steamspy.collect(conn, config),
        lambda r: r.rows_written, show.show_steamspy,
    ),
    Source(
        "report", weekly, write_weekly_report, lambda path: 1 if path else 0, show_report,
        due_after=report.next_week_start, grace=False,
    ),
)
SOURCE_BY_NAME = {source.name: source for source in SOURCES}


# --- Running sources -----------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    source: str
    status: str  # "ok", "error" or "skipped"
    rows_written: int = 0
    seconds: float = 0.0
    error: str | None = None
    next_due: datetime | None = None  # for "skipped"
    result: Any = None  # what the source's collect() returned, for "ok"


def iso(moment: datetime) -> str:
    """UTC ISO 8601, as stored in the database."""
    return moment.astimezone(UTC).replace(microsecond=0).isoformat()


def local(moment: datetime) -> str:
    """Local time for log messages, matching the local timestamps at the start of each line."""
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def describe_error(exc: BaseException) -> str:
    """One line for `runs.error`: the error type and message, query strings removed from URLs
    (no key is ever sent in a URL, but this keeps the record clean), at most 500 characters."""
    text = f"{type(exc).__name__}: {exc}"
    text = re.sub(r"(https?://[^\s'\"?]+)\?[^\s'\"]*", r"\1", text)
    text = " ".join(text.split())
    return text[:500]


def next_due_time(conn: sqlite3.Connection, source: Source, config: dict[str, Any]) -> datetime | None:
    """When the source is due again: its last successful start plus its interval (or what
    its due_after says). None if it never succeeded, which means it is due now."""
    last = db.last_ok_run_start(conn, source.name)
    if last is None:
        return None
    started = datetime.fromisoformat(last)
    if source.due_after is not None:
        return source.due_after(started)
    return started + source.interval(config)


def grace_of(source: Source, config: dict[str, Any]) -> timedelta:
    """How early the source counts as due."""
    return timedelta(minutes=config["schedule"]["grace_minutes"] if source.grace else 0)


def run_one(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    source: Source,
    options: Options,
    *,
    record: bool,
    clock: Callable[[], datetime],
    timer: Callable[[], float],
) -> Outcome:
    """Run one source, catching any error, and record the run in `runs` if `record`."""
    run_id = db.start_run(conn, source.name, iso(clock())) if record else None
    log.info("%s: starting", source.name)
    start = timer()
    try:
        result = source.collect(conn, config, options)
    except Exception as exc:  # one failing source must not stop the others
        seconds = timer() - start
        error = describe_error(exc)
        if conn.in_transaction:  # sources roll back their own writes; this is a safety net
            conn.rollback()
        log.error("%s: failed after %.0f s: %s", source.name, seconds, error, exc_info=exc)
        if run_id is not None:
            db.finish_run(conn, run_id, iso(clock()), "error", 0, error)
        return Outcome(source.name, "error", seconds=seconds, error=error)

    seconds = timer() - start
    rows = source.rows(result)
    if run_id is not None:
        db.finish_run(conn, run_id, iso(clock()), "ok", rows)
    log.info("%s: ok, %d rows in %.0f s", source.name, rows, seconds)
    return Outcome(source.name, "ok", rows, seconds, result=result)


def run_sources(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    sources: tuple[Source, ...] | list[Source],
    *,
    force: bool = False,
    record: bool = True,
    options: Options = Options(),
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    timer: Callable[[], float] = time.monotonic,
) -> list[Outcome]:
    """Run the sources in order: those that are due, or all of them with `force`."""
    outcomes: list[Outcome] = []
    for source in sources:
        if not force:
            grace = grace_of(source, config)
            next_due = next_due_time(conn, source, config)
            now = clock()
            if next_due is not None and now < next_due - grace:
                if record:
                    db.record_skipped(conn, source.name, iso(now))
                log.info("%s: not due until %s (local time, minus %d minutes grace)",
                         source.name, local(next_due), grace.total_seconds() // 60)
                outcomes.append(Outcome(source.name, "skipped", next_due=next_due))
                continue
        outcomes.append(
            run_one(conn, config, source, options, record=record, clock=clock, timer=timer)
        )
    return outcomes


def log_summary(outcomes: list[Outcome]) -> None:
    log.info("Run summary:")
    log.info("  %-9s %-8s %8s %8s  %s", "source", "status", "rows", "seconds", "note")
    for o in outcomes:
        if o.status == "skipped":
            rows, seconds, note = "-", "-", f"due {local(o.next_due)}" if o.next_due else ""
        else:
            rows = f"{o.rows_written:,}" if o.status == "ok" else "-"
            seconds, note = f"{o.seconds:.0f}", o.error or ""
        log.info("  %-9s %-8s %8s %8s  %s", o.source, o.status, rows, seconds, note)


# --- Program -------------------------------------------------------------------------------


DESCRIPTION = ("Collect game data from Twitch, Kick and Steam into SQLite. "
               "Without options, runs every source that is due.")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """The options of this program; `radar collect` (cli.py) uses the same ones."""
    parser.add_argument("--init-db", action="store_true",
                        help="create the database and its tables, then stop")
    parser.add_argument("--force", action="store_true",
                        help="run every source now, due or not")
    parser.add_argument("--source", choices=list(SOURCE_BY_NAME),
                        help="run this source now, due or not, and print its tables")
    parser.add_argument("--max-pages", type=positive_int, metavar="N",
                        help="with --source twitch: pages of 100 streams per game "
                        "(a test run, not recorded in runs)")
    parser.add_argument("--max-apps", type=positive_int, metavar="N",
                        help="with --source reviews: only the first N Steam apps "
                        "(a test run, not recorded in runs)")


def check_arguments(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Stop with a usage error for option combinations that make no sense."""
    if args.max_pages is not None and args.source != "twitch":
        parser.error("--max-pages needs --source twitch")
    if args.max_apps is not None and args.source != "reviews":
        parser.error("--max-apps needs --source reviews")
    if args.force and args.source:
        parser.error("use either --force or --source")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="radar.collect", description=DESCRIPTION)
    add_arguments(parser)
    args = parser.parse_args(argv)
    check_arguments(parser, args)
    return args


def positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def setup_logging(log_dir: Path) -> Path:
    """Log to the console and to logs/collect-YYYY-MM-DD.log (local date). Returns the file."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"collect-{datetime.now():%Y-%m-%d}.log"
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
    console = logging.StreamHandler()
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in (console, file_handler):
        handler.setFormatter(formatter)
        root.addHandler(handler)
    # httpx logs every request at INFO level; keep only its warnings.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    return log_file


def open_database(config: dict[str, Any]) -> sqlite3.Connection:
    """Open data/radar.db and make sure all tables exist."""
    conn = db.connect(home_path(config["paths"]["db"]))
    db.init_db(conn)
    return conn


def replace_unprintable_output() -> None:
    """A game name the console cannot show becomes "?" instead of crashing the program."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")


def main(argv: list[str] | None = None) -> int:
    replace_unprintable_output()
    return run(parse_args(argv))


def run(args: argparse.Namespace) -> int:
    """Run with parsed options; returns the exit code (1 if any source failed)."""
    config = load_config()
    setup_logging(home_path(config["paths"]["logs"]))

    conn = open_database(config)
    try:
        if args.init_db:
            tables = db.list_tables(conn)
            print(f"Database ready: {home_path(config['paths']['db'])}")
            print(f"Tables ({len(tables)}): {', '.join(tables)}")
            return 0

        options = Options(max_pages=args.max_pages, max_apps=args.max_apps)
        record = options == Options()
        if not record:
            log.info("Test run: not recorded in the runs table")

        if args.source:
            outcomes = run_sources(conn, config, [SOURCE_BY_NAME[args.source]], force=True,
                                   record=record, options=options)
            (outcome,) = outcomes
            if outcome.status == "ok":
                SOURCE_BY_NAME[args.source].show(conn, config, outcome.result)
        else:
            outcomes = run_sources(conn, config, SOURCES, force=args.force, record=record)
        log_summary(outcomes)
    finally:
        conn.close()
    return 1 if any(o.status == "error" for o in outcomes) else 0


if __name__ == "__main__":
    raise SystemExit(main())
