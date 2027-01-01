"""Optional zero-dependency external push & interactive app channels (Telegram Bot, Bark, ntfy).

Default Brain delivery goes to official Better Me Edge apps; these channels are strictly optional
plugins for users who also want out-of-band mobile notifications or prefer chatting in Telegram.
"""

from __future__ import annotations

import http.client
import json
from pathlib import Path
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from better_me.config import Config
from better_me.guard import PermissionDeniedError
from better_me.ingest import record_user_feedback
from better_me.workspace import OutboxItem, Workspace, atomic_write_text


HttpPoster = Callable[[str, dict[str, Any] | bytes, dict[str, str], float], tuple[int, str]]


def _default_http_post(
    url: str,
    body: dict[str, Any] | bytes,
    headers: dict[str, str],
    timeout: float = 15.0,
) -> tuple[int, str]:
    hdrs = dict(headers)
    if isinstance(body, dict):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
    else:
        data = body
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        return 0, str(exc)


class TelegramChannel:
    """Pure-outbound Telegram Bot API channel (long-polling DM chat + outbox push with inline buttons).

    Single-tenant strict guard: ONLY accepts messages/callbacks from the configured owner `chat_id`.
    """

    name: str = "telegram"
    supports_interactive_chat: bool = True

    def __init__(
        self,
        workspace: Workspace,
        config: Config,
        *,
        http_post: HttpPoster | None = None,
    ) -> None:
        self.workspace = workspace
        self.config = config
        self._post: HttpPoster = http_post or _default_http_post

    @property
    def _bot_token(self) -> str:
        return (self.config.telegram_bot_token or "").strip()

    @property
    def _owner_chat_id(self) -> str:
        return str(self.config.telegram_chat_id or "").strip()

    @property
    def _api_base(self) -> str:
        base = (self.config.telegram_api_base or "https://api.telegram.org").strip().rstrip("/")
        return f"{base}/bot{self._bot_token}"

    @property
    def _offset_path(self) -> Path:
        return self.workspace.root / ".state" / "telegram_offset.json"

    def is_configured(self) -> bool:
        return bool(self._bot_token and self._owner_chat_id)

    def is_ready(self) -> bool:
        return self.is_configured()

    def self_identity_fact(self) -> str:
        return ""

    def sync_background(self) -> dict[str, Any]:
        return {}

    def supports_realtime_listener(self) -> bool:
        return False

    def start_realtime_listener(self, on_message: Callable[[dict[str, Any]], None]) -> None:
        return None

    def _load_offset(self) -> int:
        if not self._offset_path.is_file():
            return 0
        try:
            data = json.loads(self._offset_path.read_text(encoding="utf-8"))
            return int(data.get("offset") or 0)
        except (OSError, json.JSONDecodeError, ValueError):
            return 0

    def _save_offset(self, offset: int) -> None:
        self._offset_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self._offset_path, json.dumps({"offset": int(offset)}))

    def deliver_outbox_item(self, item: OutboxItem) -> bool:
        if not self.is_ready():
            return False
        text = f"[Better Me · {item.kind}] {item.title}\n\n{item.body}"[:3900]
        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": "✅ 收到/批准", "callback_data": f"bmfb:accept:{item.id}"},
                    {"text": "⏰ 稍后提醒", "callback_data": f"bmfb:defer:{item.id}"},
                    {"text": "✖️ 忽略", "callback_data": f"bmfb:dismiss:{item.id}"},
                ]
            ]
        }
        status, raw = self._post(
            f"{self._api_base}/sendMessage",
            {
                "chat_id": self._owner_chat_id,
                "text": text,
                "reply_markup": reply_markup,
                "disable_web_page_preview": True,
            },
            {},
            15.0,
        )
        if status != 200:
            return False
        try:
            return bool(json.loads(raw).get("ok"))
        except json.JSONDecodeError:
            return False

    def send_realtime_reply(self, text: str) -> dict[str, Any]:
        if not self.is_ready():
            return {"ok": False, "error": "Telegram channel not configured"}
        clean = (text or "").strip()
        if not clean:
            return {"ok": False, "error": "Empty text"}
        # Split messages exceeding Telegram's 4096-char limit cleanly
        chunks = [clean[i : i + 3900] for i in range(0, len(clean), 3900)]
        last_ok = True
        for chunk in chunks:
            status, raw = self._post(
                f"{self._api_base}/sendMessage",
                {
                    "chat_id": self._owner_chat_id,
                    "text": chunk,
                    "disable_web_page_preview": True,
                },
                {},
                15.0,
            )
            if status != 200:
                last_ok = False
                break
            try:
                if not json.loads(raw).get("ok"):
                    last_ok = False
                    break
            except json.JSONDecodeError:
                last_ok = False
                break
        return {"ok": last_ok}

    def poll_realtime_messages(self) -> list[dict[str, Any]]:
        if not self.is_ready():
            return []
        offset = self._load_offset()
        status, raw = self._post(
            f"{self._api_base}/getUpdates",
            {
                "offset": offset,
                "timeout": 1,
                "allowed_updates": ["message", "callback_query"],
            },
            {},
            10.0,
        )
        if status != 200:
            return []
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not body.get("ok") or not isinstance(body.get("result"), list):
            return []

        incoming: list[dict[str, Any]] = []
        max_uid = offset - 1
        for upd in body["result"]:
            if not isinstance(upd, dict):
                continue
            uid = int(upd.get("update_id") or 0)
            if uid > max_uid:
                max_uid = uid

            # 1. Handle inline keyboard feedback callback
            cb = upd.get("callback_query")
            if isinstance(cb, dict):
                cb_msg = cb.get("message") if isinstance(cb.get("message"), dict) else {}
                cb_chat = cb_msg.get("chat") if isinstance(cb_msg.get("chat"), dict) else {}
                if str(cb_chat.get("id") or "") == self._owner_chat_id:
                    data = str(cb.get("data") or "")
                    if data.startswith("bmfb:"):
                        parts = data.split(":", 2)
                        if len(parts) == 3 and parts[1] in ("accept", "defer", "dismiss"):
                            action, item_id = parts[1], parts[2]
                            ack_text = "已记录反馈"
                            try:
                                fb_res = record_user_feedback(
                                    self.workspace,
                                    item_id,
                                    action=action,
                                    note=f"via Telegram button ({action})",
                                )
                                ack_text = {"accept": "已确认", "defer": "已暂缓", "dismiss": "已忽略"}.get(action, "已记录")
                                if fb_res.get("inbox_path"):
                                    self.workspace.touch_wake_signal()
                            except FileNotFoundError:
                                ack_text = "该事项已处理或不存在"
                            except (PermissionDeniedError, ValueError, json.JSONDecodeError, TypeError):
                                ack_text = "该事项格式无效或已失效"
                            cb_id = str(cb.get("id") or "")
                            if cb_id:
                                self._post(
                                    f"{self._api_base}/answerCallbackQuery",
                                    {"callback_query_id": cb_id, "text": ack_text},
                                    {},
                                    10.0,
                                )
                continue

            # 2. Handle direct text messages strictly from owner chat_id
            msg = upd.get("message")
            if not isinstance(msg, dict):
                continue
            chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
            if str(chat.get("id") or "") != self._owner_chat_id:
                continue
            txt = str(msg.get("text") or "").strip()
            if txt:
                incoming.append({"text": txt, "update_id": uid})

        if max_uid >= offset:
            self._save_offset(max_uid + 1)
        return incoming


