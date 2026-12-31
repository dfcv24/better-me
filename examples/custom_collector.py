#!/usr/bin/env python3
"""Minimal 50-line template for building any custom Better Me Edge collector (Obsidian, Recorder, Slack, etc.).

Uses standard Brain <-> Edge Protocol v1 (`POST /v1/ingest/events`) with zero third-party dependencies.

Usage:
    export BETTER_ME_BRAIN_URL="http://127.0.0.1:8790"
    export BETTER_ME_DEVICE_TOKEN="bme_live_..."
    python3 examples/custom_collector.py "Met with Alice; agreed to ship v0.4 on Thursday."
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request


def send_observation(
    *,
    brain_url: str,
    device_token: str,
    source: str,
    content: str,
    title: str = "",
    kind: str = "note",
    sensitivity: str = "normal",
) -> dict:
    payload = {
        "events": [
            {
                "kind": kind,
                "source": source,
                "actor": "user",
                "title": title or source,
                "sensitivity": sensitivity,
                "content": content,
            }
        ]
    }
    req = urllib.request.Request(
        f"{brain_url.rstrip('/')}/v1/ingest/events",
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
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
