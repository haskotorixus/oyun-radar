from datetime import UTC, datetime, timedelta

import httpx
import pytest

from radar import collect, db

CONFIG = {
    "schedule": {"live_interval_hours": 4, "reviews_interval_hours": 24,
                 "steamspy_interval_days": 7, "grace_minutes": 15},
}
START = datetime(2026, 12, 19, 8, 0, 0, tzinfo=UTC)


class Clock:
    def __init__(self, now=START):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, **delta):
        self.now += timedelta(**delta)


class FakeSource:
    """A source whose collect() returns a row count, or raises the given error."""

    def __init__(self, name, interval, rows=1, error=None):
        self.calls = 0
        self.error = error
        self.source = collect.Source(
            name=name,
            interval=interval,
            collect=self._collect,
            rows=lambda result: result,
            show=lambda conn, config, result: None,
        )
        self._rows = rows

    def _collect(self, conn, config, options):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self._rows


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(tmp_path / "test.db")
    db.init_db(connection)
    yield connection
    connection.close()


def make_sources(**errors):
    return {
        "twitch": FakeSource("twitch", collect.live_interval, rows=200, error=errors.get("twitch")),
        "kick": FakeSource("kick", collect.live_interval, rows=300, error=errors.get("kick")),
        "reviews": FakeSource("reviews", collect.reviews_interval, rows=50),
    }


def run(conn, fakes, clock, **kwargs):
    return collect.run_sources(conn, CONFIG, [f.source for f in fakes.values()], clock=clock,
                               timer=lambda: 0.0, **kwargs)


def runs_table(conn):
    return conn.execute(
        "SELECT source, status, rows_written, error, started_at, finished_at FROM runs "
        "ORDER BY run_id"
    ).fetchall()


def test_first_call_runs_every_source_and_records_it(conn):
    fakes = make_sources()
    outcomes = run(conn, fakes, Clock())

    assert [(o.source, o.status, o.rows_written) for o in outcomes] == [
        ("twitch", "ok", 200), ("kick", "ok", 300), ("reviews", "ok", 50)]
    assert [row[:4] for row in runs_table(conn)] == [
        ("twitch", "ok", 200, None), ("kick", "ok", 300, None), ("reviews", "ok", 50, None)]
    assert runs_table(conn)[0][4:] == ("2026-12-19T08:00:00+00:00", "2026-12-19T08:00:00+00:00")


def test_sources_that_are_not_due_are_skipped_and_recorded(conn):
    fakes = make_sources()
    clock = Clock()
    run(conn, fakes, clock)
    clock.advance(hours=4)
    outcomes = run(conn, fakes, clock)

    assert [(o.source, o.status) for o in outcomes] == [
        ("twitch", "ok"), ("kick", "ok"), ("reviews", "skipped")]
    assert outcomes[2].next_due == START + timedelta(hours=24)
    assert fakes["reviews"].calls == 1
    assert runs_table(conn)[-1][:2] == ("reviews", "skipped")


def test_a_scheduler_firing_a_little_early_does_not_skip_a_turn(conn):
    fakes = make_sources()
    clock = Clock()
    run(conn, fakes, clock)

    clock.advance(hours=3, minutes=50)  # 10 minutes early, within the 15-minute grace
    assert [o.status for o in run(conn, fakes, clock)][:2] == ["ok", "ok"]

    clock.advance(hours=3, minutes=30)  # 30 minutes early: not due
    assert [o.status for o in run(conn, fakes, clock)][:2] == ["skipped", "skipped"]


def test_a_failing_source_is_recorded_and_the_others_still_run(conn):
    fakes = make_sources(kick=httpx.ConnectError("connection refused"))
    outcomes = run(conn, fakes, Clock())

    assert [o.status for o in outcomes] == ["ok", "error", "ok"]
    assert outcomes[1].error == "ConnectError: connection refused"
    assert fakes["reviews"].calls == 1
    assert runs_table(conn)[1][:4] == ("kick", "error", 0, "ConnectError: connection refused")


def test_a_failed_source_is_due_again_at_the_next_call(conn):
    fakes = make_sources(kick=RuntimeError("boom"))
    clock = Clock()
    run(conn, fakes, clock)
    fakes["kick"].error = None
    clock.advance(minutes=30)
    outcomes = run(conn, fakes, clock)

    assert [(o.source, o.status) for o in outcomes] == [
        ("twitch", "skipped"), ("kick", "ok"), ("reviews", "skipped")]


