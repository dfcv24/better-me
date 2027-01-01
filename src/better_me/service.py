"""OS-level background service manager (macOS launchd & Linux systemd --user)."""

from __future__ import annotations

import os
from pathlib import Path
import platform
import plistlib
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
from typing import Any, Callable
from urllib.parse import urlparse

from better_me.config import Config
from better_me.workspace import Workspace


SERVICE_ORDER = ("relay", "daemon", "brain")
APP_SERVICE_NAME = "app"
ALL_SERVICE_NAMES = ("app", "brain", "relay", "daemon")
_LEGACY_SERVICE_NAMES = ("relay", "serve", "daemon", "brain")
LABEL_PREFIX = "com.better-me."
SYSTEMD_PREFIX = "better-me-"
DEFAULT_APP_BUNDLE = Path("/Applications/Better Me.app")


def service_label(name: str) -> str:
    return f"{LABEL_PREFIX}{name}"


def systemd_unit_name(name: str) -> str:
    return f"{SYSTEMD_PREFIX}{name}.service"


def default_agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def default_systemd_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "systemd" / "user"


def plist_path_for(name: str, agents_dir: Path | None = None) -> Path:
    base = agents_dir or default_agents_dir()
    return base / f"{service_label(name)}.plist"


def systemd_unit_path_for(name: str, units_dir: Path | None = None) -> Path:
    base = units_dir or default_systemd_dir()
    return base / systemd_unit_name(name)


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
    brain_host: str = "127.0.0.1",
    brain_port: int = 8790,
    wake_every_min: int = 60,
    poll_sec: int = 3,
    macos_notify: bool = True,
    use_lark_oapi: bool = False,
) -> list[str]:
    if name == "brain":
        if use_lark_oapi and uv_path:
            args = [
                uv_path,
                "run",
                "--with",
                "lark-oapi",
                "--python",
                "3.12",
                "better-me",
                "brain",
                "--host",
                brain_host,
                "--port",
                str(brain_port),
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
                "brain",
                "--host",
                brain_host,
                "--port",
                str(brain_port),
                "--wake-every-min",
                str(wake_every_min),
                "--poll-sec",
                str(poll_sec),
            ]
        return args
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
    brain_host: str = "127.0.0.1",
    brain_port: int = 8790,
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
            brain_host=brain_host,
            brain_port=brain_port,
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


