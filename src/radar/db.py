"""SQLite schema and database helpers.

All timestamps are stored as ISO 8601 text in UTC.
"""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_VERSION = 1

# Snapshot tables are not linked to `games` with foreign keys on purpose: raw data must be
# writable before name/ID matching (IGDB step) has run. Composite primary keys stop the same
# measurement from being written twice.
SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    id               INTEGER PRIMARY KEY,
    name             TEXT    NOT NULL,
    twitch_game_id   TEXT    UNIQUE,
    kick_category_id INTEGER UNIQUE,
    igdb_id          INTEGER,
    steam_appid      INTEGER,
    is_game          INTEGER NOT NULL DEFAULT 1 CHECK (is_game IN (0, 1)),
    first_seen       TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_games_steam_appid ON games (steam_appid);

CREATE TABLE IF NOT EXISTS twitch_snapshots (
    collected_at   TEXT    NOT NULL,
    twitch_game_id TEXT    NOT NULL,
    language       TEXT    NOT NULL CHECK (language IN ('all', 'tr')),
    viewers        INTEGER NOT NULL,
    channels       INTEGER NOT NULL,
    rank           INTEGER,
    pages_fetched  INTEGER NOT NULL,
    PRIMARY KEY (collected_at, twitch_game_id, language)
);

CREATE TABLE IF NOT EXISTS kick_snapshots (
    collected_at     TEXT    NOT NULL,
    kick_category_id INTEGER NOT NULL,
    language         TEXT    NOT NULL,
    viewers          INTEGER NOT NULL,
    channels         INTEGER NOT NULL,
    -- 1 = the scan stopped at its page limit, so `channels` and `viewers` mean "at least".
    channels_capped  INTEGER NOT NULL CHECK (channels_capped IN (0, 1)),
    rank             INTEGER,
    PRIMARY KEY (collected_at, kick_category_id, language)
);

CREATE TABLE IF NOT EXISTS steam_snapshots (
    collected_at    TEXT    NOT NULL,
    steam_appid     INTEGER NOT NULL,
    current_players INTEGER NOT NULL,
    PRIMARY KEY (collected_at, steam_appid)
);

CREATE TABLE IF NOT EXISTS steamspy (
    collected_on TEXT    NOT NULL,  -- YYYY-MM-DD
    steam_appid  INTEGER NOT NULL,
    owners_range TEXT,
    price        INTEGER,           -- in cents
    tags         TEXT,              -- JSON object: tag -> votes
    PRIMARY KEY (collected_on, steam_appid)
);

CREATE TABLE IF NOT EXISTS reviews (
    recommendationid TEXT    PRIMARY KEY,
    steam_appid      INTEGER NOT NULL,
    created_at       TEXT    NOT NULL,
    language         TEXT    NOT NULL,
    voted_up         INTEGER NOT NULL CHECK (voted_up IN (0, 1)),
    playtime_hours   REAL,
    text             TEXT
);
CREATE INDEX IF NOT EXISTS idx_reviews_app_created ON reviews (steam_appid, created_at);

