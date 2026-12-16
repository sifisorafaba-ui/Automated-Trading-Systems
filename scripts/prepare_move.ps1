# OLD computer: pack everything the new one needs, then retire this one so the two can never
# trade the same accounts.
#
#   powershell -ExecutionPolicy Bypass -File scripts\prepare_move.ps1 -To E:\trading-move
#   powershell -ExecutionPolicy Bypass -File scripts\prepare_move.ps1 -Undo
#
# Close the "Trading workers" and "Trading API" windows first. Nothing here is deleted.
# The package holds your .env (database password) and all your data: use a USB drive you keep,
# not e-mail, chat or shared storage, and delete the package after the move.
param([string]$To, [switch]$Undo)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
. "$PSScriptRoot\common.ps1"
$py = Join-Path $root ".venv\Scripts\python.exe"
$marker = Join-Path $root "data\RETIRED.txt"

if ($Undo) {
    if (-not (Test-Path $marker)) { Write-Host "This computer is not retired."; exit 0 }
    Write-Host "Only do this if the bot is stopped on every other computer."
    if ((Read-Host "Type UNDO to use this computer again") -cne "UNDO") { Write-Host "Cancelled."; exit 1 }
    Remove-Item $marker
    Write-Host "This computer can run the bot again. Automated trading is still off: switch it on"
    Write-Host "from the dashboard when you are ready."
    exit 0
}

if (-not $To) { Write-Host "Say where to put the package: -To E:\trading-move"; exit 2 }
$To = [IO.Path]::GetFullPath($To)
if (($To.TrimEnd('\') + '\').StartsWith($root.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
    Write-Host "Choose a folder outside the project."; exit 2
}
if ((Test-Path $To) -and @(Get-ChildItem $To -Force).Count) {
    Write-Host "$To already has files in it. Choose an empty or new folder."; exit 2
}

Write-Host "1/5 Checks"
if (Test-Path $marker) { Write-Host "    this computer was already retired (-Undo to reverse)"; exit 2 }
if (@(Get-BotProcesses).Count) {
    Write-Host "    The bot is still running. Close the Trading workers and Trading API windows first."; exit 1
}
if (-not (Test-Path (Join-Path $root ".env"))) { Write-Host "    .env is missing"; exit 1 }
$commit = (git rev-parse HEAD).Trim()
$null = Test-Quiet "git fetch --quiet"
$onGitHub = [bool](git branch -r --contains $commit)
$clean = -not (git status --porcelain --untracked-files=no)
if (-not $onGitHub -or -not $clean) {
    Write-Host "    The code on this computer is not all on GitHub, so the new computer could not get it."
    Write-Host "    Push it first (git push), then run this again."; exit 1
}
Write-Host "    bot stopped, code is on GitHub"
Start-DockerEngine
Start-Database
Write-Host "    database is up"

Write-Host ""
Write-Host "This switches automated trading off and retires this computer: the bot will not start"
Write-Host "here again unless you undo it."
if ((Read-Host "Type MOVE to continue") -cne "MOVE") { Write-Host "Cancelled. Nothing was changed."; exit 1 }

Write-Host "2/5 Trading off"
& $py -m app.ops.move retire
if ($LASTEXITCODE -ne 0) { Write-Host "Stopped. Nothing was packed."; exit 1 }
Write-Host "    automated trading is off, no open trades"

Write-Host "3/5 Retire this computer"
New-Item -ItemType Directory -Force (Split-Path $marker) | Out-Null
"moved to another computer on $((Get-Date).ToString('yyyy-MM-dd HH:mm'))." | Out-File $marker -Encoding ascii
Write-Host "    done"

Write-Host "4/5 Pack"
try {
    New-Item -ItemType Directory -Force $To | Out-Null
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "backup_db.ps1")
    if ($LASTEXITCODE -ne 0) { throw "the backup failed" }
    $dump = Get-ChildItem (Join-Path $root "backups") -Filter "trading-*.dump" |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    Copy-Item $dump.FullName (Join-Path $To "trading.dump")
    Copy-Item (Join-Path $root ".env") (Join-Path $To "settings.env")
    if (Test-Path (Join-Path $root "reports")) {
        Copy-Item (Join-Path $root "reports") (Join-Path $To "reports") -Recurse
    }
    $info = [ordered]@{
        commit = $commit; packed_at = (Get-Date).ToUniversalTime().ToString("s") + "Z"
        sha256 = [ordered]@{}
    }
    foreach ($f in "trading.dump", "settings.env") {
        $info.sha256[$f] = (Get-FileHash (Join-Path $To $f) -Algorithm SHA256).Hash
    }
    if ($info.sha256["trading.dump"] -ne (Get-FileHash $dump.FullName -Algorithm SHA256).Hash) {
        throw "the copy of the backup is damaged (faulty drive?)"
    }
    $info | ConvertTo-Json | Out-File (Join-Path $To "package.json") -Encoding ascii
}
catch {
    Remove-Item $marker -Force
    Write-Host "Packing failed: $($_.Exception.Message)"
    Write-Host "This computer is not retired. Automated trading is off; switch it on from the dashboard"
    Write-Host "if you want to keep running here."
    exit 1
}
Get-ChildItem $To | ForEach-Object { Write-Host ("    {0}" -f $_.Name) }

Write-Host "5/5 Done: $To"
Write-Host ""
Write-Host "On the new computer: copy this folder there, download the project from GitHub, and run"
Write-Host "    powershell -ExecutionPolicy Bypass -File scripts\setup_pc.ps1 -Package <folder>"
Write-Host "The guide is docs\MOVING.md. Keep this computer as it is until the new one has run well"
Write-Host "for a few days."
