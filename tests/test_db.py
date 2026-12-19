import sqlite3

import pytest

from radar import db

EXPECTED_TABLES = [
    "complaint_inputs",
    "complaint_requests",
    "complaint_theme_reviews",
    "complaint_themes",
    "games",
    "igdb_games",
    "igdb_traits",
    "kick_snapshots",
    "llm_batches",
    "reviews",
    "runs",
    "steam_snapshots",
    "steamspy",
    "twitch_snapshots",
]


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(tmp_path / "sub" / "test.db")
    db.init_db(connection)
    yield connection
    connection.close()


def test_init_db_creates_all_tables(conn):
    assert db.list_tables(conn) == EXPECTED_TABLES


def test_init_db_is_idempotent(conn):
    db.init_db(conn)
    assert db.list_tables(conn) == EXPECTED_TABLES


def test_schema_version_is_set(conn):
    (version,) = conn.execute("PRAGMA user_version").fetchone()
    assert version == db.SCHEMA_VERSION


def test_duplicate_review_is_rejected(conn):
    row = ("123", 730, "2026-12-18T00:00:00+00:00", "turkish", 1, 12.5, "good")
    sql = (
        "INSERT INTO reviews (recommendationid, steam_appid, created_at, language, "
        "voted_up, playtime_hours, text) VALUES (?, ?, ?, ?, ?, ?, ?)"
    )
    conn.execute(sql, row)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, row)


def test_runs_status_is_checked(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO runs (started_at, source, status) VALUES (?, ?, ?)",
            ("2026-12-18T00:00:00+00:00", "twitch", "running"),
        )