CREATE TABLE IF NOT EXISTS runs (
    run_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at   TEXT    NOT NULL,
    finished_at  TEXT,
    source       TEXT    NOT NULL,
    status       TEXT    NOT NULL CHECK (status IN ('ok', 'error', 'skipped')),
    rows_written INTEGER NOT NULL DEFAULT 0,
    error        TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_source_started ON runs (source, started_at);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    """Open the database file, creating its folder if needed."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    # WAL lets the collector write while the database is open in a viewer (e.g. DB Browser).
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """Create all tables and indexes. Safe to call on an existing database."""
    with conn:
        conn.executescript(SCHEMA)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def list_tables(conn: sqlite3.Connection) -> list[str]:
    """Return the names of all user tables, sorted."""
    rows = conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [name for (name,) in rows]


def utc_now() -> str:
    """Current UTC time as ISO 8601 text with whole seconds, e.g. 2026-12-18T09:00:00+00:00."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


# --- Twitch --------------------------------------------------------------------------------
#
# The write functions below do not commit. The caller wraps them in one `with conn:` block,
# so a source's data is saved completely or not at all.


@dataclass(frozen=True)
class TwitchGameRow:
    twitch_game_id: str
    name: str
    igdb_id: int | None
    is_game: bool


@dataclass(frozen=True)
class TwitchSnapshotRow:
    collected_at: str
    twitch_game_id: str
    language: str
    viewers: int
    channels: int
    rank: int | None
    pages_fetched: int


def upsert_twitch_games(
    conn: sqlite3.Connection, games: Iterable[TwitchGameRow], seen_at: str
) -> None:
    """Add new Twitch games; for known ones refresh name, IGDB id and is_game.

    `first_seen` is set only when a game is added and never changed afterwards.
    An IGDB id that Twitch stops sending does not erase the one already stored.
    """
    conn.executemany(
        """
        INSERT INTO games (name, twitch_game_id, igdb_id, is_game, first_seen)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (twitch_game_id) DO UPDATE SET
            name    = excluded.name,
            igdb_id = COALESCE(excluded.igdb_id, games.igdb_id),
            is_game = excluded.is_game
        """,
        [(g.name, g.twitch_game_id, g.igdb_id, int(g.is_game), seen_at) for g in games],
    )


def insert_twitch_snapshots(
    conn: sqlite3.Connection, rows: Iterable[TwitchSnapshotRow]
) -> int:
    """Insert one measurement per game and language. Returns the number of rows written."""
    values = [
        (r.collected_at, r.twitch_game_id, r.language, r.viewers, r.channels, r.rank,
         r.pages_fetched)
        for r in rows
    ]
    conn.executemany(
        """
        INSERT INTO twitch_snapshots
            (collected_at, twitch_game_id, language, viewers, channels, rank, pages_fetched)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        values,
    )
    return len(values)


@dataclass(frozen=True)
class TwitchRankingRow:
    rank: int
    name: str
    viewers: int
    channels: int
    pages_fetched: int
    is_game: bool
    in_top_list: bool  # also measured in the all-languages snapshot (Twitch's top list)


def twitch_snapshot_ranking(
    conn: sqlite3.Connection, collected_at: str, language: str
) -> list[TwitchRankingRow]:
    """One Twitch measurement in one language, ordered by rank.

    Categories without a rank (no live streams in that language) are left out.
    """
    rows = conn.execute(
        """
        SELECT s.rank, g.name, s.viewers, s.channels, s.pages_fetched, g.is_game,
               EXISTS (
                   SELECT 1 FROM twitch_snapshots AS a
                   WHERE a.collected_at = s.collected_at
                     AND a.twitch_game_id = s.twitch_game_id
                     AND a.language = 'all'
               )
        FROM twitch_snapshots AS s
        JOIN games AS g ON g.twitch_game_id = s.twitch_game_id
        WHERE s.collected_at = ? AND s.language = ? AND s.rank IS NOT NULL
        ORDER BY s.rank
        """,
        (collected_at, language),
    ).fetchall()
    return [
        TwitchRankingRow(rank, name, viewers, channels, pages, bool(is_game), bool(in_top))
        for rank, name, viewers, channels, pages, is_game, in_top in rows
    ]


# --- Kick ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class KickCategoryRow:
    kick_category_id: int
    name: str
    is_game: bool


@dataclass(frozen=True)
class KickSnapshotRow:
    collected_at: str
    kick_category_id: int
    language: str
    viewers: int
    channels: int
    channels_capped: bool
    rank: int | None


@dataclass(frozen=True)
class KickRankingRow:
    rank: int
    name: str
    viewers: int
    channels: int
    channels_capped: bool
    is_game: bool


def upsert_kick_categories(
    conn: sqlite3.Connection, categories: Iterable[KickCategoryRow], seen_at: str
) -> None:
    """Add new Kick categories to `games`; for known ones refresh name and is_game.

    Matching Kick categories to Twitch games is a later step. Once a row is linked to a Twitch
    game, the Twitch name stays: Kick's name only replaces the name of Kick-only rows.
    """
    conn.executemany(
        """
        INSERT INTO games (name, kick_category_id, is_game, first_seen)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (kick_category_id) DO UPDATE SET
            name    = CASE WHEN games.twitch_game_id IS NULL
                           THEN excluded.name ELSE games.name END,
            is_game = CASE WHEN games.twitch_game_id IS NULL
                           THEN excluded.is_game ELSE games.is_game END
        """,
        [(c.name, c.kick_category_id, int(c.is_game), seen_at) for c in categories],
    )


def insert_kick_snapshots(conn: sqlite3.Connection, rows: Iterable[KickSnapshotRow]) -> int:
    """Insert one measurement per category and language. Returns the number of rows written."""
    values = [
        (r.collected_at, r.kick_category_id, r.language, r.viewers, r.channels,
         int(r.channels_capped), r.rank)
        for r in rows
    ]
    conn.executemany(
        """
        INSERT INTO kick_snapshots
            (collected_at, kick_category_id, language, viewers, channels, channels_capped, rank)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        values,
    )
    return len(values)


def kick_snapshot_ranking(
    conn: sqlite3.Connection, collected_at: str, language: str
) -> list[KickRankingRow]:
    """One Kick measurement in one language, ordered by rank."""
    rows = conn.execute(
        """
        SELECT s.rank, g.name, s.viewers, s.channels, s.channels_capped, g.is_game
        FROM kick_snapshots AS s
        JOIN games AS g ON g.kick_category_id = s.kick_category_id
        WHERE s.collected_at = ? AND s.language = ? AND s.rank IS NOT NULL
        ORDER BY s.rank
        """,
        (collected_at, language),
    ).fetchall()
    return [
        KickRankingRow(rank, name, viewers, channels, bool(capped), bool(is_game))
        for rank, name, viewers, channels, capped, is_game in rows
    ]
