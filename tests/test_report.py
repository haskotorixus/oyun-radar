import json
from datetime import UTC, datetime, timedelta

import pytest

from radar import cli, db, report
from radar.config import DEFAULT_CONFIG_PATH, load_config

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)  # last 7 days: from 2026-12-12T12:00
BEFORE = "2026-12-08T10:00:00+00:00"
LATER = "2026-12-15T10:00:00+00:00"


def tags(*names: str) -> str:
    """SteamSpy tags with the first name voted most."""
    return json.dumps({name: 1000 - 10 * i for i, name in enumerate(names)})


@pytest.fixture
def config():
    return load_config(DEFAULT_CONFIG_PATH)


@pytest.fixture
def conn(tmp_path):
    conn = db.connect(tmp_path / "data" / "radar.db")
    db.init_db(conn)
    with conn:
        conn.executemany(
            "INSERT INTO games (id, name, twitch_game_id, kick_category_id, igdb_id, "
            "steam_appid, is_game, first_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "Big Shooter", "1", 10, 100, 730, 1, BEFORE),
                (2, "Cozy Farm", "2", None, 200, 2001, 1, BEFORE),
                (3, "Tiny Craft", None, None, 300, 2002, 1, BEFORE),
                (4, "Pixel Garden", None, None, 400, 2003, 1, BEFORE),
                (5, "Just Chatting", "9", None, None, None, 0, BEFORE),
            ],
        )
        db.save_igdb_details(conn, [100, 200, 300, 400], [
            db.IgdbDetails(100, "2012-08-21", [("genre", "Shooter")]),
            db.IgdbDetails(200, "2025-06-01", [("genre", "Simulator")]),
            db.IgdbDetails(300, "2019-03-01", [("genre", "Simulator")]),
            db.IgdbDetails(400, "2026-01-01", [("genre", "Simulator")]),
        ], BEFORE)
        conn.executemany(
            "INSERT INTO steamspy (collected_on, steam_appid, owners_range, price, tags) "
            "VALUES ('2026-12-08', ?, '', 0, ?)",
            [
                (730, tags("FPS", "Shooter", "Multiplayer")),
                (2001, tags("Cozy", "Farming Sim", "Indie")),
                (2002, tags("Cozy", "Crafting", "Indie")),
                (2003, tags("Cozy", "Relaxing", "Indie")),
            ],
        )
        conn.executemany(
            "INSERT INTO twitch_snapshots VALUES (?, ?, ?, ?, ?, ?, 1)",
            [
                (BEFORE, "1", "all", 5_000, 50, 1), (LATER, "1", "all", 6_000, 60, 1),
                (BEFORE, "2", "all", 100, 1, 2), (LATER, "2", "all", 400, 4, 2),
                (BEFORE, "9", "all", 9_000, 90, 1), (LATER, "9", "all", 9_000, 90, 1),
                (LATER, "1", "tr", 100, 1, 1),  # Turkish Twitch: nothing before
            ],
        )
        conn.executemany(
            "INSERT INTO kick_snapshots VALUES (?, 10, 'tr', ?, 1, 0, 1)",
            [(BEFORE, 50), (LATER, 70)],
        )
        conn.executemany(
            "INSERT INTO steam_snapshots VALUES (?, ?, ?)",
            [
                (BEFORE, 730, 10_000), (LATER, 730, 9_000),
                (BEFORE, 2001, 300), (LATER, 2001, 600),
                (BEFORE, 2002, 200), (LATER, 2002, 300),
                (BEFORE, 2003, 100), (LATER, 2003, 300),
            ],
        )
        conn.executemany(
            "INSERT INTO reviews (recommendationid, steam_appid, created_at, language, voted_up, "
            "playtime_hours, text) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("r1", 730, LATER, "english", 0, 10.0, "Stutters all the time"),
                ("r2", 730, LATER, "turkish", 0, 2.0, "Sürekli takılıyor"),
                ("r3", 730, LATER, "english", 1, 50.0, "Great"),
                ("r4", 2001, LATER, "english", 1, 5.0, "Lovely"),
                ("r5", 2001, LATER, "english", 0, 1.0, "Crashes on save"),
                ("r6", 730, BEFORE, "turkish", 1, 1.0, "İyi"),
            ],
        )
    yield conn
    conn.close()


