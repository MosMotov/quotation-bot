param(
    [string]$PythonPath = "python",
    [string]$EnvironmentPath = ".venv",
    [switch]$SkipBrowser,
    [switch]$Resume
)
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$target = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot $EnvironmentPath))
if ((Test-Path -LiteralPath $target) -and -not $Resume) { throw "Environment already exists. Choose a new EnvironmentPath; the active .venv is never overwritten." }
$expected = Get-Content runtime-lock.json -Raw | ConvertFrom-Json
$actual = (& $PythonPath -c "import platform; print(platform.python_version())").Trim()
if ($LASTEXITCODE -ne 0 -or $actual -ne $expected.python) { throw "Install Python $($expected.python) (64 bit) and pass its executable with -PythonPath." }
& $PythonPath -c "import platform,sys; sys.exit(0 if platform.system()=='Windows' and platform.architecture()[0]=='64bit' else 1)"
if ($LASTEXITCODE -ne 0) { throw "The pinned environment requires 64-bit Windows." }
& $PythonPath -m venv $target
if ($LASTEXITCODE -ne 0) { throw "Could not create virtual environment." }
$python = Join-Path $target "Scripts\python.exe"
$env:PIP_CONFIG_FILE = "NUL"
Remove-Item Env:PIP_EXTRA_INDEX_URL -ErrorAction SilentlyContinue
foreach ($lock in @("requirements-build.lock", "requirements-windows.lock")) {
    & $python -m pip install --disable-pip-version-check --index-url https://pypi.org/simple --no-deps -r $lock
    if ($LASTEXITCODE -ne 0) { throw "Pinned installation failed for $lock. Existing runtime is unchanged." }
}
& $python -m pip install --disable-pip-version-check --no-deps --no-build-isolation -e .
if ($LASTEXITCODE -ne 0) { throw "Local application installation failed." }
& $python -m pip check
if ($LASTEXITCODE -ne 0) { throw "Installed dependencies are inconsistent." }
if (-not $SkipBrowser) {
    & $python -m playwright install chromium
    if ($LASTEXITCODE -ne 0) { throw "Chromium installation failed." }
}
Write-Host "Pinned environment ready: $target"
