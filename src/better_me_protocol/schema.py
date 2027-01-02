"""Brain <-> Edge Protocol v1 constants, URI helpers, and strict payload validators."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import ipaddress
import re
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

PROTOCOL_VERSION = 1
MIN_EDGE_PROTOCOL = 1
DEVICE_TOKEN_PREFIX = "bme_live_"

MAX_REQUEST_BYTES = 10 * 1024 * 1024  # 10 MiB compressed/raw wire cap
MAX_DECOMPRESSED_BYTES = 32 * 1024 * 1024  # 32 MiB expanded cap

VALID_PLATFORMS = ("macos", "windows", "linux", "ios", "android", "other")
VALID_SENSITIVITIES = ("normal", "private", "local_only")
VALID_ACTORS = ("user", "other", "system")
VALID_EVENT_KINDS = (
    "agent_session",
    "git_activity",
    "doc_change",
    "transcript_chunk",
    "note",
    "generic",
)
VALID_FEEDBACK_ACTIONS = ("accept", "done", "reply", "edit", "dismiss", "defer")
VALID_NOTIFY_POLICIES = ("edge_only", "edge_then_fallback", "always_external")


class ProtocolValidationError(ValueError):
    """Raised when an incoming Brain <-> Edge Protocol v1 payload is malformed."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _collapse_newlines(text: str) -> str:
    return " ".join(text.replace("\r", " ").replace("\n", " ").split())


def _req_str(obj: dict[str, Any], key: str, *, max_len: int = 0, single_line: bool = False) -> str:
    val = obj.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ProtocolValidationError(f"Missing or empty string field: {key!r}")
    out = _collapse_newlines(val) if single_line else val.strip()
    if not out:
        raise ProtocolValidationError(f"Missing or empty string field: {key!r}")
    if max_len > 0 and len(out) > max_len:
        raise ProtocolValidationError(f"Field {key!r} exceeds max length {max_len}")
    return out


def _opt_str(
    obj: dict[str, Any],
    key: str,
    default: str = "",
    *,
    max_len: int = 0,
    single_line: bool = False,
) -> str:
    val = obj.get(key)
    if val is None:
        return default
    if not isinstance(val, str):
        raise ProtocolValidationError(f"Field {key!r} must be a string")
    out = _collapse_newlines(val) if single_line else val.strip()
    if not out:
        return default
    if max_len > 0 and len(out) > max_len:
        out = out[:max_len]
    return out


def _opt_int(obj: dict[str, Any], key: str, default: int = 0) -> int:
    val = obj.get(key)
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        raise ProtocolValidationError(f"Field {key!r} must be an integer")
    try:
        return int(val)
    except (ValueError, TypeError) as exc:
        raise ProtocolValidationError(f"Field {key!r} must be an integer") from exc


