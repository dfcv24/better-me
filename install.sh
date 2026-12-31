#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT_DIR"

echo "============================================"
echo "  Better Me · macOS 一键安装与配置向导"
echo "============================================"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "当前一键安装脚本仅支持 macOS（Linux/其他系统请运行 uv sync 后使用 CLI）。"
  exit 1
fi

if [[ "$(id -u)" -eq 0 ]]; then
  echo "请勿使用 sudo 运行 install.sh（macOS LaunchAgent 必须以当前桌面登录用户身份注册）。"
  exit 1
fi

if ! xcode-select -p >/dev/null 2>&1; then
  echo "未检测到 Xcode Command Line Tools，正在触发安装弹窗..."
  xcode-select --install || true
  echo "请等待系统命令行工具安装完成后，重新运行：bash install.sh"
  exit 1
fi

if ! command -v uv >/dev/null 2>&1; then
  if [[ -x "$HOME/.local/bin/uv" ]]; then
    export PATH="$HOME/.local/bin:$PATH"
  else
    echo "[1/4] 正在安装 uv（Python 环境管理器）..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
  fi
fi

echo "[2/4] 正在准备 Python 3.12 本地虚拟环境..."
uv sync

echo "[3/4] 正在编译并安装原生菜单栏应用 /Applications/Better Me.app..."
.venv/bin/python macos/build_app.py --install

echo "[4/4] 正在注册开机自启并启动 Better Me..."
PYTHONPATH=src .venv/bin/python -m better_me.cli service install --app

echo ""
echo "✅ Better Me 已安装并启动！"
echo "   - 首次运行会自动弹出配置窗口（若未弹出，请点击顶部菜单栏大脑图标 →「偏好设置与配置向导…」）。"
echo "   - 如需开启「微信本地只读采集」，直接在配置向导「信息源接入」里授予磁盘权限并点「一键配置微信」即可（无需手动操作终端）。"
echo "   - 后续拉取新代码只需执行 git pull，然后点菜单栏「重启后台服务」即可，无需重新安装。"
