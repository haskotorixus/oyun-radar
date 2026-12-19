import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from radar import cli, complaints, db, llm
from radar.config import DEFAULT_CONFIG_PATH, MissingSecretError, load_config

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)  # last 7 days: from 2026-12-12T12:00
KEY = "test-key-123"
MODEL = "test-model"


def at(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).isoformat()


@pytest.fixture
def config():
    config = load_config(DEFAULT_CONFIG_PATH)
    config["complaints"].update(
        min_negative_reviews=3, max_reviews_per_game=4, max_local_reviews_per_game=2,
        input_usd_per_million=1.0, output_usd_per_million=5.0, monthly_budget_usd=1.0,
    )
    return config


def review(rid, appid, hours_ago, language="english", voted_up=0, text=None):
    return db.ReviewRow(rid, appid, at(hours_ago), language, bool(voted_up), 10.0,
                        text or f"Review {rid}: the servers keep dropping me from matches.")


@pytest.fixture
def conn(tmp_path):
    conn = db.connect(tmp_path / "radar.db")
    db.init_db(conn)
    with conn:
        conn.executemany(
            "INSERT INTO games (id, name, steam_appid, is_game, first_seen) VALUES (?, ?, ?, 1, ?)",
            [(1, "Shooty", 730, at(500)), (2, "Questy", 999, at(500)), (3, "Tiny", 5, at(500))],
        )
        db.insert_reviews(conn, [
            # Shooty: 3 Turkish and 3 other negatives in the period, plus noise.
            review("s1", 730, 1, "turkish"), review("s2", 730, 2), review("s3", 730, 3, "turkish"),
            review("s4", 730, 4), review("s5", 730, 5, "turkish"), review("s6", 730, 6),
            review("s7", 730, 7, voted_up=1),  # positive
            review("s8", 730, 8, text="bad"),  # too short
            review("s9", 730, 24 * 8),  # before the period
            # Questy: 3 negatives. Tiny: 2, too few.
            review("q1", 999, 1), review("q2", 999, 2, "turkish"), review("q3", 999, 3),
            review("t1", 5, 1), review("t2", 5, 2),
        ])
    yield conn
    conn.close()


def test_local_reviews_come_first_and_the_rest_fill_the_room():
    rows = [db.NegativeReview(f"r{i}", 1, at(i), lang, None, "x")
            for i, lang in enumerate(["turkish", "english", "turkish", "turkish", "german"])]
    picked = complaints.pick_reviews(rows, "turkish", max_total=4, max_local=2)
    assert [r.recommendationid for r in picked] == ["r0", "r1", "r2", "r4"]  # newest first
    only_local = [r for r in rows if r.language == "turkish"]
    assert len(complaints.pick_reviews(only_local, "turkish", 4, 2)) == 3  # local fills it


def test_plan_picks_games_with_enough_negative_reviews(conn, config):
    s = complaints.settings(config)
    plan = complaints.make_plan(conn, config, s, NOW)
    assert [(g.name, len(g.reviews), g.local, g.available) for g in plan.games] == [
        ("Shooty", 4, 2, 6), ("Questy", 3, 1, 3)]
    assert [r.recommendationid for r in plan.games[0].reviews] == ["s1", "s2", "s3", "s4"]
    assert plan.skipped_games == 1
    assert [g.name for g in complaints.make_plan(conn, config, s, NOW, limit=1).games] == [
        "Shooty"]


def test_request_has_the_reviews_numbered_and_asks_for_json(conn, config):
    s = complaints.settings(config)
    game = complaints.make_plan(conn, config, s, NOW).games[1]
    prompt = complaints.user_prompt(game, max_review_chars=30)
    assert prompt.splitlines()[0] == "Game: Questy"
    assert prompt.splitlines()[3] == "[1] (english, 10 h) Review q1: the servers keep d…"
    params = complaints.request_params(MODEL, s, prompt)
    assert params["model"] == MODEL and params["max_tokens"] == 8000
    assert params["output_config"]["effort"] == "low"
    assert params["output_config"]["format"]["schema"] == complaints.ANSWER_SCHEMA
    no_effort = complaints.request_params(MODEL, complaints.Settings(**{**s.__dict__, "effort": ""}),
                                          prompt)
    assert "effort" not in no_effort["output_config"]


def test_estimate_uses_earlier_answers_when_there_are_some(config):
    s = complaints.settings(config)
    guess = complaints.estimate(25_000, 2, s, None)
    assert (guess.input_tokens, guess.output_tokens, guess.learned_from) == (10_000, 4_000, 0)
    assert guess.usd == pytest.approx((10_000 * 1 + 4_000 * 5) / 1e6 / 2)
    learned = complaints.estimate(25_000, 2, s, db.TokenHistory(4, 40_000, 10_000, 2_000))
    assert (learned.input_tokens, learned.output_tokens, learned.learned_from) == (6_250, 1_000, 4)