def send_bark_notification(
    bark_url: str,
    item: OutboxItem,
    *,
    http_post: HttpPoster | None = None,
) -> bool:
    """Send a push notification via iOS Bark (e.g. https://api.day.app/<device_key>)."""
    base = (bark_url or "").strip().rstrip("/")
    if not base:
        return False
    poster = http_post or _default_http_post
    payload = {
        "title": f"Better Me · {item.title}"[:120],
        "body": (item.body or "")[:1000],
        "group": "BetterMe",
        "level": "timeSensitive" if item.urgency == "high" else "active",
    }
    status, _ = poster(base, payload, {}, 12.0)
    return 200 <= status < 300


def _truncate_utf8(text: str, max_bytes: int) -> bytes:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return encoded
    return encoded[:max_bytes].decode("utf-8", errors="ignore").encode("utf-8")


def send_ntfy_notification(
    ntfy_url: str,
    item: OutboxItem,
    *,
    token: str = "",
    http_post: HttpPoster | None = None,
) -> bool:
    """Send a push notification via ntfy (self-hosted or ntfy.sh topic URL)."""
    target = (ntfy_url or "").strip()
    if not target:
        return False
    poster = http_post or _default_http_post
    priority = "4" if item.urgency == "high" else ("3" if item.urgency == "normal" else "2")
    clean_title = " ".join(str(item.title or "").replace("\r", " ").replace("\n", " ").split())
    ascii_title = clean_title.encode("ascii", errors="ignore").decode("ascii").strip()
    header_title = f"Better Me: {ascii_title}"[:120] if ascii_title else "Better Me"
    headers = {
        "Title": header_title,
        "Priority": priority,
        "Tags": "brain",
        "Content-Type": "text/plain; charset=utf-8",
    }
    if token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"
    body_bytes = _truncate_utf8(f"{item.title}\n\n{item.body}", 4000)
    status, _ = poster(target, body_bytes, headers, 12.0)
    return 200 <= status < 300
