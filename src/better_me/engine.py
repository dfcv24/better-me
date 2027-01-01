"""The minimalist Single Autonomous Loop for Better Me (context-bounded with auto-compaction, no hard step limit)."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
import re
import threading
import time
from typing import Any
import uuid

from better_me.chat_policy import ChatPolicyStore
from better_me.config import Config
from better_me.connectors.registry import build_connectors
from better_me.guard import check_privacy_for_model, sanitize_for_model
from better_me.ingest import parse_frontmatter
from better_me.llm import LLMClient, create_llm_client, merge_usage, normalize_usage
from better_me.people import PeopleGraph
from better_me.prompts import (
    CHAT_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    build_chat_context_message,
    build_wakeup_user_prompt,
)
from better_me.tools import TOOL_DEFINITIONS, WORKER_TOOL_NAMES, ToolExecutor, serialize_tool_result
from better_me.workspace import Workspace, utc_now_iso


_CJK_CHAR_RE = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")

# Cold-start inbox batch budget (keeps single wakeup comfortably within 1M context window; never truncates messages)
_WAKE_INBOX_BATCH_MAX_CHARS = 350_000
_WAKE_INBOX_BATCH_MAX_ITEMS = 40

_MUTATING_TOOLS = {
    "write_file",
    "edit_file",
    "upsert_person",
    "link_relation",
    "merge_people",
    "resolve_merge_candidate",
    "set_chat_policy",
    "queue_outbox_item",
    "update_outbox_item",
    "cancel_outbox_item",
    "record_outbox_reaction",
    "record_outcome",
    "request_external_action",
    "report_missing_capability",
    "archive_inbox_item",
    "spawn_worker",
}

_OUTBOX_ACTION_TOOLS = {
    "queue_outbox_item",
    "update_outbox_item",
    "cancel_outbox_item",
    "record_outbox_reaction",
    "record_outcome",
    "request_external_action",
    "report_missing_capability",
}


def estimate_text_tokens(text: str) -> int:
    """Zero-dependency CJK + ASCII token estimator (slightly conservative so compaction triggers safely before 1M)."""
    if not text:
        return 0
    cjk_count = len(_CJK_CHAR_RE.findall(text))
    other_count = len(text) - cjk_count
    return cjk_count + math.ceil(other_count / 3.5)


def estimate_message_tokens(msg: dict[str, Any]) -> int:
    tokens = 8  # role / JSON framing overhead
    for key in ("content", "reasoning_content"):
        val = msg.get(key)
        if val:
            tokens += estimate_text_tokens(str(val))
    if msg.get("tool_calls"):
        tokens += estimate_text_tokens(json.dumps(msg["tool_calls"], ensure_ascii=False))
    return tokens


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(estimate_message_tokens(m) for m in messages)


def _extract_prompt_tokens(usage: dict[str, Any]) -> int:
    """Return total prompt context size (cached_input + uncached input) for compaction threshold tracking."""
    norm = normalize_usage(usage)
    return norm["cached_input_tokens"] + norm["input_tokens"]


def _group_atomic_turns(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group messages into atomic turns so assistant(tool_calls) is NEVER separated from its tool responses."""
    groups: list[list[dict[str, Any]]] = []
    i = 0
    n = len(messages)
    while i < n:
        msg = messages[i]
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            bundle = [msg]
            i += 1
            while i < n and messages[i].get("role") == "tool":
                bundle.append(messages[i])
                i += 1
            groups.append(bundle)
        else:
            groups.append([msg])
            i += 1
    return groups


