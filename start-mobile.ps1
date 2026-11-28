$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
. (Join-Path $PSScriptRoot 'local-process-helpers.ps1')
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$cloudflared = Join-Path $PSScriptRoot 'data\tools\cloudflared.exe'
$registry = Join-Path $PSScriptRoot 'data\quick-tunnel-process.json'
if (-not (Test-Path -LiteralPath $cloudflared)) { throw 'cloudflared is missing from data/tools.' }
if (Test-Path -LiteralPath $registry) {
    $old = Get-Content -LiteralPath $registry -Raw | ConvertFrom-Json
    Stop-ManagedTree $old
    Remove-Item -LiteralPath $registry
}
& powershell -NoProfile -ExecutionPolicy Bypass -File .\stop-local.ps1
if ($LASTEXITCODE -ne 0) { throw 'Local services did not stop; tunnel was not opened.' }
& $python scripts/mobile_access.py prepare
if ($LASTEXITCODE -ne 0) { throw 'Password setup failed; tunnel was not opened.' }
New-Item -ItemType File -Force -Path (Join-Path $PSScriptRoot 'data\mobile-enabled') | Out-Null
& powershell -NoProfile -ExecutionPolicy Bypass -File .\start-local.ps1
if ($LASTEXITCODE -ne 0) { throw 'Local startup failed.' }
Write-Host 'Open Telegram and send /menu for current mobile links.'
