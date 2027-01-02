"""Zero-port stdio JSON-Lines IPC host for native macOS (Swift) and Windows (WPF) Edge clients.

Replaces the localhost HTTP web UI completely: native platform apps spawn `better-me-edge ipc` as a
managed child process, send JSON-Lines RPC requests over stdin, and receive structured responses plus
real-time Brain SSE notifications (`outbox_push`, `outbox_resolved`, `pocket_update`, `auth_error`,
`sync_complete`, `log`) over stdout.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import threading
from typing import Any, Callable, TextIO

from better_me_edge import __version__ as EDGE_VERSION
from better_me_edge.client import BrainClientError
from better_me_edge.runner import EdgeRunner
from better_me_edge.updater import RuntimeUpdateError
from better_me_protocol.redact import redact_secrets
from better_me_protocol.schema import PROTOCOL_VERSION


def _safe_config_dict(runner: EdgeRunner) -> dict[str, Any]:
    cfg = runner.config.to_dict()
    cfg.pop("device_token", None)
    return cfg


class EdgeIPCServer:
    """Line-delimited JSON RPC + event stream bridge between EdgeRunner and a native desktop shell."""

    def __init__(
        self,
        runner: EdgeRunner,
        *,
        in_stream: TextIO | None = None,
        out_stream: TextIO | None = None,
        on_restart_requested: Callable[[], None] | None = None,
    ) -> None:
        self.runner = runner
        self._in = in_stream if in_stream is not None else sys.stdin
        self._out = out_stream if out_stream is not None else sys.stdout
        self._on_restart_requested = on_restart_requested
        self._write_lock = threading.Lock()
        self._workers_lock = threading.Lock()
        self._workers: set[threading.Thread] = set()
        self._stop_event = threading.Event()
        self.restart_requested = False

        # Native shell handles notifications and structured logs directly (no osascript / PowerShell popups)
        self.runner.notifier = lambda _t, _b: True
        self.runner._logger = self._emit_log

    def _write_json(self, obj: dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            try:
                self._out.write(line)
                self._out.flush()
            except OSError:
                self._stop_event.set()

    def _emit_event(self, event: str, data: dict[str, Any]) -> None:
        self._write_json({"type": "event", "event": event, "data": data})

    def _emit_log(self, message: str) -> None:
        safe_msg, _ = redact_secrets(str(message or ""))
        self._emit_event(
            "log",
            {
                "ts": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                "message": safe_msg,
            },
        )

    def _build_status(self) -> dict[str, Any]:
        return {
            "edge_version": EDGE_VERSION,
            "protocol_version": PROTOCOL_VERSION,
            "doctor": self.runner.doctor(),
            "config": _safe_config_dict(self.runner),
            "pocket_count": self.runner.pocket_count,
            "last_auth_error": redact_secrets(self.runner.last_auth_error)[0],
        }

    def handle_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Dispatch a single RPC method synchronously and return its JSON-serializable result dict."""
        m = (method or "").strip()
        if m == "status":
            return self._build_status()

        if m == "brain_overview":
            if not self.runner.config.is_paired:
                raise ValueError("尚未配对 Brain，请先完成配对后再查看大脑总结。")
            return self.runner.client.query_overview()

        if m == "diagnostics":
            report = self.runner.doctor()
            text = json.dumps(
                {
                    "edge_version": EDGE_VERSION,
                    "protocol_version": PROTOCOL_VERSION,
                    "doctor": report,
                },
                ensure_ascii=False,
                indent=2,
            )
            safe_text, _ = redact_secrets(text)
            return {"report": report, "text": safe_text}

        if m == "pair":
            uri = str(params.get("uri") or "").strip()
            url = str(params.get("url") or "").strip()
            code = str(params.get("code") or "").strip()
            dev_name = str(params.get("device_name") or "").strip()
            prev_dev_name = self.runner.config.device_name
            prev_insecure = self.runner.config.allow_insecure_public_http
            if dev_name:
                self.runner.config.device_name = dev_name
            if "allow_insecure_http" in params:
                self.runner.config.allow_insecure_public_http = bool(params.get("allow_insecure_http"))
            try:
                identities = self.runner.detect_self_identities()
                if uri:
                    res = self.runner.client.pair_from_uri(uri, self_identities=identities)
                elif url and code:
                    res = self.runner.client.pair(brain_url=url, pair_code=code, self_identities=identities)
                else:
                    raise ValueError("Provide either `uri` (bm://pair?...) or both `url` and `code`.")
                self.runner.restart_notification_thread()
                safe = {k: v for k, v in res.items() if k != "device_token"}
                safe["config"] = _safe_config_dict(self.runner)
                return safe
            except Exception:
                self.runner.config.device_name = prev_dev_name
                self.runner.config.allow_insecure_public_http = prev_insecure
                raise

        if m == "unpair":
            self.runner.stop_notification_thread()
            self.runner.config.brain_url = ""
            self.runner.config.device_id = ""
            self.runner.config.device_token = ""
            self.runner.config.brain_id = ""
            self.runner.last_auth_error = ""
            self.runner.pocket_count = 0
            self.runner.config.save()
            return {"ok": True, "config": _safe_config_dict(self.runner)}

        if m == "sync_once":
            def _on_sync_progress(p: dict[str, Any]) -> None:
                cur = int(p.get("current") or 0)
                tot = int(p.get("total") or 0)
                pct = int((cur * 100) / tot) if tot > 0 else 0
                self._emit_event(
                    "progress",
                    {
                        "active": True,
                        "phase": str(p.get("phase") or "upload"),
                        "current": cur,
                        "total": tot,
                        "percent": pct,
                        "detail": f"正在上传队列 {cur}/{tot} 批…",
                    },
                )

            self._emit_event("progress", {"active": True, "phase": "collect", "current": 0, "total": 0, "percent": 0, "detail": "正在扫描本机采集源…"})
            try:
                return self.runner.sync_once(
                    flush_agents=bool(params.get("flush_agents", False)),
                    git_backfill_commits=max(0, int(params.get("git_backfill") or 0)),
                    progress_cb=_on_sync_progress,
                )
            finally:
                self._emit_event("progress", {"active": False, "phase": "idle", "current": 0, "total": 0, "percent": 100, "detail": ""})

        if m == "chat":
            txt = str(params.get("text") or "").strip()
            if not txt:
                raise ValueError("Empty message")
            hint = str(params.get("session_hint") or f"edge_{self.runner.config.platform_name}").strip()
            return self.runner.client.chat(txt, session_hint=hint)

        if m == "feedback":
            item_id = str(params.get("item_id") or "").strip()
            action = str(params.get("action") or "").strip()
            if not item_id or not action:
                raise ValueError("Missing item_id or action")
            return self.runner.client.send_outbox_feedback(
                item_id,
                action=action,
                note=str(params.get("note") or ""),
                deliver_after=str(params.get("deliver_after") or ""),
            )

        if m == "project_upsert":
            p = str(params.get("path") or "").strip()
            if not p:
                raise ValueError("Missing path")
            raw_git = params.get("git_watch")
            git_arg = None if raw_git is None else bool(raw_git)
            rule = self.runner.config.upsert_project_rule(
                Path(p),
                policy=str(params.get("policy") or "normal"),
                git_watch=git_arg,
            )
            self.runner.config.save()
            return {
                "rule": rule.to_dict(),
                "project_rules": [r.to_dict() for r in self.runner.config.project_rules],
            }

        if m == "project_remove":
            p = str(params.get("path") or "").strip()
            if not p:
                raise ValueError("Missing path")
            removed = self.runner.config.remove_project_rule(Path(p))
            self.runner.config.save()
            return {
                "removed": removed,
                "project_rules": [r.to_dict() for r in self.runner.config.project_rules],
            }

        if m == "update_settings":
            cfg = self.runner.config
            if "device_name" in params and str(params.get("device_name") or "").strip():
                cfg.device_name = str(params["device_name"]).strip()
            if "enable_agent_logs" in params:
                cfg.enable_agent_logs = bool(params["enable_agent_logs"])
            if "enable_git_docs" in params:
                cfg.enable_git_docs = bool(params["enable_git_docs"])
            if "enable_wechat" in params:
                cfg.enable_wechat = bool(params["enable_wechat"])
            if "enable_notifications" in params:
                cfg.enable_notifications = bool(params["enable_notifications"])
            if "allow_insecure_public_http" in params:
                cfg.allow_insecure_public_http = bool(params["allow_insecure_public_http"])
            if "wechat_sensitivity" in params:
                sens = str(params.get("wechat_sensitivity") or "normal").strip().lower()
                if sens not in ("normal", "private", "local_only"):
                    raise ValueError(f"Invalid wechat_sensitivity: {sens!r}")
                cfg.wechat_sensitivity = sens
            if "sync_interval_seconds" in params:
                cfg.sync_interval_seconds = max(5, int(params["sync_interval_seconds"]))
            if "agent_idle_flush_seconds" in params:
                cfg.agent_idle_flush_seconds = max(5, int(params["agent_idle_flush_seconds"]))
            cfg.save()
            if cfg.enable_notifications and cfg.is_paired:
                self.runner.ensure_notification_thread()
            elif not cfg.enable_notifications:
                self.runner.stop_notification_thread()
            return {"ok": True, "config": _safe_config_dict(self.runner)}

        if m == "initial_sync":
            raw_days = params.get("days", 30)
            days = 0 if raw_days is None else max(0, int(raw_days))
            unlimited = days == 0
            raw_git_commits = params.get("git_commits", -1 if unlimited else 20)
            git_commits = -1 if unlimited else max(0, int(raw_git_commits))
            only_new = bool(params.get("only_new_sources", False))
            range_label = "全部历史（不设上限）" if unlimited else f"近 {days} 天历史"
            state_before = self.runner.sync_state()
            target_sources = (
                list(state_before["new_sources_pending_init"])
                if (only_new and state_before["new_sources_pending_init"])
                else list(state_before["active_sources"])
            )

            self._emit_event(
                "progress",
                {
                    "active": True,
                    "phase": "initial_sync",
                    "current": 0,
                    "total": 100,
                    "percent": 5,
                    "detail": f"正在准备初始化同步（{range_label}）…",
                },
            )
            try:
                agent_res: dict[str, Any] = {"skipped": True}
                git_res: dict[str, Any] = {"skipped": True}
                wechat_res: dict[str, Any] = {"ok": True, "skipped": True, "batches_enqueued": 0, "messages_enqueued": 0}
                covered: list[str] = []

                if not only_new or "agent_logs" in target_sources:
                    self._emit_event(
                        "progress",
                        {"active": True, "phase": "agent_scan", "current": 1, "total": 4, "percent": 15, "detail": "正在扫描本机桌面 Agent 会话…"},
                    )
                    agent_res = self.runner.agent_collector.collect(flush_all=True)
                    if self.runner.config.enable_agent_logs:
                        covered.append("agent_logs")

                if not only_new or "git_docs" in target_sources:
                    self._emit_event(
                        "progress",
                        {"active": True, "phase": "git_scan", "current": 2, "total": 4, "percent": 25, "detail": "正在扫描白名单 Git 仓库近期提交…"},
                    )
                    git_res = self.runner.git_collector.collect(backfill_commits=git_commits)
                    if self.runner.config.enable_git_docs and self.runner.git_collector.status().get("valid_git_repos", 0) > 0:
                        covered.append("git_docs")

                if (not only_new or "wechat" in target_sources) and self.runner.config.enable_wechat and self.runner.wechat_collector.status().get("ready"):
                    def _on_init_wx_progress(p: dict[str, Any]) -> None:
                        cur = int(p.get("current") or 0)
                        tot = int(p.get("total") or 0)
                        pct = 30 + (int((cur * 35) / tot) if tot > 0 else 5)
                        chat_name = str(p.get("chat_name") or "")
                        msgs = int(p.get("messages") or 0)
                        detail = str(p.get("detail") or f"正在扫描微信{range_label} {cur}/{tot}（{chat_name} · 已提取 {msgs} 条）")
                        self._emit_event(
                            "progress",
                            {"active": True, "phase": "wechat_scan", "current": cur, "total": tot, "percent": pct, "detail": detail},
                        )

                    wechat_res = self.runner.wechat_collector.collect(
                        lookback_hours=0 if unlimited else days * 24,
                        is_bootstrap=True,
                        progress_cb=_on_init_wx_progress,
                    )
                    if wechat_res.get("ok") and not wechat_res.get("skipped"):
                        covered.append("wechat")

                total_sent = 0
                total_retried = 0
                total_dead = 0
                auth_err = ""
                last_queue = self.runner.store.queue_stats()
                initial_pending = max(1, int(last_queue.get("pending") or 0))
                while not self._stop_event.is_set():
                    def _on_init_upload(p: dict[str, Any]) -> None:
                        done_so_far = total_sent + int(p.get("sent") or 0)
                        pct = min(99, 65 + int((done_so_far * 35) / initial_pending))
                        self._emit_event(
                            "progress",
                            {
                                "active": True,
                                "phase": "upload",
                                "current": done_so_far,
                                "total": initial_pending,
                                "percent": pct,
                                "detail": f"正在上传初始化批次 {done_so_far}/{initial_pending} 到 Brain…",
                            },
                        )

                    fl = self.runner.flush_queue(limit=200, progress_cb=_on_init_upload)
                    total_sent += int(fl.get("sent") or 0)
                    total_retried += int(fl.get("retried") or 0)
                    total_dead += int(fl.get("dead_letter") or 0)
                    last_queue = fl.get("queue") or last_queue
                    if fl.get("auth_error"):
                        auth_err = str(fl["auth_error"])
                        break
                    if int(fl.get("sent") or 0) == 0:
                        break

                new_state = self.runner.sync_state()
                if not auth_err:
                    new_state = self.runner.record_initial_sync_completed(covered)
                return {
                    "collected": {
                        "agent_logs": agent_res,
                        "git_docs": git_res,
                        "wechat": wechat_res,
                    },
                    "flushed": {
                        "sent": total_sent,
                        "retried": total_retried,
                        "dead_letter": total_dead,
                        "auth_error": auth_err,
                        "queue": last_queue,
                    },
                    "sync_state": new_state,
                }
            finally:
                self._emit_event("progress", {"active": False, "phase": "idle", "current": 0, "total": 0, "percent": 100, "detail": ""})

        if m == "wechat_setup":
            timeout_sec = max(30, min(600, int(params.get("timeout_seconds") or 180)))

            def _on_setup_prog(p: dict[str, Any]) -> None:
                self._emit_event("progress", {"active": True, **p})

            self._emit_event(
                "progress",
                {"active": True, "phase": "wechat_setup", "current": 5, "total": 100, "percent": 5, "detail": "正在启动一键配置微信…"},
            )
            try:
                return self.runner.wechat_collector.setup(
                    auto_install=True,
                    timeout_seconds=timeout_sec,
                    progress_cb=_on_setup_prog,
                )
            finally:
                self._emit_event("progress", {"active": False, "phase": "idle", "current": 0, "total": 0, "percent": 100, "detail": ""})

        if m == "wechat_bootstrap":
            raw_days = params.get("days", 30)
            days = 0 if raw_days is None else max(0, int(raw_days))
            unlimited = days == 0
            range_label = "全部历史" if unlimited else f"近 {days} 天"
            self.runner.config.enable_wechat = True
            self.runner.config.save()

            def _on_wx_progress(p: dict[str, Any]) -> None:
                phase = str(p.get("phase") or "wechat_scan")
                cur = int(p.get("current") or 0)
                tot = int(p.get("total") or 0)
                pct = int((cur * 60) / tot) if tot > 0 else 5
                chat_name = str(p.get("chat_name") or "")
                msgs = int(p.get("messages") or 0)
                detail = str(p.get("detail") or f"正在扫描微信会话 {cur}/{tot}（{chat_name} · 已提取 {msgs} 条消息）")
                self._emit_event(
                    "progress",
                    {"active": True, "phase": phase, "current": cur, "total": tot, "percent": pct, "detail": detail},
                )

            self._emit_event(
                "progress",
                {"active": True, "phase": "wechat_sync", "current": 0, "total": 0, "percent": 2, "detail": f"正在启动微信{range_label}历史冷启动…"},
            )
            try:
                col = self.runner.wechat_collector.collect(
                    lookback_hours=0 if unlimited else days * 24,
                    is_bootstrap=True,
                    progress_cb=_on_wx_progress,
                )
                total_sent = 0
                total_retried = 0
                total_dead = 0
                auth_err = ""
                last_queue = self.runner.store.queue_stats()
                initial_pending = max(1, int(last_queue.get("pending") or 0))
                while not self._stop_event.is_set():
                    def _on_upload_prog(p: dict[str, Any]) -> None:
                        uploaded_so_far = total_sent + int(p.get("sent") or 0)
                        pct = min(99, 60 + int((uploaded_so_far * 40) / initial_pending))
                        self._emit_event(
                            "progress",
                            {
                                "active": True,
                                "phase": "upload",
                                "current": uploaded_so_far,
                                "total": initial_pending,
                                "percent": pct,
                                "detail": f"正在上传微信历史批次 {uploaded_so_far}/{initial_pending}…",
                            },
                        )

                    fl = self.runner.flush_queue(limit=200, progress_cb=_on_upload_prog)
                    total_sent += int(fl.get("sent") or 0)
                    total_retried += int(fl.get("retried") or 0)
                    total_dead += int(fl.get("dead_letter") or 0)
                    last_queue = fl.get("queue") or last_queue
                    if fl.get("auth_error"):
                        auth_err = str(fl["auth_error"])
                        break
                    if int(fl.get("sent") or 0) == 0:
                        break
                return {
                    "collected": col,
                    "flushed": {
                        "sent": total_sent,
                        "retried": total_retried,
                        "dead_letter": total_dead,
                        "auth_error": auth_err,
                        "queue": last_queue,
                    },
                }
            finally:
                self._emit_event("progress", {"active": False, "phase": "idle", "current": 0, "total": 0, "percent": 100, "detail": ""})

        if m == "check_update":
            return self.runner.client.check_for_updates(force_refresh=bool(params.get("force_refresh", False)))

        if m == "apply_update":
            res = self.runner.client.apply_runtime_update(force_refresh=bool(params.get("force_refresh", True)))
            will_restart = bool(res.get("updated"))
            if will_restart:
                self.restart_requested = True

                def _trigger_restart() -> None:
                    self._emit_event("restart_requested", {"version": str(res.get("version") or "")})
                    if self._on_restart_requested is not None:
                        self._on_restart_requested()
                    self._stop_event.set()

                threading.Timer(0.2, _trigger_restart).start()
            return {**res, "restarting": will_restart}

        if m == "shutdown":
            threading.Timer(0.05, self._stop_event.set).start()
            return {"ok": True}

        raise ValueError(f"Unknown IPC method: {m!r}")

    def _dispatch_line(self, raw_line: str) -> None:
        line = raw_line.strip()
        if not line:
            return
        req_id: Any = None
        try:
            msg = json.loads(line)
            if not isinstance(msg, dict):
                raise ValueError("IPC request must be a JSON object")
            req_id = msg.get("id")
            method = str(msg.get("method") or "").strip()
            params = msg.get("params")
            if params is None:
                params = {}
            if not isinstance(params, dict):
                raise ValueError("IPC params must be a JSON object")
        except Exception as exc:  # noqa: BLE001
            self._write_json({"type": "response", "id": req_id, "ok": False, "error": str(exc)})
            return

        def _worker() -> None:
            try:
                result = self.handle_request(method, params)
                self._write_json({"type": "response", "id": req_id, "ok": True, "result": result})
            except (BrainClientError, RuntimeUpdateError, ValueError, OSError) as exc:
                safe_err, _ = redact_secrets(str(exc))
                self._write_json({"type": "response", "id": req_id, "ok": False, "error": safe_err})
            except Exception as exc:  # noqa: BLE001
                safe_err, _ = redact_secrets(f"{type(exc).__name__}: {exc}")
                self._write_json({"type": "response", "id": req_id, "ok": False, "error": safe_err})
            finally:
                with self._workers_lock:
                    self._workers.discard(threading.current_thread())

        t = threading.Thread(target=_worker, daemon=True, name=f"edge-ipc-{method}")
        with self._workers_lock:
            self._workers.add(t)
        t.start()

    def _read_stdin_loop(self) -> None:
        try:
            for raw_line in self._in:
                if self._stop_event.is_set():
                    break
                self._dispatch_line(raw_line)
        except OSError:
            pass
        finally:
            # Parent native app closed stdin -> shut down cleanly (zero orphan processes)
            self._stop_event.set()

    def serve(self, *, run_background_loop: bool = True) -> bool:
        """Run IPC reader + EdgeRunner loop until EOF, shutdown, or hot-update restart.

        Returns True if a hot-update restart (exit code 42) was requested.
        """
        self._write_json(
            {
                "type": "ready",
                "edge_version": EDGE_VERSION,
                "protocol_version": PROTOCOL_VERSION,
                "paired": self.runner.config.is_paired,
                "platform": self.runner.config.platform_name,
            }
        )

        def _on_sse_event(eid: str, ename: str, data: dict[str, Any]) -> None:
            payload = dict(data) if isinstance(data, dict) else {"value": data}
            if eid:
                payload.setdefault("event_id", eid)
            self._emit_event(ename, payload)

        def _on_auth_err(msg: str) -> None:
            safe_msg, _ = redact_secrets(msg)
            self._emit_event("auth_error", {"message": safe_msg})

        def _on_sync(res: dict[str, Any]) -> None:
            self._emit_event("sync_complete", res)

        reader = threading.Thread(target=self._read_stdin_loop, daemon=True, name="edge-ipc-stdin")
        reader.start()

        if run_background_loop:
            self.runner.run_forever(
                stop_event=self._stop_event,
                on_event=_on_sse_event,
                on_auth_error=_on_auth_err,
                on_sync=_on_sync,
                require_initial_sync=True,
            )
        else:
            self._stop_event.wait()

        # Drain any in-flight RPC workers so responses flush cleanly before exit
        with self._workers_lock:
            pending_workers = list(self._workers)
        for worker in pending_workers:
            worker.join(timeout=5.0)

        return self.restart_requested
