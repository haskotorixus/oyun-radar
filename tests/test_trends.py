from datetime import UTC, datetime, timedelta

import pytest

from radar import cli, db, trends
from radar.config import DEFAULT_CONFIG_PATH, load_config

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)  # last 7 days: from 2026-12-12T12:00
BEFORE_1 = "2026-12-08T10:00:00+00:00"  # the 7 days before
BEFORE_2 = "2026-12-10T10:00:00+00:00"
NOW_1 = "2026-12-12T12:00:00+00:00"  # exactly at the start of the last 7 days
NOW_2 = "2026-12-17T10:00:00+00:00"
TOO_OLD = "2026-12-01T10:00:00+00:00"


@pytest.fixture
def config():
    return load_config(DEFAULT_CONFIG_PATH)


@pytest.fixture
def conn(tmp_path):
    conn = db.connect(tmp_path / "radar.db")
    db.init_db(conn)
    with conn:
        conn.executemany(
            "INSERT INTO games (name, twitch_game_id, kick_category_id, steam_appid, is_game, "
            "first_seen) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("Riser", "1", None, None, 1, BEFORE_1),
                ("Faller", "2", 20, None, 1, BEFORE_1),
                ("Newcomer", "3", None, None, 1, NOW_1),
                ("Tiny", "4", None, None, 1, BEFORE_1),
                ("Just Chatting", "5", None, None, 0, BEFORE_1),
                ("Grand Theft Auto V", "6", 21, 271590, 1, BEFORE_1),
            ],
        )
        conn.executemany(
            "INSERT INTO twitch_snapshots VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (TOO_OLD, "1", "all", 99_000, 990, 1, 1),
                (BEFORE_1, "1", "all", 1_000, 10, 3, 1),
                (BEFORE_2, "1", "all", 1_000, 10, 3, 1),
                (NOW_1, "1", "all", 3_000, 30, 2, 1),
                (NOW_2, "1", "all", 1_000, 10, 3, 1),
                (BEFORE_1, "2", "all", 5_000, 50, 1, 5),
                (BEFORE_2, "2", "all", 5_000, 50, 1, 5),
                (NOW_1, "2", "all", 4_000, 40, 1, 5),  # missing from NOW_2
                (NOW_1, "3", "all", 600, 6, 4, 1),
                (BEFORE_1, "4", "all", 10, 1, 5, 1),
                (NOW_2, "4", "all", 90, 1, 5, 1),
                (BEFORE_1, "5", "all", 10_000, 100, 1, 1),
                (NOW_1, "5", "all", 90_000, 900, 1, 1),
                # Turkish: only in the last 7 days; one top game without Turkish streams.
                (NOW_2, "1", "tr", 300, 3, 1, 1),
                (NOW_2, "2", "tr", 0, 0, None, 1),
            ],
        )
        conn.executemany(
            "INSERT INTO kick_snapshots VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (BEFORE_1, 20, "tr", 800, 8, 0, 1),
                (NOW_1, 20, "tr", 200, 2, 0, 2),
                (NOW_1, 21, "tr", 5_000, 50, 1, 1),  # page limit reached in this scan
            ],
        )
        conn.executemany(
            "INSERT INTO steam_snapshots VALUES (?, ?, ?)",
            [
                (NOW_1, 271590, 100_000), (NOW_1, 3240220, 50_000),  # Legacy + Enhanced
                (NOW_2, 271590, 120_000), (NOW_2, 3240220, 30_000),
            ],
        )
    yield conn
    conn.close()


def twitch_table(conn, config, language="all"):
    current, previous = trends.last_periods(7, NOW)
    return trends.load_table(conn, config, "twitch", language, current, previous)


def by_name(table):
    return {game.name: game for game in table.games}


def test_the_two_periods_are_back_to_back():
    current, previous = trends.last_periods(7, NOW)
    assert current.bounds() == ("2026-12-12T12:00:00+00:00", "2026-12-19T12:00:00+00:00")
    assert previous.bounds() == ("2026-12-05T12:00:00+00:00", "2026-12-12T12:00:00+00:00")


def test_a_snapshot_without_the_game_counts_as_zero(conn, config):
    table = twitch_table(conn, config)
    assert (table.snapshots, table.previous_snapshots) == (2, 2)  # TOO_OLD is in neither
    games = by_name(table)
    assert games["Faller"].average == 2_000  # 4,000 in one of the two snapshots
    assert games["Faller"].seen == 1
    assert games["Riser"].average == 2_000 and games["Riser"].previous == 1_000
    assert games["Riser"].change == 1_000 and games["Riser"].change_ratio == 1.0
    assert "Just Chatting" not in games  # not a game


def test_a_game_missing_before_is_new(conn, config):
    newcomer = by_name(twitch_table(conn, config))["Newcomer"]
    assert (newcomer.average, newcomer.previous, newcomer.change) == (300, 0, 300)
    assert newcomer.change_ratio is None


def test_gains_leave_out_small_games(conn, config):
    gains = trends.biggest_changes(twitch_table(conn, config), min_average=100, limit=10)
    assert [game.name for game in gains] == ["Riser", "Newcomer"]  # not Tiny (5 -> 45)
    losses = trends.biggest_changes(twitch_table(conn, config), 100, 10, falling=True)
    assert [game.name for game in losses] == ["Faller"]


