#!/usr/bin/env bash
# Better Me Brain — One-command installer (Docker default for Ubuntu/Cloud/NAS; --native for Mac mini / Ubuntu systemd)
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

MODE="docker"
PROFILE=""
BUILD_LOCAL="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --native) MODE="native"; shift ;;
    --docker) MODE="docker"; shift ;;
    --build) BUILD_LOCAL="true"; shift ;;
    --profile)
      if [[ $# -lt 2 || -z "${2:-}" ]]; then
        echo "Missing value for --profile (expected: easytier|tailscale|caddy|cloudflare|frpc)" >&2
        exit 2
      fi
      PROFILE="$2"
      shift 2
      ;;
    -h|--help)
      echo "Usage: bash deploy/install-brain.sh [--docker | --native] [--build] [--profile easytier|tailscale|caddy|cloudflare|frpc]"
      exit 0
      ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

echo "============================================"
echo "  Better Me Brain · 一键部署引导 (${MODE})"
echo "============================================"

if [[ ! -f .env ]]; then
  cp .env.example .env
  chmod 600 .env || true
  echo "[info] 已从 .env.example 生成初始 .env（稍后可在浏览器 Setup 页可视化配置，无需手改）"
fi
mkdir -p workspace

if [[ "$MODE" == "native" ]]; then
  if ! command -v uv >/dev/null 2>&1; then
    echo "[1/3] 正在安装 uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
  fi
  echo "[2/3] 正在准备 Python 3.12 环境..."
  if [[ "$(uname -s)" == "Linux" ]]; then
    uv sync --extra brain
  else
    uv sync --extra feishu
  fi
  echo "[3/3] 正在注册系统后台服务 (brain)..."
  PYTHONPATH=src .venv/bin/python -m better_me.cli service install brain
  echo ""
  echo "✅ Better Me Brain 原生服务已启动！"
  echo "   查看一次性 setup_token："
  echo "   PYTHONPATH=src .venv/bin/python -m better_me.cli service logs brain --lines 30"
  echo "   然后在浏览器打开：http://127.0.0.1:8790/setup"
  exit 0
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "未检测到 Docker，请先安装 Docker（Ubuntu 可运行 curl -fsSL https://get.docker.com | sh）或改用 --native 原生模式。" >&2
  exit 1
fi

export PUID="${PUID:-$(id -u)}"
export PGID="${PGID:-$(id -g)}"

DOCKER_CMD=(docker)
if ! docker info >/dev/null 2>&1; then
  if command -v sudo >/dev/null 2>&1; then
    echo "[info] 当前用户尚未加入 docker 组，自动切换 sudo 运行（如需免 sudo，后续可执行：sudo usermod -aG docker \"\$USER\" && newgrp docker）"
    DOCKER_CMD=(sudo -E docker)
  else
    echo "当前用户无权访问 /var/run/docker.sock。请执行：sudo usermod -aG docker \"\$USER\" && newgrp docker 后重试。" >&2
    exit 1
  fi
fi

COMPOSE_ARGS=(-f deploy/docker-compose.yml)
if [[ -n "$PROFILE" ]]; then
  case "$PROFILE" in
    easytier)
      : "${EASYTIER_NETWORK_NAME:?使用 --profile easytier 前请先设置环境变量 EASYTIER_NETWORK_NAME}"
      : "${EASYTIER_NETWORK_SECRET:?使用 --profile easytier 前请先设置环境变量 EASYTIER_NETWORK_SECRET}"
      ;;
    tailscale)
      : "${TS_AUTHKEY:?使用 --profile tailscale 前请先设置环境变量 TS_AUTHKEY}"
      ;;
    caddy)
      : "${BRAIN_DOMAIN:?使用 --profile caddy 前请先设置环境变量 BRAIN_DOMAIN (例如 brain.example.com)}"
      ;;
    cloudflare)
      : "${CF_TUNNEL_TOKEN:?使用 --profile cloudflare 前请先设置环境变量 CF_TUNNEL_TOKEN}"
      ;;
    frpc)
      if [[ ! -f deploy/frpc.toml ]]; then
        echo "使用 --profile frpc 前请先复制并配置 deploy/frpc.toml（参考 deploy/frpc.toml.example）。" >&2
        exit 1
      fi
      ;;
    *)
      echo "Unsupported --profile '$PROFILE' (expected: easytier|tailscale|caddy|cloudflare|frpc)" >&2
      exit 2
      ;;
  esac
  COMPOSE_ARGS+=(--profile "$PROFILE")
fi

if [[ "$BUILD_LOCAL" == "true" ]]; then
  echo "[1/2] 正在从本地源码构建并启动 Better Me Brain 容器..."
  "${DOCKER_CMD[@]}" compose "${COMPOSE_ARGS[@]}" up -d --build
else
  echo "[1/2] 正在拉取预构建镜像 (${BETTER_ME_IMAGE:-ghcr.io/dfcv24/better-me-brain:latest}) 并启动 Better Me Brain 容器..."
  "${DOCKER_CMD[@]}" compose "${COMPOSE_ARGS[@]}" pull
  "${DOCKER_CMD[@]}" compose "${COMPOSE_ARGS[@]}" up -d --no-build
fi

echo "[2/2] 等待服务就绪并输出一次性 setup_token..."
sleep 3
"${DOCKER_CMD[@]}" logs better-me-brain 2>&1 | grep -E "Setup UI|SETUP TOKEN" || "${DOCKER_CMD[@]}" logs --tail 20 better-me-brain

echo ""
echo "✅ Better Me Brain 已运行！"
echo "   - 在浏览器打开 http://127.0.0.1:${BRAIN_PORT:-8790}/setup 完成 3 步初始化与 Edge 设备配对。"
echo "   - 若使用云端/局域网访问，请在 .env 或环境变量设置 BRAIN_BIND_IP=0.0.0.0 或启用 --profile caddy / easytier / tailscale。"
