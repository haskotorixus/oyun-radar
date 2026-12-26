import json
from datetime import UTC, datetime

import pytest

from radar import cli, db, genres
from radar.config import DEFAULT_CONFIG_PATH, load_config

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)  # last 7 days: from 2026-12-12T12:00
BEFORE = "2026-12-08T10:00:00+00:00"
LATER = "2026-12-15T10:00:00+00:00"
STEAM_TAGS = {"FPS": 900, "Shooter": 800, "Multiplayer": 700, "Competitive": 600,
              "Action": 500, "Team-Based": 400}


@pytest.fixture
def config():
    return load_config(DEFAULT_CONFIG_PATH)


@pytest.fixture
def conn(tmp_path):
    conn = db.connect(tmp_path / "radar.db")
    db.init_db(conn)
    with conn:
        conn.executemany(
            "INSERT INTO games (id, name, twitch_game_id, kick_category_id, igdb_id, "
            "steam_appid, is_game, first_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "Shooty", "1", 10, 100, 730, 1, BEFORE),
                (2, "Questy", "2", None, 200, 999, 1, BEFORE),
                (3, "Mystery", "3", None, None, None, 1, BEFORE),  # no IGDB id
                (4, "Just Chatting", "4", None, None, None, 0, BEFORE),
            ],
        )
        db.save_igdb_details(conn, [100, 200], [
            db.IgdbDetails(100, None, [("genre", "Shooter")]),
            db.IgdbDetails(200, None, [("genre", "Role-playing (RPG)"), ("genre", "Shooter")]),
        ], BEFORE)
        conn.executemany(
            "INSERT INTO steamspy (collected_on, steam_appid, owners_range, price, tags) "
            "VALUES (?, ?, '', 0, ?)",
            [("2026-12-08", 730, json.dumps(STEAM_TAGS)), ("2026-12-08", 999, "[]")],
        )
        conn.executemany(
            "INSERT INTO twitch_snapshots VALUES (?, ?, ?, ?, ?, ?, 1)",
            [
                (BEFORE, "1", "all", 1_000, 10, 1), (LATER, "1", "all", 2_000, 20, 1),
                (BEFORE, "2", "all", 500, 5, 2), (LATER, "2", "all", 500, 5, 2),
                (BEFORE, "3", "all", 100, 1, 3), (LATER, "3", "all", 300, 3, 3),
                (BEFORE, "4", "all", 9_000, 90, 1), (LATER, "4", "all", 9_000, 90, 1),
                (LATER, "1", "tr", 100, 1, 1),  # Turkish Twitch: nothing before
            ],
        )
        conn.executemany(
            "INSERT INTO kick_snapshots VALUES (?, 10, 'tr', ?, 1, 0, 1)",
            [(BEFORE, 50), (LATER, 70)],
        )
        conn.executemany(
            "INSERT INTO steam_snapshots VALUES (?, ?, ?)",
            [(BEFORE, 730, 1_000), (LATER, 730, 1_500), (BEFORE, 999, 200), (LATER, 999, 100)],
        )
    yield conn
    conn.close()


def rows_by_name(report):
    return {row.name: row for row in report.rows}


def test_a_genre_sums_its_games_and_a_game_counts_in_each_genre(conn, config):
    report = genres.gather(conn, config, "genre", now=NOW)
    rows = rows_by_name(report)
    shooter = rows["Shooter"]
    assert shooter.games == {1, 2}
    assert (shooter.audience["global"].average, shooter.audience["global"].previous) == (2_500, 1_500)
    assert shooter.audience["local"].average == 170  # Twitch tr 100 + Kick tr 70
    assert shooter.audience["steam"].average == 1_600
    assert rows["Role-playing (RPG)"].audience["steam"].change_ratio() == -0.5
    # Not a game: left out everywhere, also from the totals behind the shares.
    assert report.totals["global"].average == 2_800
    assert report.unknown.audience["global"].average == 300  # Mystery
    assert report.comparable == {"global": True, "local": False, "steam": True}


