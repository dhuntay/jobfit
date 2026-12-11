# OPTIONAL. The user explicitly runs this script to register a daily task.
# Default 08:00 in the local Windows timezone, when the user is logged on.
param([string]$Time = '08:00')
$ErrorActionPreference = 'Stop'
if ($Time -notmatch '^(?:[01][0-9]|2[0-3]):[0-5][0-9]$') { throw 'Time must be HH:mm (24-hour format)' }
$TaskName = 'JobFit Profile Preview Daily Discovery'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
$Sources = Join-Path $ProjectRoot 'discovery\sources-expanded.json'
$Db = Join-Path $ProjectRoot 'data\discovery.sqlite3'
$Profile = Join-Path $ProjectRoot 'profile\candidate.json'
$State = Join-Path $ProjectRoot 'data\monitor-state.json'
$Reports = Join-Path $ProjectRoot 'data\reports'
if (-not (Test-Path -LiteralPath $Python)) { throw "Python virtual environment not found: $Python" }
if (-not (Test-Path -LiteralPath $Sources)) { throw "Expanded sources not found: $Sources" }
if (-not (Test-Path -LiteralPath $Profile)) { throw "Candidate profile not found: $Profile" }
# Run Python directly: no PowerShell execution policy issues inside Task Scheduler.
$Args = '-m jobfit.monitor_cli --sources "{0}" --db "{1}" --profile "{2}" --state "{3}" --reports "{4}"' -f $Sources, $Db, $Profile, $State, $Reports
$Action = New-ScheduledTaskAction -Execute $Python -Argument $Args -WorkingDirectory $ProjectRoot
$Trigger = New-ScheduledTaskTrigger -Daily -At $Time
$Principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    throw "Task '$TaskName' already exists. Inspect it in Task Scheduler before modifying it."
}
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Principal $Principal -Description 'Read-only job discovery, local ranking and Markdown report' | Out-Null
Write-Host "Registered '$TaskName' at $Time (local Windows time), for logged-on sessions only."
Write-Host 'To remove: Unregister-ScheduledTask -TaskName "JobFit Profile Preview Daily Discovery" -Confirm'
