"""Platform-agnostic heartbeat scheduler, real-time connector listeners, and due-time outbox delivery."""

from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import platform
import re
import secrets
import subprocess
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request

from better_me.channels import TelegramChannel, send_bark_notification, send_ntfy_notification
from better_me.config import Config
from better_me.connectors.base import SourceConnector
from better_me.connectors.feishu import markdown_to_plain_text
from better_me.connectors.registry import build_connectors
from better_me.engine import BetterMeEngine
from better_me.guard import redact_secrets
from better_me.llm import LLMError
from better_me.prompts import CURRENT_MEMORY_FORMAT_VERSION, MEMORY_MIGRATION_NOTES
from better_me.workspace import OutboxItem, Workspace, atomic_write_text, utc_now_iso


_OUTPUT_PATH_RE = re.compile(r"(outputs/[A-Za-z0-9._/\-\u4e00-\u9fff]+)")
_HTTP_CODE_RE = re.compile(r"\bLLM HTTP (\d{3})\b")


def _extract_output_path(workspace: Workspace, text: str) -> str:
    """Return the first existing workspace/outputs/... path referenced in text, if any."""
    ws_root = workspace.root.resolve()
    outputs_root = (ws_root / "outputs").resolve()
    for match in _OUTPUT_PATH_RE.findall(text or ""):
        rel = match.rstrip(".,;:!?`'\"()[]{）】》")
        if not rel or ".." in Path(rel).parts:
            continue
        candidate = (ws_root / rel).resolve()
        try:
            candidate.relative_to(outputs_root)
        except ValueError:
            continue
        if candidate.is_file():
            return str(candidate)
    return ""


def _enqueue_app_toast(
    workspace: Workspace,
    title: str,
    body: str,
    *,
    action_path: str = "",
    action_url: str = "",
) -> bool:
    """Deliver a clickable frosted-glass toast directly to running Better Me.app via .state/toast_queue/."""
    state_dir = workspace.root / ".state"
    ready_file = state_dir / "app_toast_ready.json"
    if not ready_file.is_file():
        return False
    try:
        meta = json.loads(ready_file.read_text(encoding="utf-8"))
        pid = int(meta.get("pid") or 0)
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return False

    queue_dir = state_dir / "toast_queue"
    queue_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "title": title,
        "body": body,
        "action_path": action_path,
        "action_url": action_url,
        "created_at": utc_now_iso(),
    }
    target = queue_dir / f"{int(time.time() * 1000)}_{secrets.token_hex(4)}.json"
    atomic_write_text(target, json.dumps(payload, ensure_ascii=False))
    return True


def _send_macos_notification(
    title: str,
    subtitle: str,
    *,
    workspace: Workspace | None = None,
    action_path: str = "",
    action_url: str = "",
) -> bool:
    if platform.system() != "Darwin":
        return False
    clean_title = " ".join(markdown_to_plain_text(title).splitlines()).strip()[:120]
    clean_sub = " ".join(markdown_to_plain_text(subtitle).splitlines()).strip()[:160]
    if workspace is not None and _enqueue_app_toast(
        workspace,
        clean_title,
        clean_sub,
        action_path=action_path,
        action_url=action_url,
    ):
        return True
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
            clean_sub,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode == 0


