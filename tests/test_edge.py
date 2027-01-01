"""Comprehensive tests for Better Me Edge collectors, offline SQLite queue, privacy guard, and E2E Brain loop."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from better_me.brain_api import BrainAPIServer, BrainAPIService
from better_me.config import Config
from better_me.people import PeopleGraph
from better_me.scheduler import deliver_due_outbox
from better_me.workspace import Workspace
from better_me_edge.client import BrainClient, InsecureBrainURLError
from better_me_edge.collectors.agent_logs import AgentLogsCollector
from better_me_edge.collectors.git_docs import GitDocsCollector
from better_me_edge.collectors.wechat_macos import WeChatEdgeCollector, WeChatMacOSEdgeCollector
from better_me_edge.config import EdgeConfig
from better_me_edge.queue import EdgeStore
from better_me_edge.runner import EdgeRunner


class TestEdgeFoundationAndCollectors(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.edge_home = self.root / "edge_home"
        self.cfg = EdgeConfig.load(self.edge_home)
        self.cfg.agent_idle_flush_seconds = 480
        self.store = EdgeStore(self.cfg.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_refuses_plaintext_http_to_public_host(self) -> None:
        self.cfg.brain_url = "http://8.8.8.8:8790"
        client = BrainClient(self.cfg)
        with self.assertRaises(InsecureBrainURLError):
            client.pair(brain_url="http://8.8.8.8:8790", pair_code="1234-ABCD")

    def test_offline_queue_retry_backoff_and_dead_letter(self) -> None:
        self.assertTrue(self.store.enqueue("/v1/ingest/events", {"a": 1}, event_key="k1"))
        self.assertFalse(self.store.enqueue("/v1/ingest/events", {"a": 1}, event_key="k1"))
        due = self.store.due_items(now_ts=1000.0)
        self.assertEqual(len(due), 1)

        delay = self.store.mark_retry(due[0].id, "connection refused", now_ts=1000.0)
        self.assertEqual(delay, 5)
        self.assertEqual(self.store.due_items(now_ts=1002.0), [])
        self.assertEqual(len(self.store.due_items(now_ts=1006.0)), 1)

        self.store.mark_dead_letter(due[0].id, "HTTP 400 malformed")
        stats = self.store.queue_stats()
        self.assertEqual(stats["pending"], 0)
        self.assertEqual(stats["dead_letter"], 1)

    def test_agent_logs_collector_denoise_lid_close_safety_and_project_policies(self) -> None:
        ag_root = self.root / "antigravity"
        codex_root = self.root / "codex"
        claude_root = self.root / "claude"

        proj_normal = self.root / "proj_normal"
        proj_local = self.root / "proj_secret"
        proj_ignore = self.root / "proj_ignore"
        for p in (proj_normal, proj_local, proj_ignore):
            (p / ".git").mkdir(parents=True)

        self.cfg.upsert_project_rule(proj_normal, policy="normal")
        self.cfg.upsert_project_rule(proj_local, policy="local_only")
        self.cfg.upsert_project_rule(proj_ignore, policy="ignore")

        # 1. Antigravity transcript (normal project + secret to redact + GENERIC noise + thinking)
        ag_file = ag_root / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
        ag_file.parent.mkdir(parents=True)
        ag_lines = [
            {
                "type": "USER_INPUT",
                "created_at": "2026-12-31T10:00:00+08:00",
                "content": "<USER_REQUEST>\n我们决定彻底拆分 Brain 和 Edge，不要混用。临时测试 key 是 sk-proj-AbCdEfGhIjKlMnOpQrStUv12345\n</USER_REQUEST>",
            },
            {
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-31T10:00:05+08:00",
                "thinking": "SUPER_SECRET_INTERNAL_THINKING_SHOULD_BE_DROPPED",
                "content": "好的，已按彻底分离方案更新架构文档。",
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": str(proj_normal / "docs" / "arch.md")}},
                ],
            },
            {
                "type": "GENERIC",
                "created_at": "2026-12-31T10:00:06+08:00",
                "content": "HUGE_READ_FILE_DUMP_NOISE_999999",
            },
        ]
        ag_file.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in ag_lines) + "\n", encoding="utf-8")

        # 2. Codex transcript (local_only project)
        codex_file = codex_root / "2026" / "12" / "31" / "sess-local.jsonl"
        codex_file.parent.mkdir(parents=True)
        codex_lines = [
            {"type": "session_meta", "payload": {"id": "sess-local", "cwd": str(proj_local)}},
            {
                "type": "response_item",
                "timestamp": "2026-12-31T10:10:00+08:00",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "优化加密模块"}]},
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-31T10:10:05+08:00",
                "payload": {"type": "function_call_output", "output": "RAW_TERMINAL_WALL_NOISE"},
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-31T10:10:10+08:00",
                "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "已改为 AES-GCM。"}]},
            },
        ]
        codex_file.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in codex_lines) + "\n", encoding="utf-8")

        # 3. Claude Code transcript (ignore project)
        claude_file = claude_root / "proj-ign" / "sess-ign.jsonl"
        claude_file.parent.mkdir(parents=True)
        claude_lines = [
            {
                "type": "user",
                "timestamp": "2026-12-31T10:20:00+08:00",
                "cwd": str(proj_ignore),
                "message": {"content": [{"type": "text", "text": "高度机密客户项目内容，绝不能离开本机"}]},
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-31T10:20:05+08:00",
                "cwd": str(proj_ignore),
                "message": {"content": [{"type": "text", "text": "收到"}]},
            },
        ]
        claude_file.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in claude_lines) + "\n", encoding="utf-8")

        now_ts = time.time()
        collector = AgentLogsCollector(
            self.cfg,
            self.store,
            antigravity_root=ag_root,
            codex_root=codex_root,
            claude_root=claude_root,
        )

        # First collect right away: within 8m idle window -> drafts persisted in SQLite, 0 flushed yet, cursor not advanced!
        r1 = collector.collect(now_ts=now_ts, flush_all=False)
        self.assertEqual(r1["flushed_events"], 0)
        self.assertEqual(self.store.queue_stats()["active_drafts"], 3)
        _, committed_off, _ = self.store.get_file_cursor(str(ag_file.resolve()))
        self.assertEqual(committed_off, 0)  # Lid-close safe: cursor stays at 0 until committed to outbox!

        # Simulate lid-close & process restart with brand new EdgeStore + Collector after 10 minutes
        restarted_store = EdgeStore(self.cfg.db_path)
        restarted_collector = AgentLogsCollector(
            self.cfg,
            restarted_store,
            antigravity_root=ag_root,
            codex_root=codex_root,
            claude_root=claude_root,
        )
        r2 = restarted_collector.collect(now_ts=now_ts + 600.0, flush_all=False)
        self.assertEqual(r2["flushed_events"], 2)  # normal + local_only flushed; ignore discarded!
        self.assertEqual(r2["ignored_drafts"], 1)
        self.assertEqual(restarted_store.queue_stats()["active_drafts"], 0)

        queued = restarted_store.due_items(limit=10)
        self.assertEqual(len(queued), 2)
        by_src = {q.payload["events"][0]["source"]: q.payload["events"][0] for q in queued}
        self.assertIn("agent:antigravity", by_src)
        self.assertIn("agent:codex", by_src)
        self.assertNotIn("agent:claude_code", by_src)

        ag_evt = by_src["agent:antigravity"]
        self.assertEqual(ag_evt["sensitivity"], "normal")
        self.assertIn("[REDACTED_API_KEY]", ag_evt["content"])
        self.assertNotIn("sk-proj-AbCdEfGhIjKlMnOpQrStUv12345", ag_evt["content"])
        self.assertNotIn("SUPER_SECRET_INTERNAL_THINKING_SHOULD_BE_DROPPED", ag_evt["content"])
        self.assertNotIn("HUGE_READ_FILE_DUMP_NOISE_999999", ag_evt["content"])
        self.assertIn("edit_file(arch.md)", ag_evt["content"])

        codex_evt = by_src["agent:codex"]
        self.assertEqual(codex_evt["sensitivity"], "local_only")
        self.assertNotIn("RAW_TERMINAL_WALL_NOISE", codex_evt["content"])

    def test_agent_logs_collector_skips_antigravity_subagent_sessions_but_keeps_main_continuations(self) -> None:
        ag_root = self.root / "antigravity_sub"
        sub_file = ag_root / "conv-subagent" / ".system_generated" / "logs" / "transcript.jsonl"
        main_file = ag_root / "conv-main" / ".system_generated" / "logs" / "transcript.jsonl"
        sub_file.parent.mkdir(parents=True)
        main_file.parent.mkdir(parents=True)

        # Subagent transcript: SYSTEM_MESSAGE + PLANNER_RESPONSE only (no USER_INPUT)
        sub_lines = [
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM",
                "created_at": "2026-12-31T11:00:00+08:00",
                "content": "Subagent task prompt from parent agent",
            },
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "created_at": "2026-12-31T11:00:05+08:00",
                "content": "子代理内部调研结论，不应作为独立用户会话上报。",
            },
        ]
        sub_file.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in sub_lines) + "\n", encoding="utf-8")

        # Main conversation transcript: starts with USER_EXPLICIT
        main_lines = [
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": "2026-12-31T11:01:00+08:00",
                "content": "<USER_REQUEST>\n帮我过滤掉反重力子代理日志\n</USER_REQUEST>",
            },
            {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "created_at": "2026-12-31T11:01:05+08:00",
                "content": "好的，开始处理。",
            },
        ]
        main_file.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in main_lines) + "\n", encoding="utf-8")

        collector = AgentLogsCollector(
            self.cfg,
            self.store,
            antigravity_root=ag_root,
            codex_root=self.root / "empty_codex",
            claude_root=self.root / "empty_claude",
        )
        now_ts = time.time()
        res1 = collector.collect(now_ts=now_ts, flush_all=True)
        self.assertEqual(res1["flushed_events"], 1)
        self.assertEqual(self.store.queue_stats()["active_drafts"], 0)
        # Subagent file cursor advances to EOF with zero queued events
        _, sub_off, _ = self.store.get_file_cursor(str(sub_file.resolve()))
        self.assertEqual(sub_off, sub_file.stat().st_size)

        items = self.store.due_items(limit=10)
        self.assertEqual(len(items), 1)
        evt = items[0].payload["events"][0]
        self.assertIn("帮我过滤掉反重力子代理日志", evt["content"])
        self.assertNotIn("子代理内部调研结论", evt["content"])

        # Appending a follow-up PLANNER_RESPONSE to the main conversation still collects cleanly
        with main_file.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "source": "MODEL",
                        "created_at": "2026-12-31T11:05:00+08:00",
                        "content": "已完成过滤并通过全套单测。",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        res2 = collector.collect(now_ts=now_ts + 600.0, flush_all=True)
        self.assertEqual(res2["flushed_events"], 1)
        all_items = self.store.due_items(limit=10)
        self.assertEqual(len(all_items), 2)
        self.assertIn("已完成过滤并通过全套单测。", all_items[1].payload["events"][0]["content"])

    def test_git_docs_collector_whitelist_no_source_body(self) -> None:
        repo = self.root / "demo_repo"
        repo.mkdir()

        def _git(*args: str) -> None:
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)

        _git("init")
        _git("config", "user.name", "Alex")
        _git("config", "user.email", "alex@example.com")
        (repo / "src").mkdir()
        (repo / "docs").mkdir()
        (repo / "src" / "app.py").write_text("SECRET_SOURCE_CODE_LINE_1 = 42\n", encoding="utf-8")
        (repo / "docs" / "plan.md").write_text("# Plan\nInitial version\n", encoding="utf-8")
        _git("add", ".")
        _git("commit", "-m", "init repo")

        self.cfg.upsert_project_rule(repo, policy="normal", git_watch=True)
        col = GitDocsCollector(self.cfg, self.store)

        # First scan establishes baseline (0 flood)
        r0 = col.collect()
        self.assertEqual(r0["repos_checked"], 1)
        self.assertEqual(r0["events_enqueued"], 0)

        # Make a new commit touching both source code and docs
        (repo / "src" / "app.py").write_text("SECRET_SOURCE_CODE_LINE_2 = 'DO_NOT_UPLOAD_SRC'\n", encoding="utf-8")
        (repo / "docs" / "plan.md").write_text(
            "# Plan\nDecided on Brain + Edge architecture.\n", encoding="utf-8"
        )
        _git("add", ".")
        _git("commit", "-m", "docs: finalize Brain + Edge spec")

        r1 = col.collect()
        self.assertEqual(r1["events_enqueued"], 1)
        items = self.store.due_items(limit=5)
        self.assertEqual(len(items), 1)
        evt = items[0].payload["events"][0]
        self.assertEqual(evt["source"], "git:demo_repo")
        self.assertIn("finalize Brain + Edge spec", evt["content"])
        self.assertIn("Decided on Brain + Edge architecture.", evt["content"])
        # Source file body must NEVER be uploaded
        self.assertNotIn("DO_NOT_UPLOAD_SRC", evt["content"])

    def test_wechat_macos_edge_collector_with_mock_chatvault(self) -> None:
        self.cfg.enable_wechat = True
        now_ep = int(datetime.now(timezone.utc).timestamp())

        def fake_runner(args: list[str], _timeout: int) -> tuple[int, str, str]:
            if "info" in args:
                return 0, "Active WXID: wxid_owner_2c75\nKeys File: /tmp/keys.json (exists: True)\n", ""
            if "sync" in args:
                return 0, "synced ok", ""
            if "sessions" in args:
                return (
                    0,
                    json.dumps(
                        [
                            {"username": "wxid_bob", "nickname": "Bob", "remark": "Bob-CTO", "is_group": False},
                            {"username": "grp1@chatroom", "display_name": "产品群", "is_group": True, "member_count": 6},
                        ],
                        ensure_ascii=False,
                    ),
                    "",
                )
            if "messages" in args and "wxid_bob" in args:
                return (
                    0,
                    json.dumps(
                        [
                            {
                                "server_id": "5501",
                                "create_time": now_ep - 60,
                                "sender": "wxid_bob",
                                "sender_name": "Bob",
                                "content": "发你数据库地址 postgres://admin:secret123@db.local:5432/prod",
                            },
                            {
                                "server_id": "5502",
                                "create_time": now_ep - 30,
                                "sender": "wxid_owner",
                                "is_sender": True,
                                "content": "收到，我来核对",
                            },
                        ],
                        ensure_ascii=False,
                    ),
                    "",
                )
            return 0, "[]", ""

        wx = WeChatMacOSEdgeCollector(self.cfg, self.store, cmd_runner=fake_runner)
        ident = wx.detect_self_identity()
        self.assertIsNotNone(ident)
        self.assertEqual(ident["external_id"], "wxid_owner")

        res = wx.collect(lookback_hours=24)
        self.assertTrue(res["ok"])
        self.assertEqual(res["batches_enqueued"], 1)
        self.assertEqual(res["messages_enqueued"], 2)

        queued = self.store.due_items(limit=10)
        endpoints = {q.endpoint for q in queued}
        self.assertIn("/v1/ingest/chat_batch", endpoints)
        self.assertIn("/v1/ingest/contacts", endpoints)
        chat_q = next(q for q in queued if q.endpoint == "/v1/ingest/chat_batch")
        msgs = chat_q.payload["days"][0]["messages"]
        self.assertIn("[REDACTED_CONN_URI]", msgs[0]["text"])
        self.assertNotIn("secret123", msgs[0]["text"])
        self.assertTrue(msgs[1]["is_self"])

    def test_wechat_windows_4x_edge_collector_crlf_and_exe_discovery(self) -> None:
        win_cfg = EdgeConfig.load(self.root / "edge_win")
        win_cfg.platform_name = "windows"
        win_cfg.enable_wechat = True
        self.assertIn("wechat", win_cfg.enabled_capabilities())

        fake_bin_dir = self.root / "fake_home" / ".local" / "bin"
        fake_bin_dir.mkdir(parents=True)
        fake_exe = fake_bin_dir / "chatvault-mcp.exe"
        fake_exe.write_text("", encoding="utf-8")

        def win_runner(args: list[str], _timeout: int) -> tuple[int, str, str]:
            if "info" in args:
                return (
                    0,
                    "Active WXID: wxid_win_a1b2\r\nKeys File: C:\\Users\\Alex\\.chatvault\\keys.json (exists: True)\r\n",
                    "",
                )
            if "sync" in args:
                return 0, "ok\r\n", ""
            if "timeline" in args:
                return (
                    0,
                    json.dumps(
                        {
                            "messages": [
                                {
                                    "server_id": "9901",
                                    "create_time": int(datetime.now(timezone.utc).timestamp()) - 30,
                                    "session": "wxid_alice",
                                    "session_display_name": "Alice",
                                    "sender_wxid": "wxid_alice",
                                    "sender_name": "Alice",
                                    "content": "Windows 微信 4.x 测试消息",
                                }
                            ],
                            "has_more": False,
                        },
                        ensure_ascii=False,
                    ),
                    "",
                )
            if "crm" in args:
                return 0, json.dumps({"contacts": [{"username": "wxid_alice", "display_name": "Alice", "remark": "产品"}]}, ensure_ascii=False), ""
            return 0, "{}", ""

        wx = WeChatEdgeCollector(win_cfg, self.store, cmd_runner=win_runner)
        with (
            patch("better_me_edge.collectors.wechat_macos.platform.system", return_value="Windows"),
            patch("better_me_edge.collectors.wechat_macos.shutil.which", return_value=None),
            patch("better_me_edge.collectors.wechat_macos.Path.home", return_value=self.root / "fake_home"),
        ):
            self.assertTrue(wx.is_supported_platform())
            self.assertEqual(wx.resolve_binary(), str(fake_exe))
            st = wx.status()
            self.assertTrue(st["ready"])
            self.assertEqual(st["active_wxid"], "wxid_win")
            res = wx.collect(lookback_hours=24)
            self.assertTrue(res["ok"])
            self.assertEqual(res["messages_enqueued"], 1)


class TestEndToEndEdgeToBrainLoop(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = Workspace(self.root / "brain_ws")
        self.ws.init()
        self.brain_cfg = Config(
            provider="mock",
            model="mock-v1",
            workspace_dir=self.ws.root,
            notify_policy="edge_then_fallback",
            edge_fallback_minutes=5,
        )
        self.brain_wakes = 0
        self.brain_svc = BrainAPIService(
            self.ws,
            self.brain_cfg,
            on_wakeup=lambda: setattr(self, "brain_wakes", self.brain_wakes + 1),
        )
        self.server = BrainAPIServer(self.brain_svc, host="127.0.0.1", port=0, sse_heartbeat_sec=0.2)
        host, port = self.server.start()
        self.brain_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.server.stop()
        self._tmp.cleanup()

    def test_full_edge_to_brain_pair_collect_push_and_feedback_loop(self) -> None:
        # 1. Brain generates one-time pairing URI; Edge pairs cleanly
        pair_info = self.brain_svc.registry.create_pair_code(ttl_seconds=300, brain_url=self.brain_url)
        edge_cfg = EdgeConfig.load(self.root / "edge_home")
        edge_cfg.enable_wechat = False
        edge_cfg.agent_idle_flush_seconds = 5

        ag_root = self.root / "ag_brain"
        ag_file = ag_root / "conv-e2e" / ".system_generated" / "logs" / "transcript.jsonl"
        ag_file.parent.mkdir(parents=True)
        ag_file.write_text(
            json.dumps({"type": "USER_INPUT", "created_at": "2026-12-31T14:00:00+08:00", "content": "确认开源协议定为 MIT"}, ensure_ascii=False)
            + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-12-31T14:00:02+08:00", "content": "已记录 MIT 协议决策。"}, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )

        notified: list[tuple[str, str]] = []
        store = EdgeStore(edge_cfg.db_path)
        ag_col = AgentLogsCollector(edge_cfg, store, antigravity_root=ag_root, codex_root=self.root / "none1", claude_root=self.root / "none2")
        runner = EdgeRunner(
            edge_cfg,
            store=store,
            agent_collector=ag_col,
            notifier=lambda title, body: notified.append((title, body)) or True,
        )

        pair_res = runner.client.pair_from_uri(
            pair_info["pairing_uri"],
            self_identities=[{"channel": "wechat", "external_id": "wxid_e2e", "display_name": "Alex"}],
        )
        self.assertTrue(pair_res["device_token"].startswith("bme_live_"))

        # 2. Edge collects Antigravity session & flushes to Brain
        sync_res = runner.sync_once(flush_agents=True)
        self.assertEqual(sync_res["flushed"]["sent"], 1)
        self.assertEqual(sync_res["flushed"]["queue"]["pending"], 0)
        self.assertGreaterEqual(self.brain_wakes, 1)
        self.assertEqual(len(self.ws.list_inbox()), 1)

        # 3. Edge subscribes to Brain SSE stream -> Brain delivers due outbox push -> Edge receives native notification
        stop_ev = threading.Event()
        got_push = threading.Event()

        def _on_sse(_eid: str, ename: str, _data: dict) -> None:
            if ename == "outbox_push":
                got_push.set()

        t = runner.start_notification_thread(stop_ev, on_event=_on_sse)
        self.assertIsNotNone(t)
        for _ in range(40):
            if edge_cfg.device_id in self.brain_svc.broker.active_device_ids():
                break
            time.sleep(0.05)
        self.assertIn(edge_cfg.device_id, self.brain_svc.broker.active_device_ids())

        outbox_item = self.ws.create_outbox_item(
            kind="decision",
            title="MIT 开源发布前检查",
            body="请确认 README 与 LICENSE 已对齐。",
            urgency="high",
            delivery_mode="push",
        )
        delivered = deliver_due_outbox(self.ws, self.brain_cfg, notification_router=self.brain_svc.router)
        self.assertEqual(len(delivered), 1)
        self.assertTrue(got_push.wait(timeout=3.0))
        self.assertEqual(len(notified), 1)
        self.assertEqual(notified[0][0], "MIT 开源发布前检查")

        # 4. Edge sends feedback & quick chat back to Brain
        fb_res = runner.client.send_outbox_feedback(outbox_item.id, action="accept", note="确认发布")
        self.assertEqual(fb_res["status"], "resolved")
        chat_res = runner.client.chat("刚推进了什么？")
        self.assertTrue(len(chat_res["reply"]) > 0)

        # 5. Edge doctor reports green across the board
        doc = runner.doctor()
        self.assertEqual(doc["overall"], "green")
        self.assertEqual(doc["checks"]["brain"]["status"], "green")
        self.assertEqual(doc["checks"]["queue"]["pending"], 0)

        stop_ev.set()
        if t is not None:
            t.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
