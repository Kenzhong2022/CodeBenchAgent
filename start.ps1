# Quick start for CodeBenchAgent backend (.venv python + main.py)
# Usage:  .\start.ps1      (or double-click start.bat)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# Free port 8000 if a stale instance is still listening (same problem as pid 15104 before)
$conn = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($conn) {
    $procId = $conn.OwningProcess
    Write-Host "[start] Port 8000 in use by PID $procId - stopping stale instance..." -ForegroundColor Yellow
    taskkill /F /PID $procId | Out-Null
}

Write-Host "[start] Launching backend on http://localhost:8000 ..." -ForegroundColor Green
& ".venv\Scripts\python.exe" main.py
