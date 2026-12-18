import re

import httpx
import pytest

from radar import db
from radar.sources import igdb
from radar.sources.twitch import Credentials, GameInfo, TwitchClient

CREDENTIALS = Credentials(client_id="test-client-id", client_secret="test-secret-value")

CONFIG = {
    "http": {"timeout_seconds": 5, "max_retries": 3},
    "non_game_categories": {"names": ["Just Chatting", "News"]},
    "manual_matches": {"Grand Theft Auto V (GTA)": "Grand Theft Auto V"},
    "steam_appid_overrides": {"Counter-Strike": 730},
}

EARLY = "2026-12-17T09:00:00+00:00"
LATE = "2026-12-18T09:00:00+00:00"


class FakeApis:
    """Stands in for Twitch (token, /helix/games, /helix/search/categories) and IGDB
    (/v4/external_games)."""

    def __init__(self, twitch_games=(), steam_apps=None, search_only=()):
        # Categories /helix/games knows (by id or exact title, ignoring case).
        self.twitch_games = list(twitch_games)
        # Categories only search finds by title (their id still works on /helix/games).
        self.search_only = list(search_only)
        # IGDB game id -> Steam apps, each a uid or a (uid, name) pair.
        self.steam_apps = steam_apps or {}
        self.igdb_status = 200
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if request.url.host == "id.twitch.tv":
            return httpx.Response(200, json={"access_token": "token-1", "expires_in": 3600,
                                             "token_type": "bearer"})
        params = request.url.params
        if request.url.path == "/helix/games":
            names = [name.casefold() for name in params.get_list("name")]
            ids = params.get_list("id")
            data = [g for g in self.twitch_games if g["name"].casefold() in names]
            data += [g for g in self.twitch_games + self.search_only if g["id"] in ids]
            return httpx.Response(200, json={"data": data})
        if request.url.path == "/helix/search/categories":
            # Loose like the real search: every query word appears in the title.
            words = [igdb.normalize_name(word) for word in params["query"].split()]
            data = [
                {"id": g["id"], "name": g["name"], "box_art_url": ""}
                for g in self.twitch_games + self.search_only
                if all(word in igdb.normalize_name(g["name"]) for word in words)
            ]
            return httpx.Response(200, json={"data": data, "pagination": {}})
        if request.url.host == "api.igdb.com" and request.url.path == "/v4/external_games":
            if self.igdb_status != 200:
                return httpx.Response(self.igdb_status)
            body = request.content.decode()
            ids = re.search(r"where game = \(([\d,]+)\)", body).group(1).split(",")
            data = []
            for game in ids:
                for n, app in enumerate(self.steam_apps.get(int(game), [])):
                    uid, name = (app, "") if isinstance(app, str) else app
                    data.append({"id": n, "game": int(game), "uid": uid, "name": name})
            return httpx.Response(200, json=data)
        return httpx.Response(404)

    def requests_to(self, path):
        return [r for r in self.requests if r.url.path == path]


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(tmp_path / "test.db")
    db.init_db(connection)
    yield connection
    connection.close()


def add_game(conn, name, *, twitch=None, kick=None, igdb_id=None, steam=None, is_game=1,
             first_seen=LATE):
    conn.execute(
        "INSERT INTO games (name, twitch_game_id, kick_category_id, igdb_id, steam_appid, "
        "is_game, first_seen) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (name, twitch, kick, igdb_id, steam, is_game, first_seen),
    )


def record(id, name, twitch=None, kick=None, igdb_id=None, is_game=True):
    return db.GameRecord(id, name, twitch, kick, igdb_id, None, is_game, LATE)


def no_lookup(names):
    raise AssertionError(f"lookup should not be called, got {names}")


def make_client(fake):
    http_client = httpx.Client(transport=httpx.MockTransport(fake))
    return TwitchClient(http_client, CREDENTIALS, sleep=lambda seconds: None)


# --- Names ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("a", "b"),
    [("Metin 2", "Metin2"), ("Aion 2", "AION 2"), ("Pokémon", "Pokemon"),
     ("Rob Run", "ROB RUN"), ("Counter-Strike: GO", "counter strike go"),
     ("Istanbul Kiyamet Vakti", "İstanbul Kıyamet Vakti"), ("Raft\xa0", "Raft"),
     ("Thank Goodness You’re Here", "Thank Goodness You're Here!")],
)
def test_normalize_name_ignores_case_accents_spaces_and_punctuation(a, b):
    assert igdb.normalize_name(a) == igdb.normalize_name(b)


