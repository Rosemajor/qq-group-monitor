$ErrorActionPreference = 'SilentlyContinue'
$touched = 0
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object { $_.CommandLine -match 'src\\panel\.py|src\\monitor\.py|src\\backfill_history\.py' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force; "stopped python $($_.ProcessId)"; $touched++ }
Get-CimInstance Win32_Process -Filter "Name='cmd.exe'" |
  Where-Object { $_.CommandLine -match 'run_panel|run_monitor' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force; "stopped console $($_.ProcessId)"; $touched++ }
Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" |
  Where-Object { $_.CommandLine -match 'chrome_app_profile' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force; "closed window $($_.ProcessId)"; $touched++ }
Start-Sleep -Seconds 3
$left = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object { $_.CommandLine -match 'src\\panel\.py|src\\monitor\.py' }
if ($left) { "still running: " + (($left | ForEach-Object { $_.ProcessId }) -join ',') }
else { "all stopped (touched $touched)" }
