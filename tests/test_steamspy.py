import json

import httpx
import pytest

from radar import db
from radar.sources import steamspy

CONFIG = {
    "http": {"timeout_seconds": 5, "max_retries": 3},
    "steamspy": {"request_interval_seconds": 1.0},
    "steam_extra_apps": {"Grand Theft Auto V": [3240220]},
}

NOW = "2026-12-19T09:00:00+00:00"


def details(appid, name, owners, price, tags):
    return {"appid": appid, "name": name, "developer": "", "publisher": "", "owners": owners,
            "price": price, "initialprice": price, "discount": "0", "ccu": 0, "tags": tags}


class FakeSteamSpy:
    """Stands in for api.php?request=appdetails, answering like the live API."""

    def __init__(self, apps, broken=()):
        self.apps = apps  # app id -> answer; other ids get the "unknown app" answer
        self.broken = set(broken)
        self.asked = []

    def __call__(self, request):
        assert request.url.host == "steamspy.com" and request.url.path == "/api.php"
        assert request.url.params["request"] == "appdetails"
        appid = int(request.url.params["appid"])
        self.asked.append(appid)
        if appid in self.broken:
            return httpx.Response(503)
        unknown = details(appid, None, "0 .. 20,000", None, [])
        return httpx.Response(200, json=self.apps.get(appid, unknown))


def world():
    return FakeSteamSpy({
        730: details(730, "Counter-Strike: Global Offensive", "200,000,000 .. 500,000,000", "0",
                     {"Shooter": 66812, "FPS": 92933, "Multiplayer": 63705}),
        271590: details(271590, "Grand Theft Auto V Legacy", "50,000,000 .. 100,000,000",
                        "2998", {"Open World": 30000, "Action": 20000}),
        3240220: details(3240220, "Grand Theft Auto V Enhanced", "10,000,000 .. 20,000,000",
                         "2998", {"Open World": 1000}),
        4633090: details(4633090, "Misa Online", "0 .. 20,000", "0", []),  # not released yet
        570: details(999999, "Hidden", "0 .. 20,000", "0", []),  # data hidden by the developer
    })


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(tmp_path / "test.db")
    db.init_db(connection)
    with connection:
        for name, appid in [("Counter-Strike", 730), ("Dota 2", 570),
                            ("Grand Theft Auto V", 271590), ("Misa Online", 4633090),
                            ("Ghost Game", 999998)]:
            connection.execute(
                "INSERT INTO games (name, steam_appid, is_game, first_seen) VALUES (?, ?, 1, ?)",
                (name, appid, NOW),
            )
    yield connection
    connection.close()


def run_collect(conn, fake, sleeps=None):
    http_client = httpx.Client(transport=httpx.MockTransport(fake))
    record = sleeps.append if sleeps is not None else (lambda seconds: None)
    return steamspy.collect(conn, CONFIG, http_client=http_client, sleep=record)


def test_collect_stores_owners_price_and_tags_for_today(conn):
    fake = world()
    sleeps = []
    result = run_collect(conn, fake, sleeps)

    assert fake.asked == [570, 730, 271590, 999998, 3240220, 4633090]
    assert sleeps == [1.0] * 5  # one request per second at most
    assert result.rows_written == 4
    assert result.missing == [570, 999998]  # hidden, unknown

    rows = {r.steam_appid: r for r in db.steamspy_rows(conn, result.collected_on)}
    assert sorted(rows) == [730, 271590, 3240220, 4633090]
    cs = rows[730]
    assert (cs.name, cs.owners_range, cs.price) == (
        "Counter-Strike", "200,000,000 .. 500,000,000", 0)
    assert list(json.loads(cs.tags).items()) == [  # most votes first
        ("FPS", 92933), ("Shooter", 66812), ("Multiplayer", 63705)]
    assert rows[271590].price == 2998
    assert rows[3240220].name is None  # extra app from config.toml: no games row
    assert rows[4633090].tags == "{}"  # no tags arrive as []


def test_second_run_on_the_same_day_replaces_the_rows(conn):
    run_collect(conn, world())
    fake = world()
    fake.apps[730]["owners"] = "100,000,000 .. 200,000,000"
    result = run_collect(conn, fake)

    assert conn.execute("SELECT COUNT(*) FROM steamspy").fetchone() == (4,)
    (cs,) = [r for r in db.steamspy_rows(conn, result.collected_on) if r.steam_appid == 730]
    assert cs.owners_range == "100,000,000 .. 200,000,000"


def test_an_error_stops_the_run_without_writing(conn):
    fake = world()
    fake.broken = {271590}
    with pytest.raises(httpx.HTTPStatusError):
        run_collect(conn, fake)
    assert conn.execute("SELECT COUNT(*) FROM steamspy").fetchone() == (0,)


@pytest.mark.parametrize(
    ("value", "expected"), [("1999", 1999), ("0", 0), (None, None), ("", None), (499, 499)]
)
def test_parse_price(value, expected):
    assert steamspy.parse_price(value) == expected


@pytest.mark.parametrize(
    ("owners", "expected"),
    [("1,000,000 .. 2,000,000", 1_000_000), ("0 .. 20,000", 0), ("", 0), ("n/a", 0)],
)
def test_owners_lower_bound(owners, expected):
    assert steamspy.owners_lower_bound(owners) == expected
