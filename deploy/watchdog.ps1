# Voice Room watchdog
# --------------------
# Keeps the signaling server alive:
#   * starts it hidden (dual-listener: plain HTTP on 127.0.0.1:<Port> for this PC,
#     HTTPS on 0.0.0.0:<TlsPort> with certs\cert.pem + certs\key.pem for the LAN)
#   * runs a single instance (named mutex)
#   * checks http://127.0.0.1:<Port>/healthz every few seconds and restarts the
#     server if it died or stopped answering (logged to logs\watchdog.log)
#
# Normally you do not run this by hand: deploy\start.ps1 launches it, and the
# Startup shortcut launches it at every Windows login.

param(
    [int]$Port = 8787,
    [int]$TlsPort = 8443,
    [int]$CheckSec = 5
)

$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
$logs = Join-Path $root 'logs'
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$logFile = Join-Path $logs 'watchdog.log'
$serverPidFile = Join-Path $logs 'server.pid'

function Log([string]$msg) {
    try {
        $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') [watchdog] $msg"
        Add-Content -Path $logFile -Value $line -Encoding UTF8
    } catch { }
}

# Single instance: if another watchdog already holds the mutex, exit quietly.
$createdNew = $false
$mutex = New-Object System.Threading.Mutex($true, 'Local\VoiceRoomWatchdog', [ref]$createdNew)
if (-not $createdNew) { exit 0 }
$PID | Set-Content -Path (Join-Path $logs 'watchdog.pid') -Encoding ascii

$python = (Get-Command python -ErrorAction SilentlyContinue | Select-Object -First 1).Source
if (-not $python) {
    Log 'python was not found on PATH; cannot start the server'
    exit 1
}
$cert = Join-Path $root 'certs\cert.pem'
$key = Join-Path $root 'certs\key.pem'
$useTls = (Test-Path $cert) -and (Test-Path $key)

$env:PYTHONIOENCODING = 'utf-8'

function Get-ServerProcess {
    if (-not (Test-Path $serverPidFile)) { return $null }
    $raw = (Get-Content $serverPidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($raw -notmatch '^\d+$') { return $null }
    $proc = Get-Process -Id ([int]$raw) -ErrorAction SilentlyContinue
    if ($proc -and $proc.ProcessName -match 'python') { return $proc }
    return $null
}

function Test-ServerHealthy {
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/healthz" -UseBasicParsing -TimeoutSec 4
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}

function Start-Server {
    $argList = @('-u', 'server.py', '--host', '0.0.0.0', '--port', "$Port")
    if ($useTls) {
        $argList += @('--tls-port', "$TlsPort", '--cert', "`"$cert`"", '--key', "`"$key`"")
    }
    $proc = Start-Process -FilePath $python -ArgumentList $argList `
        -WorkingDirectory $root -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $logs 'server.log') `
        -RedirectStandardError (Join-Path $logs 'server.err.log') `
        -PassThru
    $proc.Id | Set-Content -Path $serverPidFile -Encoding ascii
    return $proc
}

# Kill stray copies of *our* server.py (e.g. started by hand) so the port is free.
function Stop-StrayServers {
    try {
        Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -and $_.CommandLine -match 'server\.py' -and $_.CommandLine -notmatch 'watchdog' } |
            ForEach-Object {
                Log "stopping stray server pid $($_.ProcessId)"
                Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
            }
    } catch { }
}

Log ("watchdog started (pid $PID, port $Port, tls " + $(if ($useTls) { $TlsPort } else { 'off' }) + ")")

$failStreak = 0
while ($true) {
    $healthy = $false
    $proc = Get-ServerProcess
    if ($proc) {
        $healthy = Test-ServerHealthy
        if (-not $healthy) {
            Log "server pid $($proc.Id) is not answering /healthz; killing it"
            Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
            Start-Sleep -Milliseconds 500
        }
    }

    if (-not $healthy) {
        Stop-StrayServers
        $proc = Start-Server
        $deadline = (Get-Date).AddSeconds(12)
        while ((Get-Date) -lt $deadline) {
            Start-Sleep -Milliseconds 400
            if (Test-ServerHealthy) { $healthy = $true; break }
            if ($proc.HasExited) { break }
        }
        if ($healthy) {
            Log "server started (pid $($proc.Id))" + $(if ($useTls) { ", https on :$TlsPort" } else { '' })
            $failStreak = 0
        } else {
            $failStreak++
            Log "server failed to become healthy (attempt $failStreak); see logs\server.err.log"
        }
    }

    # Normal poll every CheckSec seconds; back off up to 30s while failing.
    $wait = $CheckSec
    if (-not $healthy) { $wait = [Math]::Min(30, $CheckSec * $failStreak) }
    Start-Sleep -Seconds $wait
}
