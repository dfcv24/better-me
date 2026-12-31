"""macOS launchd LaunchAgent manager so Better Me runs as a single OS-level background service across all conversations."""

from __future__ import annotations

import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import time
from typing import Any, Callable
from urllib.parse import urlparse

from better_me.config import Config
from better_me.workspace import Workspace


SERVICE_ORDER = ("relay", "daemon")
APP_SERVICE_NAME = "app"
ALL_SERVICE_NAMES = ("app", "relay", "daemon")
_LEGACY_SERVICE_NAMES = ("relay", "serve", "daemon")
LABEL_PREFIX = "com.better-me."
DEFAULT_APP_BUNDLE = Path("/Applications/Better Me.app")


def service_label(name: str) -> str:
    return f"{LABEL_PREFIX}{name}"


def default_agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def plist_path_for(name: str, agents_dir: Path | None = None) -> Path:
    base = agents_dir or default_agents_dir()
    return base / f"{service_label(name)}.plist"


def logs_dir_for(workspace: Workspace) -> Path:
    return workspace.root / ".state" / "logs"


def _local_host_ips() -> set[str]:
    ips = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ips.add(str(s.getsockname()[0]))
    except OSError:
        pass
    return ips


def should_include_relay(config: Config) -> bool:
    """Auto-enable local relay service when this machine hosts the Feishu App Secret + local/LAN relay URL."""
    has_creds = bool(config.feishu_app_id and config.feishu_app_secret)
    relay_url = config.feishu_relay_url.strip()
    if not (has_creds and relay_url):
        return False
    host = (urlparse(relay_url).hostname or "").strip().lower()
    return host in _local_host_ips()


