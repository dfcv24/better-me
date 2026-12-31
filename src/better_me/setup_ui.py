"""Minimalist, zero-build Setup & Device Pairing Web UI for Better Me Brain (`/setup`).

Security invariants:
- First-time initialization ALWAYS requires a one-time high-entropy `setup_token` printed to Brain startup logs
  (prevents public cloud scanners from hijacking an uninitialized Brain).
- Once initialized, `setup_token` is burned immediately and access requires scrypt-verified admin password +
  HttpOnly/SameSite=Strict session cookie + CSRF header + per-IP brute-force rate limiting.
- Existing API keys / secrets are NEVER echoed back to the browser.
"""

from __future__ import annotations

from collections import deque
import errno
import hashlib
import hmac
from http import HTTPStatus
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import secrets
import socket
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse
import uuid

from better_me.bundle import BundleSecurityError, import_workspace_bundle
from better_me.config import Config
from better_me.connectors.feishu import FeishuConnector
from better_me.llm import create_llm_client
from better_me.ocr import detect_ocr_backend
from better_me.workspace import Workspace, atomic_write_text, utc_now_iso
from better_me_protocol.redact import redact_secrets
from better_me_protocol.schema import ProtocolValidationError


_SESSION_TTL_SEC = 86_400
_LOGIN_WINDOW_SEC = 60
_LOGIN_MAX_FAILURES = 10
_COOKIE_NAME = "bm_brain_session"

_ALLOWED_ENV_KEYS = {
    "BETTER_ME_PROVIDER",
    "BETTER_ME_MODEL",
    "BETTER_ME_API_KEY",
    "BETTER_ME_BASE_URL",
    "BETTER_ME_IS_LOCAL_MODEL",
    "BETTER_ME_THINKING",
    "BETTER_ME_REASONING_EFFORT",
    "BETTER_ME_NOTIFY_POLICY",
    "BETTER_ME_EDGE_FALLBACK_MIN",
    "BETTER_ME_NOTIFY_WEBHOOK",
    "BETTER_ME_TELEGRAM_BOT_TOKEN",
    "BETTER_ME_TELEGRAM_CHAT_ID",
    "BETTER_ME_BARK_URL",
    "BETTER_ME_NTFY_URL",
    "BETTER_ME_NTFY_TOKEN",
    "FEISHU_APP_ID",
    "FEISHU_APP_SECRET",
    "FEISHU_RELAY_URL",
    "FEISHU_RELAY_SECRET",
}

_SECRET_ENV_KEYS = {
    "BETTER_ME_API_KEY",
    "BETTER_ME_TELEGRAM_BOT_TOKEN",
    "BETTER_ME_BARK_URL",
    "BETTER_ME_NTFY_TOKEN",
    "FEISHU_APP_SECRET",
    "FEISHU_RELAY_SECRET",
}


def _hash_password(password: str, salt_hex: str) -> str:
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=bytes.fromhex(salt_hex),
        n=16384,
        r=8,
        p=1,
        dklen=32,
    )
    return dk.hex()


def _detect_candidate_brain_urls(port: int, request_host: str = "") -> list[str]:
    urls: list[str] = []
    if request_host:
        clean_h = request_host.strip()
        if clean_h and not clean_h.startswith("http"):
            scheme = "https" if (":443" in clean_h or (":" not in clean_h and not clean_h.startswith("127."))) else "http"
            urls.append(f"{scheme}://{clean_h}")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            lan_ip = str(s.getsockname()[0])
            cand = f"http://{lan_ip}:{port}"
            if cand not in urls:
                urls.append(cand)
    except OSError:
        pass
    local_cand = f"http://127.0.0.1:{port}"
    if local_cand not in urls:
        urls.append(local_cand)
    return urls


_ENV_WRITE_LOCK = threading.Lock()