def _send_webhook(webhook_url: str, item: OutboxItem) -> bool:
    payload = {
        "msg_type": "text",
        "content": {"text": f"[Better Me | {item.kind}] {item.title}\n\n{item.body}"},
        "better_me_item": item.to_dict(),
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(webhook_url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, TimeoutError):
        return False


def deliver_due_outbox(
    workspace: Workspace,
    config: Config,
    *,
    now: datetime | None = None,
    macos_notify: bool = False,
    connectors: list[SourceConnector] | None = None,
    notification_router: Any | None = None,
) -> list[dict[str, Any]]:
    """Deliver pending outbox items whose scheduled time has arrived via active Edge devices and/or external channels."""
    # When Brain's NotificationRouter is active and NO Edge is currently connected AND external fallback
    # is suppressed (edge_only or still within edge_then_fallback grace period), keep items pending so
    # they are delivered cleanly once an Edge reconnects or the fallback window expires.
    if notification_router is not None:
        has_online_edge = bool(notification_router.broker.active_device_ids())
        can_fallback = bool(notification_router.should_deliver_external(edge_notified_devices=[]))
        if not has_online_edge and not can_fallback:
            return []

    # Atomically claim due items under outbox lock so concurrent delivery threads never double-send
    with workspace.file_lock("outbox"):
        due = workspace.due_outbox_items(now=now)
        if not due:
            return []
        delivered_at = utc_now_iso()
        for item in due:
            item.status = "delivered"
            item.delivered_at = delivered_at
            path = workspace._outbox_item_path(item.id)
            atomic_write_text(path, json.dumps(item.to_dict(), ensure_ascii=False, indent=2))

    delivered_records: list[dict[str, Any]] = []
    active_connectors = connectors if connectors is not None else build_connectors(workspace, config)

    for item in due:
        channels: list[str] = ["local"]
        edge_notified: list[str] = []
        if notification_router is not None:
            try:
                edge_notified = list(notification_router.deliver_to_edges(item) or [])
                for did in edge_notified:
                    channels.append(f"edge:{did}")
            except Exception:  # noqa: BLE001
                edge_notified = []

        allow_external = (
            True
            if notification_router is None
            else bool(notification_router.should_deliver_external(edge_notified_devices=edge_notified))
        )

        # Guard against Edge disconnecting in the narrow TOCTOU window after claim: revert only if still 'delivered' on disk
        if notification_router is not None and not edge_notified and not allow_external and not macos_notify:
            with workspace.file_lock("outbox"):
                item_path = workspace._outbox_item_path(item.id)
                if item_path.is_file():
                    try:
                        fresh = OutboxItem(**json.loads(item_path.read_text(encoding="utf-8")))
                    except (OSError, json.JSONDecodeError, TypeError, ValueError):
                        fresh = None
                    if fresh is not None and fresh.status == "delivered":
                        fresh.status = "pending"
                        fresh.delivered_at = ""
                        atomic_write_text(
                            item_path,
                            json.dumps(fresh.to_dict(), ensure_ascii=False, indent=2),
                        )
            continue

        action_path = _extract_output_path(workspace, item.body)
        if macos_notify and _send_macos_notification(
            item.title,
            item.body,
            workspace=workspace,
            action_path=action_path,
        ):
            channels.append("macos")
        if allow_external:
            if config.notify_webhook and _send_webhook(config.notify_webhook, item):
                channels.append("webhook")
            if config.bark_url and send_bark_notification(config.bark_url, item):
                channels.append("bark")
            if config.ntfy_url and send_ntfy_notification(config.ntfy_url, item, token=config.ntfy_token):
                channels.append("ntfy")
            tg = TelegramChannel(workspace, config)
            if tg.is_ready() and tg.deliver_outbox_item(item):
                channels.append("telegram_dm")
            for conn in active_connectors:
                if conn.is_ready():
                    try:
                        if conn.deliver_outbox_item(item):
                            channels.append(f"{conn.name}_dm")
                    except Exception:  # noqa: BLE001
                        pass

        delivered_records.append(
            {
                "id": item.id,
                "kind": item.kind,
                "title": item.title,
                "urgency": item.urgency,
                "channels": channels,
                "body": item.body,
            }
        )

    if delivered_records:
        workspace.append_telemetry("deliveries", {"count": len(delivered_records), "items": delivered_records})
        workspace.snapshot(f"deliver: {len(delivered_records)} outbox item(s)")

    return delivered_records


def format_realtime_chat_error(exc: Exception, config: Config) -> str:
    """Format a concise, redacted, user-facing reply when real-time chat fails (never silent hang)."""
    model_label = f"{config.provider}/{config.model}"
    raw_msg, _ = redact_secrets(str(exc))
    status_code: int | None = exc.status_code if isinstance(exc, LLMError) else None
    if status_code is None:
        m = _HTTP_CODE_RE.search(raw_msg)
        if m:
            status_code = int(m.group(1))
    detail_source = exc.error_body if isinstance(exc, LLMError) and exc.error_body else raw_msg
    detail_lower = detail_source.lower()

    is_billing_or_quota = status_code == 402 or any(
        kw in detail_lower
        for kw in (
            "prepayment credits are depleted",
            "insufficient_quota",
            "insufficient balance",
            "insufficient_balance",
            "credit balance is too low",
            "exceeded your current quota",
            "quota exceeded",
        )
    )
    if is_billing_or_quota:
        code_tag = f"（HTTP {status_code}）" if status_code is not None else ""
        return (
            f"⚠️ 暂时无法回复：当前模型 `{model_label}` 额度或余额不足{code_tag}。\n"
            "请前往对应模型平台充值，或在 `.env` 切换其他模型后重启 Better Me 服务。"
        )

    if status_code in (401, 403) or any(
        kw in detail_lower for kw in ("invalid_api_key", "invalid api key", "missing api key", "authentication_error")
    ):
        code_tag = f"（HTTP {status_code}）" if status_code is not None else ""
        return (
            f"⚠️ 暂时无法回复：当前模型 `{model_label}` 鉴权失败{code_tag}，"
            "请检查 `.env` 中的 `BETTER_ME_API_KEY` 或账户权限。"
        )

    if status_code == 429 or "rate limit" in detail_lower or "rate_limit" in detail_lower:
        return f"⚠️ 暂时无法回复：当前模型 `{model_label}` 触发限流或配额上限（HTTP 429），请稍后再试。"

    if status_code in (500, 502, 503, 504, 529):
        return f"⚠️ 暂时无法回复：当前模型服务 `{model_label}` 暂时不可用（HTTP {status_code}），自动重试后仍失败，请稍后再试。"

    is_network = (
        (isinstance(exc, LLMError) and exc.is_network_error)
        or "llm network error" in detail_lower
        or isinstance(exc, (TimeoutError, ConnectionError, urllib.error.URLError))
    )
    if is_network:
        return f"⚠️ 暂时无法回复：连接模型服务 `{model_label}` 超时或网络中断，请稍后再试或检查网络/代理。"

    if status_code is not None:
        return f"⚠️ 暂时无法回复：调用模型 `{model_label}` 返回 HTTP {status_code}，请稍后再试或查看 Better Me 服务日志。"

    compact = " ".join(raw_msg.splitlines()).strip()
    if len(compact) > 160:
        compact = compact[:157] + "..."
    detail_hint = f"（{compact}）" if compact else ""
    return f"⚠️ 暂时无法回复：处理消息时发生异常{detail_hint}，请查看 Better Me 服务日志排查。"


def _spawn_connector_chat_thread(
    connector: SourceConnector,
    workspace: Workspace,
    config: Config,
    stop_event: threading.Event,
    poll_seconds: int,
    *,
    engine: BetterMeEngine | None = None,
    config_provider: Callable[[], Config] | None = None,
) -> threading.Thread:
    """Launch a dedicated non-blocking real-time chat thread for one SourceConnector."""
    active_cfg: Config = config_provider() if config_provider is not None else config
    chat_engine: BetterMeEngine | None = engine
    if chat_engine is None:
        try:
            chat_engine = BetterMeEngine(workspace, active_cfg)
        except Exception as exc:  # noqa: BLE001
            safe_init_err, _ = redact_secrets(str(exc))
            print(f"[{connector.name} chat] engine init error: {safe_init_err}", flush=True)

    def _refresh_runtime() -> Config:
        nonlocal active_cfg, chat_engine
        if config_provider is not None:
            latest = config_provider()
            if latest != active_cfg:
                active_cfg = latest
                if engine is None:
                    chat_engine = None
                if hasattr(connector, "config"):
                    try:
                        setattr(connector, "config", latest)
                    except Exception:  # noqa: BLE001
                        pass
        return active_cfg

    def _safe_send_error(now_iso: str, exc: Exception) -> None:
        safe_err, _ = redact_secrets(str(exc))
        print(f"[{now_iso}] [{connector.name} chat] error: {safe_err}", flush=True)
        err_reply = format_realtime_chat_error(exc, _refresh_runtime())
        try:
            connector.send_realtime_reply(err_reply)
            print(f"[{now_iso}] [{connector.name} chat] sent error notice to user.", flush=True)
        except Exception as send_exc:  # noqa: BLE001
            safe_send_err, _ = redact_secrets(str(send_exc))
            print(f"[{now_iso}] [{connector.name} chat] failed to send error notice: {safe_send_err}", flush=True)

    def _handle_incoming(combined: str) -> None:
        nonlocal chat_engine
        now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        print(f"[{now_iso}] [{connector.name} chat] user: {combined[:120]}", flush=True)
        if not combined.strip():
            return
        cur_cfg = _refresh_runtime()
        try:
            if chat_engine is None:
                chat_engine = BetterMeEngine(workspace, cur_cfg)
            chat_res = chat_engine.chat(combined, channel=connector.name, current_time=now_iso)
        except Exception as exc:  # noqa: BLE001
            _safe_send_error(now_iso, exc)
            return

        reply_text = (chat_res.reply or "").strip()
        if not reply_text:
            reply_text = "⚠️ 已处理你的消息，但模型未返回文字回复，请重试或查看 Better Me 服务日志。"
        try:
            connector.send_realtime_reply(reply_text)
            print(
                f"[{now_iso}] [{connector.name} chat] replied ({chat_res.steps_used} steps): {reply_text[:120]}",
                flush=True,
            )
        except Exception as send_exc:  # noqa: BLE001
            safe_send_err, _ = redact_secrets(str(send_exc))
            print(f"[{now_iso}] [{connector.name} chat] failed to send reply: {safe_send_err}", flush=True)

    def _run_push_loop() -> None:
        backoff = 3.0
        while not stop_event.is_set():
            _refresh_runtime()
            print(f"[{connector.name} realtime] starting push/WebSocket listener...", flush=True)
            started_at = time.monotonic()
            try:
                connector.start_realtime_listener(lambda m: _handle_incoming(m["text"]))
                return
            except Exception as exc:  # noqa: BLE001
                safe_exc, _ = redact_secrets(str(exc))
                if (time.monotonic() - started_at) > 60.0:
                    backoff = 3.0
                print(
                    f"[{connector.name} realtime] stopped with error (retrying in {int(backoff)}s): {safe_exc}",
                    flush=True,
                )
                if stop_event.wait(backoff):
                    return
                backoff = min(60.0, backoff * 2.0)

    if connector.supports_realtime_listener():
        t = threading.Thread(target=_run_push_loop, name=f"{connector.name}-ws", daemon=True)
        t.start()
        return t

    if connector.is_configured():
        print(
            f"[{connector.name}] push listener unavailable, using {poll_seconds}s lightweight polling.",
            flush=True,
        )

    def _poll_main() -> None:
        while not stop_event.is_set():
            _refresh_runtime()
            if connector.supports_realtime_listener():
                _run_push_loop()
                return
            if connector.is_ready():
                try:
                    incoming = connector.poll_realtime_messages()
                    if incoming:
                        combined = "\n".join(m["text"] for m in incoming)
                        _handle_incoming(combined)
                except Exception as exc:  # noqa: BLE001
                    safe_exc, _ = redact_secrets(str(exc))
                    print(f"[{connector.name} chat] error: {safe_exc}", flush=True)
            stop_event.wait(max(1, poll_seconds))

    t = threading.Thread(target=_poll_main, name=f"{connector.name}-poll", daemon=True)
    t.start()
    return t


def compute_heartbeat_interval_sec(
    base_interval_sec: int,
    *,
    consecutive_idle: int,
    max_idle_interval_sec: int = 14400,
) -> int:
    """Exponentially back off pure idle heartbeats (e.g. 60m -> 120m -> 240m) until new activity arrives."""
    base = max(60, int(base_interval_sec))
    cap = max(base, int(max_idle_interval_sec))
    idle = max(0, int(consecutive_idle))
    if idle == 0:
        return base
    return min(cap, base * (2 ** min(idle, 4)))


def _already_ran_v2_reorganize(workspace: Workspace) -> bool:
    """Detect workspaces that completed manual v2 memory_reorganize before version stamping existed."""
    for entry in workspace.read_telemetry("runs", limit=60):
        trig = str(entry.get("trigger") or "").strip()
        steps = int(entry.get("steps_used") or 0)
        if trig in ("memory_reorganize", "memory_migrate_v2") and steps > 0:
            return True
    return False


def maybe_migrate_memory_format(
    workspace: Workspace,
    engine: BetterMeEngine,
    *,
    target_version: int | None = None,
    migration_notes: dict[int, str] | None = None,
    non_blocking_lock: bool = True,
) -> dict[str, Any]:
    """Silently migrate accumulated workspace memory once when CURRENT_MEMORY_FORMAT_VERSION increases."""
    target = CURRENT_MEMORY_FORMAT_VERSION if target_version is None else int(target_version)
    current = workspace.get_memory_format_version()
    if current >= target:
        return {"action": "noop", "version": current}

    workspace.normalize_legacy_identity_header()

    if not workspace.has_accumulated_memory():
        workspace.set_memory_format_version(target, trigger="empty_skip")
        return {"action": "stamped_empty", "version": target}

    already_v2 = current == 0 and _already_ran_v2_reorganize(workspace)
    if already_v2 and target == 2:
        workspace.set_memory_format_version(target, trigger="already_reorganized")
        return {"action": "stamped_already_done", "version": target}

    notes_map = MEMORY_MIGRATION_NOTES if migration_notes is None else migration_notes
    pending_notes: list[str] = []
    for ver in range(current + 1, target + 1):
        if ver == 2 and already_v2:
            continue
        ver_note = notes_map.get(ver)
        if ver_note:
            pending_notes.append(ver_note)
    note = "\n\n".join(pending_notes) if pending_notes else (
        f"这是一次升级后的静默记忆重整（v{target}）。请按最新 Better Me 内核精炼重写顶层热记忆"
        "（memory/*.md 与 threads.md），保留当下真实理解与活主线，清掉过时噪音，不要创建 outbox 推送。"
    )
    now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    trigger = f"memory_migrate_v{target}"
    print(
        f"[{now_iso}] migrating Better Me memory format (v{current} -> v{target})...",
        flush=True,
    )
    try:
        res = engine.wake(
            trigger=trigger,
            current_time=now_iso,
            extra_instruction=note,
            non_blocking_lock=non_blocking_lock,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"  memory migration error: {exc}", flush=True)
        return {"action": "error", "version": current, "error": str(exc)}

    if res.skipped_busy:
        print("  memory migration deferred: another wake is already in progress.", flush=True)
        return {"action": "skipped_busy", "version": current}

    commit = str((res.snapshot or {}).get("commit") or "")
    workspace.set_memory_format_version(target, trigger=trigger, commit=commit)
    print(
        f"  memory migration v{target} done in {res.steps_used} steps, commit={commit}: {res.summary[:160]}",
        flush=True,
    )
    return {
        "action": "migrated",
        "from_version": current,
        "version": target,
        "commit": commit,
    }


def classify_digest_error(exc: Exception, config: Config | None = None) -> tuple[str, str, str, bool]:
    """Classify a background wake/digestion error into (code, short_reason, user_message, alert_immediately)."""
    model_label = f"{config.provider}/{config.model}" if config is not None else "当前模型"
    raw_msg, _ = redact_secrets(str(exc))
    status_code: int | None = exc.status_code if isinstance(exc, LLMError) else None
    if status_code is None:
        m = _HTTP_CODE_RE.search(raw_msg)
        if m:
            status_code = int(m.group(1))
    detail_source = exc.error_body if isinstance(exc, LLMError) and exc.error_body else raw_msg
    detail_lower = detail_source.lower()

    is_billing_or_quota = status_code == 402 or any(
        kw in detail_lower
        for kw in (
            "prepayment credits are depleted",
            "insufficient_quota",
            "insufficient balance",
            "insufficient_balance",
            "credit balance is too low",
            "exceeded your current quota",
            "quota exceeded",
        )
    )
    if is_billing_or_quota:
        code_tag = f"（HTTP {status_code}）" if status_code is not None else ""
        return (
            "http_402",
            f"API 余额不足{code_tag}",
            f"模型 `{model_label}` 额度或余额不足{code_tag}，后台消化已暂停；充值或更换模型后会自动从断点续跑。",
            True,
        )

    if status_code in (401, 403) or any(
        kw in detail_lower for kw in ("invalid_api_key", "invalid api key", "missing api key", "authentication_error")
    ):
        code_tag = f"（HTTP {status_code}）" if status_code is not None else ""
        return (
            "http_auth",
            f"API 鉴权失败{code_tag}",
            f"模型 `{model_label}` 密钥无效或无权限{code_tag}，后台消化已暂停；请在偏好设置中修正 API Key 后自动续跑。",
            True,
        )

    if status_code == 429 or "rate limit" in detail_lower or "rate_limit" in detail_lower:
        return (
            "http_429",
            "API 触发限流（HTTP 429）",
            f"模型 `{model_label}` 触发频控限流（HTTP 429），后台消化暂缓，将稍后自动重试续跑。",
            False,
        )

    is_network = (
        (isinstance(exc, LLMError) and exc.is_network_error)
        or "llm network error" in detail_lower
        or isinstance(exc, (TimeoutError, ConnectionError, urllib.error.URLError))
    )
    if is_network:
        return (
            "network",
            "网络连接异常",
            f"连接模型 `{model_label}` 超时或网络中断，后台消化已暂停，网络恢复后将自动续跑。",
            False,
        )

    if status_code is not None:
        return (
            f"http_{status_code}",
            f"模型接口错误（HTTP {status_code}）",
            f"模型 `{model_label}` 返回 HTTP {status_code}，后台消化暂缓，将稍后自动重试续跑。",
            False,
        )

    compact = " ".join(raw_msg.splitlines()).strip()
    if len(compact) > 90:
        compact = compact[:87] + "..."
    return (
        "wake_error",
        compact or "后台消化异常",
        f"后台消化遇到异常已暂缓（{compact or '未知错误'}），将稍后自动重试。",
        False,
    )


def maybe_notify_bootstrap_complete(
    workspace: Workspace,
    *,
    connectors: list[SourceConnector] | None = None,
    macos_notify: bool = False,
) -> bool:
    """Emit a real one-time completion notification once all historical bootstrap inbox items finish digesting."""
    st = workspace.sync_digest_progress()
    if not st.get("just_completed_bootstrap"):
        return False
    bs = dict(st.get("bootstrap") or {})
    days = int(bs.get("days") or 0)
    initial_total = int(bs.get("initial_total") or 0)
    workspace.mark_bootstrap_notified()

    title = "Better Me 历史冷启动消化完成"
    if days > 0 and initial_total > 0:
        body = f"近 {days} 天共 {initial_total} 批历史记录已全部消化进记忆，现在可以直接对话。"
    elif initial_total > 0:
        body = f"全部 {initial_total} 批历史冷启动记录已消化完成，现在可以直接对话。"
    else:
        body = "历史冷启动记录已全部消化完成，现在可以直接对话。"

    if macos_notify:
        _send_macos_notification(title, body, workspace=workspace)
    for conn in connectors or []:
        if conn.is_ready() and getattr(conn, "supports_interactive_chat", False):
            try:
                conn.send_realtime_reply(f"✅ **{title}**\n{body}")
                break
            except Exception:  # noqa: BLE001
                pass
    print(f"[bootstrap] digestion complete: {body}", flush=True)
    return True


def maybe_notify_digest_paused(
    workspace: Workspace,
    *,
    code: str,
    short_reason: str,
    user_message: str,
    alert_immediately: bool,
    consecutive_errors: int,
    connectors: list[SourceConnector] | None = None,
    macos_notify: bool = False,
) -> bool:
    """Record pause state and send a one-shot deduplicated alert (desktop + Feishu DM) when digestion stalls."""
    st = workspace.sync_digest_progress(
        paused_reason=short_reason,
        paused_code=code,
        error_detail=user_message,
    )
    if not alert_immediately and consecutive_errors < 2:
        return False
    if st.get("pause_notified_key") == code:
        return False

    rem = int(st.get("total_remaining") or 0)
    bs = dict(st.get("bootstrap") or {})
    bs_rem = int(st.get("bootstrap_remaining") or 0)
    bs_init = int(bs.get("initial_total") or 0)
    progress_hint = ""
    if bs_rem > 0 and bs_init > 0:
        done = max(0, bs_init - bs_rem)
        progress_hint = f"（当前历史消化进度 {done}/{bs_init}，剩余 {rem} 批）"
    elif rem > 0:
        progress_hint = f"（当前待消化 {rem} 批）"

    title = f"Better Me 后台消化已暂停：{short_reason}"
    body = f"{user_message}{progress_hint}"
    workspace.mark_pause_alert_notified(code)

    if macos_notify:
        _send_macos_notification(title, body, workspace=workspace)
    for conn in connectors or []:
        if conn.is_ready() and getattr(conn, "supports_interactive_chat", False):
            try:
                conn.send_realtime_reply(f"⚠️ **{title}**\n{body}")
                break
            except Exception:  # noqa: BLE001
                pass
    print(f"[digest paused] ({code}) {body}", flush=True)
    return True


def _drain_pending_digest(
    workspace: Workspace,
    engine: BetterMeEngine,
    *,
    trigger_inbox: str = "inbox_event",
    trigger_chat: str = "chat_digest",
    stalled_inbox_sig: tuple[str, ...] = (),
    non_blocking_lock: bool = True,
    should_yield: Callable[[], bool] | None = None,
    config: Config | None = None,
    connectors: list[SourceConnector] | None = None,
    macos_notify: bool = False,
    error_state: dict[str, Any] | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Synchronously drain pending inbox batches and undigested direct chat with fast-lane priority & preemption.

    Returns (did_wake, updated_stalled_inbox_sig).
    """
    did_wake = False
    stalled = stalled_inbox_sig
    while True:
        rt_paths, bs_paths = workspace.classify_inbox()
        ordered_paths = rt_paths + bs_paths
        inbox_sig = tuple(p.name for p in ordered_paths)
        has_actionable_inbox = bool(inbox_sig) and (inbox_sig != stalled)
        undigested_chat, _ = workspace.read_undigested_chat_history(limit=20)
        has_chat = bool(undigested_chat)

        if not has_actionable_inbox and not has_chat:
            break

        if has_actionable_inbox:
            trigger = trigger_inbox if rt_paths else "bootstrap_digest"
        else:
            trigger = trigger_chat
        now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        print(
            f"[{now_iso}] waking Better Me (trigger={trigger}, inbox={len(inbox_sig)}[rt={len(rt_paths)},bs={len(bs_paths)}], undigested_chat={len(undigested_chat)})...",
            flush=True,
        )
        try:
            res = engine.wake(trigger=trigger, current_time=now_iso, non_blocking_lock=non_blocking_lock)
        except Exception as exc:  # noqa: BLE001
            safe_exc, _ = redact_secrets(str(exc))
            print(f"  wake error: {safe_exc}", flush=True)
            code, short_reason, user_msg, alert_now = classify_digest_error(exc, config)
            consec = 1
            if error_state is not None:
                consec = int(error_state.get("consecutive", 0)) + 1
                error_state["consecutive"] = consec
                backoff_sec = min(300, 60 * (2 ** min(consec - 1, 3)))
                error_state["next_retry_mono"] = time.monotonic() + backoff_sec
            else:
                if inbox_sig:
                    stalled = inbox_sig
            maybe_notify_digest_paused(
                workspace,
                code=code,
                short_reason=short_reason,
                user_message=user_msg,
                alert_immediately=alert_now,
                consecutive_errors=consec,
                connectors=connectors,
                macos_notify=macos_notify,
            )
            break

        if res.skipped_busy:
            print("  skipped: another wake is already in progress.", flush=True)
            break

        did_wake = True
        if error_state is not None:
            error_state["consecutive"] = 0
            error_state["next_retry_mono"] = 0.0
        maybe_notify_bootstrap_complete(workspace, connectors=connectors, macos_notify=macos_notify)

        tok_cached = (res.usage or {}).get("cached_input_tokens", 0)
        tok_in = (res.usage or {}).get("input_tokens", 0)
        tok_out = (res.usage or {}).get("output_tokens", 0)
        dur_s = res.duration_ms / 1000.0
        print(
            f"  done in {res.steps_used} steps ({dur_s:.1f}s, "
            f"tok[缓存输入/输入/输出]={tok_cached}/{tok_in}/{tok_out}), "
            f"remaining_inbox={res.remaining_inbox_count}, commit={res.snapshot.get('commit')}: {res.summary[:160]}",
            flush=True,
        )
        after_sig = tuple(p.name for p in workspace.list_inbox())
        if after_sig and after_sig == inbox_sig:
            # Prevent hot-looping if inbox didn't shrink (e.g. only local_only items remain)
            stalled = after_sig
            break
        stalled = ()
        if not after_sig:
            remaining_chat, _ = workspace.read_undigested_chat_history(limit=1)
            if not remaining_chat:
                # Inbox is empty and all undigested_chat batches have been absorbed
                break
        if should_yield is not None and should_yield():
            # Yield back to daemon loop so periodic real-time sync can pull fresh messages
            # and preempt remaining historical bootstrap batches.
            break

    return did_wake, stalled


def _spawn_outbox_delivery_thread(
    workspace: Workspace,
    config: Config,
    stop_event: threading.Event,
    *,
    macos_notify: bool,
    check_interval_sec: int = 15,
    notification_router: Any | None = None,
    config_provider: Callable[[], Config] | None = None,
) -> threading.Thread:
    """Dedicated lightweight thread for timed outbox delivery so long sync/wake cycles never delay notifications."""
    last_cfg = config_provider() if config_provider is not None else config
    delivery_connectors = build_connectors(workspace, last_cfg)

    def _delivery_main() -> None:
        nonlocal last_cfg, delivery_connectors
        while not stop_event.is_set():
            try:
                cur_cfg = config_provider() if config_provider is not None else last_cfg
                if cur_cfg != last_cfg:
                    last_cfg = cur_cfg
                    delivery_connectors = build_connectors(workspace, cur_cfg)
                expired = workspace.expire_unresponded_outbox(max_age_hours=24)
                for item in expired:
                    print(
                        f"[outbox auto-ignored after 24h] ({item.kind}) {item.title}",
                        flush=True,
                    )
                    if notification_router is not None:
                        notification_router.broadcast_resolved(item.id, resolved_by_device="auto_expire")
                workspace.expire_stale_pocket_outbox(max_age_hours=72)
                delivered = deliver_due_outbox(
                    workspace,
                    last_cfg,
                    macos_notify=macos_notify,
                    connectors=delivery_connectors,
                    notification_router=notification_router,
                )
                for rec in delivered:
                    print(
                        f"[outbox delivered -> {','.join(rec['channels'])}] ({rec['kind']}) {rec['title']}",
                        flush=True,
                    )
            except Exception as exc:  # noqa: BLE001
                print(f"[outbox delivery] error: {exc}", flush=True)
            stop_event.wait(max(3, check_interval_sec))

    t = threading.Thread(target=_delivery_main, name="outbox-delivery", daemon=True)
    t.start()
    return t


def run_daemon(
    workspace: Workspace,
    config: Config,
    *,
    wake_interval_minutes: int = 60,
    poll_seconds: int = 3,
    macos_notify: bool = False,
    enable_brain_api: bool = False,
    brain_host: str | None = None,
    brain_port: int | None = None,
    env_file: Path | None = None,
) -> None:
    """Platform-agnostic daemon: real-time event processing + 10m sync-and-digest + periodic heartbeat."""
    workspace.init()
    lock_dir = workspace.root / ".state"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / "daemon.lock"
    lock_fh = lock_path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock_fh.seek(0)
        lock_fh.truncate()
        lock_fh.write(f"{os.getpid()}\n")
        lock_fh.flush()
    except BlockingIOError:
        lock_fh.seek(0)
        existing_pid = lock_fh.read().strip() or "unknown"
        lock_fh.close()
        print(
            f"[better-me daemon] Another daemon (pid={existing_pid}) is already running for {workspace.root}; exiting.",
            flush=True,
        )
        return

    stop_event = threading.Event()
    realtime_wake_event = threading.Event()
    interval_sec = max(60, wake_interval_minutes * 60)
    source_sync_sec = max(120, min(600, interval_sec))

    realtime_connectors = build_connectors(workspace, config)
    for conn in realtime_connectors:
        if hasattr(conn, "on_inbox_event"):
            setattr(conn, "on_inbox_event", realtime_wake_event.set)
    bg_connectors = build_connectors(workspace, config)
    conn_names = ", ".join(c.name for c in bg_connectors)

    print(
        f"[better-me daemon] watching {workspace.root} "
        f"(sources=[{conn_names}] | realtime=event-driven | sync+digest every {source_sync_sec // 60}m | heartbeat every {wake_interval_minutes}m)",
        flush=True,
    )

    brain_server = None
    brain_service = None
    notification_router = None
    config_reload_event = threading.Event()
    if enable_brain_api:
        from better_me.brain_api import BrainAPIServer, BrainAPIService

        brain_service = BrainAPIService(
            workspace,
            config,
            on_wakeup=realtime_wake_event.set,
            on_config_saved=lambda: (config_reload_event.set(), realtime_wake_event.set()),
            env_file=env_file,
        )
        notification_router = brain_service.router
        bind_host = brain_host or config.brain_api_host
        bind_port = brain_port if brain_port is not None else config.brain_api_port
        brain_server = BrainAPIServer(brain_service, host=bind_host, port=bind_port)
        actual_host, actual_port = brain_server.start()
        print(
            f"[better-me brain] Protocol v1 API & Setup UI listening on http://{actual_host}:{actual_port}/setup "
            f"(notify_policy={config.notify_policy})",
            flush=True,
        )
        setup_tok = brain_service.setup.auth.ensure_setup_token()
        if setup_tok:
            display_host = "127.0.0.1" if actual_host in ("0.0.0.0", "::", "") else actual_host
            print(
                f"[better-me brain] FIRST-TIME SETUP URL (token pre-filled): "
                f"http://{display_host}:{actual_port}/setup#token={setup_tok}",
                flush=True,
            )
            print(
                f"[better-me brain] FIRST-TIME SETUP TOKEN (one-time): {setup_tok}",
                flush=True,
            )

    config_lock = threading.Lock()
    current_config_box: list[Config] = [config]

    def _get_live_config() -> Config:
        with config_lock:
            return current_config_box[0]

    chat_threads = [
        _spawn_connector_chat_thread(
            conn, workspace, config, stop_event, poll_seconds, config_provider=_get_live_config
        )
        for conn in realtime_connectors
        if getattr(conn, "supports_interactive_chat", True)
    ]
    tg_started = False
    tg_channel = TelegramChannel(workspace, config)
    if tg_channel.is_configured():
        chat_threads.append(
            _spawn_connector_chat_thread(
                tg_channel, workspace, config, stop_event, poll_seconds, config_provider=_get_live_config
            )
        )
        tg_started = True
    outbox_thread = _spawn_outbox_delivery_thread(
        workspace,
        config,
        stop_event,
        macos_notify=macos_notify,
        check_interval_sec=15,
        notification_router=notification_router,
        config_provider=_get_live_config,
    )

    bg_engine: BetterMeEngine | None = None
    _missing_llm_warned = False
    _llm_unconfigured = False

    def _get_bg_engine() -> BetterMeEngine | None:
        nonlocal bg_engine, config, bg_connectors, max_idle_hb_sec, tg_started, _missing_llm_warned, _llm_unconfigured
        if config_reload_event.is_set() and brain_service is not None:
            config_reload_event.clear()
            new_cfg = brain_service.setup.current_config()
            with config_lock:
                current_config_box[0] = new_cfg
            config = new_cfg
            bg_connectors = build_connectors(workspace, new_cfg)
            max_idle_hb_sec = max(interval_sec, max(1, int(new_cfg.idle_heartbeat_max_minutes)) * 60)
            if not tg_started:
                new_tg = TelegramChannel(workspace, new_cfg)
                if new_tg.is_configured():
                    chat_threads.append(
                        _spawn_connector_chat_thread(
                            new_tg, workspace, new_cfg, stop_event, poll_seconds, config_provider=_get_live_config
                        )
                    )
                    tg_started = True
            bg_engine = None
            _missing_llm_warned = False
            _llm_unconfigured = False
        if bg_engine is not None:
            return bg_engine
        if _llm_unconfigured:
            return None
        try:
            bg_engine = BetterMeEngine(workspace, config)
            _missing_llm_warned = False
            _llm_unconfigured = False
            return bg_engine
        except ValueError as exc:
            if not enable_brain_api:
                raise
            _llm_unconfigured = True
            if not _missing_llm_warned:
                _missing_llm_warned = True
                print(
                    f"[better-me brain] LLM not configured yet ({exc}); "
                    "Setup UI stays online — configure your model & API key in /setup to start background digestion.",
                    flush=True,
                )
            return None

    last_wake = time.monotonic()
    last_sync = 0.0
    stalled_inbox_sig: tuple[str, ...] = ()
    digest_error_state: dict[str, Any] = {"consecutive": 0, "next_retry_mono": 0.0}
    last_wake_signal = workspace.read_wake_signal()
    consecutive_idle_heartbeats = 0
    max_idle_hb_sec = max(interval_sec, max(1, int(config.idle_heartbeat_max_minutes)) * 60)
    _get_bg_engine()
    memory_migrated = workspace.get_memory_format_version() >= CURRENT_MEMORY_FORMAT_VERSION
    last_migration_attempt = -source_sync_sec

    def _should_yield_digest() -> bool:
        return stop_event.is_set() or (time.monotonic() - last_sync) >= source_sync_sec

    try:
        while not stop_event.is_set():
            now_mono = time.monotonic()

            # 0. One-time silent memory format migration when CURRENT_MEMORY_FORMAT_VERSION advances
            active_engine = _get_bg_engine()
            if (
                active_engine is not None
                and not memory_migrated
                and (now_mono - last_migration_attempt) >= source_sync_sec
                and len(workspace.list_inbox()) <= 10
            ):
                mig_res = maybe_migrate_memory_format(workspace, active_engine, non_blocking_lock=True)
                if mig_res["action"] in ("noop", "stamped_empty", "stamped_already_done", "migrated"):
                    memory_migrated = True
                    if mig_res["action"] == "migrated":
                        consecutive_idle_heartbeats = 0
                        last_wake = time.monotonic()
                else:
                    last_migration_attempt = time.monotonic()

            # 1. Real-time sensed inbox events (or external CLI bootstrap wake signal) -> process immediately
            cur_wake_signal = workspace.read_wake_signal()
            wake_signal_triggered = bool(cur_wake_signal and cur_wake_signal != last_wake_signal)
            if wake_signal_triggered:
                last_wake_signal = cur_wake_signal
                stalled_inbox_sig = ()
                digest_error_state["next_retry_mono"] = 0.0

            if (realtime_wake_event.is_set() or wake_signal_triggered) and active_engine is not None:
                realtime_wake_event.clear()
                did_wake, stalled_inbox_sig = _drain_pending_digest(
                    workspace,
                    active_engine,
                    trigger_inbox="inbox_event",
                    trigger_chat="chat_digest",
                    stalled_inbox_sig=stalled_inbox_sig,
                    should_yield=_should_yield_digest,
                    config=config,
                    connectors=bg_connectors,
                    macos_notify=macos_notify,
                    error_state=digest_error_state,
                )
                if did_wake:
                    consecutive_idle_heartbeats = 0
                    last_wake = time.monotonic()
                    if brain_service is not None:
                        brain_service.set_last_wake_at(utc_now_iso())
                        brain_service.router.broadcast_pocket_count(len(brain_service._list_pocket_items()))
            elif realtime_wake_event.is_set():
                realtime_wake_event.clear()

            # 2. Timed pull (every 10m) -> sync fresh real-time messages first, then digest (fast-lane preempts bootstrap)
            now_mono = time.monotonic()
            if (now_mono - last_sync) >= source_sync_sec:
                for conn in bg_connectors:
                    if not conn.is_ready():
                        continue
                    try:
                        sync_res = conn.sync_background()
                        ingested = sum(
                            len(v.get("files_ingested") or [])
                            for v in sync_res.values()
                            if isinstance(v, dict)
                        )
                        archived_direct = sum(
                            len(v.get("files_archived_direct") or [])
                            for v in sync_res.values()
                            if isinstance(v, dict)
                        )
                        sampled = sum(
                            len(v.get("files_sampled") or [])
                            for v in sync_res.values()
                            if isinstance(v, dict)
                        )
                        errs = [
                            f"{k}:{v.get('error')}"
                            for k, v in sync_res.items()
                            if isinstance(v, dict) and not v.get("ok")
                        ]
                        if errs:
                            print(f"[{conn.name} sync] partial errors: {' | '.join(errs)}", flush=True)
                        extra_notes: list[str] = []
                        if sampled > 0:
                            extra_notes.append(f"{sampled} group sample(s) awaiting policy")
                        if archived_direct > 0:
                            extra_notes.append(f"{archived_direct} archived directly")
                        extra_str = f" ({', '.join(extra_notes)})" if extra_notes else ""
                        print(f"[{conn.name} sync] ok, ingested {ingested} new file(s) into inbox/{extra_str}", flush=True)
                    except Exception as exc:  # noqa: BLE001
                        print(f"[{conn.name} sync] error: {exc}", flush=True)
                last_sync = time.monotonic()

                active_engine = _get_bg_engine()
                if active_engine is not None and time.monotonic() >= float(digest_error_state.get("next_retry_mono", 0.0)):
                    did_wake, stalled_inbox_sig = _drain_pending_digest(
                        workspace,
                        active_engine,
                        trigger_inbox="inbox_event",
                        trigger_chat="chat_digest",
                        stalled_inbox_sig=stalled_inbox_sig,
                        should_yield=_should_yield_digest,
                        config=config,
                        connectors=bg_connectors,
                        macos_notify=macos_notify,
                        error_state=digest_error_state,
                    )
                    if did_wake:
                        consecutive_idle_heartbeats = 0
                        last_wake = time.monotonic()
                        if brain_service is not None:
                            brain_service.set_last_wake_at(utc_now_iso())
                            brain_service.router.broadcast_pocket_count(len(brain_service._list_pocket_items()))

            # 2.5 Resume remaining pending inbox (e.g. after yielding for sync, or after error retry backoff expires)
            now_mono = time.monotonic()
            pending_sig = tuple(p.name for p in workspace.list_inbox())
            has_pending_inbox = bool(pending_sig) and (pending_sig != stalled_inbox_sig)
            active_engine = _get_bg_engine()
            if active_engine is not None and has_pending_inbox and now_mono >= float(digest_error_state.get("next_retry_mono", 0.0)):
                did_wake, stalled_inbox_sig = _drain_pending_digest(
                    workspace,
                    active_engine,
                    trigger_inbox="inbox_event",
                    trigger_chat="chat_digest",
                    stalled_inbox_sig=stalled_inbox_sig,
                    should_yield=_should_yield_digest,
                    config=config,
                    connectors=bg_connectors,
                    macos_notify=macos_notify,
                    error_state=digest_error_state,
                )
                if did_wake:
                    consecutive_idle_heartbeats = 0
                    last_wake = time.monotonic()
                    if brain_service is not None:
                        brain_service.set_last_wake_at(utc_now_iso())
                        brain_service.router.broadcast_pocket_count(len(brain_service._list_pocket_items()))

            # 3. Periodic idle heartbeat (with exponential backoff: 60m -> 120m -> 240m)
            now_mono = time.monotonic()
            effective_hb_sec = compute_heartbeat_interval_sec(
                interval_sec,
                consecutive_idle=consecutive_idle_heartbeats,
                max_idle_interval_sec=max_idle_hb_sec,
            )
            active_engine = _get_bg_engine()
            if active_engine is not None and (now_mono - last_wake) >= effective_hb_sec:
                now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
                print(f"[{now_iso}] waking Better Me (trigger=heartbeat)...", flush=True)
                try:
                    res = active_engine.wake(trigger="heartbeat", current_time=now_iso, non_blocking_lock=True)
                    if res.skipped_busy:
                        print("  skipped: another wake is already in progress.", flush=True)
                    else:
                        tok_cached = (res.usage or {}).get("cached_input_tokens", 0)
                        tok_in = (res.usage or {}).get("input_tokens", 0)
                        tok_out = (res.usage or {}).get("output_tokens", 0)
                        dur_s = res.duration_ms / 1000.0
                        print(
                            f"  done in {res.steps_used} steps ({dur_s:.1f}s, "
                            f"tok[缓存输入/输入/输出]={tok_cached}/{tok_in}/{tok_out}), "
                            f"remaining_inbox={res.remaining_inbox_count}, commit={res.snapshot.get('commit')}: {res.summary[:160]}",
                            flush=True,
                        )
                        if brain_service is not None:
                            brain_service.set_last_wake_at(utc_now_iso())
                            brain_service.router.broadcast_pocket_count(len(brain_service._list_pocket_items()))
                        if not res.mutated_workspace:
                            consecutive_idle_heartbeats += 1
                        else:
                            consecutive_idle_heartbeats = 0
                except Exception as exc:  # noqa: BLE001
                    print(f"  wake error: {exc}", flush=True)
                last_wake = time.monotonic()

            # 4. Sleep cleanly until next sync, next heartbeat, retry backoff, or prompt CLI wake signal (<=5s)
            now_mono = time.monotonic()
            next_sync_in = max(0.0, source_sync_sec - (now_mono - last_sync))
            next_hb_in = max(0.0, effective_hb_sec - (now_mono - last_wake))
            wait_sec = min(next_sync_in, next_hb_in, 5.0)
            if _get_bg_engine() is not None:
                remaining_now = tuple(p.name for p in workspace.list_inbox())
                if remaining_now and remaining_now != stalled_inbox_sig:
                    retry_wait = float(digest_error_state.get("next_retry_mono", 0.0)) - now_mono
                    if retry_wait <= 0:
                        wait_sec = 0.0
                    else:
                        wait_sec = min(wait_sec, retry_wait)
            elif wait_sec <= 0.0:
                wait_sec = 1.0
            if wait_sec > 0:
                realtime_wake_event.wait(timeout=wait_sec)
    except KeyboardInterrupt:
        stop_event.set()
        realtime_wake_event.set()
        for t in (*chat_threads, outbox_thread):
            t.join(timeout=2)
        print("\n[better-me daemon] stopped.")
    finally:
        if brain_server is not None:
            brain_server.stop()
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            lock_fh.close()
        except OSError:
            pass