def add_complaint_analysis(conn):
    with conn:
        db.save_sent_batch(conn, db.LlmBatchRow(
            "msgbatch_1", "2026-12-19T12:00:00+00:00", "model", "2026-12-12T12:00:00+00:00",
            "2026-12-19T12:00:00+00:00", 2, 0.01, "in_progress",
        ), [(730, 100), (2001, 50)], [(730, 1, "r1"), (730, 2, "r2"), (2001, 1, "r5")])
        db.save_batch_results(conn, "msgbatch_1", "2026-12-19T13:00:00+00:00", [
            db.RequestOutcome(730, "ok", 10, 5), db.RequestOutcome(2001, "ok", 10, 5),
        ], [
            db.ThemeRow(730, 1, "performance", "Stutters", "Frame drops in fights.", "r1",
                        ["r1", "r2"]),
            db.ThemeRow(2001, 1, "bugs", "Save crashes", "Saving crashes the game.", "r5",
                        ["r5"]),
        ], 0.01)


def lines_of(text):
    return text.splitlines()


def test_the_report_has_every_section(conn, config):
    built = report.build_report(conn, config, now=NOW)
    lines = lines_of(built.text)
    assert lines[0] == "# Oyun Radar: week 2026-W51"
    assert [line for line in lines if line.startswith("## ")] == [
        "## Data", "## Indie games", "## Games", "## Genres", "## Steam reviews",
        "## Gap for a solo developer (hypothesis)", "## How to read this report",
    ]
    assert "| Steam, current players | 1 | 1 |" in lines
    assert ("Steam reviews written: 5 in the last 7 days (1 Turkish), 1 in the 7 days before "
            "(1).") in lines
    # Turkish Twitch has no snapshot in the 7 days before.
    assert any(line.startswith("Some measures have no snapshots") for line in lines)


def test_games_show_gains_and_losses_or_the_biggest_games(conn, config):
    text = report.build_report(conn, config, now=NOW).text
    twitch_all, twitch_tr, kick, steam = text.split("## Games")[1].split("\n### ")[1:5]
    assert "| 1 | Big Shooter | 6,000 | 5,000 | +1,000 | +20% |" in twitch_all
    assert "| 2 | Cozy Farm | 400 | 100 | +300 | +300% |" in twitch_all
    assert "Just Chatting" not in twitch_all
    assert "Nothing to compare with yet" in twitch_tr
    assert "| 1 | Big Shooter | 100 |" in twitch_tr
    # 50 -> 70 viewers: under min_average (100) in both periods, so too small to list.
    assert "Biggest gains in average viewers per snapshot" in kick
    assert "Big Shooter" not in kick
    losses = steam.split("Biggest losses:")[1]
    assert "| 1 | Big Shooter | 9,000 | 10,000 | -1,000 | -10% |" in losses


def test_genres_and_tags(conn, config):
    lines = lines_of(report.build_report(conn, config, now=NOW).text)
    shooter = next(line for line in lines if line.startswith("| Shooter | 1 |"))
    # Global 6,000 of 6,400 viewers, TR has nothing before, Steam 9,000 of 10,200 players.
    assert shooter == "| Shooter | 1 | 6,000 | 94% | +20% | 170 | 100% | - | 9,000 | 88% | -10% |"
    cozy = next(line for line in lines if line.startswith("| Cozy | 3 | 400 |"))
    assert cozy.endswith("| 1,200 | 12% | +100% |")
    # Rising fastest: gains only; FPS and Shooter lost 10%.
    assert ("- Steam players: Relaxing +200%, Cozy +100%, Farming Sim +100%, Indie +100%, "
            "Crafting +50%") in lines
    # Multiplayer is left out by config.toml [genres].
    assert not any(line.startswith("| Multiplayer |") for line in lines)


def test_reviews_section(conn, config):
    lines = lines_of(report.build_report(conn, config, now=NOW).text)
    assert ("5 reviews written in this period are stored, 60% of them negative; 1 in Turkish, "
            "100% negative.") in lines
    assert "| 1 | Big Shooter | 3 | 2 | 67% | 1 | 1 | 100% |" in lines
    assert "| 2 | Cozy Farm | 2 | 1 | 50% | 0 | 0 | - |" in lines
    assert any(line.startswith("None yet. The complaint analysis is optional") for line in lines)


