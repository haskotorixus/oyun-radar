"""Indie games for the weekly report: Steam players and local viewers of each indie game.

Indie = the game has the Indie tag on SteamSpy. Players of Steam put that tag on some big
studios' games too, so the owners estimate is kept next to each game to tell them apart, and
small games (few owners) have a list of their own.

Averages and what can be compared come from trends.py: on Steam a newly found game has no
"before", so it does not count as a growing one.

Reads only; asks no API.
"""

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from radar import db, genres, trends

INDIE_TAG = "Indie"


@dataclass
class IndieGame:
    appid: int
    name: str
    players: float = 0.0  # Steam players, average per snapshot
    players_before: float | None = None  # None: nothing to compare with
    viewers: float = 0.0  # local language, Twitch and Kick together
    viewers_before: float | None = None  # None: the period before has no snapshots
    owners: str = ""  # SteamSpy's estimate, "20,000 .. 50,000"
    released: str | None = None  # YYYY-MM-DD, IGDB
    tags: list[str] = field(default_factory=list)  # its top tags, without Indie


@dataclass
class IndieTag:
    name: str
    games: list[IndieGame] = field(default_factory=list)  # with players or viewers now

    @property
    def players(self) -> float:
        return sum(game.players for game in self.games)

    @property
    def viewers(self) -> float:
        return sum(game.viewers for game in self.games)

    def biggest(self) -> IndieGame:
        return max(self.games, key=lambda game: (game.players, game.name))

    def compared(self) -> list[IndieGame]:
        return [game for game in self.games if game.players_before is not None]

    def change_ratio(self) -> float | None:
        """Change in players over the games that can be compared; None if there are none."""
        before = sum(game.players_before or 0.0 for game in self.compared())
        return sum(game.players for game in self.compared()) / before - 1 if before else None


@dataclass(frozen=True)
class IndieReport:
    games: list[IndieGame]  # with players or viewers now, most players first
    steam_games: int  # every Steam game measured in this period, indie or not
    steam_comparable: bool
    viewers_comparable: bool


def gather(
    conn: sqlite3.Connection, config: dict[str, Any], tables: list[trends.TrendTable]
) -> IndieReport:
    """Indie games from the trend tables of one report."""
    ignore = {INDIE_TAG, *genres.ignored_tags(config)}
    names = db.steam_app_names(conn)
    owners = db.latest_owners(conn)
    releases = db.igdb_first_releases(conn)
    app_of: dict[str, dict[str, int]] = {"twitch": {}, "kick": {}}
    released: dict[int, str] = {}
    for row in db.all_games(conn):
        if row.steam_appid is None:
            continue
        if row.twitch_game_id is not None:
            app_of["twitch"][row.twitch_game_id] = row.steam_appid
        if row.kick_category_id is not None:
            app_of["kick"][str(row.kick_category_id)] = row.steam_appid
        if row.igdb_id in releases:
            released.setdefault(row.steam_appid, releases[row.igdb_id])

    games: dict[int, IndieGame] = {}
    for appid, text in db.latest_steam_tags(conn).items():
        votes = json.loads(text) if text else {}
        if isinstance(votes, dict) and INDIE_TAG in votes:
            games[appid] = IndieGame(
                appid, names.get(appid, f"Steam app {appid}"), owners=owners.get(appid, ""),
                released=released.get(appid), tags=genres.top_tags(text, ignore=ignore),
            )

    steam = next(table for table in tables if table.source == "steam")
    for trend in steam.games:
        game = games.get(int(trend.key))
        if game is not None:
            game.players = trend.average
            game.players_before = trend.previous

    local = [table for table in tables
             if (table.source, table.language) in genres.column_measures(config)["local"]]
    viewers_comparable = bool(local) and all(table.comparable for table in local)
    if viewers_comparable:
        for game in games.values():
            game.viewers_before = 0.0
    for table in local:
        for trend in table.games:
            game = games.get(app_of[table.source].get(trend.key, 0))
            if game is not None:
                game.viewers += trend.average
                if viewers_comparable:
                    game.viewers_before += trend.previous or 0.0

    live = [game for game in games.values() if game.players > 0 or game.viewers > 0]
    return IndieReport(
        sorted(live, key=lambda game: (-game.players, game.name)),
        sum(trend.average > 0 for trend in steam.games), steam.comparable, viewers_comparable,
    )


def player_gains(report: IndieReport, floor: float, limit: int) -> list[IndieGame]:
    """Largest gain in Steam players first; games under `floor` in both periods are left out."""
    rows = [game for game in report.games
            if game.players_before is not None and game.players > game.players_before
            and game.players >= floor]
    return sorted(rows, key=lambda g: (g.players_before - g.players, g.name))[:limit]


def viewer_gains(report: IndieReport, floor: float, limit: int) -> list[IndieGame]:
    """The same for viewers in the local language."""
    rows = [game for game in report.games
            if game.viewers_before is not None and game.viewers > game.viewers_before
            and game.viewers >= floor]
    return sorted(rows, key=lambda g: (g.viewers_before - g.viewers, g.name))[:limit]


def most_owners(text: str) -> int | None:
    """The upper end of SteamSpy's estimate: 50000 for "20,000 .. 50,000"."""
    try:
        return int(text.split(" .. ")[-1].replace(",", ""))
    except ValueError:  # SteamSpy sent nothing, or another format
        return None


def small_games(report: IndieReport, max_owners: int, limit: int) -> list[IndieGame]:
    """Games with at most `max_owners` owners, most Steam players first. Games without an
    estimate are left out."""
    rows = [game for game in report.games
            if game.players > 0 and (most_owners(game.owners) or max_owners + 1) <= max_owners]
    return rows[:limit]


def new_games(report: IndieReport, since: str, limit: int) -> list[IndieGame]:
    """Games first released since `since` (YYYY-MM-DD), most Steam players first."""
    return [game for game in report.games if game.released and game.released >= since][:limit]


def by_tag(report: IndieReport, min_games: int) -> list[IndieTag]:
    """Tags of at least `min_games` indie games, most Steam players first."""
    tags: dict[str, IndieTag] = {}
    for game in report.games:
        for name in game.tags:
            tags.setdefault(name, IndieTag(name)).games.append(game)
    rows = [tag for tag in tags.values() if len(tag.games) >= min_games]
    return sorted(rows, key=lambda tag: (-tag.players, tag.name))


def rising_tags(
    tags: list[IndieTag], min_games: int, floor: float, limit: int
) -> list[IndieTag]:
    """Tags that gained players, in percent, over at least `min_games` compared games."""
    rows = [tag for tag in tags
            if len(tag.compared()) >= min_games and tag.players >= floor
            and (tag.change_ratio() or 0.0) > 0]
    return sorted(rows, key=lambda tag: (-tag.change_ratio(), tag.name))[:limit]
