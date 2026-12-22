# Starts (or restarts) Voice Room in the background:
#   * local:   http://127.0.0.1:<Port>        plain HTTP, no certificate warning
#   * network: https://<this-device-ip>:<TlsPort>   HTTPS with certs\cert.pem
#   * a hidden watchdog keeps the server running and restarts it if it dies
#
# Usage:  powershell -ExecutionPolicy Bypass -File deploy\start.ps1 [-Port 8787] [-TlsPort 8443]

param(
    [int]$Port = 8787,
    [int]$TlsPort = 8443,
    [int]$TimeoutSec = 30
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$logs = Join-Path $root 'logs'
New-Item -ItemType Directory -Force -Path $logs | Out-Null

# Stop whatever is running now (watchdog first, so it does not respawn the server).
& (Join-Path $PSScriptRoot 'stop.ps1') | Out-Null
Start-Sleep -Milliseconds 500

# Launch the watchdog hidden; it owns the server process from here on.
# Prefer Win32_Process.Create so the watchdog is fully detached from this shell
# (it keeps running even if the calling terminal/tool session closes).
$watchdog = Join-Path $PSScriptRoot 'watchdog.ps1'
$ps = (Get-Process -Id $PID).Path
if (-not $ps) { $ps = 'powershell.exe' }
$cmdLine = "`"$ps`" -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$watchdog`" -Port $Port -TlsPort $TlsPort"
$launched = $false
try {
    $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmdLine; CurrentDirectory = $root } -ErrorAction Stop
    if ($r.ReturnValue -eq 0) { $launched = $true }
} catch { }
if (-not $launched) {
    Start-Process -FilePath $ps `
        -ArgumentList @('-NoProfile', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass', '-File', "`"$watchdog`"", '-Port', "$Port", '-TlsPort', "$TlsPort") `
        -WorkingDirectory $root -WindowStyle Hidden | Out-Null
}

# Wait for the server to answer.
$ok = $false
$deadline = (Get-Date).AddSeconds($TimeoutSec)
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 400
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/healthz" -UseBasicParsing -TimeoutSec 2
        if ($r.StatusCode -eq 200) { $ok = $true; break }
    } catch { }
}
if (-not $ok) { throw "voice-room server did not become healthy on port $Port (see logs\server.err.log and logs\watchdog.log)" }

$ip = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' -and $_.PrefixOrigin -ne 'WellKnown' } |
    Select-Object -First 1).IPAddress
$tlsOk = $false
if ((Test-Path (Join-Path $root 'certs\cert.pem')) -and (Get-Command curl.exe -ErrorAction SilentlyContinue)) {
    $code = & curl.exe -s -k -o NUL -w "%{http_code}" --max-time 3 "https://127.0.0.1:$TlsPort/healthz"
    $tlsOk = ($code -eq '200')
}

$local = "http://127.0.0.1:$Port"
$network = if ($ip -and $tlsOk) { "https://${ip}:$TlsPort" } else { '' }
@("local=$local", "network=$network") | Set-Content -Path (Join-Path $logs 'urls.txt') -Encoding ascii

Write-Output "LOCAL  : $local"
if ($network) { Write-Output "NETWORK: $network  (self-signed certificate: accept the warning once)" }
else { Write-Output "NETWORK: unavailable (missing certs or TLS listener did not answer)" }
Write-Output "watchdog pid: $(Get-Content (Join-Path $logs 'watchdog.pid') -ErrorAction SilentlyContinue)"
