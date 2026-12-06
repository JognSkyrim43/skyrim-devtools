# Deploy a Guild Overhaul College build from exactly the source checkout's HEAD.
param(
    [Parameter(Mandatory)][string]$Repo,
    [ValidateSet('full', 'release-1')][string]$CollegeProfile = 'release-1'
)

$ErrorActionPreference = 'Stop'
$source = (Resolve-Path -LiteralPath $Repo).Path
$root = & git -C $source rev-parse --show-toplevel
if ($LASTEXITCODE -ne 0) { throw "Not a Git checkout: $source" }
$commit = & git -C $root rev-parse --verify HEAD
if ($LASTEXITCODE -ne 0) { throw "Could not resolve HEAD in $root" }
$config = Join-Path $root 'local.config.json'
if (-not (Test-Path -LiteralPath $config -PathType Leaf)) { throw "Missing $config" }

$tempRoot = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).Path.TrimEnd('\', '/')
$worktree = Join-Path $tempRoot ("guild-deploy-" + [guid]::NewGuid().ToString('N'))
& git -C $root worktree add --detach $worktree $commit
if ($LASTEXITCODE -ne 0) { throw "Could not create the deployment worktree at $worktree" }

try {
    Copy-Item -LiteralPath $config -Destination (Join-Path $worktree 'local.config.json')
    Push-Location -LiteralPath $worktree
    try {
        & powershell -NoProfile -ExecutionPolicy Bypass -File tools\build.ps1 -CollegeProfile $CollegeProfile -Deploy
        if ($LASTEXITCODE -ne 0) { throw "Build or deploy failed for $commit (exit $LASTEXITCODE)" }
    } finally {
        Pop-Location
    }
} finally {
    $resolved = (Resolve-Path -LiteralPath $worktree).Path
    if ((Split-Path -Parent $resolved) -ne $tempRoot -or (Split-Path -Leaf $resolved) -notmatch '^guild-deploy-[0-9a-f]{32}$') {
        throw "Refusing to clean up unexpected worktree path $resolved"
    }
    & git -C $root worktree remove --force $resolved
    if ($LASTEXITCODE -ne 0) { throw "Could not remove deployment worktree $resolved" }
}
Write-Output "Deployed commit $commit ($CollegeProfile)"
