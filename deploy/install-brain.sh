#!/usr/bin/env bash
# Better Me Brain — One-command non-interactive installer.
#
# Golden Path:
#   1. Cloud VM (with domain):
#        BRAIN_DOMAIN=brain.example.com bash deploy/install-brain.sh --profile caddy
#   2. Cloud VM (no domain, free auto-HTTPS via sslip.io):
#        bash deploy/install-brain.sh --auto-https
#   3. Home Ubuntu / NAS (no public IP):
#        EASYTIER_NETWORK_NAME=mybm EASYTIER_NETWORK_SECRET=StrongPass bash deploy/install-brain.sh --profile easytier
#   4. Local / Trusted LAN (or behind existing Nginx / reverse proxy):
#        bash deploy/install-brain.sh
#   5. Native Mac mini / Ubuntu systemd (no Docker):
#        bash deploy/install-brain.sh --native
#
# More options (existing Nginx, frp, Tailscale, Cloudflare Tunnel, CLI pairing):
#   see docs/advanced-deploy.md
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
echo "  Better Me Brain · Installer (${MODE})"
echo "============================================"

if [[ ! -f .env ]]; then
  cp .env.example .env
  chmod 600 .env || true
  echo "[info] Created initial .env from .env.example (configure LLM & channels in Web Setup)"
fi
mkdir -p workspace

detect_lan_ip() {
  python3 -c "import socket; s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.connect(('8.8.8.8',80)); print(s.getsockname()[0]); s.close()" 2>/dev/null || echo "127.0.0.1"
}

read_setup_token() {
  # Wait up to 10s for Brain to write setup_token.json (or detect admin_auth.json)
  local mode="${1:-docker}"
  local i=0
  local tok=""
  while [[ $i -lt 10 ]]; do
    if [[ -f workspace/.state/admin_auth.json ]]; then
      echo ""
      return 0
    fi
    if [[ -f workspace/.state/setup_token.json ]]; then
      tok="$(python3 -c 'import json; d=json.load(open("workspace/.state/setup_token.json")); print(d.get("setup_token",""))' 2>/dev/null || true)"
      if [[ -z "$tok" && "$mode" == "docker" ]]; then
        tok="$("${DOCKER_CMD[@]}" exec better-me-brain python3 -c 'import json; d=json.load(open("/workspace/.state/setup_token.json")); print(d.get("setup_token",""))' 2>/dev/null || true)"
      fi
      if [[ -n "$tok" ]]; then
        echo "$tok"
        return 0
      fi
    elif [[ "$mode" == "docker" ]]; then
      # Fallback if host dir permissions hide .state from non-root user
      if "${DOCKER_CMD[@]}" exec better-me-brain test -f /workspace/.state/admin_auth.json 2>/dev/null; then
        echo ""
        return 0
      fi
      tok="$("${DOCKER_CMD[@]}" exec better-me-brain python3 -c 'import json; d=json.load(open("/workspace/.state/setup_token.json")); print(d.get("setup_token",""))' 2>/dev/null || true)"
      if [[ -n "$tok" ]]; then
        echo "$tok"
        return 0
      fi
    fi
    sleep 1
    i=$((i + 1))
  done
  echo ""
}

print_launch_url() {
  local base_url="$1"
  local mode="${2:-docker}"
  local tok
  tok="$(read_setup_token "$mode")"
  echo ""
  echo "✅ Better Me Brain is running!"
  echo ""
  if [[ -n "$tok" ]]; then
    echo "👉 Open this link in your browser to finish the 3-step setup (Password → LLM → Pair Edge):"
    echo "   ${base_url}/setup#token=${tok}"
    echo ""
    echo "   (The one-time token is auto-filled from URL fragment and burned as soon as you set your admin password.)"
  else
    echo "👉 Open Setup & Pairing Dashboard:"
    echo "   ${base_url}/setup"
  fi
}

B_PORT="${BRAIN_PORT:-8790}"

