# Phase 2D local daily scanner. Does not install a schedule or send applications.
# This file can be invoked manually first, then registered in Task Scheduler by you.
$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python)) {
    throw "Python virtual environment not found at $Python"
}
Push-Location -LiteralPath $ProjectRoot
try {
    & $Python -m jobfit.monitor_cli --sources '.\discovery\sources-expanded.json'
    if ($LASTEXITCODE -ne 0) {
        throw "JobFit daily scanner failed with exit code $LASTEXITCODE"
    }
} finally {
    Pop-Location
}
