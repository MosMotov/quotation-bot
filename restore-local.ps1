param(
    [Parameter(Mandatory = $true)][string]$BackupPath,
    [Parameter(Mandatory = $true)][string]$Destination,
    [Parameter(Mandatory = $true)][string]$DatabaseName
)
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$env:PYTHONPATH = Join-Path $PSScriptRoot "src"
& (Join-Path $PSScriptRoot ".venv\Scripts\python.exe") -m app.ops.backup restore `
    --backup $BackupPath --destination $Destination --database $DatabaseName
if ($LASTEXITCODE -ne 0) { throw "Restore did not complete. The original database was not replaced." }
