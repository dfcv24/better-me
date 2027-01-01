"""Cross-platform desktop coding-agent log collector (Antigravity / Codex / Claude Code).

Strips ~95% machine noise (file dumps, grep walls, terminal logs, reasoning traces),
aggregates sessions across an idle window with lid-close-safe SQLite draft persistence,
enforces per-project privacy policies (ignore / local_only / normal), and redacts secrets off-device.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any

from better_me_edge.config import EdgeConfig
from better_me_edge.queue import EdgeStore
from better_me_protocol.redact import redact_secrets


_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_MAX_ASSISTANT_ENTRY_CHARS = 1600
_MAX_USER_ENTRY_CHARS = 2400
_FLUSH_MAX_USER_TURNS = 20
_FLUSH_MAX_DRAFT_CHARS = 40_000


def _file_identity(st: os.stat_result) -> str:
    ino = getattr(st, "st_ino", 0)
    dev = getattr(st, "st_dev", 0)
    if ino:
        return f"{dev}:{ino}"
    # Avoid st_size here — size changes on every append and would falsely trigger rotation
    return f"ct:{int(getattr(st, 'st_ctime', 0))}"


def _compact_text(text: str, *, max_chars: int) -> str:
    # Always redact secrets BEFORE truncating so PEM footers / long keys spanning cuts never leak
    clean, _ = redact_secrets((text or "").strip())
    if len(clean) <= max_chars:
        return clean
    head = int(max_chars * 0.65)
    tail = max_chars - head - 30
    omitted = len(clean) - head - max(0, tail)
    if tail > 80:
        return f"{clean[:head].rstrip()}\n...（已省略约 {omitted} 字过程文本）...\n{clean[-tail:].lstrip()}"
    return f"{clean[:max_chars].rstrip()}...（截断，共 {len(clean)} 字）"


def _summarize_tool_call(name: str, args: Any) -> tuple[str, str]:
    """Return (short_action_label, inferred_path_hint)."""
    tool = (name or "").strip()
    if not tool:
        return "", ""
    if not isinstance(args, dict):
        return tool, ""
    for key in ("Path", "path", "file_path", "target_file", "AbsolutePath", "Cwd", "cwd", "directory"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            p = val.strip()
            base = Path(p).name or p
            return f"{tool}({base})", p
    if tool in ("run_command", "bash", "shell", "exec_command"):
        summary = str(args.get("toolSummary") or args.get("description") or "").strip()
        if summary:
            return f"{tool}({summary[:60]})", ""
        cmd = str(args.get("CommandLine") or args.get("command") or args.get("cmd") or "").strip()
        if cmd:
            return f"{tool}({cmd.splitlines()[0][:50]})", ""
    return tool, ""


def _infer_project_root_from_path(raw_path: str) -> str:
    """Walk up from a touched file path to find nearest .git repo root (or parent directory)."""
    if not raw_path:
        return ""
    try:
        p = Path(raw_path).expanduser()
        if not p.is_absolute():
            return ""
        cur = p if p.is_dir() else p.parent
        for candidate in (cur, *cur.parents):
            if (candidate / ".git").exists():
                return str(candidate)
            if candidate == candidate.parent or len(candidate.parts) <= 2:
                break
        return str(cur)
    except OSError:
        return ""


_ANTIGRAVITY_NON_USER_SOURCES = {"SYSTEM", "AGENT", "SUBAGENT", "INTERNAL"}


def _extract_antigravity_line(obj: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Parse one line of Antigravity transcript.jsonl into a compact entry + optional project path hint."""
    step_type = str(obj.get("type") or "").strip().upper()
    ts = str(obj.get("created_at") or "").strip()
    if step_type == "USER_INPUT":
        src = str(obj.get("source") or "").strip().upper()
        if src in _ANTIGRAVITY_NON_USER_SOURCES:
            return None, ""
        raw = str(obj.get("content") or "").strip()
        m = _USER_REQUEST_RE.search(raw)
        if m:
            raw = m.group(1).strip()
        if not raw:
            return None, ""
        return {"role": "user", "ts": ts, "text": _compact_text(raw, max_chars=_MAX_USER_ENTRY_CHARS)}, ""

    if step_type == "PLANNER_RESPONSE":
        # Strip `thinking` completely; keep user-facing conclusion + compact tool call names
        content = str(obj.get("content") or "").strip()
        actions: list[str] = []
        path_hint = ""
        for tc in obj.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            label, hint = _summarize_tool_call(str(tc.get("name") or ""), tc.get("args"))
            if label and label not in actions:
                actions.append(label)
            if hint and not path_hint:
                path_hint = _infer_project_root_from_path(hint)
        if not content and not actions:
            return None, path_hint
        entry: dict[str, Any] = {"role": "assistant", "ts": ts}
        if content:
            entry["text"] = _compact_text(content, max_chars=_MAX_ASSISTANT_ENTRY_CHARS)
        if actions:
            entry["actions"] = actions[:12]
        return entry, path_hint

    # Drop GENERIC tool outputs (file dumps, grep results, terminal logs)
    return None, ""


