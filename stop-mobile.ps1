$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'local-process-helpers.ps1')
$registry = Join-Path $PSScriptRoot 'data\quick-tunnel-process.json'
if (Test-Path -LiteralPath $registry) {
    $entry = Get-Content -LiteralPath $registry -Raw | ConvertFrom-Json
    Stop-ManagedTree $entry
    Remove-Item -LiteralPath $registry
}
Write-Host 'Mobile tunnel stopped. Local services and password protection are unchanged.'
