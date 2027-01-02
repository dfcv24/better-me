"""Configuration & per-project privacy policy management for Better Me Edge."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import platform
import socket
from typing import Any
import uuid


VALID_PROJECT_POLICIES = ("normal", "local_only", "ignore")


def default_edge_home() -> Path:
    env_home = os.environ.get("BETTER_ME_EDGE_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".better-me-edge").resolve()


def _detect_platform() -> str:
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        return "macos"
    if sys_name == "windows":
        return "windows"
    if sys_name == "linux":
        return "linux"
    return "other"


@dataclass
class ProjectRule:
    path: str
    policy: str = "normal"  # normal | local_only | ignore
    git_watch: bool = False
    doc_globs: list[str] = field(default_factory=lambda: ["docs/**/*.md", "README.md"])

    def normalized_path(self) -> Path:
        return Path(self.path).expanduser().resolve()

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.normalized_path()),
            "policy": self.policy if self.policy in VALID_PROJECT_POLICIES else "normal",
            "git_watch": bool(self.git_watch),
            "doc_globs": list(self.doc_globs or ["docs/**/*.md", "README.md"]),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ProjectRule":
        pol = str(raw.get("policy") or "normal").strip().lower()
        if pol not in VALID_PROJECT_POLICIES:
            pol = "normal"
        globs = raw.get("doc_globs")
        if not isinstance(globs, list) or not globs:
            globs = ["docs/**/*.md", "README.md"]
        return cls(
            path=str(raw.get("path") or "").strip(),
            policy=pol,
            git_watch=bool(raw.get("git_watch", False)),
            doc_globs=[str(g).strip() for g in globs if str(g).strip()],
        )


@dataclass
class EdgeConfig:
    edge_home: Path = field(default_factory=default_edge_home)
    client_fingerprint: str = ""
    device_name: str = ""
    platform_name: str = field(default_factory=_detect_platform)
    brain_url: str = ""
    device_id: str = ""
    device_token: str = ""
    brain_id: str = ""
    allow_insecure_public_http: bool = False
    enable_agent_logs: bool = True
    enable_git_docs: bool = True
    enable_wechat: bool = False
    enable_notifications: bool = True
    wechat_chatvault_bin: str = ""
    wechat_chatvault_config: str = ""
    wechat_sensitivity: str = "normal"
    agent_idle_flush_seconds: int = 480  # 8 minutes
    sync_interval_seconds: int = 600  # 10 minutes
    project_rules: list[ProjectRule] = field(default_factory=list)

    @property
    def config_path(self) -> Path:
        return self.edge_home / "config.json"

    @property
    def db_path(self) -> Path:
        return self.edge_home / "edge.db"

    @property
    def is_paired(self) -> bool:
        return bool(self.brain_url.strip() and self.device_token.strip())

    def enabled_capabilities(self) -> list[str]:
        caps: list[str] = []
        if self.enable_agent_logs:
            caps.extend(["agent:antigravity", "agent:codex", "agent:claude_code"])
        if self.enable_git_docs:
            caps.append("git")
        if self.enable_wechat and self.platform_name in ("macos", "windows", "linux"):
            caps.append("wechat")
        if self.enable_notifications:
            caps.append("notify:desktop")
        return caps

    def resolve_project_policy(self, target_path: str | Path | None) -> str:
        """Longest-prefix match against configured project_rules; defaults to 'normal'."""
        if not target_path or not self.project_rules:
            return "normal"
        try:
            resolved = Path(target_path).expanduser().resolve()
        except OSError:
            return "normal"

        best_len = -1
        best_policy = "normal"
        for rule in self.project_rules:
            if not rule.path:
                continue
            try:
                rule_root = rule.normalized_path()
                resolved.relative_to(rule_root)
            except (ValueError, OSError):
                continue
            root_len = len(str(rule_root))
            if root_len > best_len:
                best_len = root_len
                best_policy = rule.policy if rule.policy in VALID_PROJECT_POLICIES else "normal"
        return best_policy

    def upsert_project_rule(
        self,
        path: str | Path,
        *,
        policy: str = "normal",
        git_watch: bool | None = None,
        doc_globs: list[str] | None = None,
    ) -> ProjectRule:
        pol = policy.strip().lower()
        if pol not in VALID_PROJECT_POLICIES:
            raise ValueError(f"Invalid policy {policy!r}; expected one of {VALID_PROJECT_POLICIES}")
        norm_p = str(Path(path).expanduser().resolve())
        updated: list[ProjectRule] = []
        replaced_rule: ProjectRule | None = None
        for existing in self.project_rules:
            if str(existing.normalized_path()) == norm_p:
                replaced_rule = ProjectRule(
                    path=norm_p,
                    policy=pol,
                    git_watch=existing.git_watch if git_watch is None else bool(git_watch),
                    doc_globs=list(doc_globs) if doc_globs is not None else list(existing.doc_globs),
                )
                updated.append(replaced_rule)
            else:
                updated.append(existing)
        if replaced_rule is None:
            replaced_rule = ProjectRule(
                path=norm_p,
                policy=pol,
                git_watch=bool(git_watch) if git_watch is not None else False,
                doc_globs=list(doc_globs) if doc_globs else ["docs/**/*.md", "README.md"],
            )
            updated.append(replaced_rule)
        self.project_rules = updated
        return replaced_rule

    def remove_project_rule(self, path: str | Path) -> bool:
        norm_p = str(Path(path).expanduser().resolve())
        before = len(self.project_rules)
        self.project_rules = [
            existing for existing in self.project_rules if str(existing.normalized_path()) != norm_p
        ]
        return len(self.project_rules) < before

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("edge_home", None)
        d["project_rules"] = [r.to_dict() for r in self.project_rules]
        return d

    def save(self) -> Path:
        self.edge_home.mkdir(parents=True, exist_ok=True)
        if not self.client_fingerprint:
            self.client_fingerprint = str(uuid.uuid4())
        if not self.device_name:
            self.device_name = socket.gethostname() or f"better-me-edge-{self.platform_name}"
        tmp = self.edge_home / f".{self.config_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        payload = json.dumps(self.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
        try:
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
            os.replace(tmp, self.config_path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return self.config_path

    @classmethod
    def load(cls, edge_home: str | Path | None = None) -> "EdgeConfig":
        home = Path(edge_home).expanduser().resolve() if edge_home else default_edge_home()
        cfg_file = home / "config.json"
        if not cfg_file.is_file():
            cfg = cls(
                edge_home=home,
                client_fingerprint=str(uuid.uuid4()),
                device_name=socket.gethostname() or f"better-me-edge-{_detect_platform()}",
                enable_wechat=(_detect_platform() in ("macos", "windows")),
            )
            return cfg
        try:
            raw = json.loads(cfg_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}

        rules = [
            ProjectRule.from_dict(r)
            for r in (raw.get("project_rules") or [])
            if isinstance(r, dict) and r.get("path")
        ]
        wx_sens = str(raw.get("wechat_sensitivity") or "normal").strip().lower()
        if wx_sens not in ("normal", "private", "local_only"):
            wx_sens = "normal"

        return cls(
            edge_home=home,
            client_fingerprint=str(raw.get("client_fingerprint") or str(uuid.uuid4())),
            device_name=str(raw.get("device_name") or socket.gethostname() or "better-me-edge"),
            platform_name=str(raw.get("platform_name") or _detect_platform()),
            brain_url=str(raw.get("brain_url") or "").strip().rstrip("/"),
            device_id=str(raw.get("device_id") or "").strip(),
            device_token=str(raw.get("device_token") or "").strip(),
            brain_id=str(raw.get("brain_id") or "").strip(),
            allow_insecure_public_http=bool(raw.get("allow_insecure_public_http", False)),
            enable_agent_logs=bool(raw.get("enable_agent_logs", True)),
            enable_git_docs=bool(raw.get("enable_git_docs", True)),
            enable_wechat=bool(raw.get("enable_wechat", _detect_platform() in ("macos", "windows"))),
            enable_notifications=bool(raw.get("enable_notifications", True)),
            wechat_chatvault_bin=str(raw.get("wechat_chatvault_bin") or "").strip(),
            wechat_chatvault_config=str(raw.get("wechat_chatvault_config") or "").strip(),
            wechat_sensitivity=wx_sens,
            agent_idle_flush_seconds=max(5, int(raw.get("agent_idle_flush_seconds") or 480)),
            sync_interval_seconds=max(5, int(raw.get("sync_interval_seconds") or 600)),
            project_rules=rules,
        )