def test_page_limit_marks_the_counts_as_lower_bounds(conn, config):
    games = by_name(twitch_table(conn, config))
    assert games["Faller"].capped  # 5 pages = max_stream_pages_per_game
    assert not games["Riser"].capped


def test_without_snapshots_before_it_shows_the_most_watched(conn, config, capsys):
    printed = trends.show_trends(conn, config, ("twitch",), "tr", now=NOW)
    assert printed == 1
    out = capsys.readouterr().out
    assert "Nothing to compare with yet" in out
    assert "Riser" in out and "Faller" not in out  # Faller had no Turkish streams


def test_steam_extra_apps_are_added_to_their_game(conn, config, capsys):
    current, previous = trends.last_periods(7, NOW)
    table = trends.load_table(conn, config, "steam", None, current, previous)
    (game,) = table.games
    assert (game.key, game.name, game.average) == ("271590", "Grand Theft Auto V", 150_000)

    trends.show_trends(conn, config, ("steam",), now=NOW)
    out = capsys.readouterr().out
    assert "Grand Theft Auto V" in out and "150,000" in out  # (150k + 150k) / 2
    assert "extra app" not in out and "3240220" not in out


def steam_trend(seen, previous_seen, snapshots=10, previous_snapshots=10):
    """A game with 60 players in each of the snapshots that measured it, 40 before."""
    def total(audience, times):
        return [db.PeriodTotal("1", "Game", audience * times, 0, times, 0, False)] if times else []

    (game,) = trends.compare(total(60, seen), snapshots, total(40, previous_seen),
                             previous_snapshots, missing_is_zero=False)
    return game


def test_steam_averages_skip_snapshots_that_did_not_measure_the_game():
    for seen, previous_seen in [(10, 10), (5, 5), (10, 5)]:
        game = steam_trend(seen, previous_seen)
        assert (game.average, game.previous) == (60, 40)


def test_a_steam_game_measured_too_rarely_is_not_compared():
    for seen, previous_seen in [(4, 10), (10, 4), (10, 0)]:
        game = steam_trend(seen, previous_seen)
        assert (game.average, game.previous, game.change) == (60, None, None)
    assert steam_trend(10, 0, previous_snapshots=0).previous is None
    gone = steam_trend(0, 10)  # not measured any more: no players known, not a loss
    assert (gone.average, gone.previous) == (0, None)


def test_a_newly_found_steam_game_is_not_a_gain(conn, config, capsys):
    with conn:
        conn.execute("INSERT INTO games (name, steam_appid, is_game, first_seen) "
                     "VALUES ('Late Find', 999, 1, ?)", (NOW_2,))
        conn.executemany("INSERT INTO steam_snapshots VALUES (?, ?, ?)", [
            (BEFORE_1, 271590, 90_000), (BEFORE_1, 3240220, 50_000), (NOW_2, 999, 7_000)])
    current, previous = trends.last_periods(7, NOW)
    table = trends.load_table(conn, config, "steam", None, current, previous)
    assert by_name(table)["Late Find"].average == 7_000  # measured in one of two snapshots
    assert [g.name for g in trends.biggest_changes(table, 100, 10)] == ["Grand Theft Auto V"]
    assert trends.not_compared(table, 100) == 1
    assert trends.not_compared(table, 8_000) == 0
    trends.show_trends(conn, config, ("steam",), now=NOW)
    out = capsys.readouterr().out
    assert "Late Find" not in out
    assert "1 more game was measured too rarely" in out


def test_kick_table_and_page_limit_note(conn, config, capsys):
    printed = trends.show_trends(conn, config, ("kick",), now=NOW)
    out = capsys.readouterr().out
    assert printed == 1
    assert "Biggest gains" in out and "Grand Theft Auto V" in out
    assert "+ = page limit reached" in out


def test_losses_table(conn, config, capsys):
    trends.show_trends(conn, config, ("twitch",), "all", falling=True, now=NOW)
    out = capsys.readouterr().out
    assert "Biggest losses" in out
    assert "Faller" in out and "-3,000" in out and "-60%" in out
    assert "Riser" not in out


# --- radar trends --------------------------------------------------------------------------


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("RADAR_HOME", str(tmp_path))
    return tmp_path


def test_command_without_a_database(home, capsys):
    assert cli.main(["trends"]) == 1
    assert "Run `radar setup` first" in capsys.readouterr().out


def test_command_rejects_a_language_for_steam(home):
    with pytest.raises(SystemExit) as stop:
        cli.main(["trends", "steam", "--lang", "tr"])
    assert stop.value.code == 2


def test_command_prints_the_tables(home, capsys):
    conn = db.connect(home / "data" / "radar.db")
    db.init_db(conn)
    yesterday = (datetime.now(UTC) - timedelta(days=1)).replace(microsecond=0).isoformat()
    with conn:
        conn.execute("INSERT INTO games (name, twitch_game_id, first_seen) VALUES (?, ?, ?)",
                     ("Counter-Strike", "2", yesterday))
        conn.execute("INSERT INTO twitch_snapshots VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (yesterday, "2", "all", 50_000, 500, 1, 1))
    conn.close()
    assert cli.main(["trends", "twitch", "--lang", "all", "--days", "3"]) == 0
    out = capsys.readouterr().out
    assert "last 3 days" in out and "Counter-Strike" in out and "50,000" in out
