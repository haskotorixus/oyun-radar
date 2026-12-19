"""The Windows Task Scheduler task that runs the collector every hour (README, "Scheduling").

`radar schedule on` registers it, `radar schedule off` removes it, `radar status` reads it.
The task starts run_collect.bat in the home folder: in the cloned repo that is the file in the
repo; anywhere else `radar schedule on` writes one there that runs this same Python.

Task Scheduler is used through PowerShell's ScheduledTasks cmdlets: their field names and
values stay the same in every Windows display language, unlike the text `schtasks` prints, and
they can set every option the task needs.
"""

import ctypes
import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from radar import config as radar_config

TASK_NAME = "Oyun Radar"
LAUNCHER_NAME = "run_collect.bat"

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


# --- Registering and removing --------------------------------------------------------------


def is_admin() -> bool:
    """True in a terminal started as administrator (needed to register an S4U task)."""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def uses_repo_launcher(home: Path) -> bool:
    """True when the home folder is the cloned repo, whose run_collect.bat is part of the repo."""
    return radar_config.is_source_checkout() and home == radar_config.SOURCE_ROOT


def with_profile_variable(path: str) -> str:
    """C:\\Users\\name\\x -> %USERPROFILE%\\x, so a user name with non-ASCII letters never has
    to be written into the batch file (cmd.exe reads batch files in the console code page)."""
    profile = os.environ.get("USERPROFILE", "")
    if profile and path.lower().startswith(profile.lower() + "\\"):
        return "%USERPROFILE%" + path[len(profile):]
    return path


def launcher_text(python: str = sys.executable) -> str:
    """run_collect.bat for a home folder outside the repo."""
    lines = [
        "@echo off",
        "rem Oyun Radar: written by `radar schedule on`. Task Scheduler starts this file every",
        "rem hour; `radar collect` decides which sources are due.",
        'cd /d "%~dp0"',
        "if not exist logs mkdir logs",
        "set PYTHONUTF8=1",
        'set "RADAR_HOME=%~dp0"',
        "rem Console output of the last call only, for errors that happen before logging starts.",
        f'"{with_profile_variable(python)}" -m radar.cli collect '
        '> "logs\\last_run_console.txt" 2>&1',
        "exit /b %ERRORLEVEL%",
    ]
    return "\r\n".join(lines) + "\r\n"


def prepare_launcher(home: Path) -> Path:
    """The file the task starts; written first when the home folder is not the repo."""
    launcher = home / LAUNCHER_NAME
    if not uses_repo_launcher(home):
        home.mkdir(parents=True, exist_ok=True)
        launcher.write_bytes(launcher_text().encode("oem", errors="replace"))
    return launcher


def register_script(launcher: Path) -> str:
    """PowerShell that creates the task, or replaces it with these settings (README table)."""
    quoted = str(launcher).replace("'", "''")
    return "\n".join([
        f"$action    = New-ScheduledTaskAction -Execute '{quoted}'",
        "$trigger   = New-ScheduledTaskTrigger -Once -At (Get-Date).Date "
        "-RepetitionInterval (New-TimeSpan -Hours 1)",
        '$principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\\$env:USERNAME" '
        "-LogonType S4U",
        "$settings  = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries "
        "-DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2) "
        "-MultipleInstances IgnoreNew",
        f"Register-ScheduledTask -TaskName '{TASK_NAME}' -Action $action -Trigger $trigger "
        "-Principal $principal -Settings $settings -Force | Out-Null",
    ])


UNREGISTER_SCRIPT = f"Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false"

NEEDS_ADMIN = (
    "Changing the task needs a terminal started as administrator: right-click PowerShell or "
    "Windows Terminal, choose \"Run as administrator\", and run `radar schedule {verb}` there "
    "(from the cloned repo: `uv run radar schedule {verb}` in the project folder).\n"
    "Or paste this into that window:\n"
)


def schedule_on(
    home: Path, *, runner: Runner = run_powershell, admin: Callable[[], bool] = is_admin
) -> int:
    launcher = prepare_launcher(home)
    script = register_script(launcher)
    if not admin():
        print(NEEDS_ADMIN.format(verb="on"))
        print(script)
        return 1
    done = runner(script)
    if done.returncode != 0:
        print(f"Task Scheduler refused: {done.stderr.strip() or done.stdout.strip()}")
        return 1
    print(f'Scheduled task "{TASK_NAME}" is on: every hour it starts {launcher}')
    task = task_info(runner)
    if task is not None and task.registered:
        print(f"  state {task.state}; next run {task.next_run or '-'}")
    return 0


def schedule_off(*, runner: Runner = run_powershell, admin: Callable[[], bool] = is_admin) -> int:
    task = task_info(runner)
    if task is not None and not task.registered:
        print(f'Scheduled task "{TASK_NAME}" is not registered; nothing to remove.')
        return 0
    if not admin():
        print(NEEDS_ADMIN.format(verb="off"))
        print(UNREGISTER_SCRIPT)
        return 1
    done = runner(UNREGISTER_SCRIPT)
    if done.returncode != 0:
        print(f"Task Scheduler refused: {done.stderr.strip() or done.stdout.strip()}")
        return 1
    print(f'Scheduled task "{TASK_NAME}" removed. Collected data and settings are kept.')
    return 0
