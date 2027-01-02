"""Zero-dependency HTTP/SSE client for Better Me Edge -> Brain Protocol v1 + cross-platform desktop notifications."""

from __future__ import annotations

import base64
import gzip
import http.client
import json
import platform
import shutil
import subprocess
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request
from urllib.parse import quote, urlparse

from better_me_edge import __version__ as EDGE_VERSION
from better_me_edge.config import EdgeConfig
from better_me_protocol.releases import (
    fetch_latest_github_release,
    is_newer_version,
    is_safe_release_url,
)
from better_me_protocol.schema import (
    PROTOCOL_VERSION,
    is_private_or_loopback_url,
    parse_pairing_uri,
)


class BrainClientError(RuntimeError):
    """Base error for Edge -> Brain communication failures."""


class InsecureBrainURLError(BrainClientError):
    """Raised when attempting plaintext HTTP to a non-private public Brain URL."""


def validate_brain_url_security(url: str, *, allow_insecure_public_http: bool = False) -> str:
    clean = (url or "").strip().rstrip("/")
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise BrainClientError(f"Invalid Brain URL: {url!r}")
    if parsed.scheme == "http" and not allow_insecure_public_http and not is_private_or_loopback_url(clean):
        raise InsecureBrainURLError(
            f"Refusing plaintext HTTP to public address {clean!r}. "
            "Use HTTPS (e.g. Caddy / Cloudflare Tunnel) or a private LAN / Tailscale / EasyTier address."
        )
    return clean


