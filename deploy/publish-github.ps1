# Publishes this folder's source files to a public GitHub repository using the
# GitHub REST API (no git binary needed). Creates the repository if it does not exist.
#
# The token is read from the GITHUB_TOKEN environment variable (or -Token) and is
# never written to disk. A classic PAT with the "repo" scope is enough.
#
# Usage:
#   $env:GITHUB_TOKEN = 'github_pat_...'
#   powershell -ExecutionPolicy Bypass -File deploy\publish-github.ps1
#   powershell -ExecutionPolicy Bypass -File deploy\publish-github.ps1 -Repo voice-room -Private

param(
    [string]$Token = $env:GITHUB_TOKEN,
    [string]$Repo = 'voice-room',
    [string]$Owner = '',
    [string]$Branch = 'main',
    [string]$Description = 'Voice Room - Persian P2P voice chat server (Python stdlib only, WebRTC)',
    [switch]$Private,
    [string]$CommitMessage = 'Deploy Voice Room',
    [string]$ApiBase = 'https://api.github.com'
)

$ErrorActionPreference = 'Stop'
if (-not $Token) { throw 'GITHUB_TOKEN is not set. Create a GitHub token with repo access and pass it via $env:GITHUB_TOKEN.' }

$root = Split-Path -Parent $PSScriptRoot
$headers = @{
    Authorization          = "Bearer $Token"
    Accept                 = 'application/vnd.github+json'
    'User-Agent'           = 'voice-room-publisher'
    'X-GitHub-Api-Version' = '2022-11-28'
}

function Invoke-GH {
    param([string]$Method, [string]$Path, $Body = $null)
    $params = @{
        Method          = $Method
        Uri             = "$($ApiBase.TrimEnd('/'))$Path"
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

# 1) Who is the token for?
$me = Invoke-GH GET '/user'
if (-not $Owner) { $Owner = $me.login }
Write-Output "GitHub user: $Owner"

# 2) Ensure the repository exists.
$repoExists = $true
try {
    $info = Invoke-GH GET "/repos/$Owner/$Repo"
} catch {
    if ((Get-StatusCode $_) -eq 404) { $repoExists = $false } else { throw }
}

if (-not $repoExists) {
    Write-Output "Creating repository $Owner/$Repo (private=$([bool]$Private))..."
    $null = Invoke-GH POST '/user/repos' @{
        name        = $Repo
        description = $Description
        private     = [bool]$Private
        has_issues  = $true
        has_wiki    = $false
        auto_init   = $false
    }
    $deadline = (Get-Date).AddSeconds(30)
    while ($true) {
        try { $info = Invoke-GH GET "/repos/$Owner/$Repo"; break }
        catch {
            if ((Get-Date) -gt $deadline) { throw }
            Start-Sleep -Milliseconds 800
        }
    }
} else {
    $Branch = $info.default_branch
    Write-Output "Repository exists (default branch: $Branch). Updating files..."
}

# 3) Collect source files (never logs, certs, binaries, caches or secrets).
$excludeDirs = @('logs', 'certs', 'bin', '__pycache__', '.git')
$files = Get-ChildItem -Path $root -Recurse -File -Force | Where-Object {
    $rel = $_.FullName.Substring($root.Length + 1).Replace('\', '/')
    $parts = $rel.Split('/')
    $excluded = $false
    foreach ($p in $parts) { if ($excludeDirs -contains $p) { $excluded = $true } }
    (-not $excluded) -and ($rel -notmatch '\.(pyc|log|pid)$') -and ($rel -notmatch '(^|/)\.env$')
}
Write-Output ("Uploading {0} files..." -f @($files).Count)

# 4) Current branch tip (if any).
$parentSha = $null
$baseTree = $null
try {
    $ref = Invoke-GH GET "/repos/$Owner/$Repo/git/ref/heads/$Branch"
    $parentSha = $ref.object.sha
    $commit = Invoke-GH GET "/repos/$Owner/$Repo/git/commits/$parentSha"
    $baseTree = $commit.tree.sha
} catch {
    $code = Get-StatusCode $_
    if ($code -ne 409 -and $code -ne 404) { throw }
}

# Git Data API cannot create blobs in a completely empty repository; seed the
# first commit through the Contents API, then build the full tree on top of it.
if (-not $parentSha) {
    Write-Output 'Repository is empty; creating the initial commit...'
    $seed = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("# Voice Room`n"))
    $null = Invoke-GH PUT "/repos/$Owner/$Repo/contents/README.md" @{ message = 'Initial commit'; content = $seed }
    $info = Invoke-GH GET "/repos/$Owner/$Repo"
    if ($info.default_branch) { $Branch = $info.default_branch }
    $ref = Invoke-GH GET "/repos/$Owner/$Repo/git/ref/heads/$Branch"
    $parentSha = $ref.object.sha
    $commit = Invoke-GH GET "/repos/$Owner/$Repo/git/commits/$parentSha"
    $baseTree = $commit.tree.sha
}

# 5) Blobs + tree + commit (one atomic commit for all files).
$entries = @()
foreach ($f in $files) {
    $rel = $f.FullName.Substring($root.Length + 1).Replace('\', '/')
    $b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($f.FullName))
    $blob = Invoke-GH POST "/repos/$Owner/$Repo/git/blobs" @{ content = $b64; encoding = 'base64' }
    $entries += @{ path = $rel; mode = '100644'; type = 'blob'; sha = $blob.sha }
}

$treeBody = @{ tree = $entries }
if ($baseTree) { $treeBody.base_tree = $baseTree }
$tree = Invoke-GH POST "/repos/$Owner/$Repo/git/trees" $treeBody

$commitBody = @{ message = $CommitMessage; tree = $tree.sha }
if ($parentSha) { $commitBody.parents = @($parentSha) }
$newCommit = Invoke-GH POST "/repos/$Owner/$Repo/git/commits" $commitBody

if ($parentSha) {
    $null = Invoke-GH PATCH "/repos/$Owner/$Repo/git/refs/heads/$Branch" @{ sha = $newCommit.sha; force = $true }
} else {
    $null = Invoke-GH POST "/repos/$Owner/$Repo/git/refs" @{ ref = "refs/heads/$Branch"; sha = $newCommit.sha }
}

$url = "https://github.com/$Owner/$Repo"
Write-Output "Published: $url (branch $Branch, commit $($newCommit.sha))"
Write-Output "Render Blueprint link: https://render.com/deploy?repo=$url"
