# JobPilot OS - single start point (no Docker).
# Double-click start.bat. First run installs everything; later runs start in seconds.
#
# Opens one window per service: API, worker, outbound worker, scheduler (beat), dashboard.
# stop.bat closes them all.

param([switch]$NoBrowser)

$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent $PSScriptRoot  # this script lives in scripts\; the project is one level up
Set-Location -Path $Root
$Venv = Join-Path $Root "backend\.venv"
$Py = Join-Path $Venv "Scripts\python.exe"
$RunDir = Join-Path $Root ".run"
$PidFile = Join-Path $RunDir "pids.txt"

function Write-Step([string]$msg) { Write-Host ""; Write-Host "==> $msg" -ForegroundColor Cyan }
function Write-Ok([string]$msg) { Write-Host "    OK  $msg" -ForegroundColor Green }
function Write-Warn([string]$msg) { Write-Host "    !!  $msg" -ForegroundColor Yellow }
function Stop-WithError([string]$msg) { Write-Host ""; Write-Host "    XX  $msg" -ForegroundColor Red; exit 1 }

function Test-Port([int]$port) {
    return [bool](Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
}

function Wait-ForUrl([string]$url, [int]$seconds) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 5
            if ($r.StatusCode -ge 200 -and $r.StatusCode -lt 500) { return $true }
        } catch { }
        Start-Sleep -Seconds 2
        Write-Host "." -NoNewline
    }
    return $false
}

function Start-ServiceWindow([string]$title, [string]$command) {
    # -EncodedCommand avoids every quoting problem with spaces in paths (e.g. C:\Users\Vishal Yadav).
    $script = "`$Host.UI.RawUI.WindowTitle = 'JobPilot - $title'; Set-Location -LiteralPath '$Root'; $command"
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($script))
    $p = Start-Process powershell -ArgumentList "-NoExit -NoProfile -ExecutionPolicy Bypass -EncodedCommand $encoded" -PassThru
    Add-Content -Path $PidFile -Value $p.Id
    Write-Ok "$title started (window: 'JobPilot - $title')"
}

Write-Host "JobPilot OS" -ForegroundColor White

# 0. Already running? -----------------------------------------------------------------------------
if (Test-Path $PidFile) {
    $alive = Get-Content $PidFile | Where-Object { $_ -and (Get-Process -Id $_ -ErrorAction SilentlyContinue) }
    if ($alive) { Stop-WithError "JobPilot is already running. Run stop.bat first (or open http://localhost:3000)." }
    Remove-Item $PidFile -Force
}

# 1. Tools ---------------------------------------------------------------------------------------
Write-Step "Checking tools"
if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
    Start-Process "https://www.python.org/downloads/windows/"
    Stop-WithError "Python is not installed. Install it (tick 'py launcher'), then run start.bat again."
}
Write-Ok ("Python " + (& py -c "import sys; print(sys.version.split()[0])"))
if (-not (Get-Command npm -ErrorAction SilentlyContinue)) {
    Start-Process "https://nodejs.org/"
    Stop-WithError "Node.js is not installed. Install the LTS version, then run start.bat again."
}
Write-Ok ("Node " + (& node --version))

# 2. Configuration -------------------------------------------------------------------------------
Write-Step "Checking .env"
if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Warn ".env was missing, so it was created from .env.example."
    Write-Host "    Fill in DATABASE_URL, REDIS_URL and GOOGLE_API_KEY (see SETUP.md), save, and close Notepad."
    Start-Process notepad.exe -ArgumentList ".env" -Wait
}
Write-Ok ".env found"
New-Item -ItemType Directory -Force -Path $RunDir, (Join-Path $Root "secrets") | Out-Null

