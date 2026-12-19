"""The Windows Task Scheduler task that runs the collector every hour (README, "Scheduling").

Task Scheduler is asked through PowerShell's ScheduledTasks cmdlets: their field names and
values stay the same in every Windows display language, unlike the text `schtasks` prints.
"""

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

TASK_NAME = "Oyun Radar"

# Task Scheduler's own result codes; any other value is the exit code of run_collect.bat.
TASK_RUNNING = 0x41301
TASK_HAS_NOT_RUN = 0x41303

# Prints one line of JSON. Dates are formatted by PowerShell in local time; a task that never
# ran reports a last run time in 1999, which is left out.
QUERY_SCRIPT = """
$task = Get-ScheduledTask -TaskName '@NAME@' -ErrorAction SilentlyContinue
if (-not $task) { '{"registered": false}'; exit 0 }
$info = $task | Get-ScheduledTaskInfo
$lastRun = $null
if ($info.LastRunTime -and $info.LastRunTime.Year -gt 2000) {
    $lastRun = $info.LastRunTime.ToString('yyyy-MM-dd HH:mm') }
$nextRun = $null
if ($info.NextRunTime) { $nextRun = $info.NextRunTime.ToString('yyyy-MM-dd HH:mm') }
[pscustomobject]@{
    registered = $true; state = [string]$task.State; last_run = $lastRun
    last_result = [long]$info.LastTaskResult; next_run = $nextRun
} | ConvertTo-Json -Compress
""".replace("@NAME@", TASK_NAME)

Runner = Callable[[str], subprocess.CompletedProcess]


@dataclass(frozen=True)
class TaskInfo:
    registered: bool
    state: str | None = None  # Ready, Running, Disabled, ...
    last_run: str | None = None  # local time, e.g. 2026-12-19 20:00
    last_result: int | None = None
    next_run: str | None = None


def run_powershell(script: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, timeout=60,
    )


def task_info(runner: Runner = run_powershell) -> TaskInfo | None:
    """The task's state, or None when Task Scheduler could not be asked."""
    try:
        done = runner(QUERY_SCRIPT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    try:
        data = json.loads(done.stdout)
    except json.JSONDecodeError:
        return None
    return TaskInfo(
        registered=bool(data.get("registered")),
        state=data.get("state"),
        last_run=data.get("last_run"),
        last_result=data.get("last_result"),
        next_run=data.get("next_run"),
    )


def describe_result(code: int) -> str:
    """A task's last result in words."""
    if code == 0:
        return "0 (ok)"
    if code == 1:
        return "1 (a source failed)"
    if code == TASK_RUNNING:
        return "running now"
    if code == TASK_HAS_NOT_RUN:
        return "has not run yet"
    if code < 0x10000:
        return f"{code} (exit code of run_collect.bat; see logs\\last_run_console.txt)"
    return f"0x{code:08X} (Task Scheduler could not run run_collect.bat)"
