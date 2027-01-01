"""Source-agnostic ingestion into workspace/inbox/ with provenance metadata & deduplication."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from better_me.workspace import Workspace, atomic_write_text


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse simple YAML-like frontmatter delimited by --- lines (supports LF and CRLF)."""
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    if not norm.startswith("---\n"):
        return {}, text
    end = norm.find("\n---\n", 4)
    body_offset = 5
    if end == -1:
        if norm.endswith("\n---"):
            end = len(norm) - 4
            body_offset = 4
        else:
            return {}, text
    raw_meta = norm[4:end]
    body = norm[end + body_offset :]
    meta: dict[str, Any] = {}
    for line in raw_meta.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        meta[k.strip()] = v.strip()
    return meta, body


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", value.strip()).strip("-").lower()
    return cleaned[:40] or "note"


def _content_fingerprint(source: str, actor: str, content: str) -> str:
    h = hashlib.sha256()
    h.update(f"{source}|{actor}|{content.strip()}".encode("utf-8"))
    return h.hexdigest()[:12]


_FP_FILENAME_RE = re.compile(r"-([0-9a-f]{12})\.md$")


def _fingerprint_index_path(workspace: Workspace) -> Path:
    return workspace.root / ".state" / "fingerprints.json"


def _load_or_build_fingerprint_index(workspace: Workspace) -> dict[str, str]:
    idx_path = _fingerprint_index_path(workspace)
    if idx_path.is_file():
        try:
            data = json.loads(idx_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
        except (json.JSONDecodeError, OSError):
            pass
    index: dict[str, str] = {}
    for directory in (workspace.inbox_dir, workspace.archive_dir):
        if not directory.exists():
            continue
        for path in directory.rglob("*.md"):
            m = _FP_FILENAME_RE.search(path.name)
            if m:
                index[m.group(1)] = path.relative_to(workspace.root).as_posix()
    atomic_write_text(idx_path, json.dumps(index, ensure_ascii=False))
    return index


def _already_ingested(workspace: Workspace, fingerprint: str) -> str | None:
    """O(1) deduplication backed by .state/fingerprints.json (auto-rebuilds if stale/moved)."""
    index = _load_or_build_fingerprint_index(workspace)
    cached_rel = index.get(fingerprint)
    if cached_rel:
        if (workspace.root / cached_rel).is_file():
            return cached_rel
        # File may have been moved (e.g., archived manually) — check once and refresh entry
        for directory in (workspace.inbox_dir, workspace.archive_dir):
            if not directory.exists():
                continue
            for path in directory.rglob(f"*-{fingerprint}.md"):
                rel = path.relative_to(workspace.root).as_posix()
                index[fingerprint] = rel
                atomic_write_text(_fingerprint_index_path(workspace), json.dumps(index, ensure_ascii=False))
                return rel
        index.pop(fingerprint, None)
        atomic_write_text(_fingerprint_index_path(workspace), json.dumps(index, ensure_ascii=False))
    return None


def ingest_text(
    workspace: Workspace,
    content: str,
    *,
    source: str = "manual",
    actor: str = "user",
    title: str = "",
    timestamp: str | None = None,
    sensitivity: str = "normal",
    tags: list[str] | None = None,
    deduplicate: bool = True,
    direct_archive: bool = False,
) -> tuple[str, bool]:
    """Write a provenance-tagged observation into inbox/ (or directly into archive/YYYY-MM/ when direct_archive=True).

    Returns (relative_path, created). If deduplicated, created is False.
    """
    workspace.inbox_dir.mkdir(parents=True, exist_ok=True)
    actor_clean = actor.strip().lower()
    if actor_clean not in ("user", "other", "system"):
        raise ValueError(f"Invalid external ingest actor: {actor!r}. Expected user|other|system.")

    sensitivity_clean = sensitivity.strip().lower()
    if sensitivity_clean not in ("normal", "private", "local_only"):
        raise ValueError(f"Invalid sensitivity: {sensitivity!r}. Expected normal|private|local_only.")

    fp = _content_fingerprint(source, actor_clean, content)
    with workspace.file_lock("fingerprints"):
        if deduplicate:
            existing = _already_ingested(workspace, fp)
            if existing is not None:
                return existing, False

        ts = timestamp or datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        ts_prefix = re.sub(r"[^0-9]", "", ts)[:14] or datetime.now().strftime("%Y%m%d%H%M%S")
        slug = _slugify(title or source)
        filename = f"{ts_prefix}-{slug}-{fp}.md"
        if direct_archive:
            m_bucket = re.match(r"(\d{4}-\d{2})", ts)
            bucket = m_bucket.group(1) if m_bucket else datetime.now().strftime("%Y-%m")
            target_dir = workspace.archive_dir / bucket
            target_dir.mkdir(parents=True, exist_ok=True)
            dest = target_dir / filename
        else:
            dest = workspace.inbox_dir / filename

        def _fm_safe(val: str) -> str:
            return " ".join(str(val).replace("\r", " ").replace("\n", " ").split())

        meta_lines = [
            "---",
            f"timestamp: {_fm_safe(ts)}",
            f"source: {_fm_safe(source)}",
            f"actor: {_fm_safe(actor_clean)}",
            f"sensitivity: {_fm_safe(sensitivity_clean)}",
            f"fingerprint: {_fm_safe(fp)}",
        ]
        if title:
            safe_title = _fm_safe(title)
            if safe_title:
                meta_lines.append(f"title: {safe_title}")
        if tags:
            safe_tags = [_fm_safe(t).replace(",", " ") for t in tags if _fm_safe(t)]
            if safe_tags:
                meta_lines.append(f"tags: {', '.join(safe_tags)}")
        meta_lines.append("---")

        full_text = "\n".join(meta_lines) + "\n\n" + content.strip() + "\n"
        atomic_write_text(dest, full_text)
        rel_out = dest.relative_to(workspace.root).as_posix()
        index = _load_or_build_fingerprint_index(workspace)
        index[fp] = rel_out
        atomic_write_text(_fingerprint_index_path(workspace), json.dumps(index, ensure_ascii=False))
        return rel_out, True


def ingest_file(
    workspace: Workspace,
    file_path: Path,
    *,
    source: str | None = None,
    actor: str = "user",
    sensitivity: str = "normal",
    timestamp: str | None = None,
) -> list[tuple[str, bool]]:
    """Ingest a local file (.md, .txt, .json, .jsonl) into workspace/inbox/."""
    path = file_path.expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Input file not found: {path}")

    src_label = source or f"file:{path.name}"
    suffix = path.suffix.lower()
    raw = path.read_text(encoding="utf-8")

    if suffix == ".jsonl":
        results: list[tuple[str, bool]] = []
        for idx, line in enumerate(raw.splitlines(), start=1):
            if not line.strip():
                continue
            obj = json.loads(line)
            content = str(obj.get("content") or obj.get("text") or json.dumps(obj, ensure_ascii=False))
            item_res = ingest_text(
                workspace,
                content,
                source=str(obj.get("source", src_label)),
                actor=str(obj.get("actor", actor)),
                title=str(obj.get("title", f"{path.stem}-{idx}")),
                timestamp=obj.get("timestamp") or timestamp,
                sensitivity=str(obj.get("sensitivity", sensitivity)),
            )
            results.append(item_res)
        return results

    if suffix == ".json":
        obj = json.loads(raw)
        if isinstance(obj, list):
            results = []
            for idx, entry in enumerate(obj, start=1):
                if isinstance(entry, dict):
                    content = str(entry.get("content") or entry.get("text") or json.dumps(entry, ensure_ascii=False))
                    results.append(
                        ingest_text(
                            workspace,
                            content,
                            source=str(entry.get("source", src_label)),
                            actor=str(entry.get("actor", actor)),
                            title=str(entry.get("title", f"{path.stem}-{idx}")),
                            timestamp=entry.get("timestamp") or timestamp,
                            sensitivity=str(entry.get("sensitivity", sensitivity)),
                        )
                    )
                else:
                    results.append(
                        ingest_text(
                            workspace,
                            str(entry),
                            source=src_label,
                            actor=actor,
                            title=f"{path.stem}-{idx}",
                            timestamp=timestamp,
                            sensitivity=sensitivity,
                        )
                    )
            return results
        if isinstance(obj, dict):
            content = str(obj.get("content") or obj.get("text") or json.dumps(obj, ensure_ascii=False, indent=2))
            return [
                ingest_text(
                    workspace,
                    content,
                    source=str(obj.get("source", src_label)),
                    actor=str(obj.get("actor", actor)),
                    title=str(obj.get("title", path.stem)),
                    timestamp=obj.get("timestamp") or timestamp,
                    sensitivity=str(obj.get("sensitivity", sensitivity)),
                )
            ]

    return [
        ingest_text(
            workspace,
            raw,
            source=src_label,
            actor=actor,
            title=path.stem,
            timestamp=timestamp,
            sensitivity=sensitivity,
        )
    ]


def record_user_feedback(
    workspace: Workspace,
    item_id: str,
    *,
    action: str,
    note: str = "",
    deliver_after: str = "",
) -> dict[str, Any]:
    """Record user response to an outbox item and feed it back into telemetry + inbox."""
    now_dt = datetime.now(timezone.utc).astimezone()
    now_iso = now_dt.isoformat(timespec="seconds")
    status_map = {
        "accept": "resolved",
        "done": "resolved",
        "reply": "resolved",
        "edit": "resolved",
        "dismiss": "dismissed",
        "ignore": "dismissed",
        "defer": "deferred",
    }
    new_status = status_map.get(action, "resolved")
    with workspace.file_lock("outbox"):
        item = workspace.get_outbox_item(item_id)
        if action == "defer" and deliver_after.strip():
            raw_da = deliver_after.strip()
            try:
                target_dt = datetime.fromisoformat(raw_da)
                if target_dt.tzinfo is None:
                    target_dt = target_dt.replace(tzinfo=now_dt.tzinfo)
                if target_dt > now_dt:
                    new_status = "pending"
                    item.deliver_after = raw_da
                    item.delivery_mode = "push"
            except ValueError:
                pass
        item.status = new_status
        item.feedback = {"action": action, "note": note, "recorded_at": now_iso}
        atomic_write_text(
            workspace._outbox_item_path(item.id),
            json.dumps(item.to_dict(), ensure_ascii=False, indent=2),
        )

    workspace.append_telemetry(
        "feedback",
        {
            "outbox_id": item.id,
            "outbox_kind": item.kind,
            "title": item.title,
            "related_thread": item.related_thread,
            "action": action,
            "note": note,
        },
    )

    inbox_rel = ""
    if action in ("accept", "done", "reply", "edit", "dismiss", "defer"):
        fb_body = (
            f"我对 Better Me 发出的「{item.title}」（id={item.id}, kind={item.kind}）给出了反馈：\n"
            f"- 动作：{action}\n"
            f"- 说明：{note or '（无补充说明）'}\n"
        )
        if item.related_thread:
            fb_body += f"- 关联线程：{item.related_thread}\n"
        inbox_rel, _ = ingest_text(
            workspace,
            fb_body,
            source="user_feedback",
            actor="user",
            title=f"feedback-{item.id}",
            deduplicate=False,
        )

    workspace.snapshot(f"feedback({action}): {item.title}")
    return {"item": item.to_dict(), "inbox_path": inbox_rel}
