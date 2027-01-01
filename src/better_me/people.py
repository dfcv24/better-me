"""Scalable local People & Relationship Graph (JSONL source of truth + SQLite FTS/graph index).

Design principles:
- Pure-file Git-auditable source of truth:
    - memory/people/entities.jsonl  (1 compact JSON object per person, sorted by id)
    - memory/people/relations.jsonl (1 compact JSON object per directed edge, sorted deterministically)
- Zero external DB dependencies:
    - Reconstructible SQLite index in workspace/.state/people_graph.db (aliases, identities, FTS5, 1-2 hop graph)
- O(1) hot context:
    - Supports 500 to 50,000+ people without bloating prompt context.
    - Deep prose dossiers live on-demand under memory/people/profiles/<slug>.md for top interactive people only.
- Epistemic & privacy discipline:
    - Separates connector ground truth vs inferred vs user-verified fields.
    - Enforces sensitivity=local_only blocking and cloud secret redaction.
"""

from __future__ import annotations

from collections import deque
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import uuid
import sqlite3
from typing import Any

from better_me.guard import PermissionDeniedError, check_privacy_for_model, sanitize_for_model
from better_me.index import TimelineIndex, tokenize_for_fts
from better_me.workspace import Workspace, atomic_write_text, utc_now_iso


PEOPLE_DIR_REL = "memory/people"
ENTITIES_REL = "memory/people/entities.jsonl"
RELATIONS_REL = "memory/people/relations.jsonl"
MERGE_CANDIDATES_REL = "memory/people/merge_candidates.jsonl"
PROFILES_DIR_REL = "memory/people/profiles"

_GRAPH_SCHEMA_VERSION = "1"
_SLUG_SAFE_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")
_IDENTITY_KEYS = ("feishu_open_id", "wechat_id", "chats", "small_chats", "email", "phone", "other")

# WeChat built-in / non-human system usernames to skip during auto-import
_NON_HUMAN_WECHAT_IDS = {
    "filehelper",
    "weixin",
    "fmessage",
    "floatbottle",
    "medianote",
    "newsapp",
    "qqmail",
    "qmessage",
    "tmessage",
    "weibo",
    "mphelper",
    "brandsessionholder",
    "brandservicesessionholder",
    "notification_messages",
    "notifymessage",
    "chatroom_session_box",
    "opencustomerservicemsg",
    "service_officialaccounts",
    "wechat",
}


def _norm_key(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip()).casefold()


def _dedup_str_list(items: list[str] | tuple[str, ...] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items or []:
        s = str(raw or "").strip()
        if not s:
            continue
        k = _norm_key(s)
        if k not in seen:
            seen.add(k)
            out.append(s)
    return out


def _normalize_identities(raw: dict[str, Any] | None) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        key = str(k or "").strip().lower()
        if not key:
            continue
        if isinstance(v, str):
            vals = [v]
        elif isinstance(v, (list, tuple, set)):
            vals = [str(x) for x in v]
        else:
            continue
        cleaned = _dedup_str_list(vals)
        if cleaned:
            out[key] = cleaned
    return out


def _merge_identities(
    base: dict[str, list[str]],
    incoming: dict[str, list[str]],
    *,
    replace: bool = False,
) -> dict[str, list[str]]:
    if replace:
        return _normalize_identities(incoming)
    merged: dict[str, list[str]] = {k: list(v) for k, v in base.items()}
    for k, vals in incoming.items():
        merged[k] = _dedup_str_list([*merged.get(k, []), *vals])
    return {k: v for k, v in merged.items() if v}


def _make_person_id(canonical_name: str, identities: dict[str, list[str]] | None = None) -> str:
    """Create a deterministic, readable, ASCII-safe person ID."""
    ids = identities or {}
    # Prefer stable external identity hash if available so same name doesn't collide across strangers
    anchor = ""
    for key in ("wechat_id", "feishu_open_id", "email", "phone"):
        vals = ids.get(key) or []
        if vals:
            anchor = f"{key}:{vals[0]}"
            break
    base_slug = re.sub(r"[^a-z0-9]+", "_", canonical_name.strip().lower()).strip("_")[:20]
    seed = anchor or canonical_name.strip() or utc_now_iso()
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]
    if base_slug:
        return f"p_{base_slug}_{digest}"
    return f"p_{digest}"


def _parse_iso_epoch(ts_raw: str) -> int:
    s = (ts_raw or "").strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return 0


def _pick_newer_iso(a: str, b: str) -> str:
    ea, eb = _parse_iso_epoch(a), _parse_iso_epoch(b)
    if eb > ea:
        return b
    return a or b


def is_likely_human_wechat_id(wxid: str) -> bool:
    s = (wxid or "").strip()
    if not s or s == "0":
        return False
    low = s.lower()
    if low in _NON_HUMAN_WECHAT_IDS:
        return False
    if low.startswith(("gh_", "fake_", "qbrowser", "newsapp", "chatroom_")):
        return False
    if low.endswith(("sessionholder", "helper", "@chatroom", "@im.chatroom", "@app", "@stranger", "@kefu.openim")):
        return False
    return True


