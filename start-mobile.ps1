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
$stamp = [datetime]::UtcNow.ToString('yyyyMMddHHmmss')
$errLog = Join-Path $PSScriptRoot "data\logs\quick-tunnel-$stamp.err.log"
$outLog = Join-Path $PSScriptRoot "data\logs\quick-tunnel-$stamp.out.log"
$arguments = @('tunnel', '--no-autoupdate', '--url', 'http://127.0.0.1:8000')
$process = Start-Process -FilePath $cloudflared -ArgumentList $arguments -WindowStyle Hidden `
    -WorkingDirectory $PSScriptRoot -RedirectStandardError $errLog -RedirectStandardOutput $outLog -PassThru
$entry = [pscustomobject]@{ name='quick-tunnel'; pid=$process.Id; executable=$cloudflared;
    expected=($arguments -join ' ');
    createdAt=(Get-CimInstance Win32_Process -Filter "ProcessId = $($process.Id)").CreationDate.ToUniversalTime().ToString('o') }
$entry | ConvertTo-Json | Set-Content -LiteralPath $registry -Encoding UTF8
try {
    $url = $null
    for ($attempt=0; $attempt -lt 60; $attempt++) {
        $process.Refresh()
        if ($process.HasExited) { throw "Tunnel exited. Inspect $errLog" }
        $log = Get-Content -LiteralPath $errLog -Raw -ErrorAction SilentlyContinue
        if ($log -match 'https://[a-z0-9-]+\.trycloudflare\.com') { $url=$Matches[0]; break }
        Start-Sleep -Seconds 1
    }
    if (-not $url) { throw 'No Quick Tunnel URL received.' }
    & $python scripts/mobile_access.py url $url
    if ($LASTEXITCODE -ne 0) { throw 'Could not update public URL.' }
    & powershell -NoProfile -ExecutionPolicy Bypass -File .\start-local.ps1
    if ($LASTEXITCODE -ne 0) { throw 'Local startup failed.' }
    Write-Host "Mobile URL: $url/dashboard"
    Write-Host 'If WEB_LOGIN_ENABLED is true, sign-in details are in secrets/mobile-login.json.'
    Write-Host 'Keep this computer and cloudflared running. Re-running this script changes the public URL.'
} catch {
    Stop-ManagedTree $entry
    throw
}