def update_dotenv_file(
    env_path: Path,
    updates: dict[str, str],
    *,
    sync_environ: bool = False,
) -> list[str]:
    """Safely upsert allowed keys into `.env` without clobbering comments or untouched entries.

    Uses atomic rename on normal filesystems, and falls back to in-place write when `.env` is
    a Docker single-file bind mount (where parent dir may be read-only or os.replace returns EBUSY).
    """
    filtered: dict[str, str] = {}
    for k, v in updates.items():
        if k not in _ALLOWED_ENV_KEYS:
            continue
        val = str(v if v is not None else "").replace("\r", "").replace("\n", "").strip()
        # Blank value on secret keys means "keep existing secret untouched"
        if k in _SECRET_ENV_KEYS and not val:
            continue
        filtered[k] = val
    if not filtered:
        return []

    with _ENV_WRITE_LOCK:
        lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
        remaining = dict(filtered)
        new_lines: list[str] = []
        for raw in lines:
            stripped = raw.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                key = stripped.split("=", 1)[0].strip()
                if key in remaining:
                    new_lines.append(f"{key}={remaining.pop(key)}")
                    continue
            new_lines.append(raw)
        for k, v in remaining.items():
            new_lines.append(f"{k}={v}")

        payload_bytes = ("\n".join(new_lines) + "\n").encode("utf-8")
        try:
            env_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

        tmp = env_path.parent / f".{env_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        written_atomic = False
        try:
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload_bytes)
            os.replace(tmp, env_path)
            written_atomic = True
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS, errno.EBUSY, errno.EXDEV):
                raise
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

        if not written_atomic:
            fd = os.open(str(env_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload_bytes)

        if sync_environ:
            for k, v in filtered.items():
                os.environ[k] = v

    return sorted(filtered.keys())


class AdminAuthManager:
    """One-time setup_token bootstrap + scrypt admin password + HttpOnly cookie/CSRF session manager."""

    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._ip_failures: dict[str, deque[float]] = {}
        self._bootstrap_env_password()

    @property
    def auth_path(self) -> Path:
        return self.workspace.root / ".state" / "admin_auth.json"

    @property
    def setup_token_path(self) -> Path:
        return self.workspace.root / ".state" / "setup_token.json"

    def _bootstrap_env_password(self) -> None:
        env_pw = os.environ.get("BETTER_ME_ADMIN_PASSWORD", "").strip()
        if env_pw and len(env_pw) >= 8 and not self.is_initialized():
            salt_hex = secrets.token_hex(16)
            rec = {
                "salt": salt_hex,
                "password_hash": _hash_password(env_pw, salt_hex),
                "initialized_at": utc_now_iso(),
                "source": "env",
            }
            self.auth_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self.auth_path, json.dumps(rec, ensure_ascii=False, indent=2), mode=0o600)
            self.setup_token_path.unlink(missing_ok=True)

    def is_initialized(self) -> bool:
        if not self.auth_path.is_file():
            return False
        try:
            data = json.loads(self.auth_path.read_text(encoding="utf-8"))
            return bool(isinstance(data, dict) and data.get("password_hash") and data.get("salt"))
        except (OSError, json.JSONDecodeError):
            return False

    def _ensure_setup_token_unlocked(self) -> str:
        if self.is_initialized():
            return ""
        if self.setup_token_path.is_file():
            try:
                data = json.loads(self.setup_token_path.read_text(encoding="utf-8"))
                tok = str(data.get("setup_token") or "").strip()
                if tok:
                    return tok
            except (OSError, json.JSONDecodeError):
                pass
        tok = f"bms_{secrets.token_urlsafe(24)}"
        self.setup_token_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            self.setup_token_path,
            json.dumps({"setup_token": tok, "created_at": utc_now_iso()}, ensure_ascii=False),
            mode=0o600,
        )
        return tok

    def ensure_setup_token(self) -> str:
        """Return existing or newly generated one-time setup_token when Brain is not yet initialized."""
        if self.is_initialized():
            return ""
        with self.workspace.file_lock("admin_auth"):
            return self._ensure_setup_token_unlocked()

    def _is_rate_limited(self, client_ip: str) -> bool:
        now = time.time()
        with self._lock:
            dq = self._ip_failures.get(client_ip)
            if not dq:
                return False
            while dq and (now - dq[0]) > _LOGIN_WINDOW_SEC:
                dq.popleft()
            if not dq:
                self._ip_failures.pop(client_ip, None)
                return False
            return len(dq) >= _LOGIN_MAX_FAILURES

    def _record_failure(self, client_ip: str) -> None:
        now = time.time()
        with self._lock:
            dq = self._ip_failures.setdefault(client_ip, deque())
            dq.append(now)
            while dq and (now - dq[0]) > _LOGIN_WINDOW_SEC:
                dq.popleft()
            if len(self._ip_failures) > 1024:
                stale = [ip for ip, q in self._ip_failures.items() if not q or (now - q[-1]) > _LOGIN_WINDOW_SEC]
                for ip in stale:
                    self._ip_failures.pop(ip, None)

    def _issue_session(self) -> tuple[str, str]:
        sid = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        now = time.time()
        with self._lock:
            expired = [k for k, v in self._sessions.items() if float(v.get("expires_at") or 0) <= now]
            for k in expired:
                self._sessions.pop(k, None)
            self._sessions[sid] = {"csrf": csrf, "expires_at": now + _SESSION_TTL_SEC}
        return sid, csrf

    def build_set_cookie(self, sid: str, *, secure: bool = False) -> str:
        attrs = [
            f"{_COOKIE_NAME}={sid}",
            "Path=/setup",
            "HttpOnly",
            "SameSite=Strict",
            f"Max-Age={_SESSION_TTL_SEC}",
        ]
        if secure:
            attrs.append("Secure")
        return "; ".join(attrs)

    def initialize_admin(
        self,
        *,
        setup_token: str,
        password: str,
        client_ip: str = "127.0.0.1",
    ) -> tuple[int, dict[str, Any], str]:
        if self._is_rate_limited(client_ip):
            return HTTPStatus.TOO_MANY_REQUESTS, {"error": "Too many failed attempts; retry in 1 minute."}, ""
        if len(password or "") < 8:
            return HTTPStatus.BAD_REQUEST, {"error": "Admin password must be at least 8 characters."}, ""

        with self.workspace.file_lock("admin_auth"):
            if self.is_initialized():
                return HTTPStatus.CONFLICT, {"error": "Admin password is already initialized. Please sign in."}, ""
            expected = self._ensure_setup_token_unlocked()
            if not expected or not hmac.compare_digest(expected, (setup_token or "").strip()):
                self._record_failure(client_ip)
                return HTTPStatus.UNAUTHORIZED, {"error": "Invalid setup_token."}, ""

            salt_hex = secrets.token_hex(16)
            rec = {
                "salt": salt_hex,
                "password_hash": _hash_password(password, salt_hex),
                "initialized_at": utc_now_iso(),
                "source": "setup_ui",
            }
            atomic_write_text(self.auth_path, json.dumps(rec, ensure_ascii=False, indent=2), mode=0o600)
            self.setup_token_path.unlink(missing_ok=True)

        sid, csrf = self._issue_session()
        return HTTPStatus.OK, {"ok": True, "csrf_token": csrf}, sid

    def login(self, *, password: str, client_ip: str = "127.0.0.1") -> tuple[int, dict[str, Any], str]:
        if self._is_rate_limited(client_ip):
            return HTTPStatus.TOO_MANY_REQUESTS, {"error": "Too many failed login attempts; retry later."}, ""
        if not self.is_initialized():
            return HTTPStatus.PRECONDITION_REQUIRED, {"error": "Brain not initialized yet; use setup_token first."}, ""
        try:
            data = json.loads(self.auth_path.read_text(encoding="utf-8"))
            salt_hex = str(data.get("salt") or "")
            expected_hash = str(data.get("password_hash") or "")
        except (OSError, json.JSONDecodeError):
            return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Failed to read admin auth state."}, ""

        actual_hash = _hash_password(password or "", salt_hex)
        if not hmac.compare_digest(expected_hash, actual_hash):
            self._record_failure(client_ip)
            return HTTPStatus.UNAUTHORIZED, {"error": "Invalid admin password."}, ""

        sid, csrf = self._issue_session()
        return HTTPStatus.OK, {"ok": True, "csrf_token": csrf}, sid

    def verify_session(
        self,
        cookie_header: str,
        *,
        csrf_header: str = "",
        require_csrf: bool = False,
    ) -> dict[str, Any] | None:
        if not cookie_header:
            return None
        cookie: SimpleCookie[str] = SimpleCookie()
        try:
            cookie.load(cookie_header)
        except Exception:  # noqa: BLE001
            return None
        morsel = cookie.get(_COOKIE_NAME)
        if morsel is None:
            return None
        sid = morsel.value.strip()
        if not sid:
            return None
        now = time.time()
        with self._lock:
            sess = self._sessions.get(sid)
            if not sess or float(sess.get("expires_at") or 0) <= now:
                self._sessions.pop(sid, None)
                return None
            if require_csrf:
                if not csrf_header or not hmac.compare_digest(str(sess["csrf"]), csrf_header.strip()):
                    return None
            return {"sid": sid, "csrf_token": str(sess["csrf"])}


