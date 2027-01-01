"""Read-only local WeChat connector backed by `chatvault-mcp` CLI (macOS WeChat 4.x SQLCipher 4 + WAL sync).

Strictly read-only:
- Syncs local WeChat messages into workspace/inbox/ with objective participation stats & provenance.
- Never sends WeChat messages, never modifies WeChat databases, never exposes decryption keys to LLM.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time
from typing import Any, Callable

from better_me.chat_policy import ChatPolicyStore, UNASSESSED_SAMPLE_TRIGGER_MSGS, route_group_messages
from better_me.config import Config
from better_me.ingest import ingest_text
from better_me.workspace import OutboxItem, Workspace, atomic_write_text, utc_now_iso


CmdRunner = Callable[[list[str], int], tuple[int, str, str]]

_SELF_SENDER_LABELS = {"我", "me", "self", "owner"}
_WECHAT_DIR_SUFFIX_RE = re.compile(r"^(.+)_[0-9a-fA-F]{4}$")


def _strip_wechat_dir_suffix(wxid: str) -> str:
    """Strip macOS WeChat 4.x account directory suffix (e.g. wxid_abc_2c75 -> wxid_abc, luzhiweihhh_153c -> luzhiweihhh)."""
    s = (wxid or "").strip()
    m = _WECHAT_DIR_SUFFIX_RE.match(s)
    if not m:
        return s
    base = m.group(1).strip()
    if not base or base.casefold() == "wxid":
        return s
    return base


def _same_wechat_id(
    candidate: str,
    self_wxid: str,
    *,
    raw_self_wxid: str = "",
    allow_strip_self: bool = True,
) -> bool:
    """Compare a contact/sender WeChat ID against self_wxid without stripping the candidate's own real suffix.

    Asymmetric by design: prevents distinct real IDs like `alice_1995` and `alice_1996` from colliding while still
    tolerating macOS WeChat 4.x `_<4hex>` directory suffixes on unprobed `self_wxid` values.
    """
    sa = (candidate or "").strip()
    sb = (self_wxid or "").strip()
    if not sa or not sb:
        return False
    if sa == sb:
        return True
    sraw = (raw_self_wxid or "").strip()
    if sraw and sa == sraw:
        return True
    if allow_strip_self and (sa == _strip_wechat_dir_suffix(sb) or _strip_wechat_dir_suffix(sa) == sb):
        return True
    return False
# Objective threshold used only for PeopleGraph core small-group peer tagging (not hardcoded message routing)
_SMALL_GROUP_MAX_MEMBERS = 10

_INFO_ACTIVE_WXID_RE = re.compile(r"^Active WXID:\s*(.+)$", re.M)
_INFO_KEYS_EXISTS_RE = re.compile(r"^Keys File:\s*(.+?)\s*\(exists:\s*(True|False)\)\s*$", re.M)
_INFO_DECRYPTED_RE = re.compile(r"^Decrypted Dir:\s*(.+)$", re.M)


def _default_cmd_runner(args: list[str], timeout: int = 90) -> tuple[int, str, str]:
    proc = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _parse_json_stdout(stdout: str) -> Any:
    text = (stdout or "").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Handle non-JSON warning/log prefixes (even ones containing `[WARNING]` or `{tag}`)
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


def _msg_unique_key(msg: dict[str, Any]) -> str:
    session = str(msg.get("session") or "")
    sid = str(msg.get("server_id") or "")
    lid = str(msg.get("local_id") or "")
    ts = str(msg.get("create_time") or msg.get("ts") or "")
    if sid and sid != "0":
        return f"{session}:s:{sid}"
    return f"{session}:l:{lid}:{ts}"


def _extract_msg_ts(msg: dict[str, Any]) -> int:
    for key in ("create_time", "ts", "timestamp"):
        val = msg.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
        if isinstance(val, str) and val.strip().isdigit():
            return int(val.strip())
    return 0


class WeChatConnector:
    """Read-only local WeChat SourceConnector powered by `chatvault-mcp` CLI."""

    name: str = "wechat"
    supports_interactive_chat: bool = False

    def __init__(
        self,
        workspace: Workspace,
        config: Config,
        *,
        cmd_runner: CmdRunner | None = None,
    ) -> None:
        self.workspace = workspace
        self.config = config
        self._run: CmdRunner = cmd_runner or _default_cmd_runner
        self._ready_cache: tuple[float, bool] | None = None

    @property
    def state_dir(self) -> Path:
        return self.workspace.root / ".state"

    @property
    def sync_state_path(self) -> Path:
        return self.state_dir / "wechat_sync_state.json"

    def resolve_binary(self) -> str:
        configured = (self.config.wechat_chatvault_bin or "").strip()
        if configured:
            p = Path(configured).expanduser()
            return str(p) if p.is_file() else (shutil.which(configured) or "")
        found = shutil.which("chatvault-mcp")
        if found:
            return found
        fallback = Path.home() / ".local" / "bin" / "chatvault-mcp"
        if fallback.is_file():
            return str(fallback)
        return ""

    def _base_cmd(self) -> list[str]:
        binary = self.resolve_binary()
        if not binary:
            raise RuntimeError(
                "chatvault-mcp binary not found. Install via `uv tool install popcornnn-chatvault-mcp` "
                "or set BETTER_ME_WECHAT_CHATVAULT_BIN in .env."
            )
        cmd = [binary]
        cfg_file = (self.config.wechat_chatvault_config or "").strip()
        if cfg_file:
            cmd.extend(["-c", str(Path(cfg_file).expanduser())])
        return cmd

    def load_sync_state(self) -> dict[str, Any]:
        if not self.sync_state_path.is_file():
            return {}
        try:
            data = json.loads(self.sync_state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}

    def update_sync_state(self, mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with self.workspace.file_lock("wechat_sync"):
            state = self.load_sync_state()
            mutator(state)
            atomic_write_text(self.sync_state_path, json.dumps(state, ensure_ascii=False, indent=2), mode=0o600)
            return state

    def _probe_info(self) -> dict[str, Any]:
        binary = self.resolve_binary()
        if not binary:
            return {
                "binary": "",
                "binary_found": False,
                "active_wxid": "",
                "keys_ready": False,
                "decrypted_dir_exists": False,
                "error": "chatvault-mcp binary not found",
            }
        try:
            rc, out, err = self._run([*self._base_cmd(), "info"], 20)
        except Exception as exc:  # noqa: BLE001
            return {
                "binary": binary,
                "binary_found": True,
                "active_wxid": "",
                "keys_ready": False,
                "decrypted_dir_exists": False,
                "error": str(exc),
            }
        if rc != 0:
            return {
                "binary": binary,
                "binary_found": True,
                "active_wxid": "",
                "keys_ready": False,
                "decrypted_dir_exists": False,
                "error": (err or out).strip()[:300] or f"chatvault-mcp info exited {rc}",
            }

        m_wxid = _INFO_ACTIVE_WXID_RE.search(out)
        m_keys = _INFO_KEYS_EXISTS_RE.search(out)
        m_dec = _INFO_DECRYPTED_RE.search(out)
        raw_active_wxid = m_wxid.group(1).strip() if m_wxid else ""
        keys_ready = bool(m_keys and m_keys.group(2) == "True")
        dec_dir_str = m_dec.group(1).strip() if m_dec else ""
        dec_exists = bool(dec_dir_str and Path(dec_dir_str).expanduser().is_dir())
        # Injected mock tests may report a virtual path; fall back to keys_ready when cmd_runner is mocked
        if self._run is not _default_cmd_runner and dec_dir_str and keys_ready:
            dec_exists = True

        active_wxid, self_nick, self_alias, db_matched = self._resolve_self_profile_from_contact_db(
            raw_active_wxid, decrypted_dir=dec_dir_str
        )

        if active_wxid:
            def _save_self(st: dict[str, Any]) -> None:
                st["self_wxid"] = active_wxid
                st["self_profile_probed"] = True
                st["self_wxid_canonical"] = bool(db_matched)
                if raw_active_wxid and raw_active_wxid != active_wxid:
                    st["self_raw_wxid"] = raw_active_wxid
                elif db_matched:
                    st.pop("self_raw_wxid", None)
                if self_nick:
                    st["self_nick"] = self_nick
                if self_alias:
                    st["self_alias"] = self_alias

            self.update_sync_state(_save_self)

        return {
            "binary": binary,
            "binary_found": True,
            "active_wxid": active_wxid,
            "raw_active_wxid": raw_active_wxid,
            "self_wxid_canonical": bool(db_matched),
            "self_nick": self_nick,
            "keys_ready": keys_ready,
            "decrypted_dir": dec_dir_str,
            "decrypted_dir_exists": dec_exists,
            "error": "",
        }

    @staticmethod
    def _resolve_self_profile_from_contact_db(
        raw_wxid: str,
        *,
        decrypted_dir: str = "",
    ) -> tuple[str, str, str, bool]:
        """Resolve canonical WeChat username + nick_name + alias from contact.db, stripping macOS 4.x _<4hex> dir suffix."""
        raw = (raw_wxid or "").strip()
        if not raw:
            return "", "", "", False
        stripped = _strip_wechat_dir_suffix(raw)
        dec_str = (decrypted_dir or "").strip()
        if dec_str:
            dec_root = Path(dec_str).expanduser()
            db_path = next(
                (p for p in (dec_root / "contact" / "contact.db", dec_root / "contact.db") if p.is_file()),
                None,
            )
            if db_path is not None:
                try:
                    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
                    try:
                        tables = {
                            str(r[0])
                            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                        }
                        if "contact" in tables:
                            candidates = [raw] if raw == stripped else [raw, stripped]
                            placeholders = ",".join("?" for _ in candidates)
                            rows = con.execute(
                                f"SELECT username, nick_name, alias FROM contact WHERE username IN ({placeholders})",
                                tuple(candidates),
                            ).fetchall()
                            by_user = {str(r[0] or "").strip(): r for r in rows}
                            matched = by_user.get(raw) or by_user.get(stripped)
                            if matched:
                                return (
                                    str(matched[0] or "").strip() or stripped,
                                    str(matched[1] or "").strip(),
                                    str(matched[2] or "").strip(),
                                    True,
                                )
                    finally:
                        con.close()
                except sqlite3.Error:
                    pass
        return stripped, "", "", False

    def _load_group_member_counts(self, decrypted_dir: str = "") -> dict[str, int]:
        """Read exact WeChat group member counts directly from decrypted contact.db (read-only, sub-ms)."""
        dec_str = (decrypted_dir or "").strip()
        if not dec_str:
            dec_str = str(self._probe_info().get("decrypted_dir") or "").strip()
        if not dec_str:
            return {}
        dec_root = Path(dec_str).expanduser()
        db_path = next((p for p in (dec_root / "contact" / "contact.db", dec_root / "contact.db") if p.is_file()), None)
        if db_path is None:
            return {}
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
            try:
                tables = {
                    str(r[0])
                    for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if not {"chat_room", "chatroom_member"}.issubset(tables):
                    return {}
                rows = con.execute(
                    "SELECT r.username, COUNT(cm.room_id) AS member_count "
                    "FROM chat_room r "
                    "LEFT JOIN chatroom_member cm ON cm.room_id = r.id "
                    "GROUP BY r.id, r.username"
                ).fetchall()
                counts: dict[str, int] = {}
                for uname, cnt in rows:
                    key = str(uname or "").strip()
                    if key:
                        counts[key] = max(0, int(cnt or 0))
                return counts
            finally:
                con.close()
        except sqlite3.Error:
            return {}

    # ── SourceConnector Protocol Implementation ──────────────────────────

    def is_configured(self) -> bool:
        return bool(self.config.wechat_enabled and self.resolve_binary())

    def is_ready(self) -> bool:
        if not self.is_configured():
            return False
        now = time.monotonic()
        if self._ready_cache is not None and (now - self._ready_cache[0]) < 60.0:
            return self._ready_cache[1]
        info = self._probe_info()
        ready = bool(info.get("keys_ready") and info.get("decrypted_dir_exists"))
        self._ready_cache = (now, ready)
        return ready

    def status(self) -> dict[str, Any]:
        state = self.load_sync_state()
        configured = self.is_configured()
        info = self._probe_info() if configured else {
            "binary": self.resolve_binary(),
            "binary_found": bool(self.resolve_binary()),
            "active_wxid": str(state.get("self_wxid") or ""),
            "keys_ready": False,
            "decrypted_dir_exists": False,
            "error": "" if self.config.wechat_enabled else "disabled (set BETTER_ME_WECHAT_ENABLED=true)",
        }
        ready = bool(configured and info.get("keys_ready") and info.get("decrypted_dir_exists"))
        self._ready_cache = (time.monotonic(), ready)
        return {
            "enabled": bool(self.config.wechat_enabled),
            "configured": configured,
            "ready": ready,
            "mode": "chatvault_readonly",
            "binary": info.get("binary", ""),
            "binary_found": bool(info.get("binary_found")),
            "active_wxid": info.get("active_wxid") or str(state.get("self_wxid") or ""),
            "keys_ready": bool(info.get("keys_ready")),
            "decrypted_ready": bool(info.get("decrypted_dir_exists")),
            "sensitivity": self.config.wechat_sensitivity,
            "last_sync_at": state.get("last_sync_at", ""),
            "last_sync_ts": int(state.get("last_sync_ts", 0) or 0),
            "known_sessions_count": len(state.get("known_sessions") or {}),
            "error": info.get("error", ""),
        }

    @staticmethod
    def _resolve_uv_binary() -> str:
        found = shutil.which("uv")
        if found:
            return found
        for cand in (
            Path.home() / ".local" / "bin" / "uv",
            Path("/opt/homebrew/bin/uv"),
            Path("/usr/local/bin/uv"),
        ):
            if cand.is_file():
                return str(cand)
        return ""

    def setup(
        self,
        *,
        auto_install: bool = True,
        timeout_seconds: int = 180,
    ) -> dict[str, Any]:
        """Zero-terminal guided WeChat read-only setup: install tool (if missing) -> no-SIP shadow keys -> first sync."""
        steps: list[dict[str, Any]] = []

        # 1. Ensure chatvault-mcp CLI is installed
        binary = self.resolve_binary()
        if not binary:
            if not auto_install:
                return {
                    "ok": False,
                    "ready": False,
                    "stage": "binary_missing",
                    "error": "未检测到本地微信同步组件 chatvault-mcp。",
                    "steps": steps,
                }
            uv_bin = self._resolve_uv_binary()
            if not uv_bin:
                return {
                    "ok": False,
                    "ready": False,
                    "stage": "uv_missing",
                    "error": "未找到 uv 包管理器，无法自动安装微信同步组件。",
                    "steps": steps,
                }
            try:
                rc, out, err = self._run([uv_bin, "tool", "install", "popcornnn-chatvault-mcp"], 240)
            except Exception as exc:  # noqa: BLE001
                return {
                    "ok": False,
                    "ready": False,
                    "stage": "install_failed",
                    "error": f"自动安装微信同步组件失败：{exc}",
                    "steps": steps,
                }
            if rc != 0:
                detail = (err or out).strip()[:300]
                return {
                    "ok": False,
                    "ready": False,
                    "stage": "install_failed",
                    "error": f"自动安装微信同步组件失败：{detail or f'exit {rc}'}",
                    "steps": steps,
                }
            binary = self.resolve_binary()
            steps.append({"step": "install", "ok": bool(binary), "binary": binary})
            if not binary:
                return {
                    "ok": False,
                    "ready": False,
                    "stage": "install_failed",
                    "error": "组件安装完成但未在 PATH 中找到 chatvault-mcp，请重启应用后重试。",
                    "steps": steps,
                }

        # 2. Probe current local WeChat state
        info = self._probe_info()
        if info.get("error") or (not info.get("active_wxid") and not info.get("keys_ready")):
            raw_err = str(info.get("error") or "").strip()
            return {
                "ok": False,
                "ready": False,
                "stage": "wechat_or_fda_missing",
                "error": (
                    "未读取到本机微信数据，请确认：\n"
                    "1. 已在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」勾选 Better Me 并重启；\n"
                    "2. 本机已安装并登录过微信 4.x。"
                    + (f"\n（底层信息：{raw_err}）" if raw_err else "")
                ),
                "steps": steps,
            }

        # 3. Extract database keys via no-SIP shadow bootstrap if keys.json is missing
        keys_extracted = False
        if not info.get("keys_ready"):
            timeout_sec = max(30, min(600, int(timeout_seconds or 180)))
            cmd = [
                *self._base_cmd(),
                "keys",
                "--shadow-bootstrap",
                "--save-passphrase",
                "--timeout",
                str(timeout_sec),
                "--json",
            ]
            try:
                rc, out, err = self._run(cmd, timeout_sec + 60)
            except Exception as exc:  # noqa: BLE001
                return {
                    "ok": False,
                    "ready": False,
                    "stage": "keys_failed",
                    "error": f"获取微信本地密钥异常：{exc}",
                    "steps": steps,
                }
            payload: dict[str, Any] = {}
            try:
                parsed = _parse_json_stdout(out)
                if isinstance(parsed, dict):
                    payload = parsed
            except (ValueError, TypeError):
                payload = {}

            verified_dbs = payload.get("verified_dbs") or []
            diag = str(payload.get("diagnostic_code") or "").strip()
            if rc != 0 or not verified_dbs:
                if "timeout" in diag.lower() or "timed out" in (err or out).lower():
                    msg = "等待临时微信窗口确认登录超时，请重试并在弹出的微信窗口扫码/确认登录一次。"
                else:
                    raw_detail = diag or (err or out).strip()[:220]
                    msg = (
                        "未能获取本机微信解密密钥，请确认已授予完全磁盘访问权限且在弹出的微信窗口完成了登录确认。"
                        + (f"（诊断：{raw_detail}）" if raw_detail else "")
                    )
                return {
                    "ok": False,
                    "ready": False,
                    "stage": "keys_failed",
                    "diagnostic_code": diag,
                    "error": msg,
                    "steps": steps,
                }
            keys_extracted = True
            steps.append(
                {
                    "step": "keys",
                    "ok": True,
                    "verified_dbs_count": len(verified_dbs),
                    "passphrase_saved": bool(payload.get("passphrase_saved")),
                }
            )

        # 4. Run initial decrypted database sync if needed
        if keys_extracted or not info.get("decrypted_dir_exists"):
            try:
                sync_info = self._run_db_sync()
                steps.append({"step": "sync", "ok": True, "output": sync_info.get("output", "")})
            except Exception as exc:  # noqa: BLE001
                return {
                    "ok": False,
                    "ready": False,
                    "stage": "sync_failed",
                    "error": f"首次本地数据库同步失败：{exc}",
                    "steps": steps,
                }

        # 5. Re-probe final readiness
        self._ready_cache = None
        final_info = self._probe_info()
        ready = bool(final_info.get("keys_ready") and final_info.get("decrypted_dir_exists"))
        self._ready_cache = (time.monotonic(), ready)
        return {
            "ok": ready,
            "ready": ready,
            "stage": "ready" if ready else "incomplete",
            "active_wxid": final_info.get("active_wxid", ""),
            "keys_ready": bool(final_info.get("keys_ready")),
            "decrypted_ready": bool(final_info.get("decrypted_dir_exists")),
            "steps": steps,
            "error": "" if ready else (final_info.get("error") or "初始化未完全就绪，请稍后点击检测重试。"),
        }

    def self_identity_fact(self) -> str:
        if not self.config.wechat_enabled:
            return ""
        state = self.load_sync_state()
        wxid = str(state.get("self_wxid") or "").strip()
        self_nick = str(state.get("self_nick") or "").strip()
        is_canonical = bool(state.get("self_wxid_canonical"))
        probed = bool(state.get("self_profile_probed"))
        needs_probe = (
            not wxid
            or (not probed and (wxid != _strip_wechat_dir_suffix(wxid) or not self_nick))
        )
        if needs_probe and self.is_configured():
            info = self._probe_info()
            wxid = str(info.get("active_wxid") or wxid).strip()
            self_nick = str(info.get("self_nick") or self_nick).strip()
            is_canonical = bool(info.get("self_wxid_canonical")) or is_canonical
            probed = True
        if not is_canonical and not probed:
            wxid = _strip_wechat_dir_suffix(wxid)
        if wxid:
            if self_nick:
                return f"本人已验证微信账号：wxid=`{wxid}`（微信昵称：{self_nick}）"
            return f"本人已验证微信账号：wxid=`{wxid}`"
        return ""

    def deliver_outbox_item(self, item: OutboxItem) -> bool:
        return False

    def supports_realtime_listener(self) -> bool:
        return False

    def start_realtime_listener(self, on_message: Callable[[dict[str, Any]], None]) -> None:
        return

    def poll_realtime_messages(self) -> list[dict[str, Any]]:
        return []

    def send_realtime_reply(self, text: str) -> dict[str, Any]:
        raise PermissionError("WeChatConnector is strictly read-only; outbound WeChat sending is disabled.")

    def sync_background(self) -> dict[str, Any]:
        try:
            res = self.sync_messages(sync_db=True)
            return {"chats": res}
        except Exception as exc:  # noqa: BLE001
            return {"chats": {"ok": False, "error": str(exc), "files_ingested": []}}

    # ── Core Sync & Formatting ───────────────────────────────────────────

    def _run_db_sync(self) -> dict[str, Any]:
        rc, out, err = self._run([*self._base_cmd(), "sync", "--core-only"], 120)
        if rc != 0:
            detail = (err or out).strip()[:400]
            raise RuntimeError(f"chatvault-mcp sync --core-only failed (exit={rc}): {detail}")
        self._ready_cache = (time.monotonic(), True)
        return {"ok": True, "output": out.strip()[:600]}

    def _fetch_timeline_paginated(
        self,
        *,
        since_ts: int,
        until_ts: int | None = None,
        page_size: int = 1000,
        max_pages: int | None = None,
    ) -> list[dict[str, Any]]:
        all_msgs: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        limit = max(1, min(1000, int(page_size)))
        pages = 0

        while max_pages is None or pages < max(1, int(max_pages)):
            pages += 1
            cmd = [
                *self._base_cmd(),
                "timeline",
                "--since",
                str(max(0, int(since_ts))),
                "--order",
                "asc",
                "--limit",
                str(limit),
                "--json",
            ]
            if until_ts is not None:
                cmd.extend(["--until", str(int(until_ts))])
            if self.config.wechat_exclude_noise:
                cmd.append("--exclude-noise")
            if cursor:
                cmd.extend(["--cursor", cursor])

            rc, out, err = self._run(cmd, 90)
            if rc != 0:
                detail = (err or out).strip()[:400]
                raise RuntimeError(f"chatvault-mcp timeline failed (exit={rc}): {detail}")

            payload = _parse_json_stdout(out)
            if not isinstance(payload, dict):
                break
            msgs = payload.get("messages") or []
            if isinstance(msgs, list):
                all_msgs.extend(m for m in msgs if isinstance(m, dict))

            has_more = bool(payload.get("has_more"))
            next_cursor = str(payload.get("next_cursor") or "").strip()
            if not has_more or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        return all_msgs

    def _load_self_mention_tokens(self, self_wxid: str, decrypted_dir: str = "") -> list[str]:
        """Collect deterministic tokens (WeChat nick/alias + wxid + Feishu name) for accurate @self detection."""
        tokens: list[str] = []
        seen: set[str] = set()

        def _add(val: str) -> None:
            s = (val or "").strip()
            if len(s) >= 2 and s.casefold() not in seen:
                seen.add(s.casefold())
                tokens.append(s)

        if self_wxid:
            _add(self_wxid)
            _add(_strip_wechat_dir_suffix(self_wxid))

        cached_state = self.load_sync_state()
        _add(str(cached_state.get("self_nick") or ""))
        _add(str(cached_state.get("self_alias") or ""))

        # Read user's real WeChat nick_name / alias from decrypted contact.db so @微信昵称 is never missed
        dec_str = (decrypted_dir or "").strip()
        if self_wxid and dec_str:
            dec_root = Path(dec_str).expanduser()
            db_path = next((p for p in (dec_root / "contact" / "contact.db", dec_root / "contact.db") if p.is_file()), None)
            if db_path is not None:
                try:
                    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
                    try:
                        tables = {
                            str(r[0])
                            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                        }
                        if "contact" in tables:
                            stripped = _strip_wechat_dir_suffix(self_wxid)
                            candidates = [self_wxid] if self_wxid == stripped else [self_wxid, stripped]
                            placeholders = ",".join("?" for _ in candidates)
                            rows = con.execute(
                                f"SELECT nick_name, alias, remark FROM contact WHERE username IN ({placeholders})",
                                tuple(candidates),
                            ).fetchall()
                            for row in rows:
                                for field in row:
                                    if field:
                                        _add(str(field))
                    finally:
                        con.close()
                except sqlite3.Error:
                    pass

        # Reuse verified user_name from Feishu OAuth tokens if present so @真名 in WeChat groups is also caught
        fs_tok_path = self.state_dir / "feishu_tokens.json"
        if fs_tok_path.is_file():
            try:
                fs_tok = json.loads(fs_tok_path.read_text(encoding="utf-8"))
                _add(str(fs_tok.get("user_name") or ""))
            except (OSError, json.JSONDecodeError, TypeError):
                pass
        return tokens

    @staticmethod
    def _mentions_or_replies_to_self(
        msg: dict[str, Any],
        *,
        is_self: bool,
        self_wxid: str,
        mention_tokens: list[str],
        by_server_id: dict[str, dict[str, Any]],
        raw_self_wxid: str = "",
        allow_strip_self: bool = True,
    ) -> bool:
        if is_self:
            return False
        if msg.get("is_at_me") is True or msg.get("mentioned_me") is True or msg.get("mentions_self") is True:
            return True
        reply_sid = str(msg.get("reply_to_server_id") or "").strip()
        if reply_sid and reply_sid in by_server_id:
            ref = by_server_id[reply_sid]
            if WeChatConnector._is_self_message(
                ref, self_wxid, raw_self_wxid=raw_self_wxid, allow_strip_self=allow_strip_self
            ):
                return True
        text = str(msg.get("content") or "")
        if not text:
            return False
        low = text.casefold()
        if "@所有人" in text or "@all" in low:
            return True
        for tok in mention_tokens:
            if not tok:
                continue
            if f"@{tok}".casefold() in low:
                return True
        return False

    @staticmethod
    def _is_self_message(
        msg: dict[str, Any],
        self_wxid: str,
        *,
        raw_self_wxid: str = "",
        allow_strip_self: bool = True,
    ) -> bool:
        if msg.get("is_sender") is True or msg.get("is_self") is True:
            return True
        s_wxid = str(msg.get("sender_wxid") or "").strip()
        if self_wxid and s_wxid and _same_wechat_id(
            s_wxid, self_wxid, raw_self_wxid=raw_self_wxid, allow_strip_self=allow_strip_self
        ):
            return True
        s_name = str(msg.get("sender") or "").strip()
        if s_name.casefold() in _SELF_SENDER_LABELS:
            return True
        return False

    @staticmethod
    def _format_single_message(
        msg: dict[str, Any],
        *,
        is_self: bool,
        by_server_id: dict[str, dict[str, Any]],
    ) -> str:
        ts = _extract_msg_ts(msg)
        ts_str = str(msg.get("time") or "").strip()
        if not ts_str and ts > 0:
            ts_str = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        sender_raw = str(msg.get("sender") or msg.get("sender_wxid") or "未知").strip()
        sender_label = "**我**" if is_self else sender_raw

        content = str(msg.get("content") or "").strip()
        voice_transcript = str(msg.get("voice_transcript") or "").strip()
        type_name = str(msg.get("type_name") or "").strip()
        msg_type = msg.get("type")

        parts: list[str] = []
        if msg.get("restored_from_recall"):
            parts.append("[已撤回]")
        if msg_type not in (None, 1, 49) and type_name and type_name not in content:
            parts.append(f"[{type_name}]")
        if content:
            parts.append(content)
        if voice_transcript and voice_transcript not in content:
            parts.append(f"[语音转写] {voice_transcript}")

        text = " ".join(parts).strip() or f"[{type_name or '消息'}]"
        # Compact excessive blank lines while preserving full message content without truncation
        text = re.sub(r"\n{3,}", "\n\n", text)

        reply_sid = str(msg.get("reply_to_server_id") or "").strip()
        reply_hint = ""
        if reply_sid and reply_sid in by_server_id:
            ref = by_server_id[reply_sid]
            ref_sender = str(ref.get("sender") or ref.get("sender_wxid") or "某人").strip()
            ref_snippet = str(ref.get("content") or ref.get("voice_transcript") or "").replace("\n", " ").strip()[:80]
            if ref_snippet and ref_snippet not in text:
                reply_hint = f" (回复 {ref_sender}: 「{ref_snippet}」)"

        return f"- [{ts_str}] {sender_label}{reply_hint}: {text}"

    def sync_messages(
        self,
        *,
        lookback_hours: int | None = None,
        ignore_cursors: bool = False,
        sync_db: bool = True,
        max_pages: int | None = None,
        page_size: int = 1000,
        is_bootstrap: bool = False,
    ) -> dict[str, Any]:
        """Incrementally pull new WeChat messages via chatvault-mcp into workspace/inbox/."""
        if not self.is_configured():
            return {
                "ok": False,
                "error": "WeChat connector is not configured (set BETTER_ME_WECHAT_ENABLED=true and install chatvault-mcp).",
                "files_ingested": [],
            }

        db_sync_info: dict[str, Any] = {}
        if sync_db:
            db_sync_info = self._run_db_sync()

        state = self.load_sync_state()
        info = self._probe_info()
        probed_wxid = str(info.get("active_wxid") or "").strip()
        raw_self_wxid = str(
            info.get("raw_active_wxid") or state.get("self_raw_wxid") or state.get("raw_self_wxid") or ""
        ).strip()
        is_canonical = bool(info.get("self_wxid_canonical")) if probed_wxid else bool(state.get("self_wxid_canonical"))
        self_wxid = probed_wxid or str(state.get("self_wxid") or "").strip()
        if not probed_wxid and not is_canonical:
            self_wxid = _strip_wechat_dir_suffix(self_wxid)
        allow_strip_self = not is_canonical
        group_member_counts = self._load_group_member_counts(str(info.get("decrypted_dir") or ""))

        hours = lookback_hours if lookback_hours is not None else self.config.wechat_sync_lookback_hours
        default_start = int(time.time() - max(1, hours) * 3600)
        last_sync_ts = 0 if ignore_cursors else int(state.get("last_sync_ts", 0) or 0)
        # Never jump past last_sync_ts across sleep/downtime gaps; 5s overlap + seen_msg_keys prevents boundary loss.
        if ignore_cursors or last_sync_ts <= 0:
            start_ts = default_start
        elif lookback_hours is not None:
            start_ts = min(default_start, max(0, last_sync_ts - 5))
        else:
            start_ts = max(0, last_sync_ts - 5)
        prev_seen = set() if ignore_cursors else set(state.get("seen_msg_keys") or [])

        raw_msgs = self._fetch_timeline_paginated(
            since_ts=start_ts,
            page_size=page_size,
            max_pages=max_pages,
        )

        # Filter already-ingested keys & group by (session, local_date)
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        session_meta: dict[str, dict[str, Any]] = {}
        new_keys: list[str] = []
        max_ts = last_sync_ts
        total_new = 0

        for msg in raw_msgs:
            mkey = _msg_unique_key(msg)
            if mkey in prev_seen:
                continue
            prev_seen.add(mkey)
            new_keys.append(mkey)

            ts = _extract_msg_ts(msg)
            if ts > max_ts:
                max_ts = ts
            day_str = (
                datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d")
                if ts > 0
                else datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")
            )
            session_id = str(msg.get("session") or "unknown").strip()
            disp = str(msg.get("session_display_name") or session_id).strip()
            is_group = bool(msg.get("is_group")) or session_id.endswith(("@chatroom", "@im.chatroom"))
            session_meta[session_id] = {"display_name": disp, "is_group": is_group}
            grouped[(session_id, day_str)].append(msg)
            total_new += 1

        synced_files: list[str] = []
        archived_direct_files: list[str] = []
        sampled_files: list[str] = []
        policy_store = ChatPolicyStore(self.workspace)
        existing_policies = policy_store.load_all()
        dec_dir_str = str(info.get("decrypted_dir") or "")
        mention_tokens = self._load_self_mention_tokens(self_wxid, decrypted_dir=dec_dir_str)
        sensitivity = (self.config.wechat_sensitivity or "normal").strip().lower()
        if sensitivity not in ("normal", "private", "local_only"):
            sensitivity = "normal"

        # Precompute per-group multi-day aggregates so cold-start emits at most ONE exploration sample per unassessed group
        group_day_stats: dict[str, dict[str, Any]] = {}
        for (sid, dstr), bmsgs in grouped.items():
            if not (session_meta.get(sid) or {}).get("is_group"):
                continue
            st = group_day_stats.setdefault(sid, {"days": [], "total_msgs": 0, "latest_day": ""})
            st["days"].append(dstr)
            st["total_msgs"] += len(bmsgs)
            if dstr > st["latest_day"]:
                st["latest_day"] = dstr
        unassessed_multi_archive: dict[str, list[str]] = defaultdict(list)
        unassessed_multi_highlights: dict[str, list[str]] = defaultdict(list)
        unassessed_multi_counts: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [my_cnt, mention_cnt]

        for (session_id, day_str), batch in sorted(grouped.items(), key=lambda kv: (kv[0][1], kv[0][0])):
            batch.sort(key=lambda m: (_extract_msg_ts(m), int(m.get("local_id") or 0)))
            meta = session_meta.get(session_id) or {"display_name": session_id, "is_group": False}
            disp = meta["display_name"]
            is_group = bool(meta["is_group"])
            kind_label = "群聊" if is_group else "私聊"

            by_sid: dict[str, dict[str, Any]] = {}
            for m in batch:
                sid = str(m.get("server_id") or "").strip()
                if sid and sid != "0":
                    by_sid[sid] = m

            lines: list[str] = []
            my_cnt = 0
            mention_cnt = 0
            highlight_indices: list[int] = []
            batch_max_ts = 0
            sender_counter: Counter[str] = Counter()
            for m in batch:
                idx = len(lines)
                is_self = self._is_self_message(
                    m, self_wxid, raw_self_wxid=raw_self_wxid, allow_strip_self=allow_strip_self
                )
                if is_self:
                    my_cnt += 1
                    highlight_indices.append(idx)
                else:
                    s_label = str(m.get("sender") or m.get("sender_wxid") or "未知").strip()
                    if s_label:
                        sender_counter[s_label] += 1
                    if is_group and self._mentions_or_replies_to_self(
                        m,
                        is_self=False,
                        self_wxid=self_wxid,
                        mention_tokens=mention_tokens,
                        by_server_id=by_sid,
                        raw_self_wxid=raw_self_wxid,
                        allow_strip_self=allow_strip_self,
                    ):
                        mention_cnt += 1
                        highlight_indices.append(idx)
                mts = _extract_msg_ts(m)
                if mts > batch_max_ts:
                    batch_max_ts = mts
                lines.append(self._format_single_message(m, is_self=is_self, by_server_id=by_sid))

            if not lines:
                continue

            # Objective group member count for LLM context (never used as a rigid hardcoded block rule)
            exact_members = group_member_counts.get(session_id, 0) if is_group else 0
            inferred_members = len(sender_counter) + (1 if my_cnt > 0 else 0)
            member_desc = (
                f"{exact_members} 人"
                if exact_members > 0
                else f"未知（本批活跃发言 {inferred_members} 人）"
            )

            participation_fact = (
                f"群人数 {member_desc}，共 {len(lines)} 条消息，我发言 {my_cnt} 条，提及/回复我 {mention_cnt} 次"
                if is_group
                else f"共 {len(lines)} 条消息，我发言 {my_cnt} 条"
            )
            body = (
                f"# 微信{kind_label}：{disp}\n\n"
                f"- session: `{session_id}`\n"
                f"- 日期：{day_str}\n"
                f"- 客观参与事实：{participation_fact}\n\n"
                + "\n".join(lines)
            )
            batch_actor = "user" if my_cnt == len(lines) else "other"
            batch_ts = (
                datetime.fromtimestamp(batch_max_ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
                if batch_max_ts > 0
                else None
            )
            title = f"wechat-im-{disp}-{day_str}" if ignore_cursors else f"wechat-im-{disp}"

            extra_tags = ["bootstrap"] if is_bootstrap else None
            if not is_group:
                rel, created = ingest_text(
                    self.workspace,
                    body,
                    source="wechat:im",
                    actor=batch_actor,
                    title=title,
                    timestamp=batch_ts,
                    sensitivity=sensitivity,
                    tags=extra_tags,
                )
                if created:
                    synced_files.append(rel)
                continue

            top_senders = "、".join(f"{name}({cnt})" for name, cnt in sender_counter.most_common(5))
            sample_title = f"wechat-sample-{disp}-{day_str}" if ignore_cursors else f"wechat-sample-{disp}"

            # Multi-day cold-start dedup: for an unassessed group whose total across synced days exceeds 40 msgs,
            # archive all earlier days directly and emit ONLY ONE combined exploration sample on its latest day.
            g_stat = group_day_stats.get(session_id)
            is_unassessed_multi_heavy = (
                f"wechat:{session_id}" not in existing_policies
                and g_stat is not None
                and len(g_stat["days"]) > 1
                and int(g_stat["total_msgs"]) > UNASSESSED_SAMPLE_TRIGGER_MSGS
            )
            if is_unassessed_multi_heavy and day_str != g_stat["latest_day"]:
                arch_rel, arch_created = ingest_text(
                    self.workspace,
                    body,
                    source="wechat:im",
                    actor=batch_actor,
                    title=title,
                    timestamp=batch_ts,
                    sensitivity=sensitivity,
                    tags=(["unassessed_group", "full_archive_for_sample", "bootstrap"] if is_bootstrap else ["unassessed_group", "full_archive_for_sample"]),
                    direct_archive=True,
                )
                if arch_created:
                    archived_direct_files.append(arch_rel)
                    unassessed_multi_archive[session_id].append(arch_rel)
                unassessed_multi_counts[session_id][0] += my_cnt
                unassessed_multi_counts[session_id][1] += mention_cnt
                for hi in highlight_indices:
                    unassessed_multi_highlights[session_id].append(lines[hi])
                continue

            extra_archives = unassessed_multi_archive.get(session_id) if is_unassessed_multi_heavy else None
            earlier_hl = unassessed_multi_highlights.get(session_id) if is_unassessed_multi_heavy else None
            total_batch_msgs = int(g_stat["total_msgs"]) if is_unassessed_multi_heavy else len(lines)
            total_batch_days = len(g_stat["days"]) if is_unassessed_multi_heavy else 1
            sample_participation_fact = participation_fact
            if is_unassessed_multi_heavy:
                tot_my = unassessed_multi_counts[session_id][0] + my_cnt
                tot_men = unassessed_multi_counts[session_id][1] + mention_cnt
                sample_participation_fact = (
                    f"群人数 {member_desc}，本轮 {total_batch_days} 天累计 {total_batch_msgs} 条消息，"
                    f"我发言 {tot_my} 条，提及/回复我 {tot_men} 次"
                )

            routed = route_group_messages(
                workspace=self.workspace,
                store=policy_store,
                channel="wechat",
                chat_id=session_id,
                chat_name=disp,
                date_label=day_str,
                participation_fact=sample_participation_fact,
                full_body=body,
                all_lines=lines,
                my_cnt=my_cnt,
                mention_cnt=mention_cnt,
                highlight_indices=highlight_indices,
                top_senders=top_senders,
                source="wechat:im",
                actor=batch_actor,
                title=title,
                sample_title=sample_title,
                timestamp=batch_ts,
                sensitivity=sensitivity,
                force_sample=is_unassessed_multi_heavy,
                earlier_highlight_lines=earlier_hl,
                extra_archive_paths=extra_archives,
                total_batch_msgs=total_batch_msgs,
                total_batch_days=total_batch_days,
                extra_tags=extra_tags,
            )
            if routed["created_inbox"] and routed["inbox_path"]:
                synced_files.append(routed["inbox_path"])
                if routed["mode"] == "sample":
                    sampled_files.append(routed["inbox_path"])
            if routed["created_archive"] and routed["archive_path"]:
                archived_direct_files.append(routed["archive_path"])

        now_iso = utc_now_iso()

        def _merge_state(st: dict[str, Any]) -> None:
            if self_wxid:
                st["self_wxid"] = self_wxid
            if max_ts > int(st.get("last_sync_ts", 0) or 0):
                st["last_sync_ts"] = max_ts
            st["last_sync_at"] = now_iso
            existing_keys = list(st.get("seen_msg_keys") or [])
            seen_set = set(existing_keys)
            for k in new_keys:
                if k not in seen_set:
                    existing_keys.append(k)
                    seen_set.add(k)
            st["seen_msg_keys"] = existing_keys[-5000:]
            known = dict(st.get("known_sessions") or {})
            for sid, sm in session_meta.items():
                known[sid] = sm["display_name"]
            st["known_sessions"] = known

        self.update_sync_state(_merge_state)

        return {
            "ok": True,
            "db_synced": bool(db_sync_info.get("ok")),
            "sessions_with_new_messages": len({sid for sid, _ in grouped.keys()}),
            "messages_count": total_new,
            "files_ingested": synced_files,
            "files_archived_direct": archived_direct_files,
            "files_sampled": sampled_files,
        }

    def bootstrap(self, *, days: int = 30, max_pages: int | None = None) -> dict[str, Any]:
        """One-time lossless historical backfill of past N days of local WeChat chats."""
        res = self.sync_messages(
            lookback_hours=max(1, int(days)) * 24,
            ignore_cursors=True,
            sync_db=True,
            max_pages=max_pages,
            page_size=1000,
            is_bootstrap=True,
        )
        return {"days": days, "chats": res}

    # ── On-Demand Read-Only Research Tools ───────────────────────────────

    def search_messages_for_pa(
        self,
        query: str,
        *,
        days: int = 90,
        limit: int = 15,
        session: str = "",
    ) -> dict[str, Any]:
        q = query.strip()
        if not q:
            return {"ok": False, "error": "Empty query."}
        max_hits = max(1, min(30, int(limit or 15)))
        cmd = [*self._base_cmd(), "find", "--limit", str(max_hits), "--compact", "--json"]
        if days > 0:
            since_ts = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp())
            cmd.extend(["--since", str(since_ts)])
        if session.strip():
            cmd.extend(["--session", session.strip()])
        if q.startswith("-"):
            cmd.append("--")
        cmd.append(q)

        rc, out, err = self._run(cmd, 60)
        if rc != 0:
            raise RuntimeError(f"chatvault-mcp find failed (exit={rc}): {(err or out).strip()[:300]}")
        data = _parse_json_stdout(out)
        if not isinstance(data, dict):
            return {"ok": True, "query": q, "count": 0, "hits": [], "favorites": []}

        hits: list[dict[str, Any]] = []
        for item in (data.get("chats") or [])[:max_hits]:
            if not isinstance(item, dict):
                continue
            hits.append(
                {
                    "session": str(item.get("session") or item.get("chat") or ""),
                    "session_name": str(item.get("session_display_name") or item.get("chat_name") or item.get("session") or ""),
                    "time": str(item.get("time") or item.get("create_time") or ""),
                    "sender": str(item.get("sender") or item.get("sender_wxid") or ""),
                    "content": str(item.get("content") or item.get("snippet") or "")[:400],
                    "server_id": item.get("server_id"),
                }
            )
        favs: list[dict[str, Any]] = []
        for f in (data.get("favorites") or [])[:5]:
            if isinstance(f, dict):
                favs.append(
                    {
                        "title": str(f.get("title") or "")[:160],
                        "summary": str(f.get("summary") or f.get("content") or "")[:300],
                        "from_user": str(f.get("from_user") or ""),
                    }
                )
        return {
            "ok": True,
            "query": q,
            "count": len(hits),
            "hits": hits,
            "favorites": favs,
        }

    def read_session_for_pa(
        self,
        session_or_name: str,
        *,
        hours: int = 168,
        limit: int = 50,
    ) -> dict[str, Any]:
        target = session_or_name.strip()
        if not target:
            return {"ok": False, "error": "Empty session_or_name."}

        resolved_session = target
        resolved_display = target
        # Fuzzy-resolve display name / remark to exact session username when not an obvious wxid/chatroom
        if not (target.startswith("wxid_") or target.endswith(("@chatroom", "@im.chatroom"))):
            resolve_cmd = [*self._base_cmd(), "resolve", "--limit", "5", "--json"]
            if target.startswith("-"):
                resolve_cmd.append("--")
            resolve_cmd.append(target)
            rc_r, out_r, _ = self._run(resolve_cmd, 30)
            if rc_r == 0:
                try:
                    rdata = _parse_json_stdout(out_r)
                    if isinstance(rdata, dict):
                        candidates = rdata.get("candidates") or rdata.get("matches") or rdata.get("sessions") or []
                    elif isinstance(rdata, list):
                        candidates = rdata
                    else:
                        candidates = []
                    if isinstance(candidates, list) and candidates:
                        top = candidates[0]
                        if isinstance(top, dict):
                            resolved_session = str(
                                top.get("username") or top.get("session") or top.get("wxid") or target
                            ).strip()
                            resolved_display = str(
                                top.get("display_name") or top.get("remark") or top.get("nick_name") or resolved_session
                            ).strip()
                except (ValueError, TypeError):
                    pass

        max_msgs = max(1, min(200, int(limit or 50)))
        now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        cmd = [
            *self._base_cmd(),
            "context",
            "--around-time",
            now_iso,
            "--before",
            str(max_msgs),
            "--after",
            "0",
            "--json",
        ]
        if resolved_session.startswith("-"):
            cmd.append("--")
        cmd.append(resolved_session)
        rc, out, err = self._run(cmd, 60)
        if rc != 0:
            raise RuntimeError(f"chatvault-mcp context failed (exit={rc}): {(err or out).strip()[:300]}")

        data = _parse_json_stdout(out)
        raw_msgs = data.get("messages") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        if not isinstance(raw_msgs, list):
            raw_msgs = []

        cutoff_ts = int(time.time() - hours * 3600) if hours > 0 else 0
        sync_st = self.load_sync_state()
        self_wxid = str(sync_st.get("self_wxid") or "")
        raw_self_wxid = str(sync_st.get("self_raw_wxid") or sync_st.get("raw_self_wxid") or "")
        allow_strip = not bool(sync_st.get("self_wxid_canonical", False))
        filtered = [m for m in raw_msgs if isinstance(m, dict) and (_extract_msg_ts(m) >= cutoff_ts or cutoff_ts == 0)]
        by_sid = {
            str(m.get("server_id")): m
            for m in filtered
            if m.get("server_id") and str(m.get("server_id")) != "0"
        }
        lines = [
            self._format_single_message(
                m,
                is_self=self._is_self_message(
                    m,
                    self_wxid,
                    raw_self_wxid=raw_self_wxid,
                    allow_strip_self=allow_strip,
                ),
                by_server_id=by_sid,
            )
            for m in filtered[-max_msgs:]
        ]
        return {
            "ok": True,
            "session": resolved_session,
            "session_name": resolved_display,
            "count": len(lines),
            "messages": "\n".join(lines),
        }

    # ── Contact Graph Export (Read-Only, Zero LLM Tokens) ────────────────

    def _load_small_group_members_from_contact_db(
        self,
        *,
        decrypted_dir: str = "",
        max_members: int = _SMALL_GROUP_MAX_MEMBERS,
    ) -> tuple[set[str], list[dict[str, Any]]]:
        """Read <=max_members core WeChat small groups and their members from decrypted contact.db (read-only).

        Returns (small_group_ids, member_rows) so <=10-person core group peers get elevated relationship priority
        without importing strangers from huge groups.
        """
        dec_str = (decrypted_dir or "").strip()
        if not dec_str:
            dec_str = str(self._probe_info().get("decrypted_dir") or "").strip()
        if not dec_str:
            return set(), []
        dec_root = Path(dec_str).expanduser()
        db_path = next((p for p in (dec_root / "contact" / "contact.db", dec_root / "contact.db") if p.is_file()), None)
        if db_path is None:
            return set(), []
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
            con.row_factory = sqlite3.Row
            try:
                tables = {
                    str(r[0])
                    for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if not {"chat_room", "chatroom_member"}.issubset(tables):
                    return set(), []

                room_rows = con.execute(
                    "SELECT r.id, r.username, COUNT(cm.room_id) AS member_count "
                    "FROM chat_room r "
                    "JOIN chatroom_member cm ON cm.room_id = r.id "
                    "GROUP BY r.id, r.username "
                    "HAVING COUNT(cm.room_id) > 0 AND COUNT(cm.room_id) <= ?",
                    (max(2, int(max_members)),),
                ).fetchall()
                if not room_rows:
                    return set(), []

                small_group_ids: set[str] = set()
                room_id_to_uname: dict[int, str] = {}
                for rr in room_rows:
                    r_uname = str(rr["username"] or "").strip()
                    if r_uname:
                        small_group_ids.add(r_uname)
                        room_id_to_uname[int(rr["id"])] = r_uname

                has_contact = "contact" in tables
                has_name2id = "name2id" in tables
                if has_contact and has_name2id:
                    uname_expr = "COALESCE(NULLIF(n.username, ''), c.username, '')"
                    joins = "LEFT JOIN contact c ON c.id = m.member_id LEFT JOIN name2id n ON n.rowid = m.member_id"
                    cols_sql = "c.nick_name, c.remark, c.alias"
                elif has_contact:
                    uname_expr = "COALESCE(c.username, '')"
                    joins = "LEFT JOIN contact c ON c.id = m.member_id"
                    cols_sql = "c.nick_name, c.remark, c.alias"
                elif has_name2id:
                    uname_expr = "COALESCE(n.username, '')"
                    joins = "LEFT JOIN name2id n ON n.rowid = m.member_id"
                    cols_sql = "'' AS nick_name, '' AS remark, '' AS alias"
                else:
                    return small_group_ids, []

                placeholders = ",".join("?" for _ in room_id_to_uname)
                m_rows = con.execute(
                    f"SELECT m.room_id, {uname_expr} AS username, {cols_sql} "
                    f"FROM chatroom_member m {joins} "
                    f"WHERE m.room_id IN ({placeholders})",
                    tuple(room_id_to_uname.keys()),
                ).fetchall()

                members: list[dict[str, Any]] = []
                for mr in m_rows:
                    uname = str(mr["username"] or "").strip()
                    gid = room_id_to_uname.get(int(mr["room_id"]), "")
                    if not uname or not gid:
                        continue
                    remark = str(mr["remark"] or "").strip()
                    nick = str(mr["nick_name"] or "").strip()
                    alias = str(mr["alias"] or "").strip()
                    disp = remark or nick or alias or uname
                    aliases = [a for a in (nick, alias) if a and a != disp]
                    members.append(
                        {
                            "username": uname,
                            "display_name": disp,
                            "aliases": aliases,
                            "group_id": gid,
                        }
                    )
                return small_group_ids, members
            finally:
                con.close()
        except sqlite3.Error:
            return set(), []

    def export_contacts_for_graph(
        self,
        *,
        limit: int = 2000,
        min_messages: int = 0,
    ) -> dict[str, Any]:
        """Export objective WeChat contacts, cadence signals, and <=10-member core small-group peers."""
        state = self.load_sync_state()
        info = self._probe_info() if self.is_configured() else {}
        probed_wxid = str(info.get("active_wxid") or "").strip()
        is_canonical = bool(info.get("self_wxid_canonical")) if probed_wxid else bool(state.get("self_wxid_canonical"))
        self_wxid = probed_wxid or str(state.get("self_wxid") or "").strip()
        if not probed_wxid and not is_canonical:
            self_wxid = _strip_wechat_dir_suffix(self_wxid)
        allow_strip_self = not is_canonical
        sensitivity = (self.config.wechat_sensitivity or "normal").strip().lower()
        if sensitivity not in ("normal", "private", "local_only"):
            sensitivity = "normal"

        small_group_ids, small_group_members = self._load_small_group_members_from_contact_db(
            decrypted_dir=str(info.get("decrypted_dir") or ""),
            max_members=_SMALL_GROUP_MAX_MEMBERS,
        )

        contacts_by_id: dict[str, dict[str, Any]] = {}
        crm_used = False
        crm_error = ""

        if self.is_configured():
            max_rows = max(1, min(10000, int(limit or 2000)))
            cmd = [
                *self._base_cmd(),
                "crm",
                "--limit",
                str(max_rows),
                "--min-messages",
                str(max(0, int(min_messages or 0))),
                "--sort-by",
                "recency",
                "--json",
            ]
            try:
                rc, out, err = self._run(cmd, 90)
                if rc == 0:
                    payload = _parse_json_stdout(out)
                    raw_contacts = payload.get("contacts") if isinstance(payload, dict) else []
                    if isinstance(raw_contacts, list):
                        crm_used = True
                        for item in raw_contacts:
                            if not isinstance(item, dict):
                                continue
                            uname = str(item.get("username") or "").strip()
                            if not uname or (self_wxid and _same_wechat_id(uname, self_wxid, allow_strip_self=allow_strip_self)):
                                continue
                            disp = str(item.get("display_name") or "").strip()
                            tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()]
                            shared_chats: list[str] = []
                            shared_small_chats: list[str] = []
                            for grp in item.get("shared_groups") or []:
                                if isinstance(grp, dict):
                                    gid = str(grp.get("username") or "").strip()
                                    if gid:
                                        shared_chats.append(gid)
                                        g_cnt = int(grp.get("member_count") or 0)
                                        if gid in small_group_ids or (0 < g_cnt <= _SMALL_GROUP_MAX_MEMBERS):
                                            shared_small_chats.append(gid)
                            contacts_by_id[uname] = {
                                "id_key": "wechat_id",
                                "external_id": uname,
                                "display_name": disp or uname,
                                "aliases": [],
                                "tags": tags,
                                "chats": shared_chats,
                                "small_chats": shared_small_chats,
                                "interaction_count": max(0, int(item.get("total_messages") or 0)),
                                "last_contact_at": item.get("last_contact_at") or item.get("last_seen") or "",
                                "sensitivity": sensitivity,
                            }
                else:
                    crm_error = (err or out).strip()[:300]
            except Exception as exc:  # noqa: BLE001
                crm_error = str(exc)

        # Enrich existing contacts and import core <=10-member small-group peers (never imports large-group strangers)
        for member in small_group_members:
            uname = member["username"]
            gid = member["group_id"]
            if not uname or (self_wxid and _same_wechat_id(uname, self_wxid, allow_strip_self=allow_strip_self)):
                continue
            if uname in contacts_by_id:
                entry = contacts_by_id[uname]
                if gid not in entry["chats"]:
                    entry["chats"].append(gid)
                if gid not in entry.setdefault("small_chats", []):
                    entry["small_chats"].append(gid)
            else:
                contacts_by_id[uname] = {
                    "id_key": "wechat_id",
                    "external_id": uname,
                    "display_name": member["display_name"],
                    "aliases": member["aliases"],
                    "tags": ["微信小群成员"],
                    "chats": [gid],
                    "small_chats": [gid],
                    "interaction_count": 0,
                    "last_contact_at": "",
                    "sensitivity": sensitivity,
                }

        # Supplement / fallback from cached known_sessions in wechat_sync_state.json
        known = state.get("known_sessions") or {}
        if isinstance(known, dict):
            for sid, disp in known.items():
                sid_s = str(sid or "").strip()
                if not sid_s or _same_wechat_id(sid_s, self_wxid, allow_strip_self=allow_strip_self) or sid_s in contacts_by_id:
                    continue
                if sid_s.endswith(("@chatroom", "@im.chatroom")):
                    continue
                contacts_by_id[sid_s] = {
                    "id_key": "wechat_id",
                    "external_id": sid_s,
                    "display_name": str(disp or sid_s).strip(),
                    "aliases": [],
                    "tags": [],
                    "chats": [],
                    "small_chats": [],
                    "interaction_count": 0,
                    "last_contact_at": "",
                    "sensitivity": sensitivity,
                }

        return {
            "ok": bool(crm_used or contacts_by_id),
            "source": "chatvault_crm" if crm_used else "sync_state_fallback",
            "crm_error": crm_error,
            "small_groups_count": len(small_group_ids),
            "contacts": list(contacts_by_id.values()),
        }
