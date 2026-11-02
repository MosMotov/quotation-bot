param([string]$ProjectRoot = $PSScriptRoot)
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "local-process-helpers.ps1")
$processFile = Join-Path $ProjectRoot "data\local-processes.json"
if (-not (Test-Path $processFile)) {
    Write-Host "No local process list found."
    exit 0
}

function Stop-ManagedProcess($entry, [switch]$Tree) {
    $children = @(Get-ManagedChildren $entry @(Get-CimInstance Win32_Process))
    foreach ($child in $children) { Stop-ManagedTree $child }
    Stop-ManagedTree $entry
    Write-Host "Stopped $($entry.name)."
}
$entries = Get-Content $processFile -Raw | ConvertFrom-Json
$entries = @($entries)
foreach ($entry in $entries | Where-Object { $_.name -eq "supervisor" }) {
    Stop-ManagedProcess $entry -Tree
    Wait-Process -Id $entry.pid -Timeout 5 -ErrorAction SilentlyContinue
}
# Reload after stopping the supervisor so its most recent replacement PIDs are stopped.
$entries = Get-Content $processFile -Raw | ConvertFrom-Json
$entries = @($entries)
foreach ($entry in $entries | Where-Object { $_.name -ne "supervisor" }) {
    Stop-ManagedProcess $entry -Tree
}
Remove-Item -LiteralPath $processFile -Force
