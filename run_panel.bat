@echo off
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if not defined QQ_PANEL_PORT set QQ_PANEL_PORT=8817
".venv\Scripts\python.exe" -u src\panel.py>> work\panel_out.log 2>&1
if %errorlevel% neq 0 pause
