# Creates (or reuses) the Voice Room web service on Render via the Render REST API
# and waits for the first deploy to go live. No dashboard clicks needed.
#
# The API key is read from RENDER_API_KEY (or -Token) and is never written to disk.
# Free plan, Docker runtime, Frankfurt region, HTTPS/WSS terminated by Render.
#
# Usage:
#   $env:RENDER_API_KEY = 'rnd_...'
#   powershell -ExecutionPolicy Bypass -File deploy\render-deploy.ps1 -RepoUrl https://github.com/<user>/voice-room

param(
    [string]$Token = $env:RENDER_API_KEY,
    [Parameter(Mandatory = $true)][string]$RepoUrl,
    [string]$Name = 'voice-room',
    [string]$Branch = 'main',
    [string]$Region = 'frankfurt',
    [string]$OwnerId = '',
    [int]$TimeoutSec = 900,
    [int]$PollSeconds = 6,
    [string]$ApiBase = 'https://api.render.com/v1'
)

$ErrorActionPreference = 'Stop'
if (-not $Token) { throw 'RENDER_API_KEY is not set. Create a Render API key in the dashboard (Account Settings > API Keys) and pass it via $env:RENDER_API_KEY.' }

$headers = @{
    Authorization = "Bearer $Token"
    Accept        = 'application/json'
    'User-Agent'  = 'voice-room-deployer'
}
$api = $ApiBase.TrimEnd('/')

function Invoke-Render {
    param([string]$Method, [string]$Path, $Body = $null)
    $params = @{
        Method          = $Method
        Uri             = "$api$Path"
        Headers         = $headers
        UseBasicParsing = $true
        TimeoutSec      = 60
    }
    if ($null -ne $Body) {
        $params.ContentType = 'application/json; charset=utf-8'
        $params.Body = [Text.Encoding]::UTF8.GetBytes(($Body | ConvertTo-Json -Depth 20 -Compress))
    }
    Invoke-RestMethod @params
}

function Get-StatusCode($err) {
    try { return [int]$err.Exception.Response.StatusCode } catch { return 0 }
}

# 1) Workspace (owner) id.
if (-not $OwnerId) {
    $owners = @(Invoke-Render GET '/owners?limit=20')
    if ($owners.Count -eq 0) { throw 'No Render workspace found for this API key.' }
    $OwnerId = $owners[0].owner.id
    Write-Output "Render workspace: $($owners[0].owner.name) ($OwnerId)"
}

# 2) Reuse an existing service with the same name, otherwise create it.
$existing = $null
$services = @(Invoke-Render GET '/services?limit=100')
foreach ($s in $services) {
    if ($s.service.name -eq $Name) { $existing = $s.service; break }
}

if ($existing) {
    $svc = $existing
    Write-Output "Service already exists: $($svc.id)"
    $deploy = Invoke-Render POST "/services/$($svc.id)/deploys" @{ clearCache = 'do_not_clear' }
    $deployId = $deploy.id
} else {
    Write-Output "Creating web service '$Name' (Docker, free, $Region)..."
    $body = @{
        type              = 'web_service'
        name              = $Name
        ownerId           = $OwnerId
        repo              = $RepoUrl
        branch            = $Branch
        autoDeployTrigger = 'commit'
        serviceDetails    = @{
            runtime         = 'docker'
            plan            = 'free'
            region          = $Region
            healthCheckPath = '/healthz'
            envSpecificDetails = @{
                dockerCommand  = ''
                dockerContext  = './'
                dockerfilePath = './Dockerfile'
            }
        }
    }
    $created = Invoke-Render POST '/services' $body
    $svc = $created.service
    $deployId = $created.deployId
    if (-not $deployId) {
        $deploys = @(Invoke-Render GET "/services/$($svc.id)/deploys?limit=1")
        if ($deploys.Count -gt 0) { $deployId = $deploys[0].deploy.id }
    }
}

$url = $null
try { $url = $svc.serviceDetails.url } catch { }
Write-Output "Service id: $($svc.id)"
Write-Output "Dashboard : $($svc.dashboardUrl)"
if ($url) { Write-Output "URL       : $url" }
Write-Output "Deploy id : $deployId"

# 3) Wait for the deploy to finish.
$terminalOk = @('live')
$terminalBad = @('build_failed', 'update_failed', 'canceled', 'pre_deploy_failed', 'deactivated')
$deadline = (Get-Date).AddSeconds($TimeoutSec)
$lastStatus = ''
while ((Get-Date) -lt $deadline) {
    if ($deployId) {
        try {
            $d = Invoke-Render GET "/services/$($svc.id)/deploys/$deployId"
            $status = $d.status
        } catch { $status = $lastStatus }
    } else {
        $latest = @(Invoke-Render GET "/services/$($svc.id)/deploys?limit=1")
        if ($latest.Count -eq 0) { $status = 'created' }
        else { $status = $latest[0].deploy.status; $deployId = $latest[0].deploy.id }
    }
    if ($status -ne $lastStatus) {
        Write-Output ("[{0:HH:mm:ss}] deploy status: {1}" -f (Get-Date), $status)
        $lastStatus = $status
    }
    if ($terminalOk -contains $status) { break }
    if ($terminalBad -contains $status) {
        throw "Deploy ended with status '$status'. Open the dashboard for logs: $($svc.dashboardUrl)"
    }
    Start-Sleep -Seconds $PollSeconds
}
if ($terminalOk -notcontains $lastStatus) {
    throw "Timed out waiting for deploy (last status: $lastStatus). Dashboard: $($svc.dashboardUrl)"
}

# 4) Read the final URL.
try {
    $fresh = Invoke-Render GET "/services/$($svc.id)"
    if (-not $url) { $url = $fresh.serviceDetails.url }
} catch { }
if (-not $url) { $url = "https://$Name.onrender.com" }
Write-Output "LIVE: $url"
Write-Output "Next: python tests/verify_public.py $url"