def test_answer_parsing_keeps_only_valid_review_numbers():
    text = json.dumps({"themes": [
        {"category": "servers", "label": "Disconnects", "summary": "Dropped.",
         "reviews": [2, 2, 9, 1], "example": 9},
        {"category": "astrology", "label": "Odd", "summary": "", "reviews": [3], "example": 3},
        {"category": "bugs", "label": "Nothing valid", "summary": "", "reviews": [0, 7],
         "example": 7},
    ]})
    themes = complaints.parse_answer(text, count=3)
    assert themes == [
        complaints.Theme("servers", "Disconnects", "Dropped.", [2, 1], 2),
        complaints.Theme("other", "Odd", "", [3], 3),
    ]
    with pytest.raises(ValueError):
        complaints.parse_answer("not json", 3)
    with pytest.raises(ValueError):
        complaints.parse_answer('{"something": 1}', 3)


# --- The batch API, faked ------------------------------------------------------------------


def answer(themes, stop="end_turn"):
    return {"type": "message", "stop_reason": stop,
            "content": [{"type": "thinking", "thinking": ""},
                        {"type": "text", "text": json.dumps({"themes": themes})}],
            "usage": {"input_tokens": 1000, "output_tokens": 200}}


SHOOTY_THEMES = [
    {"category": "servers", "label": "Disconnects", "summary": "Players get dropped.",
     "reviews": [1, 2, 3], "example": 1},
    {"category": "cheating", "label": "Cheaters", "summary": "Too many cheaters.",
     "reviews": [3, 4], "example": 4},
]


