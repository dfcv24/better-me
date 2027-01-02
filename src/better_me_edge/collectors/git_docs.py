"""Whitelist-only Git commit & key documentation change collector (Mac & Windows cross-platform).

Never uploads full source code: only collects commit metadata, `--stat` touched file lists,
and bounded excerpts for changed documentation files matching configured `doc_globs`.
"""

from __future__ import annotations

from fnmatch import fnmatch
import hashlib
from pathlib import Path
import subprocess
from typing import Any

from better_me_edge.config import EdgeConfig, ProjectRule
from better_me_edge.queue import EdgeStore
from better_me_protocol.redact import redact_secrets


_MAX_DOC_DIFF_CHARS = 3000
_MAX_COMMITS_PER_TICK = 30


def _run_git(repo: Path, args: list[str], *, timeout: int = 15) -> tuple[int, str]:
    try:
        res = subprocess.run(
            ["git", "-c", "core.quotepath=false", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
        return res.returncode, (res.stdout or "").strip()
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def _matches_any_glob(rel_posix: str, globs: list[str]) -> bool:
    for pattern in globs:
        pat = pattern.strip()
        if not pat:
            continue
        if fnmatch(rel_posix, pat):
            return True
        if pat.startswith("docs/**/") and rel_posix.startswith("docs/") and fnmatch(Path(rel_posix).name, pat.split("/")[-1]):
            return True
    return False


class GitDocsCollector:
    """Collects incremental commit summaries & key doc diffs from explicitly whitelisted repositories."""

    def __init__(self, config: EdgeConfig, store: EdgeStore) -> None:
        self.config = config
        self.store = store

    def _watched_rules(self) -> list[ProjectRule]:
        return [
            r
            for r in self.config.project_rules
            if r.git_watch and r.policy != "ignore" and r.path
        ]

    def status(self) -> dict[str, Any]:
        rules = self._watched_rules()
        valid = [str(r.normalized_path()) for r in rules if (r.normalized_path() / ".git").exists()]
        return {
            "enabled": self.config.enable_git_docs,
            "watched_repos": len(rules),
            "valid_git_repos": len(valid),
        }

    def collect(self, *, backfill_commits: int = 0) -> dict[str, int]:
        if not self.config.enable_git_docs:
            return {"repos_checked": 0, "events_enqueued": 0}

        repos_checked = 0
        enqueued = 0

        for rule in self._watched_rules():
            repo = rule.normalized_path()
            if not (repo / ".git").exists():
                continue
            repos_checked += 1

            rc, head = _run_git(repo, ["rev-parse", "HEAD"])
            if rc != 0 or not head:
                continue

            kv_key = f"git_head:{repo}"
            last_head = self.store.get_kv(kv_key, "")
            if last_head == head:
                continue

            if not last_head:
                if backfill_commits == 0:
                    # Establish clean baseline on first scan so historical repos don't flood Brain
                    self.store.set_kv(kv_key, head)
                    continue
                if backfill_commits < 0:
                    # Unlimited historical backfill requested by user
                    log_args = ["log", "--pretty=format:%H%x1f%h%x1f%an%x1f%aI%x1f%s"]
                else:
                    log_args = [
                        "log",
                        "-n",
                        str(int(backfill_commits)),
                        "--pretty=format:%H%x1f%h%x1f%an%x1f%aI%x1f%s",
                    ]
                diff_base = ""
            else:
                # Verify last_head is still reachable; fallback to last 5 commits if rebased/force-pushed
                chk_rc, _ = _run_git(repo, ["cat-file", "-e", f"{last_head}^{{commit}}"])
                if chk_rc == 0:
                    log_args = [
                        "log",
                        f"{last_head}..{head}",
                        f"--max-count={_MAX_COMMITS_PER_TICK}",
                        "--pretty=format:%H%x1f%h%x1f%an%x1f%aI%x1f%s",
                    ]
                    diff_base = last_head
                else:
                    log_args = ["log", "-n", "5", "--pretty=format:%H%x1f%h%x1f%an%x1f%aI%x1f%s"]
                    diff_base = ""

            rc_log, log_out = _run_git(repo, log_args)
            if rc_log != 0:
                # Transient git failure/lock — do NOT advance git_head so commits are not permanently skipped
                continue
            if not log_out:
                self.store.set_kv(kv_key, head)
                continue

            commits: list[dict[str, str]] = []
            for ln in log_out.splitlines():
                parts = ln.split("\x1f")
                if len(parts) < 5:
                    continue
                commits.append(
                    {
                        "hash": parts[0],
                        "short": parts[1],
                        "author": parts[2],
                        "date": parts[3],
                        "subject": parts[4],
                    }
                )
            if not commits:
                self.store.set_kv(kv_key, head)
                continue

            # Resolve diff base for multi-commit backfill / post-rebase windows so commits 2..N are not dropped
            if not diff_base and len(commits) > 1:
                oldest_hash = commits[-1]["hash"]
                rc_parent, parent_hash = _run_git(repo, ["rev-parse", "--verify", f"{oldest_hash}~1"])
                if rc_parent == 0 and parent_hash:
                    diff_base = parent_hash.strip()
                else:
                    diff_base = oldest_hash

            # Collect touched file stats (zero source code bodies)
            if diff_base:
                _, stat_out = _run_git(repo, ["diff", "--stat", f"{diff_base}..{head}"])
                _, names_out = _run_git(repo, ["diff", "--name-only", f"{diff_base}..{head}"])
            else:
                _, stat_out = _run_git(repo, ["show", "--stat", "--format=", head])
                _, names_out = _run_git(repo, ["show", "--name-only", "--format=", head])

            changed_files = [f.strip() for f in names_out.splitlines() if f.strip()]
            doc_files = [f for f in changed_files if _matches_any_glob(f, rule.doc_globs)]

            doc_excerpts: list[str] = []
            budget = _MAX_DOC_DIFF_CHARS
            for df in doc_files[:5]:
                if budget <= 120:
                    break
                if diff_base:
                    rc_d, d_txt = _run_git(repo, ["diff", "--unified=1", f"{diff_base}..{head}", "--", df])
                else:
                    rc_d, d_txt = _run_git(repo, ["show", "--unified=1", "--format=", head, "--", df])
                if rc_d == 0 and d_txt:
                    # Redact secrets BEFORE clipping so partial PEM keys / tokens never leak
                    safe_diff, _ = redact_secrets(d_txt)
                    clipped = safe_diff[:budget]
                    doc_excerpts.append(f"### 文档变更：{df}\n```diff\n{clipped}\n```")
                    budget -= len(clipped)

            repo_name = repo.name
            _, branch = _run_git(repo, ["rev-parse", "--abbrev-ref", "HEAD"])
            lines = [
                f"# Git 项目推进摘要：{repo_name}" + (f"（{branch}）" if branch else ""),
                "",
                f"- 仓库：`{repo_name}` (`{repo}`)",
                f"- 新增提交：{len(commits)} 条（最新 `{commits[0]['short']}`）",
                "",
                "## 提交记录",
            ]
            for c in commits:
                lines.append(f"- `{c['short']}` [{c['date'][:16]}] {c['author']}: {c['subject']}")
            if stat_out:
                safe_stat, _ = redact_secrets(stat_out)
                lines.extend(["", "## 变更文件统计", "```text", safe_stat[:2000], "```"])
            if doc_excerpts:
                lines.extend(["", "## 关键文档变更摘要", *doc_excerpts])

            raw_md = "\n".join(lines).strip()
            clean_md, _ = redact_secrets(raw_md)
            sensitivity = "local_only" if rule.policy == "local_only" else "normal"
            range_sig = hashlib.sha256(f"{repo}|{last_head}|{head}".encode("utf-8")).hexdigest()[:12]
            event_id = f"evt_git_{repo_name[:16]}_{range_sig}"
            clean_title, _ = redact_secrets(f"{repo_name}: {commits[0]['subject']}")
            clean_title = clean_title[:120]

            payload = {
                "events": [
                    {
                        "event_id": event_id,
                        "kind": "git_activity",
                        "source": f"git:{repo_name}",
                        "actor": "user",
                        "timestamp": commits[0]["date"],
                        "title": clean_title,
                        "sensitivity": sensitivity,
                        "tags": [f"project:{repo_name}", "git"],
                        "metadata": {
                            "repo": repo_name,
                            "branch": branch,
                            "head": head[:12],
                            "commit_count": len(commits),
                            "files_changed": changed_files[:30],
                        },
                        "content": clean_md,
                    }
                ]
            }
            if self.store.enqueue("/v1/ingest/events", payload, event_key=event_id):
                enqueued += 1
            self.store.set_kv(kv_key, head)

        return {"repos_checked": repos_checked, "events_enqueued": enqueued}
