"""`radar trends`: which games gained or lost audience between two periods.

Each source is measured in snapshots, one every few hours. For a period, a game's average is
the sum of its counts divided by the number of snapshots taken in that period, so a snapshot
the game is missing from counts as 0. On Kick and in Twitch's single-language scans that is
the truth (nobody streamed it then); on Twitch "all languages" it means "below the top list".
Both periods follow the same rule, so they stay comparable.

Steam is different: a game is measured only from the day the collector first saw it on a
stream, so a missing count means "not measured", not 0. A Steam average covers only the
snapshots that measured the game, and a game measured in less than half of the snapshots of
either period has no "before": it would look like it is growing only because it was found.

Reads only; asks no API.
"""

import dataclasses
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from radar import db
from radar.sources import twitch

DEFAULT_DAYS = 7
# Used when config.toml has no [trends] section (a copy made before it existed).
DEFAULT_MIN_AVERAGE = 100
TOP_N = 10
SOURCES = ("twitch", "kick", "steam")
MIN_MEASURED = 0.5  # share of a period's Steam snapshots a game needs to be compared


@dataclass(frozen=True)
class Period:
    start: datetime  # inclusive, UTC
    end: datetime  # exclusive, UTC

    def bounds(self) -> tuple[str, str]:
        """Start and end as stored in the database (ISO 8601, UTC)."""
        return self.start.isoformat(), self.end.isoformat()

    def local(self) -> str:
        fmt = "%Y-%m-%d %H:%M"
        return f"{self.start.astimezone().strftime(fmt)} .. {self.end.astimezone().strftime(fmt)}"


