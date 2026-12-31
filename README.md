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
3. **Single-Tenant 24/7 Brain + Multi-Device Edge + Read-Only MCP** — Run **one** private Brain on your home Ubuntu box, Mac mini, or personal cloud VM. Run ultra-light **Edge** companions on your Mac, Windows PC, and future mobile devices to stream cleaned work context up—and expose your long-term memory back to desktop agents via a zero-dependency **read-only stdio MCP server**.

```text
  [Mac Edge (.dmg)]      [Windows Edge (.exe)]      [Mobile / Shortcuts / Custom]
   WeChat · Antigravity   Antigravity · Codex        Voice transcripts · Notes
   Codex · Claude · Git   Claude · Git · Local UI    Protocol v1 HTTP JSON
   Native Push · MCP      Native Push · MCP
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

## Quick Start (Zero Hand-Editing `.env`)

Zero heavy third-party runtime dependencies. Works with **OpenAI-compatible APIs** (OpenAI, DeepSeek, Qwen, OpenRouter, Ollama, vLLM), **Anthropic**, and **Gemini**.

### 1. Deploy Your Private Brain (Ubuntu / Mac mini / Cloud VM)

```bash
git clone https://github.com/dfcv24/better-me.git && cd better-me
```

Then pick the single command matching your host — the script starts Brain and **prints a one-time `bm://pair?...` URI directly in your terminal** (no separate browser initialization required):

| Your Host Environment | One-Command Install |
|---|---|
| **No domain / Home Ubuntu / Unfiled Cloud VM (Recommended)** | `EASYTIER_NETWORK_NAME=mybm EASYTIER_NETWORK_SECRET=StrongPass bash deploy/install-brain.sh --profile easytier` *(or `--profile tailscale`)* |
| **Cloud VM with your own domain (Auto HTTPS)** | `BRAIN_DOMAIN=brain.example.com bash deploy/install-brain.sh --profile caddy` |
| **Cloud VM with NO domain (Free `sslip.io` Auto HTTPS)** | `bash deploy/install-brain.sh --auto-https` *(requires open ports 80/443)* |
| **Home LAN / Local Testing** | `BRAIN_BIND_IP=0.0.0.0 bash deploy/install-brain.sh` *(or `--native` for Mac mini `launchd` / Ubuntu `systemd`)* |

> *(Optional)* Prefer a visual Web UI for editing LLM keys, external push channels, or managing paired devices? Open `<your-brain-url>/setup` anytime (protected by a one-time `setup_token` printed in `docker logs better-me-brain`).

### 2. Connect Your Mac or Windows Edge Companion

```bash
# Start lightweight Edge companion + localhost control UI (http://127.0.0.1:8791)
# Paste your bm://pair?... URI in the browser — zero config file editing:
PYTHONPATH=src python3 -m better_me_edge.cli ui

# Or via CLI:
better-me-edge pair "bm://pair?url=http%3A%2F%2F100.64.0.10%3A8790&code=..."
better-me-edge project add ~/code/my-app --policy normal --git-watch
better-me-edge doctor
```

> **Windows 10/11**: Run `powershell -ExecutionPolicy Bypass -File windows\install-edge.ps1` to install and register auto-start on login.  
> **macOS standalone app**: Run `python3 macos/build_edge_app.py --dmg` (or grab prebuilt `.dmg` / `.zip` from GitHub Releases).  
> **Android Edge APK**: Install `BetterMe-Edge-android.apk` from GitHub Releases (native Kotlin app with Foreground Service SSE push notifications, notification-bar Approve/Dismiss buttons, quick chat, offline note queue, and Android Share Intent — zero Google FCM required).

### 3. Feed Your Memory Back into Coding Agents via Read-Only MCP

Add to Antigravity, Claude Code, Codex, or Cursor MCP configuration:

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

Available strictly read-only tools:
- `better_me_search_timeline` — FTS5 search across Feishu, WeChat, agent sessions, and docs
- `better_me_read_memory` — read active threads, core principles, recent memory, or cold topics
- `better_me_lookup_person` — query your People & Relationship Graph
- `better_me_recent_context` — instant briefing on your current threads and trade-off principles

---

## Core Capabilities & Security Guardrails

| Area | What's Included |
|---|---|
| **Edge Collectors** | Antigravity, Codex & Claude Code (95% noise stripping + lid-close-safe SQLite idle-window aggregation), whitelist Git commit & `docs/*.md` summaries (never uploads source code), macOS WeChat 4.x read-only (`chatvault-mcp`), plus [examples/custom_collector.py](examples/custom_collector.py) for any custom source |
| **Brain Delivery** | **Official Edge native desktop push** (outbound SSE + `Last-Event-ID` replay + multi-device auto-dismiss) + optional **Telegram Bot** (two-way chat & inline approval buttons), **Feishu/Lark**, **Bark**, **ntfy**, and generic **Webhook** with `edge_only` / `edge_then_fallback` / `always_external` routing |
| **Hard Security Gates** | Per-device SHA-256 hashed tokens (`bme_live_*`), dual-stage secret redaction (Edge off-device + Brain cloud LLM), `sensitivity: local_only` hard block, strict path write sandbox, Zip-Slip-proof `.bm-bundle` migration, and hard interception of all external actions into approval drafts |
| **Cross-Platform OCR** | Apple Vision OCR on native macOS; local CPU RapidOCR (ONNX) on Linux & Docker |
| **Evaluation** | Chronological blind replay without human prompts: `better-me replay examples/sample_replay.jsonl` |

---

## Documentation

- **Product First Principles**: [docs/01-product-principles.md](docs/01-product-principles.md)
- **Phase 1 Core Architecture**: [docs/02-phase1-architecture.md](docs/02-phase1-architecture.md)
- **Brain + Edge Distributed Architecture & Deployment**: [docs/04-brain-edge-architecture.md](docs/04-brain-edge-architecture.md)
- **Protocol v1 OpenAPI Specification**: [docs/openapi.yaml](docs/openapi.yaml)
- **Feishu / Lark Setup Guide**: [docs/03-feishu-setup.md](docs/03-feishu-setup.md)
- **Security Policy**: [SECURITY.md](SECURITY.md) · **Contributing**: [CONTRIBUTING.md](CONTRIBUTING.md) · **License**: [MIT](LICENSE)