@dataclass
class PersonEntity:
    id: str
    canonical_name: str
    aliases: list[str] = field(default_factory=list)
    identities: dict[str, list[str]] = field(default_factory=dict)
    circles: list[str] = field(default_factory=list)
    org: str = ""
    role: str = ""
    tags: list[str] = field(default_factory=list)
    how_we_met: str = ""
    communication_style: str = ""
    notes: str = ""
    profile_path: str = ""
    sensitivity: str = "normal"  # normal | private | local_only
    source: str = "pa"  # connector | pa | user
    confidence: str = "inferred"  # verified | inferred
    interaction_count: int = 0
    last_contact_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "canonical_name": self.canonical_name,
            "aliases": _dedup_str_list(self.aliases),
            "identities": _normalize_identities(self.identities),
            "circles": _dedup_str_list(self.circles),
            "org": self.org.strip(),
            "role": self.role.strip(),
            "tags": _dedup_str_list(self.tags),
            "how_we_met": self.how_we_met.strip(),
            "communication_style": self.communication_style.strip(),
            "notes": self.notes.strip(),
            "profile_path": self.profile_path.strip(),
            "sensitivity": self.sensitivity if self.sensitivity in ("normal", "private", "local_only") else "normal",
            "source": self.source.strip() or "pa",
            "confidence": self.confidence if self.confidence in ("verified", "inferred") else "inferred",
            "interaction_count": max(0, int(self.interaction_count or 0)),
            "last_contact_at": self.last_contact_at.strip(),
            "updated_at": self.updated_at.strip() or utc_now_iso(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PersonEntity:
        return cls(
            id=str(data.get("id") or "").strip(),
            canonical_name=str(data.get("canonical_name") or "").strip(),
            aliases=_dedup_str_list(data.get("aliases") or []),
            identities=_normalize_identities(data.get("identities") or {}),
            circles=_dedup_str_list(data.get("circles") or []),
            org=str(data.get("org") or "").strip(),
            role=str(data.get("role") or "").strip(),
            tags=_dedup_str_list(data.get("tags") or []),
            how_we_met=str(data.get("how_we_met") or "").strip(),
            communication_style=str(data.get("communication_style") or "").strip(),
            notes=str(data.get("notes") or "").strip(),
            profile_path=str(data.get("profile_path") or "").strip(),
            sensitivity=str(data.get("sensitivity") or "normal").strip().lower(),
            source=str(data.get("source") or "pa").strip(),
            confidence=str(data.get("confidence") or "inferred").strip().lower(),
            interaction_count=max(0, int(data.get("interaction_count") or 0)),
            last_contact_at=str(data.get("last_contact_at") or "").strip(),
            updated_at=str(data.get("updated_at") or "").strip(),
        )


@dataclass
class PersonRelation:
    from_id: str
    to_id: str
    relation_type: str
    note: str = ""
    evidence: str = ""
    confidence: str = "inferred"  # verified | inferred
    source: str = "pa"
    updated_at: str = ""

    def edge_key(self) -> tuple[str, str, str]:
        return (self.from_id, self.to_id, self.relation_type)

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_id": self.from_id.strip(),
            "to_id": self.to_id.strip(),
            "relation_type": self.relation_type.strip().lower().replace(" ", "_"),
            "note": self.note.strip(),
            "evidence": self.evidence.strip(),
            "confidence": self.confidence if self.confidence in ("verified", "inferred") else "inferred",
            "source": self.source.strip() or "pa",
            "updated_at": self.updated_at.strip() or utc_now_iso(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PersonRelation:
        return cls(
            from_id=str(data.get("from_id") or "").strip(),
            to_id=str(data.get("to_id") or "").strip(),
            relation_type=str(data.get("relation_type") or "knows").strip().lower().replace(" ", "_"),
            note=str(data.get("note") or "").strip(),
            evidence=str(data.get("evidence") or "").strip(),
            confidence=str(data.get("confidence") or "inferred").strip().lower(),
            source=str(data.get("source") or "pa").strip(),
            updated_at=str(data.get("updated_at") or "").strip(),
        )


@dataclass
class MergeCandidate:
    pair_id: str
    left_id: str
    left_name: str
    left_channel: str
    right_id: str
    right_name: str
    right_channel: str
    score: float
    reasons: list[str] = field(default_factory=list)
    status: str = "pending"  # pending | asked | merged | rejected
    outbox_id: str = ""
    note: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pair_id": self.pair_id,
            "left_id": self.left_id,
            "left_name": self.left_name,
            "left_channel": self.left_channel,
            "right_id": self.right_id,
            "right_name": self.right_name,
            "right_channel": self.right_channel,
            "score": round(float(self.score or 0.0), 2),
            "reasons": _dedup_str_list(self.reasons),
            "status": self.status if self.status in ("pending", "asked", "merged", "rejected") else "pending",
            "outbox_id": self.outbox_id.strip(),
            "note": self.note.strip(),
            "updated_at": self.updated_at.strip() or utc_now_iso(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MergeCandidate:
        return cls(
            pair_id=str(data.get("pair_id") or "").strip(),
            left_id=str(data.get("left_id") or "").strip(),
            left_name=str(data.get("left_name") or "").strip(),
            left_channel=str(data.get("left_channel") or "").strip(),
            right_id=str(data.get("right_id") or "").strip(),
            right_name=str(data.get("right_name") or "").strip(),
            right_channel=str(data.get("right_channel") or "").strip(),
            score=float(data.get("score") or 0.0),
            reasons=_dedup_str_list(data.get("reasons") or []),
            status=str(data.get("status") or "pending").strip().lower(),
            outbox_id=str(data.get("outbox_id") or "").strip(),
            note=str(data.get("note") or "").strip(),
            updated_at=str(data.get("updated_at") or "").strip(),
        )


def _pair_id(id_a: str, id_b: str) -> str:
    a, b = sorted([id_a.strip(), id_b.strip()])
    return f"{a}::{b}"


class PeopleGraph:
    """Manages workspace/memory/people/{entities,relations,merge_candidates}.jsonl + SQLite index."""

    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace
        self.entities_path = workspace.root / ENTITIES_REL
        self.relations_path = workspace.root / RELATIONS_REL
        self.candidates_path = workspace.root / MERGE_CANDIDATES_REL
        self.profiles_dir = workspace.root / PROFILES_DIR_REL
        self.db_path = workspace.root / ".state" / "people_graph.db"

    # ── Pure-File JSONL Load / Save (Git-friendly deterministic order) ───

    def load_entities(self) -> dict[str, PersonEntity]:
        if not self.entities_path.is_file():
            return {}
        out: dict[str, PersonEntity] = {}
        for line in self.entities_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                raw = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, dict):
                continue
            ent = PersonEntity.from_dict(raw)
            if ent.id:
                out[ent.id] = ent
        return out

    def load_relations(self) -> list[PersonRelation]:
        if not self.relations_path.is_file():
            return []
        out: dict[tuple[str, str, str], PersonRelation] = {}
        for line in self.relations_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                raw = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, dict):
                continue
            rel = PersonRelation.from_dict(raw)
            if rel.from_id and rel.to_id and rel.relation_type:
                out[rel.edge_key()] = rel
        return sorted(out.values(), key=lambda r: r.edge_key())

    def _save_entities_unlocked(self, entities: dict[str, PersonEntity]) -> None:
        self.entities_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps(entities[pid].to_dict(), ensure_ascii=False, separators=(",", ":"))
            for pid in sorted(entities.keys())
        ]
        content = ("\n".join(lines) + "\n") if lines else ""
        atomic_write_text(self.entities_path, content)

    def _save_relations_unlocked(self, relations: list[PersonRelation]) -> None:
        self.relations_path.parent.mkdir(parents=True, exist_ok=True)
        dedup: dict[tuple[str, str, str], PersonRelation] = {}
        for r in relations:
            if not (r.from_id and r.to_id and r.relation_type and r.from_id != r.to_id):
                continue
            key = r.edge_key()
            prev = dedup.get(key)
            if prev is None:
                dedup[key] = r
            else:
                # Never downgrade a verified edge or drop note/evidence when merging duplicate edges
                best_conf = "verified" if (prev.confidence == "verified" or r.confidence == "verified") else r.confidence
                note_parts = [p for p in (prev.note, r.note) if p]
                ev_parts = [p for p in (prev.evidence, r.evidence) if p]
                dedup[key] = PersonRelation(
                    from_id=r.from_id,
                    to_id=r.to_id,
                    relation_type=r.relation_type,
                    note=" | ".join(dict.fromkeys(note_parts)),
                    evidence=" | ".join(dict.fromkeys(ev_parts)),
                    confidence=best_conf,
                    source=prev.source if prev.confidence == "verified" and r.confidence != "verified" else r.source,
                    updated_at=_pick_newer_iso(prev.updated_at, r.updated_at),
                )
        ordered = sorted(dedup.values(), key=lambda r: r.edge_key())
        lines = [
            json.dumps(r.to_dict(), ensure_ascii=False, separators=(",", ":"))
            for r in ordered
        ]
        content = ("\n".join(lines) + "\n") if lines else ""
        atomic_write_text(self.relations_path, content)

    # ── Reconstructible SQLite Index (.state/people_graph.db) ────────────

    def _connect_unlocked(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS graph_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        row = conn.execute("SELECT value FROM graph_meta WHERE key = 'version'").fetchone()
        if row is None or str(row["value"]) != _GRAPH_SCHEMA_VERSION:
            for tbl in ("people_fts", "person_aliases", "relations", "people"):
                conn.execute(f"DROP TABLE IF EXISTS {tbl}")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS people (
                    id TEXT PRIMARY KEY,
                    canonical_name TEXT NOT NULL,
                    org TEXT NOT NULL,
                    role TEXT NOT NULL,
                    circles_json TEXT NOT NULL,
                    tags_json TEXT NOT NULL,
                    sensitivity TEXT NOT NULL,
                    confidence TEXT NOT NULL,
                    interaction_count INTEGER NOT NULL,
                    last_contact_epoch INTEGER NOT NULL,
                    last_contact_at TEXT NOT NULL,
                    raw_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS person_aliases (
                    alias_norm TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    person_id TEXT NOT NULL,
                    PRIMARY KEY (alias_norm, kind, person_id)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_alias_norm ON person_aliases(alias_norm)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_alias_person ON person_aliases(person_id)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS relations (
                    from_id TEXT NOT NULL,
                    to_id TEXT NOT NULL,
                    relation_type TEXT NOT NULL,
                    note TEXT NOT NULL,
                    evidence TEXT NOT NULL,
                    confidence TEXT NOT NULL,
                    source TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (from_id, to_id, relation_type)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_rel_from ON relations(from_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_rel_to ON relations(to_id)")
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS people_fts USING fts5(
                    person_id UNINDEXED,
                    tokens
                )
                """
            )
            conn.execute(
                "INSERT OR REPLACE INTO graph_meta (key, value) VALUES ('version', ?)",
                (_GRAPH_SCHEMA_VERSION,),
            )
            conn.commit()
        return conn

    def _connect(self) -> sqlite3.Connection:
        with self.workspace.file_lock("people_graph"):
            return self._connect_unlocked()

    def _source_fingerprint(self) -> str:
        parts: list[str] = []
        for p in (self.entities_path, self.relations_path):
            if p.is_file():
                st = p.stat()
                parts.append(f"{p.name}:{st.st_mtime_ns}:{st.st_size}")
            else:
                parts.append(f"{p.name}:0:0")
        return "|".join(parts)

    def _sync_index_unlocked(self, *, force: bool = False) -> dict[str, int]:
        """Rebuild SQLite graph index under caller's people_graph lock whenever JSONL sources change."""
        fp = self._source_fingerprint()
        with closing(self._connect_unlocked()) as conn, conn:
            row = conn.execute("SELECT value FROM graph_meta WHERE key = 'fingerprint'").fetchone()
            if not force and row is not None and str(row["value"]) == fp:
                p_cnt = int(conn.execute("SELECT COUNT(*) FROM people").fetchone()[0])
                r_cnt = int(conn.execute("SELECT COUNT(*) FROM relations").fetchone()[0])
                return {"people": p_cnt, "relations": r_cnt, "rebuilt": 0}

            entities = self.load_entities()
            relations = self.load_relations()

            conn.execute("DELETE FROM people")
            conn.execute("DELETE FROM person_aliases")
            conn.execute("DELETE FROM relations")
            conn.execute("DELETE FROM people_fts")

            for ent in entities.values():
                d = ent.to_dict()
                epoch = _parse_iso_epoch(d["last_contact_at"])
                conn.execute(
                    """
                    INSERT INTO people
                    (id, canonical_name, org, role, circles_json, tags_json, sensitivity,
                     confidence, interaction_count, last_contact_epoch, last_contact_at, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        d["id"],
                        d["canonical_name"],
                        d["org"],
                        d["role"],
                        json.dumps(d["circles"], ensure_ascii=False),
                        json.dumps(d["tags"], ensure_ascii=False),
                        d["sensitivity"],
                        d["confidence"],
                        d["interaction_count"],
                        epoch,
                        d["last_contact_at"],
                        json.dumps(d, ensure_ascii=False),
                    ),
                )

                alias_pairs: list[tuple[str, str]] = [
                    (_norm_key(d["id"]), "id"),
                    (_norm_key(d["canonical_name"]), "name"),
                ]
                for a in d["aliases"]:
                    alias_pairs.append((_norm_key(a), "alias"))
                for id_kind, vals in d["identities"].items():
                    for val in vals:
                        alias_pairs.append((_norm_key(val), f"id:{id_kind}"))

                for norm_val, kind in alias_pairs:
                    if not norm_val:
                        continue
                    conn.execute(
                        "INSERT OR IGNORE INTO person_aliases (alias_norm, kind, person_id) VALUES (?, ?, ?)",
                        (norm_val, kind, d["id"]),
                    )

                id_tokens: list[str] = []
                for vals in d["identities"].values():
                    id_tokens.extend(vals)
                fts_source = " ".join(
                    [
                        d["id"],
                        d["canonical_name"],
                        *d["aliases"],
                        *id_tokens,
                        d["org"],
                        d["role"],
                        *d["circles"],
                        *d["tags"],
                        d["how_we_met"],
                        d["communication_style"],
                        d["notes"],
                    ]
                )
                conn.execute(
                    "INSERT INTO people_fts (person_id, tokens) VALUES (?, ?)",
                    (d["id"], tokenize_for_fts(fts_source)),
                )

            for r in relations:
                rd = r.to_dict()
                conn.execute(
                    """
                    INSERT OR REPLACE INTO relations
                    (from_id, to_id, relation_type, note, evidence, confidence, source, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rd["from_id"],
                        rd["to_id"],
                        rd["relation_type"],
                        rd["note"],
                        rd["evidence"],
                        rd["confidence"],
                        rd["source"],
                        rd["updated_at"],
                    ),
                )

            conn.execute(
                "INSERT OR REPLACE INTO graph_meta (key, value) VALUES ('fingerprint', ?)",
                (fp,),
            )
            conn.commit()
            return {"people": len(entities), "relations": len(relations), "rebuilt": 1}

    def sync_index(self, *, force: bool = False) -> dict[str, int]:
        """Rebuild SQLite graph index under people_graph lock whenever entities.jsonl or relations.jsonl changes."""
        with self.workspace.file_lock("people_graph"):
            return self._sync_index_unlocked(force=force)

    # ── Atomic Mutations ─────────────────────────────────────────────────

    def _find_matching_entity_unlocked(
        self,
        entities: dict[str, PersonEntity],
        *,
        person_id: str = "",
        canonical_name: str = "",
        identities: dict[str, list[str]] | None = None,
        match_by_name: bool = True,
    ) -> PersonEntity | None:
        pid = person_id.strip()
        if pid and pid in entities:
            return entities[pid]

        # 1. Exact external identity match (highest certainty: feishu_open_id / wechat_id / email / phone)
        inc_ids = _normalize_identities(identities)
        for id_key in ("feishu_open_id", "wechat_id", "email", "phone"):
            wanted = {_norm_key(v) for v in inc_ids.get(id_key, [])}
            if not wanted:
                continue
            for ent in entities.values():
                existing_vals = {_norm_key(v) for v in ent.identities.get(id_key, [])}
                if wanted & existing_vals:
                    return ent

        # 2. Exact unique canonical_name / alias match (only when match_by_name=True and unambiguous)
        if match_by_name and canonical_name.strip():
            norm_name = _norm_key(canonical_name)
            exact_hits: list[PersonEntity] = []
            for ent in entities.values():
                if _norm_key(ent.canonical_name) == norm_name or any(
                    _norm_key(a) == norm_name for a in ent.aliases
                ):
                    exact_hits.append(ent)
            if len(exact_hits) == 1:
                return exact_hits[0]
        return None

    def upsert_person(
        self,
        *,
        canonical_name: str = "",
        person_id: str = "",
        aliases: list[str] | None = None,
        identities: dict[str, Any] | None = None,
        circles: list[str] | None = None,
        org: str | None = None,
        role: str | None = None,
        tags: list[str] | None = None,
        how_we_met: str | None = None,
        communication_style: str | None = None,
        notes: str | None = None,
        profile_path: str | None = None,
        sensitivity: str | None = None,
        source: str = "pa",
        confidence: str | None = None,
        interaction_count: int | None = None,
        last_contact_at: str | None = None,
        replace_lists: bool = False,
        match_by_name: bool = True,
        is_local_model: bool = True,
    ) -> tuple[PersonEntity, bool]:
        """Atomically create or incrementally update a person entity. Returns (entity, created)."""
        inc_ids = _normalize_identities(identities)
        with self.workspace.file_lock("people_graph"):
            entities = self.load_entities()
            existing = self._find_matching_entity_unlocked(
                entities,
                person_id=person_id,
                canonical_name=canonical_name,
                identities=inc_ids,
                match_by_name=match_by_name,
            )
            now_iso = utc_now_iso()

            if existing is None:
                name = canonical_name.strip()
                if not name:
                    raise ValueError("canonical_name is required when creating a new person.")
                base_id = person_id.strip() or _make_person_id(name, inc_ids)
                new_id = base_id
                while new_id in entities:
                    new_id = f"{base_id}_{uuid.uuid4().hex[:6]}"
                ent = PersonEntity(
                    id=new_id,
                    canonical_name=name,
                    aliases=_dedup_str_list(aliases),
                    identities=inc_ids,
                    circles=_dedup_str_list(circles),
                    org=(org or "").strip(),
                    role=(role or "").strip(),
                    tags=_dedup_str_list(tags),
                    how_we_met=(how_we_met or "").strip(),
                    communication_style=(communication_style or "").strip(),
                    notes=(notes or "").strip(),
                    profile_path=(profile_path or "").strip(),
                    sensitivity=(sensitivity or "normal").strip().lower(),
                    source=source.strip() or "pa",
                    confidence=(confidence or "inferred").strip().lower(),
                    interaction_count=max(0, int(interaction_count or 0)),
                    last_contact_at=(last_contact_at or "").strip(),
                    updated_at=now_iso,
                )
                entities[ent.id] = ent
                self._save_entities_unlocked(entities)
                created = True
            else:
                ent = existing
                if not is_local_model and str(ent.sensitivity or "normal").strip().lower() == "local_only":
                    raise PermissionDeniedError(
                        f"Person {ent.id!r} is marked sensitivity=local_only and cannot be accessed or modified by a cloud model."
                    )
                if canonical_name.strip() and _norm_key(canonical_name) != _norm_key(ent.canonical_name):
                    # Preserve previous canonical_name as an alias so historical lookups never break
                    ent.aliases = _dedup_str_list([*ent.aliases, ent.canonical_name])
                    ent.canonical_name = canonical_name.strip()
                if aliases is not None:
                    ent.aliases = _dedup_str_list(aliases if replace_lists else [*ent.aliases, *aliases])
                # Remove canonical_name duplicate from aliases list
                ent.aliases = [a for a in ent.aliases if _norm_key(a) != _norm_key(ent.canonical_name)]
                if inc_ids:
                    ent.identities = _merge_identities(ent.identities, inc_ids, replace=replace_lists)
                if circles is not None:
                    ent.circles = _dedup_str_list(circles if replace_lists else [*ent.circles, *circles])
                if tags is not None:
                    ent.tags = _dedup_str_list(tags if replace_lists else [*ent.tags, *tags])
                if org is not None:
                    ent.org = org.strip()
                if role is not None:
                    ent.role = role.strip()
                if how_we_met is not None:
                    ent.how_we_met = how_we_met.strip()
                if communication_style is not None:
                    ent.communication_style = communication_style.strip()
                if notes is not None:
                    ent.notes = notes.strip()
                if profile_path is not None:
                    ent.profile_path = profile_path.strip()
                if sensitivity is not None and sensitivity.strip().lower() in ("normal", "private", "local_only"):
                    ent.sensitivity = sensitivity.strip().lower()
                if confidence is not None and confidence.strip().lower() in ("verified", "inferred"):
                    ent.confidence = confidence.strip().lower()
                if source and ent.source == "connector":
                    ent.source = source.strip()
                if interaction_count is not None:
                    ent.interaction_count = max(ent.interaction_count, max(0, int(interaction_count)))
                if last_contact_at is not None and last_contact_at.strip():
                    ent.last_contact_at = _pick_newer_iso(ent.last_contact_at, last_contact_at.strip())
                ent.updated_at = now_iso
                entities[ent.id] = ent
                self._save_entities_unlocked(entities)
                created = False
            self._sync_index_unlocked()

        return ent, created

    def _resolve_person_ref_unlocked(
        self,
        ref: str,
        entities: dict[str, PersonEntity],
        *,
        is_local_model: bool = True,
    ) -> str:
        raw = (ref or "").strip()
        if not raw:
            raise ValueError("Empty person reference.")
        low = _norm_key(raw)
        if low in ("self", "me", "我", "本人", "p_self"):
            return "self"

        def _visible(ent: PersonEntity) -> bool:
            return is_local_model or str(ent.sensitivity or "normal").strip().lower() != "local_only"

        if raw in entities:
            if not _visible(entities[raw]):
                raise PermissionDeniedError(
                    f"Person {raw!r} is marked sensitivity=local_only and cannot be accessed by a cloud model."
                )
            return raw
        # Exact match on external identities first
        for ent in entities.values():
            for vals in ent.identities.values():
                if any(_norm_key(v) == low for v in vals):
                    if not _visible(ent):
                        raise PermissionDeniedError(
                            f"Person {ent.id!r} is marked sensitivity=local_only and cannot be accessed by a cloud model."
                        )
                    return ent.id
        # Exact match on canonical_name or alias
        matched_ents = [
            ent
            for ent in entities.values()
            if _norm_key(ent.canonical_name) == low or any(_norm_key(a) == low for a in ent.aliases)
        ]
        if matched_ents and not is_local_model and any(not _visible(e) for e in matched_ents):
            visible_ents = [e for e in matched_ents if _visible(e)]
            if not visible_ents:
                raise PermissionDeniedError(
                    f"Person {ref!r} is marked sensitivity=local_only and cannot be accessed by a cloud model."
                )
            matched_ents = visible_ents
        hits = [ent.id for ent in matched_ents]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise ValueError(f"Ambiguous person reference {ref!r} matched multiple IDs: {hits[:5]}. Pass exact person_id.")
        raise FileNotFoundError(f"Person not found in graph: {ref!r}. Create them first with upsert_person.")

    def link_relation(
        self,
        *,
        from_person: str,
        to_person: str,
        relation_type: str,
        note: str = "",
        evidence: str = "",
        confidence: str = "inferred",
        source: str = "pa",
        bidirectional: bool = False,
        is_local_model: bool = True,
    ) -> list[PersonRelation]:
        """Atomically upsert a relationship edge (or pair of edges when bidirectional=True)."""
        rtype = (relation_type or "").strip().lower().replace(" ", "_")
        if not rtype:
            raise ValueError("relation_type is required.")
        conf = confidence.strip().lower() if confidence else "inferred"
        if conf not in ("verified", "inferred"):
            conf = "inferred"

        with self.workspace.file_lock("people_graph"):
            entities = self.load_entities()
            src_id = self._resolve_person_ref_unlocked(from_person, entities, is_local_model=is_local_model)
            dst_id = self._resolve_person_ref_unlocked(to_person, entities, is_local_model=is_local_model)
            if src_id == dst_id:
                raise ValueError("Cannot link a person to themselves.")

            existing_rels = self.load_relations()
            by_key = {r.edge_key(): r for r in existing_rels}
            now_iso = utc_now_iso()

            created_or_updated: list[PersonRelation] = []
            pairs = [(src_id, dst_id)] + ([(dst_id, src_id)] if bidirectional else [])
            for a, b in pairs:
                prev = by_key.get((a, b, rtype))
                rel = PersonRelation(
                    from_id=a,
                    to_id=b,
                    relation_type=rtype,
                    note=note.strip() or (prev.note if prev else ""),
                    evidence=evidence.strip() or (prev.evidence if prev else ""),
                    confidence="verified" if (conf == "verified" or (prev and prev.confidence == "verified")) else conf,
                    source=source.strip() or "pa",
                    updated_at=now_iso,
                )
                by_key[rel.edge_key()] = rel
                created_or_updated.append(rel)

            self._save_relations_unlocked(list(by_key.values()))
            self._sync_index_unlocked()

        return created_or_updated

    def merge_people(
        self,
        *,
        keep_person_id: str,
        merge_person_id: str,
        reason: str = "",
        is_local_model: bool = True,
    ) -> dict[str, Any]:
        """Merge two duplicate/cross-channel person entities into one and rewrite all relation edges."""
        keep_id = keep_person_id.strip()
        drop_id = merge_person_id.strip()
        if not keep_id or not drop_id:
            raise ValueError("Both keep_person_id and merge_person_id are required.")
        if keep_id == drop_id:
            raise ValueError("keep_person_id and merge_person_id must be different.")

        with self.workspace.file_lock("people_graph"):
            entities = self.load_entities()
            if keep_id not in entities:
                raise FileNotFoundError(f"keep_person_id not found: {keep_id}")
            if drop_id not in entities:
                raise FileNotFoundError(f"merge_person_id not found: {drop_id}")

            keep = entities[keep_id]
            drop = entities[drop_id]
            if not is_local_model and (
                str(keep.sensitivity or "").strip().lower() == "local_only"
                or str(drop.sensitivity or "").strip().lower() == "local_only"
            ):
                raise PermissionDeniedError("Cannot merge local_only people from a cloud model.")

            # Merge aliases & canonical names
            all_aliases = _dedup_str_list([*keep.aliases, drop.canonical_name, *drop.aliases])
            keep.aliases = [a for a in all_aliases if _norm_key(a) != _norm_key(keep.canonical_name)]
            keep.identities = _merge_identities(keep.identities, drop.identities)
            keep.circles = _dedup_str_list([*keep.circles, *drop.circles])
            keep.tags = _dedup_str_list([*keep.tags, *drop.tags])
            keep.org = keep.org or drop.org
            keep.role = keep.role or drop.role
            keep.how_we_met = keep.how_we_met or drop.how_we_met
            keep.communication_style = keep.communication_style or drop.communication_style
            keep.profile_path = keep.profile_path or drop.profile_path

            # Preserve stricter sensitivity when merging
            sens_rank = {"normal": 0, "private": 1, "local_only": 2}
            if sens_rank.get(drop.sensitivity, 0) > sens_rank.get(keep.sensitivity, 0):
                keep.sensitivity = drop.sensitivity

            # Combine notes non-destructively
            note_parts = [p for p in (keep.notes, drop.notes) if p]
            if reason.strip():
                note_parts.append(f"[合并 {drop.canonical_name}({drop_id}): {reason.strip()}]")
            keep.notes = " | ".join(dict.fromkeys(note_parts))

            keep.interaction_count = int(keep.interaction_count or 0) + int(drop.interaction_count or 0)
            keep.last_contact_at = _pick_newer_iso(keep.last_contact_at, drop.last_contact_at)
            if drop.confidence == "verified":
                keep.confidence = "verified"
            keep.updated_at = utc_now_iso()

            del entities[drop_id]
            entities[keep_id] = keep
            self._save_entities_unlocked(entities)

            # Rewrite relations referencing drop_id -> keep_id
            rels = self.load_relations()
            rewritten_cnt = 0
            new_rels: list[PersonRelation] = []
            for r in rels:
                changed = False
                if r.from_id == drop_id:
                    r.from_id = keep_id
                    changed = True
                if r.to_id == drop_id:
                    r.to_id = keep_id
                    changed = True
                if r.from_id == r.to_id:
                    rewritten_cnt += 1
                    continue
                if changed:
                    rewritten_cnt += 1
                new_rels.append(r)
            self._save_relations_unlocked(new_rels)

            # Update merge_candidates records referencing drop_id / (keep_id, drop_id)
            cands = self.load_merge_candidates()
            if cands:
                target_pid = _pair_id(keep_id, drop_id)
                updated_cands: dict[str, MergeCandidate] = {}
                for c in cands.values():
                    if c.pair_id == target_pid:
                        c.status = "merged"
                        c.note = reason.strip() or c.note or f"merged into {keep_id}"
                        c.updated_at = utc_now_iso()
                        updated_cands[c.pair_id] = c
                    elif drop_id in (c.left_id, c.right_id):
                        # Drop stale open proposals referencing the merged-away id; preserve historical decisions
                        if c.status in ("merged", "rejected"):
                            updated_cands[c.pair_id] = c
                    else:
                        updated_cands[c.pair_id] = c
                self._save_merge_candidates_unlocked(updated_cands)
            self._sync_index_unlocked()

        return {
            "kept": keep.to_dict(),
            "merged_from_id": drop_id,
            "merged_from_name": drop.canonical_name,
            "relations_rewritten": rewritten_cnt,
        }

    # ── Merge Candidates & Cross-Channel Auto-Reconciliation ────────────

    def load_merge_candidates(self) -> dict[str, MergeCandidate]:
        if not self.candidates_path.is_file():
            return {}
        out: dict[str, MergeCandidate] = {}
        for line in self.candidates_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                raw = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, dict):
                continue
            mc = MergeCandidate.from_dict(raw)
            if mc.pair_id:
                out[mc.pair_id] = mc
        return out

    def _save_merge_candidates_unlocked(self, candidates: dict[str, MergeCandidate]) -> None:
        self.candidates_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps(candidates[k].to_dict(), ensure_ascii=False, separators=(",", ":"))
            for k in sorted(candidates.keys())
        ]
        content = ("\n".join(lines) + "\n") if lines else ""
        atomic_write_text(self.candidates_path, content)

    def list_open_merge_candidates(self, *, is_local_model: bool = True) -> list[dict[str, Any]]:
        """Return currently unresolved (pending or asked) merge candidates whose both entities still exist."""
        entities = self.load_entities()
        cands = self.load_merge_candidates()
        open_items: list[dict[str, Any]] = []
        for c in sorted(cands.values(), key=lambda x: (-x.score, x.pair_id)):
            if c.status not in ("pending", "asked"):
                continue
            if c.left_id not in entities or c.right_id not in entities:
                continue
            left_ent = entities[c.left_id].to_dict()
            right_ent = entities[c.right_id].to_dict()
            if not (
                self._entity_allowed(left_ent, is_local_model=is_local_model)
                and self._entity_allowed(right_ent, is_local_model=is_local_model)
            ):
                continue
            open_items.append(self._sanitize_dict(c.to_dict(), is_local_model=is_local_model))
        return open_items

    def resolve_merge_candidate(
        self,
        *,
        left_person_id: str,
        right_person_id: str,
        decision: str,
        reason: str = "",
        is_local_model: bool = True,
    ) -> dict[str, Any]:
        """Resolve an uncertain merge candidate: either merge the two entities or mark permanently rejected."""
        act = (decision or "").strip().lower()
        if act not in ("merge", "reject"):
            raise ValueError("decision must be 'merge' or 'reject'.")
        lid = left_person_id.strip()
        rid = right_person_id.strip()
        if not lid or not rid or lid == rid:
            raise ValueError("Two distinct person IDs are required.")

        if act == "merge":
            entities = self.load_entities()
            if lid not in entities:
                raise FileNotFoundError(f"Person not found: {lid}")
            if rid not in entities:
                raise FileNotFoundError(f"Person not found: {rid}")
            # Pick the richer entity (higher interaction count or non-ASCII Chinese full name) to keep by default
            el, er = entities[lid], entities[rid]
            keep_id, drop_id = self._choose_primary_entity(el, er)
            res = self.merge_people(
                keep_person_id=keep_id,
                merge_person_id=drop_id,
                reason=reason.strip() or "用户确认合并",
                is_local_model=is_local_model,
            )
            return {"ok": True, "decision": "merged", **res}

        # decision == "reject": record permanently so reconcile never auto-merges or asks again
        with self.workspace.file_lock("people_graph"):
            entities = self.load_entities()
            el = entities.get(lid)
            er = entities.get(rid)
            if not is_local_model and (
                (el and str(el.sensitivity or "").strip().lower() == "local_only")
                or (er and str(er.sensitivity or "").strip().lower() == "local_only")
            ):
                raise PermissionDeniedError("Cannot resolve local_only merge candidate from a cloud model.")
            cands = self.load_merge_candidates()
            pid = _pair_id(lid, rid)
            prev = cands.get(pid)
            mc = prev or MergeCandidate(
                pair_id=pid,
                left_id=lid,
                left_name=el.canonical_name if el else lid,
                left_channel=self._primary_channel_label(el) if el else "",
                right_id=rid,
                right_name=er.canonical_name if er else rid,
                right_channel=self._primary_channel_label(er) if er else "",
                score=0.0,
                reasons=[],
            )
            mc.status = "rejected"
            mc.note = reason.strip() or "用户确认不是同一人"
            mc.updated_at = utc_now_iso()
            cands[pid] = mc
            self._save_merge_candidates_unlocked(cands)
        return {"ok": True, "decision": "rejected", "candidate": mc.to_dict()}

    @staticmethod
    def _primary_channel_label(ent: PersonEntity) -> str:
        has_fs = bool(ent.identities.get("feishu_open_id"))
        has_wx = bool(ent.identities.get("wechat_id"))
        if has_fs and has_wx:
            return "飞书+微信"
        if has_fs:
            return "飞书"
        if has_wx:
            return "微信"
        return ent.source or "图谱"

    @staticmethod
    def _choose_primary_entity(a: PersonEntity, b: PersonEntity) -> tuple[str, str]:
        """Choose (keep_id, merge_id): prefer richer curated info / CJK full name / higher interaction count."""
        def _rank(e: PersonEntity) -> tuple[int, int, int, int]:
            curated = 1 if (e.org or e.role or e.notes or e.profile_path) else 0
            has_cjk = 1 if re.search(r"[\u4e00-\u9fff]", e.canonical_name) else 0
            return (curated, has_cjk, int(e.interaction_count or 0), len(e.canonical_name))

        if _rank(a) >= _rank(b):
            return a.id, b.id
        return b.id, a.id

    def reconcile_people(
        self,
        *,
        auto_merge: bool = True,
        queue_outbox: bool = True,
    ) -> dict[str, Any]:
        """Two-tier cross-channel reconciliation:
        1) Tier 1 (High-certainty): auto-merge unique exact same-name pairs across Feishu & WeChat.
        2) Tier 2 (Uncertain): detect bridge-peer + wxid/alias/ambiguity candidates, save to
           merge_candidates.jsonl, and optionally queue one concise outbox confirmation question.
        """
        auto_merged: list[dict[str, Any]] = []
        newly_flagged: list[MergeCandidate] = []

        # Pass 1: Tier 1 exact cross-channel name match (unique 1-to-1) vs ambiguous 1-to-N
        entities = self.load_entities()
        cands = self.load_merge_candidates()
        rejected_pairs = {k for k, v in cands.items() if v.status == "rejected"}

        fs_only = [
            e for e in entities.values()
            if e.identities.get("feishu_open_id") and not e.identities.get("wechat_id")
        ]
        wx_only = [
            e for e in entities.values()
            if e.identities.get("wechat_id") and not e.identities.get("feishu_open_id")
        ]

        fs_by_name: dict[str, list[PersonEntity]] = {}
        for e in fs_only:
            key = _norm_key(e.canonical_name)
            if len(key) >= 2:
                fs_by_name.setdefault(key, []).append(e)

        wx_by_name: dict[str, list[PersonEntity]] = {}
        for e in wx_only:
            key = _norm_key(e.canonical_name)
            if len(key) >= 2:
                wx_by_name.setdefault(key, []).append(e)

        ambiguous_candidates: list[MergeCandidate] = []
        now_iso = utc_now_iso()

        for name_key, fs_list in sorted(fs_by_name.items()):
            wx_list = wx_by_name.get(name_key) or []
            if not wx_list:
                continue
            if len(fs_list) == 1 and len(wx_list) == 1:
                fe, we = fs_list[0], wx_list[0]
                pid = _pair_id(fe.id, we.id)
                if pid in rejected_pairs:
                    continue
                if auto_merge:
                    keep_id, drop_id = self._choose_primary_entity(we, fe)
                    mres = self.merge_people(
                        keep_person_id=keep_id,
                        merge_person_id=drop_id,
                        reason="跨渠道精确同名自动合并",
                    )
                    auto_merged.append(
                        {
                            "canonical_name": mres["kept"]["canonical_name"],
                            "keep_id": keep_id,
                            "merged_id": drop_id,
                            "reason": "飞书与微信完全同名且唯一",
                        }
                    )
                else:
                    ambiguous_candidates.append(
                        MergeCandidate(
                            pair_id=pid,
                            left_id=fe.id,
                            left_name=fe.canonical_name,
                            left_channel="飞书",
                            right_id=we.id,
                            right_name=we.canonical_name,
                            right_channel="微信",
                            score=0.95,
                            reasons=["飞书与微信完全同名"],
                            status="pending",
                            updated_at=now_iso,
                        )
                    )
            else:
                # 1-to-N ambiguity: never blind-merge, ask user to pick
                for fe in fs_list:
                    for we in wx_list:
                        pid = _pair_id(fe.id, we.id)
                        if pid in rejected_pairs:
                            continue
                        ambiguous_candidates.append(
                            MergeCandidate(
                                pair_id=pid,
                                left_id=fe.id,
                                left_name=fe.canonical_name,
                                left_channel="飞书",
                                right_id=we.id,
                                right_name=we.canonical_name,
                                right_channel="微信",
                                score=0.75,
                                reasons=[f"跨渠道重名（存在多个同名候选）"],
                                status="pending",
                                updated_at=now_iso,
                            )
                        )

        # Pass 2: Tier 2 bridge-peer + wxid/alias/remark detection on remaining single-channel entities
        entities = self.load_entities()
        cands = self.load_merge_candidates()
        rejected_pairs = {k for k, v in cands.items() if v.status == "rejected"}

        # Any entity with BOTH Feishu and WeChat IDs is now a cross-channel bridge node!
        bridges: dict[str, tuple[str, set[str], set[str]]] = {}
        for e in entities.values():
            if e.identities.get("feishu_open_id") and e.identities.get("wechat_id"):
                chats = set(e.identities.get("chats") or [])
                fs_chats = {c for c in chats if c.startswith("oc_")}
                wx_chats = {c for c in chats if "@chatroom" in c}
                if fs_chats or wx_chats:
                    bridges[e.id] = (e.canonical_name, fs_chats, wx_chats)

        rem_fs = [
            e for e in entities.values()
            if e.identities.get("feishu_open_id") and not e.identities.get("wechat_id")
        ]
        rem_wx = [
            e for e in entities.values()
            if e.identities.get("wechat_id") and not e.identities.get("feishu_open_id")
        ]

        # Precompute bridge neighbors for remaining WeChat entities
        wx_bridge_map: dict[str, set[str]] = {}
        for w in rem_wx:
            w_chats = set(w.identities.get("chats") or [])
            if w_chats and bridges:
                wx_bridge_map[w.id] = {bid for bid, (_, _, bwx) in bridges.items() if w_chats & bwx}
            else:
                wx_bridge_map[w.id] = set()

        detected: list[MergeCandidate] = list(ambiguous_candidates)
        for f in rem_fs:
            f_chats = set(f.identities.get("chats") or [])
            f_bridges = {bid for bid, (_, bfs, _) in bridges.items() if f_chats & bfs} if (f_chats and bridges) else set()
            f_name = f.canonical_name.strip()
            f_low = f_name.casefold()
            f_is_ascii = len(f_low) >= 3 and f_low.isascii() and f_low.isalnum()

            for w in rem_wx:
                pid = _pair_id(f.id, w.id)
                if pid in rejected_pairs:
                    continue
                w_name = w.canonical_name.strip()
                w_low = w_name.casefold()
                w_ids_str = " ".join(w.identities.get("wechat_id") or []).casefold()
                w_aliases_low = " ".join(w.aliases or []).casefold()

                overlap_ids = f_bridges & wx_bridge_map.get(w.id, set())
                overlap_names = sorted(bridges[bid][0] for bid in overlap_ids)

                # Signal 1: ASCII English name / pinyin matches wxid or WeChat name/alias (e.g. Bowen <-> sunbowen447162)
                id_hit = bool(f_is_ascii and (f_low in w_ids_str or f_low in w_low or f_low in w_aliases_low))
                # Signal 2: Chinese full name substring in remark (e.g. 王云霄 <-> 王云霄-导演)
                sub_hit = bool(
                    len(f_low) >= 2
                    and len(w_low) >= 2
                    and not f_low.isascii()
                    and (f_low in w_low or w_low in f_low)
                )

                reasons: list[str] = []
                score = 0.0
                if id_hit:
                    reasons.append(f"账号/名称包含「{f_name}」")
                    score += 0.55
                if sub_hit:
                    reasons.append("姓名与备注包含匹配")
                    score += 0.45
                if overlap_names:
                    sample_names = "、".join(overlap_names[:5])
                    reasons.append(f"共同同事重合 {len(overlap_names)} 人（{sample_names}）")
                    score += min(0.45, 0.15 * len(overlap_names))

                # High-precision qualification gate to avoid noisy false positives
                qualified = (
                    (id_hit and len(overlap_names) >= 1)
                    or (id_hit and int(w.interaction_count or 0) >= 5)
                    or (sub_hit and len(overlap_names) >= 1)
                    or (len(overlap_names) >= 3 and int(w.interaction_count or 0) >= 10)
                )
                if not qualified:
                    continue

                detected.append(
                    MergeCandidate(
                        pair_id=pid,
                        left_id=f.id,
                        left_name=f_name,
                        left_channel="飞书",
                        right_id=w.id,
                        right_name=w_name,
                        right_channel="微信",
                        score=min(0.99, score),
                        reasons=reasons,
                        status="pending",
                        updated_at=now_iso,
                    )
                )

        # Deduplicate detected candidates by pair_id (merging reasons and keeping highest score)
        dedup_detected: dict[str, MergeCandidate] = {}
        for dc in detected:
            prev_dc = dedup_detected.get(dc.pair_id)
            if prev_dc is None:
                dedup_detected[dc.pair_id] = dc
            else:
                merged_reasons = _dedup_str_list([*prev_dc.reasons, *dc.reasons])
                prev_dc.reasons = merged_reasons
                prev_dc.score = max(prev_dc.score, dc.score)

        # Persist newly discovered candidates without resetting previously asked/rejected/merged ones
        with self.workspace.file_lock("people_graph"):
            cands = self.load_merge_candidates()
            seen_flagged: set[str] = set()
            for dc in dedup_detected.values():
                prev = cands.get(dc.pair_id)
                if prev is not None and prev.status in ("asked", "rejected", "merged"):
                    continue
                cands[dc.pair_id] = dc
                if dc.pair_id not in seen_flagged:
                    seen_flagged.add(dc.pair_id)
                    newly_flagged.append(dc)
            if dedup_detected:
                self._save_merge_candidates_unlocked(cands)

        # Pass 3: Queue ONE concise outbox decision item for pending unasked candidates (never leak local_only entities)
        outbox_id = ""
        cur_entities = self.load_entities()
        pending_to_ask = [
            c
            for c in newly_flagged
            if c.status == "pending"
            and str((cur_entities.get(c.left_id).sensitivity if c.left_id in cur_entities else "normal") or "normal").lower() != "local_only"
            and str((cur_entities.get(c.right_id).sensitivity if c.right_id in cur_entities else "normal") or "normal").lower() != "local_only"
        ]
        if queue_outbox and pending_to_ask:
            pending_to_ask.sort(key=lambda c: (-c.score, c.pair_id))
            lines: list[str] = []
            safe_auto_merged = [
                m
                for m in auto_merged
                if str((cur_entities.get(m.get("keep_id", "")).sensitivity if m.get("keep_id") in cur_entities else "normal") or "normal").lower() != "local_only"
            ]
            if safe_auto_merged:
                merged_names = "、".join(m["canonical_name"] for m in safe_auto_merged[:10])
                lines.append(
                    f"同步飞书与微信联系人时，已自动合并 {len(safe_auto_merged)} 位完全同名同事（{merged_names}）。"
                )
            lines.append(f"以下 {len(pending_to_ask)} 组跨渠道联系人疑似同一人，请一句确认是否合并（直接回“是/合并”或“不是”即可）：")
            for idx, c in enumerate(pending_to_ask[:10], start=1):
                why = "；".join(c.reasons)
                lines.append(f"{idx}. {c.left_channel}的 **{c.left_name}** ↔ {c.right_channel}的 **{c.right_name}**（{why}）")

            item = self.workspace.create_outbox_item(
                kind="decision",
                title=f"人际图谱待确认：{len(pending_to_ask)} 组跨渠道联系人疑似同一人",
                body="\n".join(lines),
                urgency="normal",
                deliver_after="",
                related_thread="人际关系图谱",
            )
            outbox_id = item.id
            with self.workspace.file_lock("people_graph"):
                cands = self.load_merge_candidates()
                for c in pending_to_ask:
                    if c.pair_id in cands and cands[c.pair_id].status == "pending":
                        cands[c.pair_id].status = "asked"
                        cands[c.pair_id].outbox_id = outbox_id
                        cands[c.pair_id].updated_at = utc_now_iso()
                self._save_merge_candidates_unlocked(cands)

        return {
            "auto_merged_count": len(auto_merged),
            "auto_merged": auto_merged,
            "pending_candidates_count": len(self.list_open_merge_candidates(is_local_model=True)),
            "newly_flagged": [c.to_dict() for c in newly_flagged],
            "outbox_id": outbox_id,
        }

    # ── Fast Read Queries (O(log N) SQLite + Cross-Channel Timeline) ─────

    def _entity_allowed(self, raw_dict: dict[str, Any], *, is_local_model: bool) -> bool:
        privacy = check_privacy_for_model(
            {"sensitivity": raw_dict.get("sensitivity", "normal")},
            is_local_model=is_local_model,
            rel_path=f"people/{raw_dict.get('id', '')}",
        )
        return privacy.allowed

    def _sanitize_dict(self, obj: Any, *, is_local_model: bool) -> Any:
        if isinstance(obj, str):
            clean, _ = sanitize_for_model(obj, is_local_model=is_local_model)
            return clean
        if isinstance(obj, list):
            return [self._sanitize_dict(x, is_local_model=is_local_model) for x in obj]
        if isinstance(obj, dict):
            return {k: self._sanitize_dict(v, is_local_model=is_local_model) for k, v in obj.items()}
        return obj

    def _compact_card(self, d: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": d["id"],
            "canonical_name": d["canonical_name"],
            "aliases": d.get("aliases") or [],
            "org": d.get("org", ""),
            "role": d.get("role", ""),
            "circles": d.get("circles") or [],
            "tags": d.get("tags") or [],
            "identities": d.get("identities") or {},
            "interaction_count": d.get("interaction_count", 0),
            "last_contact_at": d.get("last_contact_at", ""),
            "profile_path": d.get("profile_path", ""),
            "confidence": d.get("confidence", "inferred"),
        }

    def _load_neighbors(
        self,
        conn: sqlite3.Connection,
        root_id: str,
        *,
        depth: int = 1,
        is_local_model: bool = False,
        max_edges: int = 40,
    ) -> list[dict[str, Any]]:
        max_depth = max(1, min(2, int(depth or 1)))
        visited: set[str] = {root_id}
        queue: deque[tuple[str, int]] = deque([(root_id, 0)])
        edges_out: list[dict[str, Any]] = []
        seen_edge_keys: set[tuple[str, str, str]] = set()

        name_cache: dict[str, tuple[str, bool]] = {"self": ("我(本人)", True)}

        def get_node_label(nid: str) -> tuple[str, bool]:
            if nid in name_cache:
                return name_cache[nid]
            row = conn.execute("SELECT canonical_name, sensitivity FROM people WHERE id = ?", (nid,)).fetchone()
            if row is None:
                name_cache[nid] = (nid, True)
                return name_cache[nid]
            allowed = self._entity_allowed({"id": nid, "sensitivity": row["sensitivity"]}, is_local_model=is_local_model)
            name_cache[nid] = (str(row["canonical_name"]), allowed)
            return name_cache[nid]

        while queue and len(edges_out) < max_edges:
            cur_id, hop = queue.popleft()
            if hop >= max_depth:
                continue
            rows = conn.execute(
                """
                SELECT from_id, to_id, relation_type, note, evidence, confidence
                FROM relations
                WHERE from_id = ? OR to_id = ?
                LIMIT 60
                """,
                (cur_id, cur_id),
            ).fetchall()
            for r in rows:
                ek = (str(r["from_id"]), str(r["to_id"]), str(r["relation_type"]))
                if ek in seen_edge_keys:
                    continue
                other_id = ek[1] if ek[0] == cur_id else ek[0]
                from_name, from_ok = get_node_label(ek[0])
                to_name, to_ok = get_node_label(ek[1])
                if not from_ok or not to_ok:
                    continue
                seen_edge_keys.add(ek)
                edges_out.append(
                    {
                        "hop": hop + 1,
                        "from_id": ek[0],
                        "from_name": from_name,
                        "relation_type": ek[2],
                        "to_id": ek[1],
                        "to_name": to_name,
                        "note": str(r["note"]),
                        "confidence": str(r["confidence"]),
                    }
                )
                if len(edges_out) >= max_edges:
                    break
                if other_id != "self" and other_id not in visited and hop + 1 < max_depth:
                    visited.add(other_id)
                    queue.append((other_id, hop + 1))

        return edges_out

    def _cross_channel_timeline(
        self,
        entity_dict: dict[str, Any],
        *,
        limit: int = 10,
        is_local_model: bool = False,
    ) -> list[dict[str, Any]]:
        """Auto-expand all aliases + channel IDs of a person to retrieve unified cross-channel mentions."""
        terms: list[str] = []
        for candidate in [
            entity_dict.get("canonical_name", ""),
            *(entity_dict.get("aliases") or []),
            *(entity_dict.get("identities", {}).get("feishu_open_id") or []),
            *(entity_dict.get("identities", {}).get("wechat_id") or []),
        ]:
            s = str(candidate or "").strip()
            if len(s) >= 2:
                terms.append(s)
        terms = _dedup_str_list(terms)[:6]
        if not terms:
            return []

        idx = TimelineIndex(self.workspace)
        per_term_limit = max(3, min(10, limit))
        merged: dict[tuple[str, int], dict[str, Any]] = {}
        for term in terms:
            hits = idx.search(
                term,
                scope="archive",
                limit=per_term_limit,
                is_local_model=is_local_model,
            )
            for h in hits:
                key = (str(h["path"]), int(h["line"]))
                if key not in merged:
                    h_copy = dict(h)
                    h_copy["matched_alias"] = term
                    merged[key] = h_copy

        ordered = sorted(merged.values(), key=lambda x: (str(x.get("date", "")), str(x.get("path", ""))), reverse=True)
        return ordered[: max(1, min(20, limit))]

    def lookup_person(
        self,
        query: str,
        *,
        depth: int = 1,
        include_timeline: bool = True,
        timeline_limit: int = 10,
        is_local_model: bool = False,
    ) -> dict[str, Any]:
        """Lookup a person by id, name, alias, wxid, open_id, or fuzzy query, expanding cross-channel history."""
        q = (query or "").strip()
        if not q:
            return {"ok": False, "error": "Empty query."}
        self.sync_index()

        q_norm = _norm_key(q)
        matched_ids: list[str] = []
        match_mode = "exact"

        with closing(self._connect()) as conn:
            # 1. Exact lookup via person_aliases (id / canonical_name / alias / wxid / open_id)
            rows = conn.execute(
                "SELECT DISTINCT person_id FROM person_aliases WHERE alias_norm = ? LIMIT 10",
                (q_norm,),
            ).fetchall()
            matched_ids = [str(r["person_id"]) for r in rows]

            # 2. Substring fallback on aliases / canonical_name
            if not matched_ids:
                match_mode = "fuzzy"
                rows = conn.execute(
                    "SELECT DISTINCT person_id FROM person_aliases WHERE alias_norm LIKE ? LIMIT 15",
                    (f"%{q_norm}%",),
                ).fetchall()
                matched_ids = [str(r["person_id"]) for r in rows]

            # 3. FTS5 full-text fallback across org/role/tags/notes/aliases
            if not matched_ids:
                fts_terms = list(dict.fromkeys(tokenize_for_fts(q, for_query=True).split()))
                quoted = [f'"{t.replace(chr(34), "")}"' for t in fts_terms[:8] if t]
                if quoted:
                    for op in (" AND ", " OR "):
                        try:
                            frows = conn.execute(
                                "SELECT person_id FROM people_fts WHERE people_fts MATCH ? ORDER BY bm25(people_fts) LIMIT 15",
                                (op.join(quoted),),
                            ).fetchall()
                            if frows:
                                matched_ids = [str(r["person_id"]) for r in frows]
                                break
                        except sqlite3.OperationalError:
                            continue

            if not matched_ids:
                return {"ok": True, "query": q, "found": False, "matches": []}

            visible: list[dict[str, Any]] = []
            for pid in matched_ids:
                row = conn.execute("SELECT raw_json FROM people WHERE id = ?", (pid,)).fetchone()
                if row is None:
                    continue
                d = json.loads(row["raw_json"])
                if not self._entity_allowed(d, is_local_model=is_local_model):
                    continue
                visible.append(d)

            if not visible:
                return {"ok": True, "query": q, "found": False, "matches": []}

            # Single match (or exact ID match): return full detail + relation graph + cross-channel timeline
            if len(visible) == 1 or any(_norm_key(v["id"]) == q_norm for v in visible):
                primary = next((v for v in visible if _norm_key(v["id"]) == q_norm), visible[0])
                relations = self._load_neighbors(
                    conn,
                    primary["id"],
                    depth=depth,
                    is_local_model=is_local_model,
                )
                # Find people who share at least one group chat with this person;
                # prioritize peers sharing <=10-member core small groups over noisy large groups.
                peer_candidates: list[tuple[int, int, dict[str, str]]] = []
                my_chats = set(primary.get("identities", {}).get("chats") or [])
                my_small_chats = set(primary.get("identities", {}).get("small_chats") or [])
                all_my_chats = my_chats | my_small_chats
                if all_my_chats:
                    for other_row in conn.execute("SELECT id, canonical_name, raw_json FROM people WHERE id != ?", (primary["id"],)):
                        od = json.loads(other_row["raw_json"])
                        if not self._entity_allowed(od, is_local_model=is_local_model):
                            continue
                        o_ids = od.get("identities") or {}
                        o_small = set(o_ids.get("small_chats") or [])
                        o_all = set(o_ids.get("chats") or []) | o_small
                        common_all = all_my_chats & o_all
                        if common_all:
                            common_small = my_small_chats & o_small
                            peer_item = {
                                "id": od["id"],
                                "canonical_name": od["canonical_name"],
                                "shared_small_chats_count": str(len(common_small)),
                                "shared_chats_count": str(len(common_all)),
                            }
                            peer_candidates.append((len(common_small), len(common_all), peer_item))
                peer_candidates.sort(key=lambda item: (-item[0], -item[1], item[2]["canonical_name"]))
                shared_group_peers = [item[2] for item in peer_candidates[:15]]

                result: dict[str, Any] = {
                    "ok": True,
                    "query": q,
                    "found": True,
                    "match_mode": match_mode,
                    "person": self._sanitize_dict(primary, is_local_model=is_local_model),
                    "relations": self._sanitize_dict(relations, is_local_model=is_local_model),
                    "shared_group_peers": self._sanitize_dict(shared_group_peers, is_local_model=is_local_model),
                }
                if include_timeline:
                    result["timeline_hits"] = self._cross_channel_timeline(
                        primary,
                        limit=timeline_limit,
                        is_local_model=is_local_model,
                    )
                return result

            # Multiple ambiguous matches: return ranked compact cards
            visible.sort(key=lambda d: (int(d.get("interaction_count") or 0), _parse_iso_epoch(d.get("last_contact_at", ""))), reverse=True)
            return {
                "ok": True,
                "query": q,
                "found": True,
                "match_mode": "multiple",
                "count": len(visible),
                "candidates": [
                    self._sanitize_dict(self._compact_card(v), is_local_model=is_local_model)
                    for v in visible[:15]
                ],
                "hint": "Matched multiple people; call lookup_person with the exact person_id to inspect details and timeline.",
            }

    def query_network(
        self,
        *,
        circle: str = "",
        org: str = "",
        tag: str = "",
        connected_to: str = "",
        query: str = "",
        inactive_days: int = 0,
        sort_by: str = "interaction",
        limit: int = 20,
        is_local_model: bool = False,
    ) -> dict[str, Any]:
        """Filter and traverse the people network (scales effortlessly to 500–50,000+ contacts)."""
        self.sync_index()
        max_rows = max(1, min(50, int(limit or 20)))

        with closing(self._connect()) as conn:
            candidate_ids: set[str] | None = None

            # Filter by FTS query if provided
            if query.strip():
                fts_terms = list(dict.fromkeys(tokenize_for_fts(query.strip(), for_query=True).split()))
                quoted = [f'"{t.replace(chr(34), "")}"' for t in fts_terms[:8] if t]
                if quoted:
                    try:
                        rows = conn.execute(
                            "SELECT person_id FROM people_fts WHERE people_fts MATCH ? LIMIT 200",
                            (" AND ".join(quoted),),
                        ).fetchall()
                        if not rows and len(quoted) > 1:
                            rows = conn.execute(
                                "SELECT person_id FROM people_fts WHERE people_fts MATCH ? LIMIT 200",
                                (" OR ".join(quoted),),
                            ).fetchall()
                        candidate_ids = {str(r["person_id"]) for r in rows}
                    except sqlite3.OperationalError:
                        candidate_ids = set()

            # Filter by 1-2 hop graph neighborhood of connected_to
            connected_meta: dict[str, dict[str, Any]] = {}
            if connected_to.strip():
                c_norm = _norm_key(connected_to)
                if c_norm in ("self", "me", "我", "本人", "p_self"):
                    anchor_id = "self"
                else:
                    arow = conn.execute(
                        "SELECT person_id FROM person_aliases WHERE alias_norm = ? LIMIT 1",
                        (c_norm,),
                    ).fetchone()
                    if arow is None:
                        return {"ok": True, "count": 0, "people": [], "note": f"Anchor person not found: {connected_to}"}
                    anchor_id = str(arow["person_id"])
                edges = self._load_neighbors(conn, anchor_id, depth=2, is_local_model=is_local_model, max_edges=200)
                nbr_ids: set[str] = set()
                for e in edges:
                    for nid in (e["from_id"], e["to_id"]):
                        if nid != anchor_id and nid != "self":
                            nbr_ids.add(nid)
                            connected_meta.setdefault(
                                nid,
                                {"hop": e["hop"], "via_relation": f"{e['from_name']} --{e['relation_type']}--> {e['to_name']}"},
                            )
                candidate_ids = nbr_ids if candidate_ids is None else (candidate_ids & nbr_ids)

            if candidate_ids is not None and not candidate_ids:
                return {"ok": True, "count": 0, "people": []}

            rows = conn.execute("SELECT raw_json, last_contact_epoch, interaction_count FROM people").fetchall()

        circle_q = _norm_key(circle)
        org_q = _norm_key(org)
        tag_q = _norm_key(tag)
        inactive_cutoff = (
            int((datetime.now(timezone.utc) - timedelta(days=int(inactive_days))).timestamp())
            if inactive_days and int(inactive_days) > 0
            else 0
        )

        matched: list[tuple[dict[str, Any], int, int]] = []
        for r in rows:
            d = json.loads(r["raw_json"])
            pid = d["id"]
            if candidate_ids is not None and pid not in candidate_ids:
                continue
            if not self._entity_allowed(d, is_local_model=is_local_model):
                continue
            if circle_q and not any(circle_q in _norm_key(c) for c in (d.get("circles") or [])):
                continue
            if org_q and org_q not in _norm_key(d.get("org", "")):
                continue
            if tag_q and not any(tag_q in _norm_key(t) for t in (d.get("tags") or [])):
                continue
            last_epoch = int(r["last_contact_epoch"] or 0)
            if inactive_cutoff > 0:
                if last_epoch == 0 or last_epoch > inactive_cutoff:
                    continue
            matched.append((d, int(r["interaction_count"] or 0), last_epoch))

        mode = (sort_by or "interaction").strip().lower()
        if mode == "recent":
            matched.sort(key=lambda x: (x[2], x[1]), reverse=True)
        elif mode == "dormant":
            matched.sort(key=lambda x: (x[2] == 0, x[2], -x[1]))
        elif mode == "name":
            matched.sort(key=lambda x: _norm_key(x[0].get("canonical_name", "")))
        else:
            matched.sort(key=lambda x: (x[1], x[2]), reverse=True)

        total_matched = len(matched)
        cards: list[dict[str, Any]] = []
        for d, _, _ in matched[:max_rows]:
            card = self._compact_card(d)
            if d["id"] in connected_meta:
                card["connection"] = connected_meta[d["id"]]
            cards.append(self._sanitize_dict(card, is_local_model=is_local_model))

        return {
            "ok": True,
            "total_matched": total_matched,
            "returned": len(cards),
            "people": cards,
        }

    def stats(self, *, is_local_model: bool = True) -> dict[str, Any]:
        """Return compact graph statistics (used for O(1) prompt hint & CLI)."""
        if not self.entities_path.is_file() and not self.relations_path.is_file():
            return {"people_count": 0, "relations_count": 0, "circles": {}, "top_active": []}
        self.sync_index()
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT raw_json, interaction_count, last_contact_epoch FROM people").fetchall()
            rel_rows = conn.execute("SELECT from_id, to_id FROM relations").fetchall()

        circles: dict[str, int] = {}
        visible: list[dict[str, Any]] = []
        visible_ids: set[str] = {"self"}
        for r in rows:
            d = json.loads(r["raw_json"])
            if not self._entity_allowed(d, is_local_model=is_local_model):
                continue
            visible.append(d)
            visible_ids.add(str(d.get("id") or ""))
            for c in d.get("circles") or []:
                circles[c] = circles.get(c, 0) + 1

        if is_local_model:
            rel_count = len(rel_rows)
        else:
            rel_count = sum(
                1 for rr in rel_rows
                if str(rr["from_id"]) in visible_ids and str(rr["to_id"]) in visible_ids
            )

        visible.sort(
            key=lambda d: (int(d.get("interaction_count") or 0), _parse_iso_epoch(d.get("last_contact_at", ""))),
            reverse=True,
        )
        top_active = [
            {
                "id": d["id"],
                "canonical_name": d["canonical_name"],
                "circles": d.get("circles") or [],
                "interaction_count": d.get("interaction_count", 0),
                "last_contact_at": d.get("last_contact_at", ""),
            }
            for d in visible[:10]
        ]
        return {
            "people_count": len(visible),
            "relations_count": rel_count,
            "circles": dict(sorted(circles.items(), key=lambda kv: kv[1], reverse=True)),
            "top_active": top_active,
        }

    # ── Connector Auto-Import (Zero LLM Tokens, Idempotent) ──────────────

    def import_connector_contacts(
        self,
        contacts: list[dict[str, Any]],
        *,
        channel: str,
    ) -> dict[str, int]:
        """Idempotently ingest objective contact facts from WeChat/Feishu without overwriting curated semantics.

        Each contact dict may contain:
          - id_key: 'wechat_id' | 'feishu_open_id'
          - external_id: str
          - display_name: str
          - aliases: list[str]
          - tags: list[str]
          - chats: list[str]
          - interaction_count: int
          - last_contact_at: str (ISO-8601 or epoch)
          - sensitivity: str
          - org: str (optional)
          - role: str (optional)
        """
        created = 0
        updated = 0
        skipped = 0

        with self.workspace.file_lock("people_graph"):
            entities = self.load_entities()
            # Build fast lookup map by (id_key, norm_external_id)
            ext_index: dict[tuple[str, str], str] = {}
            for pid, ent in entities.items():
                for ik, vals in ent.identities.items():
                    for v in vals:
                        ext_index[(ik, _norm_key(v))] = pid

            now_iso = utc_now_iso()
            for item in contacts:
                id_key = str(item.get("id_key") or "").strip().lower()
                ext_id = str(item.get("external_id") or "").strip()
                disp = str(item.get("display_name") or "").strip()
                if not id_key or not ext_id:
                    skipped += 1
                    continue
                if id_key == "wechat_id" and not is_likely_human_wechat_id(ext_id):
                    skipped += 1
                    continue

                aliases_in = _dedup_str_list(item.get("aliases") or [])
                chats_in = _dedup_str_list(item.get("chats") or [])
                small_chats_in = _dedup_str_list(item.get("small_chats") or [])
                tags_in = _dedup_str_list(item.get("tags") or [])
                cnt_in = max(0, int(item.get("interaction_count") or 0))
                last_raw = item.get("last_contact_at") or ""
                if isinstance(last_raw, (int, float)) and last_raw > 0:
                    last_iso = datetime.fromtimestamp(int(last_raw), tz=timezone.utc).astimezone().isoformat(timespec="seconds")
                else:
                    last_iso = str(last_raw).strip()

                inc_identities: dict[str, list[str]] = {id_key: [ext_id]}
                merged_chats_in = _dedup_str_list([*chats_in, *small_chats_in])
                if merged_chats_in:
                    inc_identities["chats"] = merged_chats_in
                if small_chats_in:
                    inc_identities["small_chats"] = small_chats_in

                existing_pid = ext_index.get((id_key, _norm_key(ext_id)))
                if existing_pid and existing_pid in entities:
                    ent = entities[existing_pid]
                    # Only enrich aliases/identities/counts; never overwrite curated canonical_name/org/role/notes
                    extra_aliases = [a for a in [disp, *aliases_in] if a and _norm_key(a) != _norm_key(ent.canonical_name)]
                    if extra_aliases:
                        ent.aliases = _dedup_str_list([*ent.aliases, *extra_aliases])
                    ent.identities = _merge_identities(ent.identities, inc_identities)
                    if tags_in:
                        ent.tags = _dedup_str_list([*ent.tags, *tags_in])
                    if cnt_in > ent.interaction_count:
                        ent.interaction_count = cnt_in
                    if last_iso:
                        ent.last_contact_at = _pick_newer_iso(ent.last_contact_at, last_iso)
                    if not ent.org and item.get("org"):
                        ent.org = str(item["org"]).strip()
                    if not ent.role and item.get("role"):
                        ent.role = str(item["role"]).strip()
                    # Tighten sensitivity if connector config became stricter (e.g. normal -> local_only)
                    inc_sens = str(item.get("sensitivity") or "").strip().lower()
                    sens_rank = {"normal": 0, "private": 1, "local_only": 2}
                    if inc_sens in sens_rank and sens_rank[inc_sens] > sens_rank.get(str(ent.sensitivity or "normal").lower(), 0):
                        ent.sensitivity = inc_sens
                    ent.updated_at = now_iso
                    updated += 1
                else:
                    canonical = disp or (aliases_in[0] if aliases_in else ext_id)
                    new_id = _make_person_id(canonical, inc_identities)
                    while new_id in entities:
                        new_id = f"{new_id}_{hashlib.sha1((ext_id + now_iso).encode()).hexdigest()[:4]}"
                    clean_aliases = [a for a in aliases_in if _norm_key(a) != _norm_key(canonical)]
                    sens = str(item.get("sensitivity") or "normal").strip().lower()
                    if sens not in ("normal", "private", "local_only"):
                        sens = "normal"
                    ent = PersonEntity(
                        id=new_id,
                        canonical_name=canonical,
                        aliases=clean_aliases,
                        identities=inc_identities,
                        circles=_dedup_str_list(item.get("circles") or []),
                        org=str(item.get("org") or "").strip(),
                        role=str(item.get("role") or "").strip(),
                        tags=tags_in,
                        sensitivity=sens,
                        source=f"connector:{channel}",
                        confidence="verified",
                        interaction_count=cnt_in,
                        last_contact_at=last_iso,
                        updated_at=now_iso,
                    )
                    entities[ent.id] = ent
                    ext_index[(id_key, _norm_key(ext_id))] = ent.id
                    created += 1

            self._save_entities_unlocked(entities)
            self._sync_index_unlocked()

        return {"created": created, "updated": updated, "skipped": skipped, "total": len(entities)}


def sync_people_from_connectors(
    workspace: Workspace,
    config: Any,
    *,
    wechat: bool = True,
    feishu: bool = True,
    limit: int = 2000,
    min_messages: int = 0,
    fetch_feishu_members: bool = True,
    auto_merge: bool = True,
    queue_outbox: bool = True,
    snapshot: bool = True,
) -> dict[str, Any]:
    """Bootstrap or incrementally refresh the People Graph from WeChat & Feishu connectors (zero LLM tokens)."""
    from better_me.connectors.feishu import FeishuConnector
    from better_me.connectors.wechat import WeChatConnector

    graph = PeopleGraph(workspace)
    report: dict[str, Any] = {"ok": True, "channels": {}}
    total_changed = 0

    if wechat:
        wx = WeChatConnector(workspace, config)
        wx_export = wx.export_contacts_for_graph(limit=limit, min_messages=min_messages)
        wx_contacts = wx_export.get("contacts") or []
        wx_stats = graph.import_connector_contacts(wx_contacts, channel="wechat") if wx_contacts else {
            "created": 0, "updated": 0, "skipped": 0, "total": len(graph.load_entities()),
        }
        total_changed += wx_stats["created"] + wx_stats["updated"]
        report["channels"]["wechat"] = {
            "ok": bool(wx_export.get("ok")),
            "source": wx_export.get("source", ""),
            "exported": len(wx_contacts),
            "crm_error": wx_export.get("crm_error", ""),
            **wx_stats,
        }

    if feishu:
        fs = FeishuConnector(workspace, config)
        fs_export = fs.export_contacts_for_graph(fetch_group_members=fetch_feishu_members)
        fs_contacts = fs_export.get("contacts") or []
        fs_stats = graph.import_connector_contacts(fs_contacts, channel="feishu") if fs_contacts else {
            "created": 0, "updated": 0, "skipped": 0, "total": len(graph.load_entities()),
        }
        total_changed += fs_stats["created"] + fs_stats["updated"]
        report["channels"]["feishu"] = {
            "ok": bool(fs_export.get("ok")),
            "exported": len(fs_contacts),
            "member_fetch_errors": fs_export.get("member_fetch_errors", 0),
            **fs_stats,
        }

    reconcile = graph.reconcile_people(auto_merge=auto_merge, queue_outbox=queue_outbox)
    report["reconcile"] = reconcile
    total_changed += reconcile.get("auto_merged_count", 0) + len(reconcile.get("newly_flagged") or [])

    report["stats"] = graph.stats(is_local_model=True)
    if snapshot and total_changed > 0:
        report["snapshot"] = workspace.snapshot(
            f"people-sync: {report['stats']['people_count']} people, {reconcile.get('auto_merged_count', 0)} auto-merged"
        )
    return report