class SetupController:
    """Backend controller backing `/setup` and `/setup/api/*` endpoints."""

    def __init__(
        self,
        workspace: Workspace,
        config: Config,
        registry: Any,
        *,
        env_file: Path | None = None,
        listen_port: int = 8790,
        on_config_saved: Callable[[], None] | None = None,
        on_device_revoked: Callable[[str], None] | None = None,
    ) -> None:
        self.workspace = workspace
        self.config = config
        self.registry = registry
        self.env_file = (env_file or Path(".env")).expanduser().resolve()
        self.listen_port = listen_port
        self.on_config_saved = on_config_saved
        self.on_device_revoked = on_device_revoked
        self.auth = AdminAuthManager(workspace)

    def current_config(self) -> Config:
        if self.env_file.is_file():
            return Config.load(env_file=self.env_file, workspace_override=self.workspace.root)
        return self.config

    def handle_state(self, *, session: dict[str, Any] | None, request_host: str = "") -> tuple[int, dict[str, Any]]:
        initialized = self.auth.is_initialized()
        if session is None:
            return HTTPStatus.OK, {
                "initialized": initialized,
                "authenticated": False,
            }
        cfg = self.current_config()
        feishu = FeishuConnector(self.workspace, cfg)
        return HTTPStatus.OK, {
            "initialized": True,
            "authenticated": True,
            "csrf_token": session["csrf_token"],
            "candidate_urls": _detect_candidate_brain_urls(self.listen_port, request_host),
            "devices": self.registry.list_devices(),
            "status": {
                "ocr_backend": detect_ocr_backend(),
                "inbox_pending": len(self.workspace.list_inbox()),
                "outbox_pending": len(self.workspace.list_outbox(status="pending")),
                "feishu_ready": feishu.is_ready(),
                "telegram_ready": bool(cfg.telegram_bot_token and cfg.telegram_chat_id),
                "bark_configured": bool(cfg.bark_url),
                "ntfy_configured": bool(cfg.ntfy_url),
            },
            "settings": {
                "BETTER_ME_PROVIDER": cfg.provider,
                "BETTER_ME_MODEL": cfg.model,
                "BETTER_ME_BASE_URL": cfg.base_url,
                "BETTER_ME_IS_LOCAL_MODEL": "true" if cfg.is_local_model else "false",
                "BETTER_ME_THINKING": cfg.thinking,
                "BETTER_ME_NOTIFY_POLICY": cfg.notify_policy,
                "BETTER_ME_EDGE_FALLBACK_MIN": str(cfg.edge_fallback_minutes),
                "BETTER_ME_NOTIFY_WEBHOOK": cfg.notify_webhook,
                "BETTER_ME_TELEGRAM_CHAT_ID": cfg.telegram_chat_id,
                "BETTER_ME_NTFY_URL": cfg.ntfy_url,
                "FEISHU_APP_ID": cfg.feishu_app_id,
                "FEISHU_RELAY_URL": cfg.feishu_relay_url,
                # Masked boolean indicators only (NEVER echo secrets)
                "has_api_key": bool(cfg.api_key),
                "has_feishu_secret": bool(cfg.feishu_app_secret),
                "has_telegram_token": bool(cfg.telegram_bot_token),
                "has_bark_url": bool(cfg.bark_url),
                "has_ntfy_token": bool(cfg.ntfy_token),
            },
        }

    def handle_save_config(self, payload: Any) -> tuple[int, dict[str, Any]]:
        if not isinstance(payload, dict):
            return HTTPStatus.BAD_REQUEST, {"error": "Expected JSON object"}
        updates = {str(k): str(v) for k, v in payload.items() if isinstance(k, str)}
        written = update_dotenv_file(self.env_file, updates, sync_environ=True)
        if written and self.on_config_saved is not None:
            try:
                self.on_config_saved()
            except Exception:  # noqa: BLE001
                pass
        return HTTPStatus.OK, {"ok": True, "updated_keys": written, "note": "Saved to .env and reloaded."}

    def handle_test_llm(self, payload: Any) -> tuple[int, dict[str, Any]]:
        cfg = self.current_config()
        overrides = payload if isinstance(payload, dict) else {}
        req_base_url = str(overrides.get("BETTER_ME_BASE_URL") or "").strip().rstrip("/")
        eff_base_url = req_base_url or cfg.base_url
        if eff_base_url:
            parsed_base = urlparse(eff_base_url)
            if parsed_base.scheme not in ("http", "https") or not parsed_base.hostname:
                return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid BETTER_ME_BASE_URL"}
        provided_key = str(overrides.get("BETTER_ME_API_KEY") or "").strip()
        # Never forward the stored server API key to a different overridden base_url (prevents SSRF/key exfiltration)
        if provided_key:
            eff_api_key = provided_key
        elif not req_base_url or req_base_url == (cfg.base_url or "").strip().rstrip("/"):
            eff_api_key = cfg.api_key
        else:
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error": "Provide BETTER_ME_API_KEY explicitly when testing a different BETTER_ME_BASE_URL.",
            }
        test_cfg = Config(
            provider=str(overrides.get("BETTER_ME_PROVIDER") or cfg.provider),
            model=str(overrides.get("BETTER_ME_MODEL") or cfg.model),
            api_key=eff_api_key,
            base_url=eff_base_url,
            is_local_model=str(overrides.get("BETTER_ME_IS_LOCAL_MODEL") or str(cfg.is_local_model)).lower() == "true",
            workspace_dir=self.workspace.root,
        )
        try:
            client = create_llm_client(test_cfg)
            resp = client.chat([{"role": "user", "content": "Reply with OK."}], tools=[])
            return HTTPStatus.OK, {"ok": True, "reply": (resp.content or "OK")[:120]}
        except Exception as exc:  # noqa: BLE001
            safe_err, _ = redact_secrets(str(exc))
            return HTTPStatus.BAD_GATEWAY, {"ok": False, "error": safe_err[:240]}

    def handle_create_pair(self, payload: Any) -> tuple[int, dict[str, Any]]:
        body = payload if isinstance(payload, dict) else {}
        brain_url = str(body.get("brain_url") or "").strip()
        raw_ttl = body.get("ttl_seconds")
        if raw_ttl is None or raw_ttl == "":
            ttl = 300
        elif isinstance(raw_ttl, bool):
            return HTTPStatus.BAD_REQUEST, {"error": "Invalid ttl_seconds"}
        else:
            try:
                ttl = int(raw_ttl)
            except (ValueError, TypeError):
                return HTTPStatus.BAD_REQUEST, {"error": "Invalid ttl_seconds"}
        try:
            info = self.registry.create_pair_code(ttl_seconds=ttl, brain_url=brain_url)
        except (ProtocolValidationError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        return HTTPStatus.OK, info

    def handle_revoke_device(self, payload: Any) -> tuple[int, dict[str, Any]]:
        if not isinstance(payload, dict) or not payload.get("device_id"):
            return HTTPStatus.BAD_REQUEST, {"error": "Missing device_id"}
        did = str(payload["device_id"]).strip()
        ok = self.registry.revoke_device(did)
        if ok and self.on_device_revoked is not None:
            try:
                self.on_device_revoked(did)
            except Exception:  # noqa: BLE001
                pass
        return (HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND), {"device_id": did, "revoked": ok}

    def handle_feishu_auth_url(self) -> tuple[int, dict[str, Any]]:
        cfg = self.current_config()
        feishu = FeishuConnector(self.workspace, cfg)
        if not feishu.is_configured():
            return HTTPStatus.BAD_REQUEST, {"error": "Configure FEISHU_APP_ID/SECRET or FEISHU_RELAY_URL first."}
        try:
            url = feishu.build_authorize_url()
            return HTTPStatus.OK, {"ok": True, "authorize_url": url}
        except Exception as exc:  # noqa: BLE001
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

    def handle_feishu_exchange(self, payload: Any) -> tuple[int, dict[str, Any]]:
        """Headless no-SSH Feishu OAuth completion: accepts either raw code or pasted callback URL."""
        if not isinstance(payload, dict):
            return HTTPStatus.BAD_REQUEST, {"error": "Expected JSON object"}
        raw_input = str(payload.get("callback_url") or payload.get("code") or "").strip()
        if not raw_input:
            return HTTPStatus.BAD_REQUEST, {"error": "Provide callback_url or code"}
        code = raw_input
        if "://" in raw_input or "?" in raw_input:
            qs = parse_qs(urlparse(raw_input).query)
            code = (qs.get("code") or [""])[0].strip()
        if not code:
            return HTTPStatus.BAD_REQUEST, {"error": "Could not extract `code` query parameter from pasted URL"}
        cfg = self.current_config()
        feishu = FeishuConnector(self.workspace, cfg)
        try:
            res = feishu.exchange_code(code)
            return HTTPStatus.OK, {"ok": True, "user_name": res.get("user_name") or "", "open_id": res.get("open_id") or ""}
        except Exception as exc:  # noqa: BLE001
            safe_err, _ = redact_secrets(str(exc))
            return HTTPStatus.BAD_GATEWAY, {"ok": False, "error": safe_err[:240]}

    def handle_import_bundle(self, raw_bytes: bytes) -> tuple[int, dict[str, Any]]:
        try:
            res = import_workspace_bundle(self.workspace, raw_bytes)
            return HTTPStatus.OK, res
        except BundleSecurityError as exc:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}


