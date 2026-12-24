<#
.SYNOPSIS
    Starts the fail-closed local Windows watcher for Autonomous Closed-Loop Simulation Repair.

.DESCRIPTION
    Validates required environment variables (SIMULATION_WATCHER_TOKEN, ORACLE_DEPLOY_CMD unless -DryRun)
    and launches scripts/closed_loop_watcher.py using the workspace virtualenv Python interpreter.
    Never prints secrets. Never runs Alembic migrations in autonomous deploy commands.

.EXAMPLE
    $env:SIMULATION_WATCHER_TOKEN = "<token-matching-oracle>"
    $env:SIMULATION_BASE_URL = "https://tori-sim.passistant.biz"
    $env:ORACLE_DEPLOY_CMD = 'ssh ubuntu@161.33.71.114 "cd /opt/fastapi_bookings && git pull --ff-only origin main && docker compose up -d --build web sms-worker curator-worker arrival-stream-worker sms-usage-worker"'
    .\scripts\start_closed_loop_watcher.ps1
#>
[CmdletBinding()]
param(
    [switch]$CheckEnv,
    [switch]$Once,
    [switch]$DryRun,
    [double]$PollSeconds = 10.0
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$WatcherScript = Join-Path $RepoRoot "scripts\closed_loop_watcher.py"

if (-not (Test-Path $PythonExe)) {
    Write-Error "Virtualenv Python not found at $PythonExe"
    exit 1
}

if (-not $env:SIMULATION_BASE_URL) {
    $env:SIMULATION_BASE_URL = "https://tori-sim.passistant.biz"
}

$ArgsList = @($WatcherScript, "--poll-seconds", "$PollSeconds")
if ($CheckEnv) { $ArgsList += "--check-env" }
if ($Once) { $ArgsList += "--once" }
if ($DryRun) { $ArgsList += "--dry-run" }

Write-Host "Launching closed-loop simulation watcher against $($env:SIMULATION_BASE_URL)..." -ForegroundColor Cyan
& $PythonExe @ArgsList
exit $LASTEXITCODE
