# Better Me Edge — Windows 10/11 Zero-Config Installer & Startup Registration
# Run in PowerShell:
#   powershell -ExecutionPolicy Bypass -File windows\install-edge.ps1

$ErrorActionPreference = "Stop"

Write-Host "============================================" -ForegroundColor Cyan
Write-Host "  Better Me Edge · Windows 安装与开机自启" -ForegroundColor Cyan
Write-Host "============================================" -ForegroundColor Cyan

$BundledExe = Join-Path $PSScriptRoot "better-me-edge.exe"
if (Test-Path $BundledExe) {
    $InstallDir = Join-Path $env:LOCALAPPDATA "BetterMeEdge"
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    $TargetExe = Join-Path $InstallDir "better-me-edge.exe"
    Write-Host "[1/2] 正在安装独立可执行程序到 $TargetExe ..."
    Copy-Item -Force $BundledExe $TargetExe

    # Add install directory to user PATH so `better-me-edge mcp` works directly in coding agents
    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if (-not $UserPath) { $UserPath = "" }
    $PathItems = $UserPath -split ";" | Where-Object { $_ -ne "" }
    if ($PathItems -notcontains $InstallDir) {
        $NewUserPath = if ($UserPath) { "$UserPath;$InstallDir" } else { $InstallDir }
        [Environment]::SetEnvironmentVariable("Path", $NewUserPath, "User")
        $env:Path = "$env:Path;$InstallDir"
        Write-Host "[info] 已将 $InstallDir 加入当前用户 PATH（重开终端/编辑器后可直接运行 better-me-edge）"
    }

    $TaskExe = $TargetExe
    $TaskArgs = "ui --port 8791 --no-browser"
    $WorkDir = $InstallDir
} else {
    $RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
    if (-not (Test-Path (Join-Path $RepoRoot "pyproject.toml"))) {
        throw "未找到 better-me-edge.exe 或源代码目录 (pyproject.toml)。请确保完整解压安装包后再运行。"
    }
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Write-Host "[1/3] 正在安装 uv (Python 环境管理器)..."
        irm https://astral.sh/uv/install.ps1 | iex
        $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
    }

    Write-Host "[2/3] 正在安装轻量 Better Me Edge 环境..."
    Push-Location $RepoRoot
    uv sync
    Pop-Location

    $TaskExe = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
    if (-not (Test-Path $TaskExe)) {
        $TaskExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    }
    $TaskArgs = "-m better_me_edge.cli ui --port 8791 --no-browser"
    $WorkDir = $RepoRoot
}

Write-Host "正在注册当前用户开机自启任务 (BetterMeEdge)..."
$Action = New-ScheduledTaskAction `
    -Execute $TaskExe `
    -Argument $TaskArgs `
    -WorkingDirectory $WorkDir
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName "BetterMeEdge" -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null

Start-ScheduledTask -TaskName "BetterMeEdge"
Start-Sleep -Seconds 2
Start-Process "http://127.0.0.1:8791"

Write-Host ""
Write-Host "✅ Better Me Edge 已启动并设为开机自启！" -ForegroundColor Green
Write-Host "   请在自动打开的浏览器页面 (http://127.0.0.1:8791) 中粘贴 Brain 配对码完成绑定。"
