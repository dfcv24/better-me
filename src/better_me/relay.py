"""Stateless, zero-database Feishu Relay Gateway for multi-user local-first Better Me.

Responsibilities (and ONLY these):
1. Hold the single shared FEISHU_APP_SECRET centrally so colleague laptops never need it.
2. Broker OAuth code exchange & refresh_token rotation, returning each user's own tokens to their laptop.
3. Maintain the single Feishu WebSocket Long Connection (im.message.receive_v1) and route each
   incoming P2P Bot DM strictly to the matching sender's open_id mailbox (in-memory only, zero disk storage).
4. Proxy Bot DM replies strictly back to the authenticated caller's own open_id.
"""

from __future__ import annotations

from collections import deque
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import socket
import threading
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from better_me.config import Config
from better_me_protocol.redact import redact_secrets
from better_me.connectors.feishu import (
    BytesHttpCallable,
    FEISHU_API_BASE,
    HttpCallable,
    _default_http_bytes,
    _default_http_json,
)


_SAFE_FEISHU_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


class RelayAuthError(PermissionError):
    """Raised when a client request fails user-token or relay-secret verification."""


class FeishuRelayCore:
    """Thread-safe, stateless in-memory relay engine routing events strictly by open_id."""

    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        relay_secret: str = "",
        http_fn: HttpCallable | None = None,
        bytes_http_fn: BytesHttpCallable | None = None,
        max_queue_per_user: int = 100,
        event_ttl_sec: int = 3600,
    ) -> None:
        self.app_id = app_id.strip()
        self.app_secret = app_secret.strip()
        self.relay_secret = relay_secret.strip()
        self._http: HttpCallable = http_fn or _default_http_json
        self._http_bytes: BytesHttpCallable = bytes_http_fn or _default_http_bytes
        self._max_queue_per_user = max_queue_per_user
        self._event_ttl_sec = event_ttl_sec

        self._lock = threading.Lock()
        self._tenant_token: str = ""
        self._tenant_expires_at: float = 0.0
        # sha256(user_access_token) -> (open_id, user_name, cache_expires_at)
        self._identity_cache: dict[str, tuple[str, str, float]] = {}
        # open_id -> deque[(enqueued_at, event_payload)]
        self._mailboxes: dict[str, deque[tuple[float, dict[str, Any]]]] = {}
        # open_id -> Condition (protected by self._lock)
        self._conditions: dict[str, threading.Condition] = {}
        # open_id -> bounded set/deque of message_ids routed to that user (for image download ACL)
        self._user_msg_ids: dict[str, deque[str]] = {}
        # (open_id, message_id) -> image_key extracted from image message payload (when present)
        self._user_msg_image_keys: dict[tuple[str, str], str] = {}
        # Global bounded dedup across WebSocket reconnects/redeliveries
        self._seen_msg_order: deque[str] = deque(maxlen=2000)
        self._seen_msg_set: set[str] = set()

        self.ws_running: bool = False
        self.ws_last_error: str = ""
        self._shutdown: bool = False

    def _get_condition(self, open_id: str) -> threading.Condition:
        cond = self._conditions.get(open_id)
        if cond is None:
            cond = threading.Condition(self._lock)
            self._conditions[open_id] = cond
        return cond

    def public_info(self) -> dict[str, Any]:
        with self._lock:
            queued_users = sum(1 for q in self._mailboxes.values() if q)
            total_queued = sum(len(q) for q in self._mailboxes.values())
        return {
            "ok": True,
            "app_id": self.app_id,
            "ws_running": self.ws_running,
            "ws_last_error": self.ws_last_error,
            "queued_users": queued_users,
            "queued_events": total_queued,
            "requires_relay_secret": bool(self.relay_secret),
        }

    def check_relay_secret(self, provided: str) -> None:
        if self.relay_secret and not hmac.compare_digest(provided.strip(), self.relay_secret):
            raise RelayAuthError("Invalid X-Relay-Secret header.")

    def get_tenant_token(self) -> str:
        with self._lock:
            if self._tenant_token and time.time() < (self._tenant_expires_at - 300):
                return self._tenant_token
        resp = self._http(
            "POST",
            f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal",
            {},
            {"app_id": self.app_id, "app_secret": self.app_secret},
        )
        token = str(resp.get("tenant_access_token", ""))
        if not token:
            raise RuntimeError(f"Failed to obtain Feishu tenant_access_token: {resp}")
        expire = int(resp.get("expire", 7200) or 7200)
        with self._lock:
            self._tenant_token = token
            self._tenant_expires_at = time.time() + expire
        return token

    def _cache_identity(self, access_token: str, open_id: str, user_name: str, ttl_sec: float = 600.0) -> None:
        if not access_token or not open_id:
            return
        digest = hashlib.sha256(access_token.encode("utf-8")).hexdigest()
        with self._lock:
            if len(self._identity_cache) > 500:
                now = time.time()
                self._identity_cache = {k: v for k, v in self._identity_cache.items() if v[2] > now}
            self._identity_cache[digest] = (open_id, user_name, time.time() + ttl_sec)

    def verify_user_token(self, user_access_token: str) -> tuple[str, str]:
        """Verify a Feishu user_access_token and return (open_id, user_name)."""
        tok = user_access_token.strip()
        if not tok:
            raise RelayAuthError("Missing Authorization: Bearer <feishu_user_access_token>.")
        digest = hashlib.sha256(tok.encode("utf-8")).hexdigest()
        now = time.time()
        with self._lock:
            cached = self._identity_cache.get(digest)
            if cached and cached[2] > now:
                return cached[0], cached[1]

        try:
            uinfo = self._http(
                "GET",
                f"{FEISHU_API_BASE}/authen/v1/user_info",
                {"Authorization": f"Bearer {tok}"},
                None,
            )
        except RuntimeError as exc:
            raise RelayAuthError(f"Feishu user_access_token verification failed: {exc}") from exc

        udata = uinfo.get("data") or {}
        open_id = str(udata.get("open_id", "")).strip()
        user_name = str(udata.get("name") or udata.get("en_name") or "").strip()
        if not open_id:
            raise RelayAuthError("Could not resolve open_id from Feishu user_access_token.")

        self._cache_identity(tok, open_id, user_name)
        return open_id, user_name

    # ── OAuth Proxy (Zero server-side token storage) ──────────────────────

    def exchange_code(self, code: str, redirect_uri: str) -> dict[str, Any]:
        if not code.strip():
            raise ValueError("Missing OAuth code.")
        redir = redirect_uri.strip()
        parsed_redir = urlparse(redir)
        redir_host = (parsed_redir.hostname or "").lower()
        is_allowed_redir = (
            parsed_redir.scheme == "https"
            or (parsed_redir.scheme == "http" and redir_host in ("127.0.0.1", "localhost"))
        )
        if not is_allowed_redir:
            raise ValueError(f"Unsupported OAuth redirect_uri (only https:// or http://127.0.0.1|localhost allowed): {redir!r}")
        resp = self._http(
            "POST",
            f"{FEISHU_API_BASE}/authen/v2/oauth/token",
            {},
            {
                "grant_type": "authorization_code",
                "client_id": self.app_id,
                "client_secret": self.app_secret,
                "code": code.strip(),
                "redirect_uri": redir,
            },
        )
        token_data = dict(resp.get("data") if isinstance(resp.get("data"), dict) else resp)
        access_token = str(token_data.get("access_token", ""))
        if not access_token:
            raise RuntimeError(f"Feishu OAuth exchange failed: {resp}")

        try:
            uinfo = self._http(
                "GET",
                f"{FEISHU_API_BASE}/authen/v1/user_info",
                {"Authorization": f"Bearer {access_token}"},
                None,
            )
            udata = uinfo.get("data") or {}
            if udata.get("open_id"):
                token_data["open_id"] = udata["open_id"]
            if udata.get("union_id"):
                token_data["union_id"] = udata["union_id"]
            if udata.get("name") or udata.get("en_name"):
                token_data["user_name"] = udata.get("name") or udata.get("en_name")
            self._cache_identity(
                access_token,
                str(token_data.get("open_id", "")),
                str(token_data.get("user_name", "")),
            )
        except RuntimeError:
            pass

        return token_data

    def refresh_token(self, refresh_token: str) -> dict[str, Any]:
        if not refresh_token.strip():
            raise ValueError("Missing refresh_token.")
        resp = self._http(
            "POST",
            f"{FEISHU_API_BASE}/authen/v2/oauth/token",
            {},
            {
                "grant_type": "refresh_token",
                "client_id": self.app_id,
                "client_secret": self.app_secret,
                "refresh_token": refresh_token.strip(),
            },
        )
        token_data = dict(resp.get("data") if isinstance(resp.get("data"), dict) else resp)
        if not token_data.get("access_token"):
            raise RuntimeError(f"Feishu token refresh failed: {resp}")
        return token_data

    # ── Event Routing (WebSocket -> Per-open_id In-Memory Mailbox) ────────

    def ingest_ws_event(self, event_payload: dict[str, Any]) -> str | None:
        """Route a Feishu `im.message.receive_v1` event into the sender's open_id mailbox."""
        event = event_payload.get("event") if "event" in event_payload else event_payload
        if not isinstance(event, dict):
            return None
        sender = event.get("sender") or {}
        if sender.get("sender_type") == "app":
            return None
        sender_id = sender.get("sender_id") or {}
        open_id = str(sender_id.get("open_id", "")).strip()
        if not open_id:
            return None

        msg = event.get("message") or {}
        chat_type = str(msg.get("chat_type", "")).strip()
        if chat_type != "p2p":
            return None

        msg_id = str(msg.get("message_id", "")).strip()
        bound_image_key = ""
        msg_type = str(msg.get("message_type") or msg.get("msg_type") or "").strip()
        if msg_type == "image":
            raw_content = str(msg.get("content") or "")
            try:
                cobj = json.loads(raw_content) if raw_content else {}
                if isinstance(cobj, dict):
                    bound_image_key = str(cobj.get("image_key") or "").strip()
            except json.JSONDecodeError:
                bound_image_key = ""
        now = time.time()

        with self._lock:
            if msg_id:
                if msg_id in self._seen_msg_set:
                    return None
                if len(self._seen_msg_order) == self._seen_msg_order.maxlen:
                    evicted = self._seen_msg_order.popleft()
                    self._seen_msg_set.discard(evicted)
                self._seen_msg_order.append(msg_id)
                self._seen_msg_set.add(msg_id)

                um = self._user_msg_ids.setdefault(open_id, deque(maxlen=200))
                if len(um) == um.maxlen:
                    old_mid = um[0]
                    self._user_msg_image_keys.pop((open_id, old_mid), None)
                um.append(msg_id)
                if bound_image_key:
                    self._user_msg_image_keys[(open_id, msg_id)] = bound_image_key

            q = self._mailboxes.setdefault(open_id, deque(maxlen=self._max_queue_per_user))
            # Purge expired entries before appending
            cutoff = now - self._event_ttl_sec
            while q and q[0][0] < cutoff:
                q.popleft()
            q.append((now, event_payload))

            cond = self._get_condition(open_id)
            cond.notify_all()

        return open_id

    def ingest_ws_minute_event(self, event_payload: dict[str, Any]) -> str | None:
        """Route a Feishu `minutes.minute.generated_v1` event into the owner's open_id mailbox."""
        event = event_payload.get("event") if isinstance(event_payload.get("event"), dict) else event_payload
        if not isinstance(event, dict):
            return None
        obj = event.get("object") if isinstance(event.get("object"), dict) else event
        mtok = str(obj.get("minute_token") or event.get("minute_token") or "").strip()
        if not mtok:
            return None

        open_id = ""
        for key in ("user_id", "owner_id", "operator_id"):
            val = event.get(key) or obj.get(key)
            if isinstance(val, dict) and val.get("open_id"):
                open_id = str(val["open_id"]).strip()
                break
            if isinstance(val, str) and val.startswith("ou_"):
                open_id = val.strip()
                break
        if not open_id:
            return None

        dedup_key = f"minute:{mtok}:{open_id}"
        now = time.time()
        with self._lock:
            if dedup_key in self._seen_msg_set:
                return None
            if len(self._seen_msg_order) == self._seen_msg_order.maxlen:
                evicted = self._seen_msg_order.popleft()
                self._seen_msg_set.discard(evicted)
            self._seen_msg_order.append(dedup_key)
            self._seen_msg_set.add(dedup_key)

            q = self._mailboxes.setdefault(open_id, deque(maxlen=self._max_queue_per_user))
            cutoff = now - self._event_ttl_sec
            while q and q[0][0] < cutoff:
                q.popleft()
            q.append((now, event_payload))

            cond = self._get_condition(open_id)
            cond.notify_all()
        return open_id

    def poll_events(self, user_access_token: str, *, timeout_sec: float = 25.0) -> dict[str, Any]:
        """Long-poll for events belonging strictly to the token owner's open_id."""
        open_id, _ = self.verify_user_token(user_access_token)
        deadline = time.monotonic() + max(0.0, min(55.0, timeout_sec))

        with self._lock:
            cond = self._get_condition(open_id)
            while True:
                if self._shutdown:
                    return {"ok": True, "open_id": open_id, "events": []}
                q = self._mailboxes.get(open_id)
                now = time.time()
                cutoff = now - self._event_ttl_sec
                if q:
                    while q and q[0][0] < cutoff:
                        q.popleft()
                    if q:
                        events = [ev for _, ev in q]
                        q.clear()
                        return {"ok": True, "open_id": open_id, "events": events}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"ok": True, "open_id": open_id, "events": []}
                cond.wait(timeout=remaining)

    def requeue_events(self, open_id: str, events: list[dict[str, Any]]) -> None:
        """Restore events back to the head of open_id's mailbox if writing the HTTP poll response failed."""
        if not open_id or not events:
            return
        now = time.time()
        with self._lock:
            q = self._mailboxes.setdefault(open_id, deque(maxlen=self._max_queue_per_user))
            for ev in reversed(events):
                if len(q) < q.maxlen:
                    q.appendleft((now, ev))
            cond = self._get_condition(open_id)
            cond.notify_all()

    def notify_shutdown(self) -> None:
        """Wake all blocked long-poll threads during server shutdown."""
        with self._lock:
            self._shutdown = True
            for cond in self._conditions.values():
                cond.notify_all()

    def send_dm(
        self,
        user_access_token: str,
        text: str,
        *,
        msg_type: str = "text",
        content: dict[str, Any] | str | None = None,
    ) -> dict[str, Any]:
        """Send a Bot DM (text, post, or Card JSON 2.0 interactive) strictly to the caller's own verified open_id."""
        eff_type = (msg_type or "text").strip().lower()
        if eff_type not in ("text", "interactive", "post"):
            raise ValueError(f"Unsupported msg_type: {msg_type!r}")
        if eff_type == "text" or content is None:
            eff_type = "text"
            serialized = json.dumps({"text": text}, ensure_ascii=False)
        else:
            serialized = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)

        open_id, _ = self.verify_user_token(user_access_token)
        tenant_token = self.get_tenant_token()
        resp = self._http(
            "POST",
            f"{FEISHU_API_BASE}/im/v1/messages?receive_id_type=open_id",
            {"Authorization": f"Bearer {tenant_token}"},
            {
                "receive_id": open_id,
                "msg_type": eff_type,
                "content": serialized,
            },
        )
        if resp.get("code") not in (None, 0):
            raise RuntimeError(f"Feishu API error (code={resp.get('code')}): {resp.get('msg')}")
        data = resp.get("data") or {}
        return {
            "ok": True,
            "message_id": data.get("message_id", ""),
            "chat_id": data.get("chat_id", ""),
            "open_id": open_id,
        }

    def fetch_dm_image(self, user_access_token: str, message_id: str, image_key: str) -> bytes:
        """Download an image from a Bot DM message strictly owned by the verified caller."""
        open_id, _ = self.verify_user_token(user_access_token)
        clean_mid = (message_id or "").strip()
        clean_key = (image_key or "").strip()
        if (
            not _SAFE_FEISHU_RESOURCE_ID_RE.fullmatch(clean_mid)
            or not _SAFE_FEISHU_RESOURCE_ID_RE.fullmatch(clean_key)
            or ".." in clean_mid
            or ".." in clean_key
        ):
            raise RelayAuthError("Invalid message_id or image_key format.")
        with self._lock:
            allowed = clean_mid in (self._user_msg_ids.get(open_id) or ())
            bound_key = self._user_msg_image_keys.get((open_id, clean_mid), "")
        if not allowed:
            raise RelayAuthError("Requested message_id does not belong to this user's recent Bot DM session.")
        if bound_key and bound_key != clean_key:
            raise RelayAuthError("Requested image_key does not match the image attached to this message.")
        tenant_token = self.get_tenant_token()
        safe_mid = quote(clean_mid, safe="")
        safe_key = quote(clean_key, safe="")
        url = f"{FEISHU_API_BASE}/im/v1/messages/{safe_mid}/resources/{safe_key}?type=image"
        return self._http_bytes(url, {"Authorization": f"Bearer {tenant_token}"})


