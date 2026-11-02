@echo off
setlocal
cd /d "%~dp0"
if not exist .env copy .env.example .env >nul
if not exist data mkdir data
call docker compose up -d --wait --wait-timeout 120 postgres
if errorlevel 1 exit /b 1
call powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-local.ps1"
if errorlevel 1 exit /b 1
echo Demo is running at http://127.0.0.1:8000/dashboard