def last_periods(days: int, now: datetime | None = None) -> tuple[Period, Period]:
    """The last `days` days up to now, and the `days` days before them."""
    end = (now or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
    current = Period(end - timedelta(days=days), end)
    return current, Period(current.start - timedelta(days=days), current.start)


@dataclass(frozen=True)
class GameTrend:
    key: str  # twitch_game_id, kick_category_id or (Steam) the game's main app id, as text
    name: str
    average: float  # average audience per snapshot in this period
    # The same in the previous period. None if there is nothing to compare with: the period has
    # no snapshots or (Steam) the game was measured too rarely in one of the two periods.
    previous: float | None
    channels: float  # average live channels per snapshot in this period (0 for Steam)
    seen: int  # snapshots of this period with the game live (Steam: measured)
    capped: bool  # some counts of this period are lower bounds (page limit reached)

    @property
    def change(self) -> float | None:
        return None if self.previous is None else self.average - self.previous

    @property
    def change_ratio(self) -> float | None:
        """+0.25 = 25% more than before. None if there is nothing (or 0) to compare with."""
        return self.average / self.previous - 1 if self.previous else None


@dataclass(frozen=True)
class TrendTable:
    source: str  # "twitch", "kick" or "steam"
    language: str | None  # None for Steam
    current: Period
    previous: Period
    snapshots: int
    previous_snapshots: int
    games: list[GameTrend]  # every game seen in either period, highest average first

    @property
    def comparable(self) -> bool:
        return self.snapshots > 0 and self.previous_snapshots > 0


def compare(
    now: list[db.PeriodTotal],
    snapshots: int,
    before: list[db.PeriodTotal],
    previous_snapshots: int,
    missing_is_zero: bool = True,
) -> list[GameTrend]:
    """Turn the sums of two periods into averages, highest average of this period first.
    `missing_is_zero`: a snapshot without the game counts as 0; if not (Steam), it is skipped."""

    def average(total: db.PeriodTotal | None, count: int) -> float:
        divisor = count if missing_is_zero else (total.seen if total else 0)
        return total.audience / divisor if total and divisor else 0.0

    def measured(total: db.PeriodTotal | None, count: int) -> bool:
        return missing_is_zero or (total is not None and total.seen >= MIN_MEASURED * count)

    now_by_key = {total.key: total for total in now}
    before_by_key = {total.key: total for total in before}
    games = []
    for key in now_by_key.keys() | before_by_key.keys():
        this = now_by_key.get(key)
        last = before_by_key.get(key)
        previous = None
        if previous_snapshots and measured(this, snapshots) and measured(last, previous_snapshots):
            previous = average(last, previous_snapshots)
        games.append(GameTrend(
            key=key,
            name=(this or last).name or f"app {key}",
            average=average(this, snapshots),
            previous=previous,
            channels=this.channels / snapshots if this else 0.0,
            seen=this.seen if this else 0,
            capped=this.capped if this else False,
        ))
    return sorted(games, key=lambda game: (-game.average, game.name))


def steam_by_game(totals: list[db.PeriodTotal], config: dict[str, Any]) -> list[db.PeriodTotal]:
    """Add the extra Steam apps from config.toml to their game, so a game is one row. The row
    keeps the app id of the game's own app (the one in `games`)."""
    owner = {
        str(appid): name
        for name, ids in config.get("steam_extra_apps", {}).items()
        for appid in ids
    }
    # Own apps first, so an extra app always finds its game's row already there.
    ordered = sorted(totals, key=lambda total: total.name is None)
    by_game: dict[str, db.PeriodTotal] = {}
    for total in ordered:
        name = total.name or owner.get(total.key) or f"app {total.key}"
        known = by_game.get(name)
        if known is None:
            by_game[name] = dataclasses.replace(total, name=name)
        else:
            by_game[name] = dataclasses.replace(
                known, audience=known.audience + total.audience, seen=max(known.seen, total.seen)
            )
    return list(by_game.values())


def load_table(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    source: str,
    language: str | None,
    current: Period,
    previous: Period,
) -> TrendTable:
    """Averages of one source (in one language) for both periods."""
    if source == "twitch":
        table = "twitch_snapshots"
        if language == twitch.ALL_LANGUAGES:
            page_limit = config["twitch"]["max_stream_pages_per_game"]
        else:
            page_limit = config["twitch"]["max_pages_per_language_scan"]

        def totals(period: Period) -> list[db.PeriodTotal]:
            rows = db.twitch_period_totals(conn, *period.bounds(), language)
            return [dataclasses.replace(r, capped=r.max_pages >= page_limit) for r in rows]
    elif source == "kick":
        table = "kick_snapshots"

        def totals(period: Period) -> list[db.PeriodTotal]:
            return db.kick_period_totals(conn, *period.bounds(), language)
    else:
        table = "steam_snapshots"

        def totals(period: Period) -> list[db.PeriodTotal]:
            return steam_by_game(db.steam_period_totals(conn, *period.bounds()), config)

    snapshots = db.snapshot_count(conn, table, *current.bounds(), language)
    previous_snapshots = db.snapshot_count(conn, table, *previous.bounds(), language)
    games = compare(totals(current), snapshots, totals(previous), previous_snapshots,
                    missing_is_zero=source != "steam")
    return TrendTable(source, language, current, previous, snapshots, previous_snapshots, games)


def most_watched(table: TrendTable, limit: int) -> list[GameTrend]:
    return [game for game in table.games if game.average > 0][:limit]


def biggest_changes(
    table: TrendTable, min_average: float, limit: int, falling: bool = False
) -> list[GameTrend]:
    """Games with the biggest gain (or loss) in average audience. Games below `min_average`
    in both periods are left out: their ups and downs are mostly noise."""
    sign = -1 if falling else 1
    moved = [
        game for game in table.games
        if game.change is not None and sign * game.change > 0
        and max(game.average, game.previous or 0.0) >= min_average
    ]
    return sorted(moved, key=lambda game: (-sign * game.change, game.name))[:limit]


def not_compared(table: TrendTable, min_average: float) -> int:
    """How many games of at least `min_average` a comparable table cannot compare."""
    if not table.comparable:
        return 0
    return sum(game.previous is None and game.average >= min_average for game in table.games)


def not_compared_note(count: int) -> str:
    return (f"{count:,} more {'game was' if count == 1 else 'games were'} measured too rarely in "
            "one of the two periods to be compared (Steam measures a game only once it was seen "
            "on a stream).")


# --- Printing ------------------------------------------------------------------------------


def span(days: int) -> str:
    return "1 day" if days == 1 else f"{days} days"


def title(source: str, language: str | None) -> str:
    if source == "steam":
        return "Steam, current players"
    name = source.capitalize()
    if language == twitch.ALL_LANGUAGES:
        return f"{name}, all languages (games in Twitch's top list)"
    return f"{name}, language={language} (every live stream)"


def print_rows(table: TrendTable, rows: list[GameTrend]) -> None:
    unit = "Players" if table.source == "steam" else "Viewers"
    channels = table.source != "steam"
    print(
        f"{'#':>4}  {'Game':<36} {unit:>10}  {'Before':>10} {'Change':>10} {'%':>6}"
        + (f" {'Channels':>9}" if channels else "")
        + f" {'Seen':>6}"
    )
    for rank, game in enumerate(rows, start=1):
        if game.previous is None:
            before = change = ratio = "-"
        else:
            before = f"{round(game.previous):,}"
            change = f"{round(game.change):+,}"
            if game.change_ratio is not None:
                ratio = f"{game.change_ratio:+.0%}"
            else:
                ratio = "new" if game.average > 0 else "-"
        mark = "+" if game.capped else " "
        print(
            f"{rank:>4}  {game.name[:36]:<36} {round(game.average):>10,}{mark} "
            f"{before:>10} {change:>10} {ratio:>6}"
            + (f" {round(game.channels):>9,}" if channels else "")
            + f" {f'{game.seen}/{table.snapshots}':>6}"
        )


def print_table(
    table: TrendTable, days: int, min_average: float, limit: int, falling: bool
) -> list[GameTrend]:
    """Print one source's table. Returns the rows shown."""
    print(f"\n{title(table.source, table.language)}: average per snapshot")
    print(f"  last {span(days)}:   {table.current.local()} (local time), "
          f"{table.snapshots} snapshots")
    print(f"  {span(days)} before: {table.previous.local()}, "
          f"{table.previous_snapshots} snapshots")
    unit = "players" if table.source == "steam" else "viewers"
    if not table.comparable:
        print(f"  Nothing to compare with yet: the most {'played' if unit == 'players' else 'watched'}"
              f" games of the last {span(days)}.")
        rows = most_watched(table, limit)
    else:
        rows = biggest_changes(table, min_average, limit, falling)
        what = "losses" if falling else "gains"
        print(f"  Biggest {what} in average {unit} "
              f"(games averaging at least {min_average:,} in one of the two periods):")
        if not rows:
            print(f"  No game {'lost' if falling else 'gained'} {unit}.")
    if rows:
        print_rows(table, rows)
    if skipped := not_compared(table, min_average):
        print(f"  {not_compared_note(skipped)}")
    return rows


def measures(
    config: dict[str, Any], sources: tuple[str, ...], language: str | None
) -> list[tuple[str, str | None]]:
    """(source, language) of every table to print, in order."""
    result: list[tuple[str, str | None]] = []
    if "twitch" in sources:
        result += [("twitch", lang) for lang in ([language] if language else config["twitch"]["languages"])]
    if "kick" in sources:
        result.append(("kick", language or config["kick"]["language"]))
    if "steam" in sources:
        result.append(("steam", None))
    return result


def min_average(config: dict[str, Any]) -> float:
    return config.get("trends", {}).get("min_average", DEFAULT_MIN_AVERAGE)


def show_trends(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    sources: tuple[str, ...] = SOURCES,
    language: str | None = None,
    limit: int = TOP_N,
    days: int = DEFAULT_DAYS,
    falling: bool = False,
    now: datetime | None = None,
) -> int:
    """Print one table per source (and language). Returns how many tables were printed."""
    current, previous = last_periods(days, now)
    floor = min_average(config)
    printed = 0
    capped_shown = False
    for source, lang in measures(config, sources, language):
        table = load_table(conn, config, source, lang, current, previous)
        if table.snapshots == 0:
            print(f"\n{title(source, lang)}: no snapshots in the last {span(days)}.")
            continue
        rows = print_table(table, days, floor, limit, falling)
        capped_shown = capped_shown or any(game.capped for game in rows)
        printed += 1
    if printed:
        print("\nAverages are per snapshot. A snapshot without the game counts as 0 (on Twitch "
              "all languages: it was below the top list); on Steam it is skipped, because the "
              "game was not measured.\nSeen = snapshots of the last "
              f"{span(days)} with the game live.")
        if capped_shown:
            print("+ = page limit reached in a snapshot: the real counts may be higher.")
    return printed
