param([string]$BackupRoot = (Join-Path $env:LOCALAPPDATA "Quotation\Backups"))
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "local-process-helpers.ps1")
Set-Location -LiteralPath $PSScriptRoot
$mutex = New-LocalStartupMutex $PSScriptRoot
$acquired = $false
$wasRunning = $false
try {
    try { $acquired = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $acquired = $true }
    if (-not $acquired) { throw "Another startup or backup is in progress." }
    $registry = Join-Path $PSScriptRoot "data\local-processes.json"
    if (Test-Path -LiteralPath $registry) {
        $entries = Get-Content -LiteralPath $registry -Raw | ConvertFrom-Json
        $processes = @(Get-CimInstance Win32_Process)
        foreach ($entry in $entries) {
            $process = $processes | Where-Object { $_.ProcessId -eq $entry.pid } | Select-Object -First 1
            if ((Test-ManagedIdentity $entry $process) -or @(Get-ManagedChildren $entry $processes).Count -gt 0) { $wasRunning = $true }
        }
        & (Join-Path $PSScriptRoot "stop-local.ps1")
        if ($LASTEXITCODE -ne 0) { throw "Could not stop Windows services before backup." }
    }
    $env:PYTHONPATH = Join-Path $PSScriptRoot "src"
    & (Join-Path $PSScriptRoot ".venv\Scripts\python.exe") -m app.ops.backup backup --destination $BackupRoot
    if ($LASTEXITCODE -ne 0) { throw "Backup did not complete. Partial backups are never reported as successful." }
} finally {
    if ($acquired) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
    if ($wasRunning) {
        & (Join-Path $PSScriptRoot "start-local.ps1")
        if ($LASTEXITCODE -ne 0) { throw "Backup finished or failed, but Windows services could not restart. Run start-local.ps1." }
    }
}
