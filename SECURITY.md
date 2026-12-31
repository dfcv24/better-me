# Security Policy

Better Me handles your most personal work and life context—chat history, coding agent sessions, notes, and long-term memories. Security and data sovereignty are code-enforced first principles, never prompt-only suggestions.

## Security Model & Hard Guarantees

1. **Single-Tenant Data Sovereignty**
   - Each Better Me Brain instance serves exactly one person and stores all state as plain files under `workspace/` on your own hardware (home Linux box, Mac mini, or personal cloud VM).
2. **Code-Level Permission & Privacy Gates (`src/better_me/guard.py` & `src/better_me_protocol/redact.py`)**
   - **Write sandbox**: The autonomous loop can only modify `memory/*` (structured graph/policy files require dedicated tools), `outputs/*`, and `threads.md`. It cannot alter `identity.md`, `inbox/*`, `archive/*`, `telemetry/*`, `.git/`, or `.state/`.
   - **Secret redaction**: API keys, Bearer tokens, Better Me device tokens (`bme_live_*`), PEM private keys, DB connection URIs, URL query secrets, and plaintext passwords are automatically redacted both **on Edge before leaving your device** and **on Brain before calling any cloud LLM**.
   - **`local_only` hard block**: Items tagged `sensitivity: local_only` are deterministically blocked when `BETTER_ME_IS_LOCAL_MODEL=false` and never returned over read-only MCP queries.
   - **External action gate**: `request_external_action` never sends messages autonomously—it always creates a pending `outbox/` draft awaiting explicit human approval.
3. **Transport & Device Auth (`Brain <-> Edge Protocol v1`)**
   - Per-device `bme_live_*` Bearer tokens are stored **only as SHA-256 hashes** in `workspace/.state/edge_devices.json`.
   - One-time pairing codes expire after 5 minutes and self-destruct after 5 failed attempts (with per-IP rate limiting).
   - Edge refuses plaintext `http://` to public non-private hosts by default.
   - First-time `/setup` initialization always requires the one-time `setup_token` printed to Brain logs, followed by `scrypt`-hashed admin password + `HttpOnly; SameSite=Strict` cookies + CSRF protection.
   - Workspace migration bundles (`.bm-bundle`) enforce strict Zip-Slip traversal, symlink, and decompressed size checks.

## Reporting a Vulnerability

**Please do not report security vulnerabilities via public GitHub Issues.**

Instead:
1. Use GitHub's **Private Vulnerability Reporting** ("Report a vulnerability" under the repository's **Security** tab):
   https://github.com/dfcv24/better-me/security/advisories/new
2. Include a clear description, reproduction steps, affected component (`brain`, `edge`, `protocol`, or `deploy`), and impact assessment.

We aim to acknowledge reports within **48 hours** and coordinate a fix and advisory before public disclosure.
