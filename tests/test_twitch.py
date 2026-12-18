import time

import httpx
import pytest

from radar import db
from radar.sources import twitch
from radar.sources.twitch import Credentials, TwitchAuthError, TwitchClient

CREDENTIALS = Credentials(client_id="test-client-id", client_secret="test-secret-value")

CONFIG = {
    "http": {"timeout_seconds": 5, "max_retries": 3},
    "twitch": {"top_games": 3, "max_stream_pages_per_game": 2, "languages": ["all", "tr"]},
    "non_game_categories": {"names": ["Just Chatting"]},
}


def stream(stream_id, viewers):
    return {"id": stream_id, "viewer_count": viewers}


class FakeTwitch:
    """Stands in for Twitch: answers token, /games/top and /streams requests."""

    def __init__(self, games=(), pages=None):
        self.games = list(games)
        # (game_id, language) -> list of pages; each page is a list of streams.
        self.pages = pages or {}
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
        if request.url.path == "/helix/streams":
            game_id = request.url.params["game_id"]
            if game_id == self.failing_game:
                return httpx.Response(500)
            pages = self.pages.get((game_id, request.url.params.get("language", "all")), [])
            index = int(request.url.params.get("after", "0"))
            if index < len(pages):
                # Like the real API: a page holding streams always comes with a cursor,
                # even the last one; the request after it returns an empty page.
                body = {"data": pages[index], "pagination": {"cursor": str(index + 1)}}
            else:
                body = {"data": [], "pagination": {}}
            return httpx.Response(200, json=body, headers=self.headers)
        return httpx.Response(404)

    def stream_requests(self):
        return [r for r in self.requests if r.url.path == "/helix/streams"]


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
            ("1", "tr"): [[stream("e", 20)]],
            ("2", "tr"): [[stream("f", 40)]],
            # Small Game has no Turkish streams.
        },
    )


def run_collect(conn, fake, monkeypatch, collected_at):
    monkeypatch.setattr(db, "utc_now", lambda: collected_at)
    http_client = httpx.Client(transport=httpx.MockTransport(fake))
    return twitch.collect(
        conn, CONFIG, CREDENTIALS, http_client=http_client, sleep=lambda seconds: None
    )


def test_collect_writes_games_and_snapshots(conn, monkeypatch):
    result = run_collect(conn, fake_run(), monkeypatch, "2026-12-18T09:00:00+00:00")
    assert result.games == 3
    assert result.rows_written == 6  # 3 games x 2 languages

    games = conn.execute(
        "SELECT twitch_game_id, name, igdb_id, is_game FROM games ORDER BY twitch_game_id"
    ).fetchall()
    assert games == [
        ("1", "Just Chatting", None, 0),
        ("2", "Big Game", 1234, 1),
        ("3", "Small Game", 99, 1),
    ]

    snapshots = conn.execute(
        "SELECT language, twitch_game_id, viewers, channels, rank, pages_fetched "
        "FROM twitch_snapshots ORDER BY language, twitch_game_id"
    ).fetchall()
    assert snapshots == [
        ("all", "1", 900, 1, 1, 1),  # "all": Twitch's own order
        ("all", "2", 800, 2, 2, 1),
        ("all", "3", 50, 1, 3, 1),
        ("tr", "1", 20, 1, 2, 1),  # "tr": ordered by Turkish viewers
        ("tr", "2", 40, 1, 1, 1),
        ("tr", "3", 0, 0, None, 0),  # no Turkish streams: no rank
    ]


def test_second_run_keeps_first_seen(conn, monkeypatch):
    run_collect(conn, fake_run(), monkeypatch, "2026-12-18T09:00:00+00:00")
    run_collect(conn, fake_run(), monkeypatch, "2026-12-18T13:00:00+00:00")
    first_seen = conn.execute("SELECT DISTINCT first_seen FROM games").fetchall()
    assert first_seen == [("2026-12-18T09:00:00+00:00",)]
    (snapshot_count,) = conn.execute("SELECT COUNT(*) FROM twitch_snapshots").fetchone()
    assert snapshot_count == 12


def test_failure_part_way_writes_nothing(conn, monkeypatch):
    fake = fake_run()
    fake.failing_game = "3"
    with pytest.raises(httpx.HTTPStatusError):
        run_collect(conn, fake, monkeypatch, "2026-12-18T09:00:00+00:00")
    assert conn.execute("SELECT COUNT(*) FROM games").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM twitch_snapshots").fetchone() == (0,)
