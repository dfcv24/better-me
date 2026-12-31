"""Tests for macOS launchd service manager (plist generation, lifecycle commands, status parsing)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from better_me.config import Config
from better_me.scheduler import _drain_pending_digest, _send_macos_notification
from better_me.service import (
    build_app_plist,
    build_service_plist,
    install_app_service,
    install_services,
    parse_launchctl_print,
    restart_services,
    services_status,
    should_include_relay,
    uninstall_services,
)
from better_me.workspace import Workspace


class TestServiceManager(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.project_root = self.root / "repo"
        (self.project_root / "src").mkdir(parents=True)
        self.ws = Workspace(self.root / "ws")
        self.ws.init()
        self.agents_dir = self.root / "LaunchAgents"
        self.cfg = Config(
            provider="mock",
            model="mock-v1",
            workspace_dir=self.ws.root,
            feishu_app_id="cli_test",
            feishu_app_secret="sec_test",
            feishu_relay_url="http://127.0.0.1:8780",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_should_include_relay_detection(self) -> None:
        self.assertTrue(should_include_relay(self.cfg))
        remote_cfg = Config(
            provider="mock",
            model="mock-v1",
            workspace_dir=self.ws.root,
            feishu_relay_url="http://10.0.0.9:8780",
        )
        self.assertFalse(should_include_relay(remote_cfg))

    def test_build_plist_and_parse_launchctl_output(self) -> None:
        plist = build_service_plist(
            "daemon",
            project_root=self.project_root,
            workspace=self.ws,
            python_exe="/opt/python3.12",
            uv_path="/opt/uv",
        )
        self.assertEqual(plist["Label"], "com.better-me.daemon")
        self.assertTrue(plist["RunAtLoad"])
        self.assertTrue(plist["KeepAlive"])
        self.assertEqual(plist["EnvironmentVariables"]["PYTHONUNBUFFERED"], "1")
        self.assertIn("--macos-notify", plist["ProgramArguments"])
        self.assertTrue(plist["StandardOutPath"].endswith(".state/logs/daemon.log"))

        relay_plist = build_service_plist(
            "relay",
            project_root=self.project_root,
            workspace=self.ws,
            python_exe="/opt/python3.12",
            uv_path="/opt/uv",
        )
        self.assertEqual(relay_plist["ProgramArguments"][:4], ["/opt/uv", "run", "--with", "lark-oapi"])

        parsed = parse_launchctl_print("gui/501/com.better-me.daemon = {\n\tstate = running\n\tpid = 48291\n}")
        self.assertTrue(parsed["running"])
        self.assertEqual(parsed["pid"], 48291)

    def test_install_restart_status_uninstall_lifecycle_with_mock_launchctl(self) -> None:
        calls: list[list[str]] = []

        def fake_launchctl(args: list[str]) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            if args and args[0] == "print":
                return subprocess.CompletedProcess(args, 0, stdout="state = running\npid = 12345\n", stderr="")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        with patch("better_me.service.platform.system", return_value="Darwin"):
            inst = install_services(
                self.ws,
                self.cfg,
                project_root=self.project_root,
                agents_dir=self.agents_dir,
                runner=fake_launchctl,
            )
            self.assertEqual([r["service"] for r in inst], ["relay", "daemon"])
            self.assertTrue(all(r["ok"] for r in inst))

            # Verify valid binary/xml plist written to disk
            daemon_plist_path = self.agents_dir / "com.better-me.daemon.plist"
            self.assertTrue(daemon_plist_path.is_file())
            with daemon_plist_path.open("rb") as fh:
                loaded = plistlib.load(fh)
            self.assertEqual(loaded["Label"], "com.better-me.daemon")

            st = services_status(self.ws, agents_dir=self.agents_dir, runner=fake_launchctl)
            self.assertTrue(all(r["running"] and r["pid"] == 12345 for r in st))

            rst = restart_services(agents_dir=self.agents_dir, runner=fake_launchctl)
            self.assertEqual(len(rst), 2)
            self.assertTrue(all(r["ok"] for r in rst))

            uninst = uninstall_services(agents_dir=self.agents_dir, runner=fake_launchctl)
            self.assertTrue(all(r["removed"] for r in uninst))
            self.assertFalse(daemon_plist_path.is_file())

    def test_direct_mode_daemon_uses_lark_oapi_and_lan_ip_relay_detected(self) -> None:
        with patch("better_me.service._local_host_ips", return_value={"127.0.0.1", "localhost", "192.168.1.50"}):
            lan_cfg = Config(
                provider="mock",
                workspace_dir=self.ws.root,
                feishu_app_id="cli_test",
                feishu_app_secret="sec_test",
                feishu_relay_url="http://192.168.1.50:8780",
            )
            self.assertTrue(should_include_relay(lan_cfg))

        direct_plist = build_service_plist(
            "daemon",
            project_root=self.project_root,
            workspace=self.ws,
            python_exe="/opt/python3.12",
            uv_path="/opt/uv",
            use_lark_oapi=True,
        )
        self.assertEqual(direct_plist["ProgramArguments"][:4], ["/opt/uv", "run", "--with", "lark-oapi"])

    def test_sync_drain_pending_digest_and_safe_macos_notification_argv(self) -> None:
        from types import SimpleNamespace
        from better_me.ingest import ingest_text

        self.ws.init()
        wake_calls: list[str] = []

        class _FakeEngine:
            def __init__(self, ws: Workspace) -> None:
                self.ws = ws

            def wake(self, *, trigger: str, current_time: str = "", non_blocking_lock: bool = True):
                wake_calls.append(trigger)
                items = self.ws.list_inbox()
                if items:
                    self.ws.archive_inbox_file(f"inbox/{items[0].name}")
                _, total = self.ws.read_undigested_chat_history(limit=20)
                if total:
                    self.ws.advance_chat_watermark(total)
                rem = len(self.ws.list_inbox())
                return SimpleNamespace(
                    skipped_busy=False,
                    steps_used=1,
                    duration_ms=100,
                    usage={"cached_input_tokens": 0, "input_tokens": 10, "output_tokens": 5},
                    remaining_inbox_count=rem,
                    snapshot={"commit": "abc1234"},
                    summary="done",
                    mutated_workspace=True,
                )

        fake = _FakeEngine(self.ws)
        # Empty workspace -> 0 wake calls (0 tokens)
        did, stalled = _drain_pending_digest(self.ws, fake)  # type: ignore[arg-type]
        self.assertFalse(did)
        self.assertEqual(wake_calls, [])
        self.assertEqual(stalled, ())

        # 2 inbox files -> drains both batches synchronously in one call
        ingest_text(self.ws, "msg 1", source="feishu:im", actor="other", title="m1")
        ingest_text(self.ws, "msg 2", source="wechat:im", actor="other", title="m2")
        did, stalled = _drain_pending_digest(self.ws, fake)  # type: ignore[arg-type]
        self.assertTrue(did)
        self.assertEqual(wake_calls, ["inbox_event", "inbox_event"])
        self.assertEqual(self.ws.list_inbox(), [])
        self.assertEqual(stalled, ())

        # Undigested chat without inbox -> triggers chat_digest once
        wake_calls.clear()
        self.ws.append_telemetry("chat_history", {"role": "user", "channel": "feishu", "content": "remember this"})
        did, _ = _drain_pending_digest(self.ws, fake)  # type: ignore[arg-type]
        self.assertTrue(did)
        self.assertEqual(wake_calls, ["chat_digest"])

        captured_cmd: list[str] = []

        def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
            captured_cmd.extend(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("better_me.scheduler.platform.system", return_value="Darwin"), patch(
            "better_me.scheduler.subprocess.run", side_effect=fake_run
        ):
            ok = _send_macos_notification('标题\\"注入测试', '正文\n"do shell script"')
        self.assertTrue(ok)
        self.assertIn("--", captured_cmd)
        # User text passed strictly as argv after '--', never interpolated into AppleScript source
        dash_idx = captured_cmd.index("--")
        self.assertNotIn("do shell script", " ".join(captured_cmd[:dash_idx]))

    def test_idle_heartbeat_backoff(self) -> None:
        from better_me.scheduler import compute_heartbeat_interval_sec

        # Exponential backoff capped at max_idle_interval_sec (60m -> 120m -> 240m -> 240m)
        self.assertEqual(compute_heartbeat_interval_sec(3600, consecutive_idle=0, max_idle_interval_sec=14400), 3600)
        self.assertEqual(compute_heartbeat_interval_sec(3600, consecutive_idle=1, max_idle_interval_sec=14400), 7200)
        self.assertEqual(compute_heartbeat_interval_sec(3600, consecutive_idle=2, max_idle_interval_sec=14400), 14400)
        self.assertEqual(compute_heartbeat_interval_sec(3600, consecutive_idle=5, max_idle_interval_sec=14400), 14400)

    def test_app_host_service_replaces_legacy_agents_cleanly(self) -> None:
        def fake_launchctl(args: list[str]) -> subprocess.CompletedProcess[str]:
            if args and args[0] == "print":
                return subprocess.CompletedProcess(args, 0, stdout="state = running\npid = 99881\n", stderr="")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        fake_app = self.root / "Better Me.app"
        plist = build_app_plist(project_root=self.project_root, workspace=self.ws, app_bundle=fake_app)
        self.assertEqual(plist["Label"], "com.better-me.app")
        self.assertEqual(plist["ProcessType"], "Interactive")
        self.assertTrue(plist["ProgramArguments"][0].endswith("Better Me.app/Contents/MacOS/BetterMe"))

        with patch("better_me.service.platform.system", return_value="Darwin"):
            # Install legacy agents first, then switch to Better Me.app host
            install_services(self.ws, self.cfg, project_root=self.project_root, agents_dir=self.agents_dir, runner=fake_launchctl)
            self.assertTrue((self.agents_dir / "com.better-me.daemon.plist").is_file())

            app_res = install_app_service(
                self.ws,
                project_root=self.project_root,
                app_bundle=fake_app,
                agents_dir=self.agents_dir,
                runner=fake_launchctl,
            )
            self.assertEqual([r["service"] for r in app_res], ["app"])
            self.assertTrue(app_res[0]["ok"])
            self.assertFalse((self.agents_dir / "com.better-me.daemon.plist").is_file())
            self.assertTrue((self.agents_dir / "com.better-me.app.plist").is_file())

            st = services_status(self.ws, agents_dir=self.agents_dir, runner=fake_launchctl)
            self.assertEqual([r["service"] for r in st], ["app"])
            self.assertTrue(st[0]["running"])

            rst = restart_services(agents_dir=self.agents_dir, runner=fake_launchctl)
            self.assertEqual([r["service"] for r in rst], ["app"])
            self.assertTrue(rst[0]["ok"])

    def test_bootstrap_retries_async_bootout_race_and_sets_plist_permissions(self) -> None:
        calls: list[list[str]] = []
        sleeps: list[float] = []
        boot_attempts = {"n": 0}

        def flaky_launchctl(args: list[str]) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            cmd = args[0] if args else ""
            if cmd == "bootstrap":
                boot_attempts["n"] += 1
                if boot_attempts["n"] < 3:
                    return subprocess.CompletedProcess(
                        args,
                        5,
                        stdout="",
                        stderr="Bootstrap failed: 5: Input/output error\nTry re-running the command as root for richer errors.",
                    )
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            if cmd == "print" and len(args) == 2 and "/" in args[1] and args[1].count("/") == 1:
                # gui/<uid> domain is available
                return subprocess.CompletedProcess(args, 0, stdout="gui/501 = {\n}\n", stderr="")
            if cmd == "print":
                # Service is still tearing down on first retry, then gone
                rc = 0 if boot_attempts["n"] == 1 else 113
                return subprocess.CompletedProcess(args, rc, stdout="", stderr="")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        fake_app = self.root / "Better Me.app"
        with patch("better_me.service.platform.system", return_value="Darwin"):
            res = install_app_service(
                self.ws,
                project_root=self.project_root,
                app_bundle=fake_app,
                agents_dir=self.agents_dir,
                runner=flaky_launchctl,
                sleep_fn=sleeps.append,
            )

        self.assertTrue(res[0]["ok"])
        self.assertEqual(res[0]["error"], "")
        self.assertNotIn("hint", res[0])
        self.assertEqual(boot_attempts["n"], 3)
        self.assertEqual(sleeps, [0.3, 0.7])
        self.assertTrue(any(c and c[0] == "enable" for c in calls))
        plist_path = self.agents_dir / "com.better-me.app.plist"
        self.assertEqual(plist_path.stat().st_mode & 0o777, 0o644)

    def test_bootstrap_failure_diagnoses_missing_gui_domain_and_disabled_service(self) -> None:
        sleeps: list[float] = []

        def headless_launchctl(args: list[str]) -> subprocess.CompletedProcess[str]:
            cmd = args[0] if args else ""
            if cmd == "bootstrap":
                return subprocess.CompletedProcess(args, 5, stdout="", stderr="Bootstrap failed: 5: Input/output error")
            if cmd == "kickstart":
                return subprocess.CompletedProcess(args, 113, stdout='Could not find service "com.better-me.app"', stderr="")
            if cmd == "print":
                return subprocess.CompletedProcess(args, 113, stdout="", stderr="Could not find domain")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        fake_app = self.root / "Better Me.app"
        with patch("better_me.service.platform.system", return_value="Darwin"):
            res = install_app_service(
                self.ws,
                project_root=self.project_root,
                app_bundle=fake_app,
                agents_dir=self.agents_dir,
                runner=headless_launchctl,
                sleep_fn=sleeps.append,
            )

        self.assertFalse(res[0]["ok"])
        self.assertIn("Bootstrap failed: 5", res[0]["error"])
        self.assertIn("图形桌面域", res[0]["hint"])
        # Failed fast without wasting 5s retrying when gui/<uid> doesn't exist
        self.assertEqual(sleeps, [])

        def disabled_launchctl(args: list[str]) -> subprocess.CompletedProcess[str]:
            cmd = args[0] if args else ""
            if cmd == "bootstrap":
                return subprocess.CompletedProcess(args, 5, stdout="", stderr="Bootstrap failed: 5: Input/output error")
            if cmd == "kickstart":
                return subprocess.CompletedProcess(args, 113, stdout='Could not find service "com.better-me.app"', stderr="")
            if cmd == "print" and len(args) == 2 and args[1].count("/") == 1:
                return subprocess.CompletedProcess(args, 0, stdout="gui/501 = {}\n", stderr="")
            if cmd == "print":
                return subprocess.CompletedProcess(args, 113, stdout="", stderr="")
            if cmd == "print-disabled":
                return subprocess.CompletedProcess(
                    args,
                    0,
                    stdout='disabled services = {\n\t"com.better-me.app" => disabled\n}\n',
                    stderr="",
                )
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        with patch("better_me.service.platform.system", return_value="Darwin"):
            res2 = install_app_service(
                self.ws,
                project_root=self.project_root,
                app_bundle=fake_app,
                agents_dir=self.agents_dir,
                runner=disabled_launchctl,
                sleep_fn=sleeps.append,
            )

        self.assertFalse(res2[0]["ok"])
        self.assertIn("登录项与扩展", res2[0]["hint"])

    def test_native_app_toast_queue_and_output_path_extraction(self) -> None:
        import json
        import os
        from better_me.scheduler import _extract_output_path

        report = self.ws.outputs_dir / "q1-brief.md"
        report.write_text("# Q1 Brief\n", encoding="utf-8")
        extracted = _extract_output_path(self.ws, "已完成整理，请查看 outputs/q1-brief.md（或 outputs/../identity.md）。")
        self.assertEqual(extracted, str(report.resolve()))
        self.assertEqual(_extract_output_path(self.ws, "不存在 outputs/nope.md 或 outputs/../identity.md"), "")

        # When Better Me.app ready marker points to a live PID, notification routes to .state/toast_queue/ (no osascript!)
        state_dir = self.ws.root / ".state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "app_toast_ready.json").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")

        with patch("better_me.scheduler.platform.system", return_value="Darwin"), patch(
            "better_me.scheduler.subprocess.run"
        ) as mock_run:
            ok = _send_macos_notification(
                "周报初稿已准备好",
                "点击直接定位 outputs/q1-brief.md",
                workspace=self.ws,
                action_path=extracted,
            )
            self.assertTrue(ok)
            mock_run.assert_not_called()

        queued = list((state_dir / "toast_queue").glob("*.json"))
        self.assertEqual(len(queued), 1)
        payload = json.loads(queued[0].read_text(encoding="utf-8"))
        self.assertEqual(payload["title"], "周报初稿已准备好")
        self.assertEqual(payload["action_path"], str(report.resolve()))

        # When ready marker is missing/stale, falls back cleanly to osascript
        (state_dir / "app_toast_ready.json").unlink()
        with patch("better_me.scheduler.platform.system", return_value="Darwin"), patch(
            "better_me.scheduler.subprocess.run",
            return_value=subprocess.CompletedProcess(["osascript"], 0, stdout="", stderr=""),
        ) as mock_run:
            ok2 = _send_macos_notification("降级测试", "无 App 时走 osascript", workspace=self.ws)
            self.assertTrue(ok2)
            mock_run.assert_called_once()

    def test_cli_llm_test_command_succeeds_for_mock_and_fails_cleanly_on_missing_key(self) -> None:
        import io
        import json
        from contextlib import redirect_stdout
        from better_me.cli import main as cli_main

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["--workspace", str(self.ws.root), "--provider", "mock", "llm", "test"])
        self.assertEqual(code, 0)
        res = json.loads(buf.getvalue())
        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "mock")

        buf2 = io.StringIO()
        empty_env = self.root / "empty.env"
        empty_env.write_text("BETTER_ME_PROVIDER=openai_compat\nBETTER_ME_API_KEY=\n", encoding="utf-8")
        with patch.dict("os.environ", {"BETTER_ME_API_KEY": "", "OPENAI_API_KEY": "", "ANTHROPIC_API_KEY": "", "GEMINI_API_KEY": ""}):
            with redirect_stdout(buf2):
                code2 = cli_main(["--env-file", str(empty_env), "--workspace", str(self.ws.root), "llm", "test"])
        self.assertEqual(code2, 1)
        res2 = json.loads(buf2.getvalue())
        self.assertFalse(res2["ok"])
        self.assertIn("Missing API key", res2["error"])

    def test_memory_format_version_auto_migration_lifecycle(self) -> None:
        from better_me.engine import WakeResult
        from better_me.prompts import CURRENT_MEMORY_FORMAT_VERSION
        from better_me.scheduler import maybe_migrate_memory_format

        class FakeEngine:
            def __init__(self, *, skipped_busy: bool = False) -> None:
                self.calls: list[dict[str, object]] = []
                self.skipped_busy = skipped_busy

            def wake(
                self,
                *,
                trigger: str = "manual",
                current_time: str | None = None,
                extra_instruction: str = "",
                non_blocking_lock: bool = False,
            ) -> WakeResult:
                self.calls.append(
                    {
                        "trigger": trigger,
                        "extra_instruction": extra_instruction,
                        "non_blocking_lock": non_blocking_lock,
                    }
                )
                return WakeResult(
                    trigger=trigger,
                    summary="reorganized",
                    steps_used=0 if self.skipped_busy else 4,
                    skipped_busy=self.skipped_busy,
                    snapshot={"commit": "mig1234"},
                )

        # 1. Fresh workspace.init() stamps CURRENT_MEMORY_FORMAT_VERSION -> noop with 0 LLM calls
        self.assertEqual(self.ws.get_memory_format_version(), CURRENT_MEMORY_FORMAT_VERSION)
        eng = FakeEngine()
        res = maybe_migrate_memory_format(self.ws, eng)  # type: ignore[arg-type]
        self.assertEqual(res["action"], "noop")
        self.assertEqual(len(eng.calls), 0)

        # 2. Legacy workspace (no state file) with only empty starter files -> stamped_empty, fixes identity.md header, 0 LLM calls
        self.ws.memory_migration_state_path.unlink()
        (self.ws.root / "identity.md").write_text(
            "# Identity\n> 本文件由用户本人维护（PA 只读，如需建议修改会通过 outbox 提出）。\n\n用户内容不变\n",
            encoding="utf-8",
        )
        res_empty = maybe_migrate_memory_format(self.ws, eng)  # type: ignore[arg-type]
        self.assertEqual(res_empty["action"], "stamped_empty")
        self.assertEqual(self.ws.get_memory_format_version(), CURRENT_MEMORY_FORMAT_VERSION)
        self.assertEqual(len(eng.calls), 0)
        id_txt = (self.ws.root / "identity.md").read_text(encoding="utf-8")
        self.assertIn("Better Me 只读", id_txt)
        self.assertIn("用户内容不变", id_txt)

        # 3. Legacy workspace with real memory that ALREADY ran manual memory_reorganize -> v2 skips (0 LLM calls)
        self.ws.memory_migration_state_path.unlink()
        (self.ws.memory_dir / "self.md").write_text("# 我是谁\n\n我是真实用户。\n", encoding="utf-8")
        self.ws.append_telemetry("runs", {"trigger": "memory_reorganize", "steps_used": 6})
        res_done = maybe_migrate_memory_format(self.ws, eng, target_version=2)  # type: ignore[arg-type]
        self.assertEqual(res_done["action"], "stamped_already_done")
        self.assertEqual(self.ws.get_memory_format_version(), 2)
        self.assertEqual(len(eng.calls), 0)

        # 4. Existing v2 colleague workspace upgrades cleanly to CURRENT_MEMORY_FORMAT_VERSION (v3) once, then noop
        ws_colleague = Workspace(self.root / "colleague_ws")
        ws_colleague.init()
        ws_colleague.set_memory_format_version(2, trigger="memory_migrate_v2")
        (ws_colleague.memory_dir / "self.md").write_text("# 关于我\n\n之前微信发言记成 0 条。\n", encoding="utf-8")
        eng_c = FakeEngine()
        res_mig = maybe_migrate_memory_format(ws_colleague, eng_c)  # type: ignore[arg-type]
        self.assertEqual(res_mig["action"], "migrated")
        self.assertEqual(res_mig["version"], CURRENT_MEMORY_FORMAT_VERSION)
        self.assertEqual(ws_colleague.get_memory_format_version(), CURRENT_MEMORY_FORMAT_VERSION)
        self.assertEqual(len(eng_c.calls), 1)
        self.assertEqual(eng_c.calls[0]["trigger"], f"memory_migrate_v{CURRENT_MEMORY_FORMAT_VERSION}")
        self.assertEqual(maybe_migrate_memory_format(ws_colleague, eng_c)["action"], "noop")  # type: ignore[arg-type]
        self.assertEqual(len(eng_c.calls), 1)

        # 5. Future v4 bump: skipped_busy does NOT stamp; retry succeeds and stamps v4
        next_ver = CURRENT_MEMORY_FORMAT_VERSION + 1
        busy_eng = FakeEngine(skipped_busy=True)
        res_busy = maybe_migrate_memory_format(
            ws_colleague,
            busy_eng,  # type: ignore[arg-type]
            target_version=next_ver,
            migration_notes={next_ver: "下一版自定义重整指令"},
        )
        self.assertEqual(res_busy["action"], "skipped_busy")
        self.assertEqual(ws_colleague.get_memory_format_version(), CURRENT_MEMORY_FORMAT_VERSION)

        res_next = maybe_migrate_memory_format(
            ws_colleague,
            eng_c,  # type: ignore[arg-type]
            target_version=next_ver,
            migration_notes={next_ver: "下一版自定义重整指令"},
        )
        self.assertEqual(res_next["action"], "migrated")
        self.assertEqual(ws_colleague.get_memory_format_version(), next_ver)
        self.assertEqual(eng_c.calls[-1]["trigger"], f"memory_migrate_v{next_ver}")
        self.assertEqual(eng_c.calls[-1]["extra_instruction"], "下一版自定义重整指令")

    def test_realtime_chat_replies_with_friendly_error_instead_of_silent_hang(self) -> None:
        import threading
        from better_me.config import Config
        from better_me.engine import ChatResult
        from better_me.llm import LLMError
        from better_me.scheduler import _spawn_connector_chat_thread, format_realtime_chat_error

        cfg = Config(provider="gemini", model="gemini-4-helium", api_key="AQ.TEST_FAKE_KEY_1234567890", workspace_dir=self.ws.root)

        # 1. Unit tests for format_realtime_chat_error across error classes + secret redaction
        err_402 = LLMError(
            "LLM HTTP 402 from https://generativelanguage.googleapis.com/v1beta/models/gemini-4-helium:generateContent?key=[REDACTED]: Your prepayment credits are depleted.",
            status_code=402,
            error_body='{"error":{"code":402,"message":"Your prepayment credits are depleted."}}',
        )
        msg_402 = format_realtime_chat_error(err_402, cfg)
        self.assertIn("额度或余额不足", msg_402)
        self.assertIn("HTTP 402", msg_402)
        self.assertIn("gemini/gemini-4-helium", msg_402)

        msg_401 = format_realtime_chat_error(LLMError("HTTP 401", status_code=401), cfg)
        self.assertIn("鉴权失败", msg_401)
        self.assertIn("HTTP 401", msg_401)

        msg_429 = format_realtime_chat_error(
            LLMError("HTTP 429: Rate limit exceeded. See https://example.com/docs/billing", status_code=429),
            cfg,
        )
        self.assertIn("限流", msg_429)
        self.assertNotIn("余额不足", msg_429)

        msg_503 = format_realtime_chat_error(LLMError("HTTP 503", status_code=503), cfg)
        self.assertIn("暂时不可用", msg_503)

        msg_net = format_realtime_chat_error(LLMError("timeout", is_network_error=True), cfg)
        self.assertIn("超时或网络中断", msg_net)

        msg_generic = format_realtime_chat_error(
            RuntimeError("failed with url https://x.test?key=AQ.TEST_SECRET_KEY_1234567890"), cfg
        )
        self.assertNotIn("AQ.TEST_SECRET_KEY_1234567890", msg_generic)
        self.assertIn("处理消息时发生异常", msg_generic)

        # 2. End-to-end realtime listener thread: 402 exception + empty reply both notify user and thread keeps handling next message
        sent_replies: list[str] = []
        done_event = threading.Event()

        class FakeConnector:
            name = "feishu"

            def is_configured(self) -> bool:
                return True

            def is_ready(self) -> bool:
                return True

            def supports_realtime_listener(self) -> bool:
                return True

            def start_realtime_listener(self, on_message) -> None:
                on_message({"text": "在吗"})
                on_message({"text": "再试一次"})
                on_message({"text": "恢复了吗"})
                done_event.set()

            def send_realtime_reply(self, text: str) -> dict:
                sent_replies.append(text)
                return {"ok": True}

        class FakeChatEngine:
            def __init__(self) -> None:
                self.n = 0

            def chat(self, user_message: str, *, channel: str = "feishu", current_time: str | None = None) -> ChatResult:
                self.n += 1
                if self.n == 1:
                    raise err_402
                if self.n == 2:
                    return ChatResult(channel=channel, reply="", steps_used=1)
                return ChatResult(channel=channel, reply="已恢复，我在。", steps_used=1)

        stop_ev = threading.Event()
        t = _spawn_connector_chat_thread(
            FakeConnector(),  # type: ignore[arg-type]
            self.ws,
            cfg,
            stop_ev,
            poll_seconds=1,
            engine=FakeChatEngine(),  # type: ignore[arg-type]
        )
        self.assertTrue(done_event.wait(timeout=5.0))
        t.join(timeout=2.0)

        self.assertEqual(len(sent_replies), 3)
        self.assertIn("额度或余额不足", sent_replies[0])
        self.assertIn("未返回文字回复", sent_replies[1])
        self.assertEqual(sent_replies[2], "已恢复，我在。")

    def test_switching_from_app_to_daemon_removes_app_plist_and_v0_to_v3_combines_notes(self) -> None:
        import subprocess
        from better_me.config import Config
        from better_me.engine import WakeResult
        from better_me.scheduler import maybe_migrate_memory_format
        from better_me.service import install_app_service, install_services, plist_path_for, services_status

        fake_app = self.root / "Better Me.app"
        (fake_app / "Contents" / "MacOS").mkdir(parents=True)
        (fake_app / "Contents" / "MacOS" / "BetterMe").write_text("#!/bin/sh\n", encoding="utf-8")
        agents_dir = self.root / "agents_switch"
        agents_dir.mkdir()
        cfg = Config(provider="mock", model="mock", workspace_dir=self.ws.root)

        def fake_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
            if args and args[0] == "print":
                return subprocess.CompletedProcess(args, 0, stdout="state = running\npid = 4242\n", stderr="")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        with patch("better_me.service.platform.system", return_value="Darwin"):
            install_app_service(self.ws, project_root=self.root, app_bundle=fake_app, agents_dir=agents_dir, runner=fake_runner)
            self.assertTrue(plist_path_for("app", agents_dir).is_file())
            install_services(self.ws, cfg, project_root=self.root, agents_dir=agents_dir, runner=fake_runner)
            self.assertFalse(plist_path_for("app", agents_dir).exists())
            self.assertTrue(plist_path_for("daemon", agents_dir).is_file())
            st = services_status(self.ws, agents_dir=agents_dir, runner=fake_runner)
            self.assertTrue(any(r["service"] == "daemon" and r["installed"] for r in st))

        # Upgrading directly from v0 -> v3 must include BOTH v2 and v3 migration notes
        ws_old = Workspace(self.root / "ws_v0_to_v3")
        ws_old.init()
        ws_old.memory_migration_state_path.unlink()
        (ws_old.memory_dir / "self.md").write_text("# 关于我\n\n旧内容\n", encoding="utf-8")
        captured: list[str] = []

        class _CapEng:
            def wake(self, *, trigger: str, current_time: str, extra_instruction: str = "", non_blocking_lock: bool = True):
                captured.append(extra_instruction)
                return WakeResult(trigger=trigger, summary="ok", steps_used=1, snapshot={"commit": "m3"})

        res = maybe_migrate_memory_format(
            ws_old,
            _CapEng(),  # type: ignore[arg-type]
            target_version=3,
            migration_notes={2: "NOTE_V2_REORG", 3: "NOTE_V3_WECHAT"},
        )
        self.assertEqual(res["action"], "migrated")
        self.assertIn("NOTE_V2_REORG", captured[0])
        self.assertIn("NOTE_V3_WECHAT", captured[0])

    def test_drain_preemption_402_dedup_pause_alert_and_bootstrap_completion_notify(self) -> None:
        from typing import Any
        from better_me.engine import WakeResult
        from better_me.ingest import ingest_text
        from better_me.llm import LLMError

        ws = Workspace(self.root / "ws_priority_alert")
        ws.init()
        b1, _ = ingest_text(
            ws, "历史1", source="feishu:im", actor="other", title="b1",
            timestamp="2026-12-28T10:00:00+08:00", tags=["bootstrap"],
        )
        b2, _ = ingest_text(
            ws, "历史2", source="feishu:im", actor="other", title="b2",
            timestamp="2026-12-29T10:00:00+08:00", tags=["bootstrap"],
        )
        ws.record_bootstrap_started(days=110, sources=["feishu"], queued_count=2)

        dm_messages: list[str] = []

        class _FakeFeishuConn:
            name = "feishu"
            supports_interactive_chat = True

            def is_ready(self) -> bool:
                return True

            def send_realtime_reply(self, text: str) -> None:
                dm_messages.append(text)

        conns = [_FakeFeishuConn()]
        cfg = Config(provider="openai_compat", model="test-model", workspace_dir=ws.root)

        # 1. Simulate HTTP 402 balance depleted twice -> sends ONLY ONE deduplicated alert & sets retry backoff (not permanent stall)
        class _Fail402Engine:
            def wake(self, *, trigger: str, current_time: str, non_blocking_lock: bool = True):
                raise LLMError("LLM HTTP 402: insufficient balance", status_code=402)

        err_state: dict[str, Any] = {"consecutive": 0, "next_retry_mono": 0.0}
        did1, stalled1 = _drain_pending_digest(
            ws,
            _Fail402Engine(),  # type: ignore[arg-type]
            config=cfg,
            connectors=conns,  # type: ignore[arg-type]
            error_state=err_state,
        )
        self.assertFalse(did1)
        self.assertEqual(stalled1, ())
        self.assertEqual(err_state["consecutive"], 1)
        self.assertGreater(err_state["next_retry_mono"], 0.0)
        self.assertEqual(len(dm_messages), 1)
        self.assertIn("余额不足", dm_messages[0])
        self.assertIn("0/2", dm_messages[0])
        st_paused = ws.get_digest_status()
        self.assertTrue(st_paused["paused"])
        self.assertEqual(st_paused["paused_code"], "http_402")

        # Second 402 must NOT spam a duplicate alert
        _drain_pending_digest(
            ws,
            _Fail402Engine(),  # type: ignore[arg-type]
            config=cfg,
            connectors=conns,  # type: ignore[arg-type]
            error_state=err_state,
        )
        self.assertEqual(len(dm_messages), 1)

        # 2. After top-up, engine succeeds & yields after batch 1 when should_yield=True (preemption for sync!)
        calls: list[str] = []

        class _StepEngine:
            def wake(self, *, trigger: str, current_time: str, non_blocking_lock: bool = True):
                calls.append(trigger)
                items = ws.list_inbox()
                if items:
                    ws.archive_inbox_file(items[0].relative_to(ws.root).as_posix())
                ws.sync_digest_progress()
                return WakeResult(
                    trigger=trigger,
                    summary="ok",
                    steps_used=1,
                    remaining_inbox_count=len(ws.list_inbox()),
                    snapshot={"commit": "ok1"},
                )

        # Yield after 1st batch so periodic sync can preempt
        did2, _ = _drain_pending_digest(
            ws,
            _StepEngine(),  # type: ignore[arg-type]
            should_yield=lambda: True,
            config=cfg,
            connectors=conns,  # type: ignore[arg-type]
            error_state=err_state,
        )
        self.assertTrue(did2)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0], "bootstrap_digest")
        self.assertEqual(len(ws.list_inbox()), 1)
        self.assertFalse(ws.get_digest_status()["paused"])
        self.assertEqual(err_state["consecutive"], 0)
        # Not yet complete -> no completion DM yet
        self.assertEqual(len(dm_messages), 1)

        # 3. Drain remaining bootstrap item -> emits real one-time completion notification!
        did3, _ = _drain_pending_digest(
            ws,
            _StepEngine(),  # type: ignore[arg-type]
            config=cfg,
            connectors=conns,  # type: ignore[arg-type]
            error_state=err_state,
        )
        self.assertTrue(did3)
        self.assertEqual(len(ws.list_inbox()), 0)
        self.assertEqual(len(dm_messages), 2)
        self.assertIn("历史冷启动消化完成", dm_messages[1])
        self.assertIn("110 天", dm_messages[1])
        self.assertIn("2 批", dm_messages[1])


if __name__ == "__main__":
    unittest.main()
