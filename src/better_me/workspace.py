"""Pure-file workspace management, Git auto-snapshots, outbox queue, and telemetry."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Iterator
import uuid

from better_me.guard import PermissionDeniedError, check_inbox_archive_allowed, safe_resolve


_SAFE_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/^~@{}:-]*$")
_INBOX_TS_PREFIX_RE = re.compile(r"^(\d{14})")


def _inspect_inbox_file(path: Path) -> tuple[bool, str, int | None]:
    """Read frontmatter header (<=1KB) to classify bootstrap vs real-time and extract sortable timestamp."""
    is_bootstrap = False
    fm_ts = ""
    try:
        with path.open("rb") as fh:
            head = fh.read(4096).decode("utf-8", errors="ignore").replace("\r\n", "\n").replace("\r", "\n")
    except OSError:
        head = ""
    if head.startswith("---\n"):
        end = head.find("\n---\n", 4)
        if end == -1 and head.endswith("\n---"):
            end = len(head) - 4
        if end != -1:
            for line in head[4:end].splitlines():
                if line.startswith("tags:"):
                    tags = {t.strip().lower() for t in line.split(":", 1)[1].split(",") if t.strip()}
                    if "bootstrap" in tags:
                        is_bootstrap = True
                elif line.startswith("timestamp:"):
                    fm_ts = line.split(":", 1)[1].strip()
    m = _INBOX_TS_PREFIX_RE.match(path.name)
    ts_digits = m.group(1) if m else re.sub(r"[^0-9]", "", fm_ts)[:14]
    epoch_sec: int | None = None
    if len(ts_digits) >= 14:
        try:
            epoch_sec = int(datetime.strptime(ts_digits[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            epoch_sec = None
    return is_bootstrap, ts_digits, epoch_sec


def atomic_write_text(path: Path, content: str, *, mode: int | None = None) -> None:
    """Atomically write UTF-8 text via temp file + os.replace to prevent partial reads/corrupt files."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        if mode is not None:
            fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        else:
            tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _validate_git_ref(ref: str) -> str:
    cleaned = ref.strip()
    if not cleaned or cleaned.startswith("-") or not _SAFE_GIT_REF_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid Git ref: {ref!r}")
    return cleaned


def _extract_month_bucket_from_file(path: Path) -> str:
    """Infer YYYY-MM archive bucket from frontmatter timestamp or filename prefix, falling back to now."""
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:1024]
    except OSError:
        head = ""
    if head.startswith("---\n"):
        end = head.find("\n---\n", 4)
        if end != -1:
            for line in head[4:end].splitlines():
                if line.startswith("timestamp:"):
                    val = line.split(":", 1)[1].strip()
                    m = re.match(r"(\d{4}-\d{2})", val)
                    if m:
                        return m.group(1)
    m = re.match(r"(\d{4})(\d{2})\d{2}", path.name)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return datetime.now().strftime("%Y-%m")


DEFAULT_IDENTITY = """# Identity — 我是谁与我在乎什么

> 本文件由我本人维护（Better Me 只读，如需建议修改会通过 outbox 提出）。
> 不必写得很长，随时随地补充或修正即可。

## 当前最重要的事
- （填写你现阶段最想做成的 1~3 件核心事情）

## 我的价值锚点与底线
- （例如：优先长期复利、重视承诺兑现、不为了短期迎合牺牲核心原则）

## 我已知的弱点 / 希望 Better Me 帮我兜底的地方
- 忙起来容易忘记口头承诺和跟进节点
- 多线程并行时容易顾此失彼或漏看关键变化
- 疲惫或情绪波动时容易拖延或草率答应

## 长期个人兴趣（无需功利交付日期）
- （例如：历史、技术架构、阅读等）
"""

DEFAULT_RECENT_MEMORY = """# 近期脉络（滚动压缩）

> 每次消化后滚动更新、压缩与清理噪声，只留当下有效脉络，不记唤醒流水账。原始流水保留在 `archive/` 中。

（尚无记录）
"""

DEFAULT_SELF_MEMORY = """# 关于我（持续演化）

> 我对自己持续演化的理解——真正影响判断与选择的东西（目标、审美、直觉、处境与张力），不设固定栏目。只沉淀跨时间反复印证的真实理解，不急着把单次偶发或系统调试对话硬套成规律。

（尚无记录）
"""

DEFAULT_PEOPLE_MEMORY = """# 人际与沟通脉络

> 记录重要人物、关系背景、沟通分寸（优先留 1-2 句真实原话切片与媒介习惯，少写空洞形容词）与承诺往来。区分本人表态与第三方说法。

（尚无记录）
"""

DEFAULT_PRINCIPLES_MEMORY = """# 判断逻辑与经验

> 记录我自己的判断逻辑、底线与经现实印证过的经验。外部说法在我认同或现实验证前不混入；被推翻的旧判断直接改写删掉。

（尚无记录）
"""

DEFAULT_INTERESTS_MEMORY = """# 个人兴趣与深度探索脉络

> 记录持续关注的问题、已探讨到哪一步、待验证的反方视角。无须强行设交付日期。

（尚无记录）
"""

DEFAULT_PREDICTIONS_MEMORY = """# 影子预判（待现实揭晓）

> 静默记录可证伪的事前预判（① 猜我会怎么拍板/回复，或 ② 猜后续最可能爆什么坑或走向什么结果），不打扰、不事后诸葛亮。现实结果流回后调用 `record_outcome` 落账，并从本文件清掉已结案项，始终保持轻装。

（尚无未结案预判）
"""

