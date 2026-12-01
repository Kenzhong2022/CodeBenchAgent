@echo off
rem Double-click launcher for the CodeBenchAgent backend (delegates to start.ps1)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1"
pause
