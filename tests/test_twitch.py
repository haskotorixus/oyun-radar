import time

import httpx
import pytest

from radar import db
from radar.sources import twitch
from radar.sources.twitch import Credentials, TwitchAuthError, TwitchClient

CREDENTIALS = Credentials(client_id="test-client-id", client_secret="test-secret-value")

CONFIG = {
    "http": {"timeout_seconds": 5, "max_retries": 3},
    "twitch": {
        "top_games": 3,
        "languages": ["all", "tr"],
        "max_stream_pages_per_game": 2,
        "max_pages_per_language_scan": 5,
    },
    "non_game_categories": {"names": ["Just Chatting"]},
}


def stream(stream_id, viewers, game_id="", game_name=""):
    return {"id": stream_id, "viewer_count": viewers, "game_id": game_id, "game_name": game_name}


def stream_page_body(pages, index):
    """Like the real API: a page holding streams always comes with a cursor, even the last
    one; the request after it returns an empty page without a cursor."""
    if index < len(pages):
        return {"data": pages[index], "pagination": {"cursor": str(index + 1)}}
    return {"data": [], "pagination": {}}


class FakeTwitch:
    """Stands in for Twitch: answers token, /games/top, /games and /streams requests."""

    def __init__(self, games=(), pages=None, language_pages=None, catalog=None):
        self.games = list(games)
        # (game_id, language) -> list of pages; each page is a list of streams.
        self.pages = pages or {}
        # language -> list of pages, for /streams?language=.. without a game filter.
        self.language_pages = language_pages or {}
        # game id -> /games item, for /games?id=..
        self.catalog = catalog or {}
        self.requests = []
        self.tokens_issued = 0
        self.token_status = 200
        self.unauthorized_left = 0  # answer this many API calls with 401
        self.failing_game = None  # /streams for this game always returns 500
        self.headers = {}

    def __call__(self, request):
        self.requests.append(request)
        if request.url.host == "id.twitch.tv":
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"message": "invalid client"})
            self.tokens_issued += 1
            return httpx.Response(
                200,
                json={"access_token": f"token-{self.tokens_issued}", "expires_in": 3600,
                      "token_type": "bearer"},
            )
        if self.unauthorized_left:
            self.unauthorized_left -= 1
            return httpx.Response(401, json={"message": "Invalid OAuth token"})
        if request.url.path == "/helix/games/top":
            return httpx.Response(
                200, json={"data": self.games, "pagination": {}}, headers=self.headers
            )
        if request.url.path == "/helix/games":
            ids = request.url.params.get_list("id")
            data = [self.catalog[i] for i in ids if i in self.catalog]
            return httpx.Response(200, json={"data": data}, headers=self.headers)
        if request.url.path == "/helix/streams":
            params = request.url.params
            index = int(params.get("after", "0"))
            if "game_id" in params:
                if params["game_id"] == self.failing_game:
                    return httpx.Response(500)
                pages = self.pages.get((params["game_id"], params.get("language", "all")), [])
            else:
                pages = self.language_pages.get(params["language"], [])
            return httpx.Response(200, json=stream_page_body(pages, index), headers=self.headers)
        return httpx.Response(404)

    def requests_to(self, path):
        return [r for r in self.requests if r.url.path == path]

    def stream_requests(self):
        return self.requests_to("/helix/streams")


def make_client(fake, sleep=lambda seconds: None):
    http_client = httpx.Client(transport=httpx.MockTransport(fake))
    return TwitchClient(http_client, CREDENTIALS, sleep=sleep)


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(tmp_path / "test.db")
    db.init_db(connection)
    yield connection
    connection.close()


# --- Streams -------------------------------------------------------------------------------


def test_sum_streams_adds_pages_and_stops_at_page_limit():
    pages = [[stream("a", 100), stream("b", 50)], [stream("c", 10)], [stream("d", 1)]]
    fake = FakeTwitch(pages={("7", "all"): pages})
    totals = twitch.sum_streams(make_client(fake), "7", "all", max_pages=2)
    assert totals == twitch.StreamTotals(
        viewers=160, channels=3, pages_fetched=2, truncated=True
    )
    assert len(fake.stream_requests()) == 2


