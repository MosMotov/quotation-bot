$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'local-process-helpers.ps1')
$flag = Join-Path $PSScriptRoot 'data\mobile-enabled'
if (Test-Path -LiteralPath $flag) { Remove-Item -LiteralPath $flag }
$services = Join-Path $PSScriptRoot 'data\local-processes.json'
if (Test-Path -LiteralPath $services) {
    foreach ($service in (Get-Content -LiteralPath $services -Raw | ConvertFrom-Json)) {
        if ($service.name -eq 'mobile-tunnel') { Stop-ManagedTree $service }
    }
}
$registry = Join-Path $PSScriptRoot 'data\quick-tunnel-process.json'
if (Test-Path -LiteralPath $registry) {
    $entry = Get-Content -LiteralPath $registry -Raw | ConvertFrom-Json
    Stop-ManagedTree $entry
    Remove-Item -LiteralPath $registry
}
Write-Host 'Mobile tunnel stopped. Local services and password protection are unchanged.'