DEFAULT_THREADS = """# 活线程与未来方向（Threads & Horizons）

> 持续维护。不是死板的待办清单，而是动态追踪我真正未闭环事项的当下进度、卡点与新探索方向；过时或被推翻的旧状态直接覆写，不留变更流水账。

## 进行中 / 未完成事项（Active Threads）
（暂无）

## 等待中 / 待核实（Waiting & Hypotheses）
（暂无）

## 未来可做的事与探索方向（Horizons）
（暂无）

## 近期已闭环 / 已取消（Recently Closed）
（暂无）
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@dataclass
class OutboxItem:
    id: str
    kind: str  # physical_handoff | missing_tool | external_action_approval | deliverable | decision
    title: str
    body: str
    urgency: str = "normal"  # low | normal | high
    deliver_after: str = ""  # ISO-8601 timestamp; empty means ready immediately at next delivery window
    delivery_mode: str = "push"  # push (proactive Feishu/notification) | on_next_chat (held in pocket for next conversation)
    related_thread: str = ""
    missing_capability: str = ""
    draft_payload: dict[str, Any] | None = None
    status: str = "pending"  # pending | delivered | resolved | dismissed
    created_at: str = ""
    delivered_at: str = ""
    feedback: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_SAFE_OUTBOX_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


class Workspace:
    """Manages the local pure-file workspace with Git snapshotting."""

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()

    @property
    def inbox_dir(self) -> Path:
        return self.root / "inbox"

    @property
    def archive_dir(self) -> Path:
        return self.root / "archive"

    @property
    def memory_dir(self) -> Path:
        return self.root / "memory"

    @property
    def outputs_dir(self) -> Path:
        return self.root / "outputs"

    @property
    def outbox_dir(self) -> Path:
        return self.root / "outbox"

    @property
    def telemetry_dir(self) -> Path:
        return self.root / "telemetry"

    def init(self) -> bool:
        """Create canonical directories, starter files, and initialize Git tracking.

        Returns True if newly initialized, False if already existed.
        """
        existed = (self.root / "threads.md").is_file() and (self.root / ".git").exists()

        for d in (
            self.root,
            self.inbox_dir,
            self.archive_dir,
            self.memory_dir,
            self.outputs_dir,
            self.outbox_dir,
            self.telemetry_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

        starter_files = {
            self.root / "identity.md": DEFAULT_IDENTITY,
            self.memory_dir / "recent.md": DEFAULT_RECENT_MEMORY,
            self.memory_dir / "self.md": DEFAULT_SELF_MEMORY,
            self.memory_dir / "people.md": DEFAULT_PEOPLE_MEMORY,
            self.memory_dir / "principles.md": DEFAULT_PRINCIPLES_MEMORY,
            self.memory_dir / "interests.md": DEFAULT_INTERESTS_MEMORY,
            self.memory_dir / "predictions.md": DEFAULT_PREDICTIONS_MEMORY,
            self.root / "threads.md": DEFAULT_THREADS,
        }
        for path, content in starter_files.items():
            if not path.exists():
                path.write_text(content, encoding="utf-8")

        self._ensure_gitignore()

        for keep_dir in (self.inbox_dir, self.archive_dir, self.outputs_dir, self.outbox_dir, self.telemetry_dir):
            keep_file = keep_dir / ".gitkeep"
            if not keep_file.exists():
                keep_file.write_text("", encoding="utf-8")

        self._ensure_git()
        if not existed:
            from better_me.prompts import CURRENT_MEMORY_FORMAT_VERSION

            self.set_memory_format_version(CURRENT_MEMORY_FORMAT_VERSION, trigger="init")
            self.snapshot("chore: initialize better-me workspace")
        return not existed

    @property
    def memory_migration_state_path(self) -> Path:
        return self.root / ".state" / "memory_migration.json"

    def get_memory_format_version(self) -> int:
        """Return the last completed memory format version stored under .state/ (0 if never recorded)."""
        path = self.memory_migration_state_path
        if not path.is_file():
            return 0
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return max(0, int(data.get("version", 0)))
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            return 0

    def set_memory_format_version(
        self,
        version: int,
        *,
        trigger: str = "",
        commit: str = "",
        note: str = "",
    ) -> None:
        payload = {
            "version": int(version),
            "updated_at": utc_now_iso(),
            "trigger": trigger,
            "commit": commit,
            "note": note,
        }
        atomic_write_text(
            self.memory_migration_state_path,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        )

    def has_accumulated_memory(self) -> bool:
        """Return True if top-level memory/*.md or threads.md contain real content beyond starter placeholders."""
        placeholders = {"（尚无记录）", "（暂无）", "(尚无记录)", "(暂无)", "（尚无未结案预判）", "(尚无未结案预判)"}
        candidates: list[Path] = []
        if self.memory_dir.is_dir():
            candidates.extend(sorted(p for p in self.memory_dir.glob("*.md") if p.is_file()))
        threads_path = self.root / "threads.md"
        if threads_path.is_file():
            candidates.append(threads_path)
        for path in candidates:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or line.startswith(">") or line in placeholders:
                    continue
                return True
        return False

    def normalize_legacy_identity_header(self) -> bool:
        """Replace only the legacy PA boilerplate comment in identity.md without touching user content."""
        id_path = self.root / "identity.md"
        if not id_path.is_file():
            return False
        try:
            text = id_path.read_text(encoding="utf-8")
        except OSError:
            return False
        legacy = "> 本文件由用户本人维护（PA 只读，如需建议修改会通过 outbox 提出）。"
        updated = "> 本文件由我本人维护（Better Me 只读，如需建议修改会通过 outbox 提出）。"
        if legacy not in text:
            return False
        atomic_write_text(id_path, text.replace(legacy, updated, 1))
        return True

    def _run_git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(self.root),
            text=True,
            capture_output=True,
            check=check,
        )

    def _ensure_gitignore(self) -> None:
        ws_gitignore = self.root / ".gitignore"
        required = [".state/", "*.tmp", ".*.tmp"]
        if not ws_gitignore.exists():
            ws_gitignore.write_text("\n".join(required) + "\n", encoding="utf-8")
            return
        try:
            existing = ws_gitignore.read_text(encoding="utf-8")
        except OSError:
            return
        lines = [ln.strip() for ln in existing.splitlines()]
        missing = [pat for pat in required if pat not in lines]
        if missing:
            sep = "" if (not existing or existing.endswith("\n")) else "\n"
            ws_gitignore.write_text(existing + sep + "\n".join(missing) + "\n", encoding="utf-8")

    def _ensure_git(self) -> None:
        self._ensure_gitignore()
        if not (self.root / ".git").exists():
            self._run_git("init", "-b", "main", check=False)
            if not (self.root / ".git").exists():
                self._run_git("init")
            self._run_git("config", "user.name", "Better Me")
            self._run_git("config", "user.email", "better-me@local")

    @contextmanager
    def file_lock(self, name: str, *, non_blocking: bool = False) -> Iterator[None]:
        """Cross-thread & cross-process advisory file lock stored under .state/."""
        lock_dir = self.root / ".state"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_path = lock_dir / f"{name}.lock"
        mode = fcntl.LOCK_EX | (fcntl.LOCK_NB if non_blocking else 0)
        with lock_path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), mode)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def _git_lock(self) -> Iterator[None]:
        """Cross-thread & cross-process lock preventing concurrent .git/index.lock collisions."""
        with self.file_lock("git"):
            yield

    def file_sha256(self, rel_path: str) -> str:
        """Return SHA-256 hex digest of a workspace file, or empty string if it does not exist."""
        path = safe_resolve(self.root, rel_path)
        if not path.is_file():
            return ""
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def snapshot(self, message: str) -> dict[str, Any]:
        """Commit any workspace changes so every wakeup is inspectable and reversible."""
        with self._git_lock():
            self._ensure_git()
            self._run_git("add", "-A")
            status = self._run_git("status", "--porcelain")
            if not status.stdout.strip():
                head = self._run_git("rev-parse", "--short", "HEAD", check=False)
                return {
                    "committed": False,
                    "commit": head.stdout.strip(),
                    "stat": "no changes",
                }
            self._run_git("commit", "-m", message)
            head = self._run_git("rev-parse", "--short", "HEAD")
            stat = self._run_git("show", "--stat", "--oneline", "HEAD")
            return {
                "committed": True,
                "commit": head.stdout.strip(),
                "stat": stat.stdout.strip(),
            }

    def recent_commits(self, limit: int = 10) -> list[dict[str, str]]:
        self._ensure_git()
        res = self._run_git(
            "log",
            f"-n{limit}",
            "--pretty=format:%h\t%ci\t%s",
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return []
        commits: list[dict[str, str]] = []
        for line in res.stdout.strip().splitlines():
            parts = line.split("\t", 2)
            if len(parts) == 3:
                commits.append({"hash": parts[0], "date": parts[1], "message": parts[2]})
        return commits

    def show_diff(self, commit: str = "HEAD") -> str:
        safe_commit = _validate_git_ref(commit)
        self._ensure_git()
        res = self._run_git("show", "--stat", "--patch", safe_commit, "--", check=False)
        return res.stdout if res.returncode == 0 else res.stderr

    def rollback_to(self, commit: str) -> dict[str, Any]:
        """Safely restore workspace tracked files to a prior snapshot (including removing newer files) as a new commit."""
        safe_commit = _validate_git_ref(commit)
        with self.file_lock("workspace"), self._git_lock():
            self._ensure_git()
            # Reset index & working tree to exact tree of safe_commit (deletes tracked files added later, preserves .state/)
            self._run_git("read-tree", "--reset", "-u", safe_commit)
            self._run_git("add", "-A")
            status = self._run_git("status", "--porcelain")
            if not status.stdout.strip():
                head = self._run_git("rev-parse", "--short", "HEAD", check=False)
                snap: dict[str, Any] = {
                    "committed": False,
                    "commit": head.stdout.strip(),
                    "stat": "no changes",
                }
            else:
                self._run_git("commit", "-m", f"revert: restore workspace state from {safe_commit}")
                head = self._run_git("rev-parse", "--short", "HEAD")
                stat = self._run_git("show", "--stat", "--oneline", "HEAD")
                snap = {
                    "committed": True,
                    "commit": head.stdout.strip(),
                    "stat": stat.stdout.strip(),
                }
            # Keep chat watermark in sync with restored chat_history.jsonl so future turns are never skipped
            chat_path = self.telemetry_dir / "chat_history.jsonl"
            restored_lines = (
                len([ln for ln in chat_path.read_text(encoding="utf-8").splitlines() if ln.strip()])
                if chat_path.is_file()
                else 0
            )
            wm_path = self.root / ".state" / "wake_chat_watermark.json"
            if wm_path.is_file():
                try:
                    cur_wm = int(json.loads(wm_path.read_text(encoding="utf-8")).get("lines_digested", 0) or 0)
                    if cur_wm > restored_lines:
                        self.advance_chat_watermark(restored_lines)
                except (OSError, json.JSONDecodeError, ValueError, TypeError):
                    pass
            return snap

    def classify_inbox(self) -> tuple[list[Path], list[Path]]:
        """Partition inbox/ into (realtime_paths, bootstrap_paths) with strict real-time priority.

        - Real-time items (not tagged `bootstrap`) always come first, ordered chronologically ascending.
        - Historical bootstrap items (tagged `bootstrap`) come second, ordered newest-day-first
          (and chronologically ascending within each day) so recent context is digested first.
        - Legacy rescue: if an in-progress pre-upgrade inbox has >20 untagged items spanning >48h,
          items within 24h of the newest timestamp are promoted to real-time and older items to bootstrap.
        """
        if not self.inbox_dir.exists():
            return [], []
        rt_entries: list[tuple[Path, str, int | None]] = []
        bs_entries: list[tuple[Path, str, int | None]] = []
        for p in self.inbox_dir.rglob("*"):
            if not p.is_file() or p.name.startswith("."):
                continue
            is_bs, ts_digits, epoch_sec = _inspect_inbox_file(p)
            if is_bs:
                bs_entries.append((p, ts_digits, epoch_sec))
            else:
                rt_entries.append((p, ts_digits, epoch_sec))

        if not bs_entries and len(rt_entries) > 20:
            valid_epochs = [e[2] for e in rt_entries if e[2] is not None]
            if valid_epochs and (max(valid_epochs) - min(valid_epochs)) > 48 * 3600:
                cutoff = max(valid_epochs) - 24 * 3600
                new_rt: list[tuple[Path, str, int | None]] = []
                for entry in rt_entries:
                    if entry[2] is None or entry[2] >= cutoff:
                        new_rt.append(entry)
                    else:
                        bs_entries.append(entry)
                rt_entries = new_rt

        rt_entries.sort(key=lambda e: (e[1] or e[0].name, e[0].name))

        def _bs_sort_key(e: tuple[Path, str, int | None]) -> tuple[int, str, str]:
            day_str = e[1][:8] if len(e[1]) >= 8 and e[1][:8].isdigit() else ""
            day_rank = -int(day_str) if day_str else 0
            return (day_rank, e[1] or e[0].name, e[0].name)

        bs_entries.sort(key=_bs_sort_key)
        return [e[0] for e in rt_entries], [e[0] for e in bs_entries]

    def list_inbox(self) -> list[Path]:
        rt, bs = self.classify_inbox()
        return rt + bs

    def inbox_queue_stats(self) -> dict[str, int]:
        rt, bs = self.classify_inbox()
        return {"total": len(rt) + len(bs), "realtime": len(rt), "bootstrap": len(bs)}

    def _digest_status_path(self) -> Path:
        return self.root / ".state" / "digest_status.json"

    def _wake_signal_path(self) -> Path:
        return self.root / ".state" / "wake_signal"

    def touch_wake_signal(self) -> str:
        """Signal a running background daemon to wake up promptly and inspect inbox/."""
        sig = utc_now_iso()
        atomic_write_text(self._wake_signal_path(), sig + "\n")
        return sig

    def read_wake_signal(self) -> str:
        p = self._wake_signal_path()
        if not p.is_file():
            return ""
        try:
            return p.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def get_digest_status(self) -> dict[str, Any]:
        """Return live digestion & bootstrap progress status (backed by real inbox counts)."""
        stats = self.inbox_queue_stats()
        p = self._digest_status_path()
        data: dict[str, Any] = {}
        if p.is_file():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (json.JSONDecodeError, OSError):
                data = {}
        bs = dict(data.get("bootstrap") or {})
        initial_total = int(bs.get("initial_total") or 0)
        if bs.get("active") and initial_total < stats["bootstrap"]:
            initial_total = stats["bootstrap"]
        bs_digested = max(0, initial_total - stats["bootstrap"]) if initial_total > 0 else 0
        bs["initial_total"] = initial_total
        bs["remaining"] = stats["bootstrap"]
        bs["digested"] = bs_digested
        data["bootstrap"] = bs
        data["realtime_remaining"] = stats["realtime"]
        data["bootstrap_remaining"] = stats["bootstrap"]
        data["total_remaining"] = stats["total"]
        data.setdefault("paused", False)
        data.setdefault("paused_code", "")
        data.setdefault("paused_reason", "")
        data.setdefault("paused_error", "")
        data.setdefault("paused_since", "")
        data.setdefault("pause_notified_key", "")
        return data

    def record_bootstrap_started(
        self,
        *,
        days: int,
        sources: list[str],
        queued_count: int = 0,
    ) -> dict[str, Any]:
        """Record that a historical bootstrap pull finished queuing files into inbox/ for background digestion."""
        now_iso = utc_now_iso()
        with self.file_lock("digest_status"):
            data = self.get_digest_status()
            stats = self.inbox_queue_stats()
            bs = dict(data.get("bootstrap") or {})
            was_active = bool(bs.get("active")) and int(bs.get("initial_total") or 0) > 0
            if was_active:
                merged_sources = list(bs.get("sources") or [])
                for s in sources:
                    if s and s not in merged_sources:
                        merged_sources.append(s)
                initial_total = max(int(bs.get("initial_total") or 0) + max(0, int(queued_count)), stats["bootstrap"])
                eff_days = max(int(bs.get("days") or 0), int(days))
            else:
                merged_sources = [s for s in sources if s]
                initial_total = max(stats["bootstrap"], max(0, int(queued_count))) if stats["bootstrap"] > 0 else 0
                eff_days = int(days)

            active = stats["bootstrap"] > 0
            bs.update(
                {
                    "active": active,
                    "days": eff_days,
                    "sources": merged_sources,
                    "pull_completed_at": now_iso,
                    "initial_total": initial_total,
                    "remaining": stats["bootstrap"],
                    "digested": max(0, initial_total - stats["bootstrap"]) if initial_total > 0 else 0,
                    "notified_done": not active,
                    "digest_completed_at": "" if active else now_iso,
                }
            )
            data["bootstrap"] = bs
            data["realtime_remaining"] = stats["realtime"]
            data["bootstrap_remaining"] = stats["bootstrap"]
            data["total_remaining"] = stats["total"]
            data["updated_at"] = now_iso
            atomic_write_text(self._digest_status_path(), json.dumps(data, ensure_ascii=False, indent=2))
            return data

    def sync_digest_progress(
        self,
        *,
        paused_reason: str = "",
        paused_code: str = "",
        error_detail: str = "",
    ) -> dict[str, Any]:
        """Refresh persisted digest_status.json after a wake batch (or pause error).

        Returns the updated dict with transient key `just_completed_bootstrap` (True once when
        an active bootstrap drains to 0 remaining items and has not yet been notified).
        """
        now_iso = utc_now_iso()
        with self.file_lock("digest_status"):
            data = self.get_digest_status()
            stats = self.inbox_queue_stats()
            bs = dict(data.get("bootstrap") or {})
            was_active = bool(bs.get("active"))
            initial_total = int(bs.get("initial_total") or 0)
            if was_active and stats["bootstrap"] > initial_total:
                initial_total = stats["bootstrap"]
            just_completed = False
            if stats["bootstrap"] == 0 and initial_total > 0:
                if was_active:
                    bs["active"] = False
                    bs["digest_completed_at"] = now_iso
                bs["remaining"] = 0
                bs["digested"] = initial_total
                if not bs.get("notified_done"):
                    just_completed = True
            else:
                bs["initial_total"] = initial_total
                bs["remaining"] = stats["bootstrap"]
                bs["digested"] = max(0, initial_total - stats["bootstrap"]) if initial_total > 0 else 0

            data["bootstrap"] = bs
            data["realtime_remaining"] = stats["realtime"]
            data["bootstrap_remaining"] = stats["bootstrap"]
            data["total_remaining"] = stats["total"]
            data["updated_at"] = now_iso

            if paused_reason:
                same_code = bool(data.get("paused")) and data.get("paused_code") == paused_code
                data["paused"] = True
                data["paused_code"] = paused_code or "wake_error"
                data["paused_reason"] = paused_reason
                data["paused_error"] = error_detail[:400]
                if not same_code or not data.get("paused_since"):
                    data["paused_since"] = now_iso
            else:
                data["paused"] = False
                data["paused_code"] = ""
                data["paused_reason"] = ""
                data["paused_error"] = ""
                data["paused_since"] = ""
                data["pause_notified_key"] = ""

            atomic_write_text(self._digest_status_path(), json.dumps(data, ensure_ascii=False, indent=2))
            result = dict(data)
            result["just_completed_bootstrap"] = just_completed
            return result

    def mark_bootstrap_notified(self) -> None:
        with self.file_lock("digest_status"):
            data = self.get_digest_status()
            bs = dict(data.get("bootstrap") or {})
            bs["notified_done"] = True
            data["bootstrap"] = bs
            atomic_write_text(self._digest_status_path(), json.dumps(data, ensure_ascii=False, indent=2))

    def mark_pause_alert_notified(self, alert_key: str) -> None:
        with self.file_lock("digest_status"):
            data = self.get_digest_status()
            data["pause_notified_key"] = alert_key
            atomic_write_text(self._digest_status_path(), json.dumps(data, ensure_ascii=False, indent=2))

    def archive_inbox_file(self, inbox_rel_path: str, *, month_bucket: str | None = None) -> str:
        """Move a digested inbox item into archive/YYYY-MM/ (or consume transient exploration samples whose full log is already in archive/)."""
        src = check_inbox_archive_allowed(self.root, inbox_rel_path)
        is_transient_sample = False
        try:
            raw_text = src.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
            if raw_text.startswith("---\n"):
                fm_end = raw_text.find("\n---\n", 4)
                if fm_end == -1 and raw_text.endswith("\n---"):
                    fm_end = len(raw_text) - 4
                if fm_end != -1:
                    meta: dict[str, str] = {}
                    for ln in raw_text[4:fm_end].splitlines():
                        if ":" in ln:
                            k, v = ln.split(":", 1)
                            meta[k.strip()] = v.strip()
                    tags_list = [t.strip() for t in meta.get("tags", "").split(",") if t.strip()]
                    is_transient_sample = (
                        "exploration_sample" in tags_list and meta.get("source", "").endswith("_sample")
                    )
        except OSError:
            is_transient_sample = False
        if is_transient_sample:
            # Full lossless original is already persisted in archive/YYYY-MM/; drop transient sample to avoid duplicate FTS hits.
            src.unlink(missing_ok=True)
            fp_match = re.search(r"-([0-9a-f]{12})\.md$", src.name)
            if fp_match:
                fp = fp_match.group(1)
                fp_path = self.root / ".state" / "fingerprints.json"
                if fp_path.is_file():
                    with self.file_lock("fingerprints"):
                        try:
                            idx = json.loads(fp_path.read_text(encoding="utf-8"))
                            if isinstance(idx, dict) and fp in idx:
                                idx.pop(fp, None)
                                atomic_write_text(fp_path, json.dumps(idx, ensure_ascii=False))
                        except (json.JSONDecodeError, OSError):
                            pass
            return "(consumed_exploration_sample: full log already in archive/)"

        bucket = month_bucket or _extract_month_bucket_from_file(src)
        dest_dir = self.archive_dir / bucket
        dest_dir.mkdir(parents=True, exist_ok=True)
        fp_match = re.search(r"-([0-9a-f]{12})\.md$", src.name)
        with self.file_lock("fingerprints"):
            dest = dest_dir / src.name
            if dest.exists():
                if fp_match:
                    prefix = src.name[: fp_match.start()]
                    fp_hex = fp_match.group(1)
                    dest = dest_dir / f"{prefix}-{uuid.uuid4().hex[:6]}-{fp_hex}.md"
                else:
                    dest = dest_dir / f"{src.stem}-{uuid.uuid4().hex[:6]}{src.suffix}"
            src.rename(dest)
            archived_rel = dest.relative_to(self.root).as_posix()
            # Keep O(1) fingerprint index in sync if initialized
            if fp_match:
                fp = fp_match.group(1)
                fp_path = self.root / ".state" / "fingerprints.json"
                if fp_path.is_file():
                    try:
                        idx = json.loads(fp_path.read_text(encoding="utf-8"))
                        if isinstance(idx, dict):
                            idx[fp] = archived_rel
                            atomic_write_text(fp_path, json.dumps(idx, ensure_ascii=False))
                    except (json.JSONDecodeError, OSError):
                        pass
        return archived_rel

    def create_outbox_item(
        self,
        *,
        kind: str,
        title: str,
        body: str,
        urgency: str = "normal",
        deliver_after: str = "",
        delivery_mode: str = "push",
        related_thread: str = "",
        missing_capability: str = "",
        draft_payload: dict[str, Any] | None = None,
        status: str = "pending",
        delivered_at: str = "",
    ) -> OutboxItem:
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        now_iso = utc_now_iso()
        mode = (delivery_mode or "push").strip().lower()
        if mode not in ("push", "on_next_chat"):
            mode = "push"
        eff_status = (status or "pending").strip().lower()
        if eff_status not in ("pending", "delivered", "resolved", "dismissed", "deferred"):
            eff_status = "pending"
        eff_delivered_at = delivered_at or (now_iso if eff_status == "delivered" else "")
        item_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        item = OutboxItem(
            id=item_id,
            kind=kind,
            title=title,
            body=body,
            urgency=urgency,
            deliver_after="" if mode == "on_next_chat" else deliver_after,
            delivery_mode=mode,
            related_thread=related_thread,
            missing_capability=missing_capability,
            draft_payload=draft_payload,
            status=eff_status,
            created_at=now_iso,
            delivered_at=eff_delivered_at,
        )
        path = self._outbox_item_path(item_id)
        with self.file_lock("outbox"):
            atomic_write_text(path, json.dumps(item.to_dict(), ensure_ascii=False, indent=2))
        return item

    def list_outbox(self, *, status: str | None = None) -> list[OutboxItem]:
        if not self.outbox_dir.exists():
            return []
        items: list[OutboxItem] = []
        for path in sorted(self.outbox_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                item = OutboxItem(**data)
                if not _SAFE_OUTBOX_ID_RE.fullmatch(str(item.id or "").strip()) or item.id != path.stem:
                    continue
                if status is None or item.status == status:
                    items.append(item)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError):
                continue
        return items

    def _outbox_item_path(self, item_id: str) -> Path:
        """Validate outbox item_id strictly inside outbox/ to block path traversal or sandbox escape."""
        clean_id = str(item_id or "").strip()
        if not _SAFE_OUTBOX_ID_RE.fullmatch(clean_id):
            raise PermissionDeniedError(f"Invalid outbox item_id: {item_id!r}")
        outbox_root = self.outbox_dir.resolve()
        candidate = (outbox_root / f"{clean_id}.json").resolve()
        if candidate.parent != outbox_root:
            raise PermissionDeniedError(f"Outbox item_id escapes outbox/: {item_id!r}")
        return candidate

    def get_outbox_item(self, item_id: str) -> OutboxItem:
        path = self._outbox_item_path(item_id)
        if not path.is_file():
            raise FileNotFoundError(f"Outbox item not found: {item_id}")
        item = OutboxItem(**json.loads(path.read_text(encoding="utf-8")))
        clean_id = str(item_id).strip()
        if item.id != clean_id:
            raise PermissionDeniedError(f"Outbox payload id mismatch: expected {clean_id!r}, got {item.id!r}")
        return item

    def save_outbox_item(self, item: OutboxItem) -> None:
        path = self._outbox_item_path(item.id)
        with self.file_lock("outbox"):
            atomic_write_text(path, json.dumps(item.to_dict(), ensure_ascii=False, indent=2))

    def update_pending_outbox_item(
        self,
        item_id: str,
        *,
        title: str = "",
        body: str = "",
        deliver_after: str | None = None,
        delivery_mode: str = "",
        urgency: str = "",
    ) -> OutboxItem:
        with self.file_lock("outbox"):
            item = self.get_outbox_item(item_id)
            if item.status != "pending":
                raise ValueError(f"Only pending outbox items can be updated (current status={item.status}).")
            if title:
                item.title = title
            if body:
                item.body = body
            if delivery_mode in ("push", "on_next_chat"):
                item.delivery_mode = delivery_mode
                if delivery_mode == "on_next_chat":
                    item.deliver_after = ""
            if deliver_after is not None and item.delivery_mode != "on_next_chat":
                item.deliver_after = deliver_after
            if urgency in ("low", "normal", "high"):
                item.urgency = urgency
            atomic_write_text(
                self._outbox_item_path(item.id),
                json.dumps(item.to_dict(), ensure_ascii=False, indent=2),
            )
            return item

    def cancel_pending_outbox_item(self, item_id: str, *, reason: str) -> OutboxItem:
        with self.file_lock("outbox"):
            item = self.get_outbox_item(item_id)
            if item.status != "pending":
                raise ValueError(f"Only pending outbox items can be cancelled (current status={item.status}).")
            item.status = "dismissed"
            item.feedback = {"action": "pa_cancelled", "note": reason, "recorded_at": utc_now_iso()}
            atomic_write_text(
                self._outbox_item_path(item.id),
                json.dumps(item.to_dict(), ensure_ascii=False, indent=2),
            )
            return item

    def record_implicit_outbox_reaction(
        self,
        item_id: str,
        *,
        action: str,
        note: str = "",
        deliver_after: str = "",
    ) -> OutboxItem:
        """Close an active/delivered outbox item from natural chat interaction and log feedback telemetry."""
        status_map = {
            "accept": "resolved",
            "done": "resolved",
            "reply": "resolved",
            "edit": "resolved",
            "dismiss": "dismissed",
            "ignore": "dismissed",
            "defer": "deferred",
        }
        if action not in status_map:
            raise ValueError(f"Unsupported reaction action: {action!r}")

        new_status = status_map[action]
        rescheduled_to = ""
        if action == "defer" and deliver_after.strip():
            raw_da = deliver_after.strip()
            try:
                target_dt = datetime.fromisoformat(raw_da)
                now_dt = datetime.now(timezone.utc).astimezone()
                if target_dt.tzinfo is None:
                    target_dt = target_dt.replace(tzinfo=now_dt.tzinfo)
                if target_dt > now_dt:
                    new_status = "pending"
                    rescheduled_to = raw_da
            except ValueError:
                pass

        with self.file_lock("outbox"):
            item = self.get_outbox_item(item_id)
            item.status = new_status
            if rescheduled_to:
                item.deliver_after = rescheduled_to
                # Rescheduling to a future wall-clock time promotes pocket items to timed push delivery
                item.delivery_mode = "push"
            item.feedback = {"action": action, "note": note, "recorded_at": utc_now_iso(), "implicit": True}
            atomic_write_text(
                self._outbox_item_path(item.id),
                json.dumps(item.to_dict(), ensure_ascii=False, indent=2),
            )
        self.append_telemetry(
            "feedback",
            {
                "outbox_id": item.id,
                "outbox_kind": item.kind,
                "title": item.title,
                "related_thread": item.related_thread,
                "action": action,
                "note": note,
                "implicit": True,
            },
        )
        return item

    def expire_unresponded_outbox(
        self,
        *,
        max_age_hours: int = 24,
        now: datetime | None = None,
    ) -> list[OutboxItem]:
        """Auto-close delivered outbox items ignored for >= max_age_hours and log silent `ignore` feedback (0 tokens)."""
        current = now or datetime.now(timezone.utc).astimezone()
        if current.tzinfo is None:
            current = current.replace(tzinfo=datetime.now(timezone.utc).astimezone().tzinfo)
        threshold_sec = max(1, int(max_age_hours)) * 3600
        now_iso = current.isoformat(timespec="seconds")
        note = (
            f"已推送超过 {max_age_hours} 小时未回应（静默忽略；可能优先级低或当时忙碌未看，"
            "单次保留不确定性，若同类提醒反复未理请收紧推送）"
        )

        expired: list[OutboxItem] = []
        with self.file_lock("outbox"):
            for item in self.list_outbox(status="delivered"):
                ts_raw = (item.delivered_at or item.created_at or "").strip()
                if not ts_raw:
                    continue
                try:
                    dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=current.tzinfo)
                except ValueError:
                    continue
                if (current - dt).total_seconds() < threshold_sec:
                    continue

                item.status = "dismissed"
                item.feedback = {
                    "action": "ignore",
                    "note": note,
                    "recorded_at": now_iso,
                    "implicit": True,
                    "auto_expired": True,
                }
                atomic_write_text(
                    self._outbox_item_path(item.id),
                    json.dumps(item.to_dict(), ensure_ascii=False, indent=2),
                )
                expired.append(item)

        for item in expired:
            self.append_telemetry(
                "feedback",
                {
                    "outbox_id": item.id,
                    "outbox_kind": item.kind,
                    "title": item.title,
                    "related_thread": item.related_thread,
                    "action": "ignore",
                    "note": note,
                    "implicit": True,
                    "auto_expired": True,
                },
            )
        return expired

    def expire_stale_pocket_outbox(
        self,
        *,
        max_age_hours: int = 72,
        now: datetime | None = None,
    ) -> list[OutboxItem]:
        """Auto-close stale unmentioned `on_next_chat` items after max_age_hours (no false `ignore` penalty)."""
        current = now or datetime.now(timezone.utc).astimezone()
        if current.tzinfo is None:
            current = current.replace(tzinfo=datetime.now(timezone.utc).astimezone().tzinfo)
        threshold_sec = max(1, int(max_age_hours)) * 3600
        now_iso = current.isoformat(timespec="seconds")

        expired: list[OutboxItem] = []
        with self.file_lock("outbox"):
            for item in self.list_outbox(status="pending"):
                if item.delivery_mode != "on_next_chat":
                    continue
                ts_raw = (item.created_at or "").strip()
                if not ts_raw:
                    continue
                try:
                    dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=current.tzinfo)
                except ValueError:
                    continue
                if (current - dt).total_seconds() < threshold_sec:
                    continue

                item.status = "dismissed"
                item.feedback = {
                    "action": "dismiss",
                    "note": f"兜里备料超过 {max_age_hours} 小时未提及，自动清理",
                    "recorded_at": now_iso,
                    "implicit": True,
                    "auto_expired": True,
                }
                atomic_write_text(
                    self._outbox_item_path(item.id),
                    json.dumps(item.to_dict(), ensure_ascii=False, indent=2),
                )
                expired.append(item)
        return expired

    def list_recent_outputs(self, *, limit: int = 8) -> list[str]:
        """Return newest workspace-relative file paths under outputs/ (excluding .gitkeep)."""
        if not self.outputs_dir.is_dir():
            return []
        candidates: list[tuple[float, str]] = []
        for path in self.outputs_dir.rglob("*"):
            if not path.is_file() or path.name == ".gitkeep" or path.name.startswith("."):
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = 0.0
            candidates.append((mtime, path.relative_to(self.root).as_posix()))
        candidates.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
        return [rel for _, rel in candidates[: max(1, int(limit))]]

    def summarize_outcomes(self, *, recent_limit: int = 10) -> dict[str, Any]:
        """Aggregate immutable outcome records from telemetry/outcomes.jsonl."""
        path = self.telemetry_dir / "outcomes.jsonl"
        counts = {"hit": 0, "partial": 0, "miss": 0, "missed_alert": 0}
        by_kind = {"prediction_check": 0, "missed_alert": 0, "voice_check": 0}
        records: list[dict[str, Any]] = []
        if path.is_file():
            for ln in path.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                try:
                    obj = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                records.append(obj)
                verdict = str(obj.get("verdict") or "").strip().lower()
                if verdict in counts:
                    counts[verdict] += 1
                kind = str(obj.get("kind") or "").strip().lower()
                if kind in by_kind:
                    by_kind[kind] += 1
        return {
            "total": len(records),
            **counts,
            "by_kind": by_kind,
            "recent": records[-max(1, int(recent_limit)) :],
        }

    def read_undigested_chat_history(self, *, limit: int = 40) -> tuple[list[dict[str, Any]], int]:
        """Return oldest undigested chat_history turns (up to limit) and the next watermark line count."""
        path = self.telemetry_dir / "chat_history.jsonl"
        if not path.is_file():
            return [], 0
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        total = len(lines)
        wm_path = self.root / ".state" / "wake_chat_watermark.json"
        last_seen = 0
        if wm_path.is_file():
            try:
                wm_data = json.loads(wm_path.read_text(encoding="utf-8"))
                if isinstance(wm_data, dict):
                    last_seen = max(0, int(wm_data.get("lines_digested", 0) or 0))
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                last_seen = 0
        if last_seen > total:
            # File was truncated/rolled back; reset watermark to 0 so new turns are never permanently dropped
            last_seen = 0
        if last_seen >= total:
            return [], total
        eff_limit = max(1, int(limit))
        slice_lines = lines[last_seen : last_seen + eff_limit]
        next_watermark = last_seen + len(slice_lines)
        turns: list[dict[str, Any]] = []
        for ln in slice_lines:
            try:
                turns.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        return turns, next_watermark

    def advance_chat_watermark(self, total_lines: int) -> None:
        wm_path = self.root / ".state" / "wake_chat_watermark.json"
        with self.file_lock("telemetry"):
            atomic_write_text(
                wm_path,
                json.dumps({"lines_digested": total_lines, "updated_at": utc_now_iso()}, ensure_ascii=False, indent=2),
            )

    def due_outbox_items(self, now: datetime | None = None) -> list[OutboxItem]:
        """Return pending push outbox items whose deliver_after time has arrived (excludes on_next_chat items)."""
        current = now or datetime.now(timezone.utc).astimezone()
        if current.tzinfo is None:
            current = current.replace(tzinfo=datetime.now(timezone.utc).astimezone().tzinfo)
        due: list[OutboxItem] = []
        for item in self.list_outbox(status="pending"):
            if item.delivery_mode == "on_next_chat":
                continue
            deliver_after = (item.deliver_after or "").strip()
            if not deliver_after:
                due.append(item)
                continue
            try:
                target_dt = datetime.fromisoformat(deliver_after.replace("Z", "+00:00"))
                if target_dt.tzinfo is None:
                    target_dt = target_dt.replace(tzinfo=current.tzinfo)
                if target_dt <= current:
                    due.append(item)
            except ValueError:
                due.append(item)
        return due

    def append_telemetry(self, stream: str, record: dict[str, Any]) -> None:
        self.telemetry_dir.mkdir(parents=True, exist_ok=True)
        path = self.telemetry_dir / f"{stream}.jsonl"
        payload = {"timestamp": utc_now_iso(), **record}
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self.file_lock("telemetry"):
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)

    def read_telemetry(self, stream: str, limit: int = 20) -> list[dict[str, Any]]:
        path = self.telemetry_dir / f"{stream}.jsonl"
        if not path.is_file():
            return []
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        out: list[dict[str, Any]] = []
        for ln in lines[-limit:]:
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        return out

    def summarize_token_usage(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Aggregate exact LLM token usage across runs.jsonl and chat_history.jsonl (today / last_7d / total)."""
        current = now or datetime.now(timezone.utc).astimezone()
        if current.tzinfo is None:
            current = current.replace(tzinfo=datetime.now(timezone.utc).astimezone().tzinfo)
        today_date = current.date()
        seven_day_start = today_date - timedelta(days=6)

        def _empty_bucket() -> dict[str, int]:
            return {
                "calls": 0,
                "cached_input_tokens": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "total_tokens": 0,
            }

        def _add(bucket: dict[str, int], cached: int, inp: int, out: int, reason: int, tot: int) -> None:
            bucket["calls"] += 1
            bucket["cached_input_tokens"] += cached
            bucket["input_tokens"] += inp
            bucket["output_tokens"] += out
            bucket["reasoning_tokens"] += reason
            bucket["total_tokens"] += tot

        today = _empty_bucket()
        last_7d = _empty_bucket()
        total = _empty_bucket()
        by_source: dict[str, dict[str, int]] = {"wake": _empty_bucket(), "chat": _empty_bucket()}
        by_model: dict[str, dict[str, int]] = {}

        for stream, src_key in (("runs", "wake"), ("chat_history", "chat")):
            path = self.telemetry_dir / f"{stream}.jsonl"
            if not path.is_file():
                continue
            try:
                raw_lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for ln in raw_lines:
                if not ln.strip():
                    continue
                try:
                    obj = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if stream == "chat_history" and obj.get("role") != "assistant":
                    continue
                usage = obj.get("usage")
                if not isinstance(usage, dict) or not usage:
                    continue
                cached = int(usage.get("cached_input_tokens") or 0)
                inp = int(usage.get("input_tokens") or 0)
                out = int(usage.get("output_tokens") or 0)
                reason = int(usage.get("reasoning_tokens") or 0)
                tot = int(usage.get("total_tokens") or 0) or (cached + inp + out)
                if tot <= 0 and (cached + inp + out) <= 0:
                    continue

                _add(total, cached, inp, out, reason, tot)
                _add(by_source[src_key], cached, inp, out, reason, tot)

                model_name = str(obj.get("model") or "").strip()
                if model_name:
                    if model_name not in by_model:
                        by_model[model_name] = _empty_bucket()
                    _add(by_model[model_name], cached, inp, out, reason, tot)

                ts_raw = str(obj.get("timestamp") or "").strip()
                if ts_raw:
                    try:
                        dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=current.tzinfo)
                        local_d = dt.astimezone(current.tzinfo).date()
                        if local_d == today_date:
                            _add(today, cached, inp, out, reason, tot)
                        if seven_day_start <= local_d <= today_date:
                            _add(last_7d, cached, inp, out, reason, tot)
                    except ValueError:
                        pass

        return {
            "today": today,
            "last_7d": last_7d,
            "total": total,
            "by_source": by_source,
            "by_model": by_model,
        }

    def read_text(self, rel_path: str) -> str:
        path = safe_resolve(self.root, rel_path)
        return path.read_text(encoding="utf-8")

    def list_files(self, rel_dir: str = ".") -> list[str]:
        base = self.root if rel_dir in ("", ".") else safe_resolve(self.root, rel_dir)
        if not base.exists():
            return []
        files: list[str] = []
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(self.root)
            if any(part.startswith(".") for part in rel.parts):
                continue
            files.append(rel.as_posix())
        return files

    def search_text(self, query: str, *, scope: str = ".", max_hits: int = 30) -> list[dict[str, Any]]:
        """Simple, deterministic case-insensitive substring search across workspace files."""
        q = query.strip().lower()
        if not q:
            return []
        hits: list[dict[str, Any]] = []
        for rel in self.list_files(scope):
            path = self.root / rel
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except UnicodeDecodeError:
                continue
            for lineno, line in enumerate(lines, start=1):
                if q in line.lower():
                    hits.append({"path": rel, "line": lineno, "text": line[:300]})
                    if len(hits) >= max_hits:
                        return hits
        return hits
