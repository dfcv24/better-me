"""Zero-dependency local SQLite FTS5 chunked timeline & workspace search index with CJK bigram support."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sqlite3
from typing import Any

from better_me.guard import check_privacy_for_model, sanitize_for_model
from better_me.ingest import parse_frontmatter
from better_me.workspace import Workspace


_SCHEMA_VERSION = "2"
_MAX_INDEX_BYTES = 10_000_000
_CHUNK_MAX_LINES = 40
_CHUNK_MAX_CHARS = 3000
_CHUNK_OVERLAP_LINES = 5

_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_.-]{2,}")


def tokenize_for_fts(text: str, *, for_query: bool = False) -> str:
    """Produce FTS5-friendly space-separated tokens supporting both CJK bigrams and ASCII words.

    Documents index both CJK bigrams and unigrams (so 1-char queries still work).
    Multi-char CJK queries use bigrams only so AND matching hits inside longer CJK sentences without unigram noise.
    """
    if not text:
        return ""
    tokens: list[str] = []
    for match in _ASCII_WORD_RE.finditer(text.lower()):
        tokens.append(match.group(0))
    for match in _CJK_RE.finditer(text):
        run = match.group(0)
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
            if not for_query:
                for ch in run:
                    tokens.append(ch)
    return " ".join(tokens)


def _extract_day_epoch(meta: dict[str, Any], rel_path: str, mtime_sec: float) -> int:
    ts_raw = str(meta.get("timestamp", "")).strip()
    if ts_raw:
        try:
            dt = datetime.fromisoformat(ts_raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            pass
    m = re.search(r"(\d{4})(\d{2})(\d{2})", Path(rel_path).name)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            pass
    return int(mtime_sec)


def _parse_date_bound(value: str, *, end_of_day: bool = False) -> int | None:
    raw = value.strip()
    if not raw:
        return None
    local_tz = datetime.now(timezone.utc).astimezone().tzinfo
    try:
        if len(raw) == 10 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            dt = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=local_tz)
            if end_of_day:
                dt = dt + timedelta(days=1) - timedelta(seconds=1)
            return int(dt.timestamp())
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=local_tz)
        return int(dt.timestamp())
    except ValueError:
        return None


def _chunk_lines(raw_text: str) -> list[tuple[int, int, str]]:
    """Split full file text into overlapping line-indexed chunks so arbitrarily long files are fully indexed."""
    lines = raw_text.splitlines()
    if not lines:
        return [(1, 1, "")]

    chunks: list[tuple[int, int, str]] = []
    n = len(lines)
    idx = 0
    while idx < n:
        start = idx
        buf: list[str] = []
        char_len = 0
        while idx < n and len(buf) < _CHUNK_MAX_LINES:
            ln = lines[idx]
            if buf and char_len + len(ln) + 1 > _CHUNK_MAX_CHARS:
                break
            buf.append(ln)
            char_len += len(ln) + 1
            idx += 1
        end = idx  # 1-indexed inclusive is `end`, 1-indexed start is `start + 1`
        chunks.append((start + 1, end, "\n".join(buf)))
        if idx >= n:
            break
        # Overlap a few lines so boundary phrases/conversations retain context
        next_idx = max(start + 1, idx - _CHUNK_OVERLAP_LINES)
        idx = next_idx
    return chunks


class TimelineIndex:
    """Incrementally maintained chunk-level SQLite FTS5 index stored in workspace/.state/timeline_index.db."""

    def __init__(self, workspace: Workspace) -> None:
        self.workspace = workspace
        self.db_path = workspace.root / ".state" / "timeline_index.db"

    def _connect_unlocked(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        row = conn.execute("SELECT value FROM schema_meta WHERE key = 'version'").fetchone()
        if row is None or str(row["value"]) != _SCHEMA_VERSION:
            conn.execute("DROP TABLE IF EXISTS docs_fts")
            conn.execute("DROP TABLE IF EXISTS docs_chunks")
            conn.execute("DROP TABLE IF EXISTS docs_meta")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS docs_meta (
                    path TEXT PRIMARY KEY,
                    mtime_ns INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    sensitivity TEXT NOT NULL,
                    ts_epoch INTEGER NOT NULL,
                    total_lines INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS docs_chunks (
                    chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL,
                    start_line INTEGER NOT NULL,
                    end_line INTEGER NOT NULL,
                    chunk_text TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_path ON docs_chunks(path)")
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
                    chunk_id UNINDEXED,
                    path UNINDEXED,
                    tokens
                )
                """
            )
            conn.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('version', ?)", (_SCHEMA_VERSION,))
            conn.commit()
        return conn

    def _connect(self) -> sqlite3.Connection:
        with self.workspace.file_lock("timeline_index"):
            return self._connect_unlocked()

    def sync(self) -> dict[str, int]:
        """Incrementally index new/modified Markdown files under workspace with full chunk coverage."""
        indexable_files = [
            rel
            for rel in self.workspace.list_files(".")
            if rel.endswith(".md") and not rel.startswith("outbox/")
        ]
        current_set = set(indexable_files)
        indexed = 0
        removed = 0

        with self.workspace.file_lock("timeline_index"), closing(self._connect_unlocked()) as conn:
            with conn:
                existing: dict[str, tuple[int, int]] = {
                    row["path"]: (int(row["mtime_ns"]), int(row["size"]))
                    for row in conn.execute("SELECT path, mtime_ns, size FROM docs_meta")
                }

                for old_path in set(existing.keys()) - current_set:
                    conn.execute("DELETE FROM docs_meta WHERE path = ?", (old_path,))
                    conn.execute("DELETE FROM docs_chunks WHERE path = ?", (old_path,))
                    conn.execute("DELETE FROM docs_fts WHERE path = ?", (old_path,))
                    removed += 1

                for rel in indexable_files:
                    full = self.workspace.root / rel
                    try:
                        st = full.stat()
                    except OSError:
                        continue
                    if st.st_size > _MAX_INDEX_BYTES:
                        continue
                    prev = existing.get(rel)
                    if prev == (st.st_mtime_ns, st.st_size):
                        continue
                    try:
                        raw = full.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue

                    meta, _ = parse_frontmatter(raw)
                    source = str(meta.get("source", rel.split("/", 1)[0]))
                    actor = str(meta.get("actor", "unknown")).strip().lower()
                    sensitivity = str(meta.get("sensitivity", "normal")).strip().lower()
                    ts_epoch = _extract_day_epoch(meta, rel, st.st_mtime)
                    total_lines = len(raw.splitlines()) or 1
                    title_hint = str(meta.get("title", "")).strip()

                    conn.execute(
                        """
                        INSERT OR REPLACE INTO docs_meta
                        (path, mtime_ns, size, source, actor, sensitivity, ts_epoch, total_lines)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (rel, st.st_mtime_ns, st.st_size, source, actor, sensitivity, ts_epoch, total_lines),
                    )
                    conn.execute("DELETE FROM docs_chunks WHERE path = ?", (rel,))
                    conn.execute("DELETE FROM docs_fts WHERE path = ?", (rel,))

                    chunks = _chunk_lines(raw)
                    for chunk_idx, (start_line, end_line, chunk_text) in enumerate(chunks):
                        cur = conn.execute(
                            """
                            INSERT INTO docs_chunks (path, start_line, end_line, chunk_text)
                            VALUES (?, ?, ?, ?)
                            """,
                            (rel, start_line, end_line, chunk_text),
                        )
                        chunk_id = int(cur.lastrowid)
                        token_input = f"{rel}\n{title_hint}\n{chunk_text}" if chunk_idx == 0 else chunk_text
                        tokens = tokenize_for_fts(token_input)
                        conn.execute(
                            "INSERT INTO docs_fts (chunk_id, path, tokens) VALUES (?, ?, ?)",
                            (chunk_id, rel, tokens),
                        )
                    indexed += 1

        return {"indexed": indexed, "removed": removed, "total": len(current_set)}

    def search(
        self,
        query: str,
        *,
        scope: str = ".",
        source: str = "",
        actor: str = "",
        days: int = 0,
        date_from: str = "",
        date_to: str = "",
        limit: int = 15,
        is_local_model: bool = False,
    ) -> list[dict[str, Any]]:
        """Search chunked workspace timeline with BM25 ranking, line-numbered context snippets, and privacy guard."""
        q = query.strip()
        if not q:
            return []
        self.sync()

        raw_terms = list(dict.fromkeys(tokenize_for_fts(q, for_query=True).split()))
        if not raw_terms:
            return []

        scope_clean = scope.strip().strip("/")
        if scope_clean == ".":
            scope_clean = ""
        actor_clean = actor.strip().lower()
        cutoff_from = _parse_date_bound(date_from, end_of_day=False)
        cutoff_to = _parse_date_bound(date_to, end_of_day=True)
        if days > 0:
            days_epoch = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp())
            cutoff_from = max(cutoff_from, days_epoch) if cutoff_from is not None else days_epoch

        max_rows = max(1, min(30, limit))

        def _run_fts(expr: str) -> list[sqlite3.Row]:
            sql = """
                SELECT m.path, m.source, m.actor, m.sensitivity, m.ts_epoch, m.total_lines,
                       c.start_line, c.end_line, c.chunk_text,
                       bm25(docs_fts) AS score
                FROM docs_fts
                JOIN docs_chunks c ON c.chunk_id = docs_fts.chunk_id
                JOIN docs_meta m ON m.path = c.path
                WHERE docs_fts MATCH ?
            """
            params: list[Any] = [expr]
            if scope_clean:
                sql += " AND (m.path = ? OR m.path LIKE ?)"
                params.extend([scope_clean, f"{scope_clean}/%"])
            if source.strip():
                sql += " AND m.source LIKE ?"
                params.append(f"%{source.strip()}%")
            if actor_clean:
                sql += " AND m.actor = ?"
                params.append(actor_clean)
            if cutoff_from is not None:
                sql += " AND m.ts_epoch >= ?"
                params.append(cutoff_from)
            if cutoff_to is not None:
                sql += " AND m.ts_epoch <= ?"
                params.append(cutoff_to)
            if not is_local_model:
                sql += " AND LOWER(m.sensitivity) != 'local_only'"
            sql += " ORDER BY score ASC, m.ts_epoch DESC LIMIT ?"
            params.append(max_rows * 4)
            with closing(self._connect()) as conn:
                return conn.execute(sql, params).fetchall()

        quoted = [f'"{t.replace(chr(34), "")}"' for t in raw_terms[:10] if t]
        rows: list[sqlite3.Row] = []
        if quoted:
            try:
                rows = _run_fts(" AND ".join(quoted))
                if not rows and len(quoted) > 1:
                    rows = _run_fts(" OR ".join(quoted))
            except sqlite3.OperationalError:
                rows = []

        hits: list[dict[str, Any]] = []
        per_file_lines: dict[str, list[int]] = {}
        for row in rows:
            rel = str(row["path"])
            privacy = check_privacy_for_model(
                {"sensitivity": row["sensitivity"]}, is_local_model=is_local_model, rel_path=rel
            )
            if not privacy.allowed:
                continue

            match_line, snip_start, snip_end, snippet = _extract_context_snippet(
                str(row["chunk_text"]), int(row["start_line"]), q, raw_terms
            )
            # Deduplicate overlapping hits within the same file; cap at 2 hits per file for diversity
            seen_lines = per_file_lines.setdefault(rel, [])
            if len(seen_lines) >= 2 or any(abs(match_line - prev) <= 4 for prev in seen_lines):
                continue
            seen_lines.append(match_line)

            clean_snippet, _ = sanitize_for_model(snippet, is_local_model=is_local_model)
            ts_str = datetime.fromtimestamp(int(row["ts_epoch"]), tz=timezone.utc).astimezone().strftime("%Y-%m-%d")
            hits.append(
                {
                    "path": rel,
                    "source": row["source"],
                    "actor": row["actor"],
                    "date": ts_str,
                    "line": match_line,
                    "line_range": f"{snip_start}-{snip_end}",
                    "total_lines": int(row["total_lines"]),
                    "snippet": clean_snippet,
                }
            )
            if len(hits) >= max_rows:
                break
        return hits


def _extract_context_snippet(
    chunk_text: str,
    chunk_start_line: int,
    query: str,
    terms: list[str],
    *,
    context_radius: int = 2,
) -> tuple[int, int, int, str]:
    """Locate the best matching line inside a chunk and return (match_line, start_line, end_line, formatted_snippet)."""
    lines = chunk_text.splitlines()
    if not lines:
        return chunk_start_line, chunk_start_line, chunk_start_line, ""

    q_low = query.lower()
    best_idx = 0
    best_score = -1
    in_frontmatter = chunk_start_line == 1 and lines[0].strip() == "---"
    frontmatter_end = -1
    if in_frontmatter:
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                frontmatter_end = i
                break

    for idx, ln in enumerate(lines):
        stripped = ln.strip()
        if not stripped:
            continue
        # Slight penalty for frontmatter lines so real body lines win ties
        fm_penalty = -1 if idx <= frontmatter_end else 0
        low = stripped.lower()
        score = (10 if q_low in low else sum(1 for t in terms if t in low)) + fm_penalty
        if score > best_score:
            best_score = score
            best_idx = idx

    win_start = max(0, best_idx - context_radius)
    win_end = min(len(lines) - 1, best_idx + context_radius)
    formatted: list[str] = []
    for i in range(win_start, win_end + 1):
        txt = lines[i].strip()
        if not txt:
            continue
        formatted.append(f"L{chunk_start_line + i}: {txt[:220]}")
    snippet = "\n".join(formatted)[:650]
    return (
        chunk_start_line + best_idx,
        chunk_start_line + win_start,
        chunk_start_line + win_end,
        snippet,
    )
