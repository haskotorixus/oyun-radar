import json
from datetime import UTC, datetime

import pytest

from radar import db, indie, report, trends
from radar.config import DEFAULT_CONFIG_PATH, load_config

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
BEFORE = ["2026-12-08T10:00:00+00:00", "2026-12-09T10:00:00+00:00"]
LATER = ["2026-12-15T10:00:00+00:00", "2026-12-16T10:00:00+00:00"]
SINCE = "2024-12-19"


@pytest.fixture
def config():
    return load_config(DEFAULT_CONFIG_PATH)


@pytest.fixture
def conn(tmp_path):
    conn = db.connect(tmp_path / "radar.db")
    db.init_db(conn)
    apps = [
        (1, "Studio Game", 11, ["FPS"], "2020-01-01"),
        (2, "Grower", 12, ["Indie", "Cozy", "Multiplayer"], "2025-05-01"),
        (3, "Late Find", 13, ["Cozy", "Indie"], "2026-11-01"),
        (4, "Shrinker", 14, ["Cozy", "Indie"], "2015-01-01"),
    ]
    with conn:
        for i, name, appid, tags, released in apps:
            conn.execute(
                "INSERT INTO games (id, name, twitch_game_id, kick_category_id, igdb_id, "
                "steam_appid, is_game, first_seen) VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                (i, name, str(i), 100 + i, 200 + i, appid, BEFORE[0]))
            db.save_igdb_details(conn, [200 + i], [db.IgdbDetails(200 + i, released, [])],
                                 BEFORE[0])
            votes = {tag: 100 - n for n, tag in enumerate(tags)}
            conn.execute("INSERT INTO steamspy VALUES ('2026-12-08', ?, '20,000 .. 50,000', 0, ?)",
                         (appid, json.dumps(votes)))
        steam = [(moment, 11, 9_000) for moment in BEFORE + LATER]
        steam += [(moment, 12, 200) for moment in BEFORE] + [(m, 12, 300) for m in LATER]
        steam += [(moment, 14, 400) for moment in BEFORE] + [(m, 14, 200) for m in LATER]
        steam += [(LATER[1], 13, 1_000)]  # first measured in the last snapshot
        conn.executemany("INSERT INTO steam_snapshots VALUES (?, ?, ?)", steam)
        for moment, viewers in [(m, 10) for m in BEFORE] + [(m, 40) for m in LATER]:
            conn.execute("INSERT INTO twitch_snapshots VALUES (?, '2', 'tr', ?, 1, 1, 1)",
                         (moment, viewers))
            conn.execute("INSERT INTO kick_snapshots VALUES (?, 102, 'tr', ?, 1, 0, 1)",
                         (moment, viewers))
    yield conn
    conn.close()


@pytest.fixture
def gathered(conn, config):
    current, previous = trends.last_periods(7, NOW)
    return indie.gather(conn, config, [
        trends.load_table(conn, config, source, language, current, previous)
        for source, language in trends.measures(config, trends.SOURCES, None)])


def test_only_indie_games_with_their_facts(gathered):
    assert [game.name for game in gathered.games] == ["Late Find", "Grower", "Shrinker"]
    assert gathered.steam_games == 4
    grower = gathered.games[1]
    assert (grower.players, grower.players_before) == (300, 200)
    assert (grower.viewers, grower.viewers_before) == (80, 20)  # Twitch and Kick together
    assert grower.tags == ["Cozy"]  # neither Indie nor the ignored Multiplayer
    assert (grower.owners, grower.released) == ("20,000 .. 50,000", "2025-05-01")


def test_a_newly_found_game_is_not_a_growing_one(gathered):
    late = gathered.games[0]
    assert late.players == 1_000  # over the one snapshot that measured it, not over both
    assert late.players_before is None
    assert [game.name for game in indie.player_gains(gathered, 100, 10)] == ["Grower"]


def test_viewer_gains_and_new_games(gathered):
    assert [game.name for game in indie.viewer_gains(gathered, 10, 10)] == ["Grower"]
    assert indie.viewer_gains(gathered, 100, 10) == []
    assert [game.name for game in indie.new_games(gathered, SINCE, 10)] == ["Late Find", "Grower"]


def test_small_games_go_by_the_upper_end_of_the_estimate():
    def game(name, players, owners):
        return indie.IndieGame(1, name, players, owners=owners)

    gathered = indie.IndieReport([
        game("Hit", 900, "1,000,000 .. 2,000,000"),
        game("At the limit", 800, "500,000 .. 1,000,000"),
        game("Unknown", 700, ""),
        game("Tiny", 600, "0 .. 20,000"),
        game("Nobody plays", 0, "0 .. 20,000"),
    ], 5, True, True)
    names = [g.name for g in indie.small_games(gathered, 1_000_000, 10)]
    assert names == ["At the limit", "Tiny"]
    assert [g.name for g in indie.small_games(gathered, 1_000_000, 1)] == ["At the limit"]
    assert [g.name for g in indie.small_games(gathered, 20_000, 10)] == ["Tiny"]


def test_tags_compare_only_games_measured_in_both_periods(gathered):
    [cozy] = indie.by_tag(gathered, 3)
    assert (cozy.players, cozy.viewers, cozy.biggest().name) == (1_500, 80, "Late Find")
    assert cozy.change_ratio() == pytest.approx(500 / 600 - 1)  # without Late Find
    assert indie.by_tag(gathered, 4) == []
    assert indie.rising_tags([cozy], 2, 100, 5) == []  # it lost players
    growing = indie.IndieTag("Up", [gathered.games[1]])
    assert indie.rising_tags([growing], 1, 100, 5) == [growing]
    assert indie.rising_tags([growing], 2, 100, 5) == []


def test_the_section_in_the_report(conn, config):
    text = report.build_report(conn, config, now=NOW).text
    section = text.split("\n## Indie games\n")[1].split("\n## ")[0]
    assert "| 1 | Grower | Cozy | 20K-50K | 300 | 200 | +100 | +50% | 80 |" in section
    assert "| 1 | Grower | Cozy | 20K-50K | 80 | 20 | +60 | +300% | 300 |" in section
    assert "| 1 | Late Find | Cozy | 2026-11-01 | 20K-50K | 1,000 | - | 0 |" in section
    assert "| 1 | Cozy | 3 | 1,500 | -17% | 80 | Late Find (67%) |" in section
    assert "Studio Game" not in section
    small = section.split("### Small indie games")[1].split("\n### ")[0]
    assert "At most 1,000,000 owners" in small
    assert ("| 2 | Grower | Cozy | 2025-05-01 | 20K-50K | 300 | 200 | +100 | +50% | 80 |"
            in small)
    config["report"]["small_indie_max_owners"] = 20_000
    text = report.build_report(conn, config, now=NOW).text
    assert "None." in text.split("### Small indie games")[1].split("\n### ")[0]


def test_owners_are_shortened():
    assert report.owners("0 .. 20,000") == "0-20K"
    assert report.owners("2,000,000 .. 5,000,000") == "2M-5M"
    assert report.owners("") == "-"