def _detect_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return str(s.getsockname()[0])
    except OSError:
        return "127.0.0.1"


def serve_feishu_relay(
    config: Config,
    *,
    host: str = "0.0.0.0",
    port: int = 8780,
    enable_ws: bool = True,
) -> None:
    """Run the Feishu Relay HTTP server + single Feishu WebSocket Long Connection."""
    if not config.feishu_app_id or not config.feishu_app_secret:
        raise ValueError("FEISHU_APP_ID and FEISHU_APP_SECRET must be configured on the relay host.")

    core = FeishuRelayCore(
        app_id=config.feishu_app_id,
        app_secret=config.feishu_app_secret,
        relay_secret=config.feishu_relay_secret,
    )

    if enable_ws:
        try:
            import lark_oapi as lark  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Feishu Relay requires `lark-oapi` for WebSocket Long Connection. "
                "Run with: uv run --with lark-oapi --python 3.12 better-me relay"
            ) from exc

        def _ws_worker() -> None:
            def _on_p2_message(data: Any) -> None:
                try:
                    raw_json = lark.JSON.marshal(data)
                    payload = json.loads(raw_json) if isinstance(raw_json, str) else {}
                    routed_open_id = core.ingest_ws_event(payload)
                    if routed_open_id:
                        print(f"[relay ws] routed P2P DM -> {routed_open_id}", flush=True)
                except Exception as exc:  # noqa: BLE001
                    print(f"[relay ws] parse/route error: {exc}", flush=True)

            def _on_p2_minute(data: Any) -> None:
                try:
                    raw_json = lark.JSON.marshal(data)
                    payload = json.loads(raw_json) if isinstance(raw_json, str) else {}
                    routed_open_id = core.ingest_ws_minute_event(payload)
                    if routed_open_id:
                        print(f"[relay ws] routed minute.generated -> {routed_open_id}", flush=True)
                except Exception as exc:  # noqa: BLE001
                    print(f"[relay ws] minute parse/route error: {exc}", flush=True)

            builder = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(_on_p2_message)
            if hasattr(builder, "register_p2_customized_event"):
                builder = builder.register_p2_customized_event("minutes.minute.generated_v1", _on_p2_minute)
            event_handler = builder.build()
            backoff = 5.0
            while True:
                ws_client = lark.ws.Client(
                    app_id=config.feishu_app_id,
                    app_secret=config.feishu_app_secret,
                    event_handler=event_handler,
                    log_level=lark.LogLevel.WARNING,
                )
                core.ws_running = True
                core.ws_last_error = ""
                started_at = time.monotonic()
                print("[relay ws] 正在建立全局唯一飞书 WebSocket 长连接 (im.message.receive_v1)...", flush=True)
                try:
                    ws_client.start()
                    # Normally ws_client.start() blocks indefinitely; if it returns cleanly, reconnect after brief wait
                    core.ws_running = False
                    print(f"[relay ws] connection loop exited, reconnecting in {int(backoff)}s...", flush=True)
                except Exception as exc:  # noqa: BLE001
                    core.ws_running = False
                    core.ws_last_error = str(exc)
                    print(f"[relay ws] stopped with error (retrying in {int(backoff)}s): {exc}", flush=True)
                if (time.monotonic() - started_at) > 60.0:
                    backoff = 5.0
                time.sleep(backoff)
                backoff = min(60.0, backoff * 2.0)

        threading.Thread(target=_ws_worker, name="feishu-relay-ws", daemon=True).start()

    class RelayHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, data: dict[str, Any], status: int = 200) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header.") from exc
            if length < 0 or length > 1_048_576:
                raise ValueError("Request payload exceeds 1MB limit.")
            if length == 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            if not raw.strip():
                return {}
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("JSON request body must be an object.")
            return parsed

        def _bearer_token(self) -> str:
            auth = self.headers.get("Authorization", "").strip()
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()
            return ""

        def _check_secret(self) -> None:
            core.check_relay_secret(self.headers.get("X-Relay-Secret", ""))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            try:
                if parsed.path == "/health":
                    self._send_json(core.public_info())
                    return

                self._check_secret()
                if parsed.path == "/api/events/poll":
                    qs = parse_qs(parsed.query)
                    timeout = float((qs.get("timeout") or ["25"])[0])
                    res = core.poll_events(self._bearer_token(), timeout_sec=timeout)
                    try:
                        self._send_json(res)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        core.requeue_events(str(res.get("open_id") or ""), list(res.get("events") or []))
                    return

                if parsed.path == "/api/dm/image":
                    qs = parse_qs(parsed.query)
                    message_id = (qs.get("message_id") or [""])[0]
                    image_key = (qs.get("image_key") or [""])[0]
                    raw_bytes = core.fetch_dm_image(self._bearer_token(), message_id, image_key)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(raw_bytes)))
                    self.end_headers()
                    self.wfile.write(raw_bytes)
                    return

                self._send_json({"error": "not found"}, status=404)
            except RelayAuthError as exc:
                self._send_json({"error": str(exc)}, status=401)
            except Exception as exc:  # noqa: BLE001
                safe_err, _ = redact_secrets(str(exc))
                self._send_json({"error": safe_err[:240]}, status=500)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            try:
                self._check_secret()
                body = self._read_json()

                if parsed.path == "/api/oauth/exchange":
                    res = core.exchange_code(
                        str(body.get("code", "")),
                        str(body.get("redirect_uri", "")),
                    )
                    self._send_json({"ok": True, "data": res})
                    return

                if parsed.path == "/api/oauth/refresh":
                    res = core.refresh_token(str(body.get("refresh_token", "")))
                    self._send_json({"ok": True, "data": res})
                    return

                if parsed.path == "/api/dm/send":
                    text = str(body.get("text", "")).strip()
                    msg_type = str(body.get("msg_type", "text") or "text").strip().lower()
                    content = body.get("content")
                    if not text and content is None:
                        self._send_json({"error": "empty text"}, status=400)
                        return
                    res = core.send_dm(self._bearer_token(), text, msg_type=msg_type, content=content)
                    self._send_json(res)
                    return

                self._send_json({"error": "not found"}, status=404)
            except RelayAuthError as exc:
                self._send_json({"error": str(exc)}, status=401)
            except ValueError as exc:
                safe_err, _ = redact_secrets(str(exc))
                self._send_json({"error": safe_err[:240]}, status=400)
            except Exception as exc:  # noqa: BLE001
                safe_err, _ = redact_secrets(str(exc))
                self._send_json({"error": safe_err[:240]}, status=500)

    server = ThreadingHTTPServer((host, port), RelayHandler)
    server.daemon_threads = True
    lan_ip = _detect_lan_ip()
    print(f"[better-me relay] listening on http://{host}:{port} (LAN: http://{lan_ip}:{port})", flush=True)
    print(f"[better-me relay] App ID: {config.feishu_app_id} | stateless mode (zero data stored)", flush=True)
    if not config.feishu_relay_secret and host not in ("127.0.0.1", "localhost", "::1"):
        print(
            "[better-me relay] SECURITY WARNING: FEISHU_RELAY_SECRET is empty while listening on non-loopback host! "
            "Set FEISHU_RELAY_SECRET in .env and put TLS/HTTPS in front of the relay on untrusted networks.",
            flush=True,
        )
    print(f"[better-me relay] 同事只需在本地 .env 配置: FEISHU_RELAY_URL=http://{lan_ip}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[better-me relay] stopped.")
    finally:
        core.notify_shutdown()
        server.server_close()