if [[ "$MODE" == "native" ]]; then
  if ! command -v uv >/dev/null 2>&1; then
    echo "[1/3] Installing uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
  fi
  echo "[2/3] Preparing Python 3.12 environment..."
  if [[ "$(uname -s)" == "Linux" ]]; then
    uv sync --extra brain
  else
    uv sync --extra feishu
  fi
  echo "[3/3] Registering background service (brain)..."
  PYTHONPATH=src .venv/bin/python -m better_me.cli service install brain
  NATIVE_HOST="$(grep -E '^BETTER_ME_BRAIN_HOST=' .env 2>/dev/null | tail -n1 | cut -d= -f2- | tr -d "\"'[:space:]" || true)"
  NATIVE_PORT="$(grep -E '^BETTER_ME_BRAIN_PORT=' .env 2>/dev/null | tail -n1 | cut -d= -f2- | tr -d "\"'[:space:]" || true)"
  NATIVE_HOST="${NATIVE_HOST:-127.0.0.1}"
  NATIVE_PORT="${NATIVE_PORT:-${B_PORT}}"
  if [[ "$NATIVE_HOST" == "0.0.0.0" || "$NATIVE_HOST" == "::" ]]; then
    print_launch_url "http://$(detect_lan_ip):${NATIVE_PORT}" "native"
  else
    print_launch_url "http://${NATIVE_HOST}:${NATIVE_PORT}" "native"
  fi
  exit 0
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "Docker not found. Install Docker (curl -fsSL https://get.docker.com | sh) or use --native mode." >&2
  exit 1
fi

export PUID="${PUID:-$(id -u)}"
export PGID="${PGID:-$(id -g)}"

DOCKER_CMD=(docker)
if ! docker info >/dev/null 2>&1; then
  if command -v sudo >/dev/null 2>&1; then
    echo "[info] Current user is not in the docker group; running via sudo (tip: sudo usermod -aG docker \"\$USER\" && newgrp docker)"
    DOCKER_CMD=(sudo -E docker)
  else
    echo "Permission denied on /var/run/docker.sock. Run: sudo usermod -aG docker \"\$USER\" && newgrp docker" >&2
    exit 1
  fi
fi

# Zero-domain auto-HTTPS via free sslip.io + Caddy Let's Encrypt
if [[ "$AUTO_HTTPS" == "true" && -z "${BRAIN_DOMAIN:-}" ]]; then
  PUB_IP="$(curl -4fsSL --max-time 8 https://api.ipify.org 2>/dev/null || curl -4fsSL --max-time 8 https://ifconfig.me 2>/dev/null || true)"
  PUB_IP="$(printf '%s' "$PUB_IP" | tr -d '[:space:]')"
  if [[ ! "$PUB_IP" =~ ^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$ ]]; then
    echo "Could not auto-detect valid public IPv4 (got '${PUB_IP}'). Set BRAIN_DOMAIN manually or use --profile easytier / tailscale." >&2
    exit 1
  fi
  export BRAIN_DOMAIN="${PUB_IP//./-}.sslip.io"
  echo "[info] Auto-generated free HTTPS domain: https://${BRAIN_DOMAIN} (make sure ports 80 & 443 are open)"
fi

COMPOSE_ARGS=(-f deploy/docker-compose.yml)
if [[ -n "$PROFILE" ]]; then
  case "$PROFILE" in
    easytier)
      : "${EASYTIER_NETWORK_NAME:?Set EASYTIER_NETWORK_NAME before using --profile easytier}"
      : "${EASYTIER_NETWORK_SECRET:?Set EASYTIER_NETWORK_SECRET before using --profile easytier}"
      ;;
    tailscale)
      : "${TS_AUTHKEY:?Set TS_AUTHKEY before using --profile tailscale}"
      ;;
    caddy)
      : "${BRAIN_DOMAIN:?Set BRAIN_DOMAIN (e.g. brain.example.com) or use --auto-https}"
      # Fail fast if 80/443 is already occupied by another web server (e.g. existing Nginx)
      CADDY_RUNNING="$("${DOCKER_CMD[@]}" ps --filter 'name=^better-me-caddy$' --filter 'status=running' -q 2>/dev/null || true)"
      if [[ -z "$CADDY_RUNNING" ]]; then
        BUSY_PORTS=""
        if command -v ss >/dev/null 2>&1; then
          for p in 80 443; do
            if ss -H -ltn "sport = :${p}" 2>/dev/null | grep -q .; then
              BUSY_PORTS="${BUSY_PORTS:+${BUSY_PORTS},}${p}"
            fi
          done
        elif command -v python3 >/dev/null 2>&1; then
          BUSY_PORTS="$(python3 - <<'PY' 2>/dev/null || true
