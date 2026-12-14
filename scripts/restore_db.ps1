# Restore the trading database from a backup made by backup_db.ps1.
# STOP the workers and the API first (close their windows): a restore replaces every table.
#
#   powershell -ExecutionPolicy Bypass -File scripts\restore_db.ps1 -File backups\trading-<time>.dump
param([Parameter(Mandatory = $true)][string]$File)
$ErrorActionPreference = "Stop"
$container = "automated-trading-system-db-1"
if (-not (Test-Path $File)) { Write-Error "backup file not found: $File"; exit 2 }

$running = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -match "app\.brokers|uvicorn app\.main" }
if ($running) { Write-Error "workers or API are still running; stop them before restoring"; exit 2 }

Write-Host "This replaces ALL data in the trading database with $File."
$answer = Read-Host "Type RESTORE to continue"
if ($answer -ne "RESTORE") { Write-Host "Cancelled."; exit 1 }

docker cp $File "${container}:/tmp/restore.dump" | Out-Null
docker exec $container sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner /tmp/restore.dump'
$code = $LASTEXITCODE
docker exec $container rm -f /tmp/restore.dump | Out-Null
if ($code -ne 0) { Write-Error "pg_restore reported errors (exit $code)"; exit 1 }
Write-Host "Restored. Start the system again with scripts\start_trading.ps1; the workers reconcile"
Write-Host "open positions against both brokers on their first cycle."