def test_sum_streams_stops_on_last_page():
    pages = [[stream("a", 5)], [stream("b", 4)]]
    fake = FakeTwitch(pages={("7", "all"): pages})
    totals = twitch.sum_streams(make_client(fake), "7", "all", max_pages=5)
    assert totals == twitch.StreamTotals(viewers=9, channels=2, pages_fetched=2, truncated=False)
    assert len(fake.stream_requests()) == 3  # the third one finds the empty end page


def test_empty_end_page_is_not_counted():
    # 48 streams fit on one page; the second request only finds the end of the list.
    pages = [[stream(str(n), 10) for n in range(48)]]
    fake = FakeTwitch(pages={("7", "tr"): pages})
    totals = twitch.sum_streams(make_client(fake), "7", "tr", max_pages=2)
    assert totals == twitch.StreamTotals(
        viewers=480, channels=48, pages_fetched=1, truncated=False
    )


def test_sum_streams_with_no_live_streams():
    totals = twitch.sum_streams(make_client(FakeTwitch()), "7", "tr", max_pages=2)
    assert totals == twitch.StreamTotals(viewers=0, channels=0, pages_fetched=0, truncated=False)


def test_sum_streams_counts_a_repeated_stream_once():
    pages = [[stream("a", 100), stream("b", 50)], [stream("b", 50), stream("c", 1)]]
    fake = FakeTwitch(pages={("7", "all"): pages})
    totals = twitch.sum_streams(make_client(fake), "7", "all", max_pages=5)
    assert totals.channels == 3
    assert totals.viewers == 151


def test_language_filter_is_sent_only_for_a_specific_language():
    fake = FakeTwitch()
    client = make_client(fake)
    twitch.sum_streams(client, "7", "all", max_pages=1)
    twitch.sum_streams(client, "7", "tr", max_pages=1)
    all_request, tr_request = fake.stream_requests()
    assert "language" not in all_request.url.params
    assert tr_request.url.params["language"] == "tr"
    assert tr_request.url.params["first"] == "100"


def test_empty_page_with_a_cursor_does_not_end_the_list():
    # Twitch docs: a page near the end can be empty and still carry a cursor.
    pages = [[stream("a", 5)], [], [stream("b", 4)]]
    fake = FakeTwitch(pages={("7", "all"): pages})
    totals = twitch.sum_streams(make_client(fake), "7", "all", max_pages=10)
    assert totals == twitch.StreamTotals(viewers=9, channels=2, pages_fetched=2, truncated=False)


# --- Language scan -------------------------------------------------------------------------


def test_scan_language_groups_streams_by_category():
    pages = [
        [stream("e", 20, "1", "Just Chatting"), stream("f", 40, "2", "Big Game"),
         stream("g", 70, "4", "Rise Online World")],
        [stream("h", 5, "4", "Rise Online World"),
         stream("g", 70, "4", "Rise Online World"),  # repeated on the next page
         stream("i", 3)],  # no category set
    ]
    fake = FakeTwitch(language_pages={"tr": pages})
    scan = twitch.scan_language(make_client(fake), "tr", max_pages=5)

    assert scan.viewers == {"1": 20, "2": 40, "4": 75}
    assert scan.channels == {"1": 1, "2": 1, "4": 2}
    assert scan.game_names["4"] == "Rise Online World"
    assert scan.uncategorized_streams == 1
    assert scan.pages_fetched == 2
    assert scan.truncated is False
    first_request = fake.stream_requests()[0]
    assert first_request.url.params["language"] == "tr"
    assert "game_id" not in first_request.url.params


def test_scan_language_reports_page_limit():
    pages = [[stream("a", 9, "1")], [stream("b", 8, "1")], [stream("c", 7, "1")]]
    fake = FakeTwitch(language_pages={"tr": pages})
    scan = twitch.scan_language(make_client(fake), "tr", max_pages=2)
    assert scan.truncated is True
    assert scan.channels == {"1": 2}


def test_rank_by_viewers():
    scan = twitch.LanguageScan(
        language="tr",
        viewers={"a": 10, "b": 50, "c": 10},
        channels={"a": 1, "b": 3, "c": 2},
        game_names={},
        uncategorized_streams=0,
        pages_fetched=1,
        truncated=False,
    )
    # b has most viewers; a and c tie on viewers, c has more channels.
    assert twitch.rank_by_viewers(scan) == {"b": 1, "c": 2, "a": 3}