def send_desktop_notification(title: str, body: str) -> bool:
    """Best-effort native desktop notification across macOS, Linux, and Windows (zero third-party deps)."""
    clean_title = " ".join((title or "Better Me").splitlines()).strip()[:120]
    clean_body = " ".join((body or "").splitlines()).strip()[:220]
    sys_name = platform.system()
    try:
        if sys_name == "Darwin":
            res = subprocess.run(
                [
                    "osascript",
                    "-e",
                    "on run argv",
                    "-e",
                    'display notification (item 2 of argv) with title "Better Me" subtitle (item 1 of argv)',
                    "-e",
                    "end run",
                    "--",
                    clean_title,
                    clean_body,
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=8,
            )
            return res.returncode == 0
        if sys_name == "Linux":
            notify_bin = shutil.which("notify-send")
            if not notify_bin:
                return False
            res = subprocess.run(
                [notify_bin, "--", f"Better Me · {clean_title}", clean_body],
                capture_output=True,
                text=True,
                check=False,
                timeout=8,
            )
            return res.returncode == 0
        if sys_name == "Windows":
            ps = shutil.which("powershell") or shutil.which("pwsh")
            if not ps:
                return False
            # Pass title/body via env vars to avoid PowerShell string-injection issues
            script = (
                "Add-Type -AssemblyName System.Windows.Forms;"
                "$n = New-Object System.Windows.Forms.NotifyIcon;"
                "$n.Icon = [System.Drawing.SystemIcons]::Information;"
                "$n.Visible = $true;"
                "$n.ShowBalloonTip(5000, $env:BM_NOTIF_TITLE, $env:BM_NOTIF_BODY, [System.Windows.Forms.ToolTipIcon]::Info);"
            )
            import os

            env = dict(os.environ)
            env["BM_NOTIF_TITLE"] = f"Better Me · {clean_title}"
            env["BM_NOTIF_BODY"] = clean_body
            res = subprocess.run(
                [ps, "-NoProfile", "-Command", script],
                capture_output=True,
                text=True,
                env=env,
                check=False,
                timeout=10,
            )
            return res.returncode == 0
    except Exception:  # noqa: BLE001
        return False
    return False


class BrainClient:
    """Protocol v1 client communicating with a single Better Me Brain."""

    def __init__(self, config: EdgeConfig, *, timeout_sec: float = 20.0) -> None:
        self.config = config
        self.timeout_sec = max(2.0, float(timeout_sec))

    def _base_url(self) -> str:
        return validate_brain_url_security(
            self.config.brain_url,
            allow_insecure_public_http=self.config.allow_insecure_public_http,
        )

    def _headers(self, *, authenticated: bool = True, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs = {
            "X-BetterMe-Protocol": str(PROTOCOL_VERSION),
            "User-Agent": f"better-me-edge/{EDGE_VERSION}",
        }
        if authenticated and self.config.device_token:
            hdrs["Authorization"] = f"Bearer {self.config.device_token}"
        if extra:
            hdrs.update(extra)
        return hdrs

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        authenticated: bool = True,
        compress: bool = True,
        timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        extra: dict[str, str] = {}
        data: bytes | None = None
        if payload is not None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            extra["Content-Type"] = "application/json; charset=utf-8"
            if compress and len(raw) >= 1024:
                data = gzip.compress(raw)
                extra["Content-Encoding"] = "gzip"
            else:
                data = raw
        req = urllib.request.Request(
            url,
            data=data,
            headers=self._headers(authenticated=authenticated, extra=extra),
            method=method,
        )
        eff_timeout = self.timeout_sec if timeout_sec is None else max(2.0, float(timeout_sec))
        # Refuse automatic redirects so Bearer tokens and payloads are never forwarded or downgraded to HTTP
        class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
                raise urllib.error.HTTPError(req.full_url, code, f"Refused HTTP redirect to {newurl}", headers, fp)

        opener = urllib.request.build_opener(_NoRedirectHandler())
        try:
            with opener.open(req, timeout=eff_timeout) as resp:
                raw_out = resp.read().decode("utf-8", errors="replace")
                if not raw_out.strip():
                    return resp.status, {}
                parsed = json.loads(raw_out)
                return resp.status, parsed if isinstance(parsed, dict) else {"value": parsed}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                parsed = {"error": body[:300]}
            return exc.code, parsed if isinstance(parsed, dict) else {"error": str(parsed)}
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise BrainClientError(f"Brain request failed ({method} {url}): {exc}") from exc

    def pair(
        self,
        *,
        brain_url: str,
        pair_code: str,
        self_identities: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Pair this Edge device with Brain using a one-time pairing code and persist credentials."""
        clean_url = validate_brain_url_security(
            brain_url,
            allow_insecure_public_http=self.config.allow_insecure_public_http,
        )
        if not self.config.client_fingerprint:
            self.config.save()
        payload = {
            "pair_code": pair_code.strip(),
            "client_fingerprint": self.config.client_fingerprint,
            "device_name": self.config.device_name,
            "platform": self.config.platform_name,
            "edge_version": EDGE_VERSION,
            "capabilities": self.config.enabled_capabilities(),
            "self_identities": list(self_identities or []),
        }
        status, body = self._request_json(
            "POST",
            f"{clean_url}/v1/pair",
            payload=payload,
            authenticated=False,
            compress=False,
        )
        if status != 200:
            raise BrainClientError(f"Pairing failed (HTTP {status}): {body.get('error') or body}")

        self.config.brain_url = clean_url
        self.config.device_id = str(body.get("device_id") or "")
        self.config.device_token = str(body.get("device_token") or "")
        self.config.brain_id = str(body.get("brain_id") or "")
        self.config.save()
        return body

    def pair_from_uri(
        self,
        pairing_uri: str,
        *,
        self_identities: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        brain_url, pair_code = parse_pairing_uri(pairing_uri)
        return self.pair(brain_url=brain_url, pair_code=pair_code, self_identities=self_identities)

    def health(self) -> tuple[bool, float, dict[str, Any]]:
        """Probe Brain `/v1/health`. Returns (ok, latency_ms, body)."""
        t0 = time.monotonic()
        try:
            url = f"{self._base_url()}/v1/health"
            status, body = self._request_json("GET", url, authenticated=True)
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            if status != 200 or body.get("status") != "ok":
                return False, latency_ms, body
            if self.config.is_paired and not body.get("device_id"):
                return False, latency_ms, {**body, "error": "Device token invalid or revoked; please re-pair."}
            return True, latency_ms, body
        except Exception as exc:  # noqa: BLE001
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            return False, latency_ms, {"error": str(exc)}

    def post_ingest(self, endpoint: str, payload: dict[str, Any]) -> tuple[str, int, dict[str, Any]]:
        """Post one queued item to Brain. Returns (outcome, http_status, body).

        outcome is one of: 'ok' | 'retry' | 'auth_error' | 'dead_letter'.
        """
        ep = endpoint if endpoint.startswith("/") else f"/{endpoint}"
        try:
            url = f"{self._base_url()}{ep}"
            status, body = self._request_json("POST", url, payload=payload, authenticated=True, compress=True)
        except InsecureBrainURLError as exc:
            return "auth_error", 0, {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            return "retry", 0, {"error": str(exc)}

        if 200 <= status < 300:
            return "ok", status, body
        if status in (401, 403):
            return "auth_error", status, body
        if status in (400, 413, 422):
            return "dead_letter", status, body
        return "retry", status, body

    def chat(self, text: str, *, session_hint: str = "edge_cli") -> dict[str, Any]:
        url = f"{self._base_url()}/v1/chat"
        status, body = self._request_json(
            "POST",
            url,
            payload={"text": text, "session_hint": session_hint},
            authenticated=True,
            compress=False,
            timeout_sec=max(self.timeout_sec, 120.0),
        )
        if status != 200:
            raise BrainClientError(f"Chat failed (HTTP {status}): {body.get('error') or body}")
        return body

    def send_outbox_feedback(
        self,
        item_id: str,
        *,
        action: str,
        note: str = "",
        deliver_after: str = "",
    ) -> dict[str, Any]:
        from urllib.parse import quote

        safe_item_id = quote(str(item_id or "").strip(), safe="")
        url = f"{self._base_url()}/v1/outbox/{safe_item_id}/feedback"
        status, body = self._request_json(
            "POST",
            url,
            payload={"action": action, "note": note, "deliver_after": deliver_after},
            authenticated=True,
            compress=False,
        )
        if status != 200:
            raise BrainClientError(f"Feedback failed (HTTP {status}): {body.get('error') or body}")
        return body

    def query_search(
        self,
        query: str,
        *,
        scope: str = ".",
        source: str = "",
        actor: str = "",
        days: int = 0,
        limit: int = 10,
    ) -> dict[str, Any]:
        url = f"{self._base_url()}/v1/query/search"
        status, body = self._request_json(
            "POST",
            url,
            payload={
                "query": query,
                "scope": scope,
                "source": source,
                "actor": actor,
                "days": days,
                "limit": limit,
            },
            authenticated=True,
            compress=False,
        )
        if status != 200:
            raise BrainClientError(f"Query search failed (HTTP {status}): {body.get('error') or body}")
        return body

    def query_context(
        self,
        *,
        sections: list[str] | None = None,
        topic_name: str = "",
        person_query: str = "",
        person_depth: int = 1,
    ) -> dict[str, Any]:
        url = f"{self._base_url()}/v1/query/context"
        status, body = self._request_json(
            "POST",
            url,
            payload={
                "sections": list(sections or []),
                "topic_name": topic_name,
                "person_query": person_query,
                "person_depth": person_depth,
            },
            authenticated=True,
            compress=False,
        )
        if status != 200:
            raise BrainClientError(f"Query context failed (HTTP {status}): {body.get('error') or body}")
        return body

    def query_overview(self) -> dict[str, Any]:
        """Fetch Brain transparency snapshot (threads, recent, runs, chat policies, digest status)."""
        url = f"{self._base_url()}/v1/query/overview"
        status, body = self._request_json("GET", url, authenticated=True, timeout_sec=20.0)
        if status == 200 and body.get("ok"):
            return body
        if status == 404:
            # Graceful fallback for older Brain versions without /v1/query/overview
            ctx = self.query_context(sections=["threads", "recent", "principles", "self", "topics"])
            ok_h, _, h_info = self.health()
            return {
                "ok": True,
                "digest_status": (h_info.get("digest_status") if ok_h else {}) or {},
                "sections": ctx.get("sections") or {},
                "topics": ctx.get("topics") or [],
                "recent_runs": [],
                "chat_policies": [],
            }
        raise BrainClientError(f"Query overview failed (HTTP {status}): {body.get('error') or body}")

    def fetch_latest_release_via_brain(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """Fetch latest GitHub release metadata proxied through the paired Brain."""
        suffix = "?refresh=1" if force_refresh else ""
        url = f"{self._base_url()}/v1/edge/latest-release{suffix}"
        status, body = self._request_json("GET", url, authenticated=True, timeout_sec=15.0)
        if status != 200 or not body.get("ok"):
            raise BrainClientError(f"Brain release proxy failed (HTTP {status}): {body.get('error') or body}")
        return body

    def check_for_updates(
        self,
        *,
        force_refresh: bool = False,
        github_fetcher: Callable[[], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Check for newer Edge releases: direct GitHub first, falling back to paired Brain proxy."""
        fetcher = github_fetcher or (lambda: fetch_latest_github_release(timeout_sec=6.0))
        source = "github"
        release_data: dict[str, Any] | None = None
        direct_err = ""
        try:
            release_data = fetcher()
        except Exception as exc:  # noqa: BLE001
            direct_err = str(exc)
            if self.config.is_paired:
                try:
                    release_data = self.fetch_latest_release_via_brain(force_refresh=force_refresh)
                    source = "brain_proxy"
                except Exception as proxy_exc:  # noqa: BLE001
                    raise BrainClientError(
                        f"GitHub unreachable ({direct_err}); Brain proxy fallback failed ({proxy_exc})"
                    ) from proxy_exc
            else:
                raise BrainClientError(f"GitHub unreachable ({direct_err})") from exc

        tag_name = str(release_data.get("tag_name") or "").strip()
        latest_version = str(release_data.get("version") or tag_name.lstrip("vV")).strip()
        html_url = str(release_data.get("html_url") or "").strip()
        if not is_safe_release_url(html_url):
            html_url = ""

        sys_name = platform.system()
        plat_key = "macos" if sys_name == "Darwin" else ("windows" if sys_name == "Windows" else "linux")
        raw_assets = release_data.get("assets") if isinstance(release_data.get("assets"), dict) else {}
        matched_asset: dict[str, Any] | None = None
        cand = raw_assets.get(plat_key)
        if isinstance(cand, dict):
            cand_url = str(cand.get("url") or "").strip()
            if is_safe_release_url(cand_url):
                matched_asset = {
                    "name": str(cand.get("name") or "").strip(),
                    "url": cand_url,
                    "size": int(cand.get("size") or 0),
                }

        def _safe_asset(key: str) -> dict[str, Any] | None:
            entry = raw_assets.get(key)
            if not isinstance(entry, dict):
                return None
            u = str(entry.get("url") or "").strip()
            if not is_safe_release_url(u):
                return None
            return {
                "name": str(entry.get("name") or "").strip(),
                "url": u,
                "size": int(entry.get("size") or 0),
            }

        runtime_asset = _safe_asset("runtime")
        runtime_sha_asset = _safe_asset("runtime_sha256")

        return {
            "ok": True,
            "current_version": EDGE_VERSION,
            "latest_version": latest_version,
            "tag_name": tag_name or (f"v{latest_version}" if latest_version else ""),
            "has_update": bool(latest_version and is_newer_version(latest_version, EDGE_VERSION)),
            "can_hot_update": bool(runtime_asset and runtime_sha_asset),
            "source": source,
            "platform": plat_key,
            "html_url": html_url,
            "asset": matched_asset,
            "runtime_asset": runtime_asset,
            "runtime_sha256_asset": runtime_sha_asset,
            "notes": str(release_data.get("notes") or "")[:1500],
            "published_at": str(release_data.get("published_at") or ""),
        }

    def fetch_runtime_bundle_via_brain(self, tag_name: str) -> tuple[bytes, str]:
        """Download verified runtime zip + sha256 via paired Brain proxy."""
        url = f"{self._base_url()}/v1/edge/runtime-bundle?tag={quote(tag_name, safe='')}"
        status, body = self._request_json("GET", url, authenticated=True, timeout_sec=30.0)
        if status != 200 or not body.get("ok"):
            raise BrainClientError(f"Brain runtime proxy failed (HTTP {status}): {body.get('error') or body}")
        zip_b64 = str(body.get("zip_b64") or "")
        sha256 = str(body.get("sha256") or "")
        if not zip_b64 or not sha256:
            raise BrainClientError("Brain runtime proxy returned incomplete bundle")
        try:
            zip_bytes = base64.b64decode(zip_b64)
        except Exception as exc:  # noqa: BLE001
            raise BrainClientError(f"Malformed runtime base64 payload: {exc}") from exc
        return zip_bytes, sha256

    def apply_runtime_update(
        self,
        *,
        force_refresh: bool = True,
        github_fetcher: Callable[[], dict[str, Any]] | None = None,
        direct_downloader: Callable[[str, int], bytes] | None = None,
    ) -> dict[str, Any]:
        """Check for newer Edge runtime, download + verify SHA-256, and install atomically."""
        from better_me_edge.updater import fetch_and_install_runtime_update

        release_info = self.check_for_updates(force_refresh=force_refresh, github_fetcher=github_fetcher)
        proxy_dl = self.fetch_runtime_bundle_via_brain if self.config.is_paired else None
        return fetch_and_install_runtime_update(
            self.config.edge_home,
            current_version=EDGE_VERSION,
            release_info=release_info,
            proxy_downloader=proxy_dl,
            direct_downloader=direct_downloader,
        )

    def stream_events(
        self,
        on_event: Callable[[str, str, dict[str, Any]], None],
        stop_event: threading.Event,
        *,
        initial_last_event_id: str = "",
        on_auth_error: Callable[[str], None] | None = None,
        reconnect_base_sec: float = 2.0,
    ) -> None:
        """Blocking outbound SSE loop with automatic Last-Event-ID reconnect."""
        last_eid = initial_last_event_id
        backoff = max(0.2, float(reconnect_base_sec))

        while not stop_event.is_set():
            try:
                url = f"{self._base_url()}/v1/stream"
                extra = {"Accept": "text/event-stream"}
                if last_eid:
                    extra["Last-Event-ID"] = last_eid
                req = urllib.request.Request(
                    url,
                    headers=self._headers(authenticated=True, extra=extra),
                    method="GET",
                )
                class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
                    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
                        raise urllib.error.HTTPError(req.full_url, code, f"Refused HTTP redirect to {newurl}", headers, fp)

                opener = urllib.request.build_opener(_NoRedirectHandler())
                with opener.open(req, timeout=60) as resp:
                    backoff = max(0.2, float(reconnect_base_sec))
                    cur_id = ""
                    cur_event = "message"
                    data_lines: list[str] = []

                    for raw_line in resp:
                        if stop_event.is_set():
                            return
                        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                        if not line:
                            if data_lines:
                                if stop_event.is_set():
                                    return
                                raw_data = "\n".join(data_lines)
                                try:
                                    parsed = json.loads(raw_data)
                                except json.JSONDecodeError:
                                    parsed = {"raw": raw_data}
                                if cur_id:
                                    last_eid = cur_id
                                try:
                                    on_event(cur_id, cur_event, parsed if isinstance(parsed, dict) else {"value": parsed})
                                except Exception:  # noqa: BLE001
                                    pass
                            cur_id = ""
                            cur_event = "message"
                            data_lines = []
                            continue
                        if line.startswith(":"):
                            continue
                        if line.startswith("id:"):
                            cur_id = line[3:].strip()
                        elif line.startswith("event:"):
                            cur_event = line[6:].strip()
                        elif line.startswith("data:"):
                            data_lines.append(line[5:].lstrip())
            except urllib.error.HTTPError as exc:
                if stop_event.is_set():
                    return
                if exc.code in (401, 403):
                    if on_auth_error:
                        on_auth_error(f"HTTP {exc.code}: device token invalid or revoked")
                    stop_event.wait(min(300.0, backoff * 4))
                    backoff = min(75.0, backoff * 2)
                    continue
                stop_event.wait(backoff)
                backoff = min(60.0, backoff * 2)
            except Exception:  # noqa: BLE001
                if stop_event.is_set():
                    return
                stop_event.wait(backoff)
                backoff = min(60.0, backoff * 2)
