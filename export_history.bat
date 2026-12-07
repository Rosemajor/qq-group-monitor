@echo off
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
".venv\Scripts\python.exe" -u src\snapshot.py fts,groups,nicks>> work\export_out.log 2>&1
if %errorlevel% neq 0 pause
