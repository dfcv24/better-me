# Better Me Edge — Windows 10/11 Zero-Config Installer & Startup Registration
# Run in PowerShell:
#   powershell -ExecutionPolicy Bypass -File windows\install-edge.ps1

$ErrorActionPreference = "Stop"

Write-Host "============================================" -ForegroundColor Cyan
Write-Host "  Better Me Edge · Windows 安装与开机自启" -ForegroundColor Cyan
Write-Host "============================================" -ForegroundColor Cyan

function Add-UserPathSafely {
    param([Parameter(Mandatory = $true)][string]$DirToAdd)
    $normTarget = $DirToAdd.Trim().Trim('"').TrimEnd('\').ToLowerInvariant()
    $regKey = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey("Environment", $true)
    try {
        $rawPath = [string]$regKey.GetValue("Path", "", [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        $parts = @()
        $alreadyPresent = $false
        foreach ($entry in ($rawPath -split ";")) {
            $clean = $entry.Trim()
            if (-not $clean) { continue }
            $parts += $clean
            if ($clean.Trim('"').TrimEnd('\').ToLowerInvariant() -eq $normTarget) {
                $alreadyPresent = $true
            }
        }
        if (-not $alreadyPresent) {
            $parts += $DirToAdd
            $newRaw = ($parts -join ";")
            $regKey.SetValue("Path", $newRaw, [Microsoft.Win32.RegistryValueKind]::ExpandString)
            $env:Path = "$env:Path;$DirToAdd"
            Write-Host "[info] 已将 $DirToAdd 加入当前用户 PATH（重开终端/编辑器后可直接运行 better-me-edge）"
        }
    } finally {
        if ($regKey) { $regKey.Close() }
    }
}

function Stop-ExistingEdge {
    param([string]$ExePath)
    try {
        Stop-ScheduledTask -TaskName "BetterMeEdge" -ErrorAction SilentlyContinue | Out-Null
    } catch {}
    if ($ExePath) {
        $normExe = $ExePath.ToLowerInvariant()
        Get-Process -Name "better-me-edge" -ErrorAction SilentlyContinue | ForEach-Object {
            try {
                if (-not $_.Path -or $_.Path.ToLowerInvariant() -eq $normExe) {
                    Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
                }
            } catch {}
        }
        Start-Sleep -Milliseconds 600
    }
}

$BundledExe = Join-Path $PSScriptRoot "better-me-edge.exe"
if (Test-Path $BundledExe) {
    $InstallDir = Join-Path $env:LOCALAPPDATA "BetterMeEdge"
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    $TargetExe = Join-Path $InstallDir "better-me-edge.exe"
    Stop-ExistingEdge -ExePath $TargetExe
    Write-Host "[1/2] 正在安装独立可执行程序到 $TargetExe ..."
    Copy-Item -Force $BundledExe $TargetExe

    Add-UserPathSafely -DirToAdd $InstallDir

    $TaskExe = $TargetExe
    $TaskArgs = "ui --port 8791 --no-browser"
    $WorkDir = $InstallDir
} else {
    $RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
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
    try {
        & uv sync
        if ($LASTEXITCODE -ne 0) {
            throw "uv sync 失败（退出码 $LASTEXITCODE），请检查网络与 Python 环境。"
        }
    } finally {
        Pop-Location
    }

    $TaskExe = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
    if (-not (Test-Path $TaskExe)) {
        $TaskExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    }
    if (-not (Test-Path $TaskExe)) {
        throw "未找到 $TaskExe，环境初始化未完成。"
    }
    $TaskArgs = "-m better_me_edge.cli ui --port 8791 --no-browser"
    $WorkDir = $RepoRoot
}

$QuotedTaskExe = if ($TaskExe -match '\s') { "`"$TaskExe`"" } else { $TaskExe }
$UserAccount = if ($env:USERDOMAIN) { "$env:USERDOMAIN\$env:USERNAME" } else { $env:USERNAME }

Write-Host "正在注册当前用户开机自启 (BetterMeEdge)..."
$RegisteredTask = $false
try {
    $Action = New-ScheduledTaskAction `
        -Execute $QuotedTaskExe `
        -Argument $TaskArgs `
        -WorkingDirectory $WorkDir
    $Trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserAccount
    $Settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
        -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName "BetterMeEdge" -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
    Start-ScheduledTask -TaskName "BetterMeEdge"
    $RegisteredTask = $true
} catch {
    Write-Host "[info] 标准用户无计划任务注册权限，自动回退到当前用户登录自启项 (HKCU\...\Run)..." -ForegroundColor Yellow
}

if (-not $RegisteredTask) {
    $RunKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
    $RunCmd = "$QuotedTaskExe $TaskArgs"
    Set-ItemProperty -Path $RunKey -Name "BetterMeEdge" -Value $RunCmd
    Start-Process -FilePath $TaskExe -ArgumentList $TaskArgs -WorkingDirectory $WorkDir -WindowStyle Hidden
}

Start-Sleep -Seconds 2
Start-Process "http://127.0.0.1:8791"

Write-Host ""
Write-Host "✅ Better Me Edge 已启动并设为开机自启！" -ForegroundColor Green
Write-Host "   请在自动打开的浏览器页面 (http://127.0.0.1:8791) 中粘贴 Brain 配对码完成绑定。"
