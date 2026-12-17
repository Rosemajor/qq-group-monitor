@echo off
rem QQ message console desktop app: start the monitor and open the native desktop window.
cd /d "%~dp0"
if not exist work mkdir work
start "" /min cmd /c run_monitor.bat
start "" ".venv\Scripts\pythonw.exe" -u src\desktop.py
