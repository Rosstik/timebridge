# aw-watcher-claude: records which chat / Code session is open in the Claude desktop app.
#
# The Claude window title is often just "Claude"; the page inside the window has the real
# name ("Fix the report export - Claude", "My session - Claude Code"). Every few
# seconds, while Claude is the foreground window, this reads that page title through the
# Windows accessibility API (UI Automation) and sends it to the local ActivityWatch server
# as a heartbeat in bucket aw-watcher-claude-title_<host>. Nothing leaves this computer.
#
# Run hidden:  powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File aw_watcher_claude.ps1

$ErrorActionPreference = 'Stop'
$Server   = 'http://localhost:5600/api/0'
$Bucket   = "aw-watcher-claude-title_$env:COMPUTERNAME"
$PollSec  = 5
$LogFile  = Join-Path $PSScriptRoot 'aw_watcher_claude.log'

# one instance only
$created = $false
$mutex = New-Object System.Threading.Mutex($true, 'Global\aw-watcher-claude', [ref]$created)
if (-not $created) { exit 0 }

Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
Add-Type @'
using System; using System.Runtime.InteropServices;
public static class AwFg {
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
}
'@

function Write-Log($msg) {
  try {
    if ((Test-Path $LogFile) -and (Get-Item $LogFile).Length -gt 1MB) { Remove-Item $LogFile }
    Add-Content -Path $LogFile -Value ("{0:s} {1}" -f (Get-Date), $msg) -Encoding utf8
  } catch {}
}

function Initialize-Bucket {
  $body = @{ client = 'aw-watcher-claude'; type = 'app.claude.title'; hostname = $env:COMPUTERNAME } | ConvertTo-Json
  try { Invoke-RestMethod -Method Post -Uri "$Server/buckets/$Bucket" -Body ([Text.Encoding]::UTF8.GetBytes($body)) -ContentType 'application/json' | Out-Null }
  catch { if ($_.Exception.Response.StatusCode.value__ -ne 304) { throw } }  # 304 = already exists
}

$docCond = New-Object System.Windows.Automation.PropertyCondition(
  [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
  [System.Windows.Automation.ControlType]::Document)
$barCond = New-Object System.Windows.Automation.PropertyCondition(
  [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
  [System.Windows.Automation.ControlType]::ToolBar)

function Get-ClaudeTitle {
  $h = [AwFg]::GetForegroundWindow()
  if ($h -eq [IntPtr]::Zero) { return $null }
  $procId = 0; [AwFg]::GetWindowThreadProcessId($h, [ref]$procId) | Out-Null
  $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
  if (-not $p -or $p.ProcessName -ne 'claude') { return $null }
  $win = [System.Windows.Automation.AutomationElement]::FromHandle($h)
  $title = $null
  foreach ($d in $win.FindAll([System.Windows.Automation.TreeScope]::Descendants, $docCond)) {
    $n = $d.Current.Name
    if ($n) { $title = $n.Trim(); break }
  }
  if (-not $title) { return $null }
  # An open project thread shows a toolbar named "<thread title> controls".
  foreach ($t in $win.FindAll([System.Windows.Automation.TreeScope]::Descendants, $barCond)) {
    $n = $t.Current.Name
    if ($n -and $n.EndsWith(' controls')) { return @{ title = $title; thread = $n.Substring(0, $n.Length - 9).Trim() } }
  }
  return @{ title = $title }
}

$ready = $false
Write-Log 'started'
while ($true) {
  try {
    if (-not $ready) { Initialize-Bucket; $ready = $true }
    $data = Get-ClaudeTitle
    if ($data) {
      $ev = @{ timestamp = (Get-Date).ToUniversalTime().ToString('o'); duration = 0; data = $data } | ConvertTo-Json
      Invoke-RestMethod -Method Post -Uri "$Server/buckets/$Bucket/heartbeat?pulsetime=$($PollSec * 2 + 1)" `
        -Body ([Text.Encoding]::UTF8.GetBytes($ev)) -ContentType 'application/json' | Out-Null
    }
  } catch {
    $ready = $false   # AW server not up yet or restarted: recreate bucket next time
    Write-Log $_.Exception.Message
  }
  Start-Sleep -Seconds $PollSec
}
