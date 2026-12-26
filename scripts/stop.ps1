# JobPilot OS - stop every service started by start.bat. Your data (database, settings) is kept.

$Root = Split-Path -Parent $PSScriptRoot  # this script lives in scripts\; the project is one level up
$PidFile = Join-Path $Root ".run\pids.txt"

if (-not (Test-Path $PidFile)) {
    Write-Host "JobPilot OS is not running (no .run\pids.txt)."
    exit 0
}

foreach ($id in Get-Content $PidFile) {
    if ($id -and (Get-Process -Id $id -ErrorAction SilentlyContinue)) {
        # /T also stops the child processes (python, celery, node) of each service window.
        cmd /c "taskkill /PID $id /T /F >nul 2>&1"
    }
}
Remove-Item $PidFile -Force
Write-Host "JobPilot OS stopped." -ForegroundColor Green
