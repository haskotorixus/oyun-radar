import httpx
import pytest

from radar import db
from radar.sources import steam

CONFIG = {
    "http": {"timeout_seconds": 5, "max_retries": 3},
    "steam": {"players_request_interval_seconds": 0.2},
    "steam_extra_apps": {"Grand Theft Auto V": [3240220]},
}

NOW = "2026-12-19T09:00:00+00:00"


class FakeSteam:
    """Stands in for GetNumberOfCurrentPlayers, answering like the live API."""

    def __init__(self, players, broken=()):
        self.players = players  # app id -> player count; other ids are unknown to Steam
        self.broken = set(broken)  # app ids that always fail with HTTP 500
        self.asked = []

    def __call__(self, request):
        assert request.url.path == "/ISteamUserStats/GetNumberOfCurrentPlayers/v1/"
        appid = int(request.url.params["appid"])
        self.asked.append(appid)
        if appid in self.broken:
            return httpx.Response(500)
        if appid not in self.players:
            return httpx.Response(404, json={"response": {"result": 42}})
        return httpx.Response(
            200, json={"response": {"player_count": self.players[appid], "result": 1}}
        )


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(tmp_path / "test.db")
    db.init_db(connection)
    with connection:
        for name, appid, is_game in [
            ("Grand Theft Auto V", 271590, 1),
            ("Counter-Strike", 730, 1),
            ("Dota 2", 570, 1),
            ("Ghost Game", 999999, 1),  # Steam does not know this app
            ("Fortnite", None, 1),  # not on Steam
            ("Just Chatting", None, 0),
            ("Software Toy", 431960, 0),  # not a game: not measured
        ]:
            connection.execute(
                "INSERT INTO games (name, steam_appid, is_game, first_seen) VALUES (?, ?, ?, ?)",
                (name, appid, is_game, NOW),
            )
    yield connection
    connection.close()


def run_collect(conn, fake, sleeps=None):
    http_client = httpx.Client(transport=httpx.MockTransport(fake))
    record = sleeps.append if sleeps is not None else (lambda seconds: None)
    return steam.collect(conn, CONFIG, http_client=http_client, sleep=record)


def test_collect_measures_every_game_app_and_the_extra_apps(conn):
    fake = FakeSteam({271590: 61783, 3240220: 58146, 730: 1_400_000, 570: 650_000})
    sleeps = []
    result = run_collect(conn, fake, sleeps)

    assert fake.asked == [570, 730, 271590, 999999, 3240220]  # ascending, non-games left out
    assert result.apps == 5
    assert result.rows_written == 4
    assert result.missing == [999999]
    assert sleeps == [0.2] * 4  # a pause between requests, none before the first

    rows = conn.execute(
        "SELECT collected_at, steam_appid, current_players FROM steam_snapshots "
        "ORDER BY steam_appid"
    ).fetchall()
    assert [(appid, players) for _, appid, players in rows] == [
        (570, 650_000), (730, 1_400_000), (271590, 61783), (3240220, 58146)
    ]
    assert {collected_at for collected_at, _, _ in rows} == {result.collected_at}


def test_ranking_names_games_and_leaves_extra_apps_unnamed(conn):
    fake = FakeSteam({271590: 61783, 3240220: 58146, 730: 1_400_000, 570: 650_000})
    result = run_collect(conn, fake)

    ranking = db.steam_snapshot_ranking(conn, result.collected_at, limit=3)
    assert ranking == [
        db.SteamRankingRow(1, 730, "Counter-Strike", 1_400_000),
        db.SteamRankingRow(2, 570, "Dota 2", 650_000),
        db.SteamRankingRow(3, 271590, "Grand Theft Auto V", 61783),
    ]
    (extra,) = [r for r in db.steam_snapshot_ranking(conn, result.collected_at, 10)
                if r.steam_appid == 3240220]
    assert extra.name is None


def test_server_errors_are_retried_and_then_stop_the_run_without_writing(conn):
    fake = FakeSteam({271590: 1, 3240220: 1, 730: 1, 570: 1}, broken={730})
    with pytest.raises(httpx.HTTPStatusError):
        run_collect(conn, fake)
    assert fake.asked.count(730) == 4  # first try + 3 retries
    assert conn.execute("SELECT COUNT(*) FROM steam_snapshots").fetchone() == (0,)


def test_zero_players_is_a_count_not_a_missing_app(conn):
    fake = FakeSteam({271590: 0, 3240220: 0, 730: 0, 570: 0})
    result = run_collect(conn, fake)
    assert result.rows_written == 4
    assert result.missing == [999999]


@pytest.mark.parametrize(
    "body",
    [{"response": {"result": 42}}, {"response": {"result": 1}}, {}],
)
def test_answers_without_a_count_give_none(body):
    def handler(request):
        return httpx.Response(200, json=body)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    assert steam.fetch_current_players(http_client, 1) is None


def test_extra_appids_reads_every_list():
    config = {"steam_extra_apps": {"A": [1, 2], "B": [3]}}
    assert steam.extra_appids(config) == [1, 2, 3]
    assert steam.extra_appids({}) == []
