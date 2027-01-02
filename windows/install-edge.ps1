# Better Me Edge — Windows 10/11 Native Client Installer & Auto-Start Setup
# Run in PowerShell:
#   powershell -ExecutionPolicy Bypass -File install-edge.ps1

$ErrorActionPreference = "Stop"

Write-Host "===============================================" -ForegroundColor Cyan
Write-Host "  Better Me Edge · Windows 原生桌面客户端安装" -ForegroundColor Cyan
Write-Host "===============================================" -ForegroundColor Cyan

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
            Write-Host "[info] 已将 $DirToAdd 加入当前用户 PATH（可直接运行 better-me-edge mcp）"
        }
    } finally {
        if ($regKey) { $regKey.Close() }
    }
}

function Stop-ExistingEdge {
    try {
        Stop-ScheduledTask -TaskName "BetterMeEdge" -ErrorAction SilentlyContinue | Out-Null
        Unregister-ScheduledTask -TaskName "BetterMeEdge" -Confirm:$false -ErrorAction SilentlyContinue | Out-Null
    } catch {}
    foreach ($procName in @("BetterMeEdge", "better-me-edge")) {
        Get-Process -Name $procName -ErrorAction SilentlyContinue | ForEach-Object {
            try { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue } catch {}
        }
    }
    Start-Sleep -Milliseconds 700
}

function Register-BmProtocol {
    param([Parameter(Mandatory = $true)][string]$GuiExe)
    $base = "HKCU:\Software\Classes\bm"
    New-Item -Path $base -Force | Out-Null
    Set-ItemProperty -Path $base -Name "(default)" -Value "URL:Better Me Pairing Protocol"
    Set-ItemProperty -Path $base -Name "URL Protocol" -Value ""
    New-Item -Path "$base\DefaultIcon" -Force | Out-Null
    Set-ItemProperty -Path "$base\DefaultIcon" -Name "(default)" -Value "`"$GuiExe`",0"
    New-Item -Path "$base\shell\open\command" -Force | Out-Null
    Set-ItemProperty -Path "$base\shell\open\command" -Name "(default)" -Value "`"$GuiExe`" `"%1`""
}

function New-StartMenuShortcut {
    param([Parameter(Mandatory = $true)][string]$GuiExe, [Parameter(Mandatory = $true)][string]$WorkDir)
    try {
        $programs = [Environment]::GetFolderPath("Programs")
        $shortcutPath = Join-Path $programs "Better Me Edge.lnk"
        $shell = New-Object -ComObject WScript.Shell
        $sc = $shell.CreateShortcut($shortcutPath)
        $sc.TargetPath = $GuiExe
        $sc.WorkingDirectory = $WorkDir
        $sc.Description = "Better Me Edge — Native Windows Companion"
        $sc.Save()
    } catch {
        Write-Host "[warn] 创建开始菜单快捷方式失败（不影响运行）：$_" -ForegroundColor Yellow
    }
}

$BundledGuiExe = Join-Path $PSScriptRoot "BetterMeEdge.exe"
$BundledCliExe = Join-Path $PSScriptRoot "better-me-edge.exe"

if (-not (Test-Path $BundledGuiExe) -or -not (Test-Path $BundledCliExe)) {
    throw "未找到 BetterMeEdge.exe 或 better-me-edge.exe。请确保完整解压 Windows 发布包后再运行。"
}

$InstallDir = Join-Path $env:LOCALAPPDATA "BetterMeEdge"
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
Stop-ExistingEdge

Write-Host "[1/3] 正在安装原生桌面客户端与无头核心到 $InstallDir ..."
Copy-Item -Force $BundledGuiExe (Join-Path $InstallDir "BetterMeEdge.exe")
Copy-Item -Force $BundledCliExe (Join-Path $InstallDir "better-me-edge.exe")

# Copy any companion runtime DLLs if built non-single-file
Get-ChildItem -Path $PSScriptRoot -Filter "*.dll" -ErrorAction SilentlyContinue | ForEach-Object {
    Copy-Item -Force $_.FullName (Join-Path $InstallDir $_.Name)
}

$TargetGui = Join-Path $InstallDir "BetterMeEdge.exe"

Write-Host "[2/3] 正在配置用户 PATH、bm:// 配对协议与开机自启..."
Add-UserPathSafely -DirToAdd $InstallDir
Register-BmProtocol -GuiExe $TargetGui
New-StartMenuShortcut -GuiExe $TargetGui -WorkDir $InstallDir

$RunKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
Set-ItemProperty -Path $RunKey -Name "BetterMeEdge" -Value "`"$TargetGui`" --minimized"

Write-Host "[3/3] 正在启动 Better Me Edge 原生客户端..."
Start-Process -FilePath $TargetGui -WorkingDirectory $InstallDir

Write-Host ""
Write-Host "✅ Better Me Edge Windows 原生客户端已安装并启动！" -ForegroundColor Green
Write-Host "   - 系统托盘常驻、无浏览器网页弹窗、支持原生交互通知与 bm:// 配对链接"
Write-Host "   - CLI / MCP 可在终端直接使用：better-me-edge mcp"
