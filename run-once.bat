@echo off
REM Single polling pass for Windows Task Scheduler.
REM Point the "Start in" directory at this folder.
cd /d "%~dp0"
python ticket_buzz.py run --once --config config.json >> state\run.log 2>&1
