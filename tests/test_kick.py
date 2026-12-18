import httpx
import pytest

from radar import db
from radar.sources import kick
from radar.sources.kick import Credentials, KickAuthError, KickClient

CREDENTIALS = Credentials(client_id="kick-client-id", client_secret="kick-secret-value")

CONFIG = {
    "http": {"timeout_seconds": 5, "max_retries": 3},
    "kick": {"language": "tr", "max_pages": 5, "request_interval_seconds": 1.0},
    "non_game_categories": {"names": ["Just Chatting", "Slots & Casino"]},
}


def stream(stream_id, viewers, category_id=None, category_name=""):
    category = {"id": category_id, "name": category_name, "thumbnail": ""} if category_id else None
    return {"id": stream_id, "viewer_count": viewers, "category": category, "language_code": "tr"}


class FakeKick:
    """Stands in for Kick: answers token and /public/v2/livestreams requests."""

    def __init__(self, pages=None):
        # language -> list of pages; each page is a list of streams.
        self.pages = pages or {}
        self.requests = []
        self.tokens_issued = 0
        self.token_status = 200
        self.unauthorized_left = 0  # answer this many API calls with 401
        self.failing_page = None  # this page index always returns 500

    def __call__(self, request):
        self.requests.append(request)
        if request.url.host == "id.kick.com":
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_client"})
            self.tokens_issued += 1
            return httpx.Response(
                200,
                json={"access_token": f"token-{self.tokens_issued}", "expires_in": 3600,
                      "token_type": "Bearer"},
            )
        if self.unauthorized_left:
            self.unauthorized_left -= 1
            return httpx.Response(401, json={"message": "Unauthorized"})
        if request.url.path == "/public/v2/livestreams":
            pages = self.pages.get(request.url.params["language_code"], [])
            index = int(request.url.params.get("cursor", "0"))
            if index == self.failing_page:
                return httpx.Response(500)
            data = pages[index] if index < len(pages) else []
            next_cursor = str(index + 1) if index + 1 < len(pages) else ""
            return httpx.Response(
                200,
                json={"data": data, "message": "OK", "pagination": {"next_cursor": next_cursor}},
            )
        return httpx.Response(404)

    def api_requests(self):
        return [r for r in self.requests if r.url.host == "api.kick.com"]


