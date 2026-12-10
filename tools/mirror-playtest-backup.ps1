# Restore a playtest folder from a backup. /MIR removes destination files absent in the backup.
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][string]$Source,
    [Parameter(Mandatory)][string]$Destination
)

$ErrorActionPreference = 'Stop'
$sourceDir = Get-Item -LiteralPath $Source
$destinationDir = Get-Item -LiteralPath $Destination
if ($sourceDir -isnot [IO.DirectoryInfo] -or $destinationDir -isnot [IO.DirectoryInfo]) {
    throw 'Source and destination must be existing directories.'
}
if ($destinationDir.Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw 'Destination must be a directory rather than a link or junction.'
}
$sourcePath = $sourceDir.FullName.TrimEnd('\') + '\'
$destinationPath = $destinationDir.FullName.TrimEnd('\') + '\'
if (-not $destinationDir.Parent -or
    $sourcePath.StartsWith($destinationPath, [StringComparison]::OrdinalIgnoreCase) -or
    $destinationPath.StartsWith($sourcePath, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Use separate directories with neither directory inside the other, and a destination below the drive root.'
}
if (-not $PSCmdlet.ShouldProcess($destinationDir.FullName, "Mirror backup from $($sourceDir.FullName)")) { return }

$robocopy = (Get-Command robocopy.exe -CommandType Application).Source
# Collect the whole run before returning output. A caller that takes only the first lines cannot cut the copy short.
# Exit codes 1-7 report copy results, so disable PowerShell's native nonzero-exit handling for this invocation.
$PSNativeCommandUseErrorActionPreference = $false
$ErrorActionPreference = 'Continue'
$output = & $robocopy $sourceDir.FullName $destinationDir.FullName /MIR /XJ /SL /R:1 /W:1 /NP 2>&1
$code = $LASTEXITCODE
if ($code -ge 8) {
    [Console]::Error.WriteLine("robocopy /MIR failed (exit $code).`n$($output -join "`n")")
    exit $code
}
$output
exit 0
