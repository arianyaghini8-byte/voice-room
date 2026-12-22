# OPTIONAL, best effort: exposes the local Voice Room through a Cloudflare Quick
# Tunnel (no account needed). Usage:  powershell -ExecutionPolicy Bypass -File deploy\public-tunnel.ps1
#
# WARNING: on some networks (UDP 7844 blocked -> HTTP/2 fallback, or an unstable
# route to Cloudflare's edge) this tunnel drops every 30-100 seconds, which makes
# realtime voice unreliable. It is NOT part of deploy\start.ps1 for that reason.
# Cloudflare Quick Tunnels also have no uptime guarantee. Use only as a backup.

param(
    [int]$Port = 8787,
    [int]$TimeoutSec = 45
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$logs = Join-Path $root 'logs'
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$cloudflared = Join-Path $root 'bin\cloudflared.exe'
if (-not (Test-Path $cloudflared)) {
    throw "bin\cloudflared.exe not found. Download: https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
}

$old = Join-Path $logs 'tunnel.pid'
if (Test-Path $old) {
    $oldPid = (Get-Content $old | Select-Object -First 1)
    if ($oldPid -match '^\d+$') { Stop-Process -Id ([int]$oldPid) -Force -ErrorAction SilentlyContinue }
}
$tunnelOut = Join-Path $logs 'tunnel.out.log'
$tunnelErr = Join-Path $logs 'tunnel.err.log'
Remove-Item $tunnelOut, $tunnelErr, (Join-Path $logs 'public-url.txt') -Force -ErrorAction SilentlyContinue

$tunnel = Start-Process -FilePath $cloudflared `
    -ArgumentList @('tunnel', '--no-autoupdate', '--protocol', 'http2', '--url', "http://127.0.0.1:$Port") `
    -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardOutput $tunnelOut -RedirectStandardError $tunnelErr -PassThru
$tunnel.Id | Set-Content (Join-Path $logs 'tunnel.pid')

$url = $null
$deadline = (Get-Date).AddSeconds($TimeoutSec)
while ((Get-Date) -lt $deadline -and -not $url) {
    Start-Sleep -Milliseconds 500
    if (Test-Path $tunnelErr) {
        $m = Select-String -Path $tunnelErr -Pattern 'https://[a-z0-9-]+\.trycloudflare\.com' -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($m) { $url = [regex]::Match($m.Line, 'https://[a-z0-9-]+\.trycloudflare\.com').Value }
    }
}
if (-not $url) { throw "cloudflared did not report a public URL (see logs\tunnel.err.log)" }
$url | Set-Content (Join-Path $logs 'public-url.txt') -Encoding ascii
Write-Output "PUBLIC: $url  (temporary, best effort; see warning in the script)"
