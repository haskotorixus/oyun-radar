"""SQLite schema and database helpers.

All timestamps are stored as ISO 8601 text in UTC.
"""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_VERSION = 3  # 2: igdb_games and igdb_traits; 3: llm_batches and complaint_* tables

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

-- IGDB details of games that have an IGDB id (games.igdb_id).
CREATE TABLE IF NOT EXISTS igdb_games (
    igdb_id       INTEGER PRIMARY KEY,
    first_release TEXT,             -- YYYY-MM-DD (UTC); NULL when IGDB has no date
    checked_at    TEXT    NOT NULL  -- when IGDB was last asked
);

-- Genres, themes, game modes and player perspectives, one row each.
CREATE TABLE IF NOT EXISTS igdb_traits (
    igdb_id INTEGER NOT NULL,
    kind    TEXT    NOT NULL CHECK (kind IN ('genre', 'theme', 'mode', 'perspective')),
    name    TEXT    NOT NULL,
    PRIMARY KEY (igdb_id, kind, name)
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

-- `radar complaints`: batches sent to the language model API (see complaints.py).
CREATE TABLE IF NOT EXISTS llm_batches (
    batch_id      TEXT    PRIMARY KEY,
    created_at    TEXT    NOT NULL,
    model         TEXT    NOT NULL,
    period_start  TEXT    NOT NULL,  -- reviews written from here...
    period_end    TEXT    NOT NULL,  -- ...up to here
    requests      INTEGER NOT NULL,
    estimated_usd REAL    NOT NULL,
    status        TEXT    NOT NULL CHECK (status IN ('in_progress', 'ended')),
    ended_at      TEXT,
    input_tokens  INTEGER,
    output_tokens INTEGER,
    cost_usd      REAL               -- from the token counts the API reported
);

-- One request (one game) of a batch.
CREATE TABLE IF NOT EXISTS complaint_requests (
    batch_id      TEXT    NOT NULL,
    steam_appid   INTEGER NOT NULL,
    chars         INTEGER NOT NULL,  -- characters sent (prompt and reviews), for estimates
    status        TEXT    NOT NULL,  -- pending, ok, or why there is no answer
    input_tokens  INTEGER,
    output_tokens INTEGER,
    error         TEXT,
    PRIMARY KEY (batch_id, steam_appid)
);

-- The reviews a request sent, by the number they had in the prompt.
CREATE TABLE IF NOT EXISTS complaint_inputs (
    batch_id         TEXT    NOT NULL,
    steam_appid      INTEGER NOT NULL,
    number           INTEGER NOT NULL,
    recommendationid TEXT    NOT NULL,
    PRIMARY KEY (batch_id, steam_appid, number)
);

-- Complaint themes the model found in one game's reviews.
CREATE TABLE IF NOT EXISTS complaint_themes (
    theme_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    TEXT    NOT NULL,
    steam_appid INTEGER NOT NULL,
    position    INTEGER NOT NULL,    -- the model's order, most common first
    category    TEXT    NOT NULL,
    label       TEXT    NOT NULL,
    summary     TEXT    NOT NULL,
    example     TEXT                 -- recommendationid of the clearest review
);
CREATE INDEX IF NOT EXISTS idx_complaint_themes_batch ON complaint_themes (batch_id, steam_appid);

-- Which reviews make which complaint (a review can make several).
CREATE TABLE IF NOT EXISTS complaint_theme_reviews (
    theme_id         INTEGER NOT NULL,
    recommendationid TEXT    NOT NULL,
    PRIMARY KEY (theme_id, recommendationid)
);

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


SNAPSHOT_TABLES = ("twitch_snapshots", "kick_snapshots", "steam_snapshots")


def latest_snapshot_time(
    conn: sqlite3.Connection, table: str, language: str | None = None
) -> str | None:
    """collected_at of the newest measurement in a snapshot table (in one language), or None."""
    if table not in SNAPSHOT_TABLES:  # the table name goes into the SQL text, so allow only these
        raise ValueError(f"not a snapshot table: {table}")
    if language is None:
        row = conn.execute(f"SELECT MAX(collected_at) FROM {table}").fetchone()
    else:
        row = conn.execute(
            f"SELECT MAX(collected_at) FROM {table} WHERE language = ?", (language,)
        ).fetchone()
    return row[0]


def utc_now() -> str:
    """Current UTC time as ISO 8601 text with whole seconds, e.g. 2026-12-18T09:00:00+00:00."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


# --- Runs ----------------------------------------------------------------------------------
#
# These commit at once: a run's row must survive even if the program is stopped mid-run.

UNFINISHED = "did not finish"


def start_run(conn: sqlite3.Connection, source: str, started_at: str) -> int:
    """Open a run row. It reads as an error until finish_run() replaces it, so a run that is
    killed halfway stays visible. Returns the run_id."""
    with conn:
        cursor = conn.execute(
            "INSERT INTO runs (started_at, source, status, error) VALUES (?, ?, 'error', ?)",
            (started_at, source, UNFINISHED),
        )
    return cursor.lastrowid


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    finished_at: str,
    status: str,
    rows_written: int = 0,
    error: str | None = None,
) -> None:
    with conn:
        conn.execute(
            "UPDATE runs SET finished_at = ?, status = ?, rows_written = ?, error = ? "
            "WHERE run_id = ?",
            (finished_at, status, rows_written, error, run_id),
        )


def record_skipped(conn: sqlite3.Connection, source: str, at: str) -> None:
    with conn:
        conn.execute(
            "INSERT INTO runs (started_at, finished_at, source, status) "
            "VALUES (?, ?, ?, 'skipped')",
            (at, at, source),
        )


def last_ok_run_start(conn: sqlite3.Connection, source: str) -> str | None:
    """started_at of the latest successful run of a source, or None if it never succeeded."""
    row = conn.execute(
        "SELECT MAX(started_at) FROM runs WHERE source = ? AND status = 'ok'", (source,)
    ).fetchone()
    return row[0]


@dataclass(frozen=True)
class RunRow:
    run_id: int
    started_at: str
    finished_at: str | None
    source: str
    status: str
    rows_written: int
    error: str | None


def last_run(conn: sqlite3.Connection, source: str, status: str) -> RunRow | None:
    """The latest run of a source with this status ('ok', 'error' or 'skipped'), or None."""
    row = conn.execute(
        "SELECT run_id, started_at, finished_at, source, status, rows_written, error "
        "FROM runs WHERE source = ? AND status = ? "
        "ORDER BY started_at DESC, run_id DESC LIMIT 1",
        (source, status),
    ).fetchone()
    return RunRow(*row) if row else None


def last_call_time(conn: sqlite3.Connection) -> str | None:
    """started_at of the newest row in `runs` (run or skipped), or None if there is none."""
    return conn.execute("SELECT MAX(started_at) FROM runs").fetchone()[0]


def table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Number of rows in every table."""
    return {
        name: conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
        for name in list_tables(conn)
    }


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


# --- Linking games across sources ----------------------------------------------------------


@dataclass(frozen=True)
class GameRecord:
    id: int
    name: str
    twitch_game_id: str | None
    kick_category_id: int | None
    igdb_id: int | None
    steam_appid: int | None
    is_game: bool
    first_seen: str


def all_games(conn: sqlite3.Connection) -> list[GameRecord]:
    rows = conn.execute(
        "SELECT id, name, twitch_game_id, kick_category_id, igdb_id, steam_appid, is_game, "
        "first_seen FROM games ORDER BY id"
    ).fetchall()
    return [GameRecord(*row[:6], bool(row[6]), row[7]) for row in rows]


def merge_kick_row_into_twitch_row(
    conn: sqlite3.Connection, kick_row_id: int, twitch_row_id: int
) -> None:
    """The same game has a Kick-only row and a Twitch row: keep the Twitch row, move the Kick
    category id onto it (with the earlier first_seen), and delete the Kick-only row.

    Snapshots point to kick_category_id, not to games.id, so no measurement is lost.
    """
    kick_category_id, kick_first_seen = conn.execute(
        "SELECT kick_category_id, first_seen FROM games WHERE id = ?", (kick_row_id,)
    ).fetchone()
    # Delete first: kick_category_id is UNIQUE, so it cannot be on two rows at once.
    conn.execute("DELETE FROM games WHERE id = ?", (kick_row_id,))
    conn.execute(
        "UPDATE games SET kick_category_id = ?, first_seen = MIN(first_seen, ?) WHERE id = ?",
        (kick_category_id, kick_first_seen, twitch_row_id),
    )


def link_kick_row_to_twitch_game(
    conn: sqlite3.Connection, kick_row_id: int, twitch_game_id: str, name: str,
    igdb_id: int | None,
) -> None:
    """A Kick-only row whose game Twitch knows (but we have no Twitch row for it yet):
    give the row its Twitch id, Twitch name and IGDB id."""
    conn.execute(
        "UPDATE games SET twitch_game_id = ?, name = ?, igdb_id = COALESCE(?, igdb_id) "
        "WHERE id = ?",
        (twitch_game_id, name, igdb_id, kick_row_id),
    )


def refresh_is_game(conn: sqlite3.Connection, non_game_names: list[str]) -> int:
    """Set is_game from the non-game list in config.toml (names compared without case).

    Collectors set is_game only for categories they see, so a row they no longer see would
    keep an old value after the list changes. Returns rows changed.
    """
    non_games = {name.casefold() for name in non_game_names}
    changed = 0
    for row_id, name, is_game in conn.execute("SELECT id, name, is_game FROM games").fetchall():
        wanted = 0 if name.casefold() in non_games else 1
        if wanted != is_game:
            conn.execute("UPDATE games SET is_game = ? WHERE id = ?", (wanted, row_id))
            changed += 1
    return changed


def set_steam_appids_by_igdb(conn: sqlite3.Connection, steam_by_igdb: dict[int, int]) -> int:
    """Fill steam_appid for games with these IGDB ids (never overwrites). Returns rows changed."""
    changed = 0
    for igdb_id, steam_appid in steam_by_igdb.items():
        changed += conn.execute(
            "UPDATE games SET steam_appid = ? WHERE igdb_id = ? AND steam_appid IS NULL",
            (steam_appid, igdb_id),
        ).rowcount
    return changed


def set_igdb_ids_by_steam(conn: sqlite3.Connection, igdb_by_steam: dict[int, int]) -> int:
    """Fill igdb_id for games with these Steam app ids (never overwrites). Returns rows changed."""
    changed = 0
    for steam_appid, igdb_id in igdb_by_steam.items():
        changed += conn.execute(
            "UPDATE games SET igdb_id = ? WHERE steam_appid = ? AND igdb_id IS NULL",
            (igdb_id, steam_appid),
        ).rowcount
    return changed


def set_steam_appid(conn: sqlite3.Connection, game_row_id: int, steam_appid: int) -> int:
    """Set one game's steam_appid (used for manual overrides). Returns rows changed."""
    return conn.execute(
        "UPDATE games SET steam_appid = ? WHERE id = ? AND steam_appid IS NOT ?",
        (steam_appid, game_row_id, steam_appid),
    ).rowcount


@dataclass(frozen=True)
class AudienceRow:
    name: str
    twitch_viewers: int  # latest all-languages Twitch snapshot
    kick_viewers: int  # latest Kick snapshot
    igdb_id: int | None
    steam_appid: int | None


def games_by_audience(
    conn: sqlite3.Connection, *, where: str, limit: int
) -> list[AudienceRow]:
    """Games (is_game = 1) ordered by viewers in the latest Twitch + Kick snapshots.

    `where` is a fixed SQL condition on `g` (the games row) chosen by the caller, e.g.
    "g.steam_appid IS NULL". It is never built from outside input.
    """
    rows = conn.execute(
        f"""
        WITH tw AS (
            SELECT twitch_game_id, viewers FROM twitch_snapshots
            WHERE language = 'all'
              AND collected_at = (SELECT MAX(collected_at) FROM twitch_snapshots)
        ), kk AS (
            SELECT kick_category_id, viewers FROM kick_snapshots
            WHERE collected_at = (SELECT MAX(collected_at) FROM kick_snapshots)
        )
        SELECT g.name, COALESCE(tw.viewers, 0), COALESCE(kk.viewers, 0), g.igdb_id, g.steam_appid
        FROM games AS g
        LEFT JOIN tw ON tw.twitch_game_id = g.twitch_game_id
        LEFT JOIN kk ON kk.kick_category_id = g.kick_category_id
        WHERE g.is_game = 1 AND ({where})
        ORDER BY COALESCE(tw.viewers, 0) + COALESCE(kk.viewers, 0) DESC, g.name
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [AudienceRow(*row) for row in rows]


@dataclass(frozen=True)
class LinkSummary:
    games: int  # rows with is_game = 1
    with_steam: int
    igdb_without_steam: int  # IGDB knows the game but lists no Steam release
    without_igdb: int  # no IGDB id (mostly Kick categories Twitch does not know)
    kick_only: int  # Kick categories not linked to a Twitch game


def link_summary(conn: sqlite3.Connection) -> LinkSummary:
    row = conn.execute(
        """
        SELECT COUNT(*),
               SUM(steam_appid IS NOT NULL),
               SUM(steam_appid IS NULL AND igdb_id IS NOT NULL),
               SUM(steam_appid IS NULL AND igdb_id IS NULL),
               SUM(kick_category_id IS NOT NULL AND twitch_game_id IS NULL)
        FROM games WHERE is_game = 1
        """
    ).fetchone()
    return LinkSummary(*(value or 0 for value in row))


# --- Steam ---------------------------------------------------------------------------------


def steam_appids_of_games(conn: sqlite3.Connection) -> list[int]:
    """Steam app ids of all games (is_game = 1), each once, in ascending order."""
    rows = conn.execute(
        "SELECT DISTINCT steam_appid FROM games "
        "WHERE is_game = 1 AND steam_appid IS NOT NULL ORDER BY steam_appid"
    ).fetchall()
    return [appid for (appid,) in rows]


@dataclass(frozen=True)
class SteamSnapshotRow:
    collected_at: str
    steam_appid: int
    current_players: int


def insert_steam_snapshots(conn: sqlite3.Connection, rows: list[SteamSnapshotRow]) -> int:
    """Insert one player count per Steam app. Returns the number of rows written."""
    conn.executemany(
        "INSERT INTO steam_snapshots (collected_at, steam_appid, current_players) VALUES (?, ?, ?)",
        [(r.collected_at, r.steam_appid, r.current_players) for r in rows],
    )
    return len(rows)


@dataclass(frozen=True)
class SteamRankingRow:
    rank: int
    steam_appid: int
    name: str | None  # None for an app with no games row (an extra app from config.toml)
    current_players: int


def steam_snapshot_ranking(
    conn: sqlite3.Connection, collected_at: str, limit: int
) -> list[SteamRankingRow]:
    """One Steam measurement, most players first, with the game name where there is one."""
    rows = conn.execute(
        """
        SELECT s.steam_appid,
               (SELECT MIN(g.name) FROM games AS g WHERE g.steam_appid = s.steam_appid),
               s.current_players
        FROM steam_snapshots AS s
        WHERE s.collected_at = ?
        ORDER BY s.current_players DESC, s.steam_appid
        LIMIT ?
        """,
        (collected_at, limit),
    ).fetchall()
    return [SteamRankingRow(rank, *row) for rank, row in enumerate(rows, start=1)]


def steam_app_names(conn: sqlite3.Connection) -> dict[int, str]:
    """Game name per Steam app id (the first name alphabetically if several rows share it)."""
    rows = conn.execute(
        "SELECT steam_appid, MIN(name) FROM games WHERE steam_appid IS NOT NULL GROUP BY steam_appid"
    ).fetchall()
    return dict(rows)


# --- Steam reviews -------------------------------------------------------------------------


def review_ids_of_app(conn: sqlite3.Connection, steam_appid: int) -> set[str]:
    """recommendationid of every review stored for one Steam app."""
    rows = conn.execute(
        "SELECT recommendationid FROM reviews WHERE steam_appid = ?", (steam_appid,)
    ).fetchall()
    return {rid for (rid,) in rows}


@dataclass(frozen=True)
class ReviewRow:
    recommendationid: str
    steam_appid: int
    created_at: str
    language: str  # the review's own language, e.g. "turkish"
    voted_up: bool
    playtime_hours: float | None  # play time when the review was written
    text: str


def insert_reviews(conn: sqlite3.Connection, rows: list[ReviewRow]) -> int:
    """Store reviews; ones already stored are skipped. Returns the number of new rows."""
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO reviews (recommendationid, steam_appid, created_at, language, "
        "voted_up, playtime_hours, text) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (r.recommendationid, r.steam_appid, r.created_at, r.language, int(r.voted_up),
             r.playtime_hours, r.text)
            for r in rows
        ],
    )
    return conn.total_changes - before


def review_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]


# --- SteamSpy ------------------------------------------------------------------------------


@dataclass(frozen=True)
class SteamSpyRow:
    collected_on: str  # UTC date, YYYY-MM-DD
    steam_appid: int
    owners_range: str  # e.g. "1,000,000 .. 2,000,000"
    price: int | None  # current US price in cents
    tags: str  # JSON object: tag -> votes, most votes first; "{}" if none


def upsert_steamspy(conn: sqlite3.Connection, rows: list[SteamSpyRow]) -> int:
    """Store one row per app and day; a second run on the same day replaces that day's row.
    Returns the number of rows written."""
    conn.executemany(
        """
        INSERT INTO steamspy (collected_on, steam_appid, owners_range, price, tags)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (collected_on, steam_appid) DO UPDATE SET
            owners_range = excluded.owners_range,
            price        = excluded.price,
            tags         = excluded.tags
        """,
        [(r.collected_on, r.steam_appid, r.owners_range, r.price, r.tags) for r in rows],
    )
    return len(rows)


@dataclass(frozen=True)
class SteamSpyReadRow:
    steam_appid: int
    name: str | None  # game name from `games`; None for an extra app from config.toml
    owners_range: str
    price: int | None
    tags: str


def steamspy_rows(conn: sqlite3.Connection, collected_on: str) -> list[SteamSpyReadRow]:
    """All SteamSpy rows of one day, with game names, in app id order."""
    rows = conn.execute(
        """
        SELECT s.steam_appid,
               (SELECT MIN(g.name) FROM games AS g WHERE g.steam_appid = s.steam_appid),
               s.owners_range, s.price, s.tags
        FROM steamspy AS s
        WHERE s.collected_on = ?
        ORDER BY s.steam_appid
        """,
        (collected_on,),
    ).fetchall()
    return [SteamSpyReadRow(*row) for row in rows]


# --- Trends (sums over a period) -----------------------------------------------------------


def snapshot_count(
    conn: sqlite3.Connection, table: str, start: str, end: str, language: str | None = None
) -> int:
    """How many measurements a snapshot table holds with start <= collected_at < end."""
    if table not in SNAPSHOT_TABLES:  # the table name goes into the SQL text, so allow only these
        raise ValueError(f"not a snapshot table: {table}")
    sql = f"SELECT COUNT(DISTINCT collected_at) FROM {table} WHERE collected_at >= ? AND collected_at < ?"
    params: tuple[str, ...] = (start, end)
    if language is not None:
        sql += " AND language = ?"
        params += (language,)
    return conn.execute(sql, params).fetchone()[0]


@dataclass(frozen=True)
class PeriodTotal:
    """One category or Steam app, summed over every measurement of a period."""

    key: str  # twitch_game_id, kick_category_id or steam_appid, as text
    name: str | None  # None for a Steam app with no games row (an extra app from config.toml)
    audience: int  # viewers, or current players for Steam
    channels: int  # 0 for Steam
    seen: int  # measurements with at least one live channel (Steam: with a player count)
    max_pages: int  # Twitch: the most pages read in one measurement (0 elsewhere)
    capped: bool  # Kick: a measurement stopped at its page limit


def twitch_period_totals(
    conn: sqlite3.Connection, start: str, end: str, language: str
) -> list[PeriodTotal]:
    """Twitch categories that are games (is_game = 1), summed over start <= collected_at < end."""
    rows = conn.execute(
        """
        SELECT s.twitch_game_id, g.name, SUM(s.viewers), SUM(s.channels), SUM(s.channels > 0),
               MAX(s.pages_fetched)
        FROM twitch_snapshots AS s
        JOIN games AS g ON g.twitch_game_id = s.twitch_game_id
        WHERE s.language = ? AND s.collected_at >= ? AND s.collected_at < ? AND g.is_game = 1
        GROUP BY s.twitch_game_id
        """,
        (language, start, end),
    ).fetchall()
    return [PeriodTotal(key, name, audience, channels, seen, pages, False)
            for key, name, audience, channels, seen, pages in rows]


def kick_period_totals(
    conn: sqlite3.Connection, start: str, end: str, language: str
) -> list[PeriodTotal]:
    """Kick categories that are games (is_game = 1), summed over start <= collected_at < end."""
    rows = conn.execute(
        """
        SELECT s.kick_category_id, g.name, SUM(s.viewers), SUM(s.channels), SUM(s.channels > 0),
               MAX(s.channels_capped)
        FROM kick_snapshots AS s
        JOIN games AS g ON g.kick_category_id = s.kick_category_id
        WHERE s.language = ? AND s.collected_at >= ? AND s.collected_at < ? AND g.is_game = 1
        GROUP BY s.kick_category_id
        """,
        (language, start, end),
    ).fetchall()
    return [PeriodTotal(str(key), name, audience, channels, seen, 0, bool(capped))
            for key, name, audience, channels, seen, capped in rows]


def steam_period_totals(conn: sqlite3.Connection, start: str, end: str) -> list[PeriodTotal]:
    """Steam apps summed over start <= collected_at < end, with the game name where there is one."""
    rows = conn.execute(
        """
        SELECT s.steam_appid,
               (SELECT MIN(g.name) FROM games AS g WHERE g.steam_appid = s.steam_appid),
               SUM(s.current_players), COUNT(*)
        FROM steam_snapshots AS s
        WHERE s.collected_at >= ? AND s.collected_at < ?
        GROUP BY s.steam_appid
        """,
        (start, end),
    ).fetchall()
    return [PeriodTotal(str(appid), name, players, 0, seen, 0, False)
            for appid, name, players, seen in rows]


# --- IGDB details (genres and the like) ----------------------------------------------------

TRAIT_KINDS = ("genre", "theme", "mode", "perspective")


@dataclass(frozen=True)
class IgdbDetails:
    igdb_id: int
    first_release: str | None  # YYYY-MM-DD (UTC)
    traits: list[tuple[str, str]]  # (kind, name), kind one of TRAIT_KINDS


def igdb_ids_checked_since(conn: sqlite3.Connection, since: str) -> set[int]:
    """IGDB ids whose details were read at or after `since`."""
    rows = conn.execute("SELECT igdb_id FROM igdb_games WHERE checked_at >= ?", (since,))
    return {igdb_id for (igdb_id,) in rows}


def save_igdb_details(
    conn: sqlite3.Connection, asked: list[int], found: list[IgdbDetails], checked_at: str
) -> int:
    """Replace the details of every IGDB id in `asked`. An id IGDB did not answer for is
    stored without traits, so it is not asked again before the next refresh.
    Returns the number of trait rows written."""
    by_id = {details.igdb_id: details for details in found}
    written = 0
    for igdb_id in asked:
        details = by_id.get(igdb_id)
        conn.execute(
            "INSERT OR REPLACE INTO igdb_games (igdb_id, first_release, checked_at) "
            "VALUES (?, ?, ?)",
            (igdb_id, details.first_release if details else None, checked_at),
        )
        conn.execute("DELETE FROM igdb_traits WHERE igdb_id = ?", (igdb_id,))
        if details:
            conn.executemany(
                "INSERT OR IGNORE INTO igdb_traits (igdb_id, kind, name) VALUES (?, ?, ?)",
                [(igdb_id, kind, name) for kind, name in details.traits],
            )
            written += len(set(details.traits))
    return written


def igdb_traits(conn: sqlite3.Connection, kind: str) -> dict[int, list[str]]:
    """IGDB id -> names of one kind of trait (e.g. "genre"), sorted."""
    rows = conn.execute(
        "SELECT igdb_id, name FROM igdb_traits WHERE kind = ? ORDER BY igdb_id, name", (kind,)
    )
    result: dict[int, list[str]] = {}
    for igdb_id, name in rows:
        result.setdefault(igdb_id, []).append(name)
    return result


def latest_steam_tags(conn: sqlite3.Connection) -> dict[int, str]:
    """Steam app id -> SteamSpy tags (JSON text, tag -> votes) from its newest SteamSpy row."""
    rows = conn.execute(
        """
        SELECT s.steam_appid, s.tags
        FROM steamspy AS s
        JOIN (SELECT steam_appid, MAX(collected_on) AS newest FROM steamspy GROUP BY steam_appid)
             AS n ON n.steam_appid = s.steam_appid AND n.newest = s.collected_on
        WHERE s.tags IS NOT NULL
        """
    )
    return dict(rows)


def latest_owners(conn: sqlite3.Connection) -> dict[int, str]:
    """Steam app id -> estimated owners ("20,000 .. 50,000") from its newest SteamSpy row."""
    rows = conn.execute(
        """
        SELECT s.steam_appid, s.owners_range
        FROM steamspy AS s
        JOIN (SELECT steam_appid, MAX(collected_on) AS newest FROM steamspy GROUP BY steam_appid)
             AS n ON n.steam_appid = s.steam_appid AND n.newest = s.collected_on
        WHERE s.owners_range IS NOT NULL
        """
    )
    return dict(rows)


# --- Complaint analysis (`radar complaints`) -----------------------------------------------


@dataclass(frozen=True)
class NegativeReview:
    recommendationid: str
    steam_appid: int
    created_at: str
    language: str
    playtime_hours: float | None
    text: str


def negative_reviews(
    conn: sqlite3.Connection, start: str, end: str, min_chars: int
) -> list[NegativeReview]:
    """Negative reviews written in [start, end) with at least `min_chars` characters of text,
    per app newest first."""
    rows = conn.execute(
        "SELECT recommendationid, steam_appid, created_at, language, playtime_hours, text "
        "FROM reviews WHERE voted_up = 0 AND created_at >= ? AND created_at < ? "
        "AND length(trim(text)) >= ? ORDER BY steam_appid, created_at DESC, recommendationid",
        (start, end, min_chars),
    ).fetchall()
    return [NegativeReview(*row) for row in rows]


@dataclass(frozen=True)
class LlmBatchRow:
    batch_id: str
    created_at: str
    model: str
    period_start: str
    period_end: str
    requests: int
    estimated_usd: float
    status: str  # 'in_progress' or 'ended'
    ended_at: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None


BATCH_COLUMNS = (
    "batch_id, created_at, model, period_start, period_end, requests, estimated_usd, status, "
    "ended_at, input_tokens, output_tokens, cost_usd"
)


def save_sent_batch(
    conn: sqlite3.Connection,
    batch: LlmBatchRow,
    requests: list[tuple[int, int]],
    inputs: list[tuple[int, int, str]],
) -> None:
    """Store a batch the API accepted: its requests as (steam_appid, chars) and the reviews they
    sent as (steam_appid, number, recommendationid)."""
    conn.execute(
        f"INSERT INTO llm_batches ({BATCH_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (batch.batch_id, batch.created_at, batch.model, batch.period_start, batch.period_end,
         batch.requests, batch.estimated_usd, batch.status, batch.ended_at, batch.input_tokens,
         batch.output_tokens, batch.cost_usd),
    )
    conn.executemany(
        "INSERT INTO complaint_requests (batch_id, steam_appid, chars, status) "
        "VALUES (?, ?, ?, 'pending')",
        [(batch.batch_id, appid, chars) for appid, chars in requests],
    )
    conn.executemany(
        "INSERT INTO complaint_inputs (batch_id, steam_appid, number, recommendationid) "
        "VALUES (?, ?, ?, ?)",
        [(batch.batch_id, appid, number, rid) for appid, number, rid in inputs],
    )


def newest_batch(conn: sqlite3.Connection, status: str | None = None) -> LlmBatchRow | None:
    """The batch sent last (with this status), or None."""
    where, params = ("WHERE status = ?", (status,)) if status else ("", ())
    row = conn.execute(
        f"SELECT {BATCH_COLUMNS} FROM llm_batches {where} "
        "ORDER BY created_at DESC, batch_id DESC LIMIT 1",
        params,
    ).fetchone()
    return LlmBatchRow(*row) if row else None


def month_spending(conn: sqlite3.Connection, month: str) -> float:
    """US dollars of the batches sent in a month ('YYYY-MM', UTC): the reported cost of ended
    batches, the estimate of ones still in progress."""
    row = conn.execute(
        "SELECT COALESCE(SUM(COALESCE(cost_usd, estimated_usd)), 0) FROM llm_batches "
        "WHERE substr(created_at, 1, 7) = ?",
        (month,),
    ).fetchone()
    return row[0]


def complaint_inputs(conn: sqlite3.Connection, batch_id: str) -> dict[int, dict[int, str]]:
    """steam_appid -> number in the prompt -> recommendationid, for one batch."""
    sent: dict[int, dict[int, str]] = {}
    for appid, number, rid in conn.execute(
        "SELECT steam_appid, number, recommendationid FROM complaint_inputs WHERE batch_id = ?",
        (batch_id,),
    ):
        sent.setdefault(appid, {})[number] = rid
    return sent


@dataclass(frozen=True)
class RequestOutcome:
    steam_appid: int
    status: str  # 'ok' or why there is no answer
    input_tokens: int | None = None
    output_tokens: int | None = None
    error: str | None = None


@dataclass(frozen=True)
class ThemeRow:
    steam_appid: int
    position: int
    category: str
    label: str
    summary: str
    example: str | None
    reviews: list[str]  # recommendationid


def save_batch_results(
    conn: sqlite3.Connection,
    batch_id: str,
    ended_at: str,
    outcomes: list[RequestOutcome],
    themes: list[ThemeRow],
    cost_usd: float,
) -> None:
    """Store the answers of an ended batch and close it."""
    conn.executemany(
        "UPDATE complaint_requests SET status = ?, input_tokens = ?, output_tokens = ?, "
        "error = ? WHERE batch_id = ? AND steam_appid = ?",
        [(o.status, o.input_tokens, o.output_tokens, o.error, batch_id, o.steam_appid)
         for o in outcomes],
    )
    for theme in themes:
        theme_id = conn.execute(
            "INSERT INTO complaint_themes (batch_id, steam_appid, position, category, label, "
            "summary, example) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (batch_id, theme.steam_appid, theme.position, theme.category, theme.label,
             theme.summary, theme.example),
        ).lastrowid
        conn.executemany(
            "INSERT OR IGNORE INTO complaint_theme_reviews (theme_id, recommendationid) "
            "VALUES (?, ?)",
            [(theme_id, rid) for rid in theme.reviews],
        )
    conn.execute(
        "UPDATE llm_batches SET status = 'ended', ended_at = ?, input_tokens = ?, "
        "output_tokens = ?, cost_usd = ? WHERE batch_id = ?",
        (ended_at, sum(o.input_tokens or 0 for o in outcomes),
         sum(o.output_tokens or 0 for o in outcomes), cost_usd, batch_id),
    )


@dataclass(frozen=True)
class TokenHistory:
    requests: int
    chars: int
    input_tokens: int
    output_tokens: int


def token_history(conn: sqlite3.Connection) -> TokenHistory | None:
    """Characters sent and tokens used by every answered request so far (None if none yet)."""
    row = conn.execute(
        "SELECT COUNT(*), SUM(chars), SUM(input_tokens), SUM(output_tokens) "
        "FROM complaint_requests WHERE status = 'ok' AND input_tokens > 0"
    ).fetchone()
    return TokenHistory(*row) if row[0] else None


@dataclass(frozen=True)
class AnalysedGame:
    steam_appid: int
    status: str
    reviews: int  # reviews sent
    local_reviews: int  # of them in the local language


def analysed_games(
    conn: sqlite3.Connection, batch_id: str, local_language: str
) -> list[AnalysedGame]:
    """Every request of a batch with how many reviews it sent, most reviews first."""
    rows = conn.execute(
        "SELECT q.steam_appid, q.status, COUNT(i.number), COALESCE(SUM(r.language = ?), 0) "
        "FROM complaint_requests q "
        "LEFT JOIN complaint_inputs i ON i.batch_id = q.batch_id AND i.steam_appid = q.steam_appid "
        "LEFT JOIN reviews r ON r.recommendationid = i.recommendationid "
        "WHERE q.batch_id = ? GROUP BY q.steam_appid ORDER BY COUNT(i.number) DESC, q.steam_appid",
        (local_language, batch_id),
    ).fetchall()
    return [AnalysedGame(*row) for row in rows]


@dataclass(frozen=True)
class ThemeCount:
    steam_appid: int
    position: int
    category: str
    label: str
    summary: str
    example: str | None
    reviews: int
    local_reviews: int


def theme_counts(conn: sqlite3.Connection, batch_id: str, local_language: str) -> list[ThemeCount]:
    """Every theme of a batch with how many reviews (and local-language reviews) make it."""
    rows = conn.execute(
        "SELECT t.steam_appid, t.position, t.category, t.label, t.summary, t.example, "
        "COUNT(tr.recommendationid), COALESCE(SUM(r.language = ?), 0) "
        "FROM complaint_themes t "
        "LEFT JOIN complaint_theme_reviews tr ON tr.theme_id = t.theme_id "
        "LEFT JOIN reviews r ON r.recommendationid = tr.recommendationid "
        "WHERE t.batch_id = ? GROUP BY t.theme_id ORDER BY t.steam_appid, t.position",
        (local_language, batch_id),
    ).fetchall()
    return [ThemeCount(*row) for row in rows]


@dataclass(frozen=True)
class CategoryCount:
    category: str
    games: int
    reviews: int  # distinct reviews: one making two complaints of a category counts once
    local_reviews: int


def category_counts(
    conn: sqlite3.Connection, batch_id: str, local_language: str
) -> list[CategoryCount]:
    """Per complaint category: in how many games it came up and how many reviews make it."""
    rows = conn.execute(
        "SELECT t.category, COUNT(DISTINCT t.steam_appid), COUNT(DISTINCT tr.recommendationid), "
        "COUNT(DISTINCT CASE WHEN r.language = ? THEN tr.recommendationid END) "
        "FROM complaint_themes t "
        "JOIN complaint_theme_reviews tr ON tr.theme_id = t.theme_id "
        "JOIN reviews r ON r.recommendationid = tr.recommendationid "
        "WHERE t.batch_id = ? GROUP BY t.category ORDER BY COUNT(DISTINCT tr.recommendationid) "
        "DESC, t.category",
        (local_language, batch_id),
    ).fetchall()
    return [CategoryCount(*row) for row in rows]


def review_texts(conn: sqlite3.Connection, ids: list[str]) -> dict[str, NegativeReview]:
    """Stored reviews by recommendationid (ids not stored are left out)."""
    found: dict[str, NegativeReview] = {}
    for start in range(0, len(ids), 500):  # SQLite limits the number of ? in one query
        chunk = ids[start:start + 500]
        rows = conn.execute(
            "SELECT recommendationid, steam_appid, created_at, language, playtime_hours, text "
            f"FROM reviews WHERE recommendationid IN ({', '.join('?' * len(chunk))})",
            chunk,
        ).fetchall()
        found.update((row[0], NegativeReview(*row)) for row in rows)
    return found


# --- Weekly report (`radar report`) --------------------------------------------------------


@dataclass(frozen=True)
class ReviewCount:
    reviews: int
    negative: int
    local_reviews: int  # in the local language
    local_negative: int


def review_counts(
    conn: sqlite3.Connection, start: str, end: str, local_language: str
) -> dict[int, ReviewCount]:
    """Per Steam app: the stored reviews written in [start, end), how many of them are
    negative, and the same for the reviews in the local language."""
    rows = conn.execute(
        "SELECT steam_appid, COUNT(*), SUM(voted_up = 0), SUM(language = ?), "
        "SUM(language = ? AND voted_up = 0) FROM reviews "
        "WHERE created_at >= ? AND created_at < ? GROUP BY steam_appid",
        (local_language, local_language, start, end),
    ).fetchall()
    return {row[0]: ReviewCount(*row[1:]) for row in rows}


def igdb_first_releases(conn: sqlite3.Connection) -> dict[int, str]:
    """IGDB id -> first release date (YYYY-MM-DD), for the games IGDB has a date for."""
    rows = conn.execute(
        "SELECT igdb_id, first_release FROM igdb_games WHERE first_release IS NOT NULL"
    )
    return dict(rows)
