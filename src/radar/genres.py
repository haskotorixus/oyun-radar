"""`radar genres`: audience by genre, theme, game mode, player perspective or Steam tag.

Each game's averages come from trends.py (last D days and the D days before). A genre's
audience is the sum over its games; its change covers only the games that can be compared (on
Steam a newly found game has no "before"). A game with several genres counts in each of them,
so the shares add up to more than 100%.

Three columns:
- global: Twitch, all languages (games in Twitch's top list)
- local:  Twitch and Kick in the language of [kick] language in config.toml (tr), every
          live stream
- steam:  Steam current players

Genres, themes, modes and perspectives come from IGDB (igdb_traits, games with an IGDB id);
tags are each Steam game's most voted SteamSpy tags, leaving out those listed in config.toml
[genres] ignore_tags. Reads only; asks no API.
"""

import json
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from radar import db, trends
from radar.sources import twitch

KINDS = ("genre", "theme", "mode", "perspective", "tag")
COLUMNS = ("global", "local", "steam")
# SteamSpy lists up to 20 tags per game; the first few (most votes) describe it best.
TAGS_PER_GAME = 5
TOP_N = 25

KIND_TITLES = {
    "genre": "Genres (IGDB)",
    "theme": "Themes (IGDB)",
    "mode": "Game modes (IGDB)",
    "perspective": "Player perspectives (IGDB)",
    "tag": f"Steam tags (top {TAGS_PER_GAME} SteamSpy tags of each game)",
}


@dataclass
class Audience:
    average: float = 0.0  # sum of the games' averages in the last D days
    compared: float = 0.0  # the part of it from games that have a "before"
    previous: float = 0.0  # the same games in the D days before

    def add(self, game: trends.GameTrend) -> None:
        self.average += game.average
        if game.previous is not None:
            self.compared += game.average
            self.previous += game.previous

    def change_ratio(self) -> float | None:
        return self.compared / self.previous - 1 if self.previous else None

    def is_new(self) -> bool:
        """It has an audience now and had none before."""
        return self.compared > 0 and not self.previous


@dataclass
class TraitRow:
    name: str
    games: set[int] = field(default_factory=set)  # games rows live in the last D days
    audience: dict[str, Audience] = field(
        default_factory=lambda: {column: Audience() for column in COLUMNS}
    )


@dataclass
class GenreReport:
    kind: str
    days: int
    current: trends.Period
    previous: trends.Period
    local_language: str
    rows: list[TraitRow]  # one per genre (or tag ...), not sorted
    unknown: TraitRow  # games without any genre (tag ...)
    totals: dict[str, Audience]  # every game, for the shares
    snapshots: dict[str, int]  # column -> snapshots in the last D days (summed over its tables)
    comparable: dict[str, bool]  # column -> both periods have snapshots in all its tables
    ignored: tuple[str, ...] = ()  # Steam tags left out (kind "tag" only)


def column_measures(config: dict[str, Any]) -> dict[str, list[tuple[str, str | None]]]:
    local = config["kick"]["language"]
    local_measures: list[tuple[str, str | None]] = []
    if local in config["twitch"]["languages"]:
        local_measures.append(("twitch", local))
    local_measures.append(("kick", local))
    return {
        "global": [("twitch", twitch.ALL_LANGUAGES)],
        "local": local_measures,
        "steam": [("steam", None)],
    }


def ignored_tags(config: dict[str, Any]) -> tuple[str, ...]:
    """Steam tags that say little about the kind of game ([genres] ignore_tags)."""
    return tuple(config.get("genres", {}).get("ignore_tags", []))


def top_tags(
    tags_json: str, limit: int = TAGS_PER_GAME, ignore: Collection[str] = ()
) -> list[str]:
    """The most voted tags of a SteamSpy tag object, e.g. {"RPG": 900, "Indie": 300}. Tags in
    `ignore` are skipped, so the next most voted ones take their place."""
    tags = json.loads(tags_json) if tags_json else {}
    if not isinstance(tags, dict):  # SteamSpy sends [] for an app without tags
        return []
    ranked = sorted(tags.items(), key=lambda item: (-item[1], item[0]))
    return [name for name, _ in ranked if name not in ignore][:limit]


def trait_finder(conn: sqlite3.Connection, kind: str, ignore: Collection[str] = ()):
    """A function: games row -> its genres (or tags ...)."""
    if kind == "tag":
        tags = {appid: top_tags(text, ignore=ignore)
                for appid, text in db.latest_steam_tags(conn).items()}
        return lambda game: tags.get(game.steam_appid, []) if game.steam_appid else []
    traits = db.igdb_traits(conn, kind)
    return lambda game: traits.get(game.igdb_id, []) if game.igdb_id else []


