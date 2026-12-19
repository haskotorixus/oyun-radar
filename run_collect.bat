@echo off
rem Oyun Radar: run every data source that is due (see README, "Scheduling").
rem Windows Task Scheduler starts this file every hour; radar.collect decides what is due.

cd /d "%~dp0"
if not exist logs mkdir logs

rem Logs and the console copy are written as UTF-8 (game names come in every language).
set PYTHONUTF8=1

rem Full path: a scheduled task may not have uv on its PATH.
set "UV=%USERPROFILE%\.local\bin\uv.exe"
if not exist "%UV%" set "UV=uv"

rem Console output of the last call only, for errors that happen before logging starts.
"%UV%" run --quiet python -m radar.collect > "logs\last_run_console.txt" 2>&1
exit /b %ERRORLEVEL%
