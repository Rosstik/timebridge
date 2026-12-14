# aw-watchdog: keeps ActivityWatch and aw-watcher-claude running.
# Run by the scheduled task "ActivityWatch watchdog" (at logon, on unlock, every 10 minutes),
# through aw_hidden_run.exe so no window flashes. See install.ps1.
#  - aw-qt not running                         -> start it
#  - aw-qt running for 3+ min but the server
#    does not answer (it crashed for good)     -> stop all aw-* and start aw-qt again
#  - aw-watcher-window alive but silent 10+ min
#    while AFK says the user is active         -> kill hung Phone Link windows, restart it
#  - aw-watcher-claude not running             -> start it (hidden)
#  - Phone Link "PreProcess" helpers older than 5 min -> kill them (Phone Link 1.26102 leaks
#    ~100 of them an hour, ~60 MB each; that ran memory out and crashed ActivityWatch)
# Log: aw_watchdog.log next to this file.

$stale = @(Get-CimInstance Win32_Process -Filter "Name='YourPhoneAppProxyHost.exe'" |
  Where-Object { $_.CommandLine -match 'PreProcess' -and $_.CreationDate -lt (Get-Date).AddMinutes(-5) })
if ($stale.Count) {
  $stale | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

$AwQt    = Join-Path $env:LOCALAPPDATA 'Programs\ActivityWatch\aw-qt.exe'
$Claude  = Join-Path $PSScriptRoot 'aw_watcher_claude.ps1'
$LogFile = Join-Path $PSScriptRoot 'aw_watchdog.log'

function Write-Log($msg) {
  try {
    if ((Test-Path $LogFile) -and (Get-Item $LogFile).Length -gt 1MB) { Remove-Item $LogFile }
    Add-Content -Path $LogFile -Value ("{0:s} {1}" -f (Get-Date), $msg) -Encoding utf8
  } catch {}
}

function Test-Server {
  try { Invoke-RestMethod 'http://localhost:5600/api/0/info' -TimeoutSec 10 | Out-Null; return $true } catch { return $false }
}

function Start-AwQt {
  Start-Process -FilePath $AwQt -WorkingDirectory (Split-Path $AwQt)
}

if ($stale.Count) { Write-Log "killed $($stale.Count) stuck Phone Link PreProcess helpers" }

# ActivityWatch
$qt = Get-Process aw-qt -ErrorAction SilentlyContinue
if (-not $qt) {
  Write-Log 'aw-qt not running -> starting'
  Start-AwQt
} elseif (((Get-Date) - ($qt | Sort-Object StartTime | Select-Object -First 1).StartTime).TotalMinutes -ge 3 -and -not (Test-Server)) {
  Start-Sleep -Seconds 30                       # aw-qt may be restarting the server itself
  if (-not (Test-Server)) {
    Write-Log 'aw-server not answering -> restarting ActivityWatch'
    Get-Process aw-* -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 3
    Start-AwQt
  }
}

# Frozen window watcher: its process stays alive but stops writing, e.g. when it asks a hung
# window for its title (Phone Link CrossDeviceService froze it for 4 h on 2026-12-13).
# Window bucket silent 10+ min while AFK says the user is active -> kill hung Phone Link
# processes and restart aw-watcher-window.
function Get-BucketAge($b) {
  try { ((Get-Date) - [DateTimeOffset]::Parse($b.last_updated).LocalDateTime).TotalMinutes } catch { $null }
}
if ($qt -and ((Get-Date) - ($qt | Sort-Object StartTime | Select-Object -First 1).StartTime).TotalMinutes -ge 10) {
  try {
    $buckets = Invoke-RestMethod 'http://localhost:5600/api/0/buckets/' -TimeoutSec 10
    $win = $buckets.PSObject.Properties | Where-Object { $_.Name -like 'aw-watcher-window_*' } | Select-Object -First 1
    $afk = $buckets.PSObject.Properties | Where-Object { $_.Name -like 'aw-watcher-afk_*' }    | Select-Object -First 1
    if ($win -and $afk) {
      $winAge = Get-BucketAge $win.Value
      $last = Invoke-RestMethod "http://localhost:5600/api/0/buckets/$($afk.Name)/events?limit=1" -TimeoutSec 10
      $lastEnd = [DateTimeOffset]::Parse($last.timestamp).LocalDateTime.AddSeconds([double]$last.duration)
      $active = $last.data.status -eq 'not-afk' -and ((Get-Date) - $lastEnd).TotalMinutes -lt 5
      if ($winAge -ge 10 -and $active) {
        $hung = @(Get-Process -ErrorAction SilentlyContinue | Where-Object {
          $_.MainWindowHandle -ne 0 -and -not $_.Responding })
        $phone = @($hung | Where-Object { $_.ProcessName -match '^(CrossDeviceService|PhoneExperienceHost|YourPhone.*)$' })
        $phone | ForEach-Object { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue }
        $others = ($hung | Where-Object { $phone -notcontains $_ } | ForEach-Object { $_.ProcessName }) -join ', '
        Write-Log ("window watcher silent {0:N0} min while user active -> restarting it; killed hung: {1}; other hung windows: {2}" -f `
          $winAge, (($phone | ForEach-Object { $_.ProcessName }) -join ', '), $others)
        Get-Process aw-watcher-window -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 20                     # aw-qt restarts crashed modules by itself
        if (-not (Get-Process aw-watcher-window -ErrorAction SilentlyContinue)) {
          Write-Log 'aw-qt did not restart aw-watcher-window -> restarting ActivityWatch'
          Get-Process aw-* -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
          Start-Sleep -Seconds 3
          Start-AwQt
        }
      }
    }
  } catch { Write-Log "window-watcher check failed: $($_.Exception.Message)" }
}

# Claude title watcher (it exits by itself if another copy already runs)
$running = Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
  Where-Object { $_.CommandLine -match 'aw_watcher_claude\.ps1' }
if (-not $running) {
  Write-Log 'aw-watcher-claude not running -> starting'
  Start-Process -FilePath 'powershell.exe' -WindowStyle Hidden -ArgumentList @(
    '-NoProfile', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass', '-File', "`"$Claude`"")
}