# 3. Python environment --------------------------------------------------------------------------
Write-Step "Python packages"
if (-not (Test-Path $Py)) {
    Write-Host "    Creating backend\.venv ..."
    & py -m venv $Venv
    if ($LASTEXITCODE -ne 0) { Stop-WithError "Could not create the Python virtual environment." }
}
$reqFile = Join-Path $Root "backend\requirements.txt"
$reqStamp = Join-Path $Venv ".requirements.sha256"
$reqHash = (Get-FileHash $reqFile -Algorithm SHA256).Hash
if (-not (Test-Path $reqStamp) -or (Get-Content $reqStamp) -ne $reqHash) {
    Write-Host "    Installing backend packages (first time: a few minutes) ..."
    & $Py -m pip install --upgrade pip --quiet --disable-pip-version-check
    & $Py -m pip install --prefer-binary --disable-pip-version-check -r $reqFile
    if ($LASTEXITCODE -ne 0) { Stop-WithError "pip install failed. Scroll up for the error." }
    Set-Content -Path $reqStamp -Value $reqHash
}
Write-Ok "Backend packages ready"

# 4. Dashboard packages --------------------------------------------------------------------------
Write-Step "Dashboard packages"
$lockFile = Join-Path $Root "frontend\package-lock.json"
$lockStamp = Join-Path $Root "frontend\node_modules\.lock.sha256"
$lockHash = (Get-FileHash $lockFile -Algorithm SHA256).Hash
if (-not (Test-Path $lockStamp) -or (Get-Content $lockStamp) -ne $lockHash) {
    Write-Host "    Installing dashboard packages ..."
    Push-Location (Join-Path $Root "frontend")
    & npm install --no-audit --no-fund
    $npmExit = $LASTEXITCODE
    Pop-Location
    if ($npmExit -ne 0) { Stop-WithError "npm install failed. Scroll up for the error." }
    Set-Content -Path $lockStamp -Value $lockHash
}
Write-Ok "Dashboard packages ready"

# 5. Environment check ---------------------------------------------------------------------------
Write-Step "Checking database, Redis and keys"
& $Py (Join-Path $Root "backend\doctor.py")
if ($LASTEXITCODE -ne 0) { Stop-WithError "Fix the problems above in .env (see SETUP.md), then run start.bat again." }

foreach ($port in 8000, 3000) {
    if (Test-Port $port) { Stop-WithError "Port $port is already in use. Close the program using it (or run stop.bat), then try again." }
}

# 6. Start services ------------------------------------------------------------------------------
Write-Step "Starting services"
$env:PYTHONPATH = Join-Path $Root "backend"
$celery = "& '$Py' -m celery -A app.workers.celery_app:celery_app"
Start-ServiceWindow "API" "& '$Py' backend\run_api.py"
Start-ServiceWindow "Worker" "$celery worker --pool=solo -Q default,hunting,research -n main@%h --loglevel=INFO"
Start-ServiceWindow "Outbound worker" "$celery worker --pool=solo -Q outbound -n outbound@%h --loglevel=INFO"
Start-ServiceWindow "Scheduler" "$celery beat --loglevel=INFO --schedule='$RunDir\celerybeat-schedule'"
Start-ServiceWindow "Dashboard" "Set-Location frontend; npm run dev"

# 7. Wait and open -------------------------------------------------------------------------------
Write-Step "Waiting for the API"
Write-Host "   " -NoNewline
if (Wait-ForUrl "http://127.0.0.1:8000/health" 120) { Write-Host ""; Write-Ok "API ready at http://localhost:8000" }
else { Write-Host ""; Stop-WithError "API did not start. Look at the 'JobPilot - API' window for the error." }

Write-Step "Waiting for the dashboard"
Write-Host "   " -NoNewline
if (Wait-ForUrl "http://localhost:3000" 120) { Write-Host ""; Write-Ok "Dashboard ready at http://localhost:3000" }
else { Write-Host ""; Stop-WithError "Dashboard did not start. Look at the 'JobPilot - Dashboard' window." }

if (-not $NoBrowser) { Start-Process "http://localhost:3000" }

Write-Host ""
Write-Host "JobPilot OS is running." -ForegroundColor Green
if ((Get-Content ".env" -Raw) -match "(?m)^\s*API_TOKEN\s*=\s*[^\s#]") {
    Write-Host "First time only: open Settings in the dashboard and paste your API_TOKEN from .env."
}
Write-Host ""
Write-Host "  Dashboard   http://localhost:3000"
Write-Host "  API docs    http://localhost:8000/docs"
Write-Host "  Stop        stop.bat"
