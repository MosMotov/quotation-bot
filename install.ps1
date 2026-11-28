param([switch]$PrepareOnly, [switch]$Standby)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Set-Location -LiteralPath $PSScriptRoot
if (-not [Environment]::Is64BitOperatingSystem) { throw '64-bit Windows is required.' }
if ((Test-Path .env.local) -and -not (Test-Path data/installed-profile)) { throw 'Existing configuration detected. Run this installer from a fresh clone.' }

function Install-Tool($id) {
    & winget install --id $id --exact --source winget --silent --accept-source-agreements --accept-package-agreements
    if ($LASTEXITCODE -notin @(0,-1978335189)) { throw "Windows package installation failed for $id. Re-run install.ps1 after Windows finishes setup." }
    $env:Path += ';' + [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')
}
function Download-Checked($url, $target, $digest) {
    if ((Test-Path $target) -and ((Get-FileHash $target).Hash -eq $digest)) { return }
    & curl.exe --fail --silent --show-error --location --retry 2 --connect-timeout 15 --max-time 180 --output "$target.download" $url
    if ($LASTEXITCODE) { throw 'Could not download the pinned tool.' }
    if ((Get-FileHash "$target.download").Hash -ne $digest) { throw 'Download failed checksum verification.' }
    Move-Item -Force -LiteralPath "$target.download" -Destination $target
}

New-Item -Type Directory -Force data/tools | Out-Null
$pin = (Get-Content runtime-lock.json -Raw | ConvertFrom-Json).python
$python = $null
$pythonHome = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python314\python.exe'
$options = @($pythonHome)
if (Get-Command py -ErrorAction SilentlyContinue) { $options += (& py -3.14 -c 'import sys;print(sys.executable)' 2>$null) }
if (Get-Command python -ErrorAction SilentlyContinue) { $options += (Get-Command python).Source }
foreach ($option in $options) {
    if ($option -and (Test-Path $option) -and $option -notlike '*\WindowsApps\python.exe') {
        if ((& $option -c 'import platform;print(platform.python_version())') -eq $pin) { $python = $option; break }
    }
}
if (-not $python) {
    $setup = "$PSScriptRoot\data\tools\python-installer.exe"
    Invoke-WebRequest -UseBasicParsing -Uri "https://www.python.org/ftp/python/$pin/python-$pin-amd64.exe" -OutFile $setup
    $signature = Get-AuthenticodeSignature $setup
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'Python Software Foundation') { throw 'Python installer signature invalid.' }
    $result = Start-Process $setup -ArgumentList '/quiet InstallAllUsers=0 Include_test=0' -Wait -PassThru -WindowStyle Hidden
    if ($result.ExitCode -ne 0 -or -not (Test-Path $pythonHome)) { throw 'Python installation did not complete.' }
    $python = $pythonHome
}
$venv = "$PSScriptRoot\.venv\Scripts\python.exe"
if (-not (Test-Path data/runtime-installed)) {
    $resume = Test-Path data/installing-runtime
    if (-not $resume -and (Test-Path .venv)) { throw 'This clone already contains a Python environment.' }
    New-Item -Type File -Force data/installing-runtime | Out-Null
    & .\install-local.ps1 -PythonPath $python -Resume:$resume
    New-Item -Type File -Force data/runtime-installed | Out-Null
}
if (-not (Test-Path data/installed-profile)) {
    & $venv -m pip install --disable-pip-version-check --only-binary=:all: --target data/installer-libs PyNaCl==1.6.2 cffi==2.1.1 pycparser==3.12
    if ($LASTEXITCODE) { throw 'Deployment dependencies unavailable.' }
    $env:PYTHONPATH = "$PSScriptRoot\data\installer-libs"
    & $venv scripts/install_profile.py
    if ($LASTEXITCODE) { throw 'GitHub authorization or configuration restore failed.' }
}
Download-Checked 'https://github.com/cloudflare/cloudflared/releases/download/2026.10.7/cloudflared-windows-amd64.exe' 'data/tools/cloudflared.exe' '2493DBC168923BB3E59E5E7716F71DECED92992EEA9ACD6E9D74F84AC7751343'
$ocr = "$env:ProgramFiles\Tesseract-OCR"
if (-not (Test-Path "$ocr\tesseract.exe")) {
    $engine = Get-Command tesseract.exe -ErrorAction SilentlyContinue
    if (-not $engine) { Install-Tool 'UB-Mannheim.TesseractOCR'; $engine = Get-Command tesseract.exe -ErrorAction SilentlyContinue }
    if ($engine) { $ocr = Split-Path $engine.Source }
}
& .\scripts\setup-thai-ocr.ps1 -TesseractDirectory $ocr
$codex = Get-Command codex.exe -ErrorAction SilentlyContinue
$desktopCli = "$env:LOCALAPPDATA\Programs\OpenAI\Codex\bin\codex.exe"
if ($codex) { $cli = $codex.Source }
elseif (Test-Path $desktopCli) { $cli = $desktopCli }
else { Install-Tool 'OpenAI.Codex'; $cli = (Get-Command codex.exe).Source }
& $cli login status
if ($LASTEXITCODE) { throw 'Sign in to Codex as the Windows account that runs the agent, then re-run install.ps1.' }
if ($PrepareOnly) { Write-Host 'Files, tools and deployment profile ready. Services have not started.'; return }
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { Install-Tool 'Docker.DockerDesktop' }
& docker info --format '{{.OSType}}' 2>$null | Out-Null
if ($LASTEXITCODE) {
    Start-Process "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe" -WindowStyle Hidden
    $deadline = (Get-Date).AddMinutes(4)
    do { Start-Sleep 4; & docker info --format '{{.OSType}}' 2>$null | Out-Null } until ($LASTEXITCODE -eq 0 -or (Get-Date) -gt $deadline)
    if ($LASTEXITCODE) { throw 'Docker Desktop is not ready. Complete any Windows virtualization setup or restart and re-run install.ps1.' }
}
. .\local-process-helpers.ps1
$running = $false
if (Test-Path data/local-processes.json) {
    $entry = @(Get-Content data/local-processes.json -Raw | ConvertFrom-Json) | Where-Object name -eq 'app' | Select-Object -First 1
    if ($entry) { $running = Test-ManagedIdentity $entry (Get-CimInstance Win32_Process -Filter "ProcessId = $($entry.pid)") }
}
if (-not $running) {
    & .\start-demo.bat
    if ($LASTEXITCODE) { throw 'Startup failed.' }
}
& docker compose ps
for ($try = 0; $try -lt 12; $try++) {
    $report = (& $venv -m app.ops.check --json) | ConvertFrom-Json
    if ($report.status -eq 'ok') {
        & $venv scripts/install_profile.py verify
        if ($LASTEXITCODE -eq 0) {
            if ($Standby) {
                if (-not (Test-Path data/telegram-standby)) { throw 'This installation is already active.' }
                Write-Host 'Standby installation verified. The existing bot still receives enquiries.'
                return
            }
            & $venv scripts/install_profile.py activate
            if ($LASTEXITCODE) { throw 'Could not activate Telegram on this machine.' }
            Write-Host 'Ready. Open Telegram and send /menu.'
            return
        }
    }
    Start-Sleep 5
}
$report.checks | Where-Object status -ne ok | Format-Table name,status
throw 'Installation health checks did not all pass.'