def _build_env(project_root: Path, python_exe: str, uv_path: str | None) -> dict[str, str]:
    path_entries = [
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
    for exe in (python_exe, uv_path or ""):
        if exe:
            parent = str(Path(exe).expanduser().resolve().parent)
            if parent not in path_entries:
                path_entries.insert(0, parent)
    src_dir = (project_root / "src").resolve()
    return {
        "PATH": ":".join(path_entries),
        "PYTHONPATH": str(src_dir),
        "PYTHONUNBUFFERED": "1",
    }


def _program_arguments(
    name: str,
    *,
    python_exe: str,
    uv_path: str | None,
    relay_host: str = "0.0.0.0",
    relay_port: int = 8780,
    wake_every_min: int = 60,
    poll_sec: int = 3,
    macos_notify: bool = True,
    use_lark_oapi: bool = False,
) -> list[str]:
    if name == "daemon":
        if use_lark_oapi and uv_path:
            args = [
                uv_path,
                "run",
                "--with",
                "lark-oapi",
                "--python",
                "3.12",
                "better-me",
                "daemon",
                "--wake-every-min",
                str(wake_every_min),
                "--poll-sec",
                str(poll_sec),
            ]
        else:
            args = [
                python_exe,
                "-m",
                "better_me.cli",
                "daemon",
                "--wake-every-min",
                str(wake_every_min),
                "--poll-sec",
                str(poll_sec),
            ]
        if macos_notify:
            args.append("--macos-notify")
        return args
    if name == "relay":
        # Prefer `uv run --with lark-oapi` so relay has Feishu WebSocket SDK without polluting base venv
        if uv_path:
            return [
                uv_path,
                "run",
                "--with",
                "lark-oapi",
                "--python",
                "3.12",
                "better-me",
                "relay",
                "--host",
                relay_host,
                "--port",
                str(relay_port),
            ]
        return [
            python_exe,
            "-m",
            "better_me.cli",
            "relay",
            "--host",
            relay_host,
            "--port",
            str(relay_port),
        ]
    raise ValueError(f"Unknown service name: {name!r}")


def build_service_plist(
    name: str,
    *,
    project_root: Path,
    workspace: Workspace,
    python_exe: str | None = None,
    uv_path: str | None = None,
    relay_host: str = "0.0.0.0",
    relay_port: int = 8780,
    wake_every_min: int = 60,
    poll_sec: int = 3,
    macos_notify: bool = True,
    use_lark_oapi: bool = False,
) -> dict[str, Any]:
    """Build a macOS launchd plist dictionary for one Better Me background service."""
    py = python_exe or sys.executable
    uv = uv_path if uv_path is not None else shutil.which("uv")
    log_file = logs_dir_for(workspace) / f"{name}.log"
    return {
        "Label": service_label(name),
        "ProgramArguments": _program_arguments(
            name,
            python_exe=py,
            uv_path=uv,
            relay_host=relay_host,
            relay_port=relay_port,
            wake_every_min=wake_every_min,
            poll_sec=poll_sec,
            macos_notify=macos_notify,
            use_lark_oapi=use_lark_oapi,
        ),
        "WorkingDirectory": str(project_root.resolve()),
        "EnvironmentVariables": _build_env(project_root, py, uv),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 5,
        "StandardOutPath": str(log_file),
        "StandardErrorPath": str(log_file),
    }


def build_app_plist(
    *,
    project_root: Path,
    workspace: Workspace,
    app_bundle: Path = DEFAULT_APP_BUNDLE,
) -> dict[str, Any]:
    """Build a macOS LaunchAgent plist launching the native `Better Me.app` menu bar host."""
    app_exec = app_bundle.expanduser().resolve() / "Contents" / "MacOS" / "BetterMe"
    log_file = logs_dir_for(workspace) / "app.log"
    return {
        "Label": service_label(APP_SERVICE_NAME),
        "ProgramArguments": [str(app_exec)],
        "WorkingDirectory": str(project_root.resolve()),
        "EnvironmentVariables": {
            "BETTER_ME_PROJECT_ROOT": str(project_root.resolve()),
        },
        "ProcessType": "Interactive",
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 5,
        "StandardOutPath": str(log_file),
        "StandardErrorPath": str(log_file),
    }


def _gui_domain() -> str:
    return f"gui/{os.getuid()}"


def _run_launchctl(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=False)


def _write_plist(plist_file: Path, plist_data: dict[str, Any]) -> None:
    """Write a LaunchAgent plist with strict 0644 permissions (launchd rejects group/world-writable plists)."""
    with plist_file.open("wb") as fh:
        plistlib.dump(plist_data, fh)
    try:
        plist_file.chmod(0o644)
    except OSError:
        pass


def _diagnose_bootstrap_failure(
    domain: str,
    label: str,
    plist_file: Path,
    *,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> str:
    """Return an actionable hint explaining why `launchctl bootstrap` failed (especially generic EIO error 5)."""
    hints: list[str] = []
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        hints.append("请勿使用 sudo 运行安装命令；macOS LaunchAgent 必须以当前桌面登录用户身份注册。")

    dom_check = runner(["print", domain])
    if dom_check.returncode != 0:
        hints.append(
            f"当前会话无法访问 macOS 图形桌面域 ({domain})。"
            "若正在通过 SSH / 无头远程会话运行，请先在该 Mac 桌面登录当前用户并在本机终端执行；"
            "若无需菜单栏 App（纯无界面服务器），请改用 `PYTHONPATH=src .venv/bin/python -m better_me.cli service install`。"
        )
    else:
        disabled = runner(["print-disabled", domain])
        disabled_out = disabled.stdout or ""
        if re.search(rf'"{re.escape(label)}"\s*=>\s*(disabled|true)', disabled_out):
            hints.append(
                f"服务 {label} 当前处于 macOS 禁用状态。请打开「系统设置 → 通用 → 登录项与扩展（允许在后台）」开启 Better Me，"
                f"或执行 `launchctl enable {domain}/{label}` 后重试。"
            )
        still_loaded = runner(["print", f"{domain}/{label}"])
        if still_loaded.returncode == 0:
            hints.append(
                f"旧服务 {label} 仍停留在 launchd 中尚未完全退出。"
                f"请先执行 `launchctl bootout {domain}/{label}`（必要时在活动监视器退出旧 BetterMe 进程）后重试。"
            )

    if plist_file.is_file():
        try:
            mode = plist_file.stat().st_mode & 0o777
            if mode & 0o022:
                hints.append(f"plist 权限过宽 ({oct(mode)})，请执行 `chmod 644 '{plist_file}'` 后重试。")
        except OSError:
            pass

    if not hints:
        hints.append(
            f"可运行 `plutil -lint '{plist_file}'` 和 "
            f"`log show --last 2m --info --predicate 'eventMessage CONTAINS[c] \"{label}\"'` 查看 launchd 详细原因，"
            f"或先执行 `launchctl bootout {domain}/{label}` 后重试。"
        )
    return " ".join(hints)


def _bootstrap_and_start(
    domain: str,
    label: str,
    plist_file: Path,
    *,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]],
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str, str]:
    """Unload any previous instance, enable, bootstrap (retrying async bootout races), and kickstart."""
    runner(["bootout", f"{domain}/{label}"])
    runner(["enable", f"{domain}/{label}"])
    boot = runner(["bootstrap", domain, str(plist_file)])

    if boot.returncode != 0:
        # Fail fast if the GUI session domain itself is unavailable (e.g., headless SSH);
        # otherwise retry briefly because `bootout` tears down `Better Me.app` asynchronously (up to ~2.5s).
        dom_check = runner(["print", domain])
        if dom_check.returncode == 0:
            for delay in (0.3, 0.7, 1.5, 2.5):
                if runner(["print", f"{domain}/{label}"]).returncode == 0:
                    runner(["bootout", f"{domain}/{label}"])
                    runner(["bootout", domain, str(plist_file)])
                sleep_fn(delay)
                runner(["enable", f"{domain}/{label}"])
                boot = runner(["bootstrap", domain, str(plist_file)])
                if boot.returncode == 0:
                    break

    kick = runner(["kickstart", "-k", f"{domain}/{label}"])
    ok = boot.returncode == 0 or kick.returncode == 0
    if ok:
        return True, "", ""

    boot_err = (boot.stderr or boot.stdout).strip()
    kick_err = (kick.stderr or kick.stdout).strip()
    err = boot_err or kick_err
    hint = _diagnose_bootstrap_failure(domain, label, plist_file, runner=runner)
    return False, err, hint