def build_systemd_unit(
    name: str,
    *,
    project_root: Path,
    workspace: Workspace,
    python_exe: str | None = None,
    uv_path: str | None = None,
    relay_host: str = "0.0.0.0",
    relay_port: int = 8780,
    brain_host: str = "127.0.0.1",
    brain_port: int = 8790,
    wake_every_min: int = 60,
    poll_sec: int = 3,
    use_lark_oapi: bool = False,
) -> str:
    """Build a Linux systemd --user service unit string for one Better Me background service."""
    py = python_exe or sys.executable
    uv = uv_path if uv_path is not None else shutil.which("uv")
    log_file = logs_dir_for(workspace) / f"{name}.log"
    args = _program_arguments(
        name,
        python_exe=py,
        uv_path=uv,
        relay_host=relay_host,
        relay_port=relay_port,
        brain_host=brain_host,
        brain_port=brain_port,
        wake_every_min=wake_every_min,
        poll_sec=poll_sec,
        macos_notify=False,
        use_lark_oapi=use_lark_oapi,
    )
    exec_start = " ".join(shlex.quote(a) for a in args)
    env = _build_env(project_root, py, uv)
    env_lines = [f'Environment="{k}={v}"' for k, v in env.items()]
    lines = [
        "[Unit]",
        f"Description=Better Me ({name}) Background Service",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={project_root.resolve()}",
        *env_lines,
        f"ExecStart={exec_start}",
        "Restart=always",
        "RestartSec=5",
        f"StandardOutput=append:{log_file}",
        f"StandardError=append:{log_file}",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def _run_systemctl(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, check=False)


def parse_systemctl_show(stdout: str) -> dict[str, Any]:
    """Extract running state and PID from `systemctl --user show --property=ActiveState,MainPID` output."""
    state = "stopped"
    pid: int | None = None
    for line in (stdout or "").splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k == "ActiveState" and v:
            state = v
        elif k == "MainPID" and v.isdigit():
            val = int(v)
            if val > 0:
                pid = val
    running = state == "active" or (pid is not None and state not in ("inactive", "failed", "dead"))
    return {"running": running, "pid": pid, "state": state}


def _check_systemd_linger_hint() -> str:
    user = os.environ.get("USER", "").strip()
    if not user:
        return ""
    try:
        res = subprocess.run(
            ["loginctl", "show-user", user, "--property=Linger"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if res.returncode == 0 and "Linger=no" in (res.stdout or ""):
            return (
                f"提示：当前用户 {user} 尚未开启 systemd linger，注销 SSH 后服务可能会暂停。"
                f"建议执行一次：`sudo loginctl enable-linger {user}` 实现 7×24 开机自启。"
            )
    except OSError:
        pass
    return ""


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
        raise RuntimeError("`better-me service install --app` supports macOS (launchd) only.")


def _current_service_backend() -> str:
    sys_name = platform.system()
    if sys_name == "Darwin":
        return "launchd"
    if sys_name == "Linux":
        return "systemd"
    raise RuntimeError(f"`better-me service` supports macOS (launchd) and Linux (systemd --user); unsupported OS: {sys_name}")


def _resolve_targets(
    target: str,
    *,
    include_relay: bool = False,
    installed_only: bool = False,
    agents_dir: Path | None = None,
    backend: str = "launchd",
) -> list[str]:
    if target and target != "all":
        if target not in ALL_SERVICE_NAMES:
            raise ValueError(f"Unknown service target {target!r}. Expected: all | app | brain | daemon | relay.")
        if backend == "systemd" and target == APP_SERVICE_NAME:
            raise ValueError("Target 'app' is macOS-only; on Linux use 'brain', 'daemon', or 'relay'.")
        return [target]
    if installed_only:
        found: list[str] = []
        if backend == "systemd":
            for n in SERVICE_ORDER:
                if systemd_unit_path_for(n, agents_dir).is_file():
                    found.append(n)
            return found or ["brain"]
        if plist_path_for(APP_SERVICE_NAME, agents_dir).is_file():
            found.append(APP_SERVICE_NAME)
        for n in SERVICE_ORDER:
            if plist_path_for(n, agents_dir).is_file():
                found.append(n)
        return found or ["daemon"]
    names = ["brain"] if backend == "systemd" else ["daemon"]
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

    # Validate Better Me.app executable exists BEFORE unloading existing working services
    plist_data = build_app_plist(project_root=project_root, workspace=workspace, app_bundle=app_bundle)
    if runner is _run_launchctl:
        app_exe = Path(plist_data["ProgramArguments"][0])
        if not app_exe.is_file():
            raise FileNotFoundError(
                f"Better Me.app executable not found at {app_exe}. "
                "Build and install it first: `.venv/bin/python macos/build_app.py --install`"
            )

    # Unload and remove individual raw-Python LaunchAgents (including deprecated serve)
    for legacy in _LEGACY_SERVICE_NAMES:
        legacy_label = service_label(legacy)
        runner(["bootout", f"{domain}/{legacy_label}"])
        legacy_plist = plist_path_for(legacy, target_dir)
        if legacy_plist.is_file():
            legacy_plist.unlink()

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
    brain_host: str = "127.0.0.1",
    brain_port: int = 8790,
    wake_every_min: int = 60,
    poll_sec: int = 3,
    macos_notify: bool = True,
    agents_dir: Path | None = None,
    runner=None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    """Write OS service manifests (macOS launchd plists or Linux systemd --user units) and start them."""
    backend = _current_service_backend()
    workspace.init()
    logs_dir_for(workspace).mkdir(parents=True, exist_ok=True)
    include_relay = should_include_relay(config) if with_relay is None else with_relay
    direct_feishu_ws = bool(config.feishu_app_id and config.feishu_app_secret and not config.feishu_relay_url)
    names = _resolve_targets(target, include_relay=include_relay, backend=backend)

    if backend == "systemd":
        run_cmd = runner or _run_systemctl
        units_dir = agents_dir or default_systemd_dir()
        units_dir.mkdir(parents=True, exist_ok=True)
        linger_hint = _check_systemd_linger_hint()
        results: list[dict[str, Any]] = []
        # Installing brain removes daemon unit (and vice versa) to prevent dual-instance lock fights
        if "brain" in names:
            old_daemon = systemd_unit_path_for("daemon", units_dir)
            if old_daemon.is_file():
                run_cmd(["disable", "--now", systemd_unit_name("daemon")])
                old_daemon.unlink(missing_ok=True)
        elif "daemon" in names:
            old_brain = systemd_unit_path_for("brain", units_dir)
            if old_brain.is_file():
                run_cmd(["disable", "--now", systemd_unit_name("brain")])
                old_brain.unlink(missing_ok=True)

        for name in names:
            unit_text = build_systemd_unit(
                name,
                project_root=project_root,
                workspace=workspace,
                relay_host=relay_host,
                relay_port=relay_port,
                brain_host=brain_host,
                brain_port=brain_port,
                wake_every_min=wake_every_min,
                poll_sec=poll_sec,
                use_lark_oapi=(name in ("daemon", "brain") and direct_feishu_ws),
            )
            unit_file = systemd_unit_path_for(name, units_dir)
            unit_file.write_text(unit_text, encoding="utf-8")
            try:
                unit_file.chmod(0o644)
            except OSError:
                pass

        run_cmd(["daemon-reload"])
        for name in names:
            unit_name = systemd_unit_name(name)
            unit_file = systemd_unit_path_for(name, units_dir)
            en = run_cmd(["enable", "--now", unit_name])
            rst = run_cmd(["restart", unit_name])
            ok = en.returncode == 0 and rst.returncode == 0
            err = "" if ok else (rst.stderr or rst.stdout or en.stderr or en.stdout).strip()
            item: dict[str, Any] = {
                "service": name,
                "label": unit_name,
                "unit": str(unit_file),
                "log": str(logs_dir_for(workspace) / f"{name}.log"),
                "ok": ok,
                "error": err,
            }
            if linger_hint:
                item["hint"] = linger_hint
            results.append(item)
        return results

    run_cmd = runner or _run_launchctl
    target_dir = agents_dir or default_agents_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    domain = _gui_domain()
    results = []

    # Switching back to raw daemon/brain/all must unload and remove any existing Better Me.app host plist to avoid dual-daemon conflicts
    if target in ("all", "daemon", "brain"):
        app_plist = plist_path_for(APP_SERVICE_NAME, target_dir)
        if app_plist.is_file():
            run_cmd(["bootout", f"{domain}/{service_label(APP_SERVICE_NAME)}"])
            app_plist.unlink(missing_ok=True)
    # Installing brain removes daemon plist (and vice versa) to prevent dual-instance lock fights
    if "brain" in names:
        old_daemon = plist_path_for("daemon", target_dir)
        if old_daemon.is_file():
            run_cmd(["bootout", f"{domain}/{service_label('daemon')}"])
            old_daemon.unlink(missing_ok=True)
    elif "daemon" in names:
        old_brain = plist_path_for("brain", target_dir)
        if old_brain.is_file():
            run_cmd(["bootout", f"{domain}/{service_label('brain')}"])
            old_brain.unlink(missing_ok=True)

    for name in names:
        plist_data = build_service_plist(
            name,
            project_root=project_root,
            workspace=workspace,
            relay_host=relay_host,
            relay_port=relay_port,
            brain_host=brain_host,
            brain_port=brain_port,
            wake_every_min=wake_every_min,
            poll_sec=poll_sec,
            macos_notify=macos_notify,
            use_lark_oapi=(name in ("daemon", "brain") and direct_feishu_ws),
        )
        plist_file = plist_path_for(name, target_dir)
        _write_plist(plist_file, plist_data)

        label = service_label(name)
        ok, err, hint = _bootstrap_and_start(domain, label, plist_file, runner=run_cmd, sleep_fn=sleep_fn)
        item = {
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
    runner=None,
) -> list[dict[str, Any]]:
    """Gracefully restart installed Better Me background services (launchd or systemd --user)."""
    backend = _current_service_backend()
    if backend == "systemd":
        run_cmd = runner or _run_systemctl
        units_dir = agents_dir or default_systemd_dir()
        names = _resolve_targets(target, installed_only=True, agents_dir=units_dir, backend="systemd")
        results: list[dict[str, Any]] = []
        for name in names:
            unit_file = systemd_unit_path_for(name, units_dir)
            unit_name = systemd_unit_name(name)
            if not unit_file.is_file():
                results.append({"service": name, "label": unit_name, "ok": False, "error": "Not installed (run `better-me service install` first)."})
                continue
            res = run_cmd(["restart", unit_name])
            ok = res.returncode == 0
            results.append({"service": name, "label": unit_name, "ok": ok, "error": "" if ok else (res.stderr or res.stdout).strip()})
        return results

    run_cmd = runner or _run_launchctl
    target_dir = agents_dir or default_agents_dir()
    names = _resolve_targets(target, installed_only=True, agents_dir=target_dir, backend="launchd")
    domain = _gui_domain()
    results = []

    for name in names:
        plist_file = plist_path_for(name, target_dir)
        label = service_label(name)
        if not plist_file.is_file():
            results.append({"service": name, "label": label, "ok": False, "error": "Not installed (run `better-me service install` first)."})
            continue
        kick = run_cmd(["kickstart", "-k", f"{domain}/{label}"])
        if kick.returncode != 0:
            run_cmd(["enable", f"{domain}/{label}"])
            boot = run_cmd(["bootstrap", domain, str(plist_file)])
            kick = run_cmd(["kickstart", "-k", f"{domain}/{label}"])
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
    runner=None,
) -> list[dict[str, Any]]:
    backend = _current_service_backend()
    if backend == "systemd":
        run_cmd = runner or _run_systemctl
        units_dir = agents_dir or default_systemd_dir()
        names = _resolve_targets(target, installed_only=True, agents_dir=units_dir, backend="systemd")
        results: list[dict[str, Any]] = []
        for name in names:
            unit_file = systemd_unit_path_for(name, units_dir)
            unit_name = systemd_unit_name(name)
            if not unit_file.is_file():
                results.append({"service": name, "label": unit_name, "ok": False, "error": "Not installed."})
                continue
            res = run_cmd(["start", unit_name])
            ok = res.returncode == 0
            results.append({"service": name, "label": unit_name, "ok": ok, "error": "" if ok else (res.stderr or res.stdout).strip()})
        return results

    run_cmd = runner or _run_launchctl
    target_dir = agents_dir or default_agents_dir()
    names = _resolve_targets(target, installed_only=True, agents_dir=target_dir, backend="launchd")
    domain = _gui_domain()
    results = []

    for name in names:
        plist_file = plist_path_for(name, target_dir)
        label = service_label(name)
        if not plist_file.is_file():
            results.append({"service": name, "label": label, "ok": False, "error": "Not installed."})
            continue
        run_cmd(["enable", f"{domain}/{label}"])
        boot = run_cmd(["bootstrap", domain, str(plist_file)])
        kick = run_cmd(["kickstart", f"{domain}/{label}"])
        ok = boot.returncode == 0 or kick.returncode == 0
        results.append({"service": name, "label": label, "ok": ok, "error": "" if ok else (boot.stderr or boot.stdout or kick.stderr or kick.stdout).strip()})
    return results


def stop_services(
    *,
    target: str = "all",
    agents_dir: Path | None = None,
    runner=None,
) -> list[dict[str, Any]]:
    backend = _current_service_backend()
    if backend == "systemd":
        run_cmd = runner or _run_systemctl
        units_dir = agents_dir or default_systemd_dir()
        names = _resolve_targets(target, installed_only=True, agents_dir=units_dir, backend="systemd")
        results: list[dict[str, Any]] = []
        for name in names:
            unit_name = systemd_unit_name(name)
            res = run_cmd(["stop", unit_name])
            results.append({"service": name, "label": unit_name, "ok": True, "note": (res.stderr or "").strip()})
        return results

    run_cmd = runner or _run_launchctl
    target_dir = agents_dir or default_agents_dir()
    names = _resolve_targets(target, installed_only=True, agents_dir=target_dir, backend="launchd")
    domain = _gui_domain()
    results = []

    for name in names:
        label = service_label(name)
        res = run_cmd(["bootout", f"{domain}/{label}"])
        # bootout returns non-zero if already stopped; treat as cleanly stopped
        results.append({"service": name, "label": label, "ok": True, "note": (res.stderr or "").strip()})
    return results


def uninstall_services(
    *,
    target: str = "all",
    agents_dir: Path | None = None,
    runner=None,
) -> list[dict[str, Any]]:
    backend = _current_service_backend()
    if backend == "systemd":
        run_cmd = runner or _run_systemctl
        units_dir = agents_dir or default_systemd_dir()
        names = _resolve_targets(target, installed_only=True, agents_dir=units_dir, backend="systemd")
        results: list[dict[str, Any]] = []
        for name in names:
            unit_name = systemd_unit_name(name)
            unit_file = systemd_unit_path_for(name, units_dir)
            run_cmd(["disable", "--now", unit_name])
            removed = False
            if unit_file.is_file():
                unit_file.unlink()
                removed = True
            results.append({"service": name, "label": unit_name, "removed": removed, "ok": True})
        run_cmd(["daemon-reload"])
        return results

    run_cmd = runner or _run_launchctl
    target_dir = agents_dir or default_agents_dir()
    names = _resolve_targets(target, installed_only=True, agents_dir=target_dir, backend="launchd")
    domain = _gui_domain()
    results = []

    for name in names:
        label = service_label(name)
        plist_file = plist_path_for(name, target_dir)
        run_cmd(["bootout", f"{domain}/{label}"])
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
    runner=None,
) -> list[dict[str, Any]]:
    backend = _current_service_backend()
    if backend == "systemd":
        run_cmd = runner or _run_systemctl
        units_dir = agents_dir or default_systemd_dir()
        if target == "all":
            installed_names = [n for n in SERVICE_ORDER if systemd_unit_path_for(n, units_dir).is_file()]
            names = installed_names or ["brain", "relay"]
        else:
            names = _resolve_targets(target, backend="systemd")
        statuses: list[dict[str, Any]] = []
        for name in names:
            unit_name = systemd_unit_name(name)
            unit_file = systemd_unit_path_for(name, units_dir)
            installed = unit_file.is_file()
            log_file = logs_dir_for(workspace) / f"{name}.log"
            info = {"running": False, "pid": None, "state": "uninstalled"}
            if installed:
                res = run_cmd(["show", unit_name, "--property=ActiveState,MainPID"])
                if res.returncode == 0:
                    info = parse_systemctl_show(res.stdout)
                else:
                    info = {"running": False, "pid": None, "state": "stopped"}
            statuses.append(
                {
                    "service": name,
                    "label": unit_name,
                    "installed": installed,
                    "running": info["running"],
                    "pid": info["pid"],
                    "state": info["state"],
                    "unit": str(unit_file),
                    "log": str(log_file),
                }
            )
        return statuses

    run_cmd = runner or _run_launchctl
    target_dir = agents_dir or default_agents_dir()
    if target == "all":
        app_installed = plist_path_for(APP_SERVICE_NAME, target_dir).is_file()
        raw_installed = [n for n in SERVICE_ORDER if plist_path_for(n, target_dir).is_file()]
        if app_installed:
            names = [APP_SERVICE_NAME, *raw_installed]
        else:
            names = list(raw_installed or ("relay", "daemon"))
    else:
        names = _resolve_targets(target, backend="launchd")
    domain = _gui_domain()
    statuses = []

    for name in names:
        label = service_label(name)
        plist_file = plist_path_for(name, target_dir)
        installed = plist_file.is_file()
        log_file = logs_dir_for(workspace) / f"{name}.log"
        info = {"running": False, "pid": None, "state": "uninstalled"}
        if installed:
            res = run_cmd(["print", f"{domain}/{label}"])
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