SETUP_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Better Me Brain · Setup &amp; Pairing</title>
<style>
  :root { --bg:#0d1117; --card:#161b22; --border:#30363d; --text:#e6edf3; --muted:#8b949e; --accent:#58a6ff; --ok:#3fb950; --danger:#f85149; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); line-height:1.5; }
  .wrap { max-width:860px; margin:32px auto; padding:0 16px 48px; }
  h1 { font-size:22px; margin:0 0 6px; }
  .sub { color:var(--muted); font-size:13px; margin-bottom:24px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:18px 20px; margin-bottom:16px; }
  .card h2 { font-size:15px; margin:0 0 12px; display:flex; align-items:center; justify-content:space-between; }
  label { display:block; font-size:12px; color:var(--muted); margin:10px 0 4px; }
  input, select { width:100%; padding:8px 10px; border-radius:6px; border:1px solid var(--border); background:#0d1117; color:var(--text); font-size:13px; }
  .row { display:grid; grid-template-columns:1fr 1fr; gap:12px; }
  button { background:var(--accent); color:#0d1117; border:none; border-radius:6px; padding:8px 14px; font-weight:600; font-size:13px; cursor:pointer; margin-top:12px; }
  button.sec { background:#21262d; color:var(--text); border:1px solid var(--border); }
  button.danger { background:transparent; color:var(--danger); border:1px solid var(--danger); padding:4px 10px; margin-top:0; font-size:12px; }
  .pill { font-size:11px; padding:2px 8px; border-radius:12px; background:#21262d; color:var(--muted); }
  .pill.ok { color:var(--ok); border:1px solid rgba(63,185,80,.4); }
  .mono { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; background:#0d1117; padding:10px; border-radius:6px; border:1px solid var(--border); word-break:break-all; font-size:12px; margin-top:10px; }
  .msg { font-size:12px; margin-top:8px; color:var(--ok); }
  .msg.err { color:var(--danger); }
  table { width:100%; border-collapse:collapse; font-size:12px; margin-top:10px; }
  th, td { text-align:left; padding:6px 8px; border-bottom:1px solid var(--border); }
  .hide { display:none; }
</style>
</head>
<body>
<div class="wrap">
  <div style="display:flex;align-items:center;justify-content:space-between;">
    <div>
      <h1>Better Me Brain</h1>
      <div class="sub" data-i18n="sub">Single-tenant 24/7 personal brain · Setup, multi-device pairing &amp; optional external channels</div>
    </div>
    <button class="sec" style="margin:0;padding:5px 10px;font-size:12px;" onclick="toggleLang()" id="langBtn">中文</button>
  </div>

  <div id="initCard" class="card hide">
    <h2 data-i18n="init_h">First-Time Security Initialization</h2>
    <div class="sub" data-i18n="init_sub">Copy the one-time <code>setup_token</code> from Brain startup logs (or <code>docker logs</code>) and set an admin password (8+ chars).</div>
    <label data-i18n="lbl_token">One-time Setup Token</label>
    <input id="setupToken" placeholder="bms_..." autocomplete="off" />
    <label data-i18n="lbl_set_pw">Set Admin Password</label>
    <input id="initPassword" type="password" placeholder="At least 8 characters" />
    <button onclick="doInit()" data-i18n="btn_init">Initialize &amp; Sign In</button>
    <div id="initMsg" class="msg"></div>
  </div>

  <div id="loginCard" class="card hide">
    <h2 data-i18n="login_h">Admin Sign In</h2>
    <label data-i18n="lbl_pw">Admin Password</label>
    <input id="loginPassword" type="password" />
    <button onclick="doLogin()" data-i18n="btn_login">Sign In</button>
    <div id="loginMsg" class="msg"></div>
  </div>

  <div id="mainPanel" class="hide">
    <div class="card">
      <h2><span data-i18n="sec1_h">1. Pair Better Me Edge Devices</span> <span id="statusPills"></span></h2>
      <div class="row">
        <div>
          <label data-i18n="lbl_url">Reachable Brain URL for Edge (LAN / Tailscale / EasyTier / HTTPS domain)</label>
          <input id="brainUrlInput" placeholder="http://100.64.0.10:8790" />
        </div>
        <div style="display:flex;align-items:flex-end;">
          <button onclick="createPairCode()" data-i18n="btn_pair">Generate 5-Min One-Time Pair Code</button>
        </div>
      </div>
      <div id="pairResult" class="mono hide"></div>
      <table id="deviceTable"><thead><tr><th data-i18n="th_dev">Device</th><th data-i18n="th_plat">Platform</th><th>Device ID</th><th data-i18n="th_seen">Last Seen</th><th data-i18n="th_act">Action</th></tr></thead><tbody></tbody></table>
    </div>

    <div class="card">
      <h2 data-i18n="sec2_h">2. LLM Provider &amp; Notification Routing</h2>
      <div class="row">
        <div><label>Provider</label><select id="cfg_BETTER_ME_PROVIDER"><option value="openai_compat">openai_compat (OpenAI/DeepSeek/Qwen/Ollama)</option><option value="gemini">gemini</option><option value="anthropic">anthropic</option></select></div>
        <div><label>Model</label><input id="cfg_BETTER_ME_MODEL" /></div>
        <div><label>Base URL</label><input id="cfg_BETTER_ME_BASE_URL" /></div>
        <div><label data-i18n="lbl_apikey">API Key (leave blank to keep saved secret)</label><input id="cfg_BETTER_ME_API_KEY" type="password" /></div>
        <div><label data-i18n="lbl_policy">Notification Routing Policy</label><select id="cfg_BETTER_ME_NOTIFY_POLICY"><option value="edge_then_fallback">edge_then_fallback (Edge when online, external app fallback)</option><option value="edge_only">edge_only (Official Edge apps only)</option><option value="always_external">always_external (Always mirror to external apps)</option></select></div>
        <div><label data-i18n="lbl_fbmin">Off-desk Fallback Delay (minutes)</label><input id="cfg_BETTER_ME_EDGE_FALLBACK_MIN" type="number" min="0" /></div>
      </div>
      <button onclick="saveSettings()" data-i18n="btn_save">Save Settings</button>
      <button class="sec" onclick="testLLM()" data-i18n="btn_test">Test LLM Connection</button>
      <div id="cfgMsg" class="msg"></div>
    </div>

    <div class="card">
      <h2 data-i18n="sec3_h">3. Optional External Push &amp; Chat Apps</h2>
      <div class="row">
        <div><label>Telegram Bot Token</label><input id="cfg_BETTER_ME_TELEGRAM_BOT_TOKEN" type="password" /></div>
        <div><label>Telegram Owner Chat ID</label><input id="cfg_BETTER_ME_TELEGRAM_CHAT_ID" /></div>
        <div><label>Bark URL (iOS)</label><input id="cfg_BETTER_ME_BARK_URL" type="password" placeholder="https://api.day.app/your_key" /></div>
        <div><label>ntfy Topic URL</label><input id="cfg_BETTER_ME_NTFY_URL" placeholder="https://ntfy.sh/your-secret-topic" /></div>
        <div><label>Feishu / Lark App ID</label><input id="cfg_FEISHU_APP_ID" /></div>
        <div><label>Feishu / Lark App Secret</label><input id="cfg_FEISHU_APP_SECRET" type="password" /></div>
        <div><label>Feishu Relay URL (optional)</label><input id="cfg_FEISHU_RELAY_URL" /></div>
        <div><label>Generic Webhook URL (optional)</label><input id="cfg_BETTER_ME_NOTIFY_WEBHOOK" /></div>
      </div>
      <button onclick="saveSettings()" data-i18n="btn_save_ext">Save External Channels</button>
      <button class="sec" onclick="getFeishuUrl()" data-i18n="btn_fs_url">Get Feishu OAuth Link (No-SSH)</button>
      <div id="feishuAuthBox" class="hide" style="margin-top:10px;">
        <div id="feishuAuthLink" class="mono"></div>
        <label data-i18n="lbl_fs_cb">Paste the redirected callback URL (containing <code>?code=...</code>) here:</label>
        <input id="feishuCallbackUrl" placeholder="http://127.0.0.1:8765/oauth/feishu/callback?code=..." />
        <button class="sec" onclick="completeFeishuOAuth()" data-i18n="btn_fs_done">Complete Feishu Auth</button>
      </div>
      <div id="extMsg" class="msg"></div>
    </div>

    <div class="card">
      <h2 data-i18n="sec4_h">4. Import Legacy Migration Bundle (.bm-bundle)</h2>
      <input id="bundleFile" type="file" accept=".bm-bundle,.zip" />
      <button class="sec" onclick="uploadBundle()" data-i18n="btn_import">Upload &amp; Import Safely</button>
      <div id="bundleMsg" class="msg"></div>
    </div>
  </div>
</div>
<script>
const I18N = {
  en: {
    sub: "Single-tenant 24/7 personal brain · Setup, multi-device pairing & optional external channels",
    init_h: "First-Time Security Initialization",
    init_sub: "Copy the one-time setup_token from Brain startup logs (or docker logs) and set an admin password (8+ chars).",
    lbl_token: "One-time Setup Token", lbl_set_pw: "Set Admin Password", btn_init: "Initialize & Sign In",
    login_h: "Admin Sign In", lbl_pw: "Admin Password", btn_login: "Sign In",
    sec1_h: "1. Pair Better Me Edge Devices", lbl_url: "Reachable Brain URL for Edge (LAN / Tailscale / EasyTier / HTTPS)",
    btn_pair: "Generate 5-Min One-Time Pair Code", th_dev: "Device", th_plat: "Platform", th_seen: "Last Seen", th_act: "Action",
    sec2_h: "2. LLM Provider & Notification Routing", lbl_apikey: "API Key (leave blank to keep saved secret)",
    lbl_policy: "Notification Routing Policy", lbl_fbmin: "Off-desk Fallback Delay (minutes)",
    btn_save: "Save Settings", btn_test: "Test LLM Connection",
    sec3_h: "3. Optional External Push & Chat Apps", btn_save_ext: "Save External Channels",
    btn_fs_url: "Get Feishu OAuth Link (No-SSH)", lbl_fs_cb: "Paste redirected callback URL (?code=...) here:", btn_fs_done: "Complete Feishu Auth",
    sec4_h: "4. Import Legacy Migration Bundle (.bm-bundle)", btn_import: "Upload & Import Safely"
  },
  zh: {
    sub: "单租户个人常驻主脑 · 初始化、多设备配对与可选外部通道配置",
    init_h: "首次初始化安全认证",
    init_sub: "请从 Brain 启动日志（或 docker logs）中复制一次性 setup_token，并设置管理员口令（至少 8 位）。",
    lbl_token: "一次性 Setup Token", lbl_set_pw: "设置管理员口令", btn_init: "初始化并登录",
    login_h: "管理员登录", lbl_pw: "管理员口令", btn_login: "登录",
    sec1_h: "1. 配对 Better Me Edge 随身设备", lbl_url: "Edge 访问本 Brain 的地址（局域网 / Tailscale / EasyTier / HTTPS 域名）",
    btn_pair: "生成 5 分钟一次性配对码", th_dev: "设备名", th_plat: "平台", th_seen: "最近活跃", th_act: "操作",
    sec2_h: "2. 大模型与推送路由策略", lbl_apikey: "API Key（留空保持已保存密钥不变）",
    lbl_policy: "推送路由策略", lbl_fbmin: "离机降级等待（分钟）",
    btn_save: "保存配置", btn_test: "测试模型连通性",
    sec3_h: "3. 可选外部推送 / 对话 App（全部按需启用）", btn_save_ext: "保存外部通道",
    btn_fs_url: "获取飞书授权链接（免 SSH）", lbl_fs_cb: "授权完成后，把浏览器跳转后的完整网址（含 ?code=...）粘贴到这里：", btn_fs_done: "完成飞书绑定",
    sec4_h: "4. 导入旧单机迁移包（.bm-bundle）", btn_import: "上传并安全导入"
  }
};
let LANG = localStorage.getItem("bm_lang") || ((navigator.language || "").toLowerCase().startsWith("zh") ? "zh" : "en");
function applyLang() {
  const dict = I18N[LANG] || I18N.en;
  document.querySelectorAll("[data-i18n]").forEach(el => { const k = el.getAttribute("data-i18n"); if (dict[k]) el.textContent = dict[k]; });
  document.getElementById("langBtn").textContent = LANG === "zh" ? "English" : "中文";
}
function toggleLang() { LANG = LANG === "zh" ? "en" : "zh"; localStorage.setItem("bm_lang", LANG); applyLang(); }
applyLang();
function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }
let CSRF = "";
async function api(path, method="GET", body=null) {
  const hdrs = {};
  if (CSRF) hdrs["X-CSRF-Token"] = CSRF;
  if (body !== null && !(body instanceof ArrayBuffer)) hdrs["Content-Type"] = "application/json";
  const res = await fetch(path, { method, headers: hdrs, body: body instanceof ArrayBuffer ? body : (body ? JSON.stringify(body) : null) });
  const data = await res.json().catch(() => ({}));
  return { ok: res.ok, status: res.status, data };
}
async function loadState() {
  const r = await api("/setup/api/state");
  document.getElementById("initCard").classList.toggle("hide", r.data.initialized);
  document.getElementById("loginCard").classList.toggle("hide", !r.data.initialized || r.data.authenticated);
  document.getElementById("mainPanel").classList.toggle("hide", !r.data.authenticated);
  if (!r.data.authenticated) return;
  CSRF = r.data.csrf_token || "";
  if (r.data.candidate_urls && r.data.candidate_urls.length) document.getElementById("brainUrlInput").value = r.data.candidate_urls[0];
  const st = r.data.status || {};
  document.getElementById("statusPills").innerHTML = `<span class="pill ok">OCR: ${esc(st.ocr_backend)}</span> <span class="pill">inbox: ${esc(st.inbox_pending)}</span>`;
  const s = r.data.settings || {};
  for (const k of Object.keys(s)) {
    const el = document.getElementById("cfg_" + k);
    if (el && typeof s[k] === "string") el.value = s[k];
  }
  const tbody = document.querySelector("#deviceTable tbody");
  tbody.innerHTML = "";
  const devs = r.data.devices || [];
  if (!devs.length) {
    tbody.innerHTML = "<tr><td colspan=5 style='color:#8b949e'>暂无已配对 Edge 设备</td></tr>";
  } else {
    for (const d of devs) {
      const tr = document.createElement("tr");
      const tdName = document.createElement("td"); tdName.textContent = (d.device_name || "") + (d.revoked ? " (已吊销)" : "");
      const tdPlat = document.createElement("td"); tdPlat.textContent = d.platform || "";
      const tdId = document.createElement("td"); const code = document.createElement("code"); code.textContent = d.device_id || ""; tdId.appendChild(code);
      const tdSeen = document.createElement("td"); tdSeen.textContent = String(d.last_seen_at || "").slice(0, 16);
      const tdAct = document.createElement("td");
      if (!d.revoked) {
        const btn = document.createElement("button"); btn.className = "danger"; btn.textContent = "吊销";
        btn.addEventListener("click", () => revokeDev(d.device_id));
        tdAct.appendChild(btn);
      }
      tr.append(tdName, tdPlat, tdId, tdSeen, tdAct);
      tbody.appendChild(tr);
    }
  }
}
async function doInit() {
  const r = await api("/setup/api/init", "POST", { setup_token: document.getElementById("setupToken").value, password: document.getElementById("initPassword").value });
  const el = document.getElementById("initMsg");
  el.className = r.ok ? "msg" : "msg err";
  el.textContent = r.ok ? "初始化成功" : (r.data.error || "失败");
  if (r.ok) loadState();
}
async function doLogin() {
  const r = await api("/setup/api/login", "POST", { password: document.getElementById("loginPassword").value });
  const el = document.getElementById("loginMsg");
  el.className = r.ok ? "msg" : "msg err";
  el.textContent = r.ok ? "登录成功" : (r.data.error || "登录失败");
  if (r.ok) loadState();
}
async function createPairCode() {
  const r = await api("/setup/api/pair-code", "POST", { brain_url: document.getElementById("brainUrlInput").value });
  const box = document.getElementById("pairResult");
  box.classList.remove("hide");
  box.textContent = r.ok ? `配对码: ${r.data.pair_code}\n配对串: ${r.data.pairing_uri || "(未填 URL)"}\n有效期至: ${r.data.expires_at}\n命令行示例: better-me-edge pair "${r.data.pairing_uri || ""}"` : (r.data.error || "失败");
}
async function revokeDev(id) {
  await api("/setup/api/revoke", "POST", { device_id: id });
  loadState();
}
async function saveSettings() {
  const keys = ["BETTER_ME_PROVIDER","BETTER_ME_MODEL","BETTER_ME_BASE_URL","BETTER_ME_API_KEY","BETTER_ME_NOTIFY_POLICY","BETTER_ME_EDGE_FALLBACK_MIN","BETTER_ME_TELEGRAM_BOT_TOKEN","BETTER_ME_TELEGRAM_CHAT_ID","BETTER_ME_BARK_URL","BETTER_ME_NTFY_URL","FEISHU_APP_ID","FEISHU_APP_SECRET","FEISHU_RELAY_URL","BETTER_ME_NOTIFY_WEBHOOK"];
  const payload = {};
  for (const k of keys) { const el = document.getElementById("cfg_" + k); if (el) payload[k] = el.value; }
  const r = await api("/setup/api/config", "POST", payload);
  const el = document.getElementById("cfgMsg");
  el.className = r.ok ? "msg" : "msg err";
  el.textContent = r.ok ? ("已保存: " + (r.data.updated_keys || []).join(", ")) : (r.data.error || "失败");
}
async function testLLM() {
  const r = await api("/setup/api/test-llm", "POST", { BETTER_ME_PROVIDER: document.getElementById("cfg_BETTER_ME_PROVIDER").value, BETTER_ME_MODEL: document.getElementById("cfg_BETTER_ME_MODEL").value, BETTER_ME_BASE_URL: document.getElementById("cfg_BETTER_ME_BASE_URL").value, BETTER_ME_API_KEY: document.getElementById("cfg_BETTER_ME_API_KEY").value });
  const el = document.getElementById("cfgMsg");
  el.className = r.ok ? "msg" : "msg err";
  el.textContent = r.ok ? ("连通成功: " + r.data.reply) : ("连通失败: " + (r.data.error || ""));
}
async function getFeishuUrl() {
  const r = await api("/setup/api/feishu/auth-url", "POST", {});
  if (r.ok && new RegExp("^https?://", "i").test(String(r.data.authorize_url || ""))) {
    document.getElementById("feishuAuthBox").classList.remove("hide");
    const box = document.getElementById("feishuAuthLink");
    box.textContent = "";
    const a = document.createElement("a");
    a.href = r.data.authorize_url;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.style.color = "#58a6ff";
    a.textContent = "点此打开飞书授权页面";
    box.appendChild(a);
  } else { document.getElementById("extMsg").textContent = r.data.error || "请先保存飞书配置"; }
}
async function completeFeishuOAuth() {
  const r = await api("/setup/api/feishu/exchange", "POST", { callback_url: document.getElementById("feishuCallbackUrl").value });
  const el = document.getElementById("extMsg");
  el.className = r.ok ? "msg" : "msg err";
  el.textContent = r.ok ? ("飞书绑定成功: " + (r.data.user_name || r.data.open_id)) : (r.data.error || "失败");
  if (r.ok) loadState();
}
async function uploadBundle() {
  const f = document.getElementById("bundleFile").files[0];
  if (!f) return;
  const buf = await f.arrayBuffer();
  const r = await api("/setup/api/import-bundle", "POST", buf);
  const el = document.getElementById("bundleMsg");
  el.className = r.ok ? "msg" : "msg err";
  el.textContent = r.ok ? `导入成功：${r.data.imported_count} 个文件 (commit ${r.data.commit})` : (r.data.error || "导入失败");
}
loadState();
</script>
</body>
</html>
"""