import socket
busy = []
for p in (80, 443):
    in_use = False
    for fam, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            s = socket.socket(fam, socket.SOCK_STREAM)
            s.settimeout(0.3)
            try:
                if s.connect_ex((host, p)) == 0:
                    in_use = True
                    break
            finally:
                s.close()
        except OSError:
            pass
    if in_use:
        busy.append(str(p))
print(",".join(busy))
PY
)"
        fi
        if [[ -n "$BUSY_PORTS" ]]; then
          echo "ERROR: Port(s) ${BUSY_PORTS} already in use on this host (likely existing Nginx / Apache / web server)." >&2
          echo "       Do NOT use --profile caddy / --auto-https when 80/443 are already occupied." >&2
          echo "       Instead, run: bash deploy/install-brain.sh" >&2
          echo "       and proxy your existing HTTPS server to http://127.0.0.1:${B_PORT} (see docs/advanced-deploy.md)." >&2
          exit 1
        fi
      fi
      ;;
    cloudflare)
      : "${CF_TUNNEL_TOKEN:?Set CF_TUNNEL_TOKEN before using --profile cloudflare}"
      ;;
    frpc)
      if [[ ! -f deploy/frpc.toml ]]; then
        echo "Copy and configure deploy/frpc.toml first (see deploy/frpc.toml.example)." >&2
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
  echo "[1/2] Building and starting Better Me Brain locally..."
  "${DOCKER_CMD[@]}" compose "${COMPOSE_ARGS[@]}" up -d --build
else
  echo "[1/2] Pulling prebuilt image (${BETTER_ME_IMAGE:-ghcr.io/dfcv24/better-me-brain:latest}) and starting Brain..."
  "${DOCKER_CMD[@]}" compose "${COMPOSE_ARGS[@]}" pull
  "${DOCKER_CMD[@]}" compose "${COMPOSE_ARGS[@]}" up -d --no-build
fi

echo "[2/2] Waiting for Brain Setup UI to come online..."

case "$PROFILE" in
  caddy)      BRAIN_URL="https://${BRAIN_DOMAIN}" ;;
  easytier)   BRAIN_URL="http://${EASYTIER_IP:-10.144.144.10}:8790" ;;
  tailscale)  BRAIN_URL="http://${TS_HOSTNAME:-better-me-brain}:8790" ;;
  *)
    if [[ "${BRAIN_BIND_IP:-127.0.0.1}" == "0.0.0.0" ]]; then
      BRAIN_URL="http://$(detect_lan_ip):${B_PORT}"
    else
      BRAIN_URL="http://127.0.0.1:${B_PORT}"
    fi
    ;;
esac

print_launch_url "$BRAIN_URL" "docker"

if [[ "$PROFILE" == "easytier" ]]; then
  echo ""
  echo "💡 EasyTier reminder: install EasyTier on your laptop/phone and join the SAME network name & secret to open the link above."
elif [[ -n "${SSH_CONNECTION:-}" && -z "$PROFILE" && "${BRAIN_BIND_IP:-127.0.0.1}" == "127.0.0.1" ]]; then
  echo ""
  echo "💡 Running over SSH on loopback 127.0.0.1:${B_PORT}:"
  echo "   - If you already use Nginx/reverse proxy on this host, open https://<your-domain>/setup#token=..."
  echo "   - Or temporarily tunnel from your laptop: ssh -N -L ${B_PORT}:127.0.0.1:${B_PORT} $(whoami)@<server-ip>"
  echo "   - See docs/advanced-deploy.md for Nginx SSE config, frp, Tailscale, and Cloudflare Tunnel."
fi
