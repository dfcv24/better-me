#!/usr/bin/env python3
"""Minimal 50-line template for building any custom Better Me Edge collector (Obsidian, Recorder, Slack, etc.).

Uses standard Brain <-> Edge Protocol v1 (`POST /v1/ingest/events`) with zero third-party dependencies.

Usage:
    export BETTER_ME_BRAIN_URL="http://127.0.0.1:8790"
    export BETTER_ME_DEVICE_TOKEN="bme_live_..."
    python3 examples/custom_collector.py "Met with Alice; agreed to ship v0.4 on Thursday."
"""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlparse
import urllib.request

# Optional shared protocol helpers (falls back cleanly when script is copied standalone)
_REPO_SRC = Path(__file__).resolve().parent.parent / "src"
if _REPO_SRC.is_dir() and str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))

try:
    from better_me_protocol.redact import redact_secrets as _redact_secrets
    from better_me_protocol.schema import validate_brain_url_security as _validate_brain_url
except ImportError:
    _redact_secrets = None
    _validate_brain_url = None


def _ensure_safe_brain_url(brain_url: str, *, allow_insecure_http: bool = False) -> str:
    if _validate_brain_url is not None:
        return _validate_brain_url(brain_url, allow_insecure_public_http=allow_insecure_http)
    parsed = urlparse(brain_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Invalid brain_url: {brain_url!r}")
    if parsed.scheme == "http" and not allow_insecure_http:
        host = parsed.hostname.lower()
        is_private = host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local") or host.endswith(".ts.net")
        if not is_private:
            try:
                ip = ipaddress.ip_address(host)
                is_private = ip.is_loopback or ip.is_private or ip.is_link_local or ip in ipaddress.ip_network("100.64.0.0/10")
            except ValueError:
                is_private = False
        if not is_private:
            raise ValueError("Refusing plaintext http:// to a public host. Use https:// or set BETTER_ME_ALLOW_INSECURE_HTTP=1.")
    return brain_url.strip().rstrip("/")


def send_observation(
    *,
    brain_url: str,
    device_token: str,
    source: str,
    content: str,
    title: str = "",
    kind: str = "note",
    sensitivity: str = "normal",
    allow_insecure_http: bool = False,
) -> dict:
    safe_url = _ensure_safe_brain_url(brain_url, allow_insecure_http=allow_insecure_http)
    safe_content = _redact_secrets(content)[0] if _redact_secrets is not None else content
    safe_title = _redact_secrets(title or source)[0] if _redact_secrets is not None else (title or source)
    payload = {
        "events": [
            {
                "kind": kind,
                "source": source,
                "actor": "user",
                "title": safe_title,
                "sensitivity": sensitivity,
                "content": safe_content,
            }
        ]
    }
    req = urllib.request.Request(
        f"{safe_url}/v1/ingest/events",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {device_token}",
            "Content-Type": "application/json; charset=utf-8",
            "X-BetterMe-Protocol": "1",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


if __name__ == "__main__":
    url = os.environ.get("BETTER_ME_BRAIN_URL", "http://127.0.0.1:8790")
    token = os.environ.get("BETTER_ME_DEVICE_TOKEN", "")
    allow_http = os.environ.get("BETTER_ME_ALLOW_INSECURE_HTTP", "").strip().lower() in ("1", "true", "yes")
    text = " ".join(sys.argv[1:]).strip()
    if not token or not text:
        print("Set BETTER_ME_DEVICE_TOKEN and pass note text as arguments.", file=sys.stderr)
        sys.exit(2)
    result = send_observation(
        brain_url=url,
        device_token=token,
        source="custom:demo",
        title="Custom observation",
        content=text,
        allow_insecure_http=allow_http,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