class FakeApi:
    def __init__(self, results=None, in_progress_checks=1):
        self.requests: list[httpx.Request] = []
        self.sent: list[dict] = []
        self.checks_left = in_progress_checks
        self.batches = 0
        self.results = results or [
            {"custom_id": "app-730", "result": {"type": "succeeded",
                                                "message": answer(SHOOTY_THEMES)}},
            {"custom_id": "app-999", "result": {"type": "errored", "error": {
                "type": "error", "error": {"type": "invalid_request_error",
                                           "message": "bad request"}}}},
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "POST" and path == "/v1/messages/batches":
            self.sent = json.loads(request.content)["requests"]
            self.batches += 1
            return httpx.Response(200, json=self.batch("in_progress"))
        batch_path = f"/v1/messages/batches/msgbatch_{self.batches}"
        if path == batch_path:
            if self.checks_left:
                self.checks_left -= 1
                return httpx.Response(200, json=self.batch("in_progress"))
            return httpx.Response(200, json=self.batch("ended"))
        if path == f"{batch_path}/results":
            return httpx.Response(200, text="\n".join(json.dumps(r) for r in self.results))
        return httpx.Response(404, json={"error": {"message": "not here"}})

    def batch(self, status):
        return {"id": f"msgbatch_{self.batches}", "processing_status": status,
                "request_counts": {"processing": 2 if status == "in_progress" else 0,
                                   "succeeded": 0, "errored": 0, "canceled": 0, "expired": 0}}


def env(name):
    return {llm.KEY_VAR: KEY, llm.MODEL_VAR: MODEL}[name]


def run(conn, config, fake, **kwargs):
    http = httpx.Client(transport=httpx.MockTransport(fake))
    ticks = iter(range(0, 10_000, 30))
    return complaints.run_complaints(conn, config, now=NOW, http=http, env=env,
                                     sleep=lambda _: None, clock=lambda: next(ticks), **kwargs)


def test_dry_run_sends_nothing(conn, config, capsys):
    fake = FakeApi()
    assert run(conn, config, fake, dry_run=True) == 0
    assert fake.requests == []
    out = capsys.readouterr().out
    assert "2 games with at least 3 negative reviews (1 games with fewer are skipped)" in out
    assert "7 reviews to send (3 Turkish)" in out


def test_a_run_sends_one_batch_and_stores_the_answers(conn, config, capsys):
    fake = FakeApi()
    assert run(conn, config, fake) == 0
    post = fake.requests[0]
    assert post.headers["x-api-key"] == KEY
    assert post.headers["anthropic-version"] == llm.API_VERSION
    assert [r["custom_id"] for r in fake.sent] == ["app-730", "app-999"]
    assert fake.sent[0]["params"]["model"] == MODEL

    batch = db.newest_batch(conn)
    assert (batch.status, batch.requests, batch.input_tokens, batch.output_tokens) == (
        "ended", 2, 1000, 200)
    assert batch.cost_usd == pytest.approx((1000 * 1 + 200 * 5) / 1e6 / 2)
    statuses = dict(conn.execute("SELECT steam_appid, status FROM complaint_requests"))
    assert statuses == {730: "ok", 999: "errored"}
    themes = db.theme_counts(conn, batch.batch_id, "turkish")
    # Shooty's reviews 1-4 are s1 (tr), s2, s3 (tr), s4.
    assert [(t.label, t.reviews, t.local_reviews, t.example) for t in themes] == [
        ("Disconnects", 3, 2, "s1"), ("Cheaters", 2, 1, "s4")]

    out = capsys.readouterr().out
    assert KEY not in out and MODEL not in out
    assert "Batch ended: 1 errored, 1 ok" in out
    assert "1 games answered, 4 reviews (2 Turkish)" in out
    assert "No answer for 1 games: 1 errored" in out


def test_answers_that_are_not_usable_are_recorded(conn, config):
    fake = FakeApi(results=[
        {"custom_id": "app-730", "result": {"type": "succeeded",
                                            "message": answer([], stop="refusal")}},
        {"custom_id": "app-12345", "result": {"type": "expired"}},  # not sent: ignored
    ])
    assert run(conn, config, fake) == 0
    statuses = dict(conn.execute("SELECT steam_appid, status FROM complaint_requests"))
    assert statuses == {730: "refused", 999: "missing"}
    assert db.newest_batch(conn).input_tokens == 1000  # a refusal is still billed


def test_a_batch_not_ready_yet_is_checked_by_the_next_run(conn, config, capsys):
    fake = FakeApi(in_progress_checks=1_000)
    assert run(conn, config, fake, wait_minutes=1) == 0
    assert "Not ready yet" in capsys.readouterr().out
    assert db.newest_batch(conn).status == "in_progress"
    fake.checks_left = 0
    assert run(conn, config, fake) == 0
    assert [r.method for r in fake.requests].count("POST") == 1  # checked, not sent again
    assert db.newest_batch(conn).status == "ended"


def test_no_new_batch_before_it_is_due(conn, config, capsys):
    fake = FakeApi(in_progress_checks=0)
    assert run(conn, config, fake) == 0
    calls = len(fake.requests)
    assert run(conn, config, fake) == 0
    assert len(fake.requests) == calls  # no API call at all
    assert "`--force` sends one anyway" in capsys.readouterr().out
    assert run(conn, config, fake, force=True) == 0
    assert fake.requests[calls].method == "POST"
    assert conn.execute("SELECT COUNT(*) FROM llm_batches").fetchone()[0] == 2


def test_nothing_is_sent_over_the_budget(conn, config, capsys):
    config["complaints"]["monthly_budget_usd"] = 0.001
    fake = FakeApi()
    assert run(conn, config, fake) == 1
    assert fake.requests == []
    assert "Not sent: $0.00 spent" in capsys.readouterr().out


def test_prices_budget_and_keys_are_needed(conn, config, capsys):
    config["complaints"]["input_usd_per_million"] = 0
    fake = FakeApi()
    assert run(conn, config, fake) == 1
    assert "set the model's prices" in capsys.readouterr().out

    def no_model(name):
        if name == llm.MODEL_VAR:
            raise MissingSecretError(f"{name} is not set.")
        return KEY

    http = httpx.Client(transport=httpx.MockTransport(fake))
    assert complaints.run_complaints(conn, config, now=NOW, http=http, env=no_model) == 1
    assert fake.requests == []


def test_a_rejected_key_is_reported_without_the_key(conn, config, capsys):
    def reject(request):
        return httpx.Response(401, json={"error": {"message": "invalid x-api-key"}})

    http = httpx.Client(transport=httpx.MockTransport(reject))
    assert complaints.run_complaints(conn, config, now=NOW, http=http, env=env,
                                     sleep=lambda _: None) == 1
    out = capsys.readouterr().out
    assert f"the API key in {llm.KEY_VAR} was rejected (HTTP 401)" in out
    assert KEY not in out


def test_show_lists_categories_and_games(conn, config, capsys):
    assert complaints.show_complaints(conn, config) == 0
    assert "No complaint analysis yet" in capsys.readouterr().out
    run(conn, config, FakeApi(in_progress_checks=0))
    capsys.readouterr()
    assert complaints.show_complaints(conn, config) == 1
    lines = capsys.readouterr().out.splitlines()
    assert next(x for x in lines if x.startswith("servers")).split() == [
        "servers", "1", "3", "75%", "2", "100%"]
    assert "Shooty: 4 reviews (2 Turkish)" in lines
    assert '      "Review s1: the servers keep dropping me from matches." (turkish, 10 h)' in lines
    assert complaints.show_complaints(conn, config, game="ques") == 0  # Questy got no answer


# --- radar complaints ----------------------------------------------------------------------


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("RADAR_HOME", str(tmp_path))
    return tmp_path


def test_command_without_a_database(home, capsys):
    assert cli.main(["complaints"]) == 1
    assert "Run `radar setup` first" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [["complaints", "--dry-run"], ["complaints", "show", "--limit",
                                  "3"], ["complaints", "run", "--game", "x"]])
def test_command_rejects_options_of_the_other_action(home, argv):
    with pytest.raises(SystemExit) as stop:
        cli.main(argv)
    assert stop.value.code == 2