def _summarize_tool_step(tool_name: str, arguments: dict[str, Any], result: dict[str, Any]) -> str:
    """Build a compact, redacted one-line detail string for developer activity logs."""
    args = arguments if isinstance(arguments, dict) else {}
    ok = bool(result.get("ok", False))
    detail = ""
    if tool_name == "read_file":
        detail = str(args.get("rel_path") or "")
        s_ln, e_ln = args.get("start_line"), args.get("end_line")
        if s_ln or e_ln:
            detail += f" (L{s_ln or 1}-{e_ln or ''})"
    elif tool_name in ("write_file", "edit_file"):
        detail = str(result.get("path") or args.get("rel_path") or "")
    elif tool_name == "list_workspace_files":
        detail = str(args.get("rel_dir") or ".")
    elif tool_name == "archive_inbox_item":
        detail = str(args.get("inbox_rel_path") or "")
    elif tool_name in (
        "search_workspace",
        "search_feishu_messages",
        "search_feishu_docs",
        "search_wechat_messages",
        "web_search",
    ):
        detail = str(args.get("query") or "")
    elif tool_name == "read_feishu_doc":
        detail = str(result.get("title") or args.get("doc_token_or_url") or "")
    elif tool_name == "read_feishu_chat":
        detail = str(args.get("chat_id") or "")
    elif tool_name == "read_feishu_minute":
        detail = str(result.get("title") or args.get("minute_token_or_url") or "")
    elif tool_name == "read_wechat_session":
        detail = str(result.get("session_name") or args.get("session_or_name") or "")
    elif tool_name == "fetch_url":
        detail = str(args.get("url") or "")
    elif tool_name == "sample_my_messages":
        parts = [
            f"{k}={args[k]}"
            for k in ("target", "channel", "circle")
            if args.get(k)
        ]
        detail = ", ".join(parts) or "general"
    elif tool_name == "lookup_person":
        detail = str(args.get("query") or "")
    elif tool_name == "query_network":
        parts = [
            f"{k}={args[k]}"
            for k in ("circle", "org", "tag", "query", "connected_to")
            if args.get(k)
        ]
        detail = ", ".join(parts) or str(args.get("sort_by") or "all")
    elif tool_name == "upsert_person":
        detail = str(args.get("canonical_name") or args.get("person_id") or "")
    elif tool_name == "link_relation":
        rel_type = args.get("relation_type") or args.get("relation") or ""
        detail = f"{args.get('from_person', '')} -[{rel_type}]-> {args.get('to_person', '')}"
    elif tool_name == "merge_people":
        detail = f"{args.get('merge_person_id', '')} -> {args.get('keep_person_id', '')}"
    elif tool_name == "resolve_merge_candidate":
        pair_label = args.get("pair_id") or f"{args.get('left_person_id', '')}<->{args.get('right_person_id', '')}".strip("<->")
        detail = f"{args.get('decision', '')}: {pair_label}"
    elif tool_name == "set_chat_policy":
        detail = f"[{args.get('channel', '')}] {args.get('chat_name') or args.get('chat_id', '')} -> {args.get('policy', '')}"
    elif tool_name == "list_chat_policies":
        detail = str(args.get("channel") or "all")
    elif tool_name == "queue_outbox_item":
        mode_tag = "pocket" if args.get("delivery_mode") == "on_next_chat" else "push"
        detail = f"[{args.get('kind', '')}/{mode_tag}] {args.get('title', '')}"
    elif tool_name == "update_outbox_item":
        detail = f"{args.get('item_id', '')} {args.get('title', '')}".strip()
    elif tool_name == "cancel_outbox_item":
        detail = f"{args.get('item_id', '')}: {args.get('reason', '')}"
    elif tool_name == "record_outbox_reaction":
        detail = f"{args.get('action', '')} {args.get('item_id', '')}"
    elif tool_name == "record_outcome":
        k_tag = str(args.get("kind") or "").strip()
        v_tag = str(args.get("verdict") or "").strip()
        tag = f"{k_tag}/{v_tag}" if k_tag == "voice_check" else v_tag
        detail = f"[{tag}] {args.get('topic', '')}"
    elif tool_name == "spawn_worker":
        mode = "async" if args.get("async_mode") else "sync"
        detail = f"[{mode}] {str(args.get('task') or '').splitlines()[0]}"
    elif tool_name == "request_external_action":
        detail = f"[{args.get('channel', '')}] {args.get('target', '')}: {args.get('summary', '')}"
    elif tool_name == "report_missing_capability":
        detail = f"{args.get('capability', '')}: {args.get('title', '')}"
    else:
        for k in ("rel_path", "query", "title", "id", "item_id", "url", "task"):
            if args.get(k):
                detail = str(args[k])
                break

    if not ok:
        err = str(result.get("error") or result.get("status") or "failed").strip()
        detail = f"{detail} | 错误: {err}" if detail else f"错误: {err}"

    detail = " ".join(detail.split())
    if len(detail) > 160:
        detail = detail[:157] + "..."
    clean, _ = sanitize_for_model(detail, is_local_model=False)
    return clean


def _format_groups_for_compaction(groups: list[list[dict[str, Any]]], *, max_chars: int) -> str:
    """Render middle conversation groups into a bounded digest for LLM summarization."""
    parts: list[str] = []
    total = 0
    for grp in groups:
        for m in grp:
            role = m.get("role", "")
            if role == "assistant":
                tcs = m.get("tool_calls") or []
                tc_desc = ""
                if tcs:
                    names = [f"{tc['function']['name']}({str(tc['function'].get('arguments', ''))[:240]})" for tc in tcs]
                    tc_desc = " [calls: " + "; ".join(names) + "]"
                line = f"ASSISTANT: {str(m.get('content', ''))[:1200]}{tc_desc}"
            elif role == "tool":
                line = f"TOOL({m.get('name', '')}): {str(m.get('content', ''))[:1600]}"
            else:
                line = f"{role.upper()}: {str(m.get('content', ''))[:1600]}"
            if total + len(line) + 1 > max_chars:
                parts.append("... [中间历史过长，部分旧工具细节已截断]")
                return "\n".join(parts)
            parts.append(line)
            total += len(line) + 1
    return "\n".join(parts)


@dataclass
class ChatResult:
    channel: str
    reply: str
    steps_used: int
    compactions: int = 0
    tool_trace: list[dict[str, Any]] = field(default_factory=list)
    snapshot: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, int] = field(default_factory=dict)
    duration_ms: int = 0


@dataclass
class WakeResult:
    trigger: str
    summary: str
    steps_used: int
    compactions: int = 0
    tool_trace: list[dict[str, Any]] = field(default_factory=list)
    snapshot: dict[str, Any] = field(default_factory=dict)
    privacy_blocked_inbox: list[str] = field(default_factory=list)
    remaining_inbox_count: int = 0
    skipped_busy: bool = False
    mutated_workspace: bool = False
    usage: dict[str, int] = field(default_factory=dict)
    duration_ms: int = 0


