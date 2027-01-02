# Better Me

<p align="center">
  <strong>A minimalist, single-tenant, Git-auditable "another you" — 24/7 Brain + lightweight cross-platform Edge companions + read-only MCP.</strong>
</p>

<p align="center">
  <strong>English</strong> · <a href="README_zh.md">简体中文</a> ·
  <a href="docs/04-brain-edge-architecture.md">Architecture</a> ·
  <a href="docs/openapi.yaml">Protocol v1 (OpenAPI)</a> ·
  <a href="SECURITY.md">Security</a> ·
  <a href="CONTRIBUTING.md">Contributing</a>
</p>

---

## Why Better Me?

In the era of desktop coding & productivity agents (Claude Code, Codex, Antigravity, Cursor), your highest-signal thinking is scattered across laptops, agent sessions, and chat apps—while every single tool forgets everything once a session closes or your laptop lid shuts.

Better Me is **not** another bloated "AI assistant with 100 hardcoded skills" or a black-box vector database. Built around **The Bitter Lesson**, it puts only deterministic infrastructure in code and leaves cognition, compression, judgment, and voice to frontier models:

1. **Pure-File, Git-Auditable Memory (`workspace/`)** — Every memory update, compression, and forgotten detail is a plain Markdown/JSONL file committed with Git. Inspect anything with `git diff`; undo anything with `better-me rollback`.
2. **Self-Centric Attention & Reality Calibration** — External noise starts at weight `0`. Instead of summarizing every chat into junk to-dos, Better Me tracks only what shifts *your* commitments, premises, and decisions—and continuously self-calibrates via silent shadow predictions (`prediction_check`), missed-alert audits (`missed_alert`), and real-utterance voice sampling (`sample_my_messages` + `voice_check`).
3. **Single-Tenant 24/7 Brain + Multi-Device Edge + Read-Only MCP** — Run **one** private Brain on your home Ubuntu box, Mac mini, or personal cloud VM. Run ultra-light **Edge** companions on your Mac, Windows PC, and Android phone (with iOS planned) to stream cleaned work context up—and expose your long-term memory back to desktop agents via a zero-dependency **read-only stdio MCP server**.

```text
  [Mac Edge (.dmg)]      [Windows Edge (.zip)]     [Android (.apk) / Shortcuts]
   WeChat · Antigravity   WeChat · Antigravity      SSE Push · Quick Chat
   Codex · Claude · Git   Codex · Claude · Git      Offline Notes · Share Intent
   Native Push · MCP      Native Push · MCP         Protocol v1 HTTP JSON
          │ ▲                    │ ▲                        │ ▲
          └─┼────────────────────┼─┼────────────────────────┼─┘
            │ Outbound HTTPS JSON (Redacted + SQLite Queue) │ Outbound SSE Push & Quick Chat
            ▼                                               │
  ┌─────────────────────────────────────────────────────────┴───────────────────┐
  │                 Better Me Brain (Single-Tenant · 24/7)                      │
  │         Home Ubuntu  │  Home Mac mini  │  Cloud Linux VM (Docker/systemd)   │
  │  · Pure-file workspace/ + Git snapshots + SQLite FTS5 + PeopleGraph         │
  │  · 1M context dual-thread engine + 3-tier voice (silent / pocket / push)    │
  │  · Hard code-level guardrails (sandbox, secret redaction, local_only block) │
  │  · Presence-aware delivery: Official Edge first + optional external apps    │
  └──────────────────────────────┬──────────────────────────────────────────────┘
                                 │ Optional (user's choice, pure outbound)
                                 ▼
              [Telegram · Feishu/Lark · Bark · ntfy · Webhook]
```

---

## Quick Start (3 Steps · Zero Hand-Editing Config)

Zero heavy runtime dependencies. Works with **OpenAI-compatible APIs** (OpenAI, DeepSeek, Qwen, OpenRouter, Ollama, vLLM), **Anthropic**, and **Gemini**.

