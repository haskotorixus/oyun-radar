import json

import httpx
import pytest

from radar import db
from radar.sources import steam

CONFIG = {
    "http": {"timeout_seconds": 5, "max_retries": 3},
    "steam": {
        "players_request_interval_seconds": 0.2,
        "reviews_per_game_per_day": 3,
        "review_languages": ["all", "turkish"],
        "reviews_request_interval_seconds": 1.0,
    },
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


# --- Reviews -------------------------------------------------------------------------------


def review(rid, language, created, voted_up=True, minutes=600, text="text"):
    return {
        "recommendationid": rid,
        "author": {"steamid": "1", "playtime_at_review": minutes},
        "language": language,
        "review": text,
        "timestamp_created": created,
        "voted_up": voted_up,
    }


class FakeReviews:
    """Stands in for IUserReviewsService/GetAppReviews: newest first, small pages, an empty
    page at the end (like the live API). Apps it has no reviews for give an empty answer."""

    PAGE = 2

    def __init__(self, reviews, broken=()):
        self.reviews = reviews  # app id -> reviews, newest first
        self.broken = set(broken)
        self.queries = []

    def add(self, appid, *new):
        self.reviews[appid] = list(new) + self.reviews.get(appid, [])

    def __call__(self, request):
        assert request.url.path == "/IUserReviewsService/GetAppReviews/v1/"
        query = json.loads(request.url.params["input_json"])
        self.queries.append(query)
        appid = query["appid"]
        if appid in self.broken:
            return httpx.Response(500)
        if appid not in self.reviews:
            return httpx.Response(200, json={"response": {}})
        (language,) = query["languages"]
        matching = [r for r in self.reviews[appid] if language in ("all", r["language"])]
        start = 0 if query["cursor"] == "*" else int(query["cursor"])
        page = matching[start : start + self.PAGE]
        cursor = str(start + len(page)) if page else query["cursor"]
        return httpx.Response(200, json={"response": {
            "query_summary": {"num_reviews": len(page)}, "reviews": page, "cursor": cursor,
        }})


def world():
    # App 730, newest first: r6 en, r5 tr, r4 en, r3 tr, r2 tr, r1 en. App 570: one review.
    return FakeReviews({
        730: [review("r6", "english", 600), review("r5", "turkish", 500, voted_up=False),
              review("r4", "english", 400), review("r3", "turkish", 300),
              review("r2", "turkish", 200), review("r1", "english", 100)],
        570: [review("d1", "english", 50)],
    })


def run_reviews(conn, fake, sleeps=None, max_apps=None):
    http_client = httpx.Client(transport=httpx.MockTransport(fake))
    record = sleeps.append if sleeps is not None else (lambda seconds: None)
    return steam.collect_reviews(conn, CONFIG, max_apps=max_apps, http_client=http_client,
                                 sleep=record)


def stored_ids(conn):
    return sorted(rid for (rid,) in conn.execute("SELECT recommendationid FROM reviews"))


def pass_of(result, appid, language):
    (found,) = [p for p in result.passes if p.steam_appid == appid and p.language == language]
    return found


def test_first_run_reads_each_language_up_to_the_daily_limit(conn):
    result = run_reviews(conn, world())

    all_pass = pass_of(result, 730, "all")
    assert [r.recommendationid for r in all_pass.reviews] == ["r6", "r5", "r4"]
    assert (all_pass.capped, all_pass.pages) == (True, 2)
    # The Turkish pass does not stop at r5, which the "all" pass found a moment ago.
    tr_pass = pass_of(result, 730, "turkish")
    assert [r.recommendationid for r in tr_pass.reviews] == ["r5", "r3", "r2"]
    assert tr_pass.capped

    assert pass_of(result, 570, "all").reviews[0].recommendationid == "d1"
    assert result.rows_written == 6  # r5 found twice, stored once
    assert stored_ids(conn) == ["d1", "r2", "r3", "r4", "r5", "r6"]


def test_second_run_stores_nothing_new(conn):
    run_reviews(conn, world())
    result = run_reviews(conn, world())

    assert result.rows_written == 0
    assert all(not p.reviews for p in result.passes)
    assert pass_of(result, 730, "all").reached_known
    assert pass_of(result, 730, "turkish").reached_known
    assert result.total_stored == 6


def test_later_run_stores_only_reviews_written_since(conn):
    fake = world()
    run_reviews(conn, fake)
    fake.add(730, review("r8", "english", 800), review("r7", "turkish", 700))
    result = run_reviews(conn, fake)

    assert [r.recommendationid for r in pass_of(result, 730, "all").reviews] == ["r8", "r7"]
    assert [r.recommendationid for r in pass_of(result, 730, "turkish").reviews] == ["r7"]
    assert result.rows_written == 2


def test_a_short_list_ends_with_the_empty_page(conn):
    result = run_reviews(conn, world())
    only = pass_of(result, 570, "all")
    # Page 1 holds the review; page 2 is the empty page that ends the list.
    assert (len(only.reviews), only.pages, only.capped, only.reached_known) == (1, 2, False, False)
    nothing = pass_of(result, 999999, "all")  # unknown app: empty answer
    assert (nothing.reviews, nothing.pages) == ([], 1)


def test_reviews_are_stored_with_utc_time_and_hours(conn):
    fake = FakeReviews({570: [review("d1", "turkish", 1797631131, voted_up=False, minutes=95,
                                     text="Güzel oyun")]})
    run_reviews(conn, fake)
    row = conn.execute(
        "SELECT recommendationid, steam_appid, created_at, language, voted_up, playtime_hours, "
        "text FROM reviews"
    ).fetchone()
    assert row == ("d1", 570, "2026-12-18T21:58:51+00:00", "turkish", 0, 1.6, "Güzel oyun")


def test_requests_ask_for_recent_reviews_of_every_buyer_and_are_paced(conn):
    fake = world()
    sleeps = []
    result = run_reviews(conn, fake, sleeps)

    first = fake.queries[0]
    assert first == {"appid": 570, "filter": 1, "languages": ["all"], "purchase_type": 1,
                     "num_per_page": 100, "cursor": "*"}
    assert len(fake.queries) == result.requests_sent
    assert sleeps == [1.0] * (result.requests_sent - 1)


def test_max_apps_limits_the_run(conn):
    fake = world()
    result = run_reviews(conn, fake, max_apps=2)
    assert result.apps == 2
    assert {q["appid"] for q in fake.queries} == {570, 730}


def test_a_failing_app_stops_the_run_without_writing(conn):
    fake = world()
    fake.broken = {271590}
    with pytest.raises(httpx.HTTPStatusError):
        run_reviews(conn, fake)
    assert stored_ids(conn) == []
