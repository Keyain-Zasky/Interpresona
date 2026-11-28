param(
    [Parameter(Mandatory = $true)]
    [string]$Backup
)

$ErrorActionPreference = 'Stop'
$script = Join-Path $PSScriptRoot 'tools/restore_release.py'
if (Get-Command py.exe -ErrorAction SilentlyContinue) {
    & py.exe -3 $script $Backup
} else {
    & python.exe $script $Backup
}
exit $LASTEXITCODE
