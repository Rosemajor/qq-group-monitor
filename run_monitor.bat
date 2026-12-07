@echo off
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if not exist work mkdir work
".venv\Scripts\python.exe" -u src\monitor.py>> work\monitor_out.log 2>&1
if %errorlevel% neq 0 pause
