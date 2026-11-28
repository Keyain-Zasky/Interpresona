param(
    [Parameter(Mandatory = $true)]
    [string]$GameRoot,
    [switch]$Verifica
)

$ErrorActionPreference = 'Stop'
$arguments = @(
    (Join-Path $PSScriptRoot 'tools/install_verified_candidate.py'),
    (Join-Path $PSScriptRoot 'Interpresona-R1111-2026.11.03-exd-release.zip'),
    '--game-root', $GameRoot, '--build', '2026.11.03.0000.0000',
    '--castbar-axis', '--level-glyph',
    (Join-Path $PSScriptRoot 'ffxiv-r1111-glifo-livello-axis-20261128.zip')
)
if ($Verifica) {
    $arguments += '--preflight-only'
}

if (Get-Command py.exe -ErrorAction SilentlyContinue) {
    & py.exe -3 @arguments
} else {
    & python.exe @arguments
}
exit $LASTEXITCODE
