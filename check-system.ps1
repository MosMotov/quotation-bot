param([switch]$Json)
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) { Write-Error "Missing .venv. Run install-local.ps1 first."; exit 1 }
$env:PYTHONPATH = Join-Path $PSScriptRoot "src"
if ($Json) { & $python -m app.ops.check --json } else { & $python -m app.ops.check }
exit $LASTEXITCODE
