function New-LocalStartupMutex($root) {
    $digest = [Security.Cryptography.SHA256]::Create()
    try {
        $normalized = [IO.Path]::GetFullPath($root).TrimEnd('\').ToLowerInvariant()
        $hash = [BitConverter]::ToString($digest.ComputeHash([Text.Encoding]::UTF8.GetBytes($normalized))).Replace('-', '').ToLowerInvariant()
        return [Threading.Mutex]::new($false, "Local\QuotationStart_$hash")
    } finally { $digest.Dispose() }
}

function Write-LocalSupervisorLog($root, $message) {
    $path = Join-Path $root "data\logs\supervisor.log"
    if ((Test-Path -LiteralPath $path) -and (Get-Item -LiteralPath $path).Length -ge 10MB) {
        Move-Item -LiteralPath $path -Destination "$path.$([datetime]::UtcNow.Ticks).previous"
    }
    $archives = @(Get-ChildItem -LiteralPath (Split-Path $path) -File -Filter "supervisor.log.*.previous" |
        Sort-Object LastWriteTimeUtc -Descending)
    for ($index = 0; $index -lt $archives.Count; $index++) {
        if ($index -ge 5 -or $archives[$index].LastWriteTimeUtc -lt [datetime]::UtcNow.AddDays(-14)) {
            Remove-Item -LiteralPath $archives[$index].FullName -Force
        }
    }
    Add-Content -LiteralPath $path -Encoding UTF8 -Value "$(Get-Date -Format o) $message"
}

function Initialize-LocalLogs($root, $name) {
    if ($name -notmatch '^[a-z0-9-]+$') { throw "Invalid service name." }
    $directory = [IO.Path]::GetFullPath((Join-Path $root "data\logs"))
    New-Item -ItemType Directory -Force -Path $directory | Out-Null
    foreach ($stream in @("out", "err")) {
        $path = Join-Path $directory "$name.$stream.bootstrap.log"
        if (Test-Path -LiteralPath $path) {
            Move-Item -LiteralPath $path -Destination "$path.$([datetime]::UtcNow.Ticks).previous"
        }
        $old = @(Get-ChildItem -LiteralPath $directory -File -Filter "$name.$stream.bootstrap.log.*.previous" |
            Sort-Object LastWriteTimeUtc -Descending)
        for ($index = 0; $index -lt $old.Count; $index++) {
            if ($index -ge 5 -or $old[$index].LastWriteTimeUtc -lt [datetime]::UtcNow.AddDays(-14)) {
                Remove-Item -LiteralPath $old[$index].FullName -Force
            }
        }
    }
}

function Test-ManagedIdentity($entry, $process) {
    return $process -and $process.ExecutablePath -eq $entry.executable -and
        $process.CommandLine -and $process.CommandLine.Contains($entry.expected) -and
        (-not $entry.createdAt -or $process.CreationDate.ToUniversalTime().ToString("o") -eq $entry.createdAt)
}

function Get-ManagedChildren($entry, $processes) {
    $found = @{}
    foreach ($child in $entry.children) {
        $current = $processes | Where-Object { $_.ProcessId -eq $child.pid } | Select-Object -First 1
        if (Test-ManagedIdentity $child $current) { $found[$child.pid] = $child }
    }
    foreach ($child in $processes | Where-Object { $_.ParentProcessId -eq $entry.pid }) {
        if (-not $child.ExecutablePath -or [IO.Path]::GetFileName($child.ExecutablePath) -ne "python.exe" -or
            -not $child.CommandLine -or -not $child.CommandLine.Contains($entry.expected)) { continue }
        # A venv interpreter is spawned immediately; reject descendants of a later reused PID.
        if ($entry.createdAt) {
            $seconds = ($child.CreationDate.ToUniversalTime() - [datetime]::Parse($entry.createdAt).ToUniversalTime()).TotalSeconds
            if ($seconds -lt 0 -or $seconds -gt 30) { continue }
        }
        $found[[int]$child.ProcessId] = [pscustomobject]@{
            name = "$($entry.name)-interpreter"; pid = [int]$child.ProcessId
            executable = $child.ExecutablePath; expected = $entry.expected
            createdAt = $child.CreationDate.ToUniversalTime().ToString("o")
        }
    }
    return @($found.Values | Sort-Object pid)
}

function Stop-ManagedTree($entry) {
    $current = Get-CimInstance Win32_Process -Filter "ProcessId = $($entry.pid)" -ErrorAction SilentlyContinue
    if (Test-ManagedIdentity $entry $current) {
        # Stopping the child interpreter can make its venv parent exit concurrently.
        $previousPreference = $ErrorActionPreference
        try {
            $ErrorActionPreference = 'Continue'
            & taskkill /PID $entry.pid /T /F 2>$null | Out-Null
        } finally { $ErrorActionPreference = $previousPreference }
        Wait-Process -Id $entry.pid -Timeout 5 -ErrorAction SilentlyContinue
        $remaining = Get-CimInstance Win32_Process -Filter "ProcessId = $($entry.pid)" -ErrorAction SilentlyContinue
        if (Test-ManagedIdentity $entry $remaining) { throw "Managed process $($entry.name) did not stop." }
    }
}