def test_normalize_name_keeps_real_differences():
    assert igdb.normalize_name("Grand Theft Auto V") != igdb.normalize_name("Grand Theft Auto VI")


# --- Planning Kick -> Twitch links ---------------------------------------------------------


def test_kick_row_is_merged_into_our_twitch_row_with_the_same_name():
    games = [record(1, "Metin2", twitch="31336"), record(2, "Metin 2", kick=30)]
    plan = igdb.plan_kick_links(games, {}, no_lookup)
    assert plan.links == [
        igdb.KickLink(2, "Metin 2", "Metin2", igdb.HOW_NAME, twitch_row_id=1)
    ]
    assert plan.unmatched == []


def test_manual_table_maps_a_kick_name_to_a_twitch_name():
    games = [record(1, "Grand Theft Auto V", twitch="32982"),
             record(2, "Grand Theft Auto V (GTA)", kick=8)]
    plan = igdb.plan_kick_links(
        games, {"grand theft auto v (gta)": "Grand Theft Auto V"}, no_lookup
    )
    assert [(link.kick_row_id, link.twitch_row_id, link.how) for link in plan.links] == [
        (2, 1, igdb.HOW_MANUAL)
    ]


def test_unknown_kick_games_are_looked_up_on_twitch_by_clean_title():
    games = [record(1, "Rob Run\xa0", kick=19698), record(2, "Made Up Game", kick=5)]
    asked = []

    def lookup(names):
        asked.extend(names)
        return [GameInfo("1753787976", "ROB RUN", 416015)]

    plan = igdb.plan_kick_links(games, {}, lookup)
    assert asked == ["Made Up Game", "Rob Run"]  # trailing no-break space removed
    assert plan.links == [
        igdb.KickLink(1, "Rob Run\xa0", "ROB RUN", igdb.HOW_LOOKUP,
                      twitch_game=GameInfo("1753787976", "ROB RUN", 416015))
    ]
    assert plan.unmatched == ["Made Up Game"]


def test_non_game_kick_rows_are_matched_only_against_our_rows():
    games = [record(1, "Just Chatting", twitch="509658", is_game=False),
             record(2, "Just Chatting", kick=15, is_game=False),
             record(3, "News", kick=50, is_game=False)]
    plan = igdb.plan_kick_links(games, {}, no_lookup)
    assert [(link.kick_row_id, link.twitch_row_id) for link in plan.links] == [(2, 1)]
    assert plan.unmatched == []  # "News" is not a game: not looked up, not reported


def test_lookup_answer_with_a_different_name_is_rejected():
    # Asking Twitch for "Rise Online" can return "Rise Online World": not provably the same.
    games = [record(1, "Rise Online", kick=7)]
    plan = igdb.plan_kick_links(
        games, {}, lambda names: [GameInfo("516588", "Rise Online World", 133581)]
    )
    assert plan.links == []
    assert plan.unmatched == ["Rise Online"]


def test_a_twitch_game_gets_only_one_kick_category():
    games = [record(1, "Metin2", twitch="31336"),
             record(2, "Metin 2", kick=30), record(3, "METIN2", kick=31)]
    plan = igdb.plan_kick_links(games, {}, no_lookup)
    assert [link.kick_row_id for link in plan.links] == [2]
    assert plan.conflicts == ["METIN2 -> Metin2"]


def test_already_linked_rows_are_left_alone():
    games = [record(1, "Metin2", twitch="31336", kick=30)]
    plan = igdb.plan_kick_links(games, {}, no_lookup)
    assert plan == igdb.KickLinkPlan()


# --- Finding titles on Twitch --------------------------------------------------------------


