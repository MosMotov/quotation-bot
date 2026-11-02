param([Parameter(Mandatory = $true)][string]$RestoreDirectory)
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$env:PYTHONPATH = Join-Path $PSScriptRoot "src"
& (Join-Path $PSScriptRoot ".venv\Scripts\python.exe") -m app.ops.backup activate --destination $RestoreDirectory
if ($LASTEXITCODE -ne 0) { throw "Recovered database was not activated." }