# --- Game lookup ---------------------------------------------------------------------------


def test_fetch_games_asks_for_100_ids_at_a_time_and_skips_unknown_ids():
    catalog = {str(n): {"id": str(n), "name": f"Game {n}", "igdb_id": str(n)} for n in range(150)}
    catalog["5"]["igdb_id"] = ""
    del catalog["7"]  # Twitch does not know this id
    fake = FakeTwitch(catalog=catalog)
    ids = [str(n) for n in range(150)]

    found = twitch.fetch_games(make_client(fake), ids)

    requests = fake.requests_to("/helix/games")
    assert [len(r.url.params.get_list("id")) for r in requests] == [100, 50]
    assert len(found) == 149
    assert found["42"] == twitch.GameInfo("42", "Game 42", 42)
    assert found["5"].igdb_id is None


# --- Top games -----------------------------------------------------------------------------


def test_fetch_top_games_keeps_order_and_reads_igdb_id():
    fake = FakeTwitch(
        games=[
            {"id": "1", "name": "Just Chatting", "igdb_id": ""},
            {"id": "2", "name": "Some Game", "igdb_id": "1234"},
            {"id": "3", "name": "Other Game", "igdb_id": "99"},
        ]
    )
    games = twitch.fetch_top_games(make_client(fake), count=2)
    assert games == [
        twitch.TopGame("1", "Just Chatting", None, 1),
        twitch.TopGame("2", "Some Game", 1234, 2),
    ]


# --- Token and rate limit ------------------------------------------------------------------


def test_secret_is_sent_in_the_body_not_the_url():
    fake = FakeTwitch()
    make_client(fake).get("/games/top", {"first": 1})
    token_request = fake.requests[0]
    assert token_request.method == "POST"
    assert "test-secret-value" not in str(token_request.url)
    assert b"client_secret=test-secret-value" in token_request.content
    api_request = fake.requests[1]
    assert api_request.headers["Client-Id"] == "test-client-id"
    assert api_request.headers["Authorization"] == "Bearer token-1"


def test_expired_token_is_renewed_once():
    fake = FakeTwitch()
    fake.unauthorized_left = 1
    make_client(fake).get("/games/top", {"first": 1})
    assert fake.tokens_issued == 2
    assert fake.requests[-1].headers["Authorization"] == "Bearer token-2"


def test_rejected_credentials_give_a_clear_error_without_the_secret():
    fake = FakeTwitch()
    fake.token_status = 403
    with pytest.raises(TwitchAuthError) as error:
        make_client(fake).get("/games/top", {"first": 1})
    assert "TWITCH_CLIENT_SECRET" in str(error.value)
    assert "test-secret-value" not in str(error.value)


def test_credentials_repr_hides_the_secret():
    assert "test-secret-value" not in repr(CREDENTIALS)


def test_waits_when_rate_limit_is_nearly_used_up():
    fake = FakeTwitch()
    fake.headers = {"Ratelimit-Remaining": "2", "Ratelimit-Reset": str(int(time.time()) + 10)}
    waits = []
    make_client(fake, sleep=waits.append).get("/games/top", {"first": 1})
    assert len(waits) == 1
    assert 9.0 < waits[0] <= 11.0


# --- Whole run -----------------------------------------------------------------------------


def fake_run():
    return FakeTwitch(
        games=[
            {"id": "1", "name": "Just Chatting", "igdb_id": ""},
            {"id": "2", "name": "Big Game", "igdb_id": "1234"},
            {"id": "3", "name": "Small Game", "igdb_id": "99"},
        ],
        pages={
            ("1", "all"): [[stream("a", 900)]],
            ("2", "all"): [[stream("b", 500), stream("c", 300)]],
            ("3", "all"): [[stream("d", 50)]],
        },
        language_pages={
            # Small Game (3) has no Turkish streams; Rise Online World (4) is not in the
            # global top list but leads in Turkish.
            "tr": [
                [stream("e", 20, "1", "Just Chatting"), stream("f", 40, "2", "Big Game"),
                 stream("g", 70, "4", "Rise Online World")],
                [stream("h", 5, "4", "Rise Online World"), stream("i", 3)],
            ],
        },
        catalog={"4": {"id": "4", "name": "Rise Online World", "igdb_id": "555"}},
    )


