# Starts the whole trading system in its own windows, independent of any editor or
# Claude terminal tab (closing those no longer stops trading).
#
#   powershell -ExecutionPolicy Bypass -File scripts\start_trading.ps1
#
# 1. Docker Desktop and the PostgreSQL container
# 2. A check that both MT5 terminals are open (the workers never open them themselves)
# 3. The broker workers (supervisor) and the API/dashboard, each in a minimized window
# 4. Opens the dashboard in your browser
# Running it again is safe: anything already running is left alone.

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$py = Join-Path $root ".venv\Scripts\python.exe"

function Test-Docker { docker info --format "{{.ServerVersion}}" 2>$null | Out-Null; return ($LASTEXITCODE -eq 0) }

Write-Host "1/4 Docker and database"
if (-not (Test-Docker)) {
    Start-Process "C:\Program Files\Docker\Docker\Docker Desktop.exe"
    $tries = 0
    while (-not (Test-Docker) -and $tries -lt 60) { Start-Sleep 3; $tries++ }
    if (-not (Test-Docker)) { throw "Docker Desktop did not start within 3 minutes." }
}
docker compose up -d db | Out-Null
$tries = 0
do { Start-Sleep 2; $health = docker inspect -f "{{.State.Health.Status}}" automated-trading-system-db-1; $tries++ }
until ($health -eq "healthy" -or $tries -gt 30)
Write-Host "    database: $health"

Write-Host "2/4 MT5 terminals"
& $py -c "from app.core.config import get_settings; from app.brokers.mt5_adapter import terminal_running as t; s=get_settings(); [print('    ', b, 'open' if t(s.terminal_path(b)) else 'CLOSED - open it and switch Algo Trading on') for b in ('RCG','EXNESS')]"

function Test-Running($pattern) {
    @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
      Where-Object { $_.CommandLine -like $pattern }).Count -gt 0
}

Write-Host "3/4 Workers and API"
if (Test-Running "*app.brokers.supervisor*") { Write-Host "    workers already running" }
else {
    Start-Process powershell -WorkingDirectory $root -WindowStyle Minimized -ArgumentList @(
        "-NoExit", "-Command", "`$host.UI.RawUI.WindowTitle='Trading workers'; & '$py' -m app.brokers.supervisor")
    Write-Host "    workers started (window: Trading workers)"
}
if (Test-Running "*uvicorn app.main:app*") { Write-Host "    API already running" }
else {
    Start-Process powershell -WorkingDirectory $root -WindowStyle Minimized -ArgumentList @(
        "-NoExit", "-Command", "`$host.UI.RawUI.WindowTitle='Trading API'; & '$py' -m uvicorn app.main:app --host 127.0.0.1 --port 8000")
    Write-Host "    API started (window: Trading API)"
}

Write-Host "4/4 Dashboard: http://127.0.0.1:8000/dashboard/"
# The API takes a while to load (pandas, analysis code): wait until it answers.
$ready = $false
for ($i = 0; $i -lt 60 -and -not $ready; $i++) {
    try { Invoke-WebRequest http://127.0.0.1:8000/health -UseBasicParsing -TimeoutSec 2 | Out-Null; $ready = $true }
    catch { Start-Sleep 1 }
}
if ($ready) { Start-Process "http://127.0.0.1:8000/dashboard/" }
else { Write-Host "    API not answering after 60 s: check the 'Trading API' window for errors." }
