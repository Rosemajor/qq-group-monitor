$ErrorActionPreference = 'SilentlyContinue'
$root = Split-Path -Parent $PSScriptRoot
$touched = 0
foreach ($w in @(Get-Process -Name pythonw,python)) {
  if ($w.MainWindowHandle -eq 0) { continue }
  $ci = Get-CimInstance Win32_Process -Filter "ProcessId=$($w.Id)"
  if ($ci -and $ci.CommandLine -like '*src\desktop.py*') {
    if ($w.CloseMainWindow() -and $w.WaitForExit(6000)) { "closed desktop window $($w.Id)" }
    else { Stop-Process -Id $w.Id -Force; "stopped desktop $($w.Id)" }
    $touched++
  }
}
Start-Sleep -Milliseconds 500
$py = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'")
foreach ($d in @($py | Where-Object { $_.CommandLine -like '*src\desktop.py*' })) {
  try { Stop-Process -Id $d.ProcessId -Force -ErrorAction Stop; "stopped desktop $($d.ProcessId)" }
  catch { "failed desktop $($d.ProcessId): $($_.Exception.Message)" }
  $touched++
}
foreach ($x in @($py | Where-Object { $_.CommandLine -like '*src\panel.py*' -or $_.CommandLine -like '*src\monitor.py*' -or $_.CommandLine -like '*src\backfill_history.py*' })) {
  try {
    Stop-Process -Id $x.ProcessId -Force -ErrorAction Stop
    "stopped python $($x.ProcessId)"
  } catch {
    "failed python $($x.ProcessId): $($_.Exception.Message)"
  }
  $touched++
}
Get-CimInstance Win32_Process -Filter "Name='cmd.exe'" |
  Where-Object { $_.CommandLine -like '*run_panel*' -or $_.CommandLine -like '*run_monitor*' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force; "stopped console $($_.ProcessId)"; $touched++ }
Start-Sleep -Seconds 1
for ($i = 0; $i -lt 3; $i++) {
  $leftPy = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
    Where-Object { $_.CommandLine -like '*src\desktop.py*' -or $_.CommandLine -like '*src\panel.py*' -or $_.CommandLine -like '*src\monitor.py*' -or $_.CommandLine -like '*src\backfill_history.py*' })
  if (-not $leftPy) { break }
  foreach ($x in $leftPy) {
    try { Stop-Process -Id $x.ProcessId -Force -ErrorAction Stop; "stopped late $($x.ProcessId)" }
    catch { "failed late $($x.ProcessId): $($_.Exception.Message)" }
  }
  $touched += $leftPy.Count
  Start-Sleep -Seconds 1
}
Get-CimInstance Win32_Process -Filter "Name='QtWebEngineProcess.exe'" |
  Where-Object { $_.ExecutablePath -like "$root\*" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force; "stopped webengine $($_.ProcessId)"; $touched++ }
Start-Sleep -Seconds 1
$left = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
  Where-Object { $_.CommandLine -like '*src\desktop.py*' -or $_.CommandLine -like '*src\panel.py*' -or $_.CommandLine -like '*src\monitor.py*' -or $_.CommandLine -like '*src\backfill_history.py*' })
$leftWeb = @(Get-CimInstance Win32_Process -Filter "Name='QtWebEngineProcess.exe'" |
  Where-Object { $_.ExecutablePath -like "$root\*" })
if ($left.Count -or $leftWeb.Count) {
  $ids = @($left | ForEach-Object { $_.ProcessId }) + @($leftWeb | ForEach-Object { $_.ProcessId })
  "still running: " + ($ids -join ',')
} else {
  "all stopped (touched $touched)"
}
