# Stops the Voice Room server, its watchdog and any optional tunnel started by
# deploy\start.ps1. Usage:  powershell -ExecutionPolicy Bypass -File deploy\stop.ps1
$root = Split-Path -Parent $PSScriptRoot
$logs = Join-Path $root 'logs'

foreach ($name in 'watchdog.pid', 'tunnel.pid', 'tmle.pid', 'server.pid') {
    $file = Join-Path $logs $name
    if (Test-Path $file) {
        $oldPid = (Get-Content $file -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($oldPid -match '^\d+$') {
            Stop-Process -Id ([int]$oldPid) -Force -ErrorAction SilentlyContinue
            Write-Output "stopped pid $oldPid ($name)"
        }
        Remove-Item $file -Force -ErrorAction SilentlyContinue
    }
}
Write-Output "voice-room stopped"
