import json
import os
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from radar import cli, db, schedule, status
from radar.config import load_config

NOW = datetime(2026, 12, 19, 17, 0, tzinfo=UTC)


def iso(moment):
    return moment.replace(microsecond=0).isoformat()


def ago(**delta):
    return iso(NOW - timedelta(**delta))


def run_row(status_, started, finished="same", error=None):
    return db.RunRow(1, started, started if finished == "same" else finished, "kick", status_,
                     0, error)


@pytest.mark.parametrize(("last_ok", "last_error", "expected"), [
    (None, None, "never run"),
    (run_row("ok", ago(hours=1)), None, "ok"),
    (run_row("ok", ago(hours=1)), run_row("error", ago(hours=5)), "ok"),  # fixed since then
    (run_row("ok", ago(hours=5)), run_row("error", ago(hours=1)), "failing"),
    (None, run_row("error", ago(minutes=10), finished=None), "running"),
    (None, run_row("error", ago(hours=3), finished=None), "stopped"),
])
def test_source_state(last_ok, last_error, expected):
    assert status.source_state(last_ok, last_error, NOW) == expected


def make_database(path):
    conn = db.connect(path)
    db.init_db(conn)
    with conn:
        conn.executemany(
            "INSERT INTO runs (started_at, finished_at, source, status, rows_written, error) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (ago(hours=2), ago(hours=2), "twitch", "ok", 260, None),
                (ago(hours=1), ago(hours=1), "twitch", "skipped", 0, None),
                (ago(hours=6), ago(hours=6), "kick", "ok", 217, None),
                (ago(hours=1), ago(hours=1), "kick", "error", 0,
                 "KickAuthError: Kick rejected the app credentials (HTTP 401)."),
            ],
        )
    conn.close()


REGISTERED = schedule.TaskInfo(True, "Ready", "2026-12-19 20:00", 0, "2026-12-19 21:00")


def test_status_shows_sources_problems_and_the_task(tmp_path, capsys):
    db_path = tmp_path / "data" / "radar.db"
    make_database(db_path)
    code = status.show_status(load_config(), (tmp_path, "test"), db_path, REGISTERED, NOW)
    out = capsys.readouterr().out
    assert code == 1  # kick is failing
    assert "runs 4" in out
    lines = {line.split()[0]: line for line in out.splitlines() if line.split()}
    assert "ok" in lines["twitch"] and "260" in lines["twitch"]
    assert "failing" in lines["kick"]
    assert "never run" in lines["reviews"] and "now" in lines["reviews"]
    assert "kick: failed" in out and "HTTP 401" in out
    assert 'Scheduled task "Oyun Radar": Ready' in out
    assert "result 0 (ok); next run 2026-12-19 21:00" in out
    assert "Last report  none yet" in out
    assert "never run" in lines["report"]


def test_status_shows_the_newest_report(tmp_path, capsys):
    db_path = tmp_path / "data" / "radar.db"
    make_database(db_path)
    folder = tmp_path / "reports"
    folder.mkdir()
    (folder / "2026-W50.md").write_text("old", encoding="utf-8")
    newest = folder / "2026-W51.md"
    newest.write_text("new", encoding="utf-8")
    old_time = NOW.timestamp() - 7 * 24 * 3600
    os.utime(folder / "2026-W50.md", (old_time, old_time))
    status.show_status(load_config(), (tmp_path, "test"), db_path, REGISTERED, NOW)
    assert f"Last report  {newest}, written " in capsys.readouterr().out


def test_status_without_problems_exits_0(tmp_path, capsys):
    db_path = tmp_path / "radar.db"
    conn = db.connect(db_path)
    db.init_db(conn)
    conn.close()
    assert status.show_status(load_config(), (tmp_path, "test"), db_path, None, NOW) == 0
    out = capsys.readouterr().out
    assert "Problems" not in out
    assert "could not ask Task Scheduler" in out


def test_status_without_a_database(tmp_path, capsys):
    db_path = tmp_path / "data" / "radar.db"
    unregistered = schedule.TaskInfo(registered=False)
    assert status.show_status(load_config(), (tmp_path, "test"), db_path, unregistered, NOW) == 1
    out = capsys.readouterr().out
    assert "none yet" in out and "not registered" in out
    assert not db_path.exists()  # nothing created


def test_status_command(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("RADAR_HOME", str(tmp_path))
    monkeypatch.setattr(schedule, "task_info", lambda: None)  # no PowerShell in tests
    assert cli.main(["status"]) == 1  # no database in an empty home folder
    assert f"{tmp_path.resolve()} (set by RADAR_HOME)" in capsys.readouterr().out


def fake_runner(stdout="", returncode=0, error=None):
    def run(script):
        assert "Get-ScheduledTask -TaskName 'Oyun Radar'" in script
        if error:
            raise error
        return subprocess.CompletedProcess([], returncode, stdout, "")
    return run


def test_task_info_reads_the_powershell_answer():
    answer = json.dumps({"registered": True, "state": "Ready", "last_run": "2026-12-19 20:00",
                         "last_result": 267009, "next_run": "2026-12-19 21:00"})
    assert schedule.task_info(fake_runner(answer)) == schedule.TaskInfo(
        True, "Ready", "2026-12-19 20:00", 267009, "2026-12-19 21:00")
    assert schedule.task_info(fake_runner('{"registered": false}')).registered is False


@pytest.mark.parametrize("runner", [
    fake_runner(returncode=1),
    fake_runner("not json"),
    fake_runner(error=FileNotFoundError("powershell.exe")),
    fake_runner(error=subprocess.TimeoutExpired("powershell.exe", 60)),
])
def test_task_info_is_none_when_task_scheduler_cannot_be_asked(runner):
    assert schedule.task_info(runner) is None


@pytest.mark.parametrize(("code", "words"), [
    (0, "0 (ok)"),
    (1, "1 (a source failed)"),
    (0x41301, "running now"),
    (0x41303, "has not run yet"),
    (9009, "9009 (exit code of run_collect.bat"),
    (0x80070002, "0x80070002 (Task Scheduler could not run"),
])
def test_describe_result(code, words):
    assert schedule.describe_result(code).startswith(words)