def test_gap_section_lists_spread_out_indie_tags(conn, config):
    text = report.build_report(conn, config, now=NOW).text
    gap = text.split("## Gap for a solo developer (hypothesis)")[1]
    rows = [line for line in lines_of(gap) if line.startswith("| ") and "---" not in line]
    assert rows[0].startswith("| Tag | Games | Players | Change | Global viewers change | "
                              "TR viewers change |")
    assert "Complaints" not in rows[0]
    # Only Cozy: FPS has one game, and a tag is never "Indie" itself.
    assert rows[1:] == [
        "| Cozy | 3 | 1,200 | +100% | +300% | - | Cozy Farm (50%) | 100% | 75% | 50% |"
    ]
    assert ("- **Cozy**: 3 games share 1,200 Steam players; the biggest, Cozy Farm, has 50%. "
            "Indie games hold 100%, games first released since 2024-12-19 hold 75%. 50% of its "
            "2 reviews in this period were negative.") in gap


def test_reading_notes(conn, config):
    lines = lines_of(report.build_report(conn, config, now=NOW).text)
    ignored = ", ".join(config["genres"]["ignore_tags"])
    assert (f"- Steam tags that say little about the kind of game are left out (config.toml "
            f"[genres]): {ignored}.") in lines
    assert any(line.endswith("a period with fewer stored reviews did not necessarily have "
                             "fewer reviews.") for line in lines)
    assert any(line.startswith("- Turkish reviews are read in a pass of their own")
               for line in lines)
    del config["genres"]
    lines = lines_of(report.build_report(conn, config, now=NOW).text)
    assert not any(line.startswith("- Steam tags that say little") for line in lines)


def test_a_newly_found_steam_game_is_not_compared(conn, config):
    with conn:
        conn.execute("DELETE FROM steam_snapshots WHERE steam_appid = 2001 AND collected_at = ?",
                     (BEFORE,))
    text = report.build_report(conn, config, now=NOW).text
    steam = text.split("### Steam, current players")[1].split("\n## ")[0]
    assert "Cozy Farm" not in steam
    assert "1 more game was measured too rarely" in steam
    # Cozy: Tiny Craft and Pixel Garden went from 300 to 600; Cozy Farm's 600 only add players.
    gap = text.split("## Gap for a solo developer (hypothesis)")[1]
    assert "| Cozy | 3 | 1,200 | +100% |" in gap
    assert "- Steam is measured per game, from the day" in text


def test_the_complaint_analysis_joins_the_report(conn, config):
    add_complaint_analysis(conn)
    text = report.build_report(conn, config, now=NOW).text
    lines = lines_of(text)
    assert "| performance | 1 | 2 | 67% | 1 | 100% |" in lines
    assert "| bugs | 1 | 1 | 33% | 0 | 0% |" in lines
    assert "**Big Shooter**: 2 reviews (1 Turkish)" in lines
    assert "- [performance] Stutters: 2 reviews (100%), Turkish 1. Frame drops in fights." in lines
    assert "It covers an earlier period than this report." not in lines
    cozy = next(line for line in lines if line.startswith("| Cozy | 3 | 1,200 |"))
    assert cozy.endswith("| 50% | bugs |")
    assert "were negative; the most common complaints: bugs." in text


def test_before_there_is_a_period_to_compare_with(conn, config):
    with conn:
        for table in ("twitch_snapshots", "kick_snapshots", "steam_snapshots"):
            conn.execute(f"DELETE FROM {table} WHERE collected_at = ?", (BEFORE,))
    text = report.build_report(conn, config, now=NOW).text
    assert text.count("Nothing to compare with yet") == 4
    assert "### Indie games with the most Steam players" in text
    assert "| 1 | Cozy Farm | Cozy, Farming Sim | - | 600 | - | - | - | 0 |" in text
    assert "| Cozy | 3 | 1,200 | - | - | - |" in text


