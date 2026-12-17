@echo off
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
if not exist work mkdir work
if exist "work\monitor_out.log" for %%A in ("work\monitor_out.log") do call :rotate_if_big %%~zA
".venv\Scripts\python.exe" -u src\monitor.py>> work\monitor_out.log 2>&1
if %errorlevel% neq 0 pause
exit /b %errorlevel%
:rotate_if_big
if %1 GTR 52428800 (
  if exist "work\monitor_out.old.log" del /f /q "work\monitor_out.old.log"
  move /y "work\monitor_out.log" "work\monitor_out.old.log" >nul 2>&1
)
exit /b 0
