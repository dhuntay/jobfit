# Reuses the current monitor and adds at-most-once local desktop notifications
# for new shortlisted jobs. Does not apply for jobs or contact candidates.
$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python)) {
    throw "Python virtual environment not found at $Python"
}
Push-Location -LiteralPath $ProjectRoot
try {
    & $Python -m jobfit.monitor_cli --sources '.\discovery\sources-expanded.json'
    if ($LASTEXITCODE -ne 0) { throw "JobFit monitor failed with code $LASTEXITCODE" }
    & $Python -m jobfit.notifications_cli --toast-script '.\scripts\Show-JobFitToast.ps1'
    if ($LASTEXITCODE -ne 0) { throw "JobFit notifications failed with code $LASTEXITCODE" }
} finally {
    Pop-Location
}
