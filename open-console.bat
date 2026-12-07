@echo off
rem QQ message console: make sure monitor + panel are up, then open an app window
cd /d "%~dp0"
set URL=http://127.0.0.1:8817/
set QQ_PANEL_PORT=8817
set PROFILE=%~dp0work\chrome_app_profile
start "" /min cmd /c run_monitor.bat
start "" /min cmd /c run_panel.bat
timeout /t 3 /nobreak >nul
set BROWSER="C:\Program Files\Google\Chrome\Application\chrome.exe"
if not exist %BROWSER% set BROWSER="C:\Program Files\Microsoft\Edge\Application\msedge.exe"
if not exist %BROWSER% set BROWSER="C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
if not exist %BROWSER% (
  echo No Chrome or Edge found. Open this URL in any browser: %URL%
  pause
  exit /b 1
)
start "" %BROWSER% --user-data-dir="%PROFILE%" --app=%URL% --window-size=1440,940 --window-position=60,40