def test_force_runs_everything(conn):
    fakes = make_sources()
    clock = Clock()
    run(conn, fakes, clock)
    clock.advance(minutes=5)
    outcomes = run(conn, fakes, clock, force=True)
    assert [o.status for o in outcomes] == ["ok", "ok", "ok"]


def test_test_runs_are_not_recorded(conn):
    fakes = make_sources()
    outcomes = run(conn, fakes, Clock(), record=False)
    assert [o.status for o in outcomes] == ["ok", "ok", "ok"]
    assert runs_table(conn) == []


def test_a_run_that_never_finishes_stays_visible_as_an_error(conn):
    db.start_run(conn, "reviews", "2026-12-19T08:00:00+00:00")  # the program is killed here
    (row,) = runs_table(conn)
    assert row[:4] == ("reviews", "error", 0, db.UNFINISHED)
    assert row[5] is None  # no finished_at
    # And the source is still due, because it never succeeded.
    fakes = {"reviews": FakeSource("reviews", collect.reviews_interval)}
    assert [o.status for o in run(conn, fakes, Clock())] == ["ok"]


def test_describe_error_drops_query_strings_and_keeps_one_line():
    request = httpx.Request("GET", "https://api.twitch.tv/helix/streams?game_id=1&after=abc")
    response = httpx.Response(503, request=request)
    error = httpx.HTTPStatusError("Server error '503' for url "
                                  "'https://api.twitch.tv/helix/streams?game_id=1&after=abc'\n"
                                  "For more information check: https://x.y/503",
                                  request=request, response=response)
    text = collect.describe_error(error)
    assert text == ("HTTPStatusError: Server error '503' for url "
                    "'https://api.twitch.tv/helix/streams' For more information check: "
                    "https://x.y/503")
    assert len(collect.describe_error(RuntimeError("x" * 1000))) == 500


def test_sources_run_in_the_planned_order():
    assert [s.name for s in collect.SOURCES] == [
        "twitch", "kick", "igdb", "steam", "reviews", "steamspy", "report"]


def test_the_report_is_due_from_monday_midnight_without_grace(conn):
    source = collect.SOURCE_BY_NAME["report"]
    assert collect.grace_of(source, CONFIG) == timedelta(0)
    assert collect.grace_of(collect.SOURCE_BY_NAME["twitch"], CONFIG) == timedelta(minutes=15)
    assert collect.next_due_time(conn, source, CONFIG) is None  # never ran: due now
    db.finish_run(conn, db.start_run(conn, "report", START.isoformat()), START.isoformat(),
                  "ok", 1)
    # START is Saturday 19 December: due again at Monday 21 December 00:00, local time.
    monday = datetime(2026, 12, 21).astimezone(UTC)
    assert collect.next_due_time(conn, source, CONFIG) == monday

    calls = []
    weekly = collect.Source("report", collect.weekly, lambda c, cfg, o: calls.append(1) or 1,
                            lambda result: result, lambda c, cfg, r: None,
                            due_after=source.due_after, grace=False)
    clock = Clock(monday - timedelta(minutes=10))  # inside twitch's grace, not the report's
    assert [o.status for o in collect.run_sources(conn, CONFIG, [weekly], clock=clock,
                                                  timer=lambda: 0.0)] == ["skipped"]
    clock.advance(minutes=10)
    assert [o.status for o in collect.run_sources(conn, CONFIG, [weekly], clock=clock,
                                                  timer=lambda: 0.0)] == ["ok"]
    assert calls == [1]


@pytest.mark.parametrize(
    "argv",
    [["--max-apps", "5"], ["--source", "twitch", "--max-apps", "5"],
     ["--max-pages", "2"], ["--source", "reviews", "--max-pages", "2"],
     ["--force", "--source", "kick"]],
)
def test_test_options_need_their_source(argv):
    with pytest.raises(SystemExit) as exit_info:
        collect.parse_args(argv)
    assert exit_info.value.code == 2


def test_igdb_changes_counts_every_kind_of_change():
    from collections import Counter

    from radar.sources import igdb

    result = igdb.CollectResult(
        is_game_changed=2, kick_categories_checked=10, linked=Counter(name=3, manual=1),
        unmatched=[], conflicts=[], igdb_ids_checked=5, steam_from_igdb=4,
        steam_from_overrides=1, several_steam_apps=0, igdb_from_steam=2, details_checked=6,
        details_with_genres=5, requests_sent=3,
    )
    assert collect.igdb_changes(result) == 19
