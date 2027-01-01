"""Code-level hard permission gate, path sandbox, and privacy guard.

Security boundaries are enforced deterministically here rather than relying on prompts.
"""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
from pathlib import Path
import re
import socket
from typing import Any
from urllib.parse import urlparse


from better_me_protocol.redact import _SECRET_PATTERNS, redact_secrets


def sanitize_for_model(text: str, *, is_local_model: bool) -> tuple[str, int]:
    """Ensure credentials never leak to cloud models (local models keep full access)."""
    if is_local_model:
        return text, 0
    return redact_secrets(text)


class PermissionDeniedError(PermissionError):
    """Raised when an agent tool call violates a hard workspace/authority boundary."""


# Only these workspace-relative paths may be written/edited by the Better Me main loop.
# Note:
# - identity.md is read-only to Better Me (value anchor owned by me; Better Me proposes updates via outbox).
# - inbox/ is read-only to Better Me (external facts cannot be tampered with; only moved via archive tool).
# - archive/ is immutable cold storage.
# - telemetry/ is immutable audit log.
# - outbox/ must only be written via structured outbox tools.
# - memory/people/{entities,relations}.jsonl must only be modified via structured people graph tools.
_PA_WRITABLE_TOP_LEVEL = {"memory", "outputs"}
_PA_WRITABLE_EXACT = {"threads.md"}
_PA_STRUCTURED_ONLY_PATHS = {
    "memory/people/entities.jsonl",
    "memory/people/relations.jsonl",
    "memory/people/merge_candidates.jsonl",
    "memory/chat_policies.json",
}


def safe_resolve(workspace_root: Path, rel_path: str) -> Path:
    """Resolve a relative path strictly inside workspace_root, rejecting traversal or escapes."""
    root = workspace_root.resolve()
    raw = rel_path.strip()
    if not raw or raw.startswith("/") or raw.startswith("~"):
        raise PermissionDeniedError(f"Path must be workspace-relative: {rel_path!r}")

    candidate = (root / raw).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise PermissionDeniedError(f"Path escapes workspace boundary: {rel_path!r}") from exc

    rel_parts = candidate.relative_to(root).parts
    if rel_parts and rel_parts[0].lower() in (".git", ".state"):
        raise PermissionDeniedError("Direct access to .git or .state is forbidden.")

    return candidate


def check_pa_write_allowed(workspace_root: Path, rel_path: str) -> Path:
    """Validate that Better Me is permitted to create/modify rel_path."""
    target = safe_resolve(workspace_root, rel_path)
    rel = target.relative_to(workspace_root.resolve())
    rel_str = rel.as_posix()
    rel_low = rel_str.lower()

    if rel_low in _PA_STRUCTURED_ONLY_PATHS:
        raise PermissionDeniedError(
            f"Direct raw write to {rel_str!r} is forbidden. "
            "Use structured people graph tools (upsert_person, link_relation, merge_people) instead."
        )

    if rel_low in _PA_WRITABLE_EXACT:
        return target
    if rel.parts and rel.parts[0].lower() in _PA_WRITABLE_TOP_LEVEL and len(rel.parts) >= 2:
        return target

    raise PermissionDeniedError(
        f"Better Me is not allowed to write directly to {rel_str!r}. "
        "Allowed writable targets: memory/*, outputs/*, threads.md. "
        "To suggest identity.md updates or external actions, use queue_outbox_item."
    )


def check_inbox_archive_allowed(workspace_root: Path, inbox_rel_path: str) -> Path:
    """Validate that a file to be archived is strictly inside inbox/."""
    target = safe_resolve(workspace_root, inbox_rel_path)
    rel = target.relative_to(workspace_root.resolve())
    if not rel.parts or rel.parts[0] != "inbox" or len(rel.parts) < 2:
        raise PermissionDeniedError(f"Only files under inbox/ can be archived: {inbox_rel_path!r}")
    if not target.is_file():
        raise FileNotFoundError(f"Inbox item not found: {inbox_rel_path!r}")
    return target


@dataclass(frozen=True)
class PrivacyCheckResult:
    allowed: bool
    redacted_notice: str = ""


