# NEW computer: set the trading system up from the package made by prepare_move.ps1.
#
#   powershell -ExecutionPolicy Bypass -File scripts\setup_pc.ps1 -Package D:\trading-move
#
#   -Install     also install missing programs (Python 3.13, Docker Desktop) with winget
#   -SkipTests   leave the test suite out (about 10 minutes)
#
# Safe to run again: finished steps are kept, and a database that already holds data is never
# overwritten. It never opens MT5, never asks for a broker password, never switches trading on.
param([string]$Package, [switch]$Install, [switch]$SkipTests)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
. "$PSScriptRoot\common.ps1"
$py = Join-Path $root ".venv\Scripts\python.exe"
$envFile = Join-Path $root ".env"

function Stop-Setup([string]$Message) { Write-Host ""; Write-Host "STOPPED: $Message"; exit 1 }
function Invoke-Step([string]$What) {
    if ($LASTEXITCODE -ne 0) { Stop-Setup "$What failed (see above). Fix it and run this script again." }
}

Write-Host "1/8 Programs"
if (-not [Environment]::Is64BitOperatingSystem) { Stop-Setup "64-bit Windows is needed for MT5." }
$missing = @()
if (-not (Test-Quiet 'git --version')) { $missing += @{ n = "Git"; id = "Git.Git" } }
if (-not (Test-Quiet 'py -3.13 -c "import struct; raise SystemExit(struct.calcsize(''P'') != 8)"')) {
    $missing += @{ n = "Python 3.13 (64-bit)"; id = "Python.Python.3.13" }
}
if (-not (Test-Quiet 'docker --version')) { $missing += @{ n = "Docker Desktop"; id = "Docker.DockerDesktop" } }
foreach ($m in $missing) {
    if ($Install) {
        Write-Host "    installing $($m.n)"
        winget install --exact --id $m.id --source winget
        if ($LASTEXITCODE -ne 0) { Stop-Setup "$($m.n) could not be installed." }
    } else { Write-Host "    missing: $($m.n)    winget install --exact --id $($m.id)" }
}
if ($missing.Count) {
    if ($Install) { Stop-Setup "Programs were installed. Restart the computer, open Docker Desktop once, then run this again." }
    Stop-Setup "Install the programs above (or run this again with -Install)."
}
Write-Host "    Git, Python 3.13 and Docker are installed"

Write-Host "2/8 Package"
$info = $null
if ($Package) {
    $file = Join-Path $Package "package.json"
    if (-not (Test-Path $file)) { Stop-Setup "$Package is not a package made by prepare_move.ps1." }
    $info = Get-Content $file -Raw | ConvertFrom-Json
    foreach ($f in "trading.dump", "settings.env") {
        $p = Join-Path $Package $f
        if (-not (Test-Path $p) -or (Get-FileHash $p -Algorithm SHA256).Hash -ne $info.sha256.$f) {
            Stop-Setup "$f is missing or damaged. Copy the package again."
        }
    }
    if (-not (Test-Quiet "git merge-base --is-ancestor $($info.commit) HEAD")) {
        Stop-Setup "This copy of the project is older than the data. Run 'git pull', then this again."
    }
    Write-Host "    complete, packed $($info.packed_at)"
} elseif (Test-Path $envFile) { Write-Host "    none given: checking the existing setup" }
else { Stop-Setup "Give the folder made on the old computer: -Package D:\trading-move" }
if (Test-Path (Join-Path $root "data\RETIRED.txt")) {
    Stop-Setup "This folder belongs to the OLD computer. Download a fresh copy of the project from GitHub."
}

Write-Host "3/8 Settings (.env)"
if (Test-Path $envFile) { Write-Host "    keeping the .env that is here" }
else { Copy-Item (Join-Path $Package "settings.env") $envFile; Write-Host "    copied from the package" }

Write-Host "4/8 Python packages (a few minutes the first time)"
if (-not (Test-Path $py)) { py -3.13 -m venv .venv; Invoke-Step "Creating .venv" }
& $py -m pip install --quiet --disable-pip-version-check -r requirements.lock.txt
Invoke-Step "Installing the Python packages"
Write-Host "    the exact versions the bot was tested with"

Write-Host "5/8 MT5 terminals"
& $py -m app.ops.move terminals
$terminalsFound = ($LASTEXITCODE -eq 0)

Write-Host "6/8 Database"
Start-DockerEngine
Start-Database
$state = (& $py -m app.ops.move state | Select-Object -Last 1)
Invoke-Step "Reading the database"
if ($state -eq "old") { Stop-Setup "The database holds tables that are not from this system. Nothing was changed." }
if ($state -eq "empty") {
    if (-not $Package) { Stop-Setup "The database is empty. Run this again with -Package." }
    Write-Host "    restoring your data"
    docker cp (Join-Path $Package "trading.dump") "${Container}:/tmp/setup.dump" | Out-Null
    Invoke-Step "Copying the backup"
    docker exec $Container sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --exit-on-error --single-transaction /tmp/setup.dump'
    Invoke-Step "Restoring the backup"
    docker exec $Container rm -f /tmp/setup.dump | Out-Null
} else { Write-Host "    it already holds data: kept as it is" }
& $py -m alembic upgrade head | Out-Null
Invoke-Step "Upgrading the database"
if ($state -eq "empty") {
    & $py -m app.ops.move activate
    Invoke-Step "Finishing the restore"
    if ((Test-Path (Join-Path $Package "reports")) -and -not (Test-Path "reports")) {
        Copy-Item (Join-Path $Package "reports") "reports" -Recurse
    }
}

Write-Host "7/8 Tests"
if ($SkipTests) { Write-Host "    skipped" }
else {
    Write-Host "    running all tests (about 10 minutes)"
    & $py -m app.ops.move test
    Invoke-Step "The test suite"
}

Write-Host "8/8 Checks"
& $py -m app.ops.move check
$ok = ($LASTEXITCODE -eq 0) -and $terminalsFound
$sleep = (powercfg /query SCHEME_CURRENT SUB_SLEEP STANDBYIDLE | Select-String "0x[0-9a-f]+\s*$" |
          Select-Object -Last 2 | Select-Object -First 1).Matches.Value
if ("$sleep".Trim() -ne "0x00000000") {
    $ok = $false
    Write-Host "  [FIX] The computer sleeps when plugged in: Settings > System > Power > Sleep: Never"
} else { Write-Host "  [ok] The computer does not go to sleep by itself when plugged in" }
$time = Get-Service W32Time -ErrorAction SilentlyContinue
if (-not $time -or $time.StartType -eq "Disabled") {
    $ok = $false
    Write-Host "  [FIX] Windows time is off: Settings > Time & language > Set time automatically"
} else { Write-Host "  [ok] Windows keeps the time" }

Write-Host ""
if ($ok) { Write-Host "Setup is complete. Automated trading is OFF." } else { Write-Host "Nearly there: fix the lines marked FIX, then run this again." }
Write-Host "Next (docs\MOVING.md, 'After the setup'):"
Write-Host "  1. Open both MT5 terminals, log in to the demo accounts, switch Algo Trading on."
Write-Host "  2. .venv\Scripts\python.exe -m app.ops.move check --terminals"
Write-Host "  3. powershell -ExecutionPolicy Bypass -File scripts\start_trading.ps1"
if (-not $ok) { exit 1 }
