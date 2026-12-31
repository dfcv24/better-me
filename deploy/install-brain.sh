#!/usr/bin/env bash
# Better Me Brain — One-command installer & zero-Web-init pairing generator.
#
# Scenarios:
#   1. No domain / China cloud / Home Ubuntu (recommended):
#      EASYTIER_NETWORK_NAME=mybm EASYTIER_NETWORK_SECRET=strongpass bash deploy/install-brain.sh --profile easytier
#   2. Cloud VM with your own domain (auto HTTPS):
#      BRAIN_DOMAIN=brain.example.com bash deploy/install-brain.sh --profile caddy
#   3. Overseas Cloud VM with NO domain (free sslip.io + auto HTTPS):
#      bash deploy/install-brain.sh --auto-https
#   4. Local / Trusted LAN:
#      BRAIN_BIND_IP=0.0.0.0 bash deploy/install-brain.sh
#   5. Native Mac mini / Ubuntu systemd:
#      bash deploy/install-brain.sh --native
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT_DIR"

MODE="docker"
PROFILE=""
BUILD_LOCAL="false"
AUTO_HTTPS="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --native) MODE="native"; shift ;;
    --docker) MODE="docker"; shift ;;
    --build) BUILD_LOCAL="true"; shift ;;
    --auto-https) AUTO_HTTPS="true"; PROFILE="caddy"; shift ;;
    --profile)
      if [[ $# -lt 2 || -z "${2:-}" ]]; then
        echo "Missing value for --profile (expected: easytier|tailscale|caddy|cloudflare|frpc)" >&2
        exit 2
      fi
      PROFILE="$2"
      shift 2
      ;;
    -h|--help)
      echo "Usage: bash deploy/install-brain.sh [--docker | --native] [--build] [--auto-https] [--profile easytier|tailscale|caddy|cloudflare|frpc]"
      exit 0
      ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

echo "============================================"
echo "  Better Me Brain · 一键部署与配对 (${MODE})"
echo "============================================"

if [[ ! -f .env ]]; then
  cp .env.example .env
  chmod 600 .env || true
  echo "[info] 已从 .env.example 生成初始 .env"
fi
mkdir -p workspace

# Optional quick interactive LLM key setup in terminal (skip cleanly on Enter or non-interactive runs)
CURRENT_API_KEY="$(grep -E '^BETTER_ME_API_KEY=' .env 2>/dev/null | head -n1 | cut -d= -f2- || true)"
if [[ -z "$CURRENT_API_KEY" && -t 0 ]]; then
  echo ""
  read -r -p "是否现在填入大模型 API Key（直接回车跳过，稍后可改 .env 或在网页配置）: " INPUT_KEY || true
  if [[ -n "${INPUT_KEY:-}" ]]; then
    read -r -p "模型 Provider [openai_compat/gemini/anthropic，默认 openai_compat]: " INPUT_PROV || true
    read -r -p "模型名 [默认 gpt-4.1 / deepseek-chat / gemini-2.5-pro]: " INPUT_MODEL || true
    read -r -p "Base URL [留空使用默认]: " INPUT_BASE || true
    python3 - "$INPUT_KEY" "${INPUT_PROV:-}" "${INPUT_MODEL:-}" "${INPUT_BASE:-}" <<'PY'
import pathlib, sys
env_p = pathlib.Path(".env")
key, prov, model, base = sys.argv[1:5]
updates = {"BETTER_ME_API_KEY": key.strip()}
if prov.strip(): updates["BETTER_ME_PROVIDER"] = prov.strip()
if model.strip(): updates["BETTER_ME_MODEL"] = model.strip()
if base.strip(): updates["BETTER_ME_BASE_URL"] = base.strip()
lines = env_p.read_text(encoding="utf-8").splitlines()
out = []
for ln in lines:
    s = ln.strip()
    if s and not s.startswith("#") and "=" in s:
        k = s.split("=", 1)[0].strip()
        if k in updates:
            out.append(f"{k}={updates.pop(k)}")
            continue
    out.append(ln)
for k, v in updates.items():
    out.append(f"{k}={v}")
env_p.write_text("\n".join(out) + "\n", encoding="utf-8")
PY
    echo "[info] 已写入 .env"
  fi
fi

# Auto-detect reachable URL for one-shot Edge pairing URI
detect_lan_ip() {
  python3 -c "import socket; s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.connect(('8.8.8.8',80)); print(s.getsockname()[0]); s.close()" 2>/dev/null || echo "127.0.0.1"
}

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
  sleep 2
  B_PORT="${BRAIN_PORT:-8790}"
  PAIR_URL="http://$(detect_lan_ip):${B_PORT}"
  echo ""
  echo "✅ Better Me Brain 原生服务已启动！（无需进网页做二次初始化）"
  echo ""
  echo "👇 直接复制下方配对串，粘贴到 Mac / Windows / Android 的 Better Me Edge："
  PYTHONPATH=src .venv/bin/python -m better_me.cli brain pair --url "$PAIR_URL" || true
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
    echo "[info] 当前用户尚未加入 docker 组，自动切换 sudo 运行（免 sudo 可执行：sudo usermod -aG docker \"\$USER\" && newgrp docker）"
    DOCKER_CMD=(sudo -E docker)
  else
    echo "当前用户无权访问 /var/run/docker.sock。请执行：sudo usermod -aG docker \"\$USER\" && newgrp docker 后重试。" >&2
    exit 1
  fi
fi

# Zero-domain auto-HTTPS via free sslip.io + Caddy Let's Encrypt
if [[ "$AUTO_HTTPS" == "true" && -z "${BRAIN_DOMAIN:-}" ]]; then
  PUB_IP="$(curl -4fsSL --max-time 8 https://api.ipify.org 2>/dev/null || curl -4fsSL --max-time 8 https://ifconfig.me 2>/dev/null || true)"
  if [[ -z "$PUB_IP" ]]; then
    echo "无法自动探测公网 IP，请手动指定 BRAIN_DOMAIN 或改用 --profile easytier / tailscale。" >&2
    exit 1
  fi
  export BRAIN_DOMAIN="${PUB_IP//./-}.sslip.io"
  echo "[info] 已为无域名服务器自动生成免费 HTTPS 域名：https://${BRAIN_DOMAIN}（请确保安全组已放行 80 与 443 端口）"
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
      : "${BRAIN_DOMAIN:?使用 --profile caddy 前请先设置环境变量 BRAIN_DOMAIN (例如 brain.example.com) 或改用 --auto-https}"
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

echo "[2/2] 等待 Brain 就绪并生成一次性 Edge 配对串..."
sleep 3

B_PORT="${BRAIN_PORT:-8790}"
case "$PROFILE" in
  caddy)      PAIR_URL="https://${BRAIN_DOMAIN}" ;;
  easytier)   PAIR_URL="http://${EASYTIER_IP:-10.144.144.10}:${B_PORT}" ;;
  tailscale)  PAIR_URL="http://${TS_HOSTNAME:-better-me-brain}:${B_PORT}" ;;
  *)
    if [[ "${BRAIN_BIND_IP:-127.0.0.1}" == "0.0.0.0" ]]; then
      PAIR_URL="http://$(detect_lan_ip):${B_PORT}"
    else
      PAIR_URL="http://127.0.0.1:${B_PORT}"
    fi
    ;;