def check_privacy_for_model(metadata: dict[str, Any], *, is_local_model: bool, rel_path: str) -> PrivacyCheckResult:
    """Block `local_only` sensitive items from ever leaving the machine to a cloud LLM."""
    sensitivity = str(metadata.get("sensitivity", "normal")).strip().lower()
    if sensitivity == "local_only" and not is_local_model:
        return PrivacyCheckResult(
            allowed=False,
            redacted_notice=(
                f"[PRIVACY BLOCKED] {rel_path} is marked sensitivity=local_only and cannot be sent "
                "to a cloud model. Switch to a local model (BETTER_ME_IS_LOCAL_MODEL=true) or handle locally."
            ),
        )
    return PrivacyCheckResult(allowed=True)


def enforce_pa_provenance_header(content: str, *, rel_path: str) -> str:
    """Ensure every artifact written under outputs/ carries explicit actor=pa provenance."""
    if not rel_path.lower().startswith("outputs/"):
        return content
    stripped = content.replace("\r\n", "\n").replace("\r", "\n").lstrip()
    if stripped.startswith("---\n"):
        end_idx = stripped.find("\n---\n", 4)
        if end_idx == -1 and stripped.endswith("\n---"):
            end_idx = len(stripped) - 4
        if end_idx != -1:
            fm_lines = [ln.strip().lower() for ln in stripped[4:end_idx].splitlines()]
            if any(ln == "actor: pa" for ln in fm_lines):
                return content
    header = "---\nactor: pa\nsource: better_me_background\n---\n\n"
    return header + content


_IPV6_EMBEDDED_FORBIDDEN_NETS = (
    ipaddress.ip_network("64:ff9b::/96"),       # RFC 6052 Well-Known NAT64
    ipaddress.ip_network("64:ff9b:1::/48"),     # RFC 8215 Local-Use NAT64
    ipaddress.ip_network("::ffff:0:0:0/96"),    # RFC 2765 SIIT IPv4-translated
)


def _is_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if any(ip in net for net in _IPV6_EMBEDDED_FORBIDDEN_NETS):
            return True
        if ip.ipv4_mapped is not None:
            return _is_forbidden_ip(ip.ipv4_mapped)
        if ip.sixtofour is not None and _is_forbidden_ip(ip.sixtofour):
            return True
        if ip.teredo is not None and any(_is_forbidden_ip(t) for t in ip.teredo):
            return True
    return (
        (not ip.is_global)
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def resolve_public_http_url(url: str) -> tuple[str, str]:
    """Validate URL against SSRF rules and return (safe_url, pinned_public_ip) to prevent DNS rebinding."""
    raw = url.strip()
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise PermissionDeniedError("Only http:// or https:// URLs are allowed.")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise PermissionDeniedError(f"URL is missing hostname: {url!r}")
    if host in ("localhost", "ip6-localhost", "ip6-loopback") or host.endswith((".localhost", ".local", ".internal")):
        raise PermissionDeniedError(f"Blocked SSRF to local/internal hostname: {host!r}")

    # Direct IP literal check
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _is_forbidden_ip(ip_obj):
            raise PermissionDeniedError(f"Blocked SSRF to non-public IP address: {host!r}")
        return raw, str(ip_obj)

    # DNS resolution check (reject if ANY resolved address is private/loopback/link-local)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve hostname {host!r}: {exc}") from exc

    first_valid_ip = ""
    for _, _, _, _, sockaddr in infos:
        addr_str = sockaddr[0]
        try:
            resolved_ip = ipaddress.ip_address(addr_str)
        except ValueError:
            continue
        if _is_forbidden_ip(resolved_ip):
            raise PermissionDeniedError(
                f"Blocked SSRF: hostname {host!r} resolved to non-public IP {addr_str!r}."
            )
        if not first_valid_ip:
            first_valid_ip = str(resolved_ip)
    if not first_valid_ip:
        raise ValueError(f"Could not resolve any valid IP for hostname {host!r}")
    return raw, first_valid_ip


def validate_public_http_url(url: str) -> str:
    """Block SSRF attempts targeting localhost, link-local metadata endpoints, or private networks."""
    safe_url, _ = resolve_public_http_url(url)
    return safe_url
