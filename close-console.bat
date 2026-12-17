@echo off
rem Stop every process started by this tool: panel, monitor, backfill, and the app window.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "src\stop_all.ps1"
echo.
pause
