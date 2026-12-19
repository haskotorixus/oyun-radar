"""`radar status`: is the collector doing its job?

Reads the runs table, the database file, the reports folder and Task Scheduler. Asks no API and
changes nothing.
"""

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from radar import collect, db, report, schedule
from radar.show import local_time

# Task Scheduler stops a call after this long (README, "Scheduling"). A run row still
# unfinished after that was cut off; a younger one is most likely running right now.
TASK_TIME_LIMIT = timedelta(hours=2)


@dataclass(frozen=True)
class SourceStatus:
    source: str
    state: str  # "ok", "running", "failing", "stopped" or "never run"
    last_ok: db.RunRow | None
    last_error: db.RunRow | None
    due_from: datetime | None  # the first call at or after this time runs it; None = never ran

    @property
    def problem(self) -> str | None:
        """What is wrong now, in one line, or None."""
        if self.state == "failing":
            return f"failed {local_time(self.last_error.started_at)}: {self.last_error.error}"
        if self.state == "stopped":
            return (f"started {local_time(self.last_error.started_at)} "
                    "and stopped before it finished")
        return None


def source_state(last_ok: db.RunRow | None, last_error: db.RunRow | None, now: datetime) -> str:
    """The state of a source from its latest successful and latest failed run."""
    if last_error is not None and (last_ok is None or last_error.started_at > last_ok.started_at):
        if last_error.finished_at is not None:
            return "failing"  # a failed source stays due and is tried again at the next call
        started = datetime.fromisoformat(last_error.started_at)
        return "running" if now - started < TASK_TIME_LIMIT else "stopped"
    return "ok" if last_ok is not None else "never run"


def gather(conn: sqlite3.Connection, config: dict[str, Any], now: datetime) -> list[SourceStatus]:
    statuses = []
    for source in collect.SOURCES:
        grace = collect.grace_of(source, config)
        last_ok = db.last_run(conn, source.name, "ok")
        last_error = db.last_run(conn, source.name, "error")
        next_due = collect.next_due_time(conn, source, config)
        statuses.append(SourceStatus(
            source=source.name,
            state=source_state(last_ok, last_error, now),
            last_ok=last_ok,
            last_error=last_error,
            due_from=None if next_due is None else next_due - grace,
        ))
    return statuses


def database_size(db_path: Path) -> int:
    """Bytes of the database file and its write-ahead log."""
    wal = db_path.with_name(db_path.name + "-wal")
    return sum(p.stat().st_size for p in (db_path, wal) if p.is_file())


def reports_folder(config: dict[str, Any], home_dir: Path) -> Path:
    folder = Path(config["paths"].get("reports", report.DEFAULT_FOLDER))
    return folder if folder.is_absolute() else home_dir / folder


def print_task(task: schedule.TaskInfo | None) -> None:
    title = f'Scheduled task "{schedule.TASK_NAME}"'
    if task is None:
        print(f"\n{title}: could not ask Task Scheduler")
    elif not task.registered:
        print(f"\n{title}: not registered, so nothing collects on its own")
    else:
        print(f"\n{title}: {task.state}")
        last = (f"last run {task.last_run}, result {schedule.describe_result(task.last_result)}"
                if task.last_run else "has not run yet")
        print(f"  {last}; next run {task.next_run or '-'}")


def print_sources(statuses: list[SourceStatus], now: datetime) -> None:
    print(f"\n{'Source':<9} {'State':<10} {'Last success':<17} {'Rows':>7}  "
          f"{'Runs from':<17} Last error")
    for s in statuses:
        last_ok = local_time(s.last_ok.started_at) if s.last_ok else "-"
        rows = f"{s.last_ok.rows_written:,}" if s.last_ok else "-"
        if s.due_from is None or s.due_from <= now:
            runs_from = "now"
        else:
            runs_from = collect.local(s.due_from)
        last_error = local_time(s.last_error.started_at) if s.last_error else "-"
        print(f"{s.source:<9} {s.state:<10} {last_ok:<17} {rows:>7}  {runs_from:<17} {last_error}")
    print('\n"Runs from": the first collector call at or after this time runs the source '
          '("now" = the next call).')
    problems = [(s.source, s.problem) for s in statuses if s.problem]
    if problems:
        print("\nProblems")
        for source, problem in problems:
            print(f"  {source}: {problem}")


def show_status(
    config: dict[str, Any],
    home: tuple[Path, str],
    db_path: Path,
    task: schedule.TaskInfo | None,
    now: datetime | None = None,
) -> int:
    """Print everything. Exit code 1 if there is no database yet or a source has a problem."""
    now = now or datetime.now(UTC)
    home_dir, why = home
    print(f"Home folder  {home_dir} ({why})")
    if not db_path.is_file():
        print(f"Database     none yet at {db_path}. Run `radar setup` first.")
        print_task(task)
        return 1

    print(f"Database     {db_path}, {database_size(db_path) / 1_000_000:.1f} MB")
    conn = db.connect(db_path)
    try:
        counts = db.table_counts(conn)
        last_call = db.last_call_time(conn)
        statuses = gather(conn, config, now)
    finally:
        conn.close()
    print("Rows         " + ", ".join(
        f"{name.removesuffix('_snapshots')} {count:,}" for name, count in counts.items()))
    print(f"Last call    {local_time(last_call) if last_call else '-'}")
    newest = report.newest_report(reports_folder(config, home_dir))
    if newest is None:
        print("Last report  none yet")
    else:
        written = datetime.fromtimestamp(newest.stat().st_mtime, UTC)
        print(f"Last report  {newest}, written {collect.local(written)}")
    print_sources(statuses, now)
    print_task(task)
    return 1 if any(s.problem for s in statuses) else 0
