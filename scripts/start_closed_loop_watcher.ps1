<#
.SYNOPSIS
    Starts the fail-closed local Windows watcher for Autonomous Closed-Loop Simulation Repair.

.DESCRIPTION
    Auto-loads unset environment variables (such as SIMULATION_WATCHER_TOKEN, SIMULATION_BASE_URL,
    and ORACLE_DEPLOY_CMD) from $env:USERPROFILE\.fastapi_bookings_watcher.env if present,
    defaults SIMULATION_BASE_URL and ORACLE_DEPLOY_CMD when unset, fails closed if
    SIMULATION_WATCHER_TOKEN is missing, and launches scripts/closed_loop_watcher.py using the
    workspace virtualenv Python interpreter.
    Never prints secrets. Never runs Alembic migrations in autonomous deploy commands.

.EXAMPLE
    .\scripts\start_closed_loop_watcher.ps1

.EXAMPLE
    .\scripts\start_closed_loop_watcher.ps1 --once --dry-run
#>
[CmdletBinding(PositionalBinding = $false)]
param(
    [switch]$CheckEnv,
    [switch]$Once,
    [switch]$DryRun,
    [double]$PollSeconds = 10.0,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$WatcherScript = Join-Path $RepoRoot "scripts\closed_loop_watcher.py"
$WatcherEnvFile = Join-Path $env:USERPROFILE ".fastapi_bookings_watcher.env"

if (-not (Test-Path -LiteralPath $PythonExe)) {
    Write-Error "Virtualenv Python not found at $PythonExe"
    exit 1
}

if (Test-Path -LiteralPath $WatcherEnvFile) {
    foreach ($rawLine in (Get-Content -LiteralPath $WatcherEnvFile)) {
        $line = $rawLine.Trim()
        if ([string]::IsNullOrWhiteSpace($line) -or $line.StartsWith("#")) {
            continue
        }
        if ($line -match '^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$') {
            $key = $Matches[1]
            $val = $Matches[2].Trim()
            if (
                ($val.Length -ge 2 -and $val.StartsWith('"') -and $val.EndsWith('"')) -or
                ($val.Length -ge 2 -and $val.StartsWith("'") -and $val.EndsWith("'"))
            ) {
                $val = $val.Substring(1, $val.Length - 2)
            }
            $existing = [Environment]::GetEnvironmentVariable($key, "Process")
            if ([string]::IsNullOrWhiteSpace($existing) -and -not [string]::IsNullOrWhiteSpace($val)) {
                [Environment]::SetEnvironmentVariable($key, $val, "Process")
            }
        }
    }
}

if ([string]::IsNullOrWhiteSpace($env:SIMULATION_WATCHER_TOKEN)) {
    Write-Error "SIMULATION_WATCHER_TOKEN is required. Set `$env:SIMULATION_WATCHER_TOKEN or add SIMULATION_WATCHER_TOKEN=<token> to $WatcherEnvFile."
    exit 1
}

if ([string]::IsNullOrWhiteSpace($env:SIMULATION_BASE_URL)) {
    $env:SIMULATION_BASE_URL = "https://tori-sim.passistant.biz"
}

if ([string]::IsNullOrWhiteSpace($env:ORACLE_DEPLOY_CMD)) {
    $env:ORACLE_DEPLOY_CMD = 'cmd.exe /c git fetch origin main && git archive --format=tar origin/main app | ssh -i C:\Users\Frank\.ssh\oci_fastapi_bookings_v2 -o IdentitiesOnly=yes -o BatchMode=yes ubuntu@161.33.71.114 tar -xf - -C /opt/fastapi-bookings ^&^& cd /opt/fastapi-bookings ^&^& docker compose -f docker-compose.prod.yml -f docker-compose.oci.yml up -d --build web sms-worker curator-worker arrival-stream-worker sms-usage-worker'
}

$ArgsList = @($WatcherScript)
if ($PSBoundParameters.ContainsKey("PollSeconds")) {
    $ArgsList += @("--poll-seconds", "$PollSeconds")
}
if ($CheckEnv) { $ArgsList += "--check-env" }
if ($Once) { $ArgsList += "--once" }
if ($DryRun) { $ArgsList += "--dry-run" }
if ($ExtraArgs) { $ArgsList += $ExtraArgs }

Write-Host "Launching closed-loop simulation watcher against $($env:SIMULATION_BASE_URL)..." -ForegroundColor Cyan
& $PythonExe @ArgsList
exit $LASTEXITCODE
