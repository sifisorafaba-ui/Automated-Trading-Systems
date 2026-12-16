# Back up the trading database to backups\trading-<UTC time>.dump (pg_dump custom format).
# Keeps the newest $Keep backups. Safe to run while trading: pg_dump reads a consistent snapshot.
#
#   powershell -ExecutionPolicy Bypass -File scripts\backup_db.ps1 [-Keep 14]
param([int]$Keep = 14)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$container = "automated-trading-system-db-1"
$dir = Join-Path $root "backups"
New-Item -ItemType Directory -Force $dir | Out-Null

cmd /c "docker inspect -f ""{{.State.Running}}"" $container 2>nul | findstr /x true >nul"
if ($LASTEXITCODE -ne 0) { Write-Error "database container $container is not running"; exit 2 }

$name = "trading-{0}.dump" -f (Get-Date).ToUniversalTime().ToString("yyyyMMdd-HHmmss")
# Dump inside the container and copy the file out: piping binary through PowerShell corrupts it.
docker exec $container sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f /tmp/backup.dump'
if ($LASTEXITCODE -ne 0) { Write-Error "pg_dump failed"; exit 1 }
# Verify the archive is readable (lists its contents) before trusting it.
$tables = docker exec $container sh -c 'pg_restore -l /tmp/backup.dump | grep -c "TABLE DATA"'
if ($LASTEXITCODE -ne 0 -or [int]$tables -lt 1) { Write-Error "backup archive is unreadable"; exit 1 }
docker cp "${container}:/tmp/backup.dump" (Join-Path $dir $name) | Out-Null
docker exec $container rm -f /tmp/backup.dump | Out-Null
$size = (Get-Item (Join-Path $dir $name)).Length
if ($size -lt 1024) { Write-Error "backup $name is suspiciously small ($size bytes)"; exit 1 }

Get-ChildItem $dir -Filter "trading-*.dump" | Sort-Object LastWriteTime -Descending |
    Select-Object -Skip $Keep | Remove-Item -Force
Write-Host ("Backup written: backups\{0} ({1:N1} MB)" -f $name, ($size / 1MB))
