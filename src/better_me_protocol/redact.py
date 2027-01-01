"""Deterministic secret redaction shared by both Better Me Brain and Better Me Edge.

Zero third-party dependencies so lightweight Edge clients can sanitize content before it leaves the device.
"""

from __future__ import annotations

import re

# Patterns for credentials/secrets that must NEVER leak off-device or to a cloud LLM.
# Intentionally avoids Feishu business IDs (cli_, oc_, ou_, om_).
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # PEM private key blocks (multiline)
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    # Better Me Edge device tokens & one-time setup tokens
    (
        re.compile(r"(?<![A-Za-z0-9_-])(?:bme_live_|bms_)[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_-])"),
        "[REDACTED_DEVICE_TOKEN]",
    ),
    # DB / cache connection URLs with embedded credentials
    (
        re.compile(
            r"(?<![A-Za-z0-9_-])(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|amqp)://[^\s\"'<>`]+",
            re.I,
        ),
        "[REDACTED_CONN_URI]",
    ),
    # Common API key prefixes (OpenAI / DeepSeek / Anthropic / Google / xAI / GitHub / AWS / Stripe / Slack)
    (
        re.compile(r"(?<![A-Za-z0-9_-])sk-(?:proj-|ant-api\d+-|live-|test-)?[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_-])"),
        "[REDACTED_API_KEY]",
    ),
    (
        re.compile(
            r"(?<![A-Za-z0-9_-])(?:AIza[0-9A-Za-z_-]{20,}|xai-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{16,})(?![A-Za-z0-9_-])"
        ),
        "[REDACTED_API_KEY]",
    ),
    # Authorization Bearer tokens (case-insensitive per RFC 6750/9110, horizontal whitespace only)
    (
        re.compile(r"(?i)(?<![A-Za-z0-9_-])Bearer[ \t]+[A-Za-z0-9._~+/=-]{20,}(?![A-Za-z0-9._~+/=-])"),
        "Bearer [REDACTED_TOKEN]",
    ),
    # URL query string secrets (e.g. ?key=AQ.xxx / ?api_key=... / ?access_token=...)
    (
        re.compile(
            r"(?i)([?&](?:api[_-]?key|apikey|access[_-]?token|token|secret|key)=)(?!\[REDACTED(?:_[A-Z_]+)?\])([A-Za-z0-9._~+/=-]{16,})"
        ),
        r"\1[REDACTED_SECRET]",
    ),
    # Explicit key/secret/password assignments (ENV or JSON style, linear-time ReDoS-safe, idempotent)
    (
        re.compile(
            r"(?i)((?:^|(?<=[\s\"'`({\[:,;]))(?:[A-Za-z0-9_-]{0,40}[_-])?(?:api[_-]?key|app[_-]?secret|client[_-]?secret|relay[_-]?secret|secret[_-]?key|access[_-]?token|refresh[_-]?token|bot[_-]?token|ntfy[_-]?token|setup[_-]?token|device[_-]?token|db[_-]?password|admin[_-]?password|password|passwd|private[_-]?key)(?![A-Za-z0-9_-])(?:[\"'][ \t]*|[ \t]*)[:=][ \t]*[\"']?)(?!\[REDACTED(?:_[A-Z_]+)?\])([^\s\"'`,;}{)]{8,})"
        ),
        r"\1[REDACTED_SECRET]",
    ),
]


def redact_secrets(text: str) -> tuple[str, int]:
    """Deterministically mask API keys, device tokens, private keys, passwords, and DB URIs.

    Returns (cleaned_text, redaction_count).
    """
    if not text:
        return text, 0
    cleaned = text
    total = 0
    for pattern, repl in _SECRET_PATTERNS:
        cleaned, count = pattern.subn(repl, cleaned)
        total += count
    return cleaned, total