### Step 1 · Start Your Private Brain

```bash
git clone https://github.com/dfcv24/better-me.git && cd better-me
```

Choose the one command that matches where your Brain runs:

- **Cloud VM (Dedicated VM with free ports 80/443 · Auto HTTPS via Caddy)**
  ```bash
  # With your own domain pointing to this VM:
  BRAIN_DOMAIN=brain.example.com bash deploy/install-brain.sh --profile caddy

  # Or without a domain (free sslip.io auto HTTPS; requires public 80/443 access):
  bash deploy/install-brain.sh --auto-https
  ```
  > *Already running Nginx / another web server on ports 80/443?* Skip `--profile caddy` — just run `bash deploy/install-brain.sh` (binds `127.0.0.1:8790`) and proxy your existing HTTPS domain to it ([Nginx SSE snippet](docs/advanced-deploy.md#1-existing-nginx--reverse-proxy-bring-your-own-https)). *(Note: on Mainland China cloud VMs without ICP filing, public 80/443 is blocked—use EasyTier below instead.)*
- **Home Host / NAS / Local Machine (No Public IP Required)**
  ```bash
  # Private P2P mesh (EasyTier — works behind NAT, no domain needed):
  EASYTIER_NETWORK_NAME=mybm EASYTIER_NETWORK_SECRET=StrongPass bash deploy/install-brain.sh --profile easytier

  # Or trusted home LAN only:
  BRAIN_BIND_IP=0.0.0.0 bash deploy/install-brain.sh
  ```
  > *Using EasyTier?* Also install EasyTier on your laptop/phone and join the **same network name & secret** so your devices can open `http://10.144.144.10:8790`.

> Using existing Nginx, `frp`, Tailscale, Cloudflare Tunnel, native Mac mini `launchd` / Ubuntu `systemd`, or headless CLI pairing? See **[Advanced Deployment Guide](docs/advanced-deploy.md)**.

### Step 2 · Finish the 3-Step Web Wizard

The installer prints a one-click setup link with your one-time token pre-filled:

```text
👉 https://<your-brain-url>/setup?token=bms_...
```

Open it in your browser to finish setup in under a minute:
1. **Set Admin Password** (the one-time token is auto-filled and immediately burned)
2. **Connect Your LLM** (API key is saved locally to `.env` and never echoed back)
3. **Scan or Copy Pairing Code** (offline QR code + 1-click `bm://pair?...` URI)

### Step 3 · Install Better Me Edge & Pair

Download the installer for your device from **[GitHub Releases](https://github.com/dfcv24/better-me/releases)**:

- **macOS (`BetterMe-Edge-macos.dmg`)** — Native Swift/AppKit menu bar app (zero browser/Electron). Drag `Better Me Edge.app` to Applications, launch (if macOS Gatekeeper blocks the unsigned open-source app on first run, right-click → Open or run `xattr -cr "/Applications/Better Me Edge.app"`), and paste or click the `bm://pair?...` URI. *(Requires Python 3 on macOS, e.g. Homebrew or Xcode CLT.)*
- **Windows (`BetterMe-Edge-windows-x64.zip`)** — Native C#/.NET 8 WPF system-tray app (`BetterMeEdge.exe` + headless `better-me-edge.exe`, zero browser/Electron). Unzip and double-click `BetterMeEdge.exe` directly, or run `install-edge.ps1` inside the unzipped folder for full setup:
  ```powershell
  powershell -ExecutionPolicy Bypass -File install-edge.ps1
  ```
  *(`install-edge.ps1` installs to `%LOCALAPPDATA%\BetterMeEdge`, adds `better-me-edge` to your user `PATH` for MCP, registers `bm://` pairing links, creates a Start Menu shortcut, and enables login auto-start.)*
- **Android (`BetterMe-Edge-android.apk`)** — Install APK, then scan the Step 2 QR code with your phone's system camera (opens Better Me Edge directly via `bm://pair`) or paste the URI inside the app for native SSE push notifications, quick chat, offline notes, and Share Intent — zero Google FCM required.
- **Linux / Headless CLI**:
  ```bash
  PYTHONPATH=src python3 -m better_me_edge.cli pair "bm://pair?..."
  PYTHONPATH=src python3 -m better_me_edge.cli run
  ```

*(Optional)* **Feed your long-term memory back into coding agents** (Antigravity, Claude Code, Codex, Cursor) via read-only stdio MCP:

- **Windows (after `install-edge.ps1`) or CLI install (`uv tool install` / `pip install`)**:
  ```json
  {
    "mcpServers": {
      "better-me": {
        "command": "better-me-edge",
        "args": ["mcp"]
      }
    }
  }
  ```
- **macOS `.dmg` app users** (no global CLI install needed):
  ```json
  {
    "mcpServers": {
      "better-me": {
        "command": "python3",
        "args": ["-m", "better_me_edge.cli", "mcp"],
        "env": {
          "PYTHONPATH": "/Applications/Better Me Edge.app/Contents/Resources/edge_src"
        }
      }
    }
  }
  ```

Available strictly read-only tools:
- `better_me_search_timeline` — FTS5 search across Feishu, WeChat, agent sessions, and docs
- `better_me_read_memory` — read active threads, core principles, recent memory, or cold topics
- `better_me_lookup_person` — query your People & Relationship Graph
- `better_me_recent_context` — instant briefing on your current threads and trade-off principles

---

## Core Capabilities & Security Guardrails

| Area | What's Included |
|---|---|
| **Edge Collectors** | Antigravity, Codex & Claude Code (95% noise stripping + lid-close-safe SQLite idle-window aggregation), whitelist Git commit & `docs/*.md` summaries (never uploads source code), macOS & Windows WeChat 4.x read-only (one-click `chatvault-mcp` setup + selectable initial sync range), full transparency import ledger & Brain summary inspector, SHA-256 verified hot updates, plus [examples/custom_collector.py](examples/custom_collector.py) for any custom source |
| **Brain Delivery** | **Official Edge native desktop push** (outbound SSE + `Last-Event-ID` replay + multi-device auto-dismiss) + optional **Telegram Bot** (two-way chat & inline approval buttons), **Feishu/Lark**, **Bark**, **ntfy**, and generic **Webhook** with `edge_only` / `edge_then_fallback` / `always_external` routing |
| **Hard Security Gates** | Per-device SHA-256 hashed tokens (`bme_live_*`), dual-stage secret redaction (Edge off-device + Brain cloud LLM), `sensitivity: local_only` hard block, strict path write sandbox, Zip-Slip-proof `.bm-bundle` migration, and hard interception of all external actions into approval drafts |
| **Evaluation** | Chronological blind replay without human prompts: `better-me replay examples/sample_replay.jsonl` |

---

## Documentation

- **Product First Principles**: [docs/01-product-principles.md](docs/01-product-principles.md)
- **Phase 1 Core Architecture**: [docs/02-phase1-architecture.md](docs/02-phase1-architecture.md)
- **Brain + Edge Distributed Architecture**: [docs/04-brain-edge-architecture.md](docs/04-brain-edge-architecture.md)
- **Advanced Deployment (Nginx, frp, Tailscale, Cloudflare, Native, Backups)**: [docs/advanced-deploy.md](docs/advanced-deploy.md)
- **Protocol v1 OpenAPI Specification**: [docs/openapi.yaml](docs/openapi.yaml)
- **Feishu / Lark Setup Guide**: [docs/03-feishu-setup.md](docs/03-feishu-setup.md)
- **Security Policy**: [SECURITY.md](SECURITY.md) · **Contributing**: [CONTRIBUTING.md](CONTRIBUTING.md) · **License**: [MIT](LICENSE)