esac

echo ""
echo "✅ Better Me Brain 已运行！（无需打开浏览器做二次初始化）"
echo ""
echo "👇 直接复制下方配对串，粘贴到 Mac / Windows / Android 的 Better Me Edge："
"${DOCKER_CMD[@]}" exec better-me-brain better-me brain pair --url "$PAIR_URL" || true

if [[ -n "${SSH_CONNECTION:-}" && -z "$PROFILE" && "${BRAIN_BIND_IP:-127.0.0.1}" == "127.0.0.1" ]]; then
  echo ""
  echo "⚠️  检测到你在远程 SSH 服务器上以默认仅本机模式启动（仅监听 127.0.0.1:${B_PORT}）："
  echo "   - 若无域名/国内未备案（推荐）：EASYTIER_NETWORK_NAME=mybm EASYTIER_NETWORK_SECRET=强密码 bash deploy/install-brain.sh --profile easytier"
  echo "   - 若有域名（自动 HTTPS）：     BRAIN_DOMAIN=brain.你的域名.com bash deploy/install-brain.sh --profile caddy"
  echo "   - 若海外云无域名（免域名HTTPS）：bash deploy/install-brain.sh --auto-https"
  echo "   - 或仅从自己电脑临时转发访问：  ssh -N -L ${B_PORT}:127.0.0.1:${B_PORT} $(whoami)@<云服务器IP>"
else
  echo ""
  echo "（可选）如需用网页可视化管理模型/外部推送 App，可打开：${PAIR_URL}/setup"
fi
