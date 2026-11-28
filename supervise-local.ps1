param(
    [string]$ProjectRoot = $PSScriptRoot,
    [ValidateRange(1, 60)][int]$IntervalSeconds = 2,
    [ValidateRange(0, 2147483647)][int]$MaxCycles = 0
)
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "local-process-helpers.ps1")
$root = [IO.Path]::GetFullPath($ProjectRoot)
Set-Location -LiteralPath $root
$processFile = Join-Path $root "data\local-processes.json"
$logFile = Join-Path $root "data\logs\supervisor.log"
$states = @{}
$cycles = 0

function Save-Registry($entries) {
    $temporary = "$processFile.$PID.tmp"
    try {
        ConvertTo-Json -InputObject @($entries) -Depth 5 | Set-Content -Encoding utf8 -LiteralPath $temporary
        [IO.File]::Replace($temporary, $processFile, [NullString]::Value)
    } finally {
        if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary -Force }
    }
}

while ($MaxCycles -eq 0 -or $cycles -lt $MaxCycles) {
    Start-Sleep -Seconds $IntervalSeconds
    if (-not (Test-Path -LiteralPath $processFile)) { break }
    try {
        $entries = Get-Content -LiteralPath $processFile -Raw | ConvertFrom-Json
        $entries = @($entries)
        $processes = @(Get-CimInstance Win32_Process)
        foreach ($entry in $entries) {
            if ($entry.name -eq "supervisor") { continue }
            if ($entry.name -eq "mobile-tunnel" -and -not (Test-Path -LiteralPath (Join-Path $root "data\mobile-enabled"))) { continue }
            if ($entry.name -notmatch '^[a-z0-9-]+$') { throw "Invalid service name in registry." }
            if (-not $states.ContainsKey($entry.name)) {
                $states[$entry.name] = @{ failures = 0; next = [datetime]::MinValue; started = Get-Date }
            }
            $state = $states[$entry.name]
            $process = $processes | Where-Object { $_.ProcessId -eq $entry.pid } | Select-Object -First 1
            $alive = Test-ManagedIdentity $entry $process
            $children = @(Get-ManagedChildren $entry $processes)
            if ($alive) {
                if ((@($entry.children | ForEach-Object { $_.pid }) -join ',') -ne
                    (@($children | ForEach-Object { $_.pid }) -join ',')) {
                    $entry | Add-Member -NotePropertyName children -NotePropertyValue $children -Force
                    Save-Registry $entries
                }
                if (((Get-Date) - $state.started).TotalSeconds -ge 60) { $state.failures = 0 }
                continue
            }
            if ((Get-Date) -lt $state.next) { continue }
            $state.failures = [Math]::Min($state.failures + 1, 6)
            $delay = [Math]::Min(2 * [Math]::Pow(2, $state.failures - 1), 60)
            $state.next = (Get-Date).AddSeconds($delay)
            $started = $null
            try {
                foreach ($child in $children) { Stop-ManagedTree $child }
                $arguments = if ($entry.args) { @($entry.args) } else { @($entry.expected -split ' ') }
                Initialize-LocalLogs $root $entry.name
                $outLog = Join-Path $root "data\logs\$($entry.name).out.bootstrap.log"
                $errLog = Join-Path $root "data\logs\$($entry.name).err.bootstrap.log"
                $started = Start-Process -FilePath $entry.executable -ArgumentList $arguments `
                    -WorkingDirectory $root -WindowStyle Hidden -PassThru `
                    -RedirectStandardOutput $outLog -RedirectStandardError $errLog
                $entry.pid = $started.Id
                $created = Get-CimInstance Win32_Process -Filter "ProcessId = $($started.Id)"
                $entry | Add-Member -NotePropertyName createdAt -NotePropertyValue `
                    $created.CreationDate.ToUniversalTime().ToString("o") -Force
                $entry | Add-Member -NotePropertyName children -NotePropertyValue @() -Force
                Save-Registry $entries
                $state.started = Get-Date
                Write-LocalSupervisorLog $root "Restarted $($entry.name), PID $($entry.pid); backoff $delay seconds."
            } catch {
                if ($started) { & taskkill /PID $started.Id /T /F 2>$null | Out-Null }
                Write-LocalSupervisorLog $root "Restart failed for $($entry.name): $($_.Exception.GetType().Name); retry in $delay seconds."
            }
        }
    } catch {
        Write-LocalSupervisorLog $root "Supervisor check failed: $($_.Exception.GetType().Name)."
    }
    $cycles++
}