def test_find_twitch_games_uses_exact_titles_then_search():
    fake = FakeApis(
        twitch_games=[{"id": "1", "name": "ROB RUN", "igdb_id": "416015"}],
        search_only=[
            {"id": "2", "name": "RESIDENT EVIL 7 biohazard", "igdb_id": "19686"},
            {"id": "3", "name": "Resident Evil 7 biohazard VR", "igdb_id": ""},
            {"id": "4", "name": "Raftcraft", "igdb_id": ""},
        ],
    )
    found = igdb.find_twitch_games(
        make_client(fake), ["Raft", "Resident Evil 7: Biohazard", "Rob Run"]
    )

    assert sorted(found, key=lambda g: g.twitch_game_id) == [
        GameInfo("1", "ROB RUN", 416015),
        GameInfo("2", "RESIDENT EVIL 7 biohazard", 19686),
    ]
    searched = [r.url.params["query"] for r in fake.requests_to("/helix/search/categories")]
    assert searched == ["Raft", "Resident Evil 7: Biohazard"]  # "Rob Run" was found exactly
    # One exact-title request, then one id request for the IGDB id of the search result.
    games_requests = fake.requests_to("/helix/games")
    assert [r.url.params.get_list("id") for r in games_requests] == [[], ["2"]]


def test_find_twitch_games_skips_titles_shared_by_several_categories():
    fake = FakeApis(search_only=[
        {"id": "1468", "name": "Resident Evil 4", "igdb_id": "974"},
        {"id": "9001", "name": "Resident Evil 4", "igdb_id": "132181"},
    ])
    assert igdb.find_twitch_games(make_client(fake), ["Resident Evil 4"]) == []


# --- IGDB -> Steam -------------------------------------------------------------------------


def test_choose_steam_app_skips_demos_betas_and_tests():
    assert igdb.choose_steam_app([(1015520, "Age of Empires IV Technical Stress Test"),
                                  (1466860, "Age of Empires IV")]) == 1466860
    assert igdb.choose_steam_app([(271590, "Grand Theft Auto V"),
                                  (3240220, "Grand Theft Auto V Enhanced")]) == 271590
    # Nothing else left: the lowest app id still wins.
    assert igdb.choose_steam_app([(9, "Some Demo"), (8, "Some Playtest")]) == 8


def test_steam_lookup_asks_100_games_at_a_time():
    fake = FakeApis(steam_apps={
        1020: ["3240220", "271590"],
        3119: ["550900"],
        7: ["not-a-number"],
        8: [("1015520", "Technical Stress Test"), ("1466860", "Age of Empires IV")],
    })
    ids = [1020, 3119, 7, 8] + list(range(10_000, 10_146))
    result = igdb.fetch_steam_appids(make_client(fake), ids)

    assert result.steam_by_igdb == {1020: 271590, 3119: 550900, 8: 1466860}
    assert result.several_apps == {1020: [271590, 3240220], 8: [1015520, 1466860]}
    queries = [r.content.decode() for r in fake.requests_to("/v4/external_games")]
    asked_ids = [re.search(r"where game = \(([\d,]+)\)", q).group(1).split(",") for q in queries]
    assert [len(ids) for ids in asked_ids] == [100, 50]
    assert "external_game_source = 1" in queries[0]
    first = fake.requests_to("/v4/external_games")[0]
    assert first.method == "POST"
    assert first.headers["Client-Id"] == "test-client-id"
    assert first.headers["Authorization"] == "Bearer token-1"


# --- Whole run -----------------------------------------------------------------------------


def seed(conn):
    with conn:
        add_game(conn, "Grand Theft Auto V", twitch="32982", igdb_id=1020)
        add_game(conn, "Metin2", twitch="31336", igdb_id=3119)
        add_game(conn, "Counter-Strike", twitch="32399")  # Twitch gives no IGDB id
        add_game(conn, "Fortnite", twitch="33214", igdb_id=1905)  # not on Steam
        add_game(conn, "Just Chatting", twitch="509658", is_game=0)
        add_game(conn, "Grand Theft Auto V (GTA)", kick=8, first_seen=EARLY)
        add_game(conn, "Metin 2", kick=30)
        add_game(conn, "Rob Run", kick=19698)
        add_game(conn, "Resident Evil 7: Biohazard", kick=600)
        add_game(conn, "Just Chatting", kick=15, is_game=0)
        add_game(conn, "News", kick=50)  # is_game still 1: added to the non-game list later
        add_game(conn, "Made Up Game", kick=999)
        conn.execute(
            "INSERT INTO kick_snapshots VALUES (?, 8, 'tr', 22000, 116, 0, 1)", (LATE,)
        )


