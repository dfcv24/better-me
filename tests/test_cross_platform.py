"""Tests for cross-platform Brain features: Linux systemd --user, RapidOCR fallback, voice IM isolation, and tool gating."""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from better_me.config import Config
from better_me.engine import BetterMeEngine
from better_me.ingest import ingest_text
from better_me.ocr import ocr_image_bytes
from better_me.service import (
    build_service_plist,
    build_systemd_unit,
    install_services,
    parse_systemctl_show,
    restart_services,
    services_status,
    uninstall_services,
)
from better_me.tools import TOOL_DEFINITIONS
from better_me.voice import sample_user_messages
from better_me.workspace import Workspace


class TestLinuxSystemdService(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.project_root = self.root / "repo"
        (self.project_root / "src").mkdir(parents=True)
        self.ws = Workspace(self.root / "ws")
        self.ws.init()
        self.units_dir = self.root / "systemd_user"
        self.cfg = Config(provider="mock", model="mock-v1", workspace_dir=self.ws.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_build_systemd_unit_and_parse_systemctl(self) -> None:
        unit = build_systemd_unit(
            "brain",
            project_root=self.project_root,
            workspace=self.ws,
            python_exe="/usr/bin/python3.12",
            uv_path="",
            brain_host="100.64.0.10",
            brain_port=8790,
        )
        self.assertIn("ExecStart=/usr/bin/python3.12 -m better_me.cli brain --host 100.64.0.10 --port 8790", unit)
        self.assertIn("Restart=always", unit)
        self.assertIn("WantedBy=default.target", unit)

        parsed = parse_systemctl_show("ActiveState=active\nMainPID=9912\n")
        self.assertTrue(parsed["running"])
        self.assertEqual(parsed["pid"], 9912)
        self.assertEqual(parsed["state"], "active")

        stopped = parse_systemctl_show("ActiveState=inactive\nMainPID=0\n")
        self.assertFalse(stopped["running"])
        self.assertIsNone(stopped["pid"])

    def test_linux_systemd_lifecycle_with_mock_systemctl(self) -> None:
        calls: list[list[str]] = []

        def fake_systemctl(args: list[str]) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            if args and args[0] == "show":
                return subprocess.CompletedProcess(args, 0, stdout="ActiveState=active\nMainPID=4242\n", stderr="")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        with (
            patch("better_me.service.platform.system", return_value="Linux"),
            patch("better_me.service._check_systemd_linger_hint", return_value=""),
        ):
            inst = install_services(
                self.ws,
                self.cfg,
                project_root=self.project_root,
                target="brain",
                agents_dir=self.units_dir,
                runner=fake_systemctl,
            )
            self.assertEqual(len(inst), 1)
            self.assertTrue(inst[0]["ok"])
            self.assertEqual(inst[0]["label"], "better-me-brain.service")
            self.assertTrue((self.units_dir / "better-me-brain.service").is_file())

            st = services_status(self.ws, target="all", agents_dir=self.units_dir, runner=fake_systemctl)
            self.assertEqual(len(st), 1)
            self.assertTrue(st[0]["running"])
            self.assertEqual(st[0]["pid"], 4242)

            rst = restart_services(target="all", agents_dir=self.units_dir, runner=fake_systemctl)
            self.assertTrue(rst[0]["ok"])

            un = uninstall_services(target="all", agents_dir=self.units_dir, runner=fake_systemctl)
            self.assertTrue(un[0]["removed"])
            self.assertFalse((self.units_dir / "better-me-brain.service").is_file())

    def test_macos_brain_plist_generation(self) -> None:
        plist = build_service_plist(
            "brain",
            project_root=self.project_root,
            workspace=self.ws,
            python_exe="/opt/python3.12",
            uv_path="",
            brain_host="127.0.0.1",
            brain_port=8790,
        )
        self.assertEqual(plist["Label"], "com.better-me.brain")
        self.assertIn("brain", plist["ProgramArguments"])
        self.assertIn("8790", plist["ProgramArguments"])


class TestLinuxOCRAndVoiceIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Workspace(Path(self._tmp.name) / "ws")
        self.ws.init()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_linux_ocr_uses_rapidocr_when_available_and_degrades_cleanly(self) -> None:
        def fake_engine(_path: str):
            return [([[0, 0]], "报错：连接超时", 0.99), ([[0, 10]], "HTTP 502", 0.98)], 0.1

        with (
            patch("better_me.ocr.platform.system", return_value="Linux"),
            patch("better_me.ocr._get_rapid_ocr_engine", return_value=fake_engine),
        ):
            txt = ocr_image_bytes(b"\x89PNGfake", cache_dir=self.ws.root / ".state")
            self.assertEqual(txt, "报错：连接超时 | HTTP 502")

        with (
            patch("better_me.ocr.platform.system", return_value="Linux"),
            patch("better_me.ocr._get_rapid_ocr_engine", return_value=None),
        ):
            txt = ocr_image_bytes(b"\x89PNGfake", cache_dir=self.ws.root / ".state")
            self.assertEqual(txt, "")

    def test_voice_sampler_excludes_agent_and_git_sources(self) -> None:
        # Ingest coding agent logs and git activity with "- [10:00] **我**: ..." lines
        ingest_text(
            self.ws,
            "# Antigravity 会话\n\n- [10:00] **我**: 请重构一下这个模块的异步锁，把单测补全。\n- [10:01] Antigravity: 好的。",
            source="agent:antigravity",
            actor="user",
            title="agent-antigravity-refactor",
            direct_archive=True,
        )
        ingest_text(
            self.ws,
            "# Git Commit\n\n- [10:05] **我**: feat: add brain_api",
            source="git:better-me",
            actor="user",
            title="git-commit",
            direct_archive=True,
        )
        # Ingest genuine WeChat IM conversation
        ingest_text(
            self.ws,
            "# wechat 私聊：老王\n\n- chat_id: `wxid_wang`\n\n- [11:00] 老王: 明天午饭约吗\n- [11:01] **我**: 行 12点老地方",
            source="wechat:p2p",
            actor="user",
            title="wechat-p2p-老王",
            direct_archive=True,
        )

        res = sample_user_messages(self.ws, target="老王", is_local_model=True)
        self.assertTrue(res["ok"])
        sources = {s["source"] for s in res["samples"]}
        self.assertIn("wechat:p2p", sources)
        self.assertNotIn("agent:antigravity", sources)
        self.assertNotIn("git:better-me", sources)

        # Even with no target filter and only agent/git logs in a fresh workspace, sampler must NOT learn coding prompts
        ws2 = Workspace(Path(self._tmp.name) / "ws2")
        ws2.init()
        ingest_text(
            ws2,
            "- [10:00] **我**: 修复单元测试，不要改接口签名。",
            source="agent:codex",
            actor="user",
            title="codex-session",
            direct_archive=True,
        )
        res2 = sample_user_messages(ws2, is_local_model=True)
        self.assertEqual(res2["samples"], [])

    def test_engine_hides_local_wechat_tools_when_wechat_disabled(self) -> None:
        cfg_no_wx = Config(provider="mock", model="mock-v1", workspace_dir=self.ws.root, wechat_enabled=False)
        eng_no_wx = BetterMeEngine(self.ws, cfg_no_wx)
        filtered = {t["name"] for t in eng_no_wx._filter_available_tools(TOOL_DEFINITIONS)}
        self.assertNotIn("search_wechat_messages", filtered)
        self.assertNotIn("read_wechat_session", filtered)
        self.assertIn("search_workspace", filtered)

        cfg_wx = Config(provider="mock", model="mock-v1", workspace_dir=self.ws.root, wechat_enabled=True)
        eng_wx = BetterMeEngine(self.ws, cfg_wx)
        full_set = {t["name"] for t in eng_wx._filter_available_tools(TOOL_DEFINITIONS)}
        self.assertIn("search_wechat_messages", full_set)
        self.assertIn("read_wechat_session", full_set)


if __name__ == "__main__":
    unittest.main()
