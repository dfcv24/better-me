"""Cross-platform WeChat 4.x read-only Edge collector (macOS & Windows) backed by `chatvault-mcp` CLI.

Zero Brain/Workspace dependency: extracts structured messages & contacts from local WeChat 4.x DB,
redacts secrets off-device, and pushes standard Protocol v1 payloads into the Edge SQLite queue.
All chat-policy routing & PeopleGraph merging happen strictly on the Brain side.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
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
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (subprocess.TimeoutExpired, OSError, UnicodeError) as exc:
        return 1, "", str(exc)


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


_SUPPORTED_WECHAT_PLATFORMS = {"Darwin", "Windows", "Linux"}
_CHATVAULT_INSTALL_HINT = "chatvault-mcp not installed (install via: uv tool install popcornnn-chatvault-mcp)"


class WeChatEdgeCollector:
    """Strictly read-only cross-platform WeChat 4.x collector (macOS & Windows) pushing Protocol v1 batches into EdgeStore."""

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
        return self._custom_runner or platform.system() in _SUPPORTED_WECHAT_PLATFORMS

    def resolve_binary(self) -> str:
        configured = (self.config.wechat_chatvault_bin or "").strip()
        if configured:
            p = Path(configured).expanduser()
            return str(p) if p.is_file() else (shutil.which(configured) or "")

        is_win = platform.system() == "Windows"
        for name in (("chatvault-mcp.exe", "chatvault-mcp") if is_win else ("chatvault-mcp",)):
            found = shutil.which(name)
            if found:
                return found

        exe_name = "chatvault-mcp.exe" if is_win else "chatvault-mcp"
        candidates: list[Path] = []
        if sys.executable:
            py_dir = Path(sys.executable).resolve().parent
            candidates.append(py_dir / exe_name)
        if is_win:
            candidates.append(Path.home() / ".local" / "bin" / "chatvault-mcp.exe")
            candidates.append(Path.home() / "scoop" / "shims" / "chatvault-mcp.exe")
            local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
            if local_app_data:
                candidates.append(Path(local_app_data) / "Programs" / "chatvault-mcp" / "chatvault-mcp.exe")
            app_data = os.environ.get("APPDATA", "").strip()
            if app_data:
                candidates.append(Path(app_data) / "Python" / "Scripts" / "chatvault-mcp.exe")
        else:
            candidates.extend(
                [
                    Path.home() / ".local" / "bin" / "chatvault-mcp",
                    Path.home() / ".local" / "share" / "uv" / "tools" / "popcornnn-chatvault-mcp" / "bin" / "chatvault-mcp",
                    Path("/opt/homebrew/bin/chatvault-mcp"),
                    Path("/usr/local/bin/chatvault-mcp"),
                ]
            )
            lib_py = Path.home() / "Library" / "Python"
            if lib_py.is_dir():
                for py_ver_dir in sorted(lib_py.iterdir(), reverse=True):
                    candidates.append(py_ver_dir / "bin" / "chatvault-mcp")
        for cand in candidates:
            if cand.is_file():
                return str(cand)
        return ""

    @staticmethod
    def _resolve_uv_binary() -> str:
        is_win = platform.system() == "Windows"
        for name in (("uv.exe", "uv") if is_win else ("uv",)):
            found = shutil.which(name)
            if found:
                return found
        cands = (
            [
                Path.home() / ".local" / "bin" / "uv.exe",
                Path.home() / ".cargo" / "bin" / "uv.exe",
            ]
            if is_win
            else [
                Path.home() / ".local" / "bin" / "uv",
                Path.home() / ".cargo" / "bin" / "uv",
                Path("/opt/homebrew/bin/uv"),
                Path("/usr/local/bin/uv"),
            ]
        )
        for cand in cands:
            if cand.is_file():
                return str(cand)
        return ""

    def setup(
        self,
        *,
        auto_install: bool = True,
        timeout_seconds: int = 180,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """One-click guided WeChat 4.x read-only setup: install chatvault-mcp -> extract keys -> sync DB."""
        if not self.is_supported_platform():
            return {"ok": False, "ready": False, "stage": "unsupported", "error": f"Unsupported OS: {platform.system()}"}

        def _emit(pct: int, detail: str) -> None:
            if progress_cb is not None:
                try:
                    progress_cb({"phase": "wechat_setup", "current": pct, "total": 100, "percent": pct, "detail": detail})
                except Exception:  # noqa: BLE001
                    pass

        steps: list[dict[str, Any]] = []
        binary = self.resolve_binary()
        if not binary:
            if not auto_install:
                return {"ok": False, "ready": False, "stage": "binary_missing", "error": _CHATVAULT_INSTALL_HINT, "steps": steps}
            uv_bin = self._resolve_uv_binary()
            if uv_bin:
                _emit(15, "正在通过 uv 自动安装本地微信组件 chatvault-mcp…")
                rc, out, err = self._run([uv_bin, "tool", "install", "popcornnn-chatvault-mcp"], 240)
            else:
                _emit(15, "正在通过 pip 自动安装本地微信组件 chatvault-mcp…")
                rc, out, err = self._run([sys.executable, "-m", "pip", "install", "--user", "popcornnn-chatvault-mcp"], 240)
            if rc != 0:
                detail = (err or out).strip()[:300]
                return {
                    "ok": False,
                    "ready": False,
                    "stage": "install_failed",
                    "error": f"自动安装 chatvault-mcp 失败：{detail or f'exit {rc}'}",
                    "steps": steps,
                }
            binary = self.resolve_binary()
            steps.append({"step": "install", "ok": bool(binary), "binary": binary})
            if not binary:
                return {
                    "ok": False,
                    "ready": False,
                    "stage": "install_failed",
                    "error": "组件已安装但未在常见路径找到 chatvault-mcp，请重启应用后重试。",
                    "steps": steps,
                }

        _emit(40, "正在检测本机微信 4.x 状态与密钥…")
        st = self.status()
        if not st.get("active_wxid") and not st.get("keys_exist"):
            raw_err = str(st.get("reason") or "").strip()
            return {
                "ok": False,
                "ready": False,
                "stage": "wechat_or_fda_missing",
                "error": (
                    "未读取到本机微信数据，请确认：\n"
                    "1. macOS 已在「完全磁盘访问权限」勾选 Better Me Edge 并重启应用；\n"
                    "2. 本机已安装并登录过微信 4.x。"
                    + (f"\n（底层信息：{raw_err}）" if raw_err else "")
                ),
                "steps": steps,
            }

        if not st.get("keys_exist"):
            timeout_sec = max(30, min(600, int(timeout_seconds or 180)))
            _emit(60, "正在获取微信本地只读密钥（如弹出临时微信窗口请确认登录一次）…")
            rc_k, out_k, err_k = self._run(
                [*self._base_cmd(), "keys", "--shadow-bootstrap", "--save-passphrase", "--timeout", str(timeout_sec), "--json"],
                timeout_sec + 60,
            )
            payload: dict[str, Any] = {}
            try:
                parsed = _parse_json_stdout(out_k)
                if isinstance(parsed, dict):
                    payload = parsed
            except (ValueError, TypeError):
                payload = {}
            verified_dbs = payload.get("verified_dbs") or []
            diag = str(payload.get("diagnostic_code") or "").strip()
            if rc_k != 0 or not verified_dbs:
                raw_detail = diag or (err_k or out_k).strip()[:220]
                return {
                    "ok": False,
                    "ready": False,
                    "stage": "keys_failed",
                    "error": f"未能获取微信本地密钥，请确认已授完全磁盘访问权限并在弹出窗口确认登录。（{raw_detail}）",
                    "steps": steps,
                }
            steps.append({"step": "keys", "ok": True, "verified_dbs_count": len(verified_dbs)})

        _emit(85, "正在执行首次微信本地数据库同步…")
        rc_s, out_s, err_s = self._run([*self._base_cmd(), "sync", "--core-only"], 120)
        if rc_s != 0:
            return {
                "ok": False,
                "ready": False,
                "stage": "sync_failed",
                "error": f"本地微信数据库同步失败：{(err_s or out_s).strip()[:240]}",
                "steps": steps,
            }
        steps.append({"step": "sync", "ok": True})

        self.config.enable_wechat = True
        self.config.save()
        final_st = self.status()
        ready = bool(final_st.get("ready"))
        _emit(100, "微信 4.x 只读采集已就绪！")
        return {
            "ok": ready,
            "ready": ready,
            "stage": "ready" if ready else "incomplete",
            "active_wxid": final_st.get("active_wxid", ""),
            "steps": steps,
            "error": "" if ready else str(final_st.get("reason") or "初始化未完成，请稍后刷新重试。"),
        }

    def _base_cmd(self) -> list[str]:
        bin_path = self.resolve_binary()
        if not bin_path and self._custom_runner:
            bin_path = "chatvault-mcp"
        if not bin_path:
            raise RuntimeError(_CHATVAULT_INSTALL_HINT)
        cmd = [bin_path]
        if self.config.wechat_chatvault_config:
            cmd.extend(["-c", str(Path(self.config.wechat_chatvault_config).expanduser())])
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
        norm_out = (out or "").replace("\r\n", "\n")
        m = _INFO_ACTIVE_WXID_RE.search(norm_out)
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
            return {"enabled": False, "supported": False, "ready": False, "reason": f"Unsupported OS: {platform.system()}"}
        bin_path = self.resolve_binary() or ("chatvault-mcp" if self._custom_runner else "")
        if not bin_path:
            return {"enabled": self.config.enable_wechat, "supported": True, "ready": False, "reason": _CHATVAULT_INSTALL_HINT}
        try:
            rc, out, err = self._run([*self._base_cmd(), "info"], 20)
        except Exception as exc:  # noqa: BLE001
            return {"enabled": self.config.enable_wechat, "supported": True, "ready": False, "reason": str(exc)[:160]}
        if rc != 0:
            return {"enabled": self.config.enable_wechat, "supported": True, "ready": False, "reason": (err or out)[:160]}
        norm_out = (out or "").replace("\r\n", "\n")
        keys_m = _INFO_KEYS_EXISTS_RE.search(norm_out)
        keys_ok = bool(keys_m and keys_m.group(2) == "True")
        wxid_m = _INFO_ACTIVE_WXID_RE.search(norm_out)
        wxid = _strip_wechat_dir_suffix(wxid_m.group(1).strip()) if wxid_m else ""
        ready = bool(keys_ok and wxid)
        reason = ""
        if not ready:
            if not wxid:
                reason = "未检测到本机微信 4.x 数据（请确认已授完全磁盘访问权限并登录过微信 4.x）"
            elif not keys_ok:
                reason = "尚未提取只读密钥（请先退出微信，再点「一键配置微信」并在弹出窗口确认登录一次）"
        return {
            "enabled": self.config.enable_wechat,
            "supported": True,
            "ready": ready,
            "active_wxid": wxid,
            "keys_exist": keys_ok,
            "reason": reason,
        }

    def collect(
        self,
        *,
        lookback_hours: int = 24,
        is_bootstrap: bool = False,
        sync_db: bool = True,
        max_sessions: int = 80,
        progress_cb: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        if not self.config.enable_wechat or not self.is_supported_platform():
            return {"ok": True, "skipped": True, "batches_enqueued": 0, "messages_enqueued": 0}

        def _emit(payload: dict[str, Any]) -> None:
            if progress_cb is not None:
                try:
                    progress_cb(payload)
                except Exception:  # noqa: BLE001
                    pass

        try:
            base = self._base_cmd()
        except RuntimeError as exc:
            return {"ok": False, "error": str(exc), "batches_enqueued": 0, "messages_enqueued": 0}

        if sync_db:
            _emit({"phase": "wechat_sync", "detail": "正在同步本地微信加密数据库…"})
            self._run([*base, "sync", "--core-only"], 90)

        ident = self.detect_self_identity() or {}
        self_wxid = ident.get("external_id", "")
        raw_self_wxid = ident.get("raw_external_id", "")

        now_dt = datetime.now(timezone.utc)
        unlimited = int(lookback_hours) <= 0
        cutoff_epoch = 0 if unlimited else int((now_dt - timedelta(hours=int(lookback_hours))).timestamp())
        batches_enqueued = 0
        messages_enqueued = 0
        contacts_seen: dict[str, dict[str, Any]] = {}

        def _normalize_msg(m: dict[str, Any], *, chat_name: str) -> tuple[int, str, dict[str, Any]] | None:
            ts = _extract_ts(m)
            text_raw = str(m.get("content") or m.get("text") or m.get("voice_transcript") or "").strip()
            if not text_raw:
                return None
            clean_text, _ = redact_secrets(text_raw)
            reply_raw = str(m.get("reply_to") or "").strip()
            clean_reply = redact_secrets(reply_raw)[0][:200] if reply_raw else ""
            sender_id = str(m.get("sender_wxid") or m.get("sender_id") or m.get("sender") or "").strip()
            sender_name = str(m.get("sender_name") or m.get("sender") or sender_id or ("我" if m.get("is_sender") else chat_name)).strip()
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
            return (
                ts,
                day_label,
                {
                    "msg_id": msg_id,
                    "server_id": sid if sid and sid != "0" else "",
                    "ts": iso_ts,
                    "sender_id": sender_id,
                    "sender_name": "我" if is_self else sender_name,
                    "is_self": is_self,
                    "is_mention_me": bool(m.get("is_mention_me", False) or m.get("is_at_me", False)),
                    "reply_to": clean_reply,
                    "text": clean_text,
                },
            )

        def _load_seen_keys() -> list[str]:
            raw_seen = self.store.get_kv("wechat_seen_msg_keys", "")
            if not raw_seen:
                return []
            try:
                arr = json.loads(raw_seen)
                return [str(x) for x in arr if x] if isinstance(arr, list) else []
            except json.JSONDecodeError:
                return []

        seen_list = _load_seen_keys()
        seen_set = set(seen_list)
        seen_dirty = False

        def _mark_seen(chat_id: str, msg_id: str) -> bool:
            """Return True if message was not seen before, recording it in bounded dedup ring."""
            nonlocal seen_dirty
            key = f"{chat_id}|{msg_id}"
            if key in seen_set:
                return False
            seen_set.add(key)
            seen_list.append(key)
            seen_dirty = True
            return True

        # Primary path: real chatvault-mcp `timeline` + `crm` CLI (never jumps cursor across >24h sleep!)
        global_cursor = int(self.store.get_kv("wechat_timeline_cursor", "0") or "0")
        timeline_since = cutoff_epoch if (is_bootstrap or global_cursor <= 0) else max(0, global_cursor - 1)
        rc_t, out_t, _ = self._run(
            [*base, "timeline", "--since", str(timeline_since), "--order", "asc", "--limit", "1000", "--json"],
            60,
        )
        used_timeline = False
        if rc_t == 0 and out_t.strip():
            try:
                parsed_tl = _parse_json_stdout(out_t)
                if isinstance(parsed_tl, dict) and isinstance(parsed_tl.get("messages"), list):
                    used_timeline = True
                    all_tl_msgs: list[dict[str, Any]] = list(parsed_tl.get("messages") or [])
                    next_cursor = parsed_tl.get("next_cursor")
                    has_more = bool(parsed_tl.get("has_more")) and bool(next_cursor)
                    seen_cursors: set[str] = set()
                    page_num = 1
                    _emit(
                        {
                            "phase": "wechat_timeline",
                            "current": page_num,
                            "total": 0,
                            "messages": len(all_tl_msgs),
                            "detail": f"正在拉取微信历史时间线（第 {page_num} 页 · 已读取 {len(all_tl_msgs)} 条）…",
                        }
                    )
                    while has_more and str(next_cursor) not in seen_cursors:
                        seen_cursors.add(str(next_cursor))
                        page_num += 1
                        rc_p, out_p, _ = self._run(
                            [
                                *base,
                                "timeline",
                                "--since",
                                str(timeline_since),
                                "--order",
                                "asc",
                                "--limit",
                                "1000",
                                "--cursor",
                                str(next_cursor),
                                "--json",
                            ],
                            60,
                        )
                        if rc_p != 0:
                            break
                        page_obj = _parse_json_stdout(out_p)
                        if not isinstance(page_obj, dict):
                            break
                        all_tl_msgs.extend(page_obj.get("messages") or [])
                        _emit(
                            {
                                "phase": "wechat_timeline",
                                "current": page_num,
                                "total": 0,
                                "messages": len(all_tl_msgs),
                                "detail": f"正在拉取微信历史时间线（第 {page_num} 页 · 已读取 {len(all_tl_msgs)} 条）…",
                            }
                        )
                        next_cursor = page_obj.get("next_cursor")
                        has_more = bool(page_obj.get("has_more")) and bool(next_cursor)

                    by_chat: dict[str, dict[str, Any]] = {}
                    max_global_ts = global_cursor
                    for m in all_tl_msgs:
                        if not isinstance(m, dict):
                            continue
                        chat_id = str(m.get("session") or m.get("chat_id") or "").strip()
                        if not chat_id:
                            continue
                        chat_name = str(m.get("session_display_name") or m.get("chat_name") or chat_id).strip()
                        is_group = "@chatroom" in chat_id.lower() or bool(m.get("is_group", False))
                        norm = _normalize_msg(m, chat_name=chat_name)
                        if norm is None:
                            continue
                        ts, day_label, msg_obj = norm
                        if not _mark_seen(chat_id, msg_obj["msg_id"]):
                            continue
                        if ts > max_global_ts:
                            max_global_ts = ts
                        bucket = by_chat.setdefault(
                            chat_id,
                            {
                                "chat_name": chat_name,
                                "is_group": is_group,
                                "member_count": int(m.get("member_count") or 0),
                                "by_day": defaultdict(list),
                                "max_ts": 0,
                            },
                        )
                        bucket["by_day"][day_label].append(msg_obj)
                        if ts > bucket["max_ts"]:
                            bucket["max_ts"] = ts

                    for chat_idx, (chat_id, b) in enumerate(by_chat.items(), start=1):
                        _emit(
                            {
                                "phase": "wechat_scan",
                                "current": chat_idx,
                                "total": len(by_chat),
                                "chat_name": redact_secrets(str(b["chat_name"]))[0][:60],
                                "messages": messages_enqueued,
                                "batches": batches_enqueued,
                            }
                        )
                        sorted_days = [{"date_label": d, "messages": b["by_day"][d]} for d in sorted(b["by_day"].keys())]
                        total_msgs = sum(len(d["messages"]) for d in sorted_days)
                        first_mid = sorted_days[0]["messages"][0]["msg_id"]
                        last_mid = sorted_days[-1]["messages"][-1]["msg_id"]
                        sig = hashlib.sha256(
                            f"wechat|{chat_id}|{sorted_days[-1]['date_label']}|{b['max_ts']}|{total_msgs}|{first_mid}|{last_mid}".encode("utf-8")
                        ).hexdigest()[:12]
                        batch_id = f"wechat:{chat_id}:{sorted_days[-1]['date_label']}:{sig}"
                        payload = {
                            "batch_id": batch_id,
                            "channel": "wechat",
                            "chat_id": chat_id,
                            "chat_name": b["chat_name"],
                            "is_group": b["is_group"],
                            "member_count": b["member_count"],
                            "is_bootstrap": is_bootstrap,
                            "sensitivity": self.config.wechat_sensitivity,
                            "days": sorted_days,
                        }
                        if self.store.enqueue("/v1/ingest/chat_batch", payload, event_key=batch_id):
                            batches_enqueued += 1
                            messages_enqueued += total_msgs
                    if max_global_ts > global_cursor:
                        self.store.set_kv("wechat_timeline_cursor", str(max_global_ts))

                    # Fetch contacts via real `crm --json`
                    rc_c, out_c, _ = self._run([*base, "crm", "--json"], 45)
                    if rc_c == 0 and out_c.strip():
                        try:
                            crm_obj = _parse_json_stdout(out_c)
                            crm_list = crm_obj.get("contacts") if isinstance(crm_obj, dict) else crm_obj
                            for c in crm_list or []:
                                if not isinstance(c, dict):
                                    continue
                                cid = str(c.get("username") or c.get("wxid") or "").strip()
                                if not cid or "@chatroom" in cid.lower() or _same_wechat_id(cid, self_wxid, raw_self_wxid=raw_self_wxid):
                                    continue
                                contacts_seen[cid] = {
                                    "external_id": cid,
                                    "display_name": str(c.get("display_name") or c.get("nick_name") or cid),
                                    "remark": str(c.get("remark") or ""),
                                    "aliases": [],
                                    "chats": [],
                                    "small_chats": [],
                                }
                        except json.JSONDecodeError:
                            pass
            except json.JSONDecodeError:
                used_timeline = False

        if not used_timeline:
            eff_max_sessions = 500 if (is_bootstrap and unlimited) else max_sessions
            rc_s, out_s, err_s = self._run([*base, "sessions", "--json", "--limit", str(eff_max_sessions)], 45)
            if rc_s != 0:
                return {"ok": False, "error": (err_s or out_s)[:200], "batches_enqueued": 0, "messages_enqueued": 0}
            try:
                parsed_sessions = _parse_json_stdout(out_s)
            except json.JSONDecodeError as exc:
                return {"ok": False, "error": f"Invalid sessions JSON: {exc}", "batches_enqueued": 0, "messages_enqueued": 0}

            sessions_list = parsed_sessions if isinstance(parsed_sessions, list) else (parsed_sessions.get("sessions") or [])
            total_sessions = len(sessions_list)

            for sess_idx, sess in enumerate(sessions_list, start=1):
                if not isinstance(sess, dict):
                    continue
                chat_id = str(sess.get("username") or sess.get("session") or sess.get("id") or "").strip()
                if not chat_id:
                    continue
                chat_name = str(sess.get("display_name") or sess.get("remark") or sess.get("nickname") or chat_id).strip()
                _emit(
                    {
                        "phase": "wechat_scan",
                        "current": sess_idx,
                        "total": total_sessions,
                        "chat_name": redact_secrets(chat_name)[0][:60],
                        "messages": messages_enqueued,
                        "batches": batches_enqueued,
                    }
                )
                is_group = "@chatroom" in chat_id.lower() or bool(sess.get("is_group", False))
                member_count = int(sess.get("member_count") or 0)

                cursor_key = f"wechat_cursor:{chat_id}"
                last_ts = int(self.store.get_kv(cursor_key, "0") or "0")
                # Never jump cursor forward across >24h sleep/offline gaps!
                effective_since = cutoff_epoch if (is_bootstrap or last_ts <= 0) else last_ts

                if not is_group and not _same_wechat_id(chat_id, self_wxid, raw_self_wxid=raw_self_wxid):
                    contacts_seen[chat_id] = {
                        "external_id": chat_id,
                        "display_name": str(sess.get("nickname") or chat_name),
                        "remark": str(sess.get("remark") or ""),
                        "aliases": [],
                        "chats": [],
                        "small_chats": [],
                    }

                msg_limit = 5000 if (is_bootstrap and unlimited) else (500 if is_bootstrap else 150)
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
                    if ts > 0 and ts < effective_since:
                        continue
                    norm = _normalize_msg(m, chat_name=chat_name)
                    if norm is None:
                        continue
                    _, day_label, msg_obj = norm
                    if not _mark_seen(chat_id, msg_obj["msg_id"]):
                        continue
                    by_day[day_label].append(msg_obj)
                    if ts > max_seen_ts:
                        max_seen_ts = ts

                if not by_day:
                    continue

                sorted_days = [{"date_label": d, "messages": by_day[d]} for d in sorted(by_day.keys())]
                total_msgs = sum(len(d["messages"]) for d in sorted_days)
                first_mid = sorted_days[0]["messages"][0]["msg_id"]
                last_mid = sorted_days[-1]["messages"][-1]["msg_id"]
                sig = hashlib.sha256(
                    f"wechat|{chat_id}|{sorted_days[-1]['date_label']}|{max_seen_ts}|{total_msgs}|{first_mid}|{last_mid}".encode("utf-8")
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

        if seen_dirty:
            self.store.set_kv("wechat_seen_msg_keys", json.dumps(seen_list[-4000:], ensure_ascii=False))

        # Enqueue contact metadata + verified self_identity snapshot ONLY when full signature changes
        if contacts_seen or self_wxid:
            contact_rows = [
                (cid, c.get("display_name", ""), c.get("remark", ""))
                for cid, c in sorted(contacts_seen.items())
            ]
            contact_sig = hashlib.sha256(
                json.dumps([self_wxid, self.config.wechat_sensitivity, contact_rows], ensure_ascii=False).encode("utf-8")
            ).hexdigest()[:12]
            if self.store.get_kv("wechat_last_contacts_sig", "") != contact_sig:
                contact_payload: dict[str, Any] = {
                    "channel": "wechat",
                    "sensitivity": self.config.wechat_sensitivity,
                    "contacts": list(contacts_seen.values()),
                }
                if self_wxid:
                    contact_payload["self_identity"] = {"external_id": self_wxid, "display_name": ""}
                if self.store.enqueue(
                    "/v1/ingest/contacts",
                    contact_payload,
                    event_key=f"wechat_contacts:{contact_sig}",
                ):
                    self.store.set_kv("wechat_last_contacts_sig", contact_sig)

        return {
            "ok": True,
            "batches_enqueued": batches_enqueued,
            "messages_enqueued": messages_enqueued,
            "contacts_count": len(contacts_seen),
        }


# Backwards-compatible alias for existing imports
WeChatMacOSEdgeCollector = WeChatEdgeCollector
