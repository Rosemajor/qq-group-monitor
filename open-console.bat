@echo off
rem QQ message console: make sure monitor + panel are up, then open an app window.
rem The panel self-tests its own port (this machine's loopback can stall) and records the
rem working port in work\panel_port.txt; we re-read that file until the URL actually answers,
rem then close any stale app window so the browser cannot be left on a dead port.
cd /d "%~dp0"
set QQ_PANEL_PORT=8817
set PROFILE=%~dp0work\chrome_app_profile
set PORTFILE=work\panel_port.txt
start "" /min cmd /c run_monitor.bat
start "" /min cmd /c run_panel.bat
set PANELPORT=%QQ_PANEL_PORT%
set /a READY=0
:waitready
if exist "%PORTFILE%" set /p PANELPORT=<"%PORTFILE%"
set URL=http://127.0.0.1:%PANELPORT%/
powershell -NoProfile -Command "try { (Invoke-WebRequest -UseBasicParsing -Uri $env:URL -TimeoutSec 4).StatusCode | Out-Null; exit 0 } catch { exit 1 }"
if not errorlevel 1 goto opensite
set /a READY+=1
if %READY% geq 15 goto opensite
timeout /t 2 /nobreak >nul
goto waitready
:opensite
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | Where-Object { $_.CommandLine -match '--app=http://127\.0\.0\.1:88' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1
timeout /t 2 /nobreak >nul
set BROWSER="C:\Program Files\Google\Chrome\Application\chrome.exe"
if not exist %BROWSER% set BROWSER="C:\Program Files\Microsoft\Edge\Application\msedge.exe"
if not exist %BROWSER% set BROWSER="C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
if not exist %BROWSER% (
  echo No Chrome or Edge found. Open this URL in any browser: %URL%
  pause
  exit /b 1
)
start "" %BROWSER% --user-data-dir="%PROFILE%" --no-proxy-server --app=%URL% --window-size=1440,940 --window-position=60,40
