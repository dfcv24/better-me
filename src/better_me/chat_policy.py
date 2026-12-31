"""Model-driven per-chat attention policies & unified lossless routing (WeChat + Feishu).

Zero hardcoded group-size / keyword / noise blacklists:
  - Unassessed group chat (no policy yet):
      * <= 40 messages: full lossless content -> inbox/
      * > 40 messages : full lossless content -> archive/YYYY-MM/, plus a compact recent-30 sample -> inbox/
                        so the LLM understands the group's topic & value cheaply, then calls `set_chat_policy`.
  - Once a policy is decided by the LLM (or user in chat) and saved to workspace/memory/chat_policies.json:
      * full          : always 100% lossless content -> inbox/
      * mentions_only : full -> inbox/ if user speaks or is @mentioned/replied; else lossless archive/ (0 tokens)
      * archive_only  : lossless archive/ (0 tokens), EXCEPT if user actively speaks (my_cnt > 0) -> auto-reopen
                        into inbox/ so the LLM can reconsider upgrading the policy.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
from typing import Any

from better_me.ingest import ingest_text
from better_me.workspace import Workspace, atomic_write_text, utc_now_iso


CHAT_POLICIES_REL = "memory/chat_policies.json"
VALID_CHAT_POLICIES = ("full", "mentions_only", "archive_only")
VALID_CHAT_CHANNELS = ("wechat", "feishu")

UNASSESSED_SAMPLE_TRIGGER_MSGS = 40
UNASSESSED_RECENT_SAMPLE_MSGS = 30
UNASSESSED_HIGHLIGHT_SAMPLE_MSGS = 20


@dataclass
class ChatPolicy:
    channel: str  # wechat | feishu
    chat_id: str
    chat_name: str
    policy: str  # full | mentions_only | archive_only
    reason: str = ""
    updated_at: str = ""
    updated_by: str = "pa"  # pa | user

    @property
    def key(self) -> str:
        return f"{self.channel}:{self.chat_id}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ChatPolicy":
        return cls(
            channel=str(data.get("channel") or "").strip().lower(),
            chat_id=str(data.get("chat_id") or "").strip(),
            chat_name=str(data.get("chat_name") or "").strip(),
            policy=str(data.get("policy") or "").strip().lower(),
            reason=str(data.get("reason") or "").strip(),
            updated_at=str(data.get("updated_at") or "").strip(),
            updated_by=str(data.get("updated_by") or "pa").strip().lower(),
        )


class ChatPolicyStore:
    """Pure-file store for LLM-decided chat policies (Git-tracked under workspace/memory/chat_policies.json)."""

    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace

    @property
    def path(self) -> Path:
        return self.workspace.root / CHAT_POLICIES_REL

    def load_all(self) -> dict[str, ChatPolicy]:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        items = raw.get("policies") if isinstance(raw, dict) else None
        if not isinstance(items, dict):
            return {}
        out: dict[str, ChatPolicy] = {}
        for v in items.values():
            if not isinstance(v, dict):
                continue
            pol = ChatPolicy.from_dict(v)
            if pol.channel and pol.chat_id and pol.policy in VALID_CHAT_POLICIES:
                out[pol.key] = pol
        return out

    def get(self, channel: str, chat_id: str) -> ChatPolicy | None:
        ch = (channel or "").strip().lower()
        cid = (chat_id or "").strip()
        if not ch or not cid:
            return None
        return self.load_all().get(f"{ch}:{cid}")

    def set_policy(
        self,
        *,
        channel: str,
        chat_id: str,
        chat_name: str,
        policy: str,
        reason: str = "",
        updated_by: str = "pa",
    ) -> ChatPolicy:
        ch = (channel or "").strip().lower()
        if ch not in VALID_CHAT_CHANNELS:
            raise ValueError(f"Unsupported channel {channel!r}. Expected one of {VALID_CHAT_CHANNELS}.")
        cid = (chat_id or "").strip()
        if not cid:
            raise ValueError("chat_id must not be empty.")
        pol_val = (policy or "").strip().lower()
        if pol_val not in VALID_CHAT_POLICIES:
            raise ValueError(f"Invalid policy {policy!r}. Expected one of {VALID_CHAT_POLICIES}.")

        with self.workspace.file_lock("chat_policies"):
            all_pols = self.load_all()
            existing = all_pols.get(f"{ch}:{cid}")
            entry = ChatPolicy(
                channel=ch,
                chat_id=cid,
                chat_name=(chat_name or (existing.chat_name if existing else "") or cid).strip(),
                policy=pol_val,
                reason=(reason or "").strip(),
                updated_at=utc_now_iso(),
                updated_by=(updated_by or "pa").strip().lower(),
            )
            all_pols[entry.key] = entry
            payload = {
                "schema_version": 1,
                "policies": {k: v.to_dict() for k, v in sorted(all_pols.items())},
            }
            atomic_write_text(self.path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            return entry

    def list_policies(self, *, channel: str = "", policy: str = "") -> list[dict[str, Any]]:
        ch = (channel or "").strip().lower()
        pol = (policy or "").strip().lower()
        rows: list[dict[str, Any]] = []
        for entry in self.load_all().values():
            if ch and entry.channel != ch:
                continue
            if pol and entry.policy != pol:
                continue
            rows.append(entry.to_dict())
        rows.sort(key=lambda r: (r["channel"], r["policy"], r["chat_name"]))
        return rows

    def compact_summary(self) -> str:
        all_pols = self.load_all()
        if not all_pols:
            return ""
        counts = {"full": 0, "mentions_only": 0, "archive_only": 0}
        for p in all_pols.values():
            if p.policy in counts:
                counts[p.policy] += 1
        return (
            f"已定策略群聊 {len(all_pols)} 个（重点全量 {counts['full']} / 仅发言或@唤醒 {counts['mentions_only']} / 纯冷归档 {counts['archive_only']}；"
            f"可随时用 `list_chat_policies` / `set_chat_policy` 查阅或调整）。"
        )


def build_exploration_sample_body(
    *,
    channel: str,
    chat_id: str,
    chat_name: str,
    date_label: str,
    participation_fact: str,
    archive_rel_path: str,
    all_lines: list[str],
    highlight_indices: list[int] | None = None,
    earlier_highlight_lines: list[str] | None = None,
    extra_archive_paths: list[str] | None = None,
    total_batch_msgs: int = 0,
    total_batch_days: int = 1,
    top_senders: str = "",
) -> str:
    """Build a transparent, lightweight exploration sample for an unassessed high-volume group chat."""
    total = len(all_lines)
    recent_start = max(0, total - UNASSESSED_RECENT_SAMPLE_MSGS)
    recent_slice = all_lines[recent_start:]

    hl_lines: list[str] = list(earlier_highlight_lines or [])
    if highlight_indices:
        earlier_hl = [i for i in highlight_indices if 0 <= i < recent_start]
        for idx in earlier_hl:
            hl_lines.append(all_lines[idx])
    if len(hl_lines) > UNASSESSED_HIGHLIGHT_SAMPLE_MSGS:
        hl_lines = hl_lines[-UNASSESSED_HIGHLIGHT_SAMPLE_MSGS:]

    ch_label = "微信" if channel == "wechat" else "飞书"
    parts = [
        f"# {ch_label}新群摸底样本（待评估关注策略）：{chat_name}",
        "",
        f"- channel: `{channel}`",
        f"- chat_id: `{chat_id}`",
    ]
    if date_label:
        parts.append(f"- 最新日期：{date_label}")
    parts.append(f"- 客观参与事实：{participation_fact}")
    if top_senders:
        parts.append(f"- 活跃发言人：{top_senders}")
    if total_batch_days > 1 and total_batch_msgs > total:
        extra_cnt = len(extra_archive_paths or [])
        parts.append(
            f"- 本轮跨天汇总：共覆盖 {total_batch_days} 天、累计 {total_batch_msgs} 条消息（全部原文已无损归档，"
            f"最新文件 `{archive_rel_path}`"
            + (f"，另有较早 {extra_cnt} 份归档文件可通过 `search_workspace` 检索" if extra_cnt > 0 else "")
            + "）"
        )
    else:
        parts.append(f"- 完整原文已无损归档：`{archive_rel_path}`（共 {total} 条消息，一字未删）")
    parts.append("")
    parts.append(
        "> **请由你自主决定该群后续策略**：这是一个尚未评估且消息较多的群。为节省冷启动 Token，这里仅提供 1 份近期样本帮你理解群主题与价值。"
        "请判断价值后调用 `set_chat_policy(channel, chat_id, chat_name, policy, reason)`：\n"
        "> - `full`：重点群，以后全部消息完整导入（如值得深入分析，现在即可调用 `read_file` 查看上面的完整归档）；\n"
        "> - `mentions_only`：平时静默直落归档（0 Token），有本人发言或 `@我`/回复我时再完整导入；\n"
        "> - `archive_only`：低价值水群/广告群，以后默认无损冷归档（0 Token；若日后本人主动在群里发言仍会自动唤醒重评）。"
    )

    if hl_lines:
        parts.append("")
        parts.append(f"## 较早阶段与本人直接相关的消息（共 {len(hl_lines)} 条）")
        parts.extend(hl_lines)

    parts.append("")
    parts.append(f"## 最近 {len(recent_slice)} 条消息样本（当日共 {total} 条）")
    parts.extend(recent_slice)
    return "\n".join(parts)


def _merge_tags(base: list[str], extra: list[str] | None = None) -> list[str]:
    merged = list(base)
    if extra:
        for tag in extra:
            clean = str(tag).strip()
            if clean and clean not in merged:
                merged.append(clean)
    return merged


def route_group_messages(
    *,
    workspace: Workspace,
    store: ChatPolicyStore,
    channel: str,
    chat_id: str,
    chat_name: str,
    date_label: str,
    participation_fact: str,
    full_body: str,
    all_lines: list[str],
    my_cnt: int,
    mention_cnt: int,
    highlight_indices: list[int] | None,
    top_senders: str,
    source: str,
    actor: str,
    title: str,
    sample_title: str,
    timestamp: str | None,
    sensitivity: str = "normal",
    force_sample: bool = False,
    earlier_highlight_lines: list[str] | None = None,
    extra_archive_paths: list[str] | None = None,
    total_batch_msgs: int = 0,
    total_batch_days: int = 1,
    extra_tags: list[str] | None = None,
) -> dict[str, Any]:
    """Route a group chat batch according to its LLM-decided policy (100% lossless, zero truncation).

    Returns dict with keys: mode ('inbox' | 'sample' | 'archive_direct' | 'reopen'),
    inbox_path, archive_path, created_inbox, created_archive.
    """
    pol = store.get(channel, chat_id)

    # 1. Policy = full -> always 100% full lossless into inbox/
    if pol is not None and pol.policy == "full":
        rel, created = ingest_text(
            workspace,
            full_body,
            source=source,
            actor=actor,
            title=title,
            timestamp=timestamp,
            sensitivity=sensitivity,
            tags=_merge_tags(["policy_full"], extra_tags),
        )
        return {
            "mode": "inbox",
            "inbox_path": rel if created else "",
            "archive_path": "",
            "created_inbox": created,
            "created_archive": False,
        }

    # 2. Policy = mentions_only -> full into inbox/ on self speech or @mention/reply; else direct archive/
    if pol is not None and pol.policy == "mentions_only":
        if my_cnt > 0 or mention_cnt > 0:
            rel, created = ingest_text(
                workspace,
                full_body,
                source=source,
                actor=actor,
                title=title,
                timestamp=timestamp,
                sensitivity=sensitivity,
                tags=_merge_tags(["policy_mentions_only", "triggered"], extra_tags),
            )
            return {
                "mode": "inbox",
                "inbox_path": rel if created else "",
                "archive_path": "",
                "created_inbox": created,
                "created_archive": False,
            }
        rel, created = ingest_text(
            workspace,
            full_body,
            source=source,
            actor=actor,
            title=title,
            timestamp=timestamp,
            sensitivity=sensitivity,
            tags=_merge_tags(["policy_mentions_only"], extra_tags),
            direct_archive=True,
        )
        return {
            "mode": "archive_direct",
            "inbox_path": "",
            "archive_path": rel if created else "",
            "created_inbox": False,
            "created_archive": created,
        }

    # 3. Policy = archive_only -> direct archive/ (0 tokens), UNLESS user actively speaks (reopen for reconsideration)
    if pol is not None and pol.policy == "archive_only":
        if my_cnt > 0:
            reopen_banner = (
                f"> **翻案重评提示**：该群（`{channel}:{chat_id}`）原策略为 `archive_only`"
                + (f"（原理由：{pol.reason}）" if pol.reason else "")
                + f"，但本批你本人主动发言 {my_cnt} 条，已完整送入审辨。如该群对你已变得重要，请调 `set_chat_policy` 升级为 `mentions_only` 或 `full`。\n\n"
            )
            rel, created = ingest_text(
                workspace,
                reopen_banner + full_body,
                source=source,
                actor=actor,
                title=title,
                timestamp=timestamp,
                sensitivity=sensitivity,
                tags=_merge_tags(["policy_archive_only", "reopened_by_self"], extra_tags),
            )
            return {
                "mode": "reopen",
                "inbox_path": rel if created else "",
                "archive_path": "",
                "created_inbox": created,
                "created_archive": False,
            }
        rel, created = ingest_text(
            workspace,
            full_body,
            source=source,
            actor=actor,
            title=title,
            timestamp=timestamp,
            sensitivity=sensitivity,
            tags=_merge_tags(["policy_archive_only"], extra_tags),
            direct_archive=True,
        )
        return {
            "mode": "archive_direct",
            "inbox_path": "",
            "archive_path": rel if created else "",
            "created_inbox": False,
            "created_archive": created,
        }

    # 4. Unassessed group (no policy yet):
    #    - <= 40 msgs (and not forced by multi-day aggregate): full lossless into inbox/ with a 1-line policy hint
    #    - > 40 msgs (or multi-day aggregate > 40): full lossless into archive/ + ONE compact recent-30 sample into inbox/
    if not force_sample and len(all_lines) <= UNASSESSED_SAMPLE_TRIGGER_MSGS:
        unassessed_banner = (
            f"> **未定策略群聊**（`{channel}:{chat_id}` · {chat_name}）："
            "尚未设置关注策略。若已能判断该群与我的相关性，请顺手调用 `set_chat_policy` 定档"
            "（`full` 全量 / `mentions_only` 仅发言或@唤醒 / `archive_only` 纯冷归档），避免无关群聊反复唤醒。\n\n"
        )
        rel, created = ingest_text(
            workspace,
            unassessed_banner + full_body,
            source=source,
            actor=actor,
            title=title,
            timestamp=timestamp,
            sensitivity=sensitivity,
            tags=_merge_tags(["unassessed_group"], extra_tags),
        )
        return {
            "mode": "inbox",
            "inbox_path": rel if created else "",
            "archive_path": "",
            "created_inbox": created,
            "created_archive": False,
        }

    arch_rel, arch_created = ingest_text(
        workspace,
        full_body,
        source=source,
        actor=actor,
        title=title,
        timestamp=timestamp,
        sensitivity=sensitivity,
        tags=_merge_tags(["unassessed_group", "full_archive_for_sample"], extra_tags),
        direct_archive=True,
    )
    if not arch_created and not extra_archive_paths:
        return {
            "mode": "sample",
            "inbox_path": "",
            "archive_path": "",
            "created_inbox": False,
            "created_archive": False,
        }

    sample_body = build_exploration_sample_body(
        channel=channel,
        chat_id=chat_id,
        chat_name=chat_name,
        date_label=date_label,
        participation_fact=participation_fact,
        archive_rel_path=arch_rel,
        all_lines=all_lines,
        highlight_indices=highlight_indices,
        earlier_highlight_lines=earlier_highlight_lines,
        extra_archive_paths=extra_archive_paths,
        total_batch_msgs=total_batch_msgs,
        total_batch_days=total_batch_days,
        top_senders=top_senders,
    )
    sample_rel, sample_created = ingest_text(
        workspace,
        sample_body,
        source=f"{source}_sample",
        actor="other",
        title=sample_title,
        timestamp=timestamp,
        sensitivity=sensitivity,
        tags=_merge_tags(["exploration_sample"], extra_tags),
    )
    return {
        "mode": "sample",
        "inbox_path": sample_rel if sample_created else "",
        "archive_path": arch_rel,
        "created_inbox": sample_created,
        "created_archive": arch_created,
    }
