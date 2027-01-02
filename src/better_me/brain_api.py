"""Brain <-> Edge Protocol v1 HTTP API, multi-device registry, cross-device dedup, and presence-aware SSE broker.

Zero external web framework dependencies (uses Python stdlib ThreadingHTTPServer).
Single-tenant & single-writer: all Edge devices authenticate with per-device SHA-256 hashed Bearer tokens
and push structured observations here; Brain remains the sole writer to workspace/.
"""

from __future__ import annotations

from collections import Counter, deque
from contextlib import closing
from datetime import datetime, timezone
import base64
import gzip
import hashlib
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import queue
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlparse
import zlib

from better_me import __version__ as BETTER_ME_VERSION
from better_me.chat_policy import ChatPolicyStore, route_group_messages
from better_me.config import Config
from better_me.engine import BetterMeEngine
from better_me.guard import PermissionDeniedError, check_privacy_for_model, safe_resolve
from better_me.index import TimelineIndex
from better_me.ingest import ingest_text, parse_frontmatter, record_user_feedback
from better_me.llm import LLMError
from better_me.people import PeopleGraph
from better_me.setup_ui import SETUP_HTML, SetupController
from better_me.workspace import OutboxItem, Workspace, atomic_write_text, utc_now_iso
from better_me_protocol.redact import redact_secrets
from better_me_protocol.releases import fetch_latest_github_release, get_release_repo, is_safe_release_url
from better_me_protocol.schema import (
    DEVICE_TOKEN_PREFIX,
    MAX_DECOMPRESSED_BYTES,
    MAX_REQUEST_BYTES,
    MIN_EDGE_PROTOCOL,
    PROTOCOL_VERSION,
    ProtocolValidationError,
    build_pairing_uri,
    normalize_events_request,
    validate_chat_batch,
    validate_chat_request,
    validate_contacts_request,
    validate_feedback_request,
    validate_pair_request,
    validate_query_context_request,
    validate_query_search_request,
)


_PAIR_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_PAIR_CODE_DEFAULT_TTL_SEC = 300
_PAIR_MAX_FAILURES_PER_CODE = 5
_PAIR_IP_WINDOW_SEC = 60
_PAIR_IP_MAX_FAILURES = 10
_PENDING_POLICY_COOLDOWN_SEC = 86_400


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _generate_pair_code() -> str:
    left = "".join(secrets.choice("0123456789") for _ in range(4))
    right = "".join(secrets.choice(_PAIR_ALPHABET) for _ in range(4))
    return f"{left}-{right}"


def _generate_device_token() -> str:
    return f"{DEVICE_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


def _parse_iso_ts(raw: str) -> float:
    if not raw:
        return 0.0
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def load_edge_identity_facts(workspace: Workspace) -> list[str]:
    """Load verified self-identity facts reported by paired Edge devices (for system prompt injection)."""
    path = workspace.root / ".state" / "edge_identities.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    entries = data.get("identities") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        return []
    facts: list[str] = []
    for channel, info in sorted(entries.items()):
        if not isinstance(info, dict):
            continue
        ext_id = str(info.get("external_id") or "").strip()
        disp = str(info.get("display_name") or "").strip()
        if not ext_id and not disp:
            continue
        ch_label = {"wechat": "微信", "feishu": "飞书"}.get(channel, channel)
        if disp and ext_id:
            facts.append(f"{ch_label}本人账号：{disp}（`{ext_id}`，来自 Edge 设备核验）")
        elif disp:
            facts.append(f"{ch_label}本人账号：{disp}（来自 Edge 设备核验）")
        else:
            facts.append(f"{ch_label}本人账号：`{ext_id}`（来自 Edge 设备核验）")
    return facts