def _extract_codex_line(obj: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Parse one line of ~/.codex/sessions/YYYY/MM/DD/*.jsonl."""
    rec_type = str(obj.get("type") or "").strip().lower()
    ts = str(obj.get("timestamp") or obj.get("created_at") or "").strip()
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj

    if rec_type == "session_meta":
        cwd = str(payload.get("cwd") or "").strip()
        return None, _infer_project_root_from_path(cwd) or cwd

    if rec_type == "event_msg":
        ev_type = str(payload.get("type") or "").strip().lower()
        msg = str(payload.get("message") or payload.get("text") or "").strip()
        if ev_type == "user_message" and msg:
            return {"role": "user", "ts": ts, "text": _compact_text(msg, max_chars=_MAX_USER_ENTRY_CHARS)}, ""
        if ev_type == "agent_message" and msg:
            return {"role": "assistant", "ts": ts, "text": _compact_text(msg, max_chars=_MAX_ASSISTANT_ENTRY_CHARS)}, ""
        return None, ""

    if rec_type == "response_item":
        p_type = str(payload.get("type") or "").strip().lower()
        if p_type == "message":
            role = str(payload.get("role") or "").strip().lower()
            if role not in ("user", "assistant"):
                return None, ""
            parts: list[str] = []
            content = payload.get("content")
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and blk.get("type") in ("input_text", "output_text", "text"):
                        txt = str(blk.get("text") or "").strip()
                        if txt:
                            parts.append(txt)
            joined = "\n".join(parts).strip()
            if not joined:
                return None, ""
            limit = _MAX_USER_ENTRY_CHARS if role == "user" else _MAX_ASSISTANT_ENTRY_CHARS
            return {"role": role, "ts": ts, "text": _compact_text(joined, max_chars=limit)}, ""
        if p_type == "function_call":
            name = str(payload.get("name") or "").strip()
            args_raw = payload.get("arguments")
            args_obj: Any = {}
            if isinstance(args_raw, str):
                try:
                    args_obj = json.loads(args_raw)
                except json.JSONDecodeError:
                    args_obj = {}
            elif isinstance(args_raw, dict):
                args_obj = args_raw
            label, hint = _summarize_tool_call(name, args_obj)
            if label:
                return {"role": "assistant", "ts": ts, "actions": [label]}, _infer_project_root_from_path(hint)
    return None, ""


def _extract_claude_code_line(obj: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Parse one line of ~/.claude/projects/*/*.jsonl."""
    rec_type = str(obj.get("type") or "").strip().lower()
    ts = str(obj.get("timestamp") or "").strip()
    cwd = str(obj.get("cwd") or "").strip()
    path_hint = _infer_project_root_from_path(cwd) or cwd

    if rec_type not in ("user", "assistant"):
        return None, path_hint

    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
    content = msg.get("content") if msg else obj.get("content")

    texts: list[str] = []
    actions: list[str] = []
    if isinstance(content, str):
        if content.strip():
            texts.append(content.strip())
    elif isinstance(content, list):
        for blk in content:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "").strip().lower()
            if btype == "text":
                t = str(blk.get("text") or "").strip()
                if t:
                    texts.append(t)
            elif btype == "tool_use" and rec_type == "assistant":
                label, hint = _summarize_tool_call(str(blk.get("name") or ""), blk.get("input"))
                if label:
                    actions.append(label)
                if hint and not path_hint:
                    path_hint = _infer_project_root_from_path(hint)
            # Explicitly drop tool_result and thinking blocks

    joined = "\n".join(texts).strip()
    if not joined and not actions:
        return None, path_hint
    entry: dict[str, Any] = {"role": rec_type, "ts": ts}
    if joined:
        limit = _MAX_USER_ENTRY_CHARS if rec_type == "user" else _MAX_ASSISTANT_ENTRY_CHARS
        entry["text"] = _compact_text(joined, max_chars=limit)
    if actions:
        entry["actions"] = actions[:12]
    return entry, path_hint


_TOOL_DISPLAY = {
    "antigravity": "Antigravity",
    "codex": "Codex",
    "claude_code": "Claude Code",
}


class AgentLogsCollector:
    """Incrementally scans Antigravity, Codex, and Claude Code JSONL transcripts into Brain events."""

    def __init__(
        self,
        config: EdgeConfig,
        store: EdgeStore,
        *,
        antigravity_root: Path | None = None,
        codex_root: Path | None = None,
        claude_root: Path | None = None,
    ) -> None:
        self.config = config
        self.store = store
        home = Path.home()
        self.antigravity_root = antigravity_root if antigravity_root is not None else (home / ".gemini" / "antigravity" / "brain")
        self.codex_root = codex_root if codex_root is not None else (home / ".codex" / "sessions")
        self.claude_root = claude_root if claude_root is not None else (home / ".claude" / "projects")

    def discover_files(self) -> list[tuple[str, str, Path]]:
        """Return list of (tool_name, session_id, transcript_path)."""
        found: list[tuple[str, str, Path]] = []
        if self.antigravity_root.is_dir():
            for conv_dir in sorted(self.antigravity_root.iterdir()):
                if not conv_dir.is_dir():
                    continue
                tp = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
                if tp.is_file():
                    found.append(("antigravity", conv_dir.name, tp))
        if self.codex_root.is_dir():
            for jp in sorted(self.codex_root.rglob("*.jsonl")):
                if jp.is_file():
                    found.append(("codex", jp.stem, jp))
        if self.claude_root.is_dir():
            for jp in sorted(self.claude_root.rglob("*.jsonl")):
                if jp.is_file():
                    found.append(("claude_code", jp.stem, jp))
        return found

    def status(self) -> dict[str, Any]:
        files = self.discover_files()
        by_tool: dict[str, int] = {"antigravity": 0, "codex": 0, "claude_code": 0}
        for tool, _, _ in files:
            by_tool[tool] = by_tool.get(tool, 0) + 1
        return {
            "enabled": self.config.enable_agent_logs,
            "detected_sessions": by_tool,
            "total_sessions": len(files),
        }

    def _parse_line(self, tool_name: str, obj: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        if tool_name == "antigravity":
            return _extract_antigravity_line(obj)
        if tool_name == "codex":
            return _extract_codex_line(obj)
        if tool_name == "claude_code":
            return _extract_claude_code_line(obj)
        return None, ""

    def _render_slice_markdown(
        self,
        *,
        tool_name: str,
        session_id: str,
        project_path: str,
        entries: list[dict[str, Any]],
    ) -> tuple[str, str, list[str]]:
        tool_label = _TOOL_DISPLAY.get(tool_name, tool_name)
        proj_name = Path(project_path).name if project_path else ""
        all_actions: list[str] = []
        lines: list[str] = [
            f"# {tool_label} 工作会话精华" + (f"（{proj_name}）" if proj_name else ""),
            "",
            f"- 工具：{tool_label}",
            f"- 会话 ID：`{session_id}`",
        ]
        if project_path:
            lines.append(f"- 关联项目：`{proj_name}` (`{project_path}`)")
        lines.append("")

        user_title_hint = ""
        for entry in entries:
            role = entry.get("role")
            ts = str(entry.get("ts") or "")
            ts_short = ts[11:16] if len(ts) >= 16 and ts[10] in ("T", " ") else ts[:16]
            ts_tag = f" [{ts_short}]" if ts_short else ""
            text = str(entry.get("text") or "").strip()
            actions = [str(a) for a in (entry.get("actions") or []) if a]
            for act in actions:
                if act not in all_actions:
                    all_actions.append(act)

            if role == "user" and text:
                if not user_title_hint:
                    redacted_user_line, _ = redact_secrets(" ".join(text.splitlines()).strip())
                    user_title_hint = redacted_user_line[:50]
                lines.append(f"### 【我】{ts_tag}")
                lines.append(text)
                lines.append("")
            elif role == "assistant":
                if text:
                    lines.append(f"### 【{tool_label}】{ts_tag}")
                    lines.append(text)
                    lines.append("")
                elif actions:
                    lines.append(f"- [{tool_label} 执行动作{ts_tag}] {', '.join(actions)}")

        if all_actions:
            lines.append("## 本切片主要操作摘要")
            lines.append("- " + ", ".join(all_actions[:25]))

        raw_md = "\n".join(lines).strip()
        redacted_md, _ = redact_secrets(raw_md)
        title_prefix = f"{proj_name}: " if proj_name else ""
        title = f"{title_prefix}{user_title_hint or f'{tool_label} 会话'}"[:120]
        redacted_title, _ = redact_secrets(title)
        redacted_actions = [redact_secrets(a)[0] for a in all_actions[:25]]
        return redacted_md, redacted_title, redacted_actions

    def _pick_stricter_project_path(self, current: str, candidate: str) -> str:
        """Apply strictest-policy-wins (ignore > local_only > normal) across all paths seen in a session."""
        if not candidate:
            return current
        if not current:
            return candidate
        rank = {"normal": 0, "local_only": 1, "ignore": 2}
        cur_rank = rank.get(self.config.resolve_project_policy(current), 0)
        cand_rank = rank.get(self.config.resolve_project_policy(candidate), 0)
        return candidate if cand_rank > cur_rank else current

    def _should_flush_draft(self, draft: dict[str, Any], *, now_ts: float, flush_all: bool) -> bool:
        if flush_all:
            return True
        if (now_ts - float(draft["last_activity_ts"])) >= self.config.agent_idle_flush_seconds:
            return True
        entries = draft.get("entries") or []
        user_turns = sum(1 for e in entries if e.get("role") == "user" and e.get("text"))
        if user_turns >= _FLUSH_MAX_USER_TURNS:
            return True
        total_chars = sum(len(str(e.get("text") or "")) for e in entries)
        return total_chars >= _FLUSH_MAX_DRAFT_CHARS

    def collect(self, *, now_ts: float | None = None, flush_all: bool = False) -> dict[str, int]:
        """Scan agent transcripts incrementally, update SQLite drafts, and flush idle/full slices to outbox."""
        if not self.config.enable_agent_logs:
            return {"scanned_files": 0, "flushed_events": 0, "ignored_drafts": 0}

        now = time.time() if now_ts is None else float(now_ts)
        files = self.discover_files()
        scanned = 0

        for tool_name, session_id, path in files:
            try:
                st = path.stat()
            except OSError:
                continue
            file_path_str = str(path.resolve())
            fid = _file_identity(st)
            size = st.st_size
            mtime = st.st_mtime

            cur_fid, committed_offset, _ = self.store.get_file_cursor(file_path_str)
            path_sig = hashlib.sha256(file_path_str.encode("utf-8")).hexdigest()[:8]
            draft_key = f"{tool_name}:{session_id}:{path_sig}"
            draft = self.store.get_draft(draft_key)
            proj_kv_key = f"agent_project:{file_path_str}"
            user_seen_kv_key = f"agent_has_user:{file_path_str}"

            # Handle file rotation or truncation (including truncation below draft.pending_offset)
            draft_pending_offset = int(draft.get("pending_offset") or 0) if draft is not None else 0
            rotated_or_truncated = False
            if cur_fid and cur_fid != fid:
                rotated_or_truncated = True
            elif size < committed_offset:
                rotated_or_truncated = True
            elif draft is not None and (draft.get("file_id") != fid or size < draft_pending_offset):
                rotated_or_truncated = True

            if rotated_or_truncated:
                committed_offset = 0
                if draft is not None:
                    self.store.delete_draft(draft_key)
                    draft = None
                # Reset persisted cursor even when size == 0 so subsequent in-place rewrites never skip bytes
                self.store.set_file_cursor(file_path_str, file_id=fid, byte_offset=0, mtime=mtime)
                self.store.set_kv(proj_kv_key, "")
                self.store.set_kv(user_seen_kv_key, "")

            read_offset = committed_offset
            entries: list[dict[str, Any]] = []
            project_path = self.store.get_kv(proj_kv_key, "")
            last_activity = mtime
            if draft is not None and draft.get("file_id") == fid and int(draft.get("pending_offset") or 0) >= committed_offset:
                read_offset = int(draft["pending_offset"])
                entries = list(draft.get("entries") or [])
                project_path = self._pick_stricter_project_path(project_path, str(draft.get("project_path") or ""))
                last_activity = float(draft.get("last_activity_ts") or mtime)

            has_user_input = (
                self.store.get_kv(user_seen_kv_key, "") == "1"
                or any(e.get("role") == "user" for e in entries)
            )

            if size <= read_offset:
                continue

            scanned += 1
            new_offset = read_offset
            new_entries: list[dict[str, Any]] = []
            cur_user_turns = sum(1 for e in entries if e.get("role") == "user" and e.get("text"))
            cur_chars = sum(len(str(e.get("text") or "")) for e in entries)
            try:
                with path.open("rb") as fh:
                    fh.seek(read_offset)
                    while True:
                        raw_line = fh.readline()
                        if not raw_line:
                            break
                        if not raw_line.endswith(b"\n"):
                            # Partial line still being written; wait for next tick
                            break
                        new_offset = fh.tell()
                        line_str = raw_line.decode("utf-8", errors="replace").strip()
                        if not line_str:
                            continue
                        try:
                            obj = json.loads(line_str)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(obj, dict):
                            continue
                        entry, hint = self._parse_line(tool_name, obj)
                        if entry is not None and entry.get("role") == "user":
                            has_user_input = True
                        # Skip Antigravity subagent/system-only sessions that never contain a USER_INPUT
                        if tool_name == "antigravity" and not has_user_input:
                            continue
                        if hint:
                            project_path = self._pick_stricter_project_path(project_path, hint)
                        if entry is not None:
                            new_entries.append(entry)
                            if entry.get("role") == "user" and entry.get("text"):
                                cur_user_turns += 1
                            cur_chars += len(str(entry.get("text") or ""))
                            # Split large existing transcripts cleanly to avoid HTTP 413 dead-lettering
                            if cur_user_turns >= _FLUSH_MAX_USER_TURNS or cur_chars >= _FLUSH_MAX_DRAFT_CHARS:
                                break
            except OSError:
                continue

            if has_user_input:
                self.store.set_kv(user_seen_kv_key, "1")
            if project_path:
                self.store.set_kv(proj_kv_key, project_path)

            if new_offset > read_offset:
                if new_entries:
                    entries.extend(new_entries)
                    self.store.save_draft(
                        draft_key=draft_key,
                        tool_name=tool_name,
                        session_id=session_id,
                        file_path=file_path_str,
                        file_id=fid,
                        pending_offset=new_offset,
                        project_path=project_path,
                        entries=entries,
                        last_activity_ts=mtime if mtime > 0 else now,
                    )
                elif draft is None:
                    # Pure noise lines (e.g., GENERIC tool outputs) with no draft pending -> advance cursor safely
                    self.store.set_file_cursor(file_path_str, file_id=fid, byte_offset=new_offset, mtime=mtime)
                else:
                    # Keep existing draft offset updated
                    self.store.save_draft(
                        draft_key=draft_key,
                        tool_name=tool_name,
                        session_id=session_id,
                        file_path=file_path_str,
                        file_id=fid,
                        pending_offset=new_offset,
                        project_path=project_path,
                        entries=entries,
                        last_activity_ts=last_activity,
                    )

        # Evaluate all persisted drafts for flushing (survives laptop lid-close / restart!)
        flushed = 0
        ignored = 0
        for draft in self.store.list_drafts():
            if not self._should_flush_draft(draft, now_ts=now, flush_all=flush_all):
                continue
            entries = draft.get("entries") or []
            file_path_str = draft["file_path"]
            fid = draft["file_id"]
            new_offset = int(draft["pending_offset"])
            try:
                mtime = Path(file_path_str).stat().st_mtime
            except OSError:
                mtime = now

            policy = self.config.resolve_project_policy(draft.get("project_path"))
            has_meaningful_text = any(str(e.get("text") or "").strip() for e in entries)
            is_ag_subagent_draft = (
                draft.get("tool_name") == "antigravity"
                and self.store.get_kv(f"agent_has_user:{file_path_str}", "") != "1"
                and not any(e.get("role") == "user" for e in entries)
            )
            if policy == "ignore" or not has_meaningful_text or is_ag_subagent_draft:
                self.store.discard_draft(
                    draft_key=draft["draft_key"],
                    file_path=file_path_str,
                    file_id=fid,
                    new_offset=new_offset,
                    mtime=mtime,
                )
                if policy == "ignore":
                    ignored += 1
                continue

            sensitivity = "local_only" if policy == "local_only" else "normal"
            md_content, title, actions = self._render_slice_markdown(
                tool_name=draft["tool_name"],
                session_id=draft["session_id"],
                project_path=draft.get("project_path") or "",
                entries=entries,
            )
            slice_hash = hashlib.sha256(
                f"{draft['draft_key']}|{new_offset}|{md_content[:200]}".encode("utf-8")
            ).hexdigest()[:12]
            event_id = f"evt_{draft['tool_name']}_{draft['session_id'][:16]}_{slice_hash}"
            last_ts_str = ""
            for e in reversed(entries):
                if e.get("ts"):
                    last_ts_str = str(e["ts"])
                    break
            if not last_ts_str:
                last_ts_str = datetime.fromtimestamp(float(draft["last_activity_ts"]), tz=timezone.utc).astimezone().isoformat(timespec="seconds")

            proj_name = Path(draft["project_path"]).name if draft.get("project_path") else ""
            tags = [f"agent:{draft['tool_name']}"]
            if proj_name:
                tags.append(f"project:{proj_name}")

            payload = {
                "events": [
                    {
                        "event_id": event_id,
                        "kind": "agent_session",
                        "source": f"agent:{draft['tool_name']}",
                        "actor": "user",
                        "timestamp": last_ts_str,
                        "title": title,
                        "sensitivity": sensitivity,
                        "tags": tags,
                        "metadata": {
                            "tool": draft["tool_name"],
                            "session_id": draft["session_id"],
                            "project_name": proj_name,
                            "actions_summary": actions[:12],
                        },
                        "content": md_content,
                    }
                ]
            }
            created = self.store.commit_draft_to_outbox(
                draft_key=draft["draft_key"],
                file_path=file_path_str,
                file_id=fid,
                new_offset=new_offset,
                mtime=mtime,
                endpoint="/v1/ingest/events",
                event_key=event_id,
                payload=payload,
            )
            if created:
                flushed += 1

        return {"scanned_files": scanned, "flushed_events": flushed, "ignored_drafts": ignored}
