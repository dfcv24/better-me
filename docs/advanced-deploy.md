# Advanced Deployment & Networking Guide

This guide covers custom networking, reverse proxies, self-hosted tunnels, native service installation, headless CLI pairing, and encrypted off-site backups for **Better Me Brain**.

For the standard 3-step installation, see the [README](../README.md) ([简体中文](../README_zh.md)).

---

## 1. Existing Nginx / Reverse Proxy (Bring Your Own HTTPS)

If your server already runs Nginx (or OpenResty / Traefik / cloud load balancer with TLS), start Brain on loopback only:

```bash
bash deploy/install-brain.sh
```

Brain listens on `127.0.0.1:8790`. Proxy your HTTPS domain to it with **SSE buffering disabled** (critical so Edge push notifications on `/v1/stream` arrive in real time):

```nginx
server {
    listen 443 ssl http2;
    server_name brain.example.com;

    ssl_certificate     /path/to/fullchain.pem;
    ssl_certificate_key /path/to/privkey.pem;

    # Allow .bm-bundle migration uploads up to 50 MB
    client_max_body_size 52m;

    location / {
        proxy_pass http://127.0.0.1:8790;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        # Required for /v1/stream SSE live push
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        chunked_transfer_encoding on;
    }
}
```

Then open `https://brain.example.com/setup?token=<setup_token>` in your browser.

---

## 2. Home Host / NAS Behind NAT + `frp` to Your Cloud VPS

If you run Brain on a home Ubuntu PC / Mac mini / NAS and want to expose it through your own cloud VPS via `frp`:

1. Copy the template and fill in your `frps` server address, port, and auth token:
   ```bash
   cp deploy/frpc.toml.example deploy/frpc.toml
   ```
2. Start Brain together with the `frpc` sidecar:
   ```bash
   bash deploy/install-brain.sh --profile frpc
   ```
3. On your VPS, proxy your HTTPS domain to the `frps` local port using the Nginx snippet in Section 1.

> **Seamless Cloud ↔ Home Migration:** Because all memory, SQLite indices, and paired Edge device tokens live inside `workspace/`, migrating Brain from a cloud VM to a home host (or vice versa) requires **zero re-pairing** as long as your domain stays the same:
> 1. Stop Brain on the old host.
> 2. Copy `workspace/` and `.env` to the new host (`rsync -a`).
> 3. Start Brain on the new host and point your reverse proxy / `frp` at it. All existing Mac, Windows, and Android Edge devices reconnect automatically.

---

## 3. Private Mesh VPN: EasyTier vs. Tailscale

Both options let Edge devices reach a home Brain with **no public IP, no domain, and no open router ports**:

- **EasyTier** (great in Mainland China & open-source P2P):
  ```bash
  EASYTIER_NETWORK_NAME=mybm EASYTIER_NETWORK_SECRET=StrongPass \
    bash deploy/install-brain.sh --profile easytier
  ```
  Join the same network name + secret from the EasyTier app on your laptop/phone, then reach Brain at `http://10.144.144.10:8790`.
- **Tailscale** (WireGuard mesh, native apps on macOS / Windows / iOS / Android):
  ```bash
  TS_AUTHKEY=tskey-auth-xxxxx \
    bash deploy/install-brain.sh --profile tailscale
  ```
  Reach Brain at `http://better-me-brain:8790` (or via Tailscale MagicDNS / HTTPS).

---

## 4. Cloudflare Tunnel (Zero Open Ports + Auto HTTPS)

If you manage your domain on Cloudflare DNS and don't want to open ports 80/443:

1. In Cloudflare Zero Trust → Networks → Tunnels, create a tunnel pointing to `http://brain:8790`.
2. Start Brain with the `cloudflare` profile:
   ```bash
   CF_TUNNEL_TOKEN=eyJ... bash deploy/install-brain.sh --profile cloudflare
   ```
3. Open `https://<your-tunnel-hostname>/setup?token=<setup_token>`.

---

## 5. Native Service Installation (No Docker)

Ideal for **Home Mac mini** (uses macOS `launchd` + Apple Vision OCR) or bare-metal **Ubuntu** (uses `systemd --user` + RapidOCR):

```bash
bash deploy/install-brain.sh --native
```

Service management commands (run from the cloned repo directory):
```bash
.venv/bin/better-me service status
.venv/bin/better-me service logs --lines 50
.venv/bin/better-me service restart
.venv/bin/better-me service uninstall
```

---

## 6. Headless CLI Pairing & Device Management

Prefer managing paired devices over SSH instead of the Web UI?

```bash
# Docker:
docker exec better-me-brain better-me brain pair --url https://brain.example.com
docker exec better-me-brain better-me brain devices
docker exec better-me-brain better-me brain revoke <device_id>

# Native (from the cloned repo directory):
.venv/bin/better-me brain pair --url https://brain.example.com
.venv/bin/better-me brain devices
.venv/bin/better-me brain revoke <device_id>
```

> **Note:** `better-me brain pair` works even before `/setup` is initialized (useful for automated or purely headless deployments where you pre-populate `.env`).

---

## 7. Building the Docker Image Locally (Custom Mirror / Air-Gapped)

By default, `deploy/install-brain.sh` pulls the prebuilt multi-arch (`amd64` + `arm64`) image from `ghcr.io/dfcv24/better-me-brain:latest`.

To build locally from source (optionally with a custom base image mirror):

```bash
BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim \
  bash deploy/install-brain.sh --build
```

---

## 8. Encrypted Off-Site Backups (`restic`)

Because `workspace/` is pure files + Git history + SQLite, you can run automated, client-side encrypted backups to any S3/R2/Backblaze/SFTP target using `deploy/backup-workspace.sh`:

```bash
export RESTIC_REPOSITORY="s3:s3.amazonaws.com/my-better-me-backup"
export RESTIC_PASSWORD="strong-encryption-passphrase"
export AWS_ACCESS_KEY_ID="..."
export AWS_SECRET_ACCESS_KEY="..."

bash deploy/backup-workspace.sh
```

Add it to `crontab -e` (e.g. daily at 03:30) for zero-maintenance disaster recovery.
