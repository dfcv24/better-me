"""SQLite-backed offline outbox queue, incremental file cursors, and lid-close-safe session drafts."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any


_RETRY_BACKOFF_STEPS_SEC = (5, 15, 60, 300, 600)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def compute_retry_delay(attempts: int) -> int:
    idx = max(0, min(len(_RETRY_BACKOFF_STEPS_SEC) - 1, attempts - 1))
    return _RETRY_BACKOFF_STEPS_SEC[idx]


@dataclass
class QueuedItem:
    id: int
    endpoint: str
    event_key: str
    payload: dict[str, Any]
    attempts: int
    next_retry_at: float
    status: str
    last_error: str
    created_at: str


class EdgeStore:
    """Crash-safe SQLite store powering Better Me Edge (outbox queue + cursors + drafts + KV state)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS outbox_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    endpoint TEXT NOT NULL,
                    event_key TEXT NOT NULL UNIQUE,
                    payload_json TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_at REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_outbox_status_retry
                    ON outbox_queue(status, next_retry_at, id);

                CREATE TABLE IF NOT EXISTS file_cursors (
                    file_path TEXT PRIMARY KEY,
                    file_id TEXT NOT NULL DEFAULT '',
                    byte_offset INTEGER NOT NULL DEFAULT 0,
                    mtime REAL NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS session_drafts (
                    draft_key TEXT PRIMARY KEY,
                    tool_name TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    file_id TEXT NOT NULL DEFAULT '',
                    pending_offset INTEGER NOT NULL DEFAULT 0,
                    project_path TEXT NOT NULL DEFAULT '',
                    entries_json TEXT NOT NULL DEFAULT '[]',
                    last_activity_ts REAL NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS import_stats (
                    source TEXT PRIMARY KEY,
                    batches_sent INTEGER NOT NULL DEFAULT 0,
                    items_sent INTEGER NOT NULL DEFAULT 0,
                    last_sent_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS recent_imports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sent_at TEXT NOT NULL,
                    source TEXT NOT NULL,
                    title TEXT NOT NULL,
                    item_count INTEGER NOT NULL DEFAULT 1,
                    routing_mode TEXT NOT NULL DEFAULT '',
                    endpoint TEXT NOT NULL DEFAULT ''
                );
                """
            )

    # ── Outbox Queue ─────────────────────────────────────────────────────

    def enqueue(self, endpoint: str, payload: dict[str, Any], *, event_key: str) -> bool:
        """Atomically enqueue an HTTP ingest payload. Returns True if newly added, False if duplicate key."""
        raw = json.dumps(payload, ensure_ascii=False)
        now_iso = _now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO outbox_queue(endpoint, event_key, payload_json, attempts, next_retry_at, status, last_error, created_at)
                VALUES (?, ?, ?, 0, 0, 'pending', '', ?)
                """,
                (endpoint, event_key, raw, now_iso),
            )
            return cur.rowcount == 1

    def due_items(self, *, limit: int = 20, now_ts: float | None = None) -> list[QueuedItem]:
        now = time.time() if now_ts is None else float(now_ts)
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT id, endpoint, event_key, payload_json, attempts, next_retry_at, status, last_error, created_at
                FROM outbox_queue
                WHERE status = 'pending' AND next_retry_at <= ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (now, max(1, int(limit))),
            ).fetchall()
        out: list[QueuedItem] = []
        for r in rows:
            try:
                payload = json.loads(r["payload_json"])
            except json.JSONDecodeError:
                payload = {}
            out.append(
                QueuedItem(
                    id=int(r["id"]),
                    endpoint=str(r["endpoint"]),
                    event_key=str(r["event_key"]),
                    payload=payload if isinstance(payload, dict) else {},
                    attempts=int(r["attempts"]),
                    next_retry_at=float(r["next_retry_at"]),
                    status=str(r["status"]),
                    last_error=str(r["last_error"]),
                    created_at=str(r["created_at"]),
                )
            )
        return out

    def mark_sent(self, item_id: int) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM outbox_queue WHERE id = ?", (item_id,))

    def mark_retry(self, item_id: int, error: str, *, now_ts: float | None = None) -> int:
        now = time.time() if now_ts is None else float(now_ts)
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute("SELECT attempts FROM outbox_queue WHERE id = ?", (item_id,)).fetchone()
            attempts = (int(row["attempts"]) if row else 0) + 1
            delay = compute_retry_delay(attempts)
            conn.execute(
                "UPDATE outbox_queue SET attempts = ?, next_retry_at = ?, last_error = ? WHERE id = ?",
                (attempts, now + delay, (error or "")[:500], item_id),
            )
            return delay

    def mark_dead_letter(self, item_id: int, error: str) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE outbox_queue SET status = 'dead_letter', last_error = ? WHERE id = ?",
                ((error or "")[:500], item_id),
            )

    def queue_stats(self) -> dict[str, int]:
        with self._lock, closing(self._connect()) as conn:
            pending = conn.execute("SELECT COUNT(*) FROM outbox_queue WHERE status = 'pending'").fetchone()[0]
            dead = conn.execute("SELECT COUNT(*) FROM outbox_queue WHERE status = 'dead_letter'").fetchone()[0]
            drafts = conn.execute("SELECT COUNT(*) FROM session_drafts").fetchone()[0]
        return {"pending": int(pending), "dead_letter": int(dead), "active_drafts": int(drafts)}

    # ── Persistent Import Ledger & Recent Feed ───────────────────────────

    def record_import(
        self,
        *,
        source: str,
        title: str,
        item_count: int = 1,
        routing_mode: str = "",
        endpoint: str = "",
    ) -> None:
        clean_src = (source or "unknown").strip()[:80] or "unknown"
        clean_title = (title or clean_src).strip()[:200]
        cnt = max(0, int(item_count))
        now_iso = _now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO import_stats(source, batches_sent, items_sent, last_sent_at)
                VALUES (?, 1, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    batches_sent = batches_sent + 1,
                    items_sent = items_sent + excluded.items_sent,
                    last_sent_at = excluded.last_sent_at
                """,
                (clean_src, cnt, now_iso),
            )
            conn.execute(
                """
                INSERT INTO recent_imports(sent_at, source, title, item_count, routing_mode, endpoint)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (now_iso, clean_src, clean_title, cnt, (routing_mode or "")[:40], (endpoint or "")[:80]),
            )
            conn.execute(
                """
                DELETE FROM recent_imports
                WHERE id NOT IN (SELECT id FROM recent_imports ORDER BY id DESC LIMIT 100)
                """
            )

    def import_summary(self, *, recent_limit: int = 30) -> dict[str, Any]:
        with self._lock, closing(self._connect()) as conn:
            stat_rows = conn.execute(
                "SELECT source, batches_sent, items_sent, last_sent_at FROM import_stats ORDER BY items_sent DESC, source ASC"
            ).fetchall()
            rec_rows = conn.execute(
                """
                SELECT sent_at, source, title, item_count, routing_mode, endpoint
                FROM recent_imports
                ORDER BY id DESC
                LIMIT ?
                """,
                (max(1, min(100, int(recent_limit))),),
            ).fetchall()

        by_source: dict[str, dict[str, Any]] = {}
        total_batches = 0
        total_items = 0
        for r in stat_rows:
            src = str(r["source"])
            b = int(r["batches_sent"])
            it = int(r["items_sent"])
            total_batches += b
            total_items += it
            by_source[src] = {
                "batches": b,
                "items": it,
                "last_sent_at": str(r["last_sent_at"]),
            }

        recent = [
            {
                "sent_at": str(r["sent_at"]),
                "source": str(r["source"]),
                "title": str(r["title"]),
                "item_count": int(r["item_count"]),
                "routing_mode": str(r["routing_mode"]),
                "endpoint": str(r["endpoint"]),
            }
            for r in rec_rows
        ]
        return {
            "total_batches": total_batches,
            "total_items": total_items,
            "by_source": by_source,
            "recent": recent,
        }

    # ── File Cursors & Lid-Close-Safe Session Drafts ─────────────────────

    def get_file_cursor(self, file_path: str) -> tuple[str, int, float]:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT file_id, byte_offset, mtime FROM file_cursors WHERE file_path = ?",
                (file_path,),
            ).fetchone()
            if not row:
                return "", 0, 0.0
            return str(row["file_id"]), int(row["byte_offset"]), float(row["mtime"])

    def set_file_cursor(self, file_path: str, *, file_id: str, byte_offset: int, mtime: float) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO file_cursors(file_path, file_id, byte_offset, mtime, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (file_path, file_id, max(0, int(byte_offset)), float(mtime), _now_iso()),
            )

    def get_draft(self, draft_key: str) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM session_drafts WHERE draft_key = ?", (draft_key,)).fetchone()
            if not row:
                return None
            try:
                entries = json.loads(row["entries_json"])
            except json.JSONDecodeError:
                entries = []
            return {
                "draft_key": str(row["draft_key"]),
                "tool_name": str(row["tool_name"]),
                "session_id": str(row["session_id"]),
                "file_path": str(row["file_path"]),
                "file_id": str(row["file_id"]),
                "pending_offset": int(row["pending_offset"]),
                "project_path": str(row["project_path"]),
                "entries": entries if isinstance(entries, list) else [],
                "last_activity_ts": float(row["last_activity_ts"]),
            }

    def save_draft(
        self,
        *,
        draft_key: str,
        tool_name: str,
        session_id: str,
        file_path: str,
        file_id: str,
        pending_offset: int,
        project_path: str,
        entries: list[dict[str, Any]],
        last_activity_ts: float,
    ) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO session_drafts(
                    draft_key, tool_name, session_id, file_path, file_id,
                    pending_offset, project_path, entries_json, last_activity_ts, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft_key,
                    tool_name,
                    session_id,
                    file_path,
                    file_id,
                    max(0, int(pending_offset)),
                    project_path,
                    json.dumps(entries, ensure_ascii=False),
                    float(last_activity_ts),
                    _now_iso(),
                ),
            )

    def delete_draft(self, draft_key: str) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM session_drafts WHERE draft_key = ?", (draft_key,))

    def list_drafts(self) -> list[dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM session_drafts ORDER BY last_activity_ts ASC").fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                entries = json.loads(row["entries_json"])
            except json.JSONDecodeError:
                entries = []
            out.append(
                {
                    "draft_key": str(row["draft_key"]),
                    "tool_name": str(row["tool_name"]),
                    "session_id": str(row["session_id"]),
                    "file_path": str(row["file_path"]),
                    "file_id": str(row["file_id"]),
                    "pending_offset": int(row["pending_offset"]),
                    "project_path": str(row["project_path"]),
                    "entries": entries if isinstance(entries, list) else [],
                    "last_activity_ts": float(row["last_activity_ts"]),
                }
            )
        return out

    def commit_draft_to_outbox(
        self,
        *,
        draft_key: str,
        file_path: str,
        file_id: str,
        new_offset: int,
        mtime: float,
        endpoint: str,
        event_key: str,
        payload: dict[str, Any],
    ) -> bool:
        """Atomically enqueue flushed session slice, advance file_cursor, and clear draft in one SQLite transaction.

        Guarantees zero data loss across laptop lid-close or sudden reboot.
        """
        raw = json.dumps(payload, ensure_ascii=False)
        now_iso = _now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO outbox_queue(endpoint, event_key, payload_json, attempts, next_retry_at, status, last_error, created_at)
                VALUES (?, ?, ?, 0, 0, 'pending', '', ?)
                """,
                (endpoint, event_key, raw, now_iso),
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO file_cursors(file_path, file_id, byte_offset, mtime, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (file_path, file_id, max(0, int(new_offset)), float(mtime), now_iso),
            )
            conn.execute("DELETE FROM session_drafts WHERE draft_key = ?", (draft_key,))
            return cur.rowcount == 1

    def discard_draft(
        self,
        *,
        draft_key: str,
        file_path: str,
        file_id: str,
        new_offset: int,
        mtime: float,
    ) -> None:
        """Advance cursor and drop draft when a project is ignored or produced no meaningful signal."""
        now_iso = _now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO file_cursors(file_path, file_id, byte_offset, mtime, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (file_path, file_id, max(0, int(new_offset)), float(mtime), now_iso),
            )
            conn.execute("DELETE FROM session_drafts WHERE draft_key = ?", (draft_key,))

    # ── Generic KV State ─────────────────────────────────────────────────

    def get_kv(self, key: str, default: str = "") -> str:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_kv(self, key: str, value: str) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO kv_state(key, value, updated_at) VALUES (?, ?, ?)",
                (key, str(value), _now_iso()),
            )