class FakeTime:
    """A clock that only moves when the code sleeps, so waits are checked without waiting."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def make_client(fake, fake_time=None):
    fake_time = fake_time or FakeTime()
    http_client = httpx.Client(transport=httpx.MockTransport(fake))
    return KickClient(
        http_client, CREDENTIALS, interval=1.0, sleep=fake_time.sleep, clock=fake_time.clock
    )


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(tmp_path / "test.db")
    db.init_db(connection)
    yield connection
    connection.close()


# --- Scan ----------------------------------------------------------------------------------


def test_scan_groups_streams_by_category_and_follows_the_cursor():
    pages = [
        [stream("a", 100, 15, "Just Chatting"), stream("b", 50, 8, "GTA V"),
         stream("c", 30, 8, "GTA V")],
        [stream("c", 30, 8, "GTA V"),  # repeated on the next page
         stream("d", 7, 64, "VALORANT"),
         stream("e", 3)],  # no category
    ]
    fake = FakeKick(pages={"tr": pages})
    scan = kick.scan_language(make_client(fake), "tr", max_pages=5)

    assert scan.viewers == {15: 100, 8: 80, 64: 7}
    assert scan.channels == {15: 1, 8: 2, 64: 1}
    assert scan.category_names == {15: "Just Chatting", 8: "GTA V", 64: "VALORANT"}
    assert scan.streams_without_category == 1
    assert scan.pages_fetched == 2
    assert scan.truncated is False

    first, second = fake.api_requests()
    assert first.url.params["language_code"] == "tr"
    assert first.url.params["limit"] == "1000"
    assert "cursor" not in first.url.params
    assert second.url.params["cursor"] == "1"


def test_scan_reports_page_limit():
    pages = [[stream("a", 9, 1, "X")], [stream("b", 8, 1, "X")], [stream("c", 7, 1, "X")]]
    fake = FakeKick(pages={"tr": pages})
    scan = kick.scan_language(make_client(fake), "tr", max_pages=2)
    assert scan.truncated is True
    assert scan.channels == {1: 2}


def test_scan_with_no_live_streams():
    scan = kick.scan_language(make_client(FakeKick()), "tr", max_pages=5)
    assert scan.channels == {}
    assert scan.pages_fetched == 0
    assert scan.truncated is False


# --- Client --------------------------------------------------------------------------------


def test_requests_are_at_least_one_interval_apart():
    pages = [[stream("a", 1, 1, "X")], [stream("b", 1, 1, "X")]]
    fake_time = FakeTime()
    kick.scan_language(make_client(FakeKick(pages={"tr": pages}), fake_time), "tr", max_pages=5)
    # token + 2 pages = 3 requests; the fake requests take no time, so we wait 1 s twice.
    assert fake_time.sleeps == [1.0, 1.0]


def test_secret_is_sent_in_the_body_and_the_token_as_bearer():
    fake = FakeKick()
    make_client(fake).get(kick.LIVESTREAMS_URL, {"language_code": "tr"})
    token_request, api_request = fake.requests
    assert token_request.method == "POST"
    assert "kick-secret-value" not in str(token_request.url)
    assert b"client_secret=kick-secret-value" in token_request.content
    assert b"grant_type=client_credentials" in token_request.content
    assert api_request.headers["Authorization"] == "Bearer token-1"


def test_expired_token_is_renewed_once():
    fake = FakeKick()
    fake.unauthorized_left = 1
    make_client(fake).get(kick.LIVESTREAMS_URL, {"language_code": "tr"})
    assert fake.tokens_issued == 2
    assert fake.requests[-1].headers["Authorization"] == "Bearer token-2"


def test_rejected_credentials_give_a_clear_error_without_the_secret():
    fake = FakeKick()
    fake.token_status = 401
    with pytest.raises(KickAuthError) as error:
        make_client(fake).get(kick.LIVESTREAMS_URL, {"language_code": "tr"})
    assert "KICK_CLIENT_SECRET" in str(error.value)
    assert "kick-secret-value" not in str(error.value)


def test_credentials_repr_hides_the_secret():
    assert "kick-secret-value" not in repr(CREDENTIALS)


# --- Whole run -----------------------------------------------------------------------------


def fake_run():
    return FakeKick(
        pages={
            "tr": [
                [stream("a", 300, 15, "Just Chatting"), stream("b", 200, 8, "GTA V"),
                 stream("c", 90, 28, "Slots & Casino")],
                [stream("d", 50, 8, "GTA V"), stream("e", 40, 64, "VALORANT"),
                 stream("f", 40, 5, "League of Legends"), stream("g", 1, 5, "League of Legends")],
            ]
        }
    )


def run_collect(conn, fake, monkeypatch, collected_at, config=CONFIG):
    monkeypatch.setattr(db, "utc_now", lambda: collected_at)
    fake_time = FakeTime()
    http_client = httpx.Client(transport=httpx.MockTransport(fake))
    return kick.collect(
        conn, config, CREDENTIALS, http_client=http_client,
        sleep=fake_time.sleep, clock=fake_time.clock,
    )


def test_collect_writes_categories_and_snapshots(conn, monkeypatch):
    result = run_collect(conn, fake_run(), monkeypatch, "2026-12-18T09:00:00+00:00")
    assert result.streams == 7
    assert result.categories == 5
    assert result.rows_written == 5
    assert result.truncated is False

    games = conn.execute(
        "SELECT kick_category_id, name, twitch_game_id, is_game FROM games "
        "ORDER BY kick_category_id"
    ).fetchall()
    assert games == [
        (5, "League of Legends", None, 1),
        (8, "GTA V", None, 1),
        (15, "Just Chatting", None, 0),
        (28, "Slots & Casino", None, 0),
        (64, "VALORANT", None, 1),
    ]

    snapshots = conn.execute(
        "SELECT kick_category_id, language, viewers, channels, channels_capped, rank "
        "FROM kick_snapshots ORDER BY rank"
    ).fetchall()
    assert snapshots == [
        (15, "tr", 300, 1, 0, 1),
        (8, "tr", 250, 2, 0, 2),
        (28, "tr", 90, 1, 0, 3),
        (5, "tr", 41, 2, 0, 4),  # 41 viewers beats VALORANT's 40
        (64, "tr", 40, 1, 0, 5),
    ]


def test_page_limit_marks_rows_as_capped(conn, monkeypatch):
    config = {**CONFIG, "kick": {**CONFIG["kick"], "max_pages": 1}}
    result = run_collect(conn, fake_run(), monkeypatch, "2026-12-18T09:00:00+00:00", config)
    assert result.truncated is True
    capped = conn.execute("SELECT DISTINCT channels_capped FROM kick_snapshots").fetchall()
    assert capped == [(1,)]


def test_ranking_reads_back_in_order(conn, monkeypatch):
    run_collect(conn, fake_run(), monkeypatch, "2026-12-18T09:00:00+00:00")
    ranking = db.kick_snapshot_ranking(conn, "2026-12-18T09:00:00+00:00", "tr")
    assert [(r.rank, r.name, r.is_game) for r in ranking][:3] == [
        (1, "Just Chatting", False),
        (2, "GTA V", True),
        (3, "Slots & Casino", False),
    ]


def test_kick_name_does_not_replace_a_linked_twitch_name(conn, monkeypatch):
    # A later step links Kick categories to Twitch games; then the Twitch name stays.
    conn.execute(
        "INSERT INTO games (name, twitch_game_id, kick_category_id, is_game, first_seen) "
        "VALUES ('Grand Theft Auto V', '32982', 8, 1, '2026-12-17T00:00:00+00:00')"
    )
    run_collect(conn, fake_run(), monkeypatch, "2026-12-18T09:00:00+00:00")
    row = conn.execute("SELECT name, first_seen FROM games WHERE kick_category_id = 8").fetchone()
    assert row == ("Grand Theft Auto V", "2026-12-17T00:00:00+00:00")


def test_second_run_keeps_first_seen(conn, monkeypatch):
    run_collect(conn, fake_run(), monkeypatch, "2026-12-18T09:00:00+00:00")
    run_collect(conn, fake_run(), monkeypatch, "2026-12-18T13:00:00+00:00")
    assert conn.execute("SELECT DISTINCT first_seen FROM games").fetchall() == [
        ("2026-12-18T09:00:00+00:00",)
    ]
    assert conn.execute("SELECT COUNT(*) FROM kick_snapshots").fetchone() == (10,)


def test_failure_part_way_writes_nothing(conn, monkeypatch):
    fake = fake_run()
    fake.failing_page = 1
    with pytest.raises(httpx.HTTPStatusError):
        run_collect(conn, fake, monkeypatch, "2026-12-18T09:00:00+00:00")
    assert conn.execute("SELECT COUNT(*) FROM games").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM kick_snapshots").fetchone() == (0,)