class DeviceRegistry:
    """File-backed multi-device registry & one-time pairing code manager (stored under workspace/.state/)."""

    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace
        self._ip_failures: dict[str, deque[float]] = {}
        self._ip_lock = threading.Lock()

    @property
    def devices_path(self) -> Path:
        return self.workspace.root / ".state" / "edge_devices.json"

    @property
    def pair_codes_path(self) -> Path:
        return self.workspace.root / ".state" / "edge_pair_codes.json"

    @property
    def identities_path(self) -> Path:
        return self.workspace.root / ".state" / "edge_identities.json"

    def _read_json(self, path: Path, default: dict[str, Any]) -> dict[str, Any]:
        if not path.is_file():
            return dict(default)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else dict(default)
        except (OSError, json.JSONDecodeError):
            return dict(default)

    def _ensure_brain_id(self, store: dict[str, Any]) -> str:
        bid = str(store.get("brain_id") or "").strip()
        if not bid:
            bid = f"brain_{secrets.token_hex(6)}"
            store["brain_id"] = bid
        return bid

    def get_brain_id(self) -> str:
        with self.workspace.file_lock("edge_devices"):
            store = self._read_json(self.devices_path, {"brain_id": "", "devices": {}})
            bid = self._ensure_brain_id(store)
            if not self.devices_path.is_file():
                atomic_write_text(self.devices_path, json.dumps(store, ensure_ascii=False, indent=2))
            return bid

    def create_pair_code(self, *, ttl_seconds: int = _PAIR_CODE_DEFAULT_TTL_SEC, brain_url: str = "") -> dict[str, Any]:
        """Generate a short-lived one-time pairing code persisted in .state/ so CLI & daemon share it."""
        ttl = max(30, min(3600, int(ttl_seconds)))
        now_ts = time.time()
        expires_ts = now_ts + ttl
        code = _generate_pair_code()
        code_hash = _hash_token(code.upper())
        with self.workspace.file_lock("edge_pair_codes"):
            data = self._read_json(self.pair_codes_path, {"codes": []})
            codes = [
                c
                for c in (data.get("codes") or [])
                if isinstance(c, dict) and float(c.get("expires_at") or 0) > now_ts and not c.get("used")
            ]
            codes.append(
                {
                    "code_hash": code_hash,
                    "created_at": now_ts,
                    "expires_at": expires_ts,
                    "used": False,
                    "failures": 0,
                }
            )
            data["codes"] = codes[-20:]
            atomic_write_text(self.pair_codes_path, json.dumps(data, ensure_ascii=False, indent=2))
        out: dict[str, Any] = {
            "pair_code": code,
            "ttl_seconds": ttl,
            "expires_at": datetime.fromtimestamp(expires_ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds"),
        }
        if brain_url.strip():
            out["pairing_uri"] = build_pairing_uri(brain_url.strip(), code)
        return out

    def _is_ip_rate_limited(self, client_ip: str) -> bool:
        now_ts = time.time()
        with self._ip_lock:
            dq = self._ip_failures.get(client_ip)
            if not dq:
                return False
            while dq and (now_ts - dq[0]) > _PAIR_IP_WINDOW_SEC:
                dq.popleft()
            return len(dq) >= _PAIR_IP_MAX_FAILURES

    def _record_ip_failure(self, client_ip: str) -> None:
        now_ts = time.time()
        with self._ip_lock:
            dq = self._ip_failures.setdefault(client_ip, deque())
            dq.append(now_ts)
            while dq and (now_ts - dq[0]) > _PAIR_IP_WINDOW_SEC:
                dq.popleft()
            if len(self._ip_failures) > 1024:
                stale = [
                    ip
                    for ip, q in self._ip_failures.items()
                    if not q or (now_ts - q[-1]) > _PAIR_IP_WINDOW_SEC
                ]
                for ip in stale:
                    self._ip_failures.pop(ip, None)

    def redeem_pair_code(
        self,
        pair_req: dict[str, Any],
        *,
        client_ip: str = "127.0.0.1",
    ) -> tuple[int, dict[str, Any]]:
        """Verify one-time pairing code and issue/rotate a per-device Bearer token."""
        if self._is_ip_rate_limited(client_ip):
            return HTTPStatus.TOO_MANY_REQUESTS, {"error": "Too many failed pairing attempts; retry later."}

        submitted_hash = _hash_token(pair_req["pair_code"].strip().upper())
        now_ts = time.time()
        matched = False

        with self.workspace.file_lock("edge_pair_codes"):
            data = self._read_json(self.pair_codes_path, {"codes": []})
            codes = [c for c in (data.get("codes") or []) if isinstance(c, dict)]
            active_codes: list[dict[str, Any]] = []
            for entry in codes:
                if float(entry.get("expires_at") or 0) <= now_ts or entry.get("used"):
                    continue
                if hmac.compare_digest(str(entry.get("code_hash") or ""), submitted_hash):
                    entry["used"] = True
                    matched = True
                    continue
                active_codes.append(entry)

            if not matched:
                # Increment failure counters on remaining active codes; burn codes with >=5 failures
                kept: list[dict[str, Any]] = []
                for entry in active_codes:
                    entry["failures"] = int(entry.get("failures") or 0) + 1
                    if entry["failures"] < _PAIR_MAX_FAILURES_PER_CODE:
                        kept.append(entry)
                active_codes = kept

            data["codes"] = active_codes
            atomic_write_text(self.pair_codes_path, json.dumps(data, ensure_ascii=False, indent=2))

        if not matched:
            self._record_ip_failure(client_ip)
            return HTTPStatus.UNAUTHORIZED, {"error": "Invalid, expired, or already used pairing code."}

        raw_token = _generate_device_token()
        token_hash = _hash_token(raw_token)
        now_iso = utc_now_iso()
        client_fp = pair_req.get("client_fingerprint") or ""

        with self.workspace.file_lock("edge_devices"):
            store = self._read_json(self.devices_path, {"brain_id": "", "devices": {}})
            brain_id = self._ensure_brain_id(store)
            devices = store.setdefault("devices", {})
            if not isinstance(devices, dict):
                devices = {}
                store["devices"] = devices

            # Rotate token in-place when same client_fingerprint re-pairs (prevents zombie devices)
            existing_id = ""
            if client_fp:
                for did, rec in devices.items():
                    if isinstance(rec, dict) and rec.get("client_fingerprint") == client_fp:
                        existing_id = did
                        break

            device_id = existing_id or f"dev_{secrets.token_hex(4)}"
            prior_created = (
                str(devices[existing_id].get("created_at") or now_iso)
                if existing_id and isinstance(devices.get(existing_id), dict)
                else now_iso
            )
            devices[device_id] = {
                "device_id": device_id,
                "client_fingerprint": client_fp,
                "device_name": pair_req["device_name"],
                "platform": pair_req["platform"],
                "edge_version": pair_req["edge_version"],
                "capabilities": list(pair_req.get("capabilities") or []),
                "token_hash": token_hash,
                "created_at": prior_created,
                "paired_at": now_iso,
                "last_seen_at": now_iso,
                "revoked": False,
            }
            atomic_write_text(self.devices_path, json.dumps(store, ensure_ascii=False, indent=2))

        if pair_req.get("self_identities"):
            self.upsert_self_identities(pair_req["self_identities"], device_id=device_id)

        return HTTPStatus.OK, {
            "protocol_version": PROTOCOL_VERSION,
            "device_id": device_id,
            "device_token": raw_token,
            "brain_id": brain_id,
            "accepted_at": now_iso,
        }

    def upsert_self_identities(self, identities: list[dict[str, str]], *, device_id: str = "") -> None:
        if not identities:
            return
        now_iso = utc_now_iso()
        with self.workspace.file_lock("edge_identities"):
            data = self._read_json(self.identities_path, {"identities": {}})
            table = data.setdefault("identities", {})
            if not isinstance(table, dict):
                table = {}
                data["identities"] = table
            for item in identities:
                ch = str(item.get("channel") or "").strip().lower()
                if not ch:
                    continue
                table[ch] = {
                    "channel": ch,
                    "external_id": str(item.get("external_id") or "").strip(),
                    "display_name": str(item.get("display_name") or "").strip(),
                    "verified_by": str(item.get("verified_by") or "edge").strip(),
                    "device_id": device_id,
                    "updated_at": now_iso,
                }
            atomic_write_text(self.identities_path, json.dumps(data, ensure_ascii=False, indent=2))

    def authenticate(self, raw_token: str) -> dict[str, Any] | None:
        tok = (raw_token or "").strip()
        if not tok:
            return None
        candidate_hash = _hash_token(tok)
        store = self._read_json(self.devices_path, {"brain_id": "", "devices": {}})
        devices = store.get("devices")
        if not isinstance(devices, dict):
            return None
        for rec in devices.values():
            if not isinstance(rec, dict) or rec.get("revoked"):
                continue
            stored_hash = str(rec.get("token_hash") or "")
            if stored_hash and hmac.compare_digest(stored_hash, candidate_hash):
                return dict(rec)
        return None

    def touch_device(self, device_id: str) -> None:
        now_iso = utc_now_iso()
        with self.workspace.file_lock("edge_devices"):
            store = self._read_json(self.devices_path, {"brain_id": "", "devices": {}})
            devices = store.get("devices")
            if isinstance(devices, dict) and isinstance(devices.get(device_id), dict):
                devices[device_id]["last_seen_at"] = now_iso
                atomic_write_text(self.devices_path, json.dumps(store, ensure_ascii=False, indent=2))

    def list_devices(self) -> list[dict[str, Any]]:
        store = self._read_json(self.devices_path, {"brain_id": "", "devices": {}})
        devices = store.get("devices")
        if not isinstance(devices, dict):
            return []
        out: list[dict[str, Any]] = []
        for rec in devices.values():
            if not isinstance(rec, dict):
                continue
            safe = {k: v for k, v in rec.items() if k != "token_hash"}
            out.append(safe)
        out.sort(key=lambda r: str(r.get("last_seen_at") or ""), reverse=True)
        return out

    def revoke_device(self, device_id: str) -> bool:
        with self.workspace.file_lock("edge_devices"):
            store = self._read_json(self.devices_path, {"brain_id": "", "devices": {}})
            devices = store.get("devices")
            if not isinstance(devices, dict) or device_id not in devices:
                return False
            devices[device_id]["revoked"] = True
            devices[device_id]["revoked_at"] = utc_now_iso()
            atomic_write_text(self.devices_path, json.dumps(store, ensure_ascii=False, indent=2))
            return True

    def is_device_revoked(self, device_id: str) -> bool:
        store = self._read_json(self.devices_path, {"brain_id": "", "devices": {}})
        devices = store.get("devices")
        if not isinstance(devices, dict):
            return True
        rec = devices.get(device_id)
        if not isinstance(rec, dict):
            return True
        return bool(rec.get("revoked"))

    def has_recently_active_device(self, *, within_seconds: int) -> bool:
        if within_seconds <= 0:
            return False
        now_ts = time.time()
        for dev in self.list_devices():
            if dev.get("revoked"):
                continue
            last_ts = _parse_iso_ts(str(dev.get("last_seen_at") or ""))
            if last_ts > 0 and (now_ts - last_ts) <= within_seconds:
                return True
        return False


class MessageDedupStore:
    """SQLite-backed cross-device message dedup, event idempotency, and unassessed-group sample cooldown."""

    def __init__(self, workspace: Workspace) -> None:
        self.db_path = workspace.root / ".state" / "edge_msg_dedup.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        with self._lock, closing(self._connect()) as conn:
            with conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS seen_messages (
                        dedup_key TEXT PRIMARY KEY,
                        channel TEXT NOT NULL,
                        chat_id TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS seen_events (
                        event_id TEXT PRIMARY KEY,
                        inbox_path TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS pending_policy_samples (
                        policy_key TEXT PRIMARY KEY,
                        sampled_at REAL NOT NULL
                    );
                    """
                )

    @staticmethod
    def message_dedup_key(channel: str, chat_id: str, msg: dict[str, Any]) -> str:
        """Cross-device stable dedup key: prefer platform server_id; fallback to (ts_minute, sender, content_hash)."""
        server_id = str(msg.get("server_id") or "").strip()
        if server_id and server_id != "0":
            return f"{channel}|{chat_id}|s:{server_id}"
        ts_minute = str(msg.get("ts") or "")[:16]
        sender = str(msg.get("sender_id") or msg.get("sender_name") or "").strip().casefold()
        txt_hash = hashlib.sha256(str(msg.get("text") or "").strip().encode("utf-8")).hexdigest()[:16]
        return f"{channel}|{chat_id}|f:{ts_minute}|{sender}|{txt_hash}"

    def check_new_messages(
        self,
        channel: str,
        chat_id: str,
        messages: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], int]:
        """Return (unseen_messages, duplicate_count) without committing yet (prevents loss if disk write fails)."""
        if not messages:
            return [], 0
        new_msgs: list[dict[str, Any]] = []
        dup_cnt = 0
        seen_in_batch: set[str] = set()
        with self._lock, closing(self._connect()) as conn:
            for msg in messages:
                dkey = self.message_dedup_key(channel, chat_id, msg)
                if dkey in seen_in_batch:
                    dup_cnt += 1
                    continue
                row = conn.execute("SELECT 1 FROM seen_messages WHERE dedup_key = ?", (dkey,)).fetchone()
                if row is None:
                    seen_in_batch.add(dkey)
                    new_msgs.append(msg)
                else:
                    dup_cnt += 1
        return new_msgs, dup_cnt

    def record_seen_messages(
        self,
        channel: str,
        chat_id: str,
        messages: list[dict[str, Any]],
    ) -> None:
        """Persist seen message keys after workspace disk ingestion has succeeded."""
        if not messages:
            return
        now_iso = utc_now_iso()
        with self._lock, closing(self._connect()) as conn:
            with conn:
                for msg in messages:
                    dkey = self.message_dedup_key(channel, chat_id, msg)
                    conn.execute(
                        "INSERT OR IGNORE INTO seen_messages(dedup_key, channel, chat_id, created_at) VALUES (?, ?, ?, ?)",
                        (dkey, channel, chat_id, now_iso),
                    )

    def filter_new_messages(
        self,
        channel: str,
        chat_id: str,
        messages: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], int]:
        """Atomically record unseen messages and return (new_messages, deduplicated_count)."""
        if not messages:
            return [], 0
        now_iso = utc_now_iso()
        new_msgs: list[dict[str, Any]] = []
        dup_cnt = 0
        with self._lock, closing(self._connect()) as conn:
            with conn:
                for msg in messages:
                    dkey = self.message_dedup_key(channel, chat_id, msg)
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO seen_messages(dedup_key, channel, chat_id, created_at) VALUES (?, ?, ?, ?)",
                        (dkey, channel, chat_id, now_iso),
                    )
                    if cur.rowcount == 1:
                        new_msgs.append(msg)
                    else:
                        dup_cnt += 1
        return new_msgs, dup_cnt

    def lookup_event(self, event_id: str) -> str | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("SELECT inbox_path FROM seen_events WHERE event_id = ?", (event_id,)).fetchone()
            return str(row[0]) if row else None

    def record_event(self, event_id: str, inbox_path: str) -> None:
        with self._lock, closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO seen_events(event_id, inbox_path, created_at) VALUES (?, ?, ?)",
                    (event_id, inbox_path, utc_now_iso()),
                )

    def is_sample_on_cooldown(
        self,
        channel: str,
        chat_id: str,
        *,
        cooldown_sec: int = _PENDING_POLICY_COOLDOWN_SEC,
    ) -> bool:
        pkey = f"{channel}:{chat_id}"
        now_ts = time.time()
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT sampled_at FROM pending_policy_samples WHERE policy_key = ?",
                (pkey,),
            ).fetchone()
            if not row:
                return False
            return (now_ts - float(row[0])) < cooldown_sec

    def mark_sample_sent(self, channel: str, chat_id: str) -> None:
        pkey = f"{channel}:{chat_id}"
        with self._lock, closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO pending_policy_samples(policy_key, sampled_at) VALUES (?, ?)",
                    (pkey, time.time()),
                )


class EdgeStreamBroker:
    """In-memory SSE broker for presence-aware Edge notifications, multi-device dismissal, and reconnect replay."""

    def __init__(self, *, history_size: int = 200) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[str, set[queue.Queue[tuple[str, str, dict[str, Any]] | None]]] = {}
        self._history: deque[tuple[str, str, dict[str, Any]]] = deque(maxlen=max(20, history_size))
        self._boot_id = secrets.token_hex(4)
        self._seq = 0
        self._closed = False

    def _next_event_id(self) -> str:
        self._seq += 1
        return f"{self._boot_id}_{int(time.time())}_{self._seq}"

    def current_cursor_id(self) -> str:
        with self._lock:
            return f"cursor_{self._boot_id}_{self._seq}"

    @staticmethod
    def _event_seq(eid: str) -> int | None:
        if "_" not in eid:
            return None
        try:
            return int(eid.rsplit("_", 1)[1])
        except ValueError:
            return None

    def active_device_ids(self) -> list[str]:
        with self._lock:
            return [did for did, qset in self._subscribers.items() if qset]

    def subscribe_with_cursor(
        self,
        device_id: str,
        *,
        last_event_id: str = "",
    ) -> tuple[queue.Queue[tuple[str, str, dict[str, Any]] | None], list[tuple[str, str, dict[str, Any]]], str]:
        q: queue.Queue[tuple[str, str, dict[str, Any]] | None] = queue.Queue(maxsize=128)
        replay: list[tuple[str, str, dict[str, Any]]] = []
        with self._lock:
            cursor_id = f"cursor_{self._boot_id}_{self._seq}"
            if self._closed:
                q.put(None)
                return q, [], cursor_id
            self._subscribers.setdefault(device_id, set()).add(q)
            if last_event_id:
                cur_cursor_prefix = f"cursor_{self._boot_id}_"
                cur_event_prefix = f"{self._boot_id}_"
                if last_event_id.startswith(cur_cursor_prefix) or last_event_id.startswith(cur_event_prefix):
                    anchor_seq = self._event_seq(last_event_id)
                    if anchor_seq is not None:
                        for ev in self._history:
                            ev_seq = self._event_seq(ev[0])
                            if ev_seq is not None and ev_seq > anchor_seq:
                                replay.append(ev)
                    else:
                        seen_anchor = False
                        for ev in self._history:
                            if seen_anchor:
                                replay.append(ev)
                            elif ev[0] == last_event_id:
                                seen_anchor = True
                else:
                    # Different server boot nonce (Brain restarted) -> replay buffered events from current boot
                    replay.extend(self._history)
        return q, replay, cursor_id

    def subscribe(
        self,
        device_id: str,
        *,
        last_event_id: str = "",
    ) -> tuple[queue.Queue[tuple[str, str, dict[str, Any]] | None], list[tuple[str, str, dict[str, Any]]]]:
        q, replay, _ = self.subscribe_with_cursor(device_id, last_event_id=last_event_id)
        return q, replay

    def unsubscribe(
        self,
        device_id: str,
        q: queue.Queue[tuple[str, str, dict[str, Any]] | None],
    ) -> None:
        with self._lock:
            qset = self._subscribers.get(device_id)
            if qset:
                qset.discard(q)
                if not qset:
                    self._subscribers.pop(device_id, None)

    def disconnect_device(self, device_id: str) -> None:
        """Immediately terminate all active SSE streams for a revoked device."""
        with self._lock:
            qset = self._subscribers.pop(device_id, None) or set()
            for q in list(qset):
                while True:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        break
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass

    def publish(
        self,
        event_name: str,
        data: dict[str, Any],
        *,
        target_device_ids: list[str] | None = None,
    ) -> list[str]:
        """Broadcast an SSE event to target (or all online) Edge devices. Returns list of notified device_ids."""
        notified: list[str] = []
        with self._lock:
            if self._closed:
                return []
            eid = self._next_event_id()
            frame = (eid, event_name, dict(data))
            self._history.append(frame)
            targets = target_device_ids if target_device_ids is not None else list(self._subscribers.keys())
            for did in targets:
                qset = self._subscribers.get(did)
                if not qset:
                    continue
                delivered_dev = False
                for q in list(qset):
                    try:
                        q.put_nowait(frame)
                        delivered_dev = True
                    except queue.Full:
                        pass
                if delivered_dev:
                    notified.append(did)
        return notified

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for qset in self._subscribers.values():
                for q in list(qset):
                    while True:
                        try:
                            q.get_nowait()
                        except queue.Empty:
                            break
                    try:
                        q.put_nowait(None)
                    except queue.Full:
                        pass
            self._subscribers.clear()


class NotificationRouter:
    """Presence-aware notification router: official Edge primary + optional external app fallback."""

    def __init__(
        self,
        registry: DeviceRegistry,
        broker: EdgeStreamBroker,
        *,
        policy: str = "edge_then_fallback",
        fallback_minutes: int = 5,
    ) -> None:
        self.registry = registry
        self.broker = broker
        self.policy = policy if policy in ("edge_only", "edge_then_fallback", "always_external") else "edge_then_fallback"
        self.fallback_minutes = max(0, int(fallback_minutes))

    def deliver_to_edges(self, item: OutboxItem) -> list[str]:
        """Push an outbox item to active online Edge devices via SSE. Returns list of notified device_ids."""
        payload = {
            "item_id": item.id,
            "kind": item.kind,
            "urgency": item.urgency,
            "title": item.title,
            "body": item.body,
            "related_thread": item.related_thread,
            "delivered_at": item.delivered_at or utc_now_iso(),
            "actions": ["accept", "defer", "dismiss"],
        }
        return self.broker.publish("outbox_push", payload)

    def broadcast_resolved(self, item_id: str, *, resolved_by_device: str = "") -> list[str]:
        return self.broker.publish(
            "outbox_resolved",
            {"item_id": item_id, "resolved_by_device": resolved_by_device},
        )

    def broadcast_pocket_count(self, count: int) -> list[str]:
        return self.broker.publish("pocket_update", {"on_next_chat_count": max(0, int(count))})

    def should_deliver_external(self, *, edge_notified_devices: list[str]) -> bool:
        """Decide whether external app channels (Feishu/Telegram/Webhook) should also receive this push."""
        if self.policy == "edge_only":
            return False
        if self.policy == "always_external":
            return True
        # edge_then_fallback: skip external app if an Edge device received the push or was active recently
        if edge_notified_devices:
            return False
        if self.broker.active_device_ids():
            return False
        if self.registry.has_recently_active_device(within_seconds=self.fallback_minutes * 60):
            return False
        return True


def _render_chat_day_markdown(
    *,
    channel: str,
    chat_id: str,
    chat_name: str,
    is_group: bool,
    member_count: int,
    date_label: str,
    messages: list[dict[str, Any]],
) -> tuple[str, list[str], int, int, list[int], str, str]:
    """Render structured chat messages into canonical Better Me Markdown (compatible with voice.py & chat_policy.py)."""
    my_cnt = 0
    mention_cnt = 0
    highlight_indices: list[int] = []
    sender_counts: Counter[str] = Counter()
    all_lines: list[str] = []

    for idx, m in enumerate(messages):
        ts_raw = str(m.get("ts") or "")
        time_short = ts_raw[11:16] if len(ts_raw) >= 16 and ts_raw[10] in ("T", " ") else ts_raw[-8:]
        is_self = bool(m.get("is_self"))
        is_mention = bool(m.get("is_mention_me"))
        speaker_name = str(m.get("sender_name") or m.get("sender_id") or "Unknown").strip()
        speaker_label = "**我**" if is_self else speaker_name
        if is_self:
            my_cnt += 1
            highlight_indices.append(idx)
        else:
            sender_counts[speaker_name] += 1
            if is_mention:
                mention_cnt += 1
                highlight_indices.append(idx)
        reply_to = str(m.get("reply_to") or "").strip()
        reply_part = f" (回复 {reply_to[:80]})" if reply_to else ""
        text_clean = " ".join(str(m.get("text") or "").splitlines()).strip()
        all_lines.append(f"- [{time_short}] {speaker_label}{reply_part}: {text_clean}")

    total = len(messages)
    kind_label = "群聊" if is_group else "私聊"
    member_part = f"，群人数 {member_count}" if is_group and member_count > 0 else ""
    participation_fact = (
        f"共 {total} 条消息，本人发言 {my_cnt} 条，被@或回复 {mention_cnt} 次{member_part}"
    )
    top_senders = "、".join(f"{name}({cnt})" for name, cnt in sender_counts.most_common(5))

    header = [
        f"# {channel} {kind_label}：{chat_name}",
        "",
        f"- channel: `{channel}`",
        f"- chat_id: `{chat_id}`",
        f"- 日期：{date_label}",
        f"- 客观参与事实：{participation_fact}",
    ]
    if top_senders:
        header.append(f"- 活跃发言人：{top_senders}")
    header.append("")
    full_body = "\n".join(header + all_lines)
    return full_body, all_lines, my_cnt, mention_cnt, highlight_indices, participation_fact, top_senders


class BrainAPIService:
    """Core protocol handler backing the Brain HTTP server (independently testable without sockets)."""

    def __init__(
        self,
        workspace: Workspace,
        config: Config,
        *,
        on_wakeup: Callable[[], None] | None = None,
        on_config_saved: Callable[[], None] | None = None,
        engine_factory: Callable[[], BetterMeEngine] | None = None,
        router: NotificationRouter | None = None,
        env_file: Path | None = None,
        release_fetcher: Callable[[], dict[str, Any]] | None = None,
        runtime_bundle_fetcher: Callable[[str], tuple[bytes, str]] | None = None,
    ) -> None:
        self.workspace = workspace
        self.config = config
        self.workspace.init()
        self.registry = DeviceRegistry(workspace)
        self.dedup = MessageDedupStore(workspace)
        self.broker = router.broker if router is not None else EdgeStreamBroker()
        self.router = router or NotificationRouter(
            self.registry,
            self.broker,
            policy=config.notify_policy,
            fallback_minutes=config.edge_fallback_minutes,
        )
        self._external_on_config_saved = on_config_saved
        self.setup = SetupController(
            workspace,
            config,
            self.registry,
            env_file=env_file,
            listen_port=config.brain_api_port,
            on_config_saved=self._handle_config_saved,
            on_device_revoked=self.broker.disconnect_device,
        )
        self.on_wakeup = on_wakeup
        self._engine_factory = engine_factory
        self._chat_engine: BetterMeEngine | None = None
        self._chat_lock = threading.Lock()
        self._last_wake_at: str = ""
        self._release_fetcher = release_fetcher or (lambda: fetch_latest_github_release(timeout_sec=10.0))
        self._release_cache_lock = threading.Lock()
        self._release_cache_ts: float = 0.0
        self._release_cache_data: dict[str, Any] | None = None
        self._runtime_bundle_fetcher = runtime_bundle_fetcher
        self._runtime_bundle_lock = threading.Lock()
        self._runtime_bundle_cache: dict[str, Any] | None = None

    def _handle_config_saved(self) -> None:
        new_cfg = self.setup.current_config()
        self.config = new_cfg
        self.router.policy = new_cfg.notify_policy
        self.router.fallback_minutes = new_cfg.edge_fallback_minutes
        with self._chat_lock:
            self._chat_engine = None
        if self._external_on_config_saved is not None:
            self._external_on_config_saved()

    def set_last_wake_at(self, iso_ts: str) -> None:
        self._last_wake_at = iso_ts

    def _list_pocket_items(self) -> list[OutboxItem]:
        return [
            it
            for it in self.workspace.list_outbox(status="pending")
            if getattr(it, "delivery_mode", "push") == "on_next_chat"
        ]

    def _trigger_wakeup(self) -> bool:
        self.workspace.touch_wake_signal()
        if self.on_wakeup is not None:
            try:
                self.on_wakeup()
                return True
            except Exception:  # noqa: BLE001
                return False
        return True

    def _get_chat_engine(self) -> BetterMeEngine:
        if self._chat_engine is None:
            if self._engine_factory is not None:
                self._chat_engine = self._engine_factory()
            else:
                self._chat_engine = BetterMeEngine(self.workspace, self.config)
        return self._chat_engine

    def handle_pair(self, raw_payload: Any, *, client_ip: str = "127.0.0.1") -> tuple[int, dict[str, Any]]:
        try:
            req = validate_pair_request(raw_payload)
        except ProtocolValidationError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        return self.registry.redeem_pair_code(req, client_ip=client_ip)

    def handle_latest_release(
        self,
        device: dict[str, Any],
        *,
        force_refresh: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        """Proxy GitHub Releases latest metadata for paired Edge devices (with 5-min TTL cache)."""
        did = str(device.get("device_id") or "")
        if did:
            self.registry.touch_device(did)

        now = time.monotonic()
        cache_ttl = 30.0 if force_refresh else 300.0
        with self._release_cache_lock:
            if self._release_cache_data is not None and (now - self._release_cache_ts) < cache_ttl:
                return HTTPStatus.OK, {"ok": True, "source": "brain_proxy", "cached": True, **self._release_cache_data}

        try:
            data = self._release_fetcher()
        except Exception as exc:  # noqa: BLE001
            safe_err, _ = redact_secrets(str(exc))
            with self._release_cache_lock:
                if self._release_cache_data is not None and (now - self._release_cache_ts) < 86_400.0:
                    return HTTPStatus.OK, {
                        "ok": True,
                        "source": "brain_proxy",
                        "cached": True,
                        "stale": True,
                        **self._release_cache_data,
                    }
            return HTTPStatus.BAD_GATEWAY, {
                "ok": False,
                "error": f"Failed to fetch latest release from GitHub: {safe_err[:240]}",
            }

        with self._release_cache_lock:
            self._release_cache_data = dict(data)
            self._release_cache_ts = time.monotonic()
        return HTTPStatus.OK, {"ok": True, "source": "brain_proxy", "cached": False, **data}

    def handle_runtime_bundle(
        self,
        device: dict[str, Any],
        *,
        tag_name: str,
    ) -> tuple[int, dict[str, Any]]:
        """Proxy verified `BetterMe-Edge-runtime.zip` + `.sha256` from GitHub Releases for paired Edge devices."""
        did = str(device.get("device_id") or "")
        if did:
            self.registry.touch_device(did)

        clean_tag = (tag_name or "").strip()
        if not clean_tag or not re.match(r"^[A-Za-z0-9._-]+$", clean_tag):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid tag parameter"}

        now = time.monotonic()
        with self._runtime_bundle_lock:
            cached = self._runtime_bundle_cache
            if (
                cached is not None
                and cached.get("tag_name") == clean_tag
                and (now - float(cached.get("fetched_at") or 0.0)) < 600.0
            ):
                return HTTPStatus.OK, {
                    "ok": True,
                    "source": "brain_proxy",
                    "cached": True,
                    "tag_name": clean_tag,
                    "sha256": cached["sha256"],
                    "zip_b64": cached["zip_b64"],
                }

        def _dl(url: str, max_bytes: int) -> bytes:
            if not is_safe_release_url(url):
                raise ValueError(f"Unsafe release URL: {url!r}")
            req = urllib.request.Request(url, headers={"User-Agent": "better-me-updater/1"}, method="GET")
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                chunks: list[bytes] = []
                total = 0
                while True:
                    buf = resp.read(65536)
                    if not buf:
                        break
                    total += len(buf)
                    if total > max_bytes:
                        raise ValueError("Runtime bundle exceeds size limit")
                    chunks.append(buf)
                return b"".join(chunks)

        try:
            if self._runtime_bundle_fetcher is not None:
                zip_bytes, sha_text = self._runtime_bundle_fetcher(clean_tag)
            else:
                repo = get_release_repo()
                base = f"https://github.com/{repo}/releases/download/{clean_tag}"
                sha_text = _dl(f"{base}/BetterMe-Edge-runtime.sha256", 4096).decode("utf-8", errors="replace")
                zip_bytes = _dl(f"{base}/BetterMe-Edge-runtime.zip", 5 * 1024 * 1024)
            m = re.search(r"\b([0-9a-fA-F]{64})\b", sha_text or "")
            if not m:
                raise ValueError("Invalid SHA-256 file")
            expected = m.group(1).lower()
            actual = hashlib.sha256(zip_bytes).hexdigest().lower()
            if not hmac.compare_digest(actual, expected):
                raise ValueError("SHA-256 mismatch on fetched runtime bundle")
            zip_b64 = base64.b64encode(zip_bytes).decode("ascii")
        except Exception as exc:  # noqa: BLE001
            safe_err, _ = redact_secrets(str(exc))
            return HTTPStatus.BAD_GATEWAY, {
                "ok": False,
                "error": f"Failed to fetch runtime bundle for {clean_tag}: {safe_err[:240]}",
            }

        with self._runtime_bundle_lock:
            self._runtime_bundle_cache = {
                "tag_name": clean_tag,
                "sha256": actual,
                "zip_b64": zip_b64,
                "fetched_at": time.monotonic(),
            }
        return HTTPStatus.OK, {
            "ok": True,
            "source": "brain_proxy",
            "cached": False,
            "tag_name": clean_tag,
            "sha256": actual,
            "zip_b64": zip_b64,
        }

    def handle_health(self, device: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        base: dict[str, Any] = {
            "status": "ok",
            "protocol_version": PROTOCOL_VERSION,
            "min_edge_protocol": MIN_EDGE_PROTOCOL,
            "brain_version": BETTER_ME_VERSION,
            "server_time": utc_now_iso(),
        }
        if device is not None:
            did = str(device.get("device_id") or "")
            if did:
                self.registry.touch_device(did)
            digest = self.workspace.get_digest_status()
            if digest.get("paused_error"):
                digest["paused_error"] = redact_secrets(str(digest["paused_error"]))[0]
            feishu_configured = bool(
                (self.config.feishu_app_id and self.config.feishu_app_secret)
                or self.config.feishu_relay_url
            )
            feishu_authorized = (self.workspace.root / ".state" / "feishu_tokens.json").is_file()
            base.update(
                {
                    "device_id": did,
                    "brain_id": self.registry.get_brain_id(),
                    "inbox_pending": len(self.workspace.list_inbox()),
                    "on_next_chat_count": len(self._list_pocket_items()),
                    "active_edge_devices": self.broker.active_device_ids(),
                    "last_wake_at": self._last_wake_at,
                    "digest_status": digest,
                    "cloud_sources": {
                        "feishu": {
                            "configured": feishu_configured,
                            "authorized": feishu_authorized,
                        }
                    },
                }
            )
        return HTTPStatus.OK, base

    def handle_ingest_chat_batch(
        self,
        raw_payload: Any,
        *,
        device: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        try:
            batch = validate_chat_batch(raw_payload)
        except ProtocolValidationError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

        did = str(device.get("device_id") or "")
        if did:
            self.registry.touch_device(did)

        channel = batch["channel"]
        chat_id = batch["chat_id"]
        chat_name = batch["chat_name"]
        is_group = batch["is_group"]
        member_count = batch["member_count"]
        is_bootstrap = batch["is_bootstrap"]
        sensitivity = batch["sensitivity"]

        # Check unseen messages per day first (commit to seen_messages only AFTER workspace writes succeed!)
        filtered_days: list[dict[str, Any]] = []
        total_ingested = 0
        total_dedup = 0
        for day_entry in batch["days"]:
            new_msgs, dup_cnt = self.dedup.check_new_messages(channel, chat_id, day_entry["messages"])
            total_dedup += dup_cnt
            if new_msgs:
                total_ingested += len(new_msgs)
                filtered_days.append({"date_label": day_entry["date_label"], "messages": new_msgs})

        if not filtered_days:
            return HTTPStatus.OK, {
                "batch_id": batch["batch_id"],
                "status": "duplicate",
                "routing_mode": "duplicate",
                "ingested_messages": 0,
                "deduplicated_messages": total_dedup,
                "wake_triggered": False,
            }

        extra_tags = ["edge", f"device:{did}"] if did else ["edge"]
        if is_bootstrap:
            extra_tags.append("bootstrap")

        source_label = f"{channel}:{'group' if is_group else 'p2p'}"
        store = ChatPolicyStore(self.workspace)
        routing_mode = "inbox"
        wake_needed = False

        if not is_group:
            # Direct / P2P chat always enters inbox/ (realtime fast-lane or bootstrap lane)
            for day_entry in filtered_days:
                d_label = day_entry["date_label"]
                msgs = day_entry["messages"]
                full_body, _, my_cnt, _, _, _, _ = _render_chat_day_markdown(
                    channel=channel,
                    chat_id=chat_id,
                    chat_name=chat_name,
                    is_group=False,
                    member_count=0,
                    date_label=d_label,
                    messages=msgs,
                )
                actor = "user" if my_cnt > 0 else "other"
                _, created = ingest_text(
                    self.workspace,
                    full_body,
                    source=source_label,
                    actor=actor,
                    title=f"{channel}-p2p-{chat_name}-{d_label}",
                    timestamp=msgs[-1]["ts"],
                    sensitivity=sensitivity,
                    tags=[*extra_tags, "p2p"],
                )
                if created:
                    wake_needed = True
            routing_mode = "inbox"
        else:
            pol = store.get(channel, chat_id)
            total_batch_msgs = sum(len(d["messages"]) for d in filtered_days)
            total_batch_days = len(filtered_days)

            # Unassessed group (multi-day, bootstrap, or active cooldown): prevent repeated sampling before policy is set
            if pol is None and (
                total_batch_days > 1 or is_bootstrap or self.dedup.is_sample_on_cooldown(channel, chat_id)
            ):
                on_cooldown = self.dedup.is_sample_on_cooldown(channel, chat_id)
                if on_cooldown:
                    # Already sent an exploration sample while awaiting LLM set_chat_policy -> direct archive (0 tokens)
                    for day_entry in filtered_days:
                        d_label = day_entry["date_label"]
                        msgs = day_entry["messages"]
                        full_body, _, my_cnt, _, _, _, _ = _render_chat_day_markdown(
                            channel=channel,
                            chat_id=chat_id,
                            chat_name=chat_name,
                            is_group=True,
                            member_count=member_count,
                            date_label=d_label,
                            messages=msgs,
                        )
                        ingest_text(
                            self.workspace,
                            full_body,
                            source=source_label,
                            actor="user" if my_cnt > 0 else "other",
                            title=f"{channel}-group-{chat_name}-{d_label}",
                            timestamp=msgs[-1]["ts"],
                            sensitivity=sensitivity,
                            tags=[*extra_tags, "group", "sample_cooldown_archive"],
                            direct_archive=True,
                        )
                    routing_mode = "archive_direct"
                else:
                    # Archive earlier days directly, collect highlights, and route newest day via route_group_messages
                    extra_archive_paths: list[str] = []
                    earlier_highlights: list[str] = []
                    for earlier in filtered_days[:-1]:
                        d_label = earlier["date_label"]
                        msgs = earlier["messages"]
                        full_body, all_lines, my_cnt, _, hl_idx, _, _ = _render_chat_day_markdown(
                            channel=channel,
                            chat_id=chat_id,
                            chat_name=chat_name,
                            is_group=True,
                            member_count=member_count,
                            date_label=d_label,
                            messages=msgs,
                        )
                        arch_rel, _ = ingest_text(
                            self.workspace,
                            full_body,
                            source=source_label,
                            actor="user" if my_cnt > 0 else "other",
                            title=f"{channel}-group-{chat_name}-{d_label}",
                            timestamp=msgs[-1]["ts"],
                            sensitivity=sensitivity,
                            tags=[*extra_tags, "group"],
                            direct_archive=True,
                        )
                        extra_archive_paths.append(arch_rel)
                        for hi in hl_idx:
                            if 0 <= hi < len(all_lines):
                                earlier_highlights.append(f"[{d_label}] {all_lines[hi]}")

                    newest = filtered_days[-1]
                    d_label = newest["date_label"]
                    msgs = newest["messages"]
                    full_body, all_lines, my_cnt, mention_cnt, hl_idx, part_fact, top_senders = _render_chat_day_markdown(
                        channel=channel,
                        chat_id=chat_id,
                        chat_name=chat_name,
                        is_group=True,
                        member_count=member_count,
                        date_label=d_label,
                        messages=msgs,
                    )
                    res = route_group_messages(
                        workspace=self.workspace,
                        store=store,
                        channel=channel,
                        chat_id=chat_id,
                        chat_name=chat_name,
                        date_label=d_label,
                        participation_fact=part_fact,
                        full_body=full_body,
                        all_lines=all_lines,
                        my_cnt=my_cnt,
                        mention_cnt=mention_cnt,
                        highlight_indices=hl_idx,
                        top_senders=top_senders,
                        source=source_label,
                        actor="user" if my_cnt > 0 else "other",
                        title=f"{channel}-group-{chat_name}-{d_label}",
                        sample_title=f"{channel}-group-sample-{chat_name}-{d_label}",
                        timestamp=msgs[-1]["ts"],
                        sensitivity=sensitivity,
                        force_sample=(total_batch_msgs > 40 or total_batch_days > 1),
                        earlier_highlight_lines=earlier_highlights,
                        extra_archive_paths=extra_archive_paths,
                        total_batch_msgs=total_batch_msgs,
                        total_batch_days=total_batch_days,
                        extra_tags=[*extra_tags, "group"],
                    )
                    routing_mode = str(res.get("mode") or "inbox")
                    if routing_mode == "sample":
                        self.dedup.mark_sample_sent(channel, chat_id)
                    if res.get("created_inbox"):
                        wake_needed = True
            else:
                for day_entry in filtered_days:
                    d_label = day_entry["date_label"]
                    msgs = day_entry["messages"]
                    full_body, all_lines, my_cnt, mention_cnt, hl_idx, part_fact, top_senders = _render_chat_day_markdown(
                        channel=channel,
                        chat_id=chat_id,
                        chat_name=chat_name,
                        is_group=True,
                        member_count=member_count,
                        date_label=d_label,
                        messages=msgs,
                    )
                    res = route_group_messages(
                        workspace=self.workspace,
                        store=store,
                        channel=channel,
                        chat_id=chat_id,
                        chat_name=chat_name,
                        date_label=d_label,
                        participation_fact=part_fact,
                        full_body=full_body,
                        all_lines=all_lines,
                        my_cnt=my_cnt,
                        mention_cnt=mention_cnt,
                        highlight_indices=hl_idx,
                        top_senders=top_senders,
                        source=source_label,
                        actor="user" if my_cnt > 0 else "other",
                        title=f"{channel}-group-{chat_name}-{d_label}",
                        sample_title=f"{channel}-group-sample-{chat_name}-{d_label}",
                        timestamp=msgs[-1]["ts"],
                        sensitivity=sensitivity,
                        extra_tags=[*extra_tags, "group"],
                    )
                    routing_mode = str(res.get("mode") or routing_mode)
                    if routing_mode == "sample":
                        self.dedup.mark_sample_sent(channel, chat_id)
                    if res.get("created_inbox"):
                        wake_needed = True

        # Commit dedup keys only after all disk ingest/archive writes completed cleanly
        for day_entry in filtered_days:
            self.dedup.record_seen_messages(channel, chat_id, day_entry["messages"])

        wake_triggered = self._trigger_wakeup() if wake_needed else False
        return HTTPStatus.OK, {
            "batch_id": batch["batch_id"],
            "status": "accepted",
            "routing_mode": routing_mode,
            "ingested_messages": total_ingested,
            "deduplicated_messages": total_dedup,
            "wake_triggered": wake_triggered,
        }

    def handle_ingest_events(
        self,
        raw_payload: Any,
        *,
        device: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        try:
            events = normalize_events_request(raw_payload)
        except ProtocolValidationError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

        did = str(device.get("device_id") or "")
        if did:
            self.registry.touch_device(did)

        results: list[dict[str, Any]] = []
        any_created = False
        for evt in events:
            eid = evt["event_id"]
            existing = self.dedup.lookup_event(eid)
            if existing is not None:
                results.append({"event_id": eid, "status": "duplicate", "inbox_path": existing})
                continue

            tags = list(evt.get("tags") or [])
            if evt.get("kind") and evt["kind"] not in tags:
                tags.append(evt["kind"])
            if did:
                tags.append(f"device:{did}")

            body = evt["content"]
            meta = evt.get("metadata") or {}
            if meta:
                meta_lines = [f"- {k}: {json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v}" for k, v in list(meta.items())[:12]]
                if meta_lines and not body.lstrip().startswith("## "):
                    body = "## 元数据\n" + "\n".join(meta_lines) + "\n\n" + body

            rel_path, created = ingest_text(
                self.workspace,
                body,
                source=evt["source"],
                actor=evt["actor"],
                title=evt["title"],
                timestamp=evt["timestamp"],
                sensitivity=evt["sensitivity"],
                tags=tags,
                deduplicate=True,
            )
            self.dedup.record_event(eid, rel_path)
            if created:
                any_created = True
                results.append({"event_id": eid, "status": "accepted", "inbox_path": rel_path})
            else:
                results.append({"event_id": eid, "status": "duplicate", "inbox_path": rel_path})

        wake_triggered = self._trigger_wakeup() if any_created else False
        return HTTPStatus.OK, {"results": results, "wake_triggered": wake_triggered}

    def handle_ingest_contacts(
        self,
        raw_payload: Any,
        *,
        device: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        try:
            req = validate_contacts_request(raw_payload)
        except ProtocolValidationError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

        did = str(device.get("device_id") or "")
        if did:
            self.registry.touch_device(did)

        if req.get("self_identity"):
            self.registry.upsert_self_identities([req["self_identity"]], device_id=did)

        channel = req["channel"]
        id_key = {"wechat": "wechat_id", "feishu": "feishu_open_id"}.get(channel, "other")
        adapted: list[dict[str, Any]] = []
        for c in req["contacts"]:
            aliases = list(c.get("aliases") or [])
            if c.get("remark") and c["remark"] != c["display_name"]:
                aliases.append(c["display_name"])
                primary_name = c["remark"]
            else:
                primary_name = c["display_name"]
            adapted.append(
                {
                    "id_key": id_key,
                    "external_id": c["external_id"],
                    "display_name": primary_name,
                    "aliases": aliases,
                    "chats": c.get("chats") or [],
                    "small_chats": c.get("small_chats") or [],
                    "sensitivity": c.get("sensitivity") or req.get("sensitivity") or "normal",
                }
            )

        graph = PeopleGraph(self.workspace)
        stats = graph.import_connector_contacts(adapted, channel=channel)
        return HTTPStatus.OK, {
            "merged": int(stats.get("created", 0)) + int(stats.get("updated", 0)),
            "created": int(stats.get("created", 0)),
            "updated": int(stats.get("updated", 0)),
            "skipped": int(stats.get("skipped", 0)),
        }

    def handle_chat(
        self,
        raw_payload: Any,
        *,
        device: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        try:
            req = validate_chat_request(raw_payload)
        except ProtocolValidationError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

        did = str(device.get("device_id") or "")
        if did:
            self.registry.touch_device(did)

        now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        try:
            with self._chat_lock:
                before_pocket_ids = {it.id for it in self._list_pocket_items()}
                engine = self._get_chat_engine()
                res = engine.chat(req["text"], channel=f"edge:{did or 'unknown'}", current_time=now_iso)
                after_pocket_ids = {it.id for it in self._list_pocket_items()}
        except (LLMError, ValueError, RuntimeError) as exc:
            safe_err, _ = redact_secrets(str(exc))
            return HTTPStatus.BAD_GATEWAY, {"error": safe_err[:300]}
        consumed = sorted(before_pocket_ids - after_pocket_ids)
        if len(after_pocket_ids) != len(before_pocket_ids):
            self.router.broadcast_pocket_count(len(after_pocket_ids))

        return HTTPStatus.OK, {
            "reply": (res.reply or "").strip(),
            "steps_used": res.steps_used,
            "consumed_pocket_ids": consumed,
            "replied_at": utc_now_iso(),
        }

    def handle_outbox_feedback(
        self,
        item_id: str,
        raw_payload: Any,
        *,
        device: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        try:
            req = validate_feedback_request(raw_payload)
        except ProtocolValidationError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

        did = str(device.get("device_id") or "")
        if did:
            self.registry.touch_device(did)

        try:
            res = record_user_feedback(
                self.workspace,
                item_id,
                action=req["action"],
                note=req["note"],
                deliver_after=req["deliver_after"],
            )
        except FileNotFoundError:
            return HTTPStatus.NOT_FOUND, {"error": f"Outbox item not found: {item_id!r}"}
        except (PermissionDeniedError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

        self.router.broadcast_resolved(item_id, resolved_by_device=did)
        self.router.broadcast_pocket_count(len(self._list_pocket_items()))
        if res.get("inbox_path"):
            self._trigger_wakeup()
        return HTTPStatus.OK, {
            "item_id": item_id,
            "status": res["item"]["status"],
            "updated": True,
        }

    def handle_query_search(
        self,
        raw_payload: Any,
        *,
        device: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """Read-only FTS5 timeline & memory search for Edge MCP clients (strictly sanitized, no local_only leak)."""
        try:
            req = validate_query_search_request(raw_payload)
        except ProtocolValidationError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

        did = str(device.get("device_id") or "")
        if did:
            self.registry.touch_device(did)

        idx = TimelineIndex(self.workspace)
        hits = idx.search(
            req["query"],
            scope=req["scope"],
            source=req["source"],
            actor=req["actor"],
            days=req["days"],
            limit=req["limit"],
            is_local_model=False,
        )
        safe_hits: list[dict[str, Any]] = []
        for h in hits:
            snippet, _ = redact_secrets(str(h.get("snippet") or ""))
            start_line = int(h.get("start_line") or h.get("line") or 1)
            end_line = int(h.get("end_line") or start_line)
            lr = str(h.get("line_range") or "")
            if "-" in lr:
                p1, p2 = lr.split("-", 1)
                if p1.isdigit() and p2.isdigit():
                    start_line, end_line = int(p1), int(p2)
            safe_hits.append(
                {
                    "path": str(h.get("path") or ""),
                    "source": str(h.get("source") or ""),
                    "actor": str(h.get("actor") or ""),
                    "timestamp": str(h.get("timestamp") or h.get("date") or ""),
                    "start_line": start_line,
                    "end_line": end_line,
                    "snippet": snippet,
                }
            )
        return HTTPStatus.OK, {"ok": True, "query": req["query"], "hits": safe_hits}

    def handle_query_context(
        self,
        raw_payload: Any,
        *,
        device: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """Read-only curated memory, active threads, cold topics, and PeopleGraph lookup for Edge MCP."""
        try:
            req = validate_query_context_request(raw_payload)
        except ProtocolValidationError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

        did = str(device.get("device_id") or "")
        if did:
            self.registry.touch_device(did)

        section_map = {
            "threads": "threads.md",
            "principles": "memory/principles.md",
            "self": "memory/self.md",
            "recent": "memory/recent.md",
            "interests": "memory/interests.md",
        }
        out: dict[str, Any] = {"ok": True, "sections": {}}

        for sec in req["sections"]:
            if sec == "topics":
                topics_dir = self.workspace.memory_dir / "topics"
                visible_topics: list[str] = []
                if topics_dir.is_dir():
                    for p in sorted(topics_dir.glob("*.md")):
                        if not p.is_file():
                            continue
                        try:
                            t_meta, _ = parse_frontmatter(p.read_text(encoding="utf-8", errors="replace")[:4096])
                            if not check_privacy_for_model(t_meta, is_local_model=False, rel_path=f"memory/topics/{p.name}").allowed:
                                continue
                        except OSError:
                            continue
                        visible_topics.append(p.name)
                out["topics"] = visible_topics
                continue
            rel = section_map.get(sec)
            if not rel:
                continue
            fp = self.workspace.root / rel
            if not fp.is_file():
                out["sections"][sec] = ""
                continue
            raw_txt = fp.read_text(encoding="utf-8", errors="replace")
            meta, _ = parse_frontmatter(raw_txt)
            if not check_privacy_for_model(meta, is_local_model=False, rel_path=rel).allowed:
                out["sections"][sec] = "[BLOCKED: local_only]"
                continue
            clean_txt, _ = redact_secrets(raw_txt)
            out["sections"][sec] = clean_txt[:16000]

        if req["topic_name"]:
            tname = req["topic_name"].strip()
            if not tname.endswith(".md"):
                tname += ".md"
            if "/" in tname or "\\" in tname or ".." in tname:
                return HTTPStatus.BAD_REQUEST, {"error": "Invalid topic_name"}
            rel_topic = f"memory/topics/{tname}"
            try:
                target = safe_resolve(self.workspace.root, rel_topic)
            except PermissionDeniedError as exc:
                return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
            if not target.is_file():
                out["topic"] = {"name": tname, "found": False, "content": ""}
            else:
                raw_t = target.read_text(encoding="utf-8", errors="replace")
                meta_t, _ = parse_frontmatter(raw_t)
                if not check_privacy_for_model(meta_t, is_local_model=False, rel_path=rel_topic).allowed:
                    out["topic"] = {"name": tname, "found": True, "blocked": True, "content": ""}
                else:
                    clean_t, _ = redact_secrets(raw_t)
                    out["topic"] = {"name": tname, "found": True, "content": clean_t[:20000]}

        if req["person_query"]:
            pg = PeopleGraph(self.workspace)
            out["person"] = pg.lookup_person(
                req["person_query"],
                depth=req["person_depth"],
                is_local_model=False,
            )

        return HTTPStatus.OK, out

    def handle_query_overview(
        self,
        *,
        device: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """Read-only Brain transparency snapshot for native Edge clients (threads, recent, runs, chat policies)."""
        did = str(device.get("device_id") or "")
        if did:
            self.registry.touch_device(did)

        digest = self.workspace.get_digest_status()
        if digest.get("paused_error"):
            digest["paused_error"] = redact_secrets(str(digest["paused_error"]))[0]

        section_map = {
            "threads": "threads.md",
            "recent": "memory/recent.md",
            "principles": "memory/principles.md",
            "self": "memory/self.md",
        }
        sections: dict[str, str] = {}
        for sec, rel in section_map.items():
            fp = self.workspace.root / rel
            if not fp.is_file():
                sections[sec] = ""
                continue
            raw_txt = fp.read_text(encoding="utf-8", errors="replace")
            meta, _ = parse_frontmatter(raw_txt)
            if not check_privacy_for_model(meta, is_local_model=False, rel_path=rel).allowed:
                sections[sec] = "[BLOCKED: local_only]"
                continue
            clean_txt, _ = redact_secrets(raw_txt)
            sections[sec] = clean_txt[:16000]

        topics_dir = self.workspace.memory_dir / "topics"
        visible_topics: list[str] = []
        if topics_dir.is_dir():
            for p in sorted(topics_dir.glob("*.md")):
                if not p.is_file():
                    continue
                try:
                    t_meta, _ = parse_frontmatter(p.read_text(encoding="utf-8", errors="replace")[:4096])
                    if not check_privacy_for_model(t_meta, is_local_model=False, rel_path=f"memory/topics/{p.name}").allowed:
                        continue
                except OSError:
                    continue
                visible_topics.append(p.name)

        raw_runs = self.workspace.read_telemetry("runs", limit=15)
        recent_runs: list[dict[str, Any]] = []
        for rec in reversed(raw_runs):
            if not isinstance(rec, dict):
                continue
            summary = redact_secrets(str(rec.get("summary") or ""))[0][:600]
            usage = rec.get("usage") if isinstance(rec.get("usage"), dict) else {}
            files_mod = [str(f) for f in (rec.get("files_modified") or []) if isinstance(f, str)][:12]
            outbox_acts = [str(a) for a in (rec.get("outbox_actions") or []) if isinstance(a, str)][:8]
            recent_runs.append(
                {
                    "timestamp": str(rec.get("timestamp") or ""),
                    "trigger": str(rec.get("trigger") or ""),
                    "duration_ms": int(rec.get("duration_ms") or 0),
                    "files_modified": files_mod,
                    "outbox_actions": outbox_acts,
                    "summary": summary,
                    "total_tokens": int(usage.get("total_tokens") or 0),
                }
            )

        policy_rank = {"full": 0, "mentions_only": 1, "archive_only": 2}
        policies_raw = ChatPolicyStore(self.workspace).load_all().values()
        chat_policies: list[dict[str, Any]] = []
        for pol in sorted(policies_raw, key=lambda x: (policy_rank.get(x.policy, 9), x.channel, x.chat_name or x.chat_id)):
            chat_policies.append(
                {
                    "channel": pol.channel,
                    "chat_id": pol.chat_id,
                    "chat_name": redact_secrets(pol.chat_name or pol.chat_id)[0],
                    "policy": pol.policy,
                    "reason": redact_secrets(pol.reason)[0][:240],
                    "updated_at": pol.updated_at,
                    "updated_by": pol.updated_by,
                }
            )

        return HTTPStatus.OK, {
            "ok": True,
            "digest_status": digest,
            "sections": sections,
            "topics": visible_topics,
            "recent_runs": recent_runs,
            "chat_policies": chat_policies,
            "token_usage": self.workspace.summarize_token_usage(),
        }


def _read_bounded_json_body(handler: BaseHTTPRequestHandler) -> tuple[int | None, Any]:
    """Read request body enforcing MAX_REQUEST_BYTES & MAX_DECOMPRESSED_BYTES (gzip bomb safe)."""
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except ValueError:
        handler.close_connection = True
        return HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length header"}
    if length <= 0:
        handler.close_connection = True
        return HTTPStatus.BAD_REQUEST, {"error": "Empty request body"}
    if length > MAX_REQUEST_BYTES:
        handler.close_connection = True
        return HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": f"Payload exceeds {MAX_REQUEST_BYTES} bytes"}

    raw_bytes = handler.rfile.read(length)
    enc = (handler.headers.get("Content-Encoding") or "").strip().lower()
    if enc == "gzip":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes)) as gz:
                expanded = gz.read(MAX_DECOMPRESSED_BYTES + 1)
            if len(expanded) > MAX_DECOMPRESSED_BYTES:
                return HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Decompressed payload exceeds safety limit"}
            raw_bytes = expanded
        except (OSError, EOFError, zlib.error):
            return HTTPStatus.BAD_REQUEST, {"error": "Malformed gzip payload"}

    try:
        return None, json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return HTTPStatus.BAD_REQUEST, {"error": "Malformed UTF-8 JSON body"}


def _format_sse_frame(event_id: str, event_name: str, data: dict[str, Any]) -> bytes:
    payload = json.dumps(data, ensure_ascii=False)
    if event_id:
        return f"id: {event_id}\nevent: {event_name}\ndata: {payload}\n\n".encode("utf-8")
    return f"event: {event_name}\ndata: {payload}\n\n".encode("utf-8")


class BrainAPIServer:
    """Threaded stdlib HTTP server exposing Brain <-> Edge Protocol v1."""

    def __init__(
        self,
        service: BrainAPIService,
        *,
        host: str = "127.0.0.1",
        port: int = 8790,
        sse_heartbeat_sec: float = 25.0,
    ) -> None:
        self.service = service
        self.host = host
        self.port = port
        self.sse_heartbeat_sec = max(0.1, float(sse_heartbeat_sec))
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _build_handler_cls(self) -> type[BaseHTTPRequestHandler]:
        svc = self.service
        hb_sec = self.sse_heartbeat_sec

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(
                self,
                status: int,
                body: dict[str, Any],
                *,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(int(status))
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-BetterMe-Protocol", str(PROTOCOL_VERSION))
                if extra_headers:
                    for hk, hv in extra_headers.items():
                        self.send_header(hk, hv)
                self.end_headers()
                self.wfile.write(raw)

            def _send_html(self, html_text: str) -> None:
                raw = html_text.encode("utf-8")
                self.send_response(int(HTTPStatus.OK))
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(raw)

            def _setup_session(self, *, require_csrf: bool = False) -> dict[str, Any] | None:
                cookie_hdr = self.headers.get("Cookie") or ""
                csrf_hdr = self.headers.get("X-CSRF-Token") or ""
                return svc.setup.auth.verify_session(cookie_hdr, csrf_header=csrf_hdr, require_csrf=require_csrf)

            def _is_secure_request(self) -> bool:
                return (self.headers.get("X-Forwarded-Proto") or "").strip().lower() == "https"

            def _extract_bearer(self) -> str:
                auth = (self.headers.get("Authorization") or "").strip()
                if auth.lower().startswith("bearer "):
                    return auth[7:].strip()
                return ""

            def _require_device(self) -> dict[str, Any] | None:
                dev = svc.registry.authenticate(self._extract_bearer())
                if dev is None:
                    self.close_connection = True
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid or revoked device token"})
                    return None
                return dev

            def do_GET(self) -> None:  # noqa: N802
                try:
                    self._handle_get()
                except Exception as exc:  # noqa: BLE001
                    self.close_connection = True
                    safe_err, _ = redact_secrets(str(exc))
                    try:
                        self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": safe_err[:240]})
                    except OSError:
                        pass

            def _handle_get(self) -> None:
                path = urlparse(self.path).path.rstrip("/") or "/"
                if path in ("/", "/setup"):
                    self._send_html(SETUP_HTML)
                    return

                if path == "/setup/api/state":
                    sess = self._setup_session(require_csrf=False)
                    status, body = svc.setup.handle_state(
                        session=sess,
                        request_host=self.headers.get("Host") or "",
                    )
                    self._send_json(status, body)
                    return

                if path == "/v1/health":
                    dev = svc.registry.authenticate(self._extract_bearer())
                    status, body = svc.handle_health(dev)
                    self._send_json(status, body)
                    return

                if path == "/v1/query/overview":
                    dev = self._require_device()
                    if dev is None:
                        return
                    status, body = svc.handle_query_overview(device=dev)
                    self._send_json(status, body)
                    return

                if path == "/v1/edge/latest-release":
                    dev = self._require_device()
                    if dev is None:
                        return
                    qs = parse_qs(urlparse(self.path).query)
                    force_refresh = (qs.get("refresh") or [""])[0].strip().lower() in ("1", "true", "yes")
                    status, body = svc.handle_latest_release(dev, force_refresh=force_refresh)
                    self._send_json(status, body)
                    return

                if path == "/v1/edge/runtime-bundle":
                    dev = self._require_device()
                    if dev is None:
                        return
                    qs = parse_qs(urlparse(self.path).query)
                    tag = (qs.get("tag") or [""])[0].strip()
                    status, body = svc.handle_runtime_bundle(dev, tag_name=tag)
                    self._send_json(status, body)
                    return

                if path == "/v1/stream":
                    dev = self._require_device()
                    if dev is None:
                        return
                    did = str(dev["device_id"])
                    svc.registry.touch_device(did)
                    last_eid = (self.headers.get("Last-Event-ID") or "").strip()
                    q, replay, cursor_id = svc.broker.subscribe_with_cursor(did, last_event_id=last_eid)
                    self.close_connection = True
                    self.send_response(int(HTTPStatus.OK))
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.send_header("X-BetterMe-Protocol", str(PROTOCOL_VERSION))
                    self.end_headers()
                    try:
                        # Always emit a current-boot cursor anchor unless replayed events immediately supply one
                        init_eid = "" if replay else cursor_id
                        init_frame = _format_sse_frame(
                            init_eid,
                            "pocket_update",
                            {"on_next_chat_count": len(svc._list_pocket_items())},
                        )
                        self.wfile.write(init_frame)
                        for eid, ev_name, ev_data in replay:
                            self.wfile.write(_format_sse_frame(eid, ev_name, ev_data))
                        self.wfile.flush()

                        while True:
                            try:
                                item = q.get(timeout=hb_sec)
                            except queue.Empty:
                                if svc.registry.is_device_revoked(did):
                                    break
                                self.wfile.write(b": ping\n\n")
                                self.wfile.flush()
                                svc.registry.touch_device(did)
                                continue
                            if item is None:
                                break
                            if svc.registry.is_device_revoked(did):
                                break
                            eid, ev_name, ev_data = item
                            self.wfile.write(_format_sse_frame(eid, ev_name, ev_data))
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    finally:
                        svc.broker.unsubscribe(did, q)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {path}"})

            def do_POST(self) -> None:  # noqa: N802
                try:
                    self._handle_post()
                except Exception as exc:  # noqa: BLE001
                    self.close_connection = True
                    safe_err, _ = redact_secrets(str(exc))
                    try:
                        self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": safe_err[:240]})
                    except OSError:
                        pass

            def _handle_post(self) -> None:
                path = urlparse(self.path).path.rstrip("/") or "/"

                # Setup & Pairing Web UI API
                if path.startswith("/setup/api/"):
                    client_ip = self.client_address[0] if self.client_address else "127.0.0.1"
                    if path == "/setup/api/init":
                        err_status, payload = _read_bounded_json_body(self)
                        if err_status is not None:
                            self._send_json(err_status, payload)
                            return
                        status, body, sid = svc.setup.auth.initialize_admin(
                            setup_token=str((payload or {}).get("setup_token") or ""),
                            password=str((payload or {}).get("password") or ""),
                            client_ip=client_ip,
                        )
                        extra = (
                            {"Set-Cookie": svc.setup.auth.build_set_cookie(sid, secure=self._is_secure_request())}
                            if sid
                            else None
                        )
                        self._send_json(status, body, extra_headers=extra)
                        return

                    if path == "/setup/api/login":
                        err_status, payload = _read_bounded_json_body(self)
                        if err_status is not None:
                            self._send_json(err_status, payload)
                            return
                        status, body, sid = svc.setup.auth.login(
                            password=str((payload or {}).get("password") or ""),
                            client_ip=client_ip,
                        )
                        extra = (
                            {"Set-Cookie": svc.setup.auth.build_set_cookie(sid, secure=self._is_secure_request())}
                            if sid
                            else None
                        )
                        self._send_json(status, body, extra_headers=extra)
                        return

                    sess = self._setup_session(require_csrf=True)
                    if sess is None:
                        self.close_connection = True
                        self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Admin authentication or CSRF token required"})
                        return

                    if path == "/setup/api/import-bundle":
                        try:
                            length = int(self.headers.get("Content-Length", "0"))
                        except ValueError:
                            self.close_connection = True
                            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length"})
                            return
                        if length <= 0 or length > 50 * 1024 * 1024:
                            self.close_connection = True
                            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Bundle size invalid or >50MB"})
                            return
                        raw_bytes = self.rfile.read(length)
                        status, body = svc.setup.handle_import_bundle(raw_bytes)
                        self._send_json(status, body)
                        return

                    err_status, payload = _read_bounded_json_body(self)
                    if err_status is not None:
                        self._send_json(err_status, payload)
                        return
                    if path == "/setup/api/config":
                        status, body = svc.setup.handle_save_config(payload)
                        self._send_json(status, body)
                        return
                    if path == "/setup/api/test-llm":
                        status, body = svc.setup.handle_test_llm(payload)
                        self._send_json(status, body)
                        return
                    if path == "/setup/api/pair-code":
                        status, body = svc.setup.handle_create_pair(payload)
                        self._send_json(status, body)
                        return
                    if path == "/setup/api/revoke":
                        status, body = svc.setup.handle_revoke_device(payload)
                        self._send_json(status, body)
                        return
                    if path == "/setup/api/feishu/auth-url":
                        status, body = svc.setup.handle_feishu_auth_url()
                        self._send_json(status, body)
                        return
                    if path == "/setup/api/feishu/exchange":
                        status, body = svc.setup.handle_feishu_exchange(payload)
                        self._send_json(status, body)
                        return
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown setup endpoint: {path}"})
                    return

                if path == "/v1/pair":
                    err_status, payload = _read_bounded_json_body(self)
                    if err_status is not None:
                        self._send_json(err_status, payload)
                        return
                    client_ip = self.client_address[0] if self.client_address else "127.0.0.1"
                    status, body = svc.handle_pair(payload, client_ip=client_ip)
                    self._send_json(status, body)
                    return

                dev = self._require_device()
                if dev is None:
                    return

                err_status, payload = _read_bounded_json_body(self)
                if err_status is not None:
                    self._send_json(err_status, payload)
                    return

                if path == "/v1/ingest/chat_batch":
                    status, body = svc.handle_ingest_chat_batch(payload, device=dev)
                    self._send_json(status, body)
                    return

                if path == "/v1/ingest/events":
                    status, body = svc.handle_ingest_events(payload, device=dev)
                    self._send_json(status, body)
                    return

                if path == "/v1/ingest/contacts":
                    status, body = svc.handle_ingest_contacts(payload, device=dev)
                    self._send_json(status, body)
                    return

                if path == "/v1/query/search":
                    status, body = svc.handle_query_search(payload, device=dev)
                    self._send_json(status, body)
                    return

                if path == "/v1/query/context":
                    status, body = svc.handle_query_context(payload, device=dev)
                    self._send_json(status, body)
                    return

                if path == "/v1/chat":
                    status, body = svc.handle_chat(payload, device=dev)
                    self._send_json(status, body)
                    return

                if path.startswith("/v1/outbox/") and path.endswith("/feedback"):
                    parts = path.split("/")
                    if len(parts) == 5 and parts[3]:
                        status, body = svc.handle_outbox_feedback(parts[3], payload, device=dev)
                        self._send_json(status, body)
                        return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {path}"})

        return _Handler

    def start(self) -> tuple[str, int]:
        """Bind and start the HTTP server in a background daemon thread. Returns (host, bound_port)."""
        if self._httpd is not None:
            addr = self._httpd.server_address
            return str(addr[0]), int(addr[1])
        httpd = ThreadingHTTPServer((self.host, self.port), self._build_handler_cls())
        httpd.daemon_threads = True
        self._httpd = httpd
        t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.25}, daemon=True, name="brain-api")
        t.start()
        self._thread = t
        addr = httpd.server_address
        self.service.setup.listen_port = int(addr[1])
        return str(addr[0]), int(addr[1])

    def stop(self) -> None:
        self.service.broker.close()
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except OSError:
                pass
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
