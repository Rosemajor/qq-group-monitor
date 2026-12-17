@echo off
rem One-off backfill: pull media messages (missing from QQ's FTS index) out of the raw db.
rem Safe to stop with Ctrl+C; cursors are persisted in media_cursor and resume on next run.
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if "%1"=="" (".venv\Scripts\python.exe" -u src\backfill_history.py 30) else (".venv\Scripts\python.exe" -u src\backfill_history.py %1)
pause