class BetterMeEngine:
    """Single-brain autonomous loop: unlimited steps bounded by context window (1M max, auto-compact at 750k)."""

    def __init__(
        self,
        workspace: Workspace,
        config: Config,
        llm_client: LLMClient | None = None,
    ) -> None:
        self.workspace = workspace
        self.config = config
        self.llm = llm_client or create_llm_client(config)
        self.executor = ToolExecutor(workspace, config, worker_runner=self.run_worker)
        self._bg_workers: list[threading.Thread] = []

    def _sanitize_obj(self, obj: Any) -> Any:
        if isinstance(obj, str):
            clean, _ = sanitize_for_model(obj, is_local_model=self.config.is_local_model)
            return clean
        if isinstance(obj, list):
            return [self._sanitize_obj(x) for x in obj]
        if isinstance(obj, dict):
            return {k: self._sanitize_obj(v) for k, v in obj.items()}
        return obj

    def _collect_hot_context(
        self,
        *,
        max_inbox_chars: int | None = None,
        max_inbox_items: int | None = None,
        realtime_only_inbox: bool = False,
        fast_lane_split: bool = False,
    ) -> tuple[str, dict[str, str], list[str], str, list[dict[str, str]], list[str], int, int, dict[str, str], str]:
        """Load lean hot context (top-level memory/*.md + threads.md), prioritize real-time inbox ahead of bootstrap, track OCC hashes, and redact secrets."""
        total_redacted = 0
        hot_hashes: dict[str, str] = {}

        def clean(txt: str) -> str:
            nonlocal total_redacted
            out, cnt = sanitize_for_model(txt, is_local_model=self.config.is_local_model)
            total_redacted += cnt
            return out

        blocked: list[str] = []

        def read_and_hash(rel: str) -> str:
            path = self.workspace.root / rel
            raw_bytes = path.read_bytes() if path.is_file() else b""
            hot_hashes[rel] = hashlib.sha256(raw_bytes).hexdigest() if raw_bytes or path.is_file() else ""
            raw_str = raw_bytes.decode("utf-8", errors="replace")
            meta, _ = parse_frontmatter(raw_str)
            privacy = check_privacy_for_model(meta, is_local_model=self.config.is_local_model, rel_path=rel)
            if not privacy.allowed:
                blocked.append(rel)
                return privacy.redacted_notice
            return clean(raw_str)

        identity_raw = self.workspace.read_text("identity.md")
        id_meta, _ = parse_frontmatter(identity_raw)
        id_privacy = check_privacy_for_model(id_meta, is_local_model=self.config.is_local_model, rel_path="identity.md")
        if not id_privacy.allowed:
            blocked.append("identity.md")
            identity_text = id_privacy.redacted_notice
        else:
            identity_text = clean(identity_raw)
        threads_text = read_and_hash("threads.md")

        memory_sections: dict[str, str] = {}
        cold_topic_files: list[str] = []
        for rel in self.workspace.list_files("memory"):
            if not rel.endswith(".md"):
                continue
            # Only top-level memory/*.md stay in always-on hot context;
            # nested memory/topics/* are listed on-demand; memory/people/profiles/* stay hidden behind lookup_person for O(1) prompt size.
            if rel.count("/") == 1:
                memory_sections[rel] = read_and_hash(rel)
            elif not rel.startswith("memory/people/"):
                if not self.config.is_local_model:
                    topic_path = self.workspace.root / rel
                    try:
                        t_meta, _ = parse_frontmatter(topic_path.read_text(encoding="utf-8", errors="replace")[:4096])
                        if not check_privacy_for_model(t_meta, is_local_model=False, rel_path=rel).allowed:
                            blocked.append(rel)
                            continue
                    except OSError:
                        pass
                cold_topic_files.append(rel)

        realtime_paths, bootstrap_paths = self.workspace.classify_inbox()
        total_inbox_count = len(realtime_paths) + len(bootstrap_paths)
        if realtime_only_inbox:
            candidate_paths = (
                realtime_paths[-max_inbox_items:]
                if (max_inbox_items is not None and max_inbox_items > 0)
                else realtime_paths
            )
            inbox_lane = "realtime"
        elif fast_lane_split and realtime_paths and bootstrap_paths:
            # Dedicated real-time fast lane: digest urgent live messages immediately without
            # dragging historical bootstrap files into the same wake batch.
            candidate_paths = realtime_paths
            inbox_lane = "realtime_preempt"
        else:
            candidate_paths = realtime_paths + bootstrap_paths
            inbox_lane = "bootstrap" if (bootstrap_paths and not realtime_paths) else ""

        inbox_items: list[dict[str, str]] = []
        used_chars = 0
        for path in candidate_paths:
            if max_inbox_items is not None and len(inbox_items) >= max_inbox_items:
                break
            rel = path.relative_to(self.workspace.root).as_posix()
            raw = path.read_text(encoding="utf-8", errors="replace")
            meta, _ = parse_frontmatter(raw)
            privacy = check_privacy_for_model(meta, is_local_model=self.config.is_local_model, rel_path=rel)
            content_for_prompt = clean(raw) if privacy.allowed else privacy.redacted_notice
            if (
                max_inbox_chars is not None
                and inbox_items
                and (used_chars + len(content_for_prompt)) > max_inbox_chars
            ):
                break
            if not privacy.allowed:
                blocked.append(rel)
            inbox_items.append({"path": rel, "content": content_for_prompt})
            used_chars += len(content_for_prompt)

        remaining_inbox_count = max(0, total_inbox_count - len(inbox_items))
        return (
            identity_text,
            memory_sections,
            cold_topic_files,
            threads_text,
            inbox_items,
            blocked,
            total_redacted,
            remaining_inbox_count,
            hot_hashes,
            inbox_lane,
        )

    def _verified_self_fact(self) -> str:
        """Return deterministic ground-truth self identity facts from registered connectors & paired Edge devices."""
        facts: list[str] = []
        for conn in build_connectors(self.workspace, self.config):
            fact = conn.self_identity_fact()
            if fact:
                facts.append(fact)
        try:
            from better_me.brain_api import load_edge_identity_facts

            for edge_fact in load_edge_identity_facts(self.workspace):
                if edge_fact not in facts:
                    facts.append(edge_fact)
        except Exception:  # noqa: BLE001
            pass
        return "；".join(facts)

    def _filter_available_tools(self, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Hide local-only WeChat DB tools when running on a Brain host without local chatvault-mcp."""
        if self.config.wechat_enabled:
            return tools
        return [
            t
            for t in tools
            if t.get("name") not in ("search_wechat_messages", "read_wechat_session")
        ]

    def _people_graph_summary(self) -> str:
        """Return an O(1) compact summary of the scalable People Graph for prompt awareness."""
        try:
            graph = PeopleGraph(self.workspace)
            st = graph.stats(is_local_model=self.config.is_local_model)
            open_cands = graph.list_open_merge_candidates(is_local_model=self.config.is_local_model)
        except Exception:  # noqa: BLE001
            return ""
        total = int(st.get("people_count") or 0)
        rels = int(st.get("relations_count") or 0)
        if total == 0 and rels == 0:
            return ""
        circles = st.get("circles") or {}
        circle_txt = "、".join(f"{k}({v})" for k, v in list(circles.items())[:8])
        summary = f"已收录 {total} 位联系人、{rels} 条关系边"
        if circle_txt:
            summary += f"；已标圈层：{circle_txt}"
        summary += "。"
        if open_cands:
            cand_lines = [
                f"- {c['left_channel']}「{c['left_name']}」(`{c['left_id']}`) ↔ {c['right_channel']}「{c['right_name']}」(`{c['right_id']}`) | 依据：{'；'.join(c.get('reasons') or [])}"
                + (f" | outbox={c['outbox_id']}" if c.get("outbox_id") else "")
                for c in open_cands[:8]
            ]
            summary += (
                f"\n待确认的跨渠道疑似同人（{len(open_cands)} 组；我回复确认或否认后，调 `resolve_merge_candidate` 合并或永久排除）：\n"
                + "\n".join(cand_lines)
            )
        return summary

    def _chat_policies_summary(self) -> str:
        try:
            return ChatPolicyStore(self.workspace).compact_summary()
        except Exception:  # noqa: BLE001
            return ""

    def _compact_messages(
        self,
        messages: list[dict[str, Any]],
        *,
        pin_first_user: bool,
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """Compact middle conversation history when context crosses compact_threshold_tokens (default 750k / 1M)."""
        if len(messages) <= 2:
            return messages, normalize_usage({})

        system_msg = messages[0]
        groups = _group_atomic_turns(messages[1:])
        if not groups:
            return messages, normalize_usage({})

        threshold = self.config.compact_threshold_tokens
        pinned_head: list[list[dict[str, Any]]] = []
        body_start = 0

        if pin_first_user and groups:
            g0_tokens = sum(estimate_message_tokens(m) for m in groups[0])
            # Cold-start safeguard: only pin groups[0] verbatim if it isn't itself dominating the context budget;
            # otherwise let it compact into the checkpoint summary so compaction actually frees tokens.
            if g0_tokens <= int(threshold * 0.45):
                pinned_head.append(groups[0])
                body_start = 1

        remaining = groups[body_start:]

        # Keep up to 2 recent atomic turns if they fit well below half the threshold; otherwise keep 1 (or 0 if massive)
        tail_groups: list[list[dict[str, Any]]] = []
        tail_budget = max(500, int(threshold * 0.35))
        tail_tokens = 0
        for grp in reversed(remaining):
            if len(tail_groups) >= 2:
                break
            g_tok = sum(estimate_message_tokens(m) for m in grp)
            if tail_groups and (tail_tokens + g_tok) > tail_budget:
                break
            if not tail_groups and g_tok > int(threshold * 0.5):
                break
            tail_groups.insert(0, grp)
            tail_tokens += g_tok

        middle_count = len(remaining) - len(tail_groups)
        middle_groups = remaining[:middle_count]

        # For chat mode, make sure the user's latest direct request is never lost in middle_groups
        latest_user_note = ""
        if not pin_first_user:
            for grp in reversed(middle_groups):
                if len(grp) == 1 and grp[0].get("role") == "user":
                    latest_user_note = str(grp[0].get("content", ""))[:1000]
                    break

        if not middle_groups:
            # Edge case: single huge message/tool output crossed threshold — trim oversized tool outputs in place
            return self._trim_oversized_tool_payloads(messages, target_tokens=int(threshold * 0.7)), normalize_usage({})

        # Summarize middle groups via a clean tools=[] LLM call (with deterministic fallback)
        max_digest_chars = max(4000, min(160_000, int(self.config.context_limit_tokens * 0.4)))
        digest_text = _format_groups_for_compaction(middle_groups, max_chars=max_digest_chars)
        compact_prompt = [
            {
                "role": "system",
                "content": (
                    "你是上下文压缩器。请把下面已完成的工作过程压缩为一份高密度、忠于事实的进度检查点（中文）：\n"
                    "1. 已查明的事实、数据、文件路径与行号；\n"
                    "2. 已执行的文件写入/修改/outbox 变更（明确标出已完成项，防止后续重复执行）；\n"
                    "3. 当前尚未完成的目标与下一步动作。\n"
                    "严禁编造未出现的事实，尽量精炼。"
                ),
            },
            {"role": "user", "content": digest_text},
        ]
        summary_text = ""
        compact_usage = normalize_usage({})
        try:
            resp = self.llm.chat(compact_prompt, [], temperature=0.1)
            summary_text = resp.content.strip()
            compact_usage = normalize_usage(resp.usage)
        except Exception:  # noqa: BLE001
            summary_text = ""

        if not summary_text:
            summary_text = "（自动压缩回退摘要）\n" + digest_text[:4000]

        if latest_user_note:
            summary_text = f"【用户本轮最新提问】\n{latest_user_note}\n\n【历史对话与已查进度摘要】\n{summary_text}"

        compacted: list[dict[str, Any]] = [system_msg]
        for grp in pinned_head:
            compacted.extend(grp)
        compacted.append(
            {
                "role": "user",
                "content": (
                    "[上下文自动压缩摘要 — 上下文已达到压缩阈值，以上历史过程已收敛为本检查点，请基于此继续完成任务，不要重复已执行的写入操作]\n\n"
                    + summary_text
                ),
            }
        )
        for grp in tail_groups:
            compacted.extend(grp)

        if estimate_messages_tokens(compacted) >= threshold:
            compacted = self._trim_oversized_tool_payloads(compacted, target_tokens=int(threshold * 0.7))
        # If pinned head + tail still exceed threshold, drop tail groups so compaction actually shrinks context
        if estimate_messages_tokens(compacted) >= threshold and tail_groups:
            compacted = [system_msg]
            for grp in pinned_head:
                compacted.extend(grp)
            compacted.append(
                {
                    "role": "user",
                    "content": (
                        "[上下文自动压缩摘要 — 上下文已达到压缩阈值，以上历史过程已收敛为本检查点，请基于此继续完成任务，不要重复已执行的写入操作]\n\n"
                        + summary_text
                    ),
                }
            )
            if estimate_messages_tokens(compacted) >= threshold:
                compacted = self._trim_oversized_tool_payloads(compacted, target_tokens=int(threshold * 0.7))
        return compacted, compact_usage

    @staticmethod
    def _trim_oversized_tool_payloads(messages: list[dict[str, Any]], *, target_tokens: int) -> list[dict[str, Any]]:
        """Last-resort deterministic guard if a single massive tool output keeps context above threshold."""
        suffix = "\n... [工具返回过长，已按上下文上限自动截断]"
        trigger_tokens = max(400, target_tokens // 4)
        # Keep strictly below trigger_tokens even for 100% CJK text (where 1 char == 1 token)
        budget_tokens = max(250, trigger_tokens - 60)
        trimmed: list[dict[str, Any]] = []
        for msg in messages:
            if msg.get("role") == "tool":
                content = str(msg.get("content", ""))
                if estimate_text_tokens(content) > trigger_tokens:
                    # Shrink proportionally to hit <= budget_tokens safely
                    est = max(1, estimate_text_tokens(content))
                    keep_chars = max(200, min(len(content) - 1, int(len(content) * (budget_tokens / est))))
                    sliced = content[:keep_chars]
                    while keep_chars > 200 and estimate_text_tokens(sliced) > budget_tokens:
                        keep_chars = max(200, int(keep_chars * 0.8))
                        sliced = content[:keep_chars]
                    msg = {
                        **msg,
                        "content": sliced + suffix,
                    }
            trimmed.append(msg)
        return trimmed

    def _run_agent_loop(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        executor: ToolExecutor,
        pin_first_user: bool,
        record_arguments: bool = True,
    ) -> dict[str, Any]:
        """Run an unlimited-step autonomous tool loop bounded only by context window (1M / auto-compact at 750k)."""
        started_mono = time.monotonic()
        agg_usage = normalize_usage({})
        tool_trace: list[dict[str, Any]] = []
        tool_steps: list[dict[str, Any]] = []
        written_outputs: list[str] = []
        files_modified: list[str] = []
        outbox_actions: list[str] = []
        mutated_workspace = False
        compactions = 0
        steps_used = 0
        final_text = ""

        threshold = self.config.compact_threshold_tokens
        next_compact_at = threshold
        reported_prompt_tokens = 0
        est_at_last_report = 0

        last_fail_sig = ""
        consecutive_same_fail = 0
        nudged_stall = False

        while True:
            est_now = estimate_messages_tokens(messages)
            effective_tokens = (
                max(est_now, reported_prompt_tokens + max(0, est_now - est_at_last_report))
                if reported_prompt_tokens > 0
                else est_now
            )
            if effective_tokens >= next_compact_at and len(messages) > 2:
                messages, compact_usage = self._compact_messages(messages, pin_first_user=pin_first_user)
                agg_usage = merge_usage(agg_usage, compact_usage)
                compactions += 1
                reported_prompt_tokens = 0
                est_at_last_report = 0
                post_est = estimate_messages_tokens(messages)
                # Prevent tight re-compaction loops if irreducible messages remain >= threshold
                next_compact_at = threshold if post_est < threshold else post_est + max(2000, int(threshold * 0.1))

            steps_used += 1
            resp = self.llm.chat(messages, tools, temperature=self.config.temperature)
            agg_usage = merge_usage(agg_usage, normalize_usage(resp.usage))
            prompt_tok = _extract_prompt_tokens(resp.usage)
            if prompt_tok > 0:
                reported_prompt_tokens = prompt_tok
                est_at_last_report = estimate_messages_tokens(messages)

            assistant_msg: dict[str, Any] = {"role": "assistant", "content": resp.content}
            if resp.reasoning_content:
                assistant_msg["reasoning_content"] = resp.reasoning_content
            if resp.provider_meta:
                assistant_msg["_provider_meta"] = resp.provider_meta
            if resp.tool_calls:
                serialized_tcs: list[dict[str, Any]] = []
                for tc in resp.tool_calls:
                    tc_obj: dict[str, Any] = {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                        },
                    }
                    if tc.extra_content:
                        tc_obj["extra_content"] = tc.extra_content
                    elif tc.thought_signature:
                        tc_obj["thought_signature"] = tc.thought_signature
                    serialized_tcs.append(tc_obj)
                assistant_msg["tool_calls"] = serialized_tcs
            messages.append(assistant_msg)

            if not resp.tool_calls:
                final_text = resp.content.strip()
                break

            step_fail_parts: list[str] = []
            all_failed = True
            for tc in resp.tool_calls:
                result = executor.execute(tc.name, tc.arguments)
                if tc.name == "spawn_worker" and isinstance(result.get("_worker_usage"), dict):
                    agg_usage = merge_usage(agg_usage, normalize_usage(result.pop("_worker_usage")))
                ok = bool(result.get("ok", False))
                if ok:
                    all_failed = False
                    if tc.name in _MUTATING_TOOLS:
                        mutated_workspace = True
                    if tc.name == "write_file" and result.get("path"):
                        written_outputs.append(str(result["path"]))
                    if tc.name in ("write_file", "edit_file") and result.get("path"):
                        p = str(result["path"])
                        if p not in files_modified:
                            files_modified.append(p)
                    if tc.name in _OUTBOX_ACTION_TOOLS:
                        oid = str(result.get("outbox_id") or tc.arguments.get("item_id") or "")
                        act = f"{tc.name}({oid})" if oid else tc.name
                        outbox_actions.append(act)
                else:
                    step_fail_parts.append(
                        f"{tc.name}:{json.dumps(tc.arguments, sort_keys=True, ensure_ascii=False)}:{result.get('status')}:{result.get('error', '')}"
                    )

                trace_entry: dict[str, Any] = {
                    "step": steps_used,
                    "tool": tc.name,
                    "ok": ok,
                    "status": result.get("status", "ok"),
                }
                if record_arguments:
                    trace_entry["arguments"] = tc.arguments
                tool_trace.append(trace_entry)
                if len(tool_steps) < 80:
                    tool_steps.append(
                        {
                            "step": steps_used,
                            "tool": tc.name,
                            "ok": ok,
                            "detail": _summarize_tool_step(tc.name, tc.arguments, result),
                        }
                    )

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": tc.name,
                        "content": serialize_tool_result(result),
                    }
                )

            # Degenerate identical-failure circuit breaker (does NOT cap productive multi-step work)
            if all_failed and step_fail_parts:
                sig = "|".join(step_fail_parts)
                if sig == last_fail_sig:
                    consecutive_same_fail += 1
                else:
                    last_fail_sig = sig
                    consecutive_same_fail = 1
            else:
                last_fail_sig = ""
                consecutive_same_fail = 0

            if consecutive_same_fail >= 5 and not nudged_stall:
                nudged_stall = True
                messages.append(
                    {
                        "role": "user",
                        "content": "检测到连续多次完全相同的失败工具调用，请立即改变策略，或直接基于已有进展完成收尾答复。",
                    }
                )
            elif consecutive_same_fail >= 8:
                steps_used += 1
                # Build a clean plain-text wrap-up prompt (no raw tool_use/tool_result blocks when tools=[])
                # so Anthropic Messages API never rejects with HTTP 400.
                wrap_digest = _format_groups_for_compaction(_group_atomic_turns(messages[1:]), max_chars=24_000)
                wrap_messages = [
                    messages[0],
                    {
                        "role": "user",
                        "content": (
                            "以下为本轮已执行的对话与工具轨迹（因连续出现相同失败调用已触发保护终止）。"
                            "请不要再调用任何工具，直接基于已有进展给出精炼、诚实的收尾回复：\n\n"
                            + wrap_digest
                        ),
                    },
                ]
                wrap_resp = self.llm.chat(wrap_messages, [], temperature=self.config.temperature)
                agg_usage = merge_usage(agg_usage, normalize_usage(wrap_resp.usage))
                final_text = wrap_resp.content.strip()
                break

        duration_ms = int((time.monotonic() - started_mono) * 1000)
        return {
            "text": final_text,
            "steps_used": steps_used,
            "compactions": compactions,
            "tool_trace": tool_trace,
            "tool_steps": tool_steps,
            "mutated_workspace": mutated_workspace,
            "written_outputs": written_outputs,
            "files_modified": files_modified,
            "outbox_actions": outbox_actions,
            "usage": agg_usage,
            "duration_ms": duration_ms,
        }

    def run_worker(
        self,
        *,
        task: str,
        context: str = "",
        output_filename: str = "",
        async_mode: bool = False,
    ) -> dict[str, Any]:
        """Run an ephemeral, isolated background worker with read/research + outputs/* write-only access."""

        def _execute_worker_with_loop() -> tuple[dict[str, Any], dict[str, Any]]:
            worker_executor = ToolExecutor(self.workspace, self.config, worker_outputs_only=True, worker_runner=None)
            worker_tools = self._filter_available_tools(
                [t for t in TOOL_DEFINITIONS if t["name"] in WORKER_TOOL_NAMES]
            )

            worker_sys = (
                "你是 Better Me 派出的临时后台执行分身（Ephemeral Worker）。\n"
                "职责：专注完成一项独立的调研、代码核查、多文档对比或起草任务。\n"
                "硬约束：\n"
                "1. 你只能读/检索资料，并把最终成品写入 `outputs/<filename>`（禁止修改 memory/、threads.md 或发送通知）。\n"
                "2. 严格区分事实出处与未证实内容，不瞎编。\n"
                "3. 完成后向主大脑返回一段极精炼的结论摘要（控制在 150–300 字内：先给核心结论、最关键的 1–2 个发现与产出文件路径，详尽过程已落盘 outputs/ 不必复述）。"
            )
            target_hint = (
                f"\n- 建议产出路径：outputs/{output_filename.lstrip('/').removeprefix('outputs/')}"
                if output_filename
                else ""
            )
            safe_task, _ = sanitize_for_model(task.strip(), is_local_model=self.config.is_local_model)
            user_msg = f"## 子任务目标\n{safe_task}{target_hint}"
            if context.strip():
                safe_ctx, _ = sanitize_for_model(context.strip(), is_local_model=self.config.is_local_model)
                user_msg += f"\n\n## 背景线索\n{safe_ctx}"

            messages: list[dict[str, Any]] = [
                {"role": "system", "content": worker_sys},
                {"role": "user", "content": user_msg},
            ]
            loop = self._run_agent_loop(
                messages=messages,
                tools=worker_tools,
                executor=worker_executor,
                pin_first_user=True,
                record_arguments=False,
            )
            public_res = {
                "ok": True,
                "steps_used": loop["steps_used"],
                "compactions": loop["compactions"],
                "outputs_written": loop["written_outputs"],
                "summary": loop["text"][:2500],
            }
            return public_res, loop

        if not async_mode:
            public_res, loop = _execute_worker_with_loop()
            public_res["_worker_usage"] = loop["usage"]
            return public_res

        job_id = f"worker-{uuid.uuid4().hex[:8]}"

        def _bg_main() -> None:
            try:
                res, loop = _execute_worker_with_loop()
                out_paths = res.get("outputs_written") or []
                out_note = ("\n\n**详细文档**：" + "、".join(str(p) for p in out_paths)) if out_paths else ""
                body = f"{res.get('summary', '').strip()}{out_note}" or "后台调研已完成。"
                title_short = task.strip().splitlines()[0][:48]
                ob = self.workspace.create_outbox_item(
                    kind="deliverable",
                    title=f"后台调研完成：{title_short}",
                    body=body,
                    urgency="normal",
                    deliver_after="",
                )
                self.workspace.append_telemetry(
                    "runs",
                    {
                        "trigger": f"async_worker:{job_id}",
                        "provider": self.config.provider,
                        "model": self.config.model,
                        "thinking": self.config.thinking,
                        "reasoning_effort": self.config.reasoning_effort,
                        "steps_used": loop["steps_used"],
                        "compactions": loop["compactions"],
                        "mutated_workspace": bool(loop["mutated_workspace"] or out_paths),
                        "duration_ms": loop["duration_ms"],
                        "usage": loop["usage"],
                        "tools_called": [t["tool"] for t in loop["tool_trace"]],
                        "tool_steps": loop["tool_steps"],
                        "files_modified": loop["files_modified"],
                        "outbox_actions": [f"queue_outbox_item({ob.id})"],
                        "summary": f"异步后台调研：{title_short}\n\n{res.get('summary', '').strip()}"[:1000],
                    },
                )
                self.workspace.snapshot(f"worker({job_id}): async background task finished")
            except Exception as exc:  # noqa: BLE001
                safe_exc, _ = sanitize_for_model(str(exc), is_local_model=False)
                ob = self.workspace.create_outbox_item(
                    kind="deliverable",
                    title=f"后台调研异常中断（{job_id}）",
                    body=f"任务：{task.strip()[:200]}\n错误：{safe_exc}",
                    urgency="normal",
                    deliver_after="",
                )
                self.workspace.append_telemetry(
                    "runs",
                    {
                        "trigger": f"async_worker:{job_id}",
                        "provider": self.config.provider,
                        "model": self.config.model,
                        "steps_used": 0,
                        "mutated_workspace": False,
                        "tools_called": [],
                        "tool_steps": [],
                        "files_modified": [],
                        "outbox_actions": [f"queue_outbox_item({ob.id})"],
                        "summary": f"异步后台调研异常中断：{task.strip()[:120]}\n错误：{safe_exc}"[:1000],
                    },
                )

        t = threading.Thread(target=_bg_main, name=job_id, daemon=True)
        t.start()
        self._bg_workers = [w for w in self._bg_workers if w.is_alive()] + [t]
        return {
            "ok": True,
            "status": "dispatched_async",
            "job_id": job_id,
            "note": "已派后台分身异步执行，完成后会自动落盘 outputs/ 并通过 outbox/ 告知我。",
        }

    def wake(
        self,
        *,
        trigger: str = "manual",
        current_time: str | None = None,
        extra_instruction: str = "",
        non_blocking_lock: bool = False,
    ) -> WakeResult:
        self.workspace.init()
        try:
            lock_cm = self.workspace.file_lock("wake", non_blocking=non_blocking_lock)
            lock_cm.__enter__()
        except BlockingIOError:
            return WakeResult(
                trigger=trigger,
                summary="另一个后台唤醒正在运行，已跳过重复并发唤醒。",
                steps_used=0,
                skipped_busy=True,
            )

        try:
            now_iso = current_time or utc_now_iso()

            (
                identity_text,
                memory_sections,
                cold_topic_files,
                threads_text,
                inbox_items,
                blocked,
                secrets_redacted,
                remaining_inbox_count,
                hot_hashes,
                inbox_lane,
            ) = self._collect_hot_context(
                max_inbox_chars=_WAKE_INBOX_BATCH_MAX_CHARS,
                max_inbox_items=_WAKE_INBOX_BATCH_MAX_ITEMS,
                fast_lane_split=True,
            )
            pending_outbox = self._sanitize_obj(
                [item.to_dict() for item in self.workspace.list_outbox(status="pending")]
            )
            delivered_outbox = self._sanitize_obj(
                [item.to_dict() for item in self.workspace.list_outbox(status="delivered")][-10:]
            )
            recent_feedback = self._sanitize_obj(self.workspace.read_telemetry("feedback", limit=10))
            recent_outcomes = self._sanitize_obj(self.workspace.read_telemetry("outcomes", limit=8))
            undigested_chat_raw, chat_total_lines = self.workspace.read_undigested_chat_history(limit=30)
            undigested_chat = self._sanitize_obj(undigested_chat_raw)
            safe_extra = self._sanitize_obj(extra_instruction)

            user_prompt = build_wakeup_user_prompt(
                trigger=trigger,
                current_time=now_iso,
                verified_self=self._verified_self_fact(),
                identity_text=identity_text,
                memory_sections=memory_sections,
                cold_topic_files=cold_topic_files,
                people_graph_summary=self._people_graph_summary(),
                chat_policies_summary=self._chat_policies_summary(),
                threads_text=threads_text,
                inbox_items=inbox_items,
                remaining_inbox_count=remaining_inbox_count,
                inbox_lane=inbox_lane,
                undigested_chat=undigested_chat,
                pending_outbox=pending_outbox,
                delivered_outbox=delivered_outbox,
                recent_feedback=recent_feedback,
                recent_outcomes=recent_outcomes,
                extra_instruction=safe_extra,
            )

            messages: list[dict[str, Any]] = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ]

            run_executor = ToolExecutor(
                self.workspace,
                self.config,
                worker_runner=self.run_worker,
                allow_async_worker=False,
                seen_hashes=hot_hashes,
            )
            loop = self._run_agent_loop(
                messages=messages,
                tools=self._filter_available_tools(TOOL_DEFINITIONS),
                executor=run_executor,
                pin_first_user=True,
                record_arguments=True,
            )
            final_summary = loop["text"]
            steps_used = loop["steps_used"]
            compactions = loop["compactions"]
            tool_trace = loop["tool_trace"]
            mutated_workspace = bool(loop["mutated_workspace"])
            usage = loop["usage"]
            duration_ms = loop["duration_ms"]

            if chat_total_lines > 0:
                self.workspace.advance_chat_watermark(chat_total_lines)

            self.workspace.sync_digest_progress()

            self.workspace.append_telemetry(
                "runs",
                {
                    "trigger": trigger,
                    "simulated_time": now_iso,
                    "provider": self.config.provider,
                    "model": self.config.model,
                    "thinking": self.config.thinking,
                    "reasoning_effort": self.config.reasoning_effort,
                    "inbox_count": len(inbox_items),
                    "remaining_inbox_count": remaining_inbox_count,
                    "undigested_chat_count": len(undigested_chat),
                    "privacy_blocked_inbox": blocked,
                    "secrets_redacted": secrets_redacted,
                    "steps_used": steps_used,
                    "compactions": compactions,
                    "mutated_workspace": mutated_workspace,
                    "duration_ms": duration_ms,
                    "usage": usage,
                    "tools_called": [t["tool"] for t in tool_trace],
                    "tool_steps": loop["tool_steps"],
                    "files_modified": loop["files_modified"],
                    "outbox_actions": loop["outbox_actions"],
                    "summary": final_summary[:1000],
                },
            )
            is_noop_heartbeat = (
                trigger == "heartbeat"
                and not inbox_items
                and not undigested_chat
                and not mutated_workspace
            )
            if is_noop_heartbeat:
                snapshot: dict[str, Any] = {"committed": False, "reason": "silent_heartbeat_no_change"}
            else:
                snapshot = self.workspace.snapshot(f"wake({trigger}): {steps_used} steps, {len(tool_trace)} tool calls")

            return WakeResult(
                trigger=trigger,
                summary=final_summary,
                steps_used=steps_used,
                compactions=compactions,
                tool_trace=tool_trace,
                snapshot=snapshot,
                privacy_blocked_inbox=blocked,
                remaining_inbox_count=remaining_inbox_count,
                mutated_workspace=mutated_workspace,
                usage=usage,
                duration_ms=duration_ms,
            )
        finally:
            lock_cm.__exit__(None, None, None)

    def chat(
        self,
        user_message: str,
        *,
        channel: str = "web",
        current_time: str | None = None,
    ) -> ChatResult:
        """Fast interactive conversation sharing Better Me's live memory, threads, and tools."""
        self.workspace.init()
        now_iso = current_time or utc_now_iso()
        text = user_message.strip()
        if not text:
            return ChatResult(channel=channel, reply="", steps_used=0)

        (
            identity_text,
            memory_sections,
            cold_topic_files,
            threads_text,
            fresh_inbox,
            _,
            _,
            _,
            hot_hashes,
            _,
        ) = self._collect_hot_context(max_inbox_items=5, realtime_only_inbox=True)
        all_outbox = self.workspace.list_outbox()
        pocket_outbox = self._sanitize_obj(
            [
                it.to_dict()
                for it in all_outbox
                if it.status == "pending" and it.delivery_mode == "on_next_chat"
            ][-5:]
        )
        active_outbox = self._sanitize_obj(
            [
                it.to_dict()
                for it in all_outbox
                if it.status in ("pending", "delivered") and it.delivery_mode != "on_next_chat"
            ][-10:]
        )
        recent_outputs = self.workspace.list_recent_outputs(limit=8)

        context_block = build_chat_context_message(
            current_time=now_iso,
            channel=channel,
            verified_self=self._verified_self_fact(),
            identity_text=identity_text,
            memory_sections=memory_sections,
            cold_topic_files=cold_topic_files,
            people_graph_summary=self._people_graph_summary(),
            chat_policies_summary=self._chat_policies_summary(),
            threads_text=threads_text,
            pending_outbox=active_outbox,
            pocket_outbox=pocket_outbox,
            recent_outputs=recent_outputs,
            fresh_inbox=fresh_inbox,
        )

        # Load recent multi-turn chat history across Feishu & Web for continuous conversation (redacted for cloud models)
        history = self.workspace.read_telemetry("chat_history", limit=16)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": CHAT_SYSTEM_PROMPT + "\n\n" + context_block},
        ]
        history_turns: list[dict[str, Any]] = []
        for turn in history:
            role = turn.get("role")
            content = str(turn.get("content", "")).strip()
            if role in ("user", "assistant") and content:
                safe_turn_content, _ = sanitize_for_model(content, is_local_model=self.config.is_local_model)
                history_turns.append({"role": role, "content": safe_turn_content})
        # Ensure history never starts with an orphan assistant turn (Anthropic/Gemini require user-first)
        while history_turns and history_turns[0]["role"] != "user":
            history_turns.pop(0)
        messages.extend(history_turns)
        safe_user_text, _ = sanitize_for_model(text, is_local_model=self.config.is_local_model)
        messages.append({"role": "user", "content": safe_user_text})

        # Expose all read/search/update tools except archive_inbox_item (reserved for digest wakeups)
        chat_tools = self._filter_available_tools(
            [t for t in TOOL_DEFINITIONS if t["name"] != "archive_inbox_item"]
        )
        chat_executor = ToolExecutor(
            self.workspace,
            self.config,
            worker_runner=self.run_worker,
            allow_async_worker=True,
            in_live_chat=True,
            seen_hashes=hot_hashes,
        )

        loop = self._run_agent_loop(
            messages=messages,
            tools=chat_tools,
            executor=chat_executor,
            pin_first_user=False,
            record_arguments=False,
        )
        reply = loop["text"]
        steps_used = loop["steps_used"]
        compactions = loop["compactions"]
        tool_trace = loop["tool_trace"]
        mutated_workspace = loop["mutated_workspace"]
        usage = loop["usage"]
        duration_ms = loop["duration_ms"]

        self.workspace.append_telemetry("chat_history", {"role": "user", "channel": channel, "content": text})
        self.workspace.append_telemetry(
            "chat_history",
            {
                "role": "assistant",
                "channel": channel,
                "provider": self.config.provider,
                "model": self.config.model,
                "content": reply,
                "steps_used": steps_used,
                "compactions": compactions,
                "duration_ms": duration_ms,
                "usage": usage,
                "tools_called": [t["tool"] for t in tool_trace],
                "tool_steps": loop["tool_steps"],
                "files_modified": loop["files_modified"],
                "outbox_actions": loop["outbox_actions"],
            },
        )

        snapshot: dict[str, Any] = {}
        if mutated_workspace:
            snapshot = self.workspace.snapshot(f"chat({channel}): updated workspace during conversation")

        return ChatResult(
            channel=channel,
            reply=reply,
            steps_used=steps_used,
            compactions=compactions,
            tool_trace=tool_trace,
            snapshot=snapshot,
            usage=usage,
            duration_ms=duration_ms,
        )
