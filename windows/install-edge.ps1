# Better Me Edge — Windows 10/11 Zero-Config Installer & Startup Registration
# Run in PowerShell:
#   powershell -ExecutionPolicy Bypass -File windows\install-edge.ps1

$ErrorActionPreference = "Stop"
$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")

Write-Host "============================================" -ForegroundColor Cyan
Write-Host "  Better Me Edge · Windows 安装与开机自启" -ForegroundColor Cyan
Write-Host "============================================" -ForegroundColor Cyan

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "[1/3] 正在安装 uv (Python 环境管理器)..."
    irm https://astral.sh/uv/install.ps1 | iex
    $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
}

Write-Host "[2/3] 正在安装轻量 Better Me Edge 环境..."
Push-Location $RepoRoot
uv sync
Pop-Location

$PythonExe = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $PythonExe)) {
    $PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
}

Write-Host "[3/3] 正在注册当前用户开机自启任务 (BetterMeEdge)..."
$Action = New-ScheduledTaskAction `
    -Execute $PythonExe `
    -Argument "-m better_me_edge.cli ui --port 8791 --no-browser" `
    -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName "BetterMeEdge" -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null

Start-ScheduledTask -TaskName "BetterMeEdge"
Start-Sleep -Seconds 2
Start-Process "http://127.0.0.1:8791"

Write-Host ""
Write-Host "✅ Better Me Edge 已启动并设为开机自启！" -ForegroundColor Green
Write-Host "   请在自动打开的浏览器页面 (http://127.0.0.1:8791) 中粘贴 Brain 配对码完成绑定。"