def _require_macos() -> None:
    if platform.system() != "Darwin":
        raise RuntimeError("`better-me service` currently supports macOS (launchd) only.")


def _resolve_targets(target: str, *, include_relay: bool = False, installed_only: bool = False, agents_dir: Path | None = None) -> list[str]:
    if target and target != "all":
        if target not in ALL_SERVICE_NAMES:
            raise ValueError(f"Unknown service target {target!r}. Expected: all | app | daemon | relay.")
        return [target]
    if installed_only:
        found: list[str] = []
        if plist_path_for(APP_SERVICE_NAME, agents_dir).is_file():
            found.append(APP_SERVICE_NAME)
        for n in SERVICE_ORDER:
            if plist_path_for(n, agents_dir).is_file():
                found.append(n)
        return found or ["daemon"]
    names = ["daemon"]
    if include_relay:
        names.insert(0, "relay")
    return names


def install_app_service(
    workspace: Workspace,
    *,
    project_root: Path,
    app_bundle: Path = DEFAULT_APP_BUNDLE,
    agents_dir: Path | None = None,
    runner=_run_launchctl,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    """Switch launchd hosting to the single native `Better Me.app` menu bar host (unloading raw-Python agents)."""
    _require_macos()
    workspace.init()
    logs_dir_for(workspace).mkdir(parents=True, exist_ok=True)
    target_dir = agents_dir or default_agents_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    domain = _gui_domain()

    # Unload and remove individual raw-Python LaunchAgents (including deprecated serve)
    for legacy in _LEGACY_SERVICE_NAMES:
        legacy_label = service_label(legacy)
        runner(["bootout", f"{domain}/{legacy_label}"])
        legacy_plist = plist_path_for(legacy, target_dir)
        if legacy_plist.is_file():
            legacy_plist.unlink()

    plist_data = build_app_plist(project_root=project_root, workspace=workspace, app_bundle=app_bundle)
    plist_file = plist_path_for(APP_SERVICE_NAME, target_dir)
    _write_plist(plist_file, plist_data)

    label = service_label(APP_SERVICE_NAME)
    ok, err, hint = _bootstrap_and_start(domain, label, plist_file, runner=runner, sleep_fn=sleep_fn)
    item: dict[str, Any] = {
        "service": APP_SERVICE_NAME,
        "label": label,
        "plist": str(plist_file),
        "log": plist_data["StandardOutPath"],
        "app_bundle": str(app_bundle),
        "ok": ok,
        "error": err,
    }
    if hint:
        item["hint"] = hint
    return [item]


def parse_launchctl_print(stdout: str) -> dict[str, Any]:
    """Extract running state and PID from `launchctl print gui/<uid>/<label>` output."""
    pid_match = re.search(r"\bpid\s*=\s*(\d+)", stdout)
    state_match = re.search(r"\bstate\s*=\s*([a-zA-Z0-9_-]+)", stdout)
    pid = int(pid_match.group(1)) if pid_match else None
    state = state_match.group(1) if state_match else ("running" if pid else "stopped")
    return {"running": pid is not None or state == "running", "pid": pid, "state": state}


def install_services(
    workspace: Workspace,
    config: Config,
    *,
    project_root: Path,
    target: str = "all",
    with_relay: bool | None = None,
    relay_host: str = "0.0.0.0",
    relay_port: int = 8780,
    wake_every_min: int = 60,
    poll_sec: int = 3,
    macos_notify: bool = True,
    agents_dir: Path | None = None,
    runner=_run_launchctl,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    """Write LaunchAgent plists and bootstrap + start them in macOS launchd."""
    _require_macos()
    workspace.init()
    logs_dir_for(workspace).mkdir(parents=True, exist_ok=True)
    target_dir = agents_dir or default_agents_dir()
    target_dir.mkdir(parents=True, exist_ok=True)

    include_relay = should_include_relay(config) if with_relay is None else with_relay
    direct_feishu_ws = bool(config.feishu_app_id and config.feishu_app_secret and not config.feishu_relay_url)
    names = _resolve_targets(target, include_relay=include_relay)
    domain = _gui_domain()
    results: list[dict[str, Any]] = []

    # Switching back to raw daemon/all must unload and remove any existing Better Me.app host plist to avoid dual-daemon conflicts
    if target in ("all", "daemon"):
        app_plist = plist_path_for(APP_SERVICE_NAME, target_dir)
        if app_plist.is_file():
            runner(["bootout", f"{domain}/{service_label(APP_SERVICE_NAME)}"])
            app_plist.unlink(missing_ok=True)

    for name in names:
        plist_data = build_service_plist(
            name,
            project_root=project_root,
            workspace=workspace,
            relay_host=relay_host,
            relay_port=relay_port,
            wake_every_min=wake_every_min,
            poll_sec=poll_sec,
            macos_notify=macos_notify,
            use_lark_oapi=(name == "daemon" and direct_feishu_ws),
        )
        plist_file = plist_path_for(name, target_dir)
        _write_plist(plist_file, plist_data)

        label = service_label(name)
        ok, err, hint = _bootstrap_and_start(domain, label, plist_file, runner=runner, sleep_fn=sleep_fn)
        item: dict[str, Any] = {
            "service": name,
            "label": label,
            "plist": str(plist_file),
            "log": plist_data["StandardOutPath"],
            "ok": ok,
            "error": err,
        }
        if hint:
            item["hint"] = hint
        results.append(item)
    return results


def restart_services(
    *,
    target: str = "all",
    agents_dir: Path | None = None,
    runner=_run_launchctl,
) -> list[dict[str, Any]]:
    """Gracefully restart installed Better Me launchd services (bootstrapping if currently unloaded)."""
    _require_macos()
    target_dir = agents_dir or default_agents_dir()
    names = _resolve_targets(target, installed_only=True, agents_dir=target_dir)
    domain = _gui_domain()
    results: list[dict[str, Any]] = []

    for name in names:
        plist_file = plist_path_for(name, target_dir)
        label = service_label(name)
        if not plist_file.is_file():
            results.append({"service": name, "label": label, "ok": False, "error": "Not installed (run `better-me service install` first)."})
            continue
        kick = runner(["kickstart", "-k", f"{domain}/{label}"])
        if kick.returncode != 0:
            runner(["enable", f"{domain}/{label}"])
            boot = runner(["bootstrap", domain, str(plist_file)])
            kick = runner(["kickstart", "-k", f"{domain}/{label}"])
            ok = boot.returncode == 0 or kick.returncode == 0
            err = "" if ok else (boot.stderr or boot.stdout or kick.stderr or kick.stdout).strip()
        else:
            ok = True
            err = ""
        results.append({"service": name, "label": label, "ok": ok, "error": err})
    return results


def start_services(
    *,
    target: str = "all",
    agents_dir: Path | None = None,
    runner=_run_launchctl,
) -> list[dict[str, Any]]:
    _require_macos()
    target_dir = agents_dir or default_agents_dir()
    names = _resolve_targets(target, installed_only=True, agents_dir=target_dir)
    domain = _gui_domain()
    results: list[dict[str, Any]] = []

    for name in names:
        plist_file = plist_path_for(name, target_dir)
        label = service_label(name)
        if not plist_file.is_file():
            results.append({"service": name, "label": label, "ok": False, "error": "Not installed."})
            continue
        runner(["enable", f"{domain}/{label}"])
        boot = runner(["bootstrap", domain, str(plist_file)])
        kick = runner(["kickstart", f"{domain}/{label}"])
        ok = boot.returncode == 0 or kick.returncode == 0
        results.append({"service": name, "label": label, "ok": ok, "error": "" if ok else (boot.stderr or boot.stdout or kick.stderr or kick.stdout).strip()})
    return results


def stop_services(
    *,
    target: str = "all",
    agents_dir: Path | None = None,
    runner=_run_launchctl,
) -> list[dict[str, Any]]:
    _require_macos()
    target_dir = agents_dir or default_agents_dir()
    names = _resolve_targets(target, installed_only=True, agents_dir=target_dir)
    domain = _gui_domain()
    results: list[dict[str, Any]] = []

    for name in names:
        label = service_label(name)
        res = runner(["bootout", f"{domain}/{label}"])
        # bootout returns non-zero if already stopped; treat as cleanly stopped
        results.append({"service": name, "label": label, "ok": True, "note": (res.stderr or "").strip()})
    return results


def uninstall_services(
    *,
    target: str = "all",
    agents_dir: Path | None = None,
    runner=_run_launchctl,
) -> list[dict[str, Any]]:
    _require_macos()
    target_dir = agents_dir or default_agents_dir()
    names = _resolve_targets(target, installed_only=True, agents_dir=target_dir)
    domain = _gui_domain()
    results: list[dict[str, Any]] = []

    for name in names:
        label = service_label(name)
        plist_file = plist_path_for(name, target_dir)
        runner(["bootout", f"{domain}/{label}"])
        removed = False
        if plist_file.is_file():
            plist_file.unlink()
            removed = True
        results.append({"service": name, "label": label, "removed": removed, "ok": True})
    return results


def services_status(
    workspace: Workspace,
    *,
    target: str = "all",
    agents_dir: Path | None = None,
    runner=_run_launchctl,
) -> list[dict[str, Any]]:
    _require_macos()
    target_dir = agents_dir or default_agents_dir()
    if target == "all":
        app_installed = plist_path_for(APP_SERVICE_NAME, target_dir).is_file()
        raw_installed = [n for n in SERVICE_ORDER if plist_path_for(n, target_dir).is_file()]
        if app_installed:
            names = [APP_SERVICE_NAME, *raw_installed]
        else:
            names = list(SERVICE_ORDER)
    else:
        names = _resolve_targets(target)
    domain = _gui_domain()
    statuses: list[dict[str, Any]] = []

    for name in names:
        label = service_label(name)
        plist_file = plist_path_for(name, target_dir)
        installed = plist_file.is_file()
        log_file = logs_dir_for(workspace) / f"{name}.log"
        info = {"running": False, "pid": None, "state": "uninstalled"}
        if installed:
            res = runner(["print", f"{domain}/{label}"])
            if res.returncode == 0:
                info = parse_launchctl_print(res.stdout)
            else:
                info = {"running": False, "pid": None, "state": "stopped"}
        statuses.append(
            {
                "service": name,
                "label": label,
                "installed": installed,
                "running": info["running"],
                "pid": info["pid"],
                "state": info["state"],
                "plist": str(plist_file),
                "log": str(log_file),
            }
        )
    return statuses


def read_service_logs(workspace: Workspace, *, target: str = "all", lines: int = 40) -> dict[str, str]:
    names = list(SERVICE_ORDER) + [APP_SERVICE_NAME] if target == "all" else _resolve_targets(target)
    out: dict[str, str] = {}
    for name in names:
        log_file = logs_dir_for(workspace) / f"{name}.log"
        if not log_file.is_file():
            continue
        raw_lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        out[name] = "\n".join(raw_lines[-max(1, lines) :])
    return out