def gather(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    kind: str,
    days: int = trends.DEFAULT_DAYS,
    now: datetime | None = None,
) -> GenreReport:
    current, previous = trends.last_periods(days, now)
    games = db.all_games(conn)
    # Measurement key -> games row. Several rows can share a Steam app (a Twitch row and an
    # unlinked Kick row); the one with an IGDB id wins.
    index: dict[str, dict[str, db.GameRecord]] = {"twitch": {}, "kick": {}, "steam": {}}
    for game in sorted(games, key=lambda g: (g.igdb_id is None, g.id)):
        if game.twitch_game_id is not None:
            index["twitch"][game.twitch_game_id] = game
        if game.kick_category_id is not None:
            index["kick"][str(game.kick_category_id)] = game
        if game.steam_appid is not None:
            index["steam"].setdefault(str(game.steam_appid), game)
    ignored = ignored_tags(config) if kind == "tag" else ()
    traits_of = trait_finder(conn, kind, ignored)

    rows: dict[str, TraitRow] = {}
    unknown = TraitRow(f"(no {kind} known)" if kind != "tag" else "(no Steam tags)")
    totals = {column: Audience() for column in COLUMNS}
    snapshots = dict.fromkeys(COLUMNS, 0)
    comparable = dict.fromkeys(COLUMNS, True)
    for column, measures in column_measures(config).items():
        for source, language in measures:
            table = trends.load_table(conn, config, source, language, current, previous)
            snapshots[column] += table.snapshots
            comparable[column] = comparable[column] and table.comparable
            for game_trend in table.games:
                totals[column].add(game_trend)
                game = index[source].get(game_trend.key)
                names = traits_of(game) if game else []
                for row in [rows.setdefault(n, TraitRow(n)) for n in names] or [unknown]:
                    row.audience[column].add(game_trend)
                    if game is not None and game_trend.average > 0:
                        row.games.add(game.id)
    return GenreReport(
        kind, days, current, previous, config["kick"]["language"], list(rows.values()),
        unknown, totals, snapshots, comparable, ignored,
    )


def ordered(
    report: GenreReport, sort: str, rising: bool, min_average: float, limit: int
) -> list[TraitRow]:
    """Rows by `sort` column: highest average first, or (rising) largest gain in percent first
    among rows whose compared games average at least `min_average` in that column in one of the
    two periods."""
    if not rising:
        rows = [row for row in report.rows if any(a.average for a in row.audience.values())]
        rows.sort(key=lambda row: (-row.audience[sort].average, row.name))
        return rows[:limit]
    rows = [
        row for row in report.rows
        if max(row.audience[sort].compared, row.audience[sort].previous) >= min_average
        and row.audience[sort].change_ratio() is not None
    ]
    rows.sort(key=lambda row: (-row.audience[sort].change_ratio(), row.name))
    return rows[:limit]


# --- Printing ------------------------------------------------------------------------------


def column_title(column: str, local_language: str) -> str:
    return {"global": "Global viewers", "local": f"{local_language.upper()} viewers",
            "steam": "Steam players"}[column]


def cells(report: GenreReport, row: TraitRow, column: str) -> str:
    audience = row.audience[column]
    total = report.totals[column].average
    share = f"{audience.average / total:.0%}" if total else "-"
    if not report.comparable[column]:
        change = "-"
    elif audience.change_ratio() is not None:
        change = f"{audience.change_ratio():+.0%}"
    else:
        change = "new" if audience.is_new() else "-"
    return f"{round(audience.average):>10,} {share:>5} {change:>6}"


def print_report(report: GenreReport, rows: list[TraitRow], sort: str, rising: bool) -> None:
    span = trends.span(report.days)
    print(f"\n{KIND_TITLES[report.kind]}: average audience per snapshot")
    print(f"  last {span}:   {report.current.local()} (local time)")
    print(f"  {span} before: {report.previous.local()}")
    if not any(report.comparable.values()):
        print(f"  Nothing to compare with yet: changes appear once the {span} before "
              "have snapshots.")
    order = "largest gain in percent" if rising else "highest average"
    print(f"  Order: {order} in {column_title(sort, report.local_language)}.")
    print()
    name = "Genre" if report.kind == "genre" else report.kind.capitalize()
    print(f"{'':<30}" + "".join(
        f"{column_title(c, report.local_language):^24}" for c in COLUMNS))
    print(f"{name:<24} {'Games':>5}" + f"   {'Average':>8} {'Share':>5} {'Change':>6}" * 3)
    for row in [*rows, report.unknown]:
        print(f"{row.name[:24]:<24} {len(row.games):>5}"
              + "".join(f" {cells(report, row, column)}" for column in COLUMNS))
    print(
        f"\nGlobal = Twitch, all languages (games in its top list). "
        f"{report.local_language.upper()} = Twitch and Kick, every live stream in that "
        "language.\nA game counts in each of its "
        f"{'tags' if report.kind == 'tag' else report.kind + 's'}, so shares add up to more "
        "than 100%. Games = games live in the last "
        f"{span}."
    )
    if report.ignored:
        print(f"Tags left out (config.toml [genres]): {', '.join(report.ignored)}.")
    missing = [column_title(c, report.local_language) for c in COLUMNS if not report.snapshots[c]]
    if missing:
        print(f"No snapshots in the last {span} for: {', '.join(missing)}.")


def show_genres(
    conn: sqlite3.Connection,
    config: dict[str, Any],
    kind: str = "genre",
    sort: str = "global",
    rising: bool = False,
    limit: int = TOP_N,
    days: int = trends.DEFAULT_DAYS,
    now: datetime | None = None,
) -> int:
    """Print the table. Returns how many rows were shown (0 = nothing to show yet)."""
    report = gather(conn, config, kind, days, now)
    if not any(report.snapshots.values()):
        print(f"No snapshots in the last {trends.span(days)}.")
        return 0
    if rising and not report.comparable[sort]:
        print(f"Nothing to compare with yet in {column_title(sort, report.local_language)}: "
              f"--rising needs snapshots in the {trends.span(days)} before as well.")
        return 0
    rows = ordered(report, sort, rising, trends.min_average(config), limit)
    print_report(report, rows, sort, rising)
    return len(rows)
