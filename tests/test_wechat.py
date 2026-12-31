"""Unit tests for the read-only local WeChat connector (backed by chatvault-mcp CLI)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from better_me.config import Config
from better_me.connectors.registry import build_connectors
from better_me.connectors.wechat import WeChatConnector
from better_me.ingest import parse_frontmatter
from better_me.tools import ToolExecutor
from better_me.workspace import OutboxItem, Workspace


_SAMPLE_INFO_OUTPUT = """============================================================
chatvault-mcp Configuration & Discovery
============================================================
Active WXID:       wxid_self_001
DB Storage Dir:    /tmp/fake_wechat/db_storage
Decrypted Dir:     /tmp/fake_wechat/decrypted
Keys File:         /tmp/fake_wechat/keys.json (exists: True)
SQLCipher Binary:  None (using pure-Python)
API Endpoint:      http://127.0.0.1:8300
"""


class WeChatConnectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = Workspace(self.root / "ws")
        self.ws.init()
        self.fake_bin = self.root / "fake-chatvault-mcp"
        self.fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.cfg = Config(
            provider="mock",
            model="mock",
            is_local_model=False,
            workspace_dir=self.ws.root,
            wechat_enabled=True,
            wechat_chatvault_bin=str(self.fake_bin),
            wechat_sync_lookback_hours=24,
            wechat_sensitivity="normal",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_disabled_by_default_in_config_and_registry(self) -> None:
        default_cfg = Config(workspace_dir=self.ws.root)
        self.assertFalse(default_cfg.wechat_enabled)
        connectors = build_connectors(self.ws, default_cfg)
        names = [c.name for c in connectors]
        self.assertIn("feishu", names)
        self.assertIn("wechat", names)
        wx = [c for c in connectors if c.name == "wechat"][0]
        self.assertFalse(wx.is_configured())
        self.assertFalse(wx.is_ready())
        self.assertFalse(getattr(wx, "supports_interactive_chat", True))

    def test_strictly_readonly_contract(self) -> None:
        conn = WeChatConnector(self.ws, self.cfg, cmd_runner=lambda args, timeout: (0, _SAMPLE_INFO_OUTPUT, ""))
        self.assertFalse(conn.supports_realtime_listener())
        self.assertEqual(conn.poll_realtime_messages(), [])
        item = OutboxItem(id="ob1", kind="briefing", title="t", body="b")
        self.assertFalse(conn.deliver_outbox_item(item))
        with self.assertRaises(PermissionError):
            conn.send_realtime_reply("hello")

    def test_status_and_self_identity_fact(self) -> None:
        calls: list[list[str]] = []

        def fake_run(args: list[str], timeout: int) -> tuple[int, str, str]:
            calls.append(args)
            return 0, _SAMPLE_INFO_OUTPUT, ""

        conn = WeChatConnector(self.ws, self.cfg, cmd_runner=fake_run)
        self.assertTrue(conn.is_configured())
        self.assertTrue(conn.is_ready())
        st = conn.status()
        self.assertTrue(st["ready"])
        self.assertEqual(st["active_wxid"], "wxid_self_001")
        self.assertIn("wxid_self_001", conn.self_identity_fact())

        # Second call to self_identity_fact reads cached wxid without spawning extra CLI process
        calls_before = len(calls)
        self.assertIn("wxid_self_001", conn.self_identity_fact())
        self.assertEqual(len(calls), calls_before)

    def test_incremental_sync_pagination_grouping_provenance_and_dedup(self) -> None:
        page1 = {
            "schema": "wechat.core.v1",
            "count": 2,
            "has_more": True,
            "next_cursor": "cur_page_2",
            "messages": [
                {
                    "session": "12345@chatroom",
                    "session_display_name": "核心产品群",
                    "is_group": True,
                    "local_id": 1,
                    "server_id": 1001,
                    "type": 1,
                    "type_name": "文本",
                    "create_time": 1766887200,
                    "time": "2026-12-28 10:00:00",
                    "sender": "王总",
                    "sender_wxid": "wxid_wang",
                    "content": "周五前确认一下报价方案",
                },
                {
                    "session": "12345@chatroom",
                    "session_display_name": "核心产品群",
                    "is_group": True,
                    "local_id": 2,
                    "server_id": 1002,
                    "type": 49,
                    "type_name": "引用",
                    "create_time": 1766887260,
                    "time": "2026-12-28 10:01:00",
                    "sender": "我",
                    "sender_wxid": "wxid_self_001",
                    "content": "收到，我下午和研发对齐",
                    "reply_to_server_id": 1001,
                },
            ],
        }
        page2 = {
            "schema": "wechat.core.v1",
            "count": 2,
            "has_more": False,
            "next_cursor": None,
            "messages": [
                {
                    "session": "wxid_note_self",
                    "session_display_name": "文件传输助手",
                    "is_group": False,
                    "local_id": 10,
                    "server_id": 2001,
                    "type": 34,
                    "type_name": "语音",
                    "create_time": 1766887500,
                    "time": "2026-12-28 10:05:00",
                    "sender": "我",
                    "sender_wxid": "wxid_self_001",
                    "content": "",
                    "voice_transcript": "记得给客户发合同模板",
                    "restored_from_recall": True,
                },
            ],
        }

        def fake_run(args: list[str], timeout: int) -> tuple[int, str, str]:
            if "info" in args:
                return 0, _SAMPLE_INFO_OUTPUT, ""
            if "sync" in args:
                return 0, "Synced: 3\n", ""
            if "timeline" in args:
                if "--cursor" in args:
                    return 0, json.dumps(page2, ensure_ascii=False), ""
                return 0, json.dumps(page1, ensure_ascii=False), ""
            return 1, "", f"unexpected cmd: {args}"

        conn = WeChatConnector(self.ws, self.cfg, cmd_runner=fake_run)
        res = conn.sync_background()
        chats = res["chats"]
        self.assertTrue(chats["ok"])
        self.assertEqual(chats["messages_count"], 3)
        self.assertEqual(len(chats["files_ingested"]), 2)

        # Verify provenance & formatted content
        texts = {rel: (self.ws.root / rel).read_text(encoding="utf-8") for rel in chats["files_ingested"]}
        group_doc = next(t for t in texts.values() if "核心产品群" in t)
        self_doc = next(t for t in texts.values() if "文件传输助手" in t)

        g_meta, g_body = parse_frontmatter(group_doc)
        self.assertEqual(g_meta["source"], "wechat:im")
        self.assertEqual(g_meta["actor"], "other")  # mixed group stays actor=other
        self.assertIn("共 2 条消息，我发言 1 条", g_body)
        self.assertIn("群人数", g_body)
        self.assertIn("(回复 王总: 「周五前确认一下报价方案」)", g_body)
        self.assertIn("**我**", g_body)

        s_meta, s_body = parse_frontmatter(self_doc)
        self.assertEqual(s_meta["actor"], "user")  # all messages from self
        self.assertIn("[已撤回]", s_body)
        self.assertIn("[语音转写] 记得给客户发合同模板", s_body)

        # Second incremental sync with same messages must deduplicate cleanly (0 new)
        res2 = conn.sync_messages(sync_db=False)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["messages_count"], 0)
        self.assertEqual(res2["files_ingested"], [])

    def test_pa_search_and_read_session_tools_with_redaction_and_local_only_guard(self) -> None:
        def fake_run(args: list[str], timeout: int) -> tuple[int, str, str]:
            if "info" in args:
                return 0, _SAMPLE_INFO_OUTPUT, ""
            if "find" in args:
                return 0, json.dumps(
                    {
                        "query": "部署",
                        "chats": [
                            {
                                "session": "wxid_dev",
                                "session_display_name": "张工",
                                "time": "2026-12-28 09:30:00",
                                "sender": "张工",
                                "content": "测试环境 token 是 sk-ant-api03-1234567890abcdef1234567890",
                                "server_id": 999,
                            }
                        ],
                        "favorites": [{"title": "部署清单", "summary": "步骤 1-3", "from_user": "张工"}],
                    },
                    ensure_ascii=False,
                ), ""
            if "resolve" in args:
                return 0, json.dumps({"candidates": [{"username": "wxid_dev", "display_name": "张工"}]}, ensure_ascii=False), ""
            if "context" in args:
                return 0, json.dumps(
                    {
                        "messages": [
                            {
                                "session": "wxid_dev",
                                "session_display_name": "张工",
                                "local_id": 1,
                                "server_id": 999,
                                "type": 1,
                                "type_name": "文本",
                                "create_time": 1766885400,
                                "time": "2026-12-28 09:30:00",
                                "sender": "张工",
                                "sender_wxid": "wxid_dev",
                                "content": "postgres://admin:supersecret@db.internal:5432/prod",
                            }
                        ]
                    },
                    ensure_ascii=False,
                ), ""
            return 1, "", "unexpected"

        conn = WeChatConnector(self.ws, self.cfg, cmd_runner=fake_run)
        search_res = conn.search_messages_for_pa("部署", days=30, limit=10)
        self.assertTrue(search_res["ok"])
        self.assertEqual(search_res["count"], 1)
        self.assertEqual(len(search_res["favorites"]), 1)

        read_res = conn.read_session_for_pa("张工", hours=0, limit=20)
        self.assertTrue(read_res["ok"])
        self.assertEqual(read_res["session"], "wxid_dev")
        self.assertIn("张工", read_res["messages"])

        # ToolExecutor cloud privacy guard blocks when wechat_sensitivity=local_only & cloud model
        local_only_cfg = Config(
            provider="openai_compat",
            model="gpt-4.1",
            is_local_model=False,
            workspace_dir=self.ws.root,
            wechat_enabled=True,
            wechat_chatvault_bin=str(self.fake_bin),
            wechat_sensitivity="local_only",
        )
        ex_blocked = ToolExecutor(self.ws, local_only_cfg)
        blocked_out = ex_blocked.execute("search_wechat_messages", {"query": "部署"})
        self.assertFalse(blocked_out["ok"])
        self.assertEqual(blocked_out["status"], "privacy_blocked")

        # Secret redaction via ToolExecutor sanitization
        ex_cloud = ToolExecutor(self.ws, self.cfg)
        sanitized = ex_cloud._sanitize_dict_strings(search_res)
        self.assertNotIn("sk-ant-api03", sanitized["hits"][0]["content"])
        self.assertIn("[REDACTED_API_KEY]", sanitized["hits"][0]["content"])
        sanitized_read = ex_cloud._sanitize_dict_strings(read_res)
        self.assertIn("[REDACTED_CONN_URI]", sanitized_read["messages"])

    def test_one_click_setup_extracts_shadow_keys_and_runs_initial_sync(self) -> None:
        calls: list[list[str]] = []
        state = {"keys": False, "synced": False}

        def fake_run(args: list[str], timeout: int) -> tuple[int, str, str]:
            calls.append(args)
            if "info" in args:
                dec = "/tmp/dec" if state["synced"] else ""
                return (
                    0,
                    f"Active WXID: wxid_colleague\nKeys File: /tmp/keys.json (exists: {state['keys']})\nDecrypted Dir: {dec}\n",
                    "",
                )
            if "keys" in args and "--shadow-bootstrap" in args:
                state["keys"] = True
                return (
                    0,
                    json.dumps(
                        {
                            "verified_dbs": ["message/message_0.db", "contact/contact.db"],
                            "passphrase_saved": True,
                        }
                    ),
                    "",
                )
            if "sync" in args and "--core-only" in args:
                state["synced"] = True
                return 0, "synced ok", ""
            return 1, "", "unexpected"

        conn = WeChatConnector(self.ws, self.cfg, cmd_runner=fake_run)
        res = conn.setup(auto_install=False, timeout_seconds=90)
        self.assertTrue(res["ok"])
        self.assertTrue(res["ready"])
        self.assertEqual(res["active_wxid"], "wxid_colleague")
        self.assertTrue(any("--shadow-bootstrap" in c and "--save-passphrase" in c for c in calls))
        self.assertTrue(any("sync" in c and "--core-only" in c for c in calls))

    def test_model_driven_chat_policy_exploration_reopen_nick_mention_and_small_group_people(self) -> None:
        import sqlite3
        from better_me.chat_policy import ChatPolicyStore

        dec_dir = self.root / "dec_wechat"
        contact_dir = dec_dir / "contact"
        contact_dir.mkdir(parents=True, exist_ok=True)
        db_path = contact_dir / "contact.db"
        con = sqlite3.connect(str(db_path))
        con.executescript(
            """
            CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, owner TEXT);
            CREATE TABLE chatroom_member (room_id INTEGER, member_id INTEGER);
            CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, nick_name TEXT, remark TEXT, alias TEXT);
            """
        )
        con.executemany(
            "INSERT INTO chat_room(id, username, owner) VALUES (?, ?, ?)",
            [
                (1, "small_core@chatroom", "wxid_self"),
                (2, "new_busy@chatroom", "wxid_o1"),
                (3, "mentions_grp@chatroom", "wxid_o2"),
                (4, "archived_grp@chatroom", "wxid_o3"),
            ],
        )
        # Self has a WeChat nick_name "阿伟" (different from any Feishu name!)
        con.execute("INSERT INTO contact VALUES (1, 'wxid_self', '阿伟', '', 'awei_wx')")
        con.execute("INSERT INTO chatroom_member VALUES (1, 1)")
        for idx in range(1, 5):
            con.execute("INSERT INTO contact VALUES (?, ?, ?, ?, ?)", (idx + 1, f"wxid_core_{idx}", f"核心伙伴{idx}", f"搭档{idx}", ""))
            con.execute("INSERT INTO chatroom_member VALUES (1, ?)", (idx + 1,))
        for idx in range(1, 121):
            con.execute("INSERT INTO chatroom_member VALUES (2, ?)", (2000 + idx,))
        con.commit()
        con.close()

        store = ChatPolicyStore(self.ws)
        store.set_policy(channel="wechat", chat_id="mentions_grp@chatroom", chat_name="行业群", policy="mentions_only", reason="平时太水")
        store.set_policy(channel="wechat", chat_id="archived_grp@chatroom", chat_name="老水群", policy="archive_only", reason="灌水广告")

        def _msgs(session: str, disp: str, count: int, base_id: int, *, special_last: str = "", self_last: bool = False) -> list[dict]:
            out = []
            for i in range(1, count + 1):
                is_last = i == count
                out.append(
                    {
                        "session": session,
                        "session_display_name": disp,
                        "is_group": True,
                        "local_id": i,
                        "server_id": base_id + i,
                        "create_time": 1766885400 + i,
                        "sender": "我" if (self_last and is_last) else f"群友{i % 4 + 1}",
                        "sender_wxid": "wxid_self" if (self_last and is_last) else f"wxid_o_{i % 4 + 1}",
                        "is_sender": bool(self_last and is_last),
                        "type": 1,
                        "content": special_last if (special_last and is_last) else f"{disp}消息第{i}条",
                    }
                )
            return out

        batch_1 = (
            # Unassessed new group with 65 msgs -> full archive + lightweight recent-30 exploration sample in inbox
            _msgs("new_busy@chatroom", "未知大群", 65, 10000)
            # mentions_only group with NO mention -> direct lossless archive (0 tokens)
            + _msgs("mentions_grp@chatroom", "行业群", 15, 20000)
            # archive_only group with NO self speech -> direct lossless archive (0 tokens)
            + _msgs("archived_grp@chatroom", "老水群", 15, 30000)
        )

        def fake_run_1(args: list[str], timeout: int) -> tuple[int, str, str]:
            if "info" in args:
                return 0, f"Active WXID: wxid_self\nKeys File: /tmp/keys.json (exists: True)\nDecrypted Dir: {dec_dir}\n", ""
            if "timeline" in args:
                return 0, json.dumps({"messages": batch_1, "has_more": False}), ""
            if "crm" in args:
                return 0, json.dumps({"contacts": []}), ""
            return 0, "ok", ""

        conn = WeChatConnector(self.ws, self.cfg, cmd_runner=fake_run_1)
        res1 = conn.sync_messages(sync_db=False)
        self.assertTrue(res1["ok"])
        # Only the exploration sample enters inbox/; mentions_only & archive_only went straight to archive/
        self.assertEqual(len(res1["files_sampled"]), 1)
        self.assertEqual(len(res1["files_ingested"]), 1)
        self.assertEqual(len(res1["files_archived_direct"]), 3)
        sample_txt = (self.ws.root / res1["files_sampled"][0]).read_text(encoding="utf-8")
        self.assertIn("新群摸底样本", sample_txt)
        self.assertIn("set_chat_policy", sample_txt)
        self.assertIn("未知大群消息第65条", sample_txt)
        self.assertNotIn("未知大群消息第1条", sample_txt)

        # Round 2: LLM decides new_busy -> full; mentions_grp gets @阿伟 (WeChat nick); archived_grp gets self speech (reopen!)
        store.set_policy(channel="wechat", chat_id="new_busy@chatroom", chat_name="未知大群", policy="full", reason="核心项目")
        batch_2 = (
            _msgs("new_busy@chatroom", "未知大群", 55, 40000)
            + _msgs("mentions_grp@chatroom", "行业群", 5, 50000, special_last="@阿伟 帮看下这个报价")
            + _msgs("archived_grp@chatroom", "老水群", 5, 60000, special_last="这个需求我来跟进", self_last=True)
        )

        def fake_run_2(args: list[str], timeout: int) -> tuple[int, str, str]:
            if "info" in args:
                return 0, f"Active WXID: wxid_self\nKeys File: /tmp/keys.json (exists: True)\nDecrypted Dir: {dec_dir}\n", ""
            if "timeline" in args:
                return 0, json.dumps({"messages": batch_2, "has_more": False}), ""
            if "crm" in args:
                return 0, json.dumps({"contacts": []}), ""
            return 0, "ok", ""

        conn2 = WeChatConnector(self.ws, self.cfg, cmd_runner=fake_run_2)
        res2 = conn2.sync_messages(sync_db=False)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["files_sampled"], [])
        self.assertEqual(res2["files_archived_direct"], [])
        self.assertEqual(len(res2["files_ingested"]), 3)

        ingested_map = {p: (self.ws.root / p).read_text(encoding="utf-8") for p in res2["files_ingested"]}
        # policy=full delivers all 55 msgs losslessly (including msg #1 and #55)
        full_txt = next(v for k, v in ingested_map.items() if "未知大群" in k)
        self.assertIn("未知大群消息第1条", full_txt)
        self.assertIn("未知大群消息第55条", full_txt)
        # @阿伟 (from contact.db nick_name) woke mentions_only group
        mention_txt = next(v for k, v in ingested_map.items() if "行业群" in k)
        self.assertIn("@阿伟 帮看下这个报价", mention_txt)
        # Self speech reopened archive_only group with explicit reopen banner
        reopen_txt = next(v for k, v in ingested_map.items() if "老水群" in k)
        self.assertIn("翻案重评提示", reopen_txt)
        self.assertIn("这个需求我来跟进", reopen_txt)

        # Small-group (<=10) PeopleGraph peer export remains intact
        exported = conn2.export_contacts_for_graph()
        self.assertEqual(exported["small_groups_count"], 1)
        ext_ids = {c["external_id"] for c in exported["contacts"]}
        self.assertEqual(ext_ids, {"wxid_core_1", "wxid_core_2", "wxid_core_3", "wxid_core_4"})

    def test_macos_wechat4_dir_suffix_self_detection_mentions_reopen_and_graph_dedup(self) -> None:
        """macOS WeChat 4.x folder suffix (_2c75 / _153c) must not break self detection, @nick, archive_only reopen, or PeopleGraph."""
        import sqlite3
        from better_me.chat_policy import ChatPolicyStore
        from better_me.connectors.wechat import _same_wechat_id, _strip_wechat_dir_suffix

        self.assertEqual(_strip_wechat_dir_suffix("wxid_ayvff95loeu922_2c75"), "wxid_ayvff95loeu922")
        self.assertEqual(_strip_wechat_dir_suffix("luzhiweihhh_153c"), "luzhiweihhh")
        self.assertEqual(_strip_wechat_dir_suffix("wxid_self_001"), "wxid_self_001")
        self.assertTrue(_same_wechat_id("wxid_ayvff95loeu922_2c75", "wxid_ayvff95loeu922"))

        dec_dir = self.root / "dec_wx4"
        contact_dir = dec_dir / "contact"
        contact_dir.mkdir(parents=True, exist_ok=True)
        db_path = contact_dir / "contact.db"
        con = sqlite3.connect(str(db_path))
        con.executescript(
            """
            CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, owner TEXT);
            CREATE TABLE chatroom_member (room_id INTEGER, member_id INTEGER);
            CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, nick_name TEXT, remark TEXT, alias TEXT);
            """
        )
        con.execute("INSERT INTO contact VALUES (1, 'wxid_ayvff95loeu922', '五品爻', '', '')")
        con.execute("INSERT INTO contact VALUES (2, 'wxid_friend_1', 'Crystal玥', '', '')")
        con.execute("INSERT INTO chat_room VALUES (1, 'grp_archived@chatroom', 'wxid_friend_1')")
        con.execute("INSERT INTO chat_room VALUES (2, 'grp_mentions@chatroom', 'wxid_friend_1')")
        con.executemany("INSERT INTO chatroom_member VALUES (?, ?)", [(1, 1), (1, 2), (2, 1), (2, 2)])
        con.commit()
        con.close()

        store = ChatPolicyStore(self.ws)
        store.set_policy(channel="wechat", chat_id="grp_archived@chatroom", chat_name="冷归档群", policy="archive_only", reason="测试")
        store.set_policy(channel="wechat", chat_id="grp_mentions@chatroom", chat_name="仅提及群", policy="mentions_only", reason="测试")

        # Simulate pre-existing legacy sync state containing the suffixed _2c75 folder ID
        conn = WeChatConnector(self.ws, self.cfg)
        conn.update_sync_state(
            lambda st: st.update({"self_wxid": "wxid_ayvff95loeu922_2c75", "known_sessions": {"wxid_ayvff95loeu922": "五品爻"}})
        )

        info_out = (
            "Active WXID:       wxid_ayvff95loeu922_2c75\n"
            f"Decrypted Dir:     {dec_dir}\n"
            "Keys File:         /tmp/keys.json (exists: True)\n"
        )
        timeline_msgs = [
            # 1. Self-only DM (no is_sender field, sender is WeChat nickname "五品爻", sender_wxid has NO _2c75 suffix)
            {
                "session": "wxid_friend_1",
                "session_display_name": "Crystal玥",
                "is_group": False,
                "local_id": 1,
                "server_id": 9001,
                "type": 1,
                "create_time": 1766900000,
                "time": "2026-12-29 14:00:00",
                "sender": "五品爻",
                "sender_wxid": "wxid_ayvff95loeu922",
                "content": "我晚上七点到",
            },
            # 2. Self speaks inside an archive_only group -> must reopen!
            {
                "session": "grp_archived@chatroom",
                "session_display_name": "冷归档群",
                "is_group": True,
                "local_id": 2,
                "server_id": 9002,
                "type": 1,
                "create_time": 1766900100,
                "time": "2026-12-29 14:01:40",
                "sender": "五品爻",
                "sender_wxid": "wxid_ayvff95loeu922",
                "content": "这件事我来推进",
            },
            # 3. Someone @mentions WeChat nickname 五品爻 inside a mentions_only group -> must wake!
            {
                "session": "grp_mentions@chatroom",
                "session_display_name": "仅提及群",
                "is_group": True,
                "local_id": 3,
                "server_id": 9003,
                "type": 1,
                "create_time": 1766900200,
                "time": "2026-12-29 14:03:20",
                "sender": "Crystal玥",
                "sender_wxid": "wxid_friend_1",
                "content": "@五品爻 帮确认下文档",
            },
        ]

        def fake_run(args: list[str], timeout: int) -> tuple[int, str, str]:
            if "info" in args:
                return 0, info_out, ""
            if "timeline" in args:
                return 0, json.dumps({"messages": timeline_msgs, "has_more": False}, ensure_ascii=False), ""
            if "crm" in args:
                return 0, json.dumps(
                    {
                        "contacts": [
                            {"username": "wxid_ayvff95loeu922", "display_name": "五品爻", "total_messages": 99},
                            {"username": "wxid_friend_1", "display_name": "Crystal玥", "total_messages": 20},
                        ]
                    },
                    ensure_ascii=False,
                ), ""
            return 0, "ok", ""

        conn = WeChatConnector(self.ws, self.cfg, cmd_runner=fake_run)
        fact = conn.self_identity_fact()
        self.assertIn("wxid_ayvff95loeu922", fact)
        self.assertNotIn("_2c75", fact)
        self.assertIn("五品爻", fact)

        res = conn.sync_messages(sync_db=False)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["files_ingested"]), 3)
        ingested = {p: (self.ws.root / p).read_text(encoding="utf-8") for p in res["files_ingested"]}

        dm_txt = next(v for k, v in ingested.items() if "crystal" in k.lower())
        dm_meta, dm_body = parse_frontmatter(dm_txt)
        self.assertEqual(dm_meta["actor"], "user")
        self.assertIn("我发言 1 条", dm_body)
        self.assertIn("**我**: 我晚上七点到", dm_body)

        reopen_txt = next(v for k, v in ingested.items() if "冷归档群" in k)
        self.assertIn("翻案重评提示", reopen_txt)
        self.assertIn("我发言 1 条", reopen_txt)
        self.assertIn("**我**: 这件事我来推进", reopen_txt)

        mention_txt = next(v for k, v in ingested.items() if "仅提及群" in k)
        self.assertIn("提及/回复我 1 次", mention_txt)

        # PeopleGraph export must exclude self (wxid_ayvff95loeu922) cleanly
        exported = conn.export_contacts_for_graph()
        ext_ids = {c["external_id"] for c in exported["contacts"]}
        self.assertNotIn("wxid_ayvff95loeu922", ext_ids)
        self.assertIn("wxid_friend_1", ext_ids)

    def test_bootstrap_paginates_without_page_cap_and_sync_never_jumps_cursor(self) -> None:
        import time as _time

        total_pages = 35  # Exceeds the old 30-page hard truncation cap
        long_text = "长消息正文" * 600  # > 2000 chars, must not be truncated
        base_ts = int(_time.time()) - 15 * 86400
        seen_since_args: list[int] = []
        seen_limit_args: list[int] = []

        def fake_run(args: list[str], timeout: int) -> tuple[int, str, str]:
            if "info" in args:
                return 0, _SAMPLE_INFO_OUTPUT, ""
            if "sync" in args:
                return 0, "Synced: 35\n", ""
            if "timeline" in args:
                if "--since" in args:
                    seen_since_args.append(int(args[args.index("--since") + 1]))
                if "--limit" in args:
                    seen_limit_args.append(int(args[args.index("--limit") + 1]))
                cur = args[args.index("--cursor") + 1] if "--cursor" in args else "p0"
                idx = int(cur[1:])
                has_more = idx + 1 < total_pages
                msg_ts = base_ts + idx * 3600
                return (
                    0,
                    json.dumps(
                        {
                            "has_more": has_more,
                            "next_cursor": f"p{idx + 1}" if has_more else None,
                            "messages": [
                                {
                                    "session": "wxid_peer_long",
                                    "session_display_name": "测试好友",
                                    "is_group": False,
                                    "local_id": idx + 1,
                                    "server_id": 5000 + idx,
                                    "type": 1,
                                    "type_name": "文本",
                                    "create_time": msg_ts,
                                    "sender": "测试好友",
                                    "sender_wxid": "wxid_peer_long",
                                    "content": long_text if idx == 0 else f"第{idx}页消息",
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    "",
                )
            return 1, "", f"unexpected: {args}"

        conn = WeChatConnector(self.ws, self.cfg, cmd_runner=fake_run)
        boot = conn.bootstrap(days=30)
        self.assertTrue(boot["chats"]["ok"])
        self.assertEqual(boot["chats"]["messages_count"], total_pages)
        self.assertTrue(all(lim == 1000 for lim in seen_limit_args))

        all_ingested = "\n".join(
            (self.ws.root / rel).read_text(encoding="utf-8") for rel in boot["chats"]["files_ingested"]
        )
        self.assertIn(long_text, all_ingested)
        self.assertNotIn("[已截断]", all_ingested)
        self.assertIn(f"第{total_pages - 1}页消息", all_ingested)

        # Simulate laptop sleep for 10 days: last_sync_ts is 10 days old (> 24h default lookback).
        # Regular sync_messages() must resume from last_sync_ts - 5, never jump to now - 24h!
        ten_days_ago = int(_time.time()) - 10 * 86400
        conn.update_sync_state(lambda st: st.__setitem__("last_sync_ts", ten_days_ago))
        seen_since_args.clear()

        def fake_resume(args: list[str], timeout: int) -> tuple[int, str, str]:
            if "info" in args:
                return 0, _SAMPLE_INFO_OUTPUT, ""
            if "timeline" in args:
                seen_since_args.append(int(args[args.index("--since") + 1]))
                return 0, json.dumps({"has_more": False, "messages": []}), ""
            return 0, "", ""

        conn._run = fake_resume
        res = conn.sync_messages(sync_db=False)
        self.assertTrue(res["ok"])
        self.assertEqual(seen_since_args, [ten_days_ago - 5])

    def test_real_hex_digit_wechat_id_is_not_double_stripped_or_collided(self) -> None:
        """Real WeChat IDs ending in _<4hex> (e.g. alice_1995) must stay intact and never collide with alice_1996."""
        import sqlite3

        dec_dir = self.root / "dec_alice"
        (dec_dir / "contact").mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(dec_dir / "contact" / "contact.db"))
        con.execute("CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, nick_name TEXT, alias TEXT, remark TEXT)")
        con.execute("INSERT INTO contact VALUES (1, 'alice_1995', 'Alice本人', '', '')")
        con.execute("INSERT INTO contact VALUES (2, 'alice_1996', 'Alice同事', '', '')")
        con.commit()
        con.close()

        info_calls = {"n": 0}
        # Account directory has macOS 4.x suffix `_2c75` appended to real username `alice_1995`
        info_out = (
            "Active WXID:       alice_1995_2c75\n"
            f"Decrypted Dir:     {dec_dir}\n"
            "Keys File:         /tmp/keys.json (exists: True)\n"
        )
        msgs = [
            {
                "session": "grp_collision@chatroom",
                "session_display_name": "同名测试群",
                "is_group": True,
                "local_id": 1,
                "server_id": 9101,
                "type": 1,
                "type_name": "文本",
                "create_time": 1766990000,
                "sender": "Alice同事",
                "sender_wxid": "alice_1996",
                "content": "我是1996不是本人",
            },
            {
                "session": "grp_collision@chatroom",
                "session_display_name": "同名测试群",
                "is_group": True,
                "local_id": 2,
                "server_id": 9102,
                "type": 1,
                "type_name": "文本",
                "create_time": 1766990060,
                "sender": "Alice本人",
                "sender_wxid": "alice_1995",
                "content": "我是1995本人",
            },
        ]

        def fake_run(args: list[str], timeout: int) -> tuple[int, str, str]:
            if "info" in args:
                info_calls["n"] += 1
                return 0, info_out, ""
            if "timeline" in args:
                return 0, json.dumps({"has_more": False, "messages": msgs}, ensure_ascii=False), ""
            if "crm" in args:
                return (
                    0,
                    json.dumps(
                        {
                            "contacts": [
                                {"username": "alice_1995", "display_name": "Alice本人", "total_messages": 10},
                                {"username": "alice_1996", "display_name": "Alice同事", "total_messages": 8},
                                {"username": "alice", "display_name": "Alice同名", "total_messages": 5},
                            ]
                        },
                        ensure_ascii=False,
                    ),
                    "",
                )
            return 0, "", ""

        conn = WeChatConnector(self.ws, self.cfg, cmd_runner=fake_run)
        fact1 = conn.self_identity_fact()
        self.assertIn("`alice_1995`", fact1)
        self.assertIn("Alice本人", fact1)
        # Second call must NOT re-probe chatvault-mcp info
        calls_after_first = info_calls["n"]
        self.assertEqual(conn.self_identity_fact(), fact1)
        self.assertEqual(info_calls["n"], calls_after_first)

        res = conn.sync_messages(sync_db=False)
        self.assertTrue(res["ok"])
        body = (self.ws.root / res["files_ingested"][0]).read_text(encoding="utf-8")
        self.assertIn("我发言 1 条", body)
        self.assertIn("Alice同事: 我是1996不是本人", body)
        self.assertIn("**我**: 我是1995本人", body)

        exported = conn.export_contacts_for_graph()
        ext_ids = {c["external_id"] for c in exported["contacts"]}
        self.assertNotIn("alice_1995", ext_ids)
        self.assertIn("alice_1996", ext_ids)
        self.assertIn("alice", ext_ids)

    def test_parse_json_stdout_skips_bracket_warnings_and_resolve_handles_list(self) -> None:
        from better_me.connectors.wechat import _parse_json_stdout

        noisy = "[WARNING] slow db\nINFO {meta} ok\n{\"ok\": true, \"items\": [1, 2]}\n"
        self.assertEqual(_parse_json_stdout(noisy), {"ok": True, "items": [1, 2]})

        def fake_run(args: list[str], timeout: int) -> tuple[int, str, str]:
            if "resolve" in args:
                return 0, json.dumps([{"username": "wxid_arr_1", "display_name": "数组候选"}]), ""
            if "context" in args:
                return 0, json.dumps({"messages": []}), ""
            return 0, _SAMPLE_INFO_OUTPUT, ""

        conn = WeChatConnector(self.ws, self.cfg, cmd_runner=fake_run)
        res = conn.read_session_for_pa("数组候选", hours=0, limit=10)
        self.assertTrue(res["ok"])
        self.assertEqual(res["session"], "wxid_arr_1")


if __name__ == "__main__":
    unittest.main()