def run_collect(conn, fake, monkeypatch, collected_at):
    monkeypatch.setattr(db, "utc_now", lambda: collected_at)
    http_client = httpx.Client(transport=httpx.MockTransport(fake))
    return twitch.collect(
        conn, CONFIG, CREDENTIALS, http_client=http_client, sleep=lambda seconds: None
    )


def test_collect_writes_games_and_snapshots(conn, monkeypatch):
    fake = fake_run()
    result = run_collect(conn, fake, monkeypatch, "2026-12-18T09:00:00+00:00")
    assert result.games == 4
    assert result.rows_written == 7  # 3 top games in "all" + 4 categories in "tr"

    games = conn.execute(
        "SELECT twitch_game_id, name, igdb_id, is_game FROM games ORDER BY twitch_game_id"
    ).fetchall()
    assert games == [
        ("1", "Just Chatting", None, 0),
        ("2", "Big Game", 1234, 1),
        ("3", "Small Game", 99, 1),
        ("4", "Rise Online World", 555, 1),
    ]

    snapshots = conn.execute(
        "SELECT language, twitch_game_id, viewers, channels, rank, pages_fetched "
        "FROM twitch_snapshots ORDER BY language, twitch_game_id"
    ).fetchall()
    assert snapshots == [
        ("all", "1", 900, 1, 1, 1),  # "all": Twitch's own order, pages per game
        ("all", "2", 800, 2, 2, 1),
        ("all", "3", 50, 1, 3, 1),
        ("tr", "1", 20, 1, 3, 2),  # "tr": ordered by Turkish viewers, pages of the scan
        ("tr", "2", 40, 1, 2, 2),
        ("tr", "3", 0, 0, None, 2),  # no Turkish streams: no rank
        ("tr", "4", 75, 2, 1, 2),  # found only by the Turkish scan
    ]

    # Only the category outside the top list is looked up.
    (games_request,) = fake.requests_to("/helix/games")
    assert games_request.url.params.get_list("id") == ["4"]


def test_category_unknown_to_get_games_keeps_the_stream_name(conn, monkeypatch):
    fake = fake_run()
    fake.catalog = {}
    run_collect(conn, fake, monkeypatch, "2026-12-18T09:00:00+00:00")
    row = conn.execute("SELECT name, igdb_id FROM games WHERE twitch_game_id = '4'").fetchone()
    assert row == ("Rise Online World", None)


def test_ranking_marks_categories_outside_the_top_list(conn, monkeypatch):
    run_collect(conn, fake_run(), monkeypatch, "2026-12-18T09:00:00+00:00")
    ranking = db.twitch_snapshot_ranking(conn, "2026-12-18T09:00:00+00:00", "tr")
    assert [(r.rank, r.name, r.in_top_list, r.is_game) for r in ranking] == [
        (1, "Rise Online World", False, True),
        (2, "Big Game", True, True),
        (3, "Just Chatting", True, False),
    ]


def test_second_run_keeps_first_seen(conn, monkeypatch):
    run_collect(conn, fake_run(), monkeypatch, "2026-12-18T09:00:00+00:00")
    run_collect(conn, fake_run(), monkeypatch, "2026-12-18T13:00:00+00:00")
    first_seen = conn.execute("SELECT DISTINCT first_seen FROM games").fetchall()
    assert first_seen == [("2026-12-18T09:00:00+00:00",)]
    (snapshot_count,) = conn.execute("SELECT COUNT(*) FROM twitch_snapshots").fetchone()
    assert snapshot_count == 14


def test_failure_part_way_writes_nothing(conn, monkeypatch):
    fake = fake_run()
    fake.failing_game = "3"
    with pytest.raises(httpx.HTTPStatusError):
        run_collect(conn, fake, monkeypatch, "2026-12-18T09:00:00+00:00")
    assert conn.execute("SELECT COUNT(*) FROM games").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM twitch_snapshots").fetchone() == (0,)