def test_gap_conditions_and_order():
    def gap(name, players, previous, games, indie):
        return report.TagGap(name, players, previous, [(p, f"{name}{i}") for i, p in
                                                       enumerate(games)], indie, compared=players)

    tags_ = [
        gap("Growing", 1_000, 500, [400, 300, 300], 300),
        gap("Steady", 2_000, 1_900, [900, 600, 500], 1_000),
        gap("Dominated", 1_000, 0, [800, 100, 100], 1_000),  # biggest game holds 80%
        gap("Few", 1_000, 0, [500, 500], 1_000),  # two games
        gap("Studios", 1_000, 0, [400, 300, 300], 100),  # indie 10%
        gap("Small", 60, 0, [20, 20, 20], 60),  # under min_average
    ]
    settings = report.report_settings({})
    assert [g.name for g in report.gap_candidates(tags_, settings, 100, comparable=True)] == [
        "Growing", "Steady"]
    assert [g.name for g in report.gap_candidates(tags_, settings, 100, comparable=False)] == [
        "Steady", "Growing"]  # most players in indie games first


def local_midnight(year, month, day):
    """Midnight of a local calendar day, as UTC (the tests run in any time zone)."""
    return datetime(year, month, day).astimezone(UTC)


def test_weeks_start_on_monday_at_local_midnight():
    monday = local_midnight(2026, 12, 14)
    assert report.week_start(NOW) == monday  # Saturday 2026-12-19
    assert report.week_start(monday) == monday
    assert report.week_start(monday - timedelta(seconds=1)) == local_midnight(2026, 12, 7)
    # The scheduled report is due again on the Monday after the week of its last run.
    assert report.next_week_start(NOW) == local_midnight(2026, 12, 21)
    assert report.next_week_start(monday) == local_midnight(2026, 12, 21)
    # A period ending at Monday 00:00 belongs to the week before; one ending later to its own.
    assert report.report_week(local_midnight(2026, 12, 21)) == "2026-W51"
    assert report.report_week(NOW) == "2026-W51"
    assert report.report_week(local_midnight(2027, 1, 4)) == "2026-W53"


def test_write_report_names_the_file_after_the_week(conn, config, tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_HOME", str(tmp_path))
    path = report.write_report(conn, config, now=NOW)
    assert path == tmp_path / "reports" / "2026-W51.md"
    assert path.read_text(encoding="utf-8").startswith("# Oyun Radar: week 2026-W51\n")
    # The same week again replaces the file.
    assert report.write_report(conn, config, now=NOW) == path
    assert report.newest_report(tmp_path / "reports") == path
    assert report.newest_report(tmp_path / "nothing here") is None


def test_the_scheduled_report_covers_the_week_that_ended(conn, config, tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_HOME", str(tmp_path))
    # Tuesday of the next week: the report of Monday 14 to Monday 21 December.
    path = report.write_last_week(conn, config, now=local_midnight(2026, 12, 22))
    assert path == tmp_path / "reports" / "2026-W51.md"
    text = path.read_text(encoding="utf-8")
    monday = local_midnight(2026, 12, 14).astimezone()
    assert f"Last 7 days: {monday:%Y-%m-%d %H:%M} .. " in text
    # The week of 7 to 14 December holds only BEFORE (8 December): it has a report too, but
    # the week before it has no snapshots, so nothing to compare with.
    earlier = report.write_last_week(conn, config, now=local_midnight(2026, 12, 15))
    assert earlier.name == "2026-W50.md"
    assert "Nothing to compare with yet" in earlier.read_text(encoding="utf-8")
    # A week without snapshots writes nothing.
    assert report.write_last_week(conn, config, now=local_midnight(2026, 12, 1)) is None


def test_nothing_to_report_without_snapshots(tmp_path, config, monkeypatch, capsys):
    monkeypatch.setenv("RADAR_HOME", str(tmp_path))
    conn = db.connect(tmp_path / "data" / "radar.db")
    db.init_db(conn)
    assert report.build_report(conn, config, now=NOW) is None
    assert report.write_report(conn, config, now=NOW) is None
    conn.close()
    assert not (tmp_path / "reports").exists()
    assert cli.main(["report"]) == 1
    assert capsys.readouterr().out == "No snapshots in the last 7 days: nothing to report yet.\n"


def test_report_command_needs_a_database(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("RADAR_HOME", str(tmp_path))
    assert cli.main(["report"]) == 1
    assert "Run `radar setup` first" in capsys.readouterr().out
