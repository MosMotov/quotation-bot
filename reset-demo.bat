@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"
if /i not "%~1"=="--yes" (
  echo This removes local demo databases and generated files.
  set /p CONFIRM=Type RESET to continue: 
  if /i not "!CONFIRM!"=="RESET" exit /b 1
)
call "%~dp0stop-demo.bat"
if errorlevel 1 exit /b 1
call powershell -NoProfile -Command "$root=[IO.Path]::GetFullPath((Get-Location).Path); $target=[IO.Path]::GetFullPath((Join-Path $root 'data')); if($target.StartsWith($root) -and (Test-Path -LiteralPath $target)){Remove-Item -LiteralPath $target -Recurse -Force}; New-Item -ItemType Directory -Path $target -Force | Out-Null"
if errorlevel 1 exit /b 1
call "%~dp0start-demo.bat"
if errorlevel 1 exit /b 1
echo Demo reset and baseline seed completed.
