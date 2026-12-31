"""Real-voice few-shot sampler for Better Me.

Extracts the user's actual historical IM utterances (with preceding context and
multi-bubble cadence) from immutable archive/ & inbox/ files so external reply
drafts match how the user genuinely talks to specific people and circles—without
relying on hardcoded anti-AI-phrase blacklists.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from statistics import median
from typing import Any

from better_me.guard import check_privacy_for_model, sanitize_for_model
from better_me.index import TimelineIndex
from better_me.ingest import parse_frontmatter
from better_me.people import PeopleGraph
from better_me.workspace import Workspace


_CHAT_LINE_RE = re.compile(
    r"^\s*-\s*\[(?P<ts>[^\]]+)\]\s*"
    r"(?P<speaker>\*\*[^*]+\*\*|[^:：\n(（]+?)"
    r"(?P<reply>\s*[\(（]回复[^\)）]+[\)）])?"
    r"\s*[:：]\s*(?P<text>.*)$"
)

_SELF_SPEAKERS = {"我", "我（本人）", "本人", "me", "self"}

_NOISE_TOKEN_RE = re.compile(
    r"\[(?:图片|语音|表情|动画表情|文件|视频|卡片消息|转账|红包|位置|名片|链接|小程序|拍一拍|系统消息|已撤回|撤回了一条消息|消息|引用|合并转发|聊天记录)[^\]]*\]"
)
_OCR_SUFFIX_RE = re.compile(r"\[(?:图片|截图)OCR[^\]]*\].*$", re.DOTALL)
_INLINE_QUOTE_RE = re.compile(r"^[（(]回复\s+[^）)]+[）)]\s*")

_MAX_SCAN_FILES_GENERAL = 80
_MAX_FILE_BYTES = 1_500_000


@dataclass
class _ParsedMessage:
    ts: str
    speaker: str
    is_self: bool
    reply_hint: str
    text: str


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip()).casefold()


def _clean_user_utterance(raw_text: str) -> str:
    """Strip OCR dumps and pure media placeholders while keeping genuine typed phrasing intact."""
    txt = _OCR_SUFFIX_RE.sub("", raw_text or "").strip()
    txt = _INLINE_QUOTE_RE.sub("", txt).strip()
    # Keep [语音转写] spoken words (just strip the tag marker) since spoken transcript reflects voice
    txt = txt.replace("[语音转写]", "").strip()
    stripped_no_media = _NOISE_TOKEN_RE.sub("", txt).strip()
    if not stripped_no_media:
        return ""
    return stripped_no_media


def _parse_chat_document(raw: str) -> tuple[dict[str, Any], str, str, bool, list[_ParsedMessage]]:
    """Parse an archive/inbox Markdown document into (frontmatter, chat_title, session_hint, is_p2p, messages)."""
    meta, body = parse_frontmatter(raw)
    lines = body.splitlines()
    chat_title = str(meta.get("title") or "").strip()
    session_hint = ""
    is_p2p = False
    explicit_group = False

    source_low = str(meta.get("source") or "").lower()
    tags_raw = str(meta.get("tags") or "").lower()
    if "p2p" in source_low or "p2p" in tags_raw:
        is_p2p = True

    messages: list[_ParsedMessage] = []
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if s.startswith("# ") and not messages:
            heading = s[2:].strip()
            if heading:
                chat_title = heading
            if "私聊" in heading:
                is_p2p = True
            elif "群聊" in heading or "群" in heading:
                explicit_group = True
            continue
        if not messages and (
            s.startswith("- chat_id:")
            or s.startswith("- session:")
            or s.startswith("- 日期")
            or s.startswith("- 客观参与事实")
        ):
            if s.startswith("- chat_id:") or s.startswith("- session:"):
                val = s.split(":", 1)[1].strip().strip("`")
                session_hint = val
                if "@chatroom" in val.lower():
                    explicit_group = True
                elif s.startswith("- session:") and val:
                    is_p2p = True
            elif "群人数" in s:
                explicit_group = True
            continue

        m = _CHAT_LINE_RE.match(line)
        if m:
            speaker_raw = (m.group("speaker") or "").strip()
            speaker_clean = speaker_raw.strip("*").strip()
            is_self = speaker_raw == "**我**" or speaker_clean.casefold() in _SELF_SPEAKERS
            messages.append(
                _ParsedMessage(
                    ts=(m.group("ts") or "").strip(),
                    speaker="我" if is_self else speaker_clean,
                    is_self=is_self,
                    reply_hint=(m.group("reply") or "").strip(),
                    text=(m.group("text") or "").strip(),
                )
            )
            continue

        # Multi-line continuation of the active chat message
        if messages and not s.startswith("#") and s != "---":
            cur = messages[-1]
            if len(cur.text) < 600:
                cur.text = f"{cur.text}\n{s}"

    if explicit_group:
        is_p2p = False
    elif not is_p2p and messages:
        other_speakers = {_norm(msg.speaker) for msg in messages if not msg.is_self and msg.speaker}
        if len(other_speakers) == 1:
            is_p2p = True

    return meta, chat_title, session_hint, is_p2p, messages


def _extract_turns(
    messages: list[_ParsedMessage],
    *,
    meta: dict[str, Any],
    chat_title: str,
    is_p2p: bool,
    rel_path: str,
    tier: str,
    filter_speakers: set[str] | None = None,
    max_turns_per_file: int = 4,
) -> list[dict[str, Any]]:
    """Group consecutive self messages into natural reply turns with preceding context."""
    turns: list[dict[str, Any]] = []
    n = len(messages)
    i = 0
    date_fallback = str(meta.get("timestamp") or "")[:10]
    if not date_fallback:
        dm = re.search(r"(\d{4})(\d{2})(\d{2})", rel_path)
        if dm:
            date_fallback = f"{dm.group(1)}-{dm.group(2)}-{dm.group(3)}"
    source = str(meta.get("source") or "").strip() or "archive"

    while i < n:
        if not messages[i].is_self:
            i += 1
            continue

        # Capture up to 2 preceding non-self lines for conversational context
        prec_msgs: list[_ParsedMessage] = []
        j = i - 1
        while j >= 0 and len(prec_msgs) < 2 and not messages[j].is_self:
            prec_msgs.append(messages[j])
            j -= 1
        prec_msgs.reverse()

        # Group consecutive self bubbles (cap 5 per turn)
        bubbles: list[str] = []
        reply_hints: list[str] = []
        first_ts = messages[i].ts
        while i < n and messages[i].is_self:
            cleaned = _clean_user_utterance(messages[i].text)
            if cleaned:
                bubbles.append(cleaned[:280])
            if messages[i].reply_hint:
                reply_hints.append(messages[i].reply_hint)
            i += 1

        if not bubbles:
            continue

        # In group chats matched by person, ensure this turn actually interacts with the target person
        if filter_speakers:
            prec_speakers = {_norm(pm.speaker) for pm in prec_msgs}
            joined_hints = _norm(" ".join(reply_hints) + " " + " ".join(bubbles))
            matched = any(
                (t in prec_speakers) or any(t in ps for ps in prec_speakers if t) or (t in joined_hints)
                for t in filter_speakers
                if len(t) >= 2
            )
            if not matched:
                continue

        preceding_formatted = [
            f"{pm.speaker}: {_clean_user_utterance(pm.text)[:160] or pm.text[:160]}"
            for pm in prec_msgs
            if (pm.text or "").strip()
        ]
        turn_date = first_ts[:10] if re.match(r"\d{4}-\d{2}-\d{2}", first_ts) else date_fallback
        turns.append(
            {
                "tier": tier,
                "source": source,
                "chat": chat_title[:80],
                "date": turn_date,
                "is_p2p": is_p2p,
                "preceding": preceding_formatted,
                "my_bubbles": bubbles[:5],
                "path": rel_path,
            }
        )

    # Keep the most recent turns from this file
    if len(turns) > max_turns_per_file:
        turns = turns[-max_turns_per_file:]
    return turns


_NON_IM_VOICE_SOURCE_PREFIXES = (
    "agent:",
    "git:",
    "doc:",
    "audio:",
    "mobile:",
    "user_feedback",
    "system",
)


def _is_im_voice_source(source: str, rel_path: str) -> bool:
    """Return True if a timeline document comes from genuine human IM rather than coding agents/git/system logs."""
    s = _norm(source)
    p = _norm(rel_path)
    for prefix in _NON_IM_VOICE_SOURCE_PREFIXES:
        if s.startswith(prefix):
            return False
    if "agent-" in p and not ("wechat" in s or "feishu" in s):
        return False
    return True


def _matches_channel(channel_filter: str, source: str, rel_path: str) -> bool:
    if not _is_im_voice_source(source, rel_path):
        return False
    ch = _norm(channel_filter)
    if not ch:
        return True
    s = _norm(source)
    p = _norm(rel_path)
    if ch in ("wechat", "wx", "微信"):
        return "wechat" in s or "wechat" in p
    if ch in ("feishu", "lark", "飞书"):
        return "feishu" in s or "feishu" in p
    return ch in s or ch in p


def _header_matches_terms(chat_title: str, session_hint: str, rel_path: str, terms: set[str]) -> bool:
    haystack = _norm(f"{chat_title} {session_hint} {rel_path}")
    for t in terms:
        if len(t) >= 2 and t in haystack:
            return True
    return False


def _compute_style_stats(turns: list[dict[str, Any]]) -> dict[str, Any]:
    im_turns = [t for t in turns if t.get("tier") != "user_notes" and t.get("my_bubbles")]
    if not im_turns:
        return {
            "turns_count": 0,
            "bubbles_count": 0,
            "summary": "暂无足够 IM 聊天原话统计样本。",
        }

    turn_lengths: list[int] = []
    bubble_lengths: list[int] = []
    multi_bubble_turns = 0
    em_dash_turns = 0
    semicolon_turns = 0
    bold_turns = 0
    trailing_period_bubbles = 0

    for t in im_turns:
        bubbles: list[str] = list(t["my_bubbles"])
        if len(bubbles) >= 2:
            multi_bubble_turns += 1
        joined = "\n".join(bubbles)
        turn_lengths.append(sum(len(b) for b in bubbles))
        if "——" in joined:
            em_dash_turns += 1
        if "；" in joined or ";" in joined:
            semicolon_turns += 1
        if "**" in joined:
            bold_turns += 1
        for b in bubbles:
            bubble_lengths.append(len(b))
            if b.rstrip().endswith("。"):
                trailing_period_bubbles += 1

    n_turns = len(im_turns)
    n_bubbles = len(bubble_lengths)
    med_turn = int(round(median(turn_lengths))) if turn_lengths else 0
    med_bubble = int(round(median(bubble_lengths))) if bubble_lengths else 0
    avg_bubbles = round(n_bubbles / n_turns, 1) if n_turns else 0.0
    multi_rate = int(round(100 * multi_bubble_turns / n_turns)) if n_turns else 0
    period_rate = int(round(100 * trailing_period_bubbles / n_bubbles)) if n_bubbles else 0

    summary = (
        f"基于 {n_turns} 组真实回复：单次回复中位 {med_turn} 字、单条气泡中位 {med_bubble} 字、"
        f"平均连发 {avg_bubbles} 条（{multi_rate}% 拆多条发送）；"
        f"破折号 {em_dash_turns} 次、分号 {semicolon_turns} 次、Markdown 加粗 {bold_turns} 次、句尾句号率 {period_rate}%。"
    )
    return {
        "turns_count": n_turns,
        "bubbles_count": n_bubbles,
        "median_turn_chars": med_turn,
        "median_bubble_chars": med_bubble,
        "avg_bubbles_per_turn": avg_bubbles,
        "multi_bubble_pct": multi_rate,
        "em_dash_turns": em_dash_turns,
        "semicolon_turns": semicolon_turns,
        "markdown_bold_turns": bold_turns,
        "trailing_period_pct": period_rate,
        "summary": summary,
    }


def _load_voice_lessons(
    workspace: Workspace,
    *,
    target_terms: set[str],
    circles: list[str],
    is_local_model: bool,
    limit: int = 5,
) -> list[dict[str, str]]:
    """Surface recent voice_check outcomes from telemetry/outcomes.jsonl (target matches first)."""
    path = workspace.telemetry_dir / "outcomes.jsonl"
    if not path.is_file():
        return []
    voice_rows: list[dict[str, Any]] = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and str(obj.get("kind") or "").lower() == "voice_check":
            voice_rows.append(obj)
    if not voice_rows:
        return []

    voice_rows.reverse()  # newest first
    prioritized: list[dict[str, Any]] = []
    general: list[dict[str, Any]] = []
    match_keys = {t for t in target_terms if len(t) >= 2} | {_norm(c) for c in circles if c}

    for rec in voice_rows:
        hay = _norm(f"{rec.get('topic', '')} {rec.get('lesson', '')} {rec.get('actual', '')}")
        if match_keys and any(k in hay for k in match_keys):
            prioritized.append(rec)
        else:
            general.append(rec)

    selected = (prioritized + general)[: max(1, limit)]
    out: list[dict[str, str]] = []
    for rec in selected:
        lesson_txt, _ = sanitize_for_model(str(rec.get("lesson") or ""), is_local_model=is_local_model)
        actual_txt, _ = sanitize_for_model(str(rec.get("actual") or ""), is_local_model=is_local_model)
        topic_txt, _ = sanitize_for_model(str(rec.get("topic") or ""), is_local_model=is_local_model)
        out.append(
            {
                "topic": topic_txt[:100],
                "verdict": str(rec.get("verdict") or ""),
                "actual_example": actual_txt[:220],
                "lesson": lesson_txt[:240],
            }
        )
    return out


def sample_user_messages(
    workspace: Workspace,
    *,
    index: TimelineIndex | None = None,
    people: PeopleGraph | None = None,
    target: str = "",
    channel: str = "",
    circle: str = "",
    limit: int = 10,
    is_local_model: bool = False,
) -> dict[str, Any]:
    """Sample real historical user utterances with 3-tier fallback (target -> same circle -> channel general)."""
    max_turns = max(1, min(20, int(limit or 10)))
    idx = index or TimelineIndex(workspace)
    pg = people or PeopleGraph(workspace)

    target_clean = (target or "").strip()
    channel_clean = (channel or "").strip()
    circle_clean = (circle or "").strip()

    target_person: dict[str, Any] | None = None
    target_terms: set[str] = set()
    effective_circles: list[str] = []
    recorded_style = ""

    if circle_clean:
        effective_circles.append(circle_clean)

    if target_clean:
        target_terms.add(_norm(target_clean))
        lookup = pg.lookup_person(
            target_clean,
            depth=1,
            include_timeline=False,
            is_local_model=is_local_model,
        )
        if lookup.get("ok") and lookup.get("person"):
            target_person = lookup["person"]
            recorded_style = str(target_person.get("communication_style") or "").strip()
            if target_person.get("canonical_name"):
                target_terms.add(_norm(str(target_person["canonical_name"])))
            for al in target_person.get("aliases") or []:
                if al:
                    target_terms.add(_norm(str(al)))
            ids = target_person.get("identities") or {}
            for key in ("wechat_id", "feishu_open_id"):
                for val in ids.get(key) or []:
                    if val:
                        target_terms.add(_norm(str(val)))
            for c in target_person.get("circles") or []:
                if c and c not in effective_circles:
                    effective_circles.append(str(c))

    # Gather newest-first workspace timeline files (archive/ + inbox/)
    archive_files = sorted(
        [p for p in workspace.list_files("archive") if p.endswith(".md")],
        reverse=True,
    )
    inbox_files = sorted(
        [p for p in workspace.list_files("inbox") if p.endswith(".md")],
        reverse=True,
    )
    all_timeline_files = inbox_files + archive_files

    parsed_cache: dict[str, tuple[dict[str, Any], str, str, bool, list[_ParsedMessage]] | None] = {}

    def _load_file(rel: str) -> tuple[dict[str, Any], str, str, bool, list[_ParsedMessage]] | None:
        if rel in parsed_cache:
            return parsed_cache[rel]
        full = workspace.root / rel
        try:
            st = full.stat()
            if not full.is_file() or st.st_size > _MAX_FILE_BYTES:
                parsed_cache[rel] = None
                return None
            raw = full.read_text(encoding="utf-8", errors="replace")
        except OSError:
            parsed_cache[rel] = None
            return None
        meta, chat_title, session_hint, is_p2p, msgs = _parse_chat_document(raw)
        privacy = check_privacy_for_model(meta, is_local_model=is_local_model, rel_path=rel)
        if not privacy.allowed:
            parsed_cache[rel] = None
            return None
        parsed_cache[rel] = (meta, chat_title, session_hint, is_p2p, msgs)
        return parsed_cache[rel]

    def _find_candidate_files_for_terms(terms: set[str], max_candidates: int = 40) -> list[str]:
        found: list[str] = []
        seen: set[str] = set()

        def _add(p: str) -> None:
            if p not in seen and p.endswith(".md") and (p.startswith("archive/") or p.startswith("inbox/")):
                seen.add(p)
                found.append(p)

        # 1. Direct filename hits (newest first)
        for rel in all_timeline_files:
            rel_low = _norm(rel)
            if any(len(t) >= 2 and t in rel_low for t in terms):
                _add(rel)
                if len(found) >= max_candidates:
                    return found

        # 2. Fast FTS5 search on up to 5 top terms
        ranked_terms = sorted([t for t in terms if len(t) >= 2], key=len, reverse=True)[:5]
        for term in ranked_terms:
            for scope in ("archive", "inbox"):
                hits = idx.search(
                    term,
                    scope=scope,
                    source=channel_clean,
                    limit=15,
                    is_local_model=is_local_model,
                )
                for h in hits:
                    _add(str(h.get("path") or ""))
                    if len(found) >= max_candidates:
                        return found

        # 3. Also inspect newest 25 inbox/archive files in case index or filename missed
        for rel in all_timeline_files[:25]:
            _add(rel)
            if len(found) >= max_candidates:
                break
        return found

    collected: list[dict[str, Any]] = []
    seen_turn_keys: set[tuple[str, tuple[str, ...]]] = set()

    def _append_turns(new_turns: list[dict[str, Any]]) -> None:
        for t in new_turns:
            key = (t["path"], tuple(t["my_bubbles"]))
            if key in seen_turn_keys:
                continue
            seen_turn_keys.add(key)
            collected.append(t)
            if len(collected) >= max_turns:
                break

    # ── Tier 1: Direct history with target person/chat ──
    tier_counts = {"target_direct": 0, "same_circle": 0, "channel_general": 0, "user_notes": 0}
    if target_terms:
        p2p_turns: list[dict[str, Any]] = []
        group_turns: list[dict[str, Any]] = []
        for rel in _find_candidate_files_for_terms(target_terms):
            loaded = _load_file(rel)
            if not loaded:
                continue
            meta, chat_title, session_hint, is_p2p, msgs = loaded
            if not msgs or not _matches_channel(channel_clean, str(meta.get("source") or ""), rel):
                continue
            header_hit = _header_matches_terms(chat_title, session_hint, rel, target_terms)
            if header_hit and is_p2p:
                p2p_turns.extend(
                    _extract_turns(
                        msgs,
                        meta=meta,
                        chat_title=chat_title,
                        is_p2p=True,
                        rel_path=rel,
                        tier="target_direct",
                    )
                )
            elif header_hit:
                group_turns.extend(
                    _extract_turns(
                        msgs,
                        meta=meta,
                        chat_title=chat_title,
                        is_p2p=False,
                        rel_path=rel,
                        tier="target_direct",
                    )
                )
            else:
                group_turns.extend(
                    _extract_turns(
                        msgs,
                        meta=meta,
                        chat_title=chat_title,
                        is_p2p=is_p2p,
                        rel_path=rel,
                        tier="target_direct",
                        filter_speakers=target_terms,
                    )
                )
        before = len(collected)
        _append_turns(p2p_turns + group_turns)
        tier_counts["target_direct"] = len(collected) - before

    # ── Tier 2: Same-circle peers (e.g. other clients or friends) ──
    if len(collected) < max_turns and effective_circles:
        peer_terms: set[str] = set()
        target_pid = str(target_person.get("id") or "") if target_person else ""
        for c in effective_circles[:2]:
            net = pg.query_network(circle=c, limit=15, is_local_model=is_local_model)
            for p in net.get("people") or []:
                if target_pid and str(p.get("id") or "") == target_pid:
                    continue
                if p.get("canonical_name"):
                    peer_terms.add(_norm(str(p["canonical_name"])))
                for al in p.get("aliases") or []:
                    if al:
                        peer_terms.add(_norm(str(al)))
                ids = p.get("identities") or {}
                for key in ("wechat_id", "feishu_open_id"):
                    for val in ids.get(key) or []:
                        if val:
                            peer_terms.add(_norm(str(val)))
        peer_terms -= target_terms

        if peer_terms:
            before = len(collected)
            peer_p2p: list[dict[str, Any]] = []
            peer_grp: list[dict[str, Any]] = []
            for rel in _find_candidate_files_for_terms(peer_terms, max_candidates=35):
                loaded = _load_file(rel)
                if not loaded:
                    continue
                meta, chat_title, session_hint, is_p2p, msgs = loaded
                if not msgs or not _matches_channel(channel_clean, str(meta.get("source") or ""), rel):
                    continue
                header_hit = _header_matches_terms(chat_title, session_hint, rel, peer_terms)
                if header_hit and is_p2p:
                    peer_p2p.extend(
                        _extract_turns(
                            msgs,
                            meta=meta,
                            chat_title=chat_title,
                            is_p2p=True,
                            rel_path=rel,
                            tier="same_circle",
                            max_turns_per_file=3,
                        )
                    )
                else:
                    peer_grp.extend(
                        _extract_turns(
                            msgs,
                            meta=meta,
                            chat_title=chat_title,
                            is_p2p=is_p2p,
                            rel_path=rel,
                            tier="same_circle",
                            filter_speakers=None if header_hit else peer_terms,
                            max_turns_per_file=2,
                        )
                    )
            _append_turns(peer_p2p + peer_grp)
            tier_counts["same_circle"] = len(collected) - before

    # ── Tier 3: Recent general IM messages (same channel first, then any channel) ──
    if len(collected) < max_turns:
        before = len(collected)
        channels_to_try = [channel_clean, ""] if channel_clean else [""]
        for ch_try in channels_to_try:
            if len(collected) >= max_turns:
                break
            scanned = 0
            for rel in all_timeline_files:
                if scanned >= _MAX_SCAN_FILES_GENERAL or len(collected) >= max_turns:
                    break
                loaded = _load_file(rel)
                if not loaded:
                    continue
                meta, chat_title, _session_hint, is_p2p, msgs = loaded
                if not msgs:
                    continue
                if not _matches_channel(ch_try, str(meta.get("source") or ""), rel):
                    continue
                scanned += 1
                turns = _extract_turns(
                    msgs,
                    meta=meta,
                    chat_title=chat_title,
                    is_p2p=is_p2p,
                    rel_path=rel,
                    tier="channel_general",
                    max_turns_per_file=2,
                )
                _append_turns(turns)
        tier_counts["channel_general"] = len(collected) - before

    # ── Tier 4: Last-resort plain actor=user notes (for minimal replay datasets with no IM logs) ──
    if not collected:
        before = len(collected)
        for rel in all_timeline_files[:30]:
            if len(collected) >= min(5, max_turns):
                break
            full = workspace.root / rel
            try:
                raw = full.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta, body = parse_frontmatter(raw)
            if str(meta.get("actor") or "").strip().lower() != "user":
                continue
            if not _is_im_voice_source(str(meta.get("source") or ""), rel):
                continue
            privacy = check_privacy_for_model(meta, is_local_model=is_local_model, rel_path=rel)
            if not privacy.allowed:
                continue
            excerpt = " ".join(ln.strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("#"))[:260]
            if not excerpt:
                continue
            _append_turns(
                [
                    {
                        "tier": "user_notes",
                        "source": str(meta.get("source") or "manual"),
                        "chat": str(meta.get("title") or rel)[:80],
                        "date": str(meta.get("timestamp") or "")[:10],
                        "is_p2p": False,
                        "preceding": [],
                        "my_bubbles": [excerpt],
                        "path": rel,
                    }
                ]
            )
        tier_counts["user_notes"] = len(collected) - before

    # Sanitize all text fields before returning to model
    sanitized_samples: list[dict[str, Any]] = []
    for item in collected:
        chat_clean, _ = sanitize_for_model(str(item["chat"]), is_local_model=is_local_model)
        prec_clean = [
            sanitize_for_model(p, is_local_model=is_local_model)[0]
            for p in item["preceding"]
        ]
        bub_clean = [
            sanitize_for_model(b, is_local_model=is_local_model)[0]
            for b in item["my_bubbles"]
        ]
        sanitized_samples.append(
            {
                "tier": item["tier"],
                "source": item["source"],
                "chat": chat_clean,
                "date": item["date"],
                "is_p2p": item["is_p2p"],
                "preceding": prec_clean,
                "my_bubbles": bub_clean,
            }
        )

    style_stats = _compute_style_stats(sanitized_samples)
    voice_lessons = _load_voice_lessons(
        workspace,
        target_terms=target_terms,
        circles=effective_circles,
        is_local_model=is_local_model,
    )
    recorded_style_clean, _ = sanitize_for_model(recorded_style, is_local_model=is_local_model)

    im_sample_count = style_stats["turns_count"]
    cold_start_notice = ""
    if im_sample_count < 3:
        cold_start_notice = (
            "当前归档中本人对外的真实聊天原话样本较少（冷启动阶段）。"
            "请采用保守默认口吻：短句直给、自然像真人聊天、禁用 Markdown 加粗/破折号/分号/括号补充和“先肯定—讲道理—二选一”的公文小作文模板；"
            "复杂或高风险议题优先给 1-2 句短消息定调 + 约电话要点。"
        )

    return {
        "ok": True,
        "target": target_clean,
        "resolved_person": target_person.get("canonical_name", "") if target_person else "",
        "circles": effective_circles,
        "recorded_communication_style": recorded_style_clean,
        "tier_counts": tier_counts,
        "style_stats": style_stats,
        "recent_voice_lessons": voice_lessons,
        "cold_start_notice": cold_start_notice,
        "samples": sanitized_samples,
    }