def test_a_newly_found_steam_game_does_not_change_its_genre(conn, config):
    with conn:
        conn.execute("DELETE FROM steam_snapshots WHERE steam_appid = 999 AND collected_at = ?",
                     (BEFORE,))
    report = genres.gather(conn, config, "genre", now=NOW)
    rows = rows_by_name(report)
    shooter = rows["Shooter"].audience["steam"]
    assert shooter.average == 1_600  # Questy's players count,
    assert shooter.change_ratio() == 0.5  # but only Shooty is compared: 1,000 -> 1,500
    rpg = rows["Role-playing (RPG)"].audience["steam"]
    assert rpg.change_ratio() is None and not rpg.is_new()
    rising = genres.ordered(report, "steam", rising=True, min_average=1, limit=10)
    assert [row.name for row in rising] == ["Shooter"]


def test_order_by_average_or_by_gain(conn, config):
    report = genres.gather(conn, config, "genre", now=NOW)
    by_average = genres.ordered(report, "steam", rising=False, min_average=100, limit=10)
    assert [row.name for row in by_average] == ["Shooter", "Role-playing (RPG)"]
    rising = genres.ordered(report, "global", rising=True, min_average=100, limit=10)
    assert [row.name for row in rising] == ["Shooter", "Role-playing (RPG)"]  # +67%, +0%
    assert genres.ordered(report, "global", rising=True, min_average=1_000, limit=10)[0].name \
        == "Shooter"
    assert len(genres.ordered(report, "global", rising=True, min_average=1_000, limit=10)) == 1


def test_steam_tags_use_the_most_voted_tags(conn, config):
    assert genres.top_tags(json.dumps(STEAM_TAGS)) == [
        "FPS", "Shooter", "Multiplayer", "Competitive", "Action"
    ]
    assert genres.top_tags("[]") == []  # SteamSpy's answer for an app without tags
    # An ignored tag makes room for the next one.
    assert genres.top_tags(json.dumps(STEAM_TAGS), limit=3, ignore={"Multiplayer"}) == [
        "FPS", "Shooter", "Competitive"
    ]
    report = genres.gather(conn, config, "tag", now=NOW)
    rows = rows_by_name(report)
    # config.toml [genres] leaves out Multiplayer and Competitive, so Team-Based counts.
    assert report.ignored == tuple(config["genres"]["ignore_tags"])
    assert "Multiplayer" not in rows and "Competitive" not in rows
    assert "Team-Based" in rows
    assert rows["FPS"].audience["steam"].average == 1_500
    assert report.unknown.name == "(no Steam tags)"
    assert report.unknown.audience["steam"].average == 100  # Questy


def test_without_a_genres_section_every_tag_counts(conn, config, capsys):
    del config["genres"]
    rows = rows_by_name(genres.gather(conn, config, "tag", now=NOW))
    assert "Multiplayer" in rows and "Team-Based" not in rows
    genres.show_genres(conn, config, kind="tag", now=NOW)
    assert "Tags left out" not in capsys.readouterr().out


def test_the_tag_table_names_the_tags_left_out(conn, config, capsys):
    genres.show_genres(conn, config, kind="tag", now=NOW)
    ignored = ", ".join(config["genres"]["ignore_tags"])
    assert f"Tags left out (config.toml [genres]): {ignored}." in capsys.readouterr().out
    # IGDB genres have nothing left out.
    genres.show_genres(conn, config, now=NOW)
    assert "Tags left out" not in capsys.readouterr().out


def test_table_shows_shares_and_changes(conn, config, capsys):
    assert genres.show_genres(conn, config, now=NOW) == 2
    out = capsys.readouterr().out
    shooter = next(line for line in out.splitlines() if line.startswith("Shooter"))
    assert shooter.split() == ["Shooter", "2", "2,500", "89%", "+67%",
                               "170", "100%", "-",  # TR: nothing before, so no change
                               "1,600", "100%", "+33%"]  # both Steam games are shooters
    assert "(no genre known)" in out


def test_rising_needs_snapshots_before(conn, config, capsys):
    assert genres.show_genres(conn, config, sort="local", rising=True, now=NOW) == 0
    assert "Nothing to compare with yet in TR viewers" in capsys.readouterr().out


# --- radar genres --------------------------------------------------------------------------


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("RADAR_HOME", str(tmp_path))
    return tmp_path


def test_command_without_a_database(home, capsys):
    assert cli.main(["genres"]) == 1
    assert "Run `radar setup` first" in capsys.readouterr().out


def test_command_rejects_an_unknown_grouping(home):
    with pytest.raises(SystemExit) as stop:
        cli.main(["genres", "--by", "colour"])
    assert stop.value.code == 2
