# Adds the Windows Firewall inbound rule that lets phones/other PCs on the same
# Wi-Fi/LAN reach the HTTPS listener (TCP 8443). Needs an elevated PowerShell
# (Administrator) once. Usage:
#   Start-Process powershell -Verb RunAs -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','"<path>\deploy\firewall.ps1"'
# Writes the outcome to logs\firewall.log (and to the console if visible).

param(
    [int]$TlsPort = 8443,
    [string]$RuleName = 'Voice Room (HTTPS 8443)'
)

$root = Split-Path -Parent $PSScriptRoot
$logs = Join-Path $root 'logs'
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$logFile = Join-Path $logs 'firewall.log'

function Done([string]$msg) {
    "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $msg" | Set-Content -Path $logFile -Encoding UTF8
    Write-Output $msg
    exit 0
}

try {
    $existing = Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
    if ($existing) {
        Done "rule already exists: $RuleName (enabled=$($existing.Enabled), profile=$($existing.Profile))"
    }
    New-NetFirewallRule -DisplayName $RuleName -Description 'Voice Room group voice chat (HTTPS/WSS)' `
        -Direction Inbound -Action Allow -Protocol TCP -LocalPort $TlsPort `
        -RemoteAddress LocalSubnet -Profile Any -ErrorAction Stop | Out-Null
    $r = Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
    if ($r) { Done "rule added: $RuleName (port $TlsPort, LocalSubnet, profile Any)" }
    else { Done "ERROR: rule was not created" }
} catch {
    Done "ERROR: $($_.Exception.Message)"
}
