import json
import subprocess

from radar import schedule
from radar.config import SOURCE_ROOT

REGISTERED = json.dumps({"registered": True, "state": "Ready", "last_run": None,
                         "last_result": 267011, "next_run": "2026-12-19 21:00"})


class FakePowerShell:
    """Records the scripts it is given; answers the task query with `query_answer`."""

    def __init__(self, query_answer=REGISTERED, returncode=0):
        self.scripts = []
        self.query_answer = query_answer
        self.returncode = returncode

    def __call__(self, script):
        self.scripts.append(script)
        stdout = self.query_answer if script == schedule.QUERY_SCRIPT else ""
        return subprocess.CompletedProcess([], self.returncode, stdout, "access denied")

    @property
    def changes(self):
        return [s for s in self.scripts if s != schedule.QUERY_SCRIPT]


def test_launcher_runs_this_python_with_the_home_folder():
    text = schedule.launcher_text(r"C:\Python\python.exe")
    assert '"C:\\Python\\python.exe" -m radar.cli collect' in text
    assert 'set "RADAR_HOME=%~dp0"' in text
    assert "\r\n" in text and "\n" not in text.replace("\r\n", "")


def test_launcher_names_the_profile_folder_by_its_variable(monkeypatch):
    monkeypatch.setenv("USERPROFILE", r"C:\Users\Ayşe")
    assert schedule.with_profile_variable(r"C:\Users\Ayşe\uv\python.exe") == (
        r"%USERPROFILE%\uv\python.exe")
    assert schedule.with_profile_variable(r"C:\Users\Ayşegül\python.exe") == (
        r"C:\Users\Ayşegül\python.exe")  # a different folder that only starts the same


def test_launcher_is_written_outside_the_repo_only(tmp_path):
    launcher = schedule.prepare_launcher(tmp_path)
    assert launcher == tmp_path / "run_collect.bat" and launcher.is_file()

    repo_launcher = SOURCE_ROOT / "run_collect.bat"
    before = repo_launcher.read_bytes()
    assert schedule.prepare_launcher(SOURCE_ROOT) == repo_launcher
    assert repo_launcher.read_bytes() == before  # the repo's own file is left alone


def test_register_script_has_the_readme_settings(tmp_path):
    script = schedule.register_script(tmp_path / "it's here" / "run_collect.bat")
    assert "-Execute '" + str(tmp_path / "it''s here" / "run_collect.bat") + "'" in script
    for part in ("-RepetitionInterval (New-TimeSpan -Hours 1)", "-LogonType S4U",
                 "-StartWhenAvailable", "-AllowStartIfOnBatteries", "-DontStopIfGoingOnBatteries",
                 "-ExecutionTimeLimit (New-TimeSpan -Hours 2)", "-MultipleInstances IgnoreNew",
                 "-TaskName 'Oyun Radar'", "-Force"):
        assert part in script


def test_schedule_on_without_administrator_prints_the_script(tmp_path, capsys):
    powershell = FakePowerShell()
    assert schedule.schedule_on(tmp_path, runner=powershell, admin=lambda: False) == 1
    out = capsys.readouterr().out
    assert "Run as administrator" in out and "Register-ScheduledTask" in out
    assert powershell.scripts == []  # nothing was changed
    assert (tmp_path / "run_collect.bat").is_file()  # ready for the pasted script


def test_schedule_on_as_administrator(tmp_path, capsys):
    powershell = FakePowerShell()
    assert schedule.schedule_on(tmp_path, runner=powershell, admin=lambda: True) == 0
    assert len(powershell.changes) == 1 and "Register-ScheduledTask" in powershell.changes[0]
    out = capsys.readouterr().out
    assert "is on" in out and "next run 2026-12-19 21:00" in out


def test_schedule_on_reports_a_refusal(tmp_path, capsys):
    powershell = FakePowerShell(returncode=1)
    assert schedule.schedule_on(tmp_path, runner=powershell, admin=lambda: True) == 1
    assert "refused: access denied" in capsys.readouterr().out


def test_schedule_off(capsys):
    powershell = FakePowerShell()
    assert schedule.schedule_off(runner=powershell, admin=lambda: True) == 0
    assert powershell.changes == [schedule.UNREGISTER_SCRIPT]
    assert "removed" in capsys.readouterr().out


def test_schedule_off_when_there_is_no_task(capsys):
    powershell = FakePowerShell(query_answer='{"registered": false}')
    assert schedule.schedule_off(runner=powershell, admin=lambda: False) == 0
    assert powershell.changes == []
    assert "not registered" in capsys.readouterr().out


def test_schedule_off_without_administrator_prints_the_command(capsys):
    powershell = FakePowerShell()
    assert schedule.schedule_off(runner=powershell, admin=lambda: False) == 1
    assert powershell.changes == []
    assert schedule.UNREGISTER_SCRIPT in capsys.readouterr().out
