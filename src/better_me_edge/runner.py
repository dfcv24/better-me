"""Edge orchestration loop: collectors -> SQLite outbox -> Brain HTTP client -> SSE desktop notifications."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import signal
import threading
import time
from typing import Any, Callable

from better_me_edge.client import BrainClient, send_desktop_notification
from better_me_edge.collectors.agent_logs import AgentLogsCollector
from better_me_edge.collectors.git_docs import GitDocsCollector
from better_me_edge.collectors.wechat_macos import WeChatEdgeCollector
from better_me_edge.config import EdgeConfig
from better_me_edge.queue import EdgeStore
from better_me_protocol.redact import redact_secrets


class _CompositeStopEvent:
    """Stop event that triggers when either the outer runner stop or per-thread stop fires."""

    def __init__(self, outer: threading.Event, inner: threading.Event) -> None:
        self._outer = outer
        self._inner = inner

    def is_set(self) -> bool:
        return self._outer.is_set() or self._inner.is_set()

    def set(self) -> None:
        self._inner.set()

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        if timeout is None:
            while not self.is_set():
                if self._inner.wait(0.2):
                    return True
            return True
        deadline = time.monotonic() + max(0.0, float(timeout))
        while not self.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self.is_set()
            if self._inner.wait(min(0.2, remaining)):
                return True
        return True


class EdgeRunner:
    """Coordinates all local collectors, offline queue flushing, and outbound SSE notifications."""

    def __init__(
        self,
        config: EdgeConfig,
        *,
        store: EdgeStore | None = None,
        client: BrainClient | None = None,
        agent_collector: AgentLogsCollector | None = None,
        git_collector: GitDocsCollector | None = None,
        wechat_collector: WeChatEdgeCollector | None = None,
        notifier: Callable[[str, str], bool] = send_desktop_notification,
        logger: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config
        self.store = store or EdgeStore(config.db_path)
        self.client = client or BrainClient(config)
        self.agent_collector = agent_collector or AgentLogsCollector(config, self.store)
        self.git_collector = git_collector or GitDocsCollector(config, self.store)
        self.wechat_collector = wechat_collector or WeChatEdgeCollector(config, self.store)
        self.notifier = notifier
        self._logger = logger
        self.pocket_count: int = 0
        self.last_auth_error: str = ""
        self._sync_lock = threading.Lock()
        self._sse_lock = threading.Lock()
        self._sse_thread: threading.Thread | None = None
        self._sse_stop: threading.Event | None = None
        self._sse_thread_stop: threading.Event | None = None
        self._sse_on_event: Callable[[str, str, dict[str, Any]], None] | None = None
        self._sse_on_auth_error: Callable[[str], None] | None = None
        self._auth_err_notified: bool = False

    def _log(self, message: str) -> None:
        if self._logger is not None:
            try:
                self._logger(message)
            except Exception:  # noqa: BLE001
                pass
            return
        print(message, flush=True)

    def detect_self_identities(self) -> list[dict[str, str]]:
        identities: list[dict[str, str]] = []
        wx = self.wechat_collector.detect_self_identity()
        if wx:
            identities.append(
                {
                    "channel": wx["channel"],
                    "external_id": wx["external_id"],
                    "display_name": wx.get("display_name", ""),
                    "verified_by": wx.get("verified_by", "chatvault_active_wxid"),
                }
            )
        return identities

    def collect_once(
        self,
        *,
        now_ts: float | None = None,
        flush_agents: bool = False,
        git_backfill_commits: int = 0,
        wechat_lookback_hours: int = 24,
        wechat_bootstrap: bool = False,
    ) -> dict[str, Any]:
        agent_res = self.agent_collector.collect(now_ts=now_ts, flush_all=flush_agents)
        git_res = self.git_collector.collect(backfill_commits=git_backfill_commits)
        wechat_res = self.wechat_collector.collect(
            lookback_hours=wechat_lookback_hours,
            is_bootstrap=wechat_bootstrap,
        )
        return {
            "agent_logs": agent_res,
            "git_docs": git_res,
            "wechat": wechat_res,
            "queue": self.store.queue_stats(),
        }

    @staticmethod
    def _describe_sent_item(endpoint: str, payload: dict[str, Any], body: dict[str, Any]) -> list[dict[str, Any]]:
        """Extract clean, redacted import ledger entries from a successfully uploaded queue item."""
        if endpoint == "/v1/ingest/chat_batch":
            channel = str(payload.get("channel") or "wechat").strip() or "wechat"
            chat_name = redact_secrets(str(payload.get("chat_name") or payload.get("chat_id") or "聊天"))[0][:120]
            if isinstance(payload.get("days"), list):
                raw_cnt = sum(len(d.get("messages") or []) for d in payload["days"] if isinstance(d, dict))
            else:
                raw_cnt = len(payload.get("messages") or [])
            ingested = int(body.get("ingested_messages") or raw_cnt or 1)
            routing = str(body.get("routing_mode") or body.get("status") or "accepted")
            return [{"source": channel, "title": chat_name, "item_count": ingested, "routing_mode": routing}]

        if endpoint == "/v1/ingest/events":
            events = payload.get("events") if isinstance(payload.get("events"), list) else [payload]
            results = body.get("results") if isinstance(body.get("results"), list) else []
            out: list[dict[str, Any]] = []
            for idx, ev in enumerate(events):
                if not isinstance(ev, dict):
                    continue
                src = str(ev.get("source") or ev.get("kind") or "event").strip()
                title = redact_secrets(str(ev.get("title") or src))[0][:140]
                st = str(results[idx].get("status") if idx < len(results) and isinstance(results[idx], dict) else "accepted")
                out.append({"source": src, "title": title, "item_count": 1, "routing_mode": st})
            return out or [{"source": "event", "title": "事件批次", "item_count": 1, "routing_mode": "accepted"}]

        if endpoint == "/v1/ingest/contacts":
            channel = str(payload.get("channel") or "wechat").strip() or "wechat"
            cnt = len(payload.get("contacts") or [])
            return [
                {
                    "source": f"{channel}:contacts",
                    "title": f"联系人快照（{cnt} 位）",
                    "item_count": cnt,
                    "routing_mode": "merged",
                }
            ]

        return [{"source": endpoint.strip("/") or "edge", "title": endpoint, "item_count": 1, "routing_mode": "accepted"}]

    def flush_queue(
        self,
        *,
        limit: int = 50,
        now_ts: float | None = None,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        if not self.config.is_paired:
            return {
                "sent": 0,
                "retried": 0,
                "dead_letter": 0,
                "auth_error": "Edge is not paired with a Brain yet.",
                "queue": self.store.queue_stats(),
            }

        sent = 0
        retried = 0
        dead = 0
        auth_err = ""

        items = self.store.due_items(limit=limit, now_ts=now_ts)
        total_due = len(items)
        for idx, item in enumerate(items, start=1):
            if progress_cb is not None:
                try:
                    progress_cb({"phase": "upload", "current": idx, "total": total_due, "sent": sent})
                except Exception:  # noqa: BLE001
                    pass
            outcome, status_code, body = self.client.post_ingest(item.endpoint, item.payload)
            if outcome == "ok":
                self.store.mark_sent(item.id)
                sent += 1
                self.last_auth_error = ""
                for entry in self._describe_sent_item(item.endpoint, item.payload, body):
                    self.store.record_import(
                        source=entry["source"],
                        title=entry["title"],
                        item_count=entry["item_count"],
                        routing_mode=entry["routing_mode"],
                        endpoint=item.endpoint,
                    )
            elif outcome == "dead_letter":
                err_msg = f"HTTP {status_code}: {body.get('error') or body}"
                self.store.mark_dead_letter(item.id, err_msg)
                dead += 1
            elif outcome == "auth_error":
                auth_err = f"HTTP {status_code}: {body.get('error') or 'Device token invalid or revoked'}"
                self.last_auth_error = auth_err
                break
            else:
                err_msg = f"HTTP {status_code}: {body.get('error') or body}"
                self.store.mark_retry(item.id, err_msg, now_ts=now_ts)
                retried += 1

        if sent > 0:
            self.store.set_kv(
                "last_successful_sync_at",
                datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            )

        return {
            "sent": sent,
            "retried": retried,
            "dead_letter": dead,
            "auth_error": auth_err,
            "queue": self.store.queue_stats(),
        }

    def _current_active_sources(self) -> list[str]:
        """Return list of currently active/configured local sources that can supply historical data."""
        sources: list[str] = []
        if self.config.enable_agent_logs:
            sources.append("agent_logs")
        if self.config.enable_git_docs and self.git_collector.status().get("valid_git_repos", 0) > 0:
            sources.append("git_docs")
        if self.config.enable_wechat and self.wechat_collector.status().get("ready"):
            sources.append("wechat")
        return sources

    def sync_state(self) -> dict[str, Any]:
        """Return whether initial historical sync has completed and whether newly enabled sources need backfill."""
        completed_at = self.store.get_kv("initial_sync_completed_at", "")
        raw_sources = self.store.get_kv("initial_sync_sources", "[]")
        try:
            synced_sources = json.loads(raw_sources)
            if not isinstance(synced_sources, list):
                synced_sources = []
        except json.JSONDecodeError:
            synced_sources = []
        synced_set = {str(s) for s in synced_sources if s}
        active_now = self._current_active_sources()
        completed = bool(completed_at)
        pending_new = [s for s in active_now if s not in synced_set] if completed else []
        return {
            "initial_sync_completed": completed,
            "initial_sync_completed_at": completed_at,
            "initial_sync_sources": sorted(synced_set),
            "active_sources": active_now,
            "new_sources_pending_init": pending_new,
        }

    def record_initial_sync_completed(self, sources: list[str] | None = None) -> dict[str, Any]:
        """Persist completion timestamp and union of sources covered by historical initial sync."""
        prev = self.sync_state()
        merged = set(prev["initial_sync_sources"])
        for s in (sources if sources is not None else self._current_active_sources()):
            if s:
                merged.add(str(s))
        now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        self.store.set_kv("initial_sync_completed_at", now_iso)
        self.store.set_kv("initial_sync_sources", json.dumps(sorted(merged), ensure_ascii=False))
        return self.sync_state()

    def sync_once(
        self,
        *,
        now_ts: float | None = None,
        flush_agents: bool = False,
        git_backfill_commits: int = 0,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        with self._sync_lock:
            collected = self.collect_once(
                now_ts=now_ts,
                flush_agents=flush_agents,
                git_backfill_commits=git_backfill_commits,
            )
            flushed = self.flush_queue(now_ts=now_ts, progress_cb=progress_cb)
            return {"collected": collected, "flushed": flushed}

    def start_notification_thread(
        self,
        stop_event: threading.Event,
        *,
        on_event: Callable[[str, str, dict[str, Any]], None] | None = None,
        on_auth_error: Callable[[str], None] | None = None,
    ) -> threading.Thread | None:
        if on_event is not None:
            self._sse_on_event = on_event
        if on_auth_error is not None:
            self._sse_on_auth_error = on_auth_error
        if not self.config.is_paired or not self.config.enable_notifications:
            return None

        with self._sse_lock:
            if self._sse_thread is not None and self._sse_thread.is_alive():
                return self._sse_thread
            self._sse_stop = stop_event
            inner_stop = threading.Event()
            self._sse_thread_stop = inner_stop
            composite_stop = _CompositeStopEvent(stop_event, inner_stop)
            self._auth_err_notified = False
            last_eid = self.store.get_kv("last_sse_event_id", "")
            event_cb = self._sse_on_event
            auth_cb = self._sse_on_auth_error

            def _handle_event(eid: str, ename: str, data: dict[str, Any]) -> None:
                if composite_stop.is_set():
                    return
                self._auth_err_notified = False
                if eid and not eid.startswith("init_"):
                    self.store.set_kv("last_sse_event_id", eid)
                if ename == "outbox_push":
                    title = str(data.get("title") or "Better Me 提醒")
                    body = str(data.get("body") or "")
                    self.notifier(title, body)
                elif ename == "pocket_update":
                    self.pocket_count = int(data.get("on_next_chat_count") or 0)
                if event_cb is not None:
                    event_cb(eid, ename, data)

            def _on_auth_err(msg: str) -> None:
                if composite_stop.is_set():
                    return
                self.last_auth_error = msg
                if auth_cb is not None:
                    try:
                        auth_cb(msg)
                    except Exception:  # noqa: BLE001
                        pass
                if not self._auth_err_notified:
                    self._auth_err_notified = True
                    self.notifier("设备连接已失效", "请在 Better Me Edge 中重新配对 Brain。")

            t = threading.Thread(
                target=self.client.stream_events,
                args=(_handle_event, composite_stop),
                kwargs={"initial_last_event_id": last_eid, "on_auth_error": _on_auth_err},
                daemon=True,
                name="edge-sse-stream",
            )
            t.start()
            self._sse_thread = t
            return t

    def stop_notification_thread(self) -> None:
        """Stop any running SSE notification listener."""
        with self._sse_lock:
            if self._sse_thread_stop is not None:
                self._sse_thread_stop.set()
            self._sse_thread = None
            self._sse_thread_stop = None
            self._auth_err_notified = False

    def ensure_notification_thread(self) -> threading.Thread | None:
        """Start SSE notification thread dynamically after pairing if not already running."""
        stop = self._sse_stop or threading.Event()
        return self.start_notification_thread(stop)

    def restart_notification_thread(self) -> threading.Thread | None:
        """Stop any existing SSE listener (e.g. after re-pairing), reset cursor, and start a fresh stream."""
        with self._sse_lock:
            if self._sse_thread_stop is not None:
                self._sse_thread_stop.set()
            self._sse_thread = None
            self._sse_thread_stop = None
            self._auth_err_notified = False
            self.last_auth_error = ""
            self.store.set_kv("last_sse_event_id", "")
        stop = self._sse_stop or threading.Event()
        return self.start_notification_thread(stop)

    def run_forever(
        self,
        *,
        stop_event: threading.Event | None = None,
        on_event: Callable[[str, str, dict[str, Any]], None] | None = None,
        on_auth_error: Callable[[str], None] | None = None,
        on_sync: Callable[[dict[str, Any]], None] | None = None,
        require_initial_sync: bool = False,
    ) -> None:
        stop = stop_event or threading.Event()
        with self._sse_lock:
            if self._sse_stop is not None and self._sse_stop is not stop and self._sse_thread_stop is not None:
                self._sse_thread_stop.set()
                self._sse_thread = None
                self._sse_thread_stop = None
            self._sse_stop = stop
        if on_event is not None:
            self._sse_on_event = on_event
        if on_auth_error is not None:
            self._sse_on_auth_error = on_auth_error

        prev_sigterm = None
        if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM"):
            try:
                prev_sigterm = signal.getsignal(signal.SIGTERM)
                signal.signal(signal.SIGTERM, lambda *_args: stop.set())
            except (ValueError, OSError):
                prev_sigterm = None

        sse_thread = self.start_notification_thread(stop, on_event=on_event, on_auth_error=on_auth_error)
        interval = max(5, int(self.config.sync_interval_seconds))
        self._log(
            f"[better-me-edge] running (device={self.config.device_name}, "
            f"brain={self.config.brain_url or 'UNPAIRED'}, interval={interval}s)"
        )
        waiting_logged = False
        was_waiting_for_init = require_initial_sync and not self.sync_state()["initial_sync_completed"]
        try:
            while not stop.is_set():
                if (
                    self.config.is_paired
                    and self.config.enable_notifications
                    and (self._sse_thread is None or not self._sse_thread.is_alive())
                ):
                    sse_thread = self.start_notification_thread(stop)

                if require_initial_sync and not self.sync_state()["initial_sync_completed"]:
                    if not waiting_logged:
                        waiting_logged = True
                        self._log(
                            "[better-me-edge] waiting for initial sync before starting periodic incremental sync."
                        )
                    stop.wait(5)
                    continue

                if was_waiting_for_init:
                    # Initial sync just completed -> wait one full interval before the first periodic incremental tick
                    was_waiting_for_init = False
                    interval = max(5, int(self.config.sync_interval_seconds))
                    self._log(
                        f"[better-me-edge] initial sync completed; periodic incremental sync enabled (every {interval}s)."
                    )
                    stop.wait(interval)
                    continue

                try:
                    res = self.sync_once()
                    if on_sync is not None:
                        try:
                            on_sync(res)
                        except Exception:  # noqa: BLE001
                            pass
                    fl = res["flushed"]
                    if fl.get("sent") or fl.get("dead_letter") or fl.get("auth_error"):
                        self._log(
                            f"[better-me-edge] sync: sent={fl['sent']} retried={fl['retried']} "
                            f"dead={fl['dead_letter']} pending={fl['queue']['pending']}"
                            + (f" auth_error={fl['auth_error']}" if fl.get("auth_error") else "")
                        )
                except Exception as exc:  # noqa: BLE001
                    safe_err, _ = redact_secrets(str(exc))
                    self._log(f"[better-me-edge] sync error: {safe_err}")
                interval = max(5, int(self.config.sync_interval_seconds))
                stop.wait(interval)
        except KeyboardInterrupt:
            stop.set()
        finally:
            stop.set()
            with self._sse_lock:
                if self._sse_thread_stop is not None:
                    self._sse_thread_stop.set()
                active_sse = self._sse_thread
            if active_sse is not None and active_sse.is_alive():
                active_sse.join(timeout=2.0)
            if prev_sigterm is not None and threading.current_thread() is threading.main_thread():
                try:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                except (ValueError, OSError):
                    pass
            self._log("[better-me-edge] stopped.")

    def doctor(self) -> dict[str, Any]:
        """Traffic-light self-check report (redacted & safe to copy into GitHub issues)."""
        brain_ok = False
        latency_ms = 0.0
        brain_info: dict[str, Any] = {}
        if self.config.is_paired:
            brain_ok, latency_ms, brain_info = self.client.health()
        else:
            brain_info = {"error": "Not paired yet (run `better-me-edge pair <bm://pair?...>`)."}

        qstats = self.store.queue_stats()
        last_sync = self.store.get_kv("last_successful_sync_at", "")
        checks = {
            "brain": {
                "status": "green" if brain_ok else "red",
                "paired": self.config.is_paired,
                "device_id": self.config.device_id,
                "platform": self.config.platform_name,
                "latency_ms": latency_ms,
                "protocol_version": brain_info.get("protocol_version"),
                "brain_version": brain_info.get("brain_version"),
                "inbox_pending": brain_info.get("inbox_pending", 0),
                "last_wake_at": brain_info.get("last_wake_at", ""),
                "digest_status": brain_info.get("digest_status") or {},
                "cloud_sources": brain_info.get("cloud_sources") or {},
                "error": redact_secrets(str(brain_info.get("error") or ""))[0],
            },
            "queue": {
                "status": "red" if qstats["dead_letter"] > 0 else ("yellow" if qstats["pending"] > 20 else "green"),
                **qstats,
                "last_successful_sync_at": last_sync,
            },
            "agent_logs": self.agent_collector.status(),
            "git_docs": self.git_collector.status(),
            "wechat": self.wechat_collector.status(),
        }
        overall = "green" if brain_ok and qstats["dead_letter"] == 0 else "red"
        return {
            "overall": overall,
            "checks": checks,
            "imports": self.store.import_summary(recent_limit=30),
            "sync_state": self.sync_state(),
        }
