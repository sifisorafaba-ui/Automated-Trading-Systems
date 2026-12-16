# Shared helpers for the other scripts. Loaded with:  . "$PSScriptRoot\common.ps1"
# ASCII only: Windows PowerShell reads files without a byte-order mark in the system code page.

$Container = "automated-trading-system-db-1"

# Runs a command line and returns only whether it worked. Through cmd, because Windows PowerShell
# turns a program's error output into a script-stopping error when it is redirected.
function Test-Quiet([string]$CommandLine) {
    cmd /c "$CommandLine >nul 2>nul"
    return ($LASTEXITCODE -eq 0)
}

function Test-Docker { return (Test-Quiet 'docker info') }

function Start-DockerEngine([int]$TimeoutSeconds = 180) {
    if (Test-Docker) { return }
    $exe = @("$env:ProgramFiles\Docker\Docker\Docker Desktop.exe",
             "$env:LOCALAPPDATA\Programs\Docker\Docker\Docker Desktop.exe") |
        Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $exe) { throw "Docker Desktop is not installed." }
    Write-Host "    starting Docker Desktop (the first time can take a few minutes)"
    Start-Process $exe
    $until = (Get-Date).AddSeconds($TimeoutSeconds)
    while (-not (Test-Docker)) {
        if ((Get-Date) -gt $until) {
            throw "Docker Desktop did not start in time. Open it, finish anything it asks, and run this again."
        }
        Start-Sleep 3
    }
}

function Start-Database([int]$TimeoutSeconds = 90) {
    if (-not (Test-Quiet 'docker compose up -d db')) {
        throw "The database could not be started. Run 'docker compose up -d db' to see why."
    }
    $until = (Get-Date).AddSeconds($TimeoutSeconds)
    while (-not (Test-Quiet "docker inspect -f ""{{.State.Health.Status}}"" $Container | findstr /x healthy")) {
        if ((Get-Date) -gt $until) { throw "The database did not become healthy in time." }
        Start-Sleep 2
    }
}

# The bot's own processes in THIS project folder or any other: workers, supervisor, API.
function Get-BotProcesses {
    @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
      Where-Object { $_.CommandLine -match 'app\.brokers\.(supervisor|worker)|app\.news\.worker|uvicorn app\.main' })
}

function Get-EnvValue([string]$Path, [string]$Key) {
    $line = Get-Content $Path -Encoding UTF8 | Where-Object { $_ -match "^$Key=" } | Select-Object -First 1
    if ($line) { return $line.Substring($Key.Length + 1).Trim() }
    return $null
}