def fake_world():
    return FakeApis(
        twitch_games=[{"id": "1753787976", "name": "ROB RUN", "igdb_id": "416015"}],
        search_only=[{"id": "2", "name": "RESIDENT EVIL 7 biohazard", "igdb_id": "19686"}],
        steam_apps={1020: ["271590", "3240220"], 3119: ["550900"], 416015: ["3300000"],
                    19686: ["418370"]},
    )


def run_collect(conn, fake):
    http_client = httpx.Client(transport=httpx.MockTransport(fake))
    return igdb.collect(conn, CONFIG, CREDENTIALS, http_client=http_client,
                        sleep=lambda seconds: None)


def test_collect_links_games_and_fills_steam_app_ids(conn):
    seed(conn)
    fake = fake_world()
    result = run_collect(conn, fake)

    assert result.is_game_changed == 1  # News
    assert result.kick_categories_checked == 7
    assert result.linked == {igdb.HOW_NAME: 2, igdb.HOW_MANUAL: 1, igdb.HOW_LOOKUP: 2}
    assert result.unmatched == ["Made Up Game"]
    assert result.steam_from_igdb == 4
    assert result.steam_from_overrides == 1
    assert result.several_steam_apps == 1
    searched = [r.url.params["query"] for r in fake.requests_to("/helix/search/categories")]
    assert searched == ["Made Up Game", "Resident Evil 7: Biohazard"]  # not "News"

    rows = conn.execute(
        "SELECT name, twitch_game_id, kick_category_id, igdb_id, steam_appid, is_game, "
        "first_seen FROM games ORDER BY name"
    ).fetchall()
    assert rows == [
        ("Counter-Strike", "32399", None, None, 730, 1, LATE),  # from config.toml
        ("Fortnite", "33214", None, 1905, None, 1, LATE),  # IGDB lists no Steam release
        ("Grand Theft Auto V", "32982", 8, 1020, 271590, 1, EARLY),  # merged, earlier first_seen
        ("Just Chatting", "509658", 15, None, None, 0, LATE),  # non-games are linked too
        ("Made Up Game", None, 999, None, None, 1, LATE),  # stays Kick-only
        ("Metin2", "31336", 30, 3119, 550900, 1, LATE),  # "Metin 2" merged in
        ("News", None, 50, None, None, 0, LATE),  # now marked as non-game
        ("RESIDENT EVIL 7 biohazard", "2", 600, 19686, 418370, 1, LATE),  # found by search
        ("ROB RUN", "1753787976", 19698, 416015, 3300000, 1, LATE),  # found by exact title
    ]

    # Kick measurements now show the Twitch name.
    (ranking,) = db.kick_snapshot_ranking(conn, LATE, "tr")
    assert ranking.name == "Grand Theft Auto V"


def test_second_run_changes_nothing(conn):
    seed(conn)
    run_collect(conn, fake_world())
    before = conn.execute("SELECT * FROM games ORDER BY id").fetchall()

    fake = fake_world()
    result = run_collect(conn, fake)

    assert conn.execute("SELECT * FROM games ORDER BY id").fetchall() == before
    assert result.is_game_changed == 0
    assert sum(result.linked.values()) == 0
    assert result.steam_from_igdb == 0
    assert result.steam_from_overrides == 0
    assert result.unmatched == ["Made Up Game"]
    # Only Fortnite still needs a Steam lookup.
    (query,) = [r.content.decode() for r in fake.requests_to("/v4/external_games")]
    assert "where game = (1905)" in query


def test_link_summary_counts(conn):
    seed(conn)
    run_collect(conn, fake_world())
    # Games: Counter-Strike, Fortnite, GTA V, Made Up Game, Metin2, RE7, ROB RUN.
    assert db.link_summary(conn) == db.LinkSummary(
        games=7, with_steam=5, igdb_without_steam=1, without_igdb=1, kick_only=1
    )


def test_igdb_failure_writes_nothing(conn):
    seed(conn)
    before = conn.execute("SELECT * FROM games ORDER BY id").fetchall()
    fake = fake_world()
    fake.igdb_status = 500
    with pytest.raises(httpx.HTTPStatusError):
        run_collect(conn, fake)
    assert conn.execute("SELECT * FROM games ORDER BY id").fetchall() == before
