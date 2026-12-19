import pytest

from radar import cli, collect, db

OLD = "2026-12-19T10:00:00+00:00"
NEW = "2026-12-19T14:00:00+00:00"


@pytest.fixture
def home(monkeypatch, tmp_path):
    """An empty home folder; config.toml comes from the copy shipped in the package."""
    monkeypatch.setenv("RADAR_HOME", str(tmp_path))
    return tmp_path


def make_database(home):
    conn = db.connect(home / "data" / "radar.db")
    db.init_db(conn)
    with conn:
        conn.executemany(
            "INSERT INTO games (name, twitch_game_id, kick_category_id, steam_appid, is_game, "
            "first_seen) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("Old Favourite", "1", None, None, 1, OLD),
                ("Counter-Strike", "2", 10, 730, 1, OLD),
                ("Rise Online World", "3", 11, None, 1, OLD),
                ("Just Chatting", "4", 12, None, 0, OLD),
            ],
        )
        conn.executemany(
            "INSERT INTO twitch_snapshots VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (OLD, "1", "all", 90_000, 900, 1, 1),  # only in the older snapshot
                (NEW, "4", "all", 80_000, 800, 1, 1),
                (NEW, "2", "all", 50_000, 500, 2, 5),
                (NEW, "3", "tr", 3_000, 30, 1, 1),
            ],
        )
        conn.executemany(
            "INSERT INTO kick_snapshots VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(NEW, 11, "tr", 7_000, 70, 0, 1), (NEW, 10, "tr", 2_000, 20, 0, 2)],
        )
        conn.executemany(
            "INSERT INTO steam_snapshots VALUES (?, ?, ?)",
            [(NEW, 730, 1_500_000), (NEW, 3240220, 200_000)],
        )
    conn.close()


def test_top_prints_the_newest_snapshot_of_each_source(home, capsys):
    make_database(home)
    assert cli.main(["top"]) == 0
    out = capsys.readouterr().out
    assert "Old Favourite" not in out  # older snapshot
    assert "Counter-Strike" in out and "Rise Online World" in out
    assert "Non-game categories not listed: Just Chatting" in out
    assert "Top 10 games on Kick (language=tr" in out
    assert "1,500,000" in out  # Steam players
    assert "Grand Theft Auto V (extra app)" in out  # named from [steam_extra_apps]


def test_top_one_source_one_language_and_a_row_limit(home, capsys):
    make_database(home)
    assert cli.main(["top", "kick", "-n", "1"]) == 0
    out = capsys.readouterr().out
    assert "Top 1 games on Kick" in out
    assert "Rise Online World" in out and "Counter-Strike" not in out
    assert "Twitch" not in out and "Steam" not in out

    assert cli.main(["top", "twitch", "--lang", "tr"]) == 0
    out = capsys.readouterr().out
    assert "language=tr" in out and "all languages" not in out


def test_top_says_when_a_snapshot_is_missing(home, capsys):
    make_database(home)
    assert cli.main(["top", "kick", "--lang", "en"]) == 1
    assert "No Kick snapshot (language=en)" in capsys.readouterr().out


def test_top_without_a_database(home, capsys):
    assert cli.main(["top"]) == 1
    assert "No database yet" in capsys.readouterr().out
    assert not (home / "data" / "radar.db").exists()  # nothing created


def test_top_lang_is_not_for_steam(home):
    with pytest.raises(SystemExit) as stop:
        cli.main(["top", "steam", "--lang", "tr"])
    assert stop.value.code == 2


def test_collect_command_hands_its_options_to_collect(monkeypatch):
    seen = {}

    def fake_run(args):
        seen["args"] = args
        return 0

    monkeypatch.setattr(collect, "run", fake_run)
    assert cli.main(["collect", "--force"]) == 0
    assert seen["args"].force is True and seen["args"].source is None


@pytest.mark.parametrize("argv", [
    [],
    ["collect", "--force", "--source", "kick"],
    ["collect", "--max-pages", "2"],
    ["top", "youtube"],
    ["top", "-n", "0"],
])
def test_usage_errors(argv):
    with pytest.raises(SystemExit) as stop:
        cli.main(argv)
    assert stop.value.code == 2


def test_latest_snapshot_time(tmp_path):
    conn = db.connect(tmp_path / "radar.db")
    db.init_db(conn)
    assert db.latest_snapshot_time(conn, "steam_snapshots") is None
    with conn:
        conn.executemany(
            "INSERT INTO twitch_snapshots VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(OLD, "1", "tr", 1, 1, 1, 1), (NEW, "1", "all", 1, 1, 1, 1)],
        )
    assert db.latest_snapshot_time(conn, "twitch_snapshots") == NEW
    assert db.latest_snapshot_time(conn, "twitch_snapshots", "tr") == OLD
    with pytest.raises(ValueError):
        db.latest_snapshot_time(conn, "games")
    conn.close()
