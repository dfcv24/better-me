"""Tests for model-driven ChatPolicyStore, guard enforcement, tools, and Feishu group routing."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from better_me.chat_policy import ChatPolicyStore
from better_me.config import Config
from better_me.connectors.feishu import FeishuConnector
from better_me.tools import ToolExecutor
from better_me.workspace import Workspace


class ChatPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = Workspace(self.root / "ws")
        self.ws.init()
        self.cfg = Config(
            provider="mock",
            model="mock-v1",
            is_local_model=True,
            workspace_dir=self.ws.root,
            feishu_app_id="cli_test",
            feishu_app_secret="sec_test",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_tools_and_guard_manage_chat_policies_safely(self) -> None:
        ex = ToolExecutor(self.ws, self.cfg)
        # Direct raw write to memory/chat_policies.json must be blocked by guard
        denied = ex.execute("write_file", {"rel_path": "memory/chat_policies.json", "content": "{}"})
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["status"], "permission_denied")

        # Structured tool persists policy cleanly
        saved = ex.execute(
            "set_chat_policy",
            {
                "channel": "feishu",
                "chat_id": "oc_noisy_1",
                "chat_name": "全员灌水群",
                "policy": "archive_only",
                "reason": "纯闲聊通知，无需唤醒",
            },
        )
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["policy"]["policy"], "archive_only")

        listed = ex.execute("list_chat_policies", {"channel": "feishu"})
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["policies"][0]["chat_id"], "oc_noisy_1")

    def test_feishu_sync_chats_respects_exploration_sample_archive_only_and_reopen(self) -> None:
        store = ChatPolicyStore(self.ws)
        store.set_policy(
            channel="feishu",
            chat_id="oc_muted",
            chat_name="飞书大水群",
            policy="archive_only",
            reason="日常无实质信息",
        )

        # Fake Feishu HTTP transport
        round_state = {"round": 1}

        def fake_http(method: str, url: str, headers: dict, payload: dict | None) -> dict:
            if "/im/v1/chats" in url:
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {"chat_id": "oc_new_big", "name": "飞书未知大群"},
                            {"chat_id": "oc_muted", "name": "飞书大水群"},
                        ],
                        "has_more": False,
                    },
                }
            if "/im/v1/messages" in url:
                if "oc_new_big" in url and round_state["round"] == 1:
                    msgs = [
                        {
                            "message_id": f"om_big_{i}",
                            "create_time": str((1766885400 + i) * 1000),
                            "msg_type": "text",
                            "sender": {"id": "ou_other", "sender_type": "user"},
                            "body": {"content": json.dumps({"text": f"飞书大群消息 {i}"})},
                        }
                        for i in range(1, 51)
                    ]
                    return {"code": 0, "data": {"items": msgs, "has_more": False}}
                if "oc_muted" in url:
                    if round_state["round"] == 1:
                        msgs = [
                            {
                                "message_id": "om_m_1",
                                "create_time": str(1766885500 * 1000),
                                "msg_type": "text",
                                "sender": {"id": "ou_other", "sender_type": "user"},
                                "body": {"content": json.dumps({"text": "无关闲聊"})},
                            }
                        ]
                    else:
                        msgs = [
                            {
                                "message_id": "om_m_2",
                                "create_time": str(1766889900 * 1000),
                                "msg_type": "text",
                                "sender": {"id": "ou_self", "sender_type": "user"},
                                "body": {"content": json.dumps({"text": "我亲自来盯一下这个大群问题"})},
                            }
                        ]
                    return {"code": 0, "data": {"items": msgs, "has_more": False}}
            return {"code": 0, "data": {}}

        conn = FeishuConnector(self.ws, self.cfg, http_fn=fake_http)
        conn.save_tokens(
            {
                "access_token": "tok_u",
                "refresh_token": "tok_r",
                "expires_at": 9999999999,
                "open_id": "ou_self",
                "user_name": "陆志伟",
            }
        )

        # Round 1: unassessed 50-msg Feishu group -> sample in inbox/ + full in archive/; archive_only -> direct archive/
        r1 = conn.sync_chats(lookback_hours=24)
        self.assertEqual(len(r1["files_sampled"]), 1)
        self.assertEqual(len(r1["files_ingested"]), 1)
        self.assertEqual(len(r1["files_archived_direct"]), 2)
        sample_txt = (self.ws.root / r1["files_sampled"][0]).read_text(encoding="utf-8")
        self.assertIn("飞书新群摸底样本", sample_txt)
        self.assertIn("飞书大群消息 50", sample_txt)

        # Round 2: user actively speaks in archive_only Feishu group -> auto-reopens into inbox/
        round_state["round"] = 2
        r2 = conn.sync_chats(lookback_hours=24)
        self.assertEqual(len(r2["files_ingested"]), 1)
        reopen_txt = (self.ws.root / r2["files_ingested"][0]).read_text(encoding="utf-8")
        self.assertIn("翻案重评提示", reopen_txt)
        self.assertIn("我亲自来盯一下这个大群问题", reopen_txt)

    def test_multiday_bootstrap_emits_single_sample_and_consuming_sample_does_not_pollute_archive(self) -> None:
        from better_me.connectors.wechat import WeChatConnector

        fake_bin = self.root / "chatvault-mcp"
        fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_bin.chmod(0o755)
        wx_cfg = Config(
            provider="mock",
            model="mock-v1",
            is_local_model=True,
            workspace_dir=self.ws.root,
            wechat_enabled=True,
            wechat_chatvault_bin=str(fake_bin),
        )

        # 3 consecutive days of an unassessed noisy group: 25 msgs/day = 75 msgs total (> 40)
        base_day = 1766700000
        msgs = []
        seq = 1
        for d in range(3):
            for i in range(25):
                msgs.append(
                    {
                        "session": "multi_day@chatroom",
                        "session_display_name": "跨天大水群",
                        "is_group": True,
                        "local_id": seq,
                        "server_id": 80000 + seq,
                        "create_time": base_day + d * 86400 + i * 10,
                        "sender": f"群友{i % 3}",
                        "sender_wxid": f"wxid_g_{i % 3}",
                        "is_sender": False,
                        "type": 1,
                        "content": f"第{d + 1}天第{i + 1}条水聊",
                    }
                )
                seq += 1

        def fake_run(args: list[str], timeout: int) -> tuple[int, str, str]:
            if "info" in args:
                return 0, "Active WXID: wxid_self\nKeys File: /tmp/keys.json (exists: True)\nDecrypted Dir: /tmp/dec\n", ""
            if "timeline" in args:
                return 0, json.dumps({"messages": msgs, "has_more": False}), ""
            return 0, "ok", ""

        conn = WeChatConnector(self.ws, wx_cfg, cmd_runner=fake_run)
        res = conn.sync_messages(sync_db=False, ignore_cursors=True)
        self.assertTrue(res["ok"])
        # All 3 days archived losslessly; ONLY ONE combined exploration sample enters inbox/
        self.assertEqual(len(res["files_archived_direct"]), 3)
        self.assertEqual(len(res["files_sampled"]), 1)
        self.assertEqual(len(res["files_ingested"]), 1)

        sample_rel = res["files_sampled"][0]
        sample_txt = (self.ws.root / sample_rel).read_text(encoding="utf-8")
        self.assertIn("共覆盖 3 天、累计 75 条消息", sample_txt)

        # Archiving/consuming the transient exploration sample removes it from inbox/ WITHOUT duplicating into archive/
        archive_before = sorted(p.name for p in self.ws.archive_dir.rglob("*.md"))
        self.assertEqual(len(archive_before), 3)
        outcome = self.ws.archive_inbox_file(sample_rel)
        self.assertIn("consumed_exploration_sample", outcome)
        self.assertEqual(self.ws.list_inbox(), [])
        archive_after = sorted(p.name for p in self.ws.archive_dir.rglob("*.md"))
        self.assertEqual(archive_after, archive_before)

    def test_unassessed_small_group_includes_policy_hint_while_full_policy_does_not(self) -> None:
        from better_me.chat_policy import route_group_messages

        store = ChatPolicyStore(self.ws)
        r_unassessed = route_group_messages(
            workspace=self.ws,
            store=store,
            channel="feishu",
            chat_id="oc_trickle_1",
            chat_name="细水长流群",
            date_label="2026-12-29",
            participation_fact="共 2 条消息，我发言 0 条",
            full_body="# 飞书群聊：细水长流群\n\n- [10:00] 张三: 午饭吃啥\n- [10:01] 李四: 随便",
            all_lines=["- [10:00] 张三: 午饭吃啥", "- [10:01] 李四: 随便"],
            my_cnt=0,
            mention_cnt=0,
            highlight_indices=[],
            top_senders="",
            source="feishu:im",
            actor="other",
            title="feishu-im-细水长流群",
            sample_title="feishu-sample-细水长流群",
            timestamp="2026-12-29T10:01:00+08:00",
        )
        self.assertEqual(r_unassessed["mode"], "inbox")
        txt1 = (self.ws.root / r_unassessed["inbox_path"]).read_text(encoding="utf-8")
        self.assertIn("未定策略群聊", txt1)
        self.assertIn("feishu:oc_trickle_1", txt1)
        self.assertIn("set_chat_policy", txt1)

        # Once rated `full`, subsequent messages no longer carry the unassessed hint
        store.set_policy(
            channel="feishu",
            chat_id="oc_trickle_1",
            chat_name="细水长流群",
            policy="full",
            reason="核心群",
        )
        r_full = route_group_messages(
            workspace=self.ws,
            store=store,
            channel="feishu",
            chat_id="oc_trickle_1",
            chat_name="细水长流群",
            date_label="2026-12-29",
            participation_fact="共 1 条消息，我发言 0 条",
            full_body="# 飞书群聊：细水长流群\n\n- [10:10] 张三: 下周上线排期确认",
            all_lines=["- [10:10] 张三: 下周上线排期确认"],
            my_cnt=0,
            mention_cnt=0,
            highlight_indices=[],
            top_senders="",
            source="feishu:im",
            actor="other",
            title="feishu-im-细水长流群",
            sample_title="feishu-sample-细水长流群",
            timestamp="2026-12-29T10:10:00+08:00",
        )
        self.assertEqual(r_full["mode"], "inbox")
        txt2 = (self.ws.root / r_full["inbox_path"]).read_text(encoding="utf-8")
        self.assertNotIn("未定策略群聊", txt2)


if __name__ == "__main__":
    unittest.main()
