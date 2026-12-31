"""macOS WeChat 4.x read-only Edge collector backed by `chatvault-mcp` CLI.

Zero Brain/Workspace dependency: extracts structured messages & contacts from local WeChat DB,
redacts secrets off-device, and pushes standard Protocol v1 payloads into the Edge SQLite queue.
All chat-policy routing & PeopleGraph merging happen strictly on the Brain side.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import platform
import re
import shutil
import subprocess
from typing import Any, Callable

from better_me_edge.config import EdgeConfig
from better_me_edge.queue import EdgeStore
from better_me_protocol.redact import redact_secrets


CmdRunner = Callable[[list[str], int], tuple[int, str, str]]

_WECHAT_DIR_SUFFIX_RE = re.compile(r"^(.+)_[0-9a-fA-F]{4}$")
_INFO_ACTIVE_WXID_RE = re.compile(r"^Active WXID:\s*(.+)$", re.M)
_INFO_KEYS_EXISTS_RE = re.compile(r"^Keys File:\s*(.+?)\s*\(exists:\s*(True|False)\)\s*$", re.M)
_SELF_LABELS = {"我", "me", "self", "owner"}


def _default_cmd_runner(args: list[str], timeout: int = 90) -> tuple[int, str, str]:
    proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _strip_wechat_dir_suffix(wxid: str) -> str:
    s = (wxid or "").strip()
    m = _WECHAT_DIR_SUFFIX_RE.match(s)
    if not m:
        return s
    base = m.group(1).strip()
    if not base or base.casefold() == "wxid":
        return s
    return base


def _same_wechat_id(candidate: str, self_wxid: str, *, raw_self_wxid: str = "") -> bool:
    sa = (candidate or "").strip()
    sb = (self_wxid or "").strip()
    if not sa or not sb:
        return False
    if sa == sb or (raw_self_wxid and sa == raw_self_wxid):
        return True
    return sa == _strip_wechat_dir_suffix(sb) or _strip_wechat_dir_suffix(sa) == sb


def _parse_json_stdout(stdout: str) -> Any:
    text = (stdout or "").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        for idx, ch in enumerate(text):
            if ch not in ("{", "["):
                continue
            try:
                obj, end = decoder.raw_decode(text, idx)
                if not text[end:].strip():
                    return obj
            except json.JSONDecodeError:
                continue
        raise


def _extract_ts(msg: dict[str, Any]) -> int:
    for key in ("create_time", "ts", "timestamp"):
        val = msg.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
        if isinstance(val, str) and val.strip().isdigit():
            return int(val.strip())
    return 0


def _ts_to_iso(epoch: int) -> str:
    if epoch <= 0:
        return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    return datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


class WeChatMacOSEdgeCollector:
    """Strictly read-only macOS WeChat 4.x collector pushing Protocol v1 batches into EdgeStore."""

    def __init__(
        self,
        config: EdgeConfig,
        store: EdgeStore,
        *,
        cmd_runner: CmdRunner | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self._custom_runner = cmd_runner is not None
        self._run: CmdRunner = cmd_runner or _default_cmd_runner

    def is_supported_platform(self) -> bool:
        return self._custom_runner or platform.system() == "Darwin"

    def resolve_binary(self) -> str:
        configured = (self.config.wechat_chatvault_bin or "").strip()
        if configured:
            p = Path(configured).expanduser()
            return str(p) if p.is_file() else (shutil.which(configured) or "")
        found = shutil.which("chatvault-mcp")
        if found:
            return found
        for cand in (
            Path.home() / ".local" / "bin" / "chatvault-mcp",
            Path("/opt/homebrew/bin/chatvault-mcp"),
            Path("/usr/local/bin/chatvault-mcp"),
        ):
            if cand.is_file():
                return str(cand)
        return ""

    def _base_cmd(self) -> list[str]:
        bin_path = self.resolve_binary()
        if not bin_path and self._custom_runner:
            bin_path = "chatvault-mcp"
        if not bin_path:
            raise RuntimeError("chatvault-mcp binary not found")
        cmd = [bin_path]
        if self.config.wechat_chatvault_config:
            cmd.extend(["--config", str(Path(self.config.wechat_chatvault_config).expanduser())])
        return cmd

    def detect_self_identity(self) -> dict[str, str] | None:
        if not self.is_supported_platform():
            return None
        try:
            rc, out, _ = self._run([*self._base_cmd(), "info"], 20)
        except Exception:  # noqa: BLE001
            return None
        if rc != 0:
            return None
        m = _INFO_ACTIVE_WXID_RE.search(out or "")
        if not m:
            return None
        raw_wxid = m.group(1).strip()
        clean_wxid = _strip_wechat_dir_suffix(raw_wxid)
        if not clean_wxid:
            return None
        return {
            "channel": "wechat",
            "external_id": clean_wxid,
            "raw_external_id": raw_wxid,
            "display_name": "",
            "verified_by": "chatvault_active_wxid",
        }

    def status(self) -> dict[str, Any]:
        if not self.is_supported_platform():
            return {"enabled": False, "supported": False, "ready": False, "reason": "macOS only"}
        bin_path = self.resolve_binary() or ("chatvault-mcp" if self._custom_runner else "")
        if not bin_path:
            return {"enabled": self.config.enable_wechat, "supported": True, "ready": False, "reason": "chatvault-mcp not installed"}
        rc, out, err = self._run([*self._base_cmd(), "info"], 20)
        if rc != 0:
            return {"enabled": self.config.enable_wechat, "supported": True, "ready": False, "reason": (err or out)[:160]}
        keys_m = _INFO_KEYS_EXISTS_RE.search(out or "")
        keys_ok = bool(keys_m and keys_m.group(2) == "True")
        wxid_m = _INFO_ACTIVE_WXID_RE.search(out or "")
        wxid = _strip_wechat_dir_suffix(wxid_m.group(1).strip()) if wxid_m else ""
        return {
            "enabled": self.config.enable_wechat,
            "supported": True,
            "ready": bool(keys_ok and wxid),
            "active_wxid": wxid,
            "keys_exist": keys_ok,
        }

    def collect(
        self,
        *,
        lookback_hours: int = 24,
        is_bootstrap: bool = False,
        sync_db: bool = True,
        max_sessions: int = 80,
    ) -> dict[str, Any]:
        if not self.config.enable_wechat or not self.is_supported_platform():
            return {"ok": True, "skipped": True, "batches_enqueued": 0, "messages_enqueued": 0}

        try:
            base = self._base_cmd()
        except RuntimeError as exc:
            return {"ok": False, "error": str(exc), "batches_enqueued": 0, "messages_enqueued": 0}

        if sync_db:
            self._run([*base, "sync", "--core-only"], 90)

        ident = self.detect_self_identity() or {}
        self_wxid = ident.get("external_id", "")
        raw_self_wxid = ident.get("raw_external_id", "")

        rc_s, out_s, err_s = self._run([*base, "sessions", "--json", "--limit", str(max_sessions)], 45)
        if rc_s != 0:
            return {"ok": False, "error": (err_s or out_s)[:200], "batches_enqueued": 0, "messages_enqueued": 0}
        try:
            parsed_sessions = _parse_json_stdout(out_s)
        except json.JSONDecodeError as exc:
            return {"ok": False, "error": f"Invalid sessions JSON: {exc}", "batches_enqueued": 0, "messages_enqueued": 0}

        sessions_list = parsed_sessions if isinstance(parsed_sessions, list) else (parsed_sessions.get("sessions") or [])
        now_dt = datetime.now(timezone.utc)
        cutoff_epoch = int((now_dt - timedelta(hours=max(1, lookback_hours))).timestamp())

        batches_enqueued = 0
        messages_enqueued = 0
        contacts_seen: dict[str, dict[str, Any]] = {}

        for sess in sessions_list:
            if not isinstance(sess, dict):
                continue
            chat_id = str(sess.get("username") or sess.get("session") or sess.get("id") or "").strip()
            if not chat_id:
                continue
            chat_name = str(sess.get("display_name") or sess.get("remark") or sess.get("nickname") or chat_id).strip()
            is_group = "@chatroom" in chat_id.lower() or bool(sess.get("is_group", False))
            member_count = int(sess.get("member_count") or 0)

            cursor_key = f"wechat_cursor:{chat_id}"
            last_ts = int(self.store.get_kv(cursor_key, "0") or "0")
            effective_since = cutoff_epoch if (is_bootstrap or last_ts <= 0) else max(last_ts, cutoff_epoch)

            if not is_group and not _same_wechat_id(chat_id, self_wxid, raw_self_wxid=raw_self_wxid):
                contacts_seen[chat_id] = {
                    "external_id": chat_id,
                    "display_name": str(sess.get("nickname") or chat_name),
                    "remark": str(sess.get("remark") or ""),
                    "aliases": [],
                    "chats": [],
                    "small_chats": [],
                }

            msg_limit = 500 if is_bootstrap else 150
            rc_m, out_m, _ = self._run(
                [*base, "messages", chat_id, "--json", "--limit", str(msg_limit)],
                45,
            )
            if rc_m != 0:
                continue
            try:
                parsed_msgs = _parse_json_stdout(out_m)
            except json.JSONDecodeError:
                continue
            raw_msgs = parsed_msgs if isinstance(parsed_msgs, list) else (parsed_msgs.get("messages") or [])
            if not raw_msgs:
                continue

            by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
            max_seen_ts = last_ts

            for m in raw_msgs:
                if not isinstance(m, dict):
                    continue
                ts = _extract_ts(m)
                if ts > 0 and ts <= effective_since:
                    continue
                text_raw = str(m.get("content") or m.get("text") or "").strip()
                if not text_raw:
                    continue
                clean_text, _ = redact_secrets(text_raw)
                sender_id = str(m.get("sender") or m.get("sender_id") or "").strip()
                sender_name = str(m.get("sender_name") or sender_id or ("我" if m.get("is_sender") else chat_name)).strip()
                is_self = bool(
                    m.get("is_sender")
                    or m.get("is_self")
                    or sender_name.casefold() in _SELF_LABELS
                    or _same_wechat_id(sender_id, self_wxid, raw_self_wxid=raw_self_wxid)
                )
                iso_ts = _ts_to_iso(ts)
                day_label = iso_ts[:10]
                sid = str(m.get("server_id") or "").strip()
                lid = str(m.get("local_id") or "").strip()
                msg_id = f"s:{sid}" if sid and sid != "0" else f"l:{lid}:{ts}"
                by_day[day_label].append(
                    {
                        "msg_id": msg_id,
                        "server_id": sid if sid and sid != "0" else "",
                        "ts": iso_ts,
                        "sender_id": sender_id,
                        "sender_name": "我" if is_self else sender_name,
                        "is_self": is_self,
                        "is_mention_me": bool(m.get("is_mention_me", False)),
                        "reply_to": str(m.get("reply_to") or "").strip()[:200],
                        "text": clean_text,
                    }
                )
                if ts > max_seen_ts:
                    max_seen_ts = ts

            if not by_day:
                continue

            sorted_days = [{"date_label": d, "messages": by_day[d]} for d in sorted(by_day.keys())]
            total_msgs = sum(len(d["messages"]) for d in sorted_days)
            sig = hashlib.sha256(
                f"wechat|{chat_id}|{sorted_days[-1]['date_label']}|{max_seen_ts}|{total_msgs}".encode("utf-8")
            ).hexdigest()[:12]
            batch_id = f"wechat:{chat_id}:{sorted_days[-1]['date_label']}:{sig}"

            payload = {
                "batch_id": batch_id,
                "channel": "wechat",
                "chat_id": chat_id,
                "chat_name": chat_name,
                "is_group": is_group,
                "member_count": member_count,
                "is_bootstrap": is_bootstrap,
                "sensitivity": self.config.wechat_sensitivity,
                "days": sorted_days,
            }
            if self.store.enqueue("/v1/ingest/chat_batch", payload, event_key=batch_id):
                batches_enqueued += 1
                messages_enqueued += total_msgs
            if max_seen_ts > last_ts:
                self.store.set_kv(cursor_key, str(max_seen_ts))

        # Enqueue contact metadata + verified self_identity snapshot
        if contacts_seen or self_wxid:
            contact_sig = hashlib.sha256(
                f"{self_wxid}|{len(contacts_seen)}|{sorted(contacts_seen.keys())[:20]}".encode("utf-8")
            ).hexdigest()[:12]
            contact_payload: dict[str, Any] = {
                "channel": "wechat",
                "contacts": list(contacts_seen.values()),
            }
            if self_wxid:
                contact_payload["self_identity"] = {"external_id": self_wxid, "display_name": ""}
            self.store.enqueue(
                "/v1/ingest/contacts",
                contact_payload,
                event_key=f"wechat_contacts:{contact_sig}",
            )

        return {
            "ok": True,
            "batches_enqueued": batches_enqueued,
            "messages_enqueued": messages_enqueued,
            "contacts_count": len(contacts_seen),
        }
