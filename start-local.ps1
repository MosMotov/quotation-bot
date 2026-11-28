param([string]$ProjectRoot = $PSScriptRoot)
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "local-process-helpers.ps1")
$root = [IO.Path]::GetFullPath($ProjectRoot).TrimEnd('\')
Set-Location -LiteralPath $root
$startupMutex = New-LocalStartupMutex $root
$acquired = $false
try {
    try { $acquired = $startupMutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $acquired = $true }
    if (-not $acquired) { throw "Another local startup is in progress." }
    $processFile = Join-Path $root "data\local-processes.json"
    if (Test-Path -LiteralPath $processFile) {
        $existing = Get-Content -LiteralPath $processFile -Raw | ConvertFrom-Json
        $processes = @(Get-CimInstance Win32_Process)
        foreach ($entry in $existing) {
            $managed = $processes | Where-Object { $_.ProcessId -eq $entry.pid } | Select-Object -First 1
            if ((Test-ManagedIdentity $entry $managed) -or @(Get-ManagedChildren $entry $processes).Count -gt 0) {
                throw "Local runtime is already running. Stop it before starting again."
            }
        }
        Remove-Item -LiteralPath $processFile -Force
    }

if (-not (Test-Path ".env.local")) {
    throw "Copy .env.local.example to .env.local and point DATABASE_URL at local PostgreSQL."
}

$venvPython = Join-Path $root ".venv\Scripts\python.exe"
if (Test-Path $venvPython) {
    $python = $venvPython
} else {
    throw "Create .venv and install the project before starting the local stack."
}
$env:PYTHONPATH = Join-Path $root "src"
$env:DATABASE_URL = (& $python -c "from app.config import get_settings; print(get_settings().database_url)").Trim()
if ($LASTEXITCODE -ne 0 -or -not $env:DATABASE_URL) {
    throw "DATABASE_URL could not be loaded from .env or .env.local."
}
$env:MOCK_QUOTATION_DB = (& $python -c "from app.config import get_settings; print(get_settings().mock_quotation_db)").Trim()
if ($LASTEXITCODE -ne 0 -or -not $env:MOCK_QUOTATION_DB) { throw "Mock database path could not be loaded." }

$codex = Get-Command codex -ErrorAction SilentlyContinue
if ($codex) {
    $env:CODEX_CLI_PATH = $codex.Source
} else {
    $candidate = Join-Path $env:LOCALAPPDATA "Programs\OpenAI\Codex\bin\codex.exe"
    if (Test-Path $candidate) {
        $env:CODEX_CLI_PATH = $candidate
    } else {
        throw "Codex CLI was not found. Set CODEX_CLI_PATH in .env.local."
    }
}

$docker = Get-Command docker -ErrorAction SilentlyContinue
if ($docker) {
    $dockerServices = & docker compose --profile telegram --profile gmail ps -q app mock-quotation job-worker telegram-worker gmail-worker 2>$null
    if ($LASTEXITCODE -eq 0 -and $dockerServices) {
        throw "Docker app or workers are still running. Stop them before starting the local stack."
    }
}

$appPort = [int](& $python -c "from app.config import get_settings; print(get_settings().app_local_port)")
$mockPort = [int](& $python -c "from app.config import get_settings; print(get_settings().mock_local_port)")
if ($LASTEXITCODE -ne 0 -or $appPort -eq $mockPort) { throw "Invalid app or mock port." }
foreach ($port in @($appPort, $mockPort)) {
    if (Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue) {
        throw "Port $port is already in use. Stop the existing service before starting the local stack."
    }
}

New-Item -ItemType Directory -Force -Path "data\logs", "data\telegram" | Out-Null
& $python -m alembic upgrade head
if ($LASTEXITCODE -ne 0) { throw "Database migrations failed. Check local PostgreSQL and DATABASE_URL." }
if (-not (Test-Path -LiteralPath "data\installed-profile")) {
    & $python -m app.seed
    if ($LASTEXITCODE -ne 0) { throw "Demo data seeding failed." }
} elseif (Test-Path -LiteralPath "secrets\team-install.json") {
    & $python scripts/install_profile.py team
    if ($LASTEXITCODE -ne 0) { throw "Telegram team setup failed." }
}

$entries = @(
    @{ name = "mock-quotation"; args = @("-m", "uvicorn", "mock_quotation.main:app", "--host", "127.0.0.1", "--port", "$mockPort") },
    @{ name = "app"; args = @("-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "$appPort") },
    @{ name = "job-worker"; args = @("-m", "app.jobs.worker", "--lane", "interactive") },
    @{ name = "research-worker"; args = @("-m", "app.jobs.worker", "--lane", "background") },
    @{ name = "catalogue-worker"; args = @("-m", "app.jobs.worker", "--lane", "catalogue") },
    @{ name = "telegram-worker"; args = @("-m", "app.telegram.worker") }
)
$started = @()
$mobileFlag = Join-Path $root "data\mobile-enabled"
$mobileExe = Join-Path $root "data\tools\cloudflared.exe"
if (Test-Path -LiteralPath $mobileFlag) {
    if (-not (Test-Path -LiteralPath $mobileExe)) { throw "Missing data/tools/cloudflared.exe" }
    $entries += @{ name = "mobile-tunnel"; executable = $mobileExe; args = @("tunnel", "--no-autoupdate", "--protocol", "http2", "--url", "http://127.0.0.1:$appPort") }
    $env:QUOTATION_TUNNEL_LOG = Join-Path $root "data\logs\mobile-tunnel.err.bootstrap.log"
    # Clear the previous address before any worker can deliver a message.
    Initialize-LocalLogs $root "mobile-tunnel"
}
$env:QUOTATION_MANAGED_LOGGING = "1"
$ownsRegistry = $false
try {
    foreach ($entry in $entries) {
        if ($entry.name -ne "mobile-tunnel") { Initialize-LocalLogs $root $entry.name }
        $outLog = Join-Path $root "data\logs\$($entry.name).out.bootstrap.log"
        $errLog = Join-Path $root "data\logs\$($entry.name).err.bootstrap.log"
        $executable = if ($entry.executable) { $entry.executable } else { $python }
        $process = Start-Process -FilePath $executable -ArgumentList $entry.args `
            -WorkingDirectory $root -WindowStyle Hidden `
            -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru
        $started += [pscustomobject]@{
            name = $entry.name
            pid = $process.Id
            executable = $executable
            expected = ($entry.args -join " ")
            args = $entry.args
            createdAt = (Get-CimInstance Win32_Process -Filter "ProcessId = $($process.Id)").CreationDate.ToUniversalTime().ToString("o")
        }
    }
    Start-Sleep -Seconds 2
    $processes = @(Get-CimInstance Win32_Process)
    foreach ($entry in $started) {
        $entry | Add-Member -NotePropertyName children -NotePropertyValue @(Get-ManagedChildren $entry $processes) -Force
        if (-not (Get-Process -Id $entry.pid -ErrorAction SilentlyContinue)) {
            throw "$($entry.name) exited during startup. Inspect data\logs\$($entry.name).err.bootstrap.log and .err.log."
        }
    }
    $started | ConvertTo-Json -Depth 5 | Set-Content -Encoding utf8 "data\local-processes.json"
    $ownsRegistry = $true
    $supervisorScript = Join-Path $root "supervise-local.ps1"
    $powershell = Join-Path $PSHOME "powershell.exe"
    Initialize-LocalLogs $root "supervisor"
    $supervisor = Start-Process -FilePath $powershell -ArgumentList @(
        "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ('"{0}"' -f $supervisorScript)
    ) -WorkingDirectory $root -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $root "data\logs\supervisor.out.bootstrap.log") `
        -RedirectStandardError (Join-Path $root "data\logs\supervisor.err.bootstrap.log")
    $started += [pscustomobject]@{
        name = "supervisor"; pid = $supervisor.Id; executable = $powershell
        expected = "supervise-local.ps1"
        createdAt = (Get-CimInstance Win32_Process -Filter "ProcessId = $($supervisor.Id)").CreationDate.ToUniversalTime().ToString("o")
    }
    $started | ConvertTo-Json -Depth 5 | Set-Content -Encoding utf8 "data\local-processes.json"
    Start-Sleep -Seconds 2
    if (-not (Get-Process -Id $supervisor.Id -ErrorAction SilentlyContinue)) {
        throw "Supervisor exited during startup. Inspect data\logs\supervisor.err.log."
    }
} catch {
    if ($ownsRegistry -and (Test-Path "data\local-processes.json")) {
        & (Join-Path $root "stop-local.ps1")
    }
    foreach ($entry in $started) {
        foreach ($child in @(Get-ManagedChildren $entry @(Get-CimInstance Win32_Process))) { Stop-ManagedTree $child }
        Stop-ManagedTree $entry
    }
    throw
}

Write-Host "Local stack is running. Send /menu in Telegram."
Write-Host "Logs: $root\data\logs"
} finally {
    if ($acquired) { $startupMutex.ReleaseMutex() }
    $startupMutex.Dispose()
}