def _opt_str_list(obj: dict[str, Any], key: str, *, max_items: int = 200, single_line: bool = False) -> list[str]:
    raw = obj.get(key)
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ProtocolValidationError(f"Field {key!r} must be a list of strings")
    out: list[str] = []
    for item in raw[:max_items]:
        s = _collapse_newlines(str(item or "")) if single_line else str(item or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def build_pairing_uri(brain_url: str, pair_code: str) -> str:
    """Encode a Brain URL and one-time pairing code into a copy/QR-friendly `bm://pair?...` URI."""
    clean_url = (brain_url or "").strip().rstrip("/")
    clean_code = (pair_code or "").strip()
    if not clean_url or not clean_code:
        raise ProtocolValidationError("brain_url and pair_code must be non-empty")
    parsed = urlparse(clean_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ProtocolValidationError(f"Invalid brain_url (expected http:// or https:// with hostname): {clean_url!r}")
    return f"bm://pair?url={quote(clean_url, safe='')}&code={quote(clean_code, safe='')}"


def parse_pairing_uri(uri: str) -> tuple[str, str]:
    """Parse `bm://pair?url=...&code=...` into (brain_url, pair_code).

    Tolerates users copying extra surrounding text (e.g. Setup dashboard `CLI: better-me-edge pair "..."`
    lines, quotes, whitespace, or accidentally pasting the URI twice back-to-back).
    """
    raw = (uri or "").strip()
    m = re.search(r"bm://pair\?[^\s\"'<>]+", raw)
    candidate = m.group(0) if m else raw
    # Handle accidental back-to-back double paste without whitespace
    second_idx = candidate.find("bm://pair?", 10)
    if second_idx > 0:
        candidate = candidate[:second_idx]
    candidate = candidate.rstrip(".,;)")

    parsed = urlparse(candidate)
    if parsed.scheme != "bm" or parsed.netloc != "pair":
        raise ProtocolValidationError("Invalid pairing URI (expected bm://pair?url=...&code=...)")
    qs = parse_qs(parsed.query)
    brain_url = (qs.get("url") or [""])[0].strip().rstrip("/")
    pair_code = (qs.get("code") or [""])[0].strip()
    if not brain_url or not pair_code:
        raise ProtocolValidationError("Pairing URI missing url or code")
    url_parsed = urlparse(brain_url)
    if url_parsed.scheme not in ("http", "https") or not url_parsed.hostname:
        raise ProtocolValidationError(f"Invalid brain URL inside pairing URI: {brain_url!r}")
    return brain_url, pair_code


def is_private_or_loopback_url(url: str) -> bool:
    """Return True if URL points to localhost, RFC1918 private LAN, or CGNAT (100.64.0.0/10, e.g. Tailscale/EasyTier)."""
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local") or host.endswith(".ts.net"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_private or ip.is_link_local:
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10"):
        return True
    return False


def validate_pair_request(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ProtocolValidationError("Pair payload must be a JSON object")
    pair_code = _req_str(raw, "pair_code", max_len=64, single_line=True)
    device_name = _req_str(raw, "device_name", max_len=120, single_line=True)
    platform_val = _opt_str(raw, "platform", "other", max_len=32).lower()
    if platform_val not in VALID_PLATFORMS:
        raise ProtocolValidationError(f"Unsupported platform {platform_val!r}; expected one of {VALID_PLATFORMS}")
    client_fp = _opt_str(raw, "client_fingerprint", "", max_len=128)
    edge_version = _opt_str(raw, "edge_version", "0.1.0", max_len=40)
    capabilities = _opt_str_list(raw, "capabilities", max_items=64)

    identities_raw = raw.get("self_identities")
    self_identities: list[dict[str, str]] = []
    if identities_raw is not None:
        if not isinstance(identities_raw, list):
            raise ProtocolValidationError("self_identities must be a list")
        for entry in identities_raw[:16]:
            if not isinstance(entry, dict):
                raise ProtocolValidationError("Each self_identity must be an object")
            ch = _req_str(entry, "channel", max_len=40).lower()
            ext_id = _req_str(entry, "external_id", max_len=160)
            disp = _opt_str(entry, "display_name", "", max_len=120)
            ver = _opt_str(entry, "verified_by", "edge", max_len=80)
            self_identities.append(
                {
                    "channel": ch,
                    "external_id": ext_id,
                    "display_name": disp,
                    "verified_by": ver,
                }
            )

    return {
        "pair_code": pair_code,
        "client_fingerprint": client_fp,
        "device_name": device_name,
        "platform": platform_val,
        "edge_version": edge_version,
        "capabilities": capabilities,
        "self_identities": self_identities,
    }


def _validate_single_chat_message(msg: Any) -> dict[str, Any]:
    if not isinstance(msg, dict):
        raise ProtocolValidationError("Each chat message must be an object")
    raw_text = msg.get("text")
    if not isinstance(raw_text, str):
        raise ProtocolValidationError("Chat message 'text' must be a string")
    text = raw_text.strip()
    if not text:
        raise ProtocolValidationError("Chat message text must not be empty")
    ts = _opt_str(msg, "ts", _now_iso(), max_len=64, single_line=True)
    sender_id = _opt_str(msg, "sender_id", "", max_len=160, single_line=True)
    sender_name = _opt_str(msg, "sender_name", sender_id or "Unknown", max_len=120, single_line=True)
    msg_id = _opt_str(msg, "msg_id", "", max_len=160, single_line=True)
    server_id = _opt_str(msg, "server_id", "", max_len=160, single_line=True)
    if not server_id and msg_id.startswith("s:") and len(msg_id) > 2:
        server_id = msg_id[2:]
    return {
        "msg_id": msg_id,
        "server_id": server_id,
        "ts": ts,
        "sender_id": sender_id,
        "sender_name": sender_name,
        "is_self": bool(msg.get("is_self", False)),
        "is_mention_me": bool(msg.get("is_mention_me", False)),
        "reply_to": _opt_str(msg, "reply_to", "", max_len=240, single_line=True),
        "text": text,
    }


def validate_chat_batch(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ProtocolValidationError("Chat batch payload must be a JSON object")
    channel = _req_str(raw, "channel", max_len=40, single_line=True).lower()
    chat_id = _req_str(raw, "chat_id", max_len=200, single_line=True)
    chat_name = _opt_str(raw, "chat_name", chat_id, max_len=200, single_line=True)
    is_group = bool(raw.get("is_group", False))
    member_count = _opt_int(raw, "member_count", 0)
    is_bootstrap = bool(raw.get("is_bootstrap", False))
    sensitivity = _opt_str(raw, "sensitivity", "normal", max_len=32, single_line=True).lower()
    if sensitivity not in VALID_SENSITIVITIES:
        raise ProtocolValidationError(f"Invalid sensitivity {sensitivity!r}")

    days_out: list[dict[str, Any]] = []
    total_msgs = 0
    if "days" in raw and raw["days"] is not None:
        raw_days = raw["days"]
        if not isinstance(raw_days, list) or not raw_days:
            raise ProtocolValidationError("'days' must be a non-empty list")
        if len(raw_days) > 366:
            raise ProtocolValidationError("Chat batch exceeds max 366 days per request")
        for day_obj in raw_days:
            if not isinstance(day_obj, dict):
                raise ProtocolValidationError("Each entry in 'days' must be an object")
            d_label = _req_str(day_obj, "date_label", max_len=32, single_line=True)
            raw_msgs = day_obj.get("messages")
            if not isinstance(raw_msgs, list) or not raw_msgs:
                raise ProtocolValidationError(f"Day {d_label!r} must have a non-empty 'messages' list")
            total_msgs += len(raw_msgs)
            if total_msgs > 10_000:
                raise ProtocolValidationError("Chat batch exceeds max 10000 messages per request")
            days_out.append(
                {
                    "date_label": d_label,
                    "messages": [_validate_single_chat_message(m) for m in raw_msgs],
                }
            )
    else:
        raw_msgs = raw.get("messages")
        if not isinstance(raw_msgs, list) or not raw_msgs:
            raise ProtocolValidationError("Chat batch must include a non-empty 'messages' or 'days' list")
        if len(raw_msgs) > 10_000:
            raise ProtocolValidationError("Chat batch exceeds max 10000 messages per request")
        msgs = [_validate_single_chat_message(m) for m in raw_msgs]
        date_label = _opt_str(raw, "date_label", "", max_len=32, single_line=True)
        if not date_label:
            date_label = msgs[-1]["ts"][:10] if len(msgs[-1]["ts"]) >= 10 else _now_iso()[:10]
        days_out.append({"date_label": date_label, "messages": msgs})

    batch_id = _opt_str(raw, "batch_id", "", max_len=200, single_line=True)
    if not batch_id:
        h = hashlib.sha256()
        h.update(f"{channel}|{chat_id}|{days_out[-1]['date_label']}|{len(days_out)}".encode("utf-8"))
        for d in days_out:
            for m in d["messages"]:
                h.update(f"|{m['msg_id'] or m['ts']}:{m['text'][:80]}".encode("utf-8"))
        batch_id = f"{channel}:{chat_id}:{days_out[-1]['date_label']}:{h.hexdigest()[:12]}"

    return {
        "batch_id": batch_id,
        "channel": channel,
        "chat_id": chat_id,
        "chat_name": chat_name,
        "is_group": is_group,
        "member_count": max(0, member_count),
        "is_bootstrap": is_bootstrap,
        "sensitivity": sensitivity,
        "days": days_out,
    }


def _validate_single_event(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ProtocolValidationError("Each event must be a JSON object")
    source = _req_str(raw, "source", max_len=120, single_line=True)
    raw_content = raw.get("content")
    if not isinstance(raw_content, str):
        raise ProtocolValidationError("Event 'content' must be a string")
    content = raw_content.strip()
    if not content:
        raise ProtocolValidationError("Event 'content' must not be empty")
    kind = _opt_str(raw, "kind", "note", max_len=40, single_line=True).lower()
    if kind not in VALID_EVENT_KINDS:
        kind = "generic"
    actor = _opt_str(raw, "actor", "user", max_len=24, single_line=True).lower()
    if actor not in VALID_ACTORS:
        raise ProtocolValidationError(f"Invalid event actor {actor!r}; expected one of {VALID_ACTORS}")
    sensitivity = _opt_str(raw, "sensitivity", "normal", max_len=32, single_line=True).lower()
    if sensitivity not in VALID_SENSITIVITIES:
        raise ProtocolValidationError(f"Invalid sensitivity {sensitivity!r}")
    timestamp = _opt_str(raw, "timestamp", _now_iso(), max_len=64, single_line=True)
    title = _opt_str(raw, "title", source, max_len=200, single_line=True)
    tags = _opt_str_list(raw, "tags", max_items=32, single_line=True)
    metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    event_id = _opt_str(raw, "event_id", "", max_len=200, single_line=True)
    if not event_id:
        h = hashlib.sha256()
        h.update(f"{source}|{actor}|{timestamp[:16]}|{content}".encode("utf-8"))
        event_id = f"evt_{h.hexdigest()[:16]}"

    return {
        "event_id": event_id,
        "kind": kind,
        "source": source,
        "actor": actor,
        "timestamp": timestamp,
        "title": title,
        "sensitivity": sensitivity,
        "tags": tags,
        "metadata": metadata,
        "content": content,
    }


def normalize_events_request(raw: Any) -> list[dict[str, Any]]:
    """Validate `/v1/ingest/events` payload, supporting both `{\"events\": [...]}` and minimal single-event JSON."""
    if not isinstance(raw, dict):
        raise ProtocolValidationError("Events payload must be a JSON object")
    if "events" in raw:
        evts = raw["events"]
        if not isinstance(evts, list) or not evts:
            raise ProtocolValidationError("'events' must be a non-empty list")
        if len(evts) > 200:
            raise ProtocolValidationError("Too many events in a single request (max 200)")
        return [_validate_single_event(e) for e in evts]
    if "source" in raw and "content" in raw:
        return [_validate_single_event(raw)]
    raise ProtocolValidationError("Payload must contain 'events' list or top-level 'source' and 'content'")


def validate_contacts_request(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ProtocolValidationError("Contacts payload must be a JSON object")
    channel = _req_str(raw, "channel", max_len=40, single_line=True).lower()
    default_sens = _opt_str(raw, "sensitivity", "normal", max_len=32, single_line=True).lower()
    if default_sens not in VALID_SENSITIVITIES:
        raise ProtocolValidationError(f"Invalid sensitivity {default_sens!r}")
    self_identity = None
    if isinstance(raw.get("self_identity"), dict):
        si = raw["self_identity"]
        ext_id = _opt_str(si, "external_id", "", max_len=160, single_line=True)
        disp = _opt_str(si, "display_name", "", max_len=120, single_line=True)
        if ext_id or disp:
            self_identity = {
                "channel": channel,
                "external_id": ext_id,
                "display_name": disp,
                "verified_by": _opt_str(si, "verified_by", "edge_contacts", max_len=80, single_line=True),
            }

    raw_contacts = raw.get("contacts")
    if raw_contacts is None:
        raw_contacts = []
    if not isinstance(raw_contacts, list):
        raise ProtocolValidationError("'contacts' must be a list")

    contacts: list[dict[str, Any]] = []
    for item in raw_contacts[:5000]:
        if not isinstance(item, dict):
            raise ProtocolValidationError("Each contact must be an object")
        ext_id = _req_str(item, "external_id", max_len=160, single_line=True)
        display_name = _opt_str(item, "display_name", "", max_len=120, single_line=True)
        remark = _opt_str(item, "remark", "", max_len=120, single_line=True)
        item_sens = _opt_str(item, "sensitivity", default_sens, max_len=32, single_line=True).lower()
        if item_sens not in VALID_SENSITIVITIES:
            item_sens = default_sens
        contacts.append(
            {
                "external_id": ext_id,
                "display_name": display_name or remark or ext_id,
                "remark": remark,
                "aliases": _opt_str_list(item, "aliases", max_items=32, single_line=True),
                "chats": _opt_str_list(item, "chats", max_items=100, single_line=True),
                "small_chats": _opt_str_list(item, "small_chats", max_items=100, single_line=True),
                "sensitivity": item_sens,
            }
        )

    return {
        "channel": channel,
        "sensitivity": default_sens,
        "self_identity": self_identity,
        "contacts": contacts,
    }


def validate_chat_request(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ProtocolValidationError("Chat payload must be a JSON object")
    text = _req_str(raw, "text", max_len=32000)
    session_hint = _opt_str(raw, "session_hint", "edge_chat", max_len=80)
    return {"text": text, "session_hint": session_hint}


def validate_feedback_request(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ProtocolValidationError("Feedback payload must be a JSON object")
    action = _req_str(raw, "action", max_len=32).lower()
    if action not in VALID_FEEDBACK_ACTIONS:
        raise ProtocolValidationError(f"Invalid action {action!r}; expected one of {VALID_FEEDBACK_ACTIONS}")
    return {
        "action": action,
        "note": _opt_str(raw, "note", "", max_len=4000),
        "deliver_after": _opt_str(raw, "deliver_after", "", max_len=64),
    }


def validate_query_search_request(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ProtocolValidationError("Query search payload must be a JSON object")
    query = _req_str(raw, "query", max_len=500)
    scope = _opt_str(raw, "scope", ".", max_len=64)
    if scope not in (".", "archive", "memory", "outputs"):
        scope = "."
    source = _opt_str(raw, "source", "", max_len=80)
    actor = _opt_str(raw, "actor", "", max_len=24).lower()
    if actor and actor not in ("user", "other", "pa", "system"):
        actor = ""
    days = max(0, min(3650, _opt_int(raw, "days", 0)))
    limit = max(1, min(30, _opt_int(raw, "limit", 10)))
    return {
        "query": query,
        "scope": scope,
        "source": source,
        "actor": actor,
        "days": days,
        "limit": limit,
    }


def validate_query_context_request(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ProtocolValidationError("Query context payload must be a JSON object")
    sections_raw = raw.get("sections")
    allowed = {"threads", "principles", "self", "recent", "interests", "topics"}
    sections: list[str] = []
    if isinstance(sections_raw, list):
        for s in sections_raw[:10]:
            val = str(s or "").strip().lower()
            if val in allowed and val not in sections:
                sections.append(val)
    topic_name = _opt_str(raw, "topic_name", "", max_len=120)
    person_query = _opt_str(raw, "person_query", "", max_len=120)
    person_depth = 2 if _opt_int(raw, "person_depth", 1) >= 2 else 1
    return {
        "sections": sections,
        "topic_name": topic_name,
        "person_query": person_query,
        "person_depth": person_depth,
    }
