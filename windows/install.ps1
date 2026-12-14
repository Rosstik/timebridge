# Registers the scheduled task "ActivityWatch watchdog" for the current user.
# Triggers: at logon, every 10 minutes, on workstation unlock.
# Run once from this folder:  powershell -ExecutionPolicy Bypass -File install.ps1
# Build aw_hidden_run.exe first (see aw_hidden_run.cs), so the task runs without a window.
# Keep this folder outside %LOCALAPPDATA% if you start it from an MSIX app (Claude desktop):
# writes there are redirected into the package and Windows never sees them.

$exe = Join-Path $PSScriptRoot 'aw_hidden_run.exe'
if (-not (Test-Path $exe)) { throw "Build aw_hidden_run.exe first (see aw_hidden_run.cs)" }

$action = New-ScheduledTaskAction -Execute $exe -WorkingDirectory $PSScriptRoot

$logon  = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$every  = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 10)
# On unlock: SessionStateChange 8 (TASK_SESSION_UNLOCK) has no cmdlet, so build it from CIM.
$cls    = Get-CimClass -Namespace Root/Microsoft/Windows/TaskScheduler -ClassName MSFT_TaskSessionStateChangeTrigger
$unlock = New-CimInstance -CimClass $cls -ClientOnly -Property @{ StateChange = 8; UserId = $env:USERNAME; Enabled = $true }

$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
  -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName 'ActivityWatch watchdog' -Action $action `
  -Trigger @($logon, $every, $unlock) -Settings $settings -Principal $principal -Force | Out-Null
Write-Host "Registered 'ActivityWatch watchdog'. Log: $(Join-Path $PSScriptRoot 'aw_watchdog.log')"
