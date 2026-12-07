# SPDX-License-Identifier: GPL-3.0-or-later
# Build the plugin from this checkout on this PC and install it into a Mod Organizer 2 mod folder, keeping the
# replaced DLL as a backup. For a game that runs on the same PC as the agent (no SSH test PC). Close Skyrim first:
# a running game holds the DLL. The MCP server reports "plugin DLL is stale" until this has run.
param(
    # The mod folder that holds SKSE\Plugins\SkyrimDevTools.dll, e.g. <MO2>\mods\SkyrimDevTools
    [Parameter(Mandatory)][string]$ModDir,
    [string]$Name = 'local',
    [string]$BackupDir = '',
    [string]$Python = ''
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
if (Get-Process SkyrimSE -ErrorAction SilentlyContinue) { throw 'Skyrim is running: call game_stop first, then run this again.' }
if (-not $Python) { $Python = Join-Path $repo '.venv\Scripts\python.exe' }
$buildId = & $Python (Join-Path $PSScriptRoot 'sync_native.py') $repo $Name
if ($LASTEXITCODE) { throw 'syncing native/ failed' }
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'pc_build_remote.ps1') -Action build -Name $Name
if ($LASTEXITCODE) { throw "build failed (exit $LASTEXITCODE)" }
$dll = Join-Path $env:USERPROFILE ".local\skyrim-devtools\pc-build\$Name\build\SkyrimDevTools.dll"
$dest = Join-Path $ModDir 'SKSE\Plugins\SkyrimDevTools.dll'
New-Item -ItemType Directory -Force (Split-Path -Parent $dest) | Out-Null
if (Test-Path -LiteralPath $dest) {
    if (-not $BackupDir) { $BackupDir = Join-Path $env:USERPROFILE ('.local\skyrim-devtools\dll-backups\' + (Get-Date -Format 'yyyyMMdd-HHmmss')) }
    New-Item -ItemType Directory -Force $BackupDir | Out-Null
    Copy-Item -LiteralPath $dest -Destination (Join-Path $BackupDir 'SkyrimDevTools.dll.old') -Force
    Write-Output "backup: $(Join-Path $BackupDir 'SkyrimDevTools.dll.old')"
}
Copy-Item -LiteralPath $dll -Destination $dest -Force
$hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $dest).Hash
Write-Output "deployed build $buildId to $dest (SHA-256 $hash). Restart the game (game_start) to load it."
