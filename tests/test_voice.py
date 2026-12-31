"""Unit tests for real-voice message sampling and voice_check outcome calibration."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import tempfile
import unittest
from pathlib import Path

from better_me.cli import main as cli_main
from better_me.config import Config
from better_me.engine import BetterMeEngine
from better_me.ingest import ingest_text
from better_me.llm import LLMResponse, ToolCall
from better_me.people import PeopleGraph
from better_me.prompts import CHAT_SYSTEM_PROMPT, SYSTEM_PROMPT, build_wakeup_user_prompt
from better_me.tools import ToolExecutor, WORKER_TOOL_NAMES
from better_me.workspace import Workspace


class _ScriptedClient:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[list[dict]] = []

    def chat(self, messages, tools=None, temperature=0.2):  # type: ignore[no-untyped-def]
        self.calls.append(messages)
        if not self._responses:
            return LLMResponse(content="done")
        return self._responses.pop(0)


class TestVoiceSamplerAndCalibration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Workspace(Path(self.tmp.name) / "ws")
        self.ws.init()
        self.cfg = Config(workspace_dir=self.ws.root, is_local_model=False)
        self.tools = ToolExecutor(self.ws, self.cfg)
        self.pg = PeopleGraph(self.ws)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _archive_chat(self, title: str, body: str, *, source: str = "wechat:im", sensitivity: str = "normal", ts: str = "2026-12-28T14:00:00+08:00") -> str:
        rel, _ = ingest_text(
            self.ws,
            body,
            source=source,
            actor="other",
            title=title,
            sensitivity=sensitivity,
            timestamp=ts,
        )
        return self.ws.archive_inbox_file(rel)

    def test_three_tier_sampling_multi_bubble_cadence_and_group_filter(self) -> None:
        # Register people in PeopleGraph with aliases & circles
        self.pg.upsert_person(
            canonical_name="顾明",
            aliases=["老顾"],
            identities={"wechat_id": ["wxid_guming"]},
            circles=["partner", "friend"],
            communication_style="直呼老顾，短句不废话，例如：「干股开不了口子，按高阶梯佣金聊」",
            source="pa",
        )
        self.pg.upsert_person(
            canonical_name="沈总",
            aliases=["极光沈总"],
            circles=["client"],
            source="pa",
        )
        self.pg.upsert_person(
            canonical_name="云帆张总",
            aliases=["张总"],
            identities={"wechat_id": ["wxid_yunfan_zhang"]},
            circles=["client"],
            source="pa",
        )

        # Tier 1: P2P chat with 顾明 (multi-bubble replies + media placeholder + OCR noise)
        self._archive_chat(
            "wechat-im-顾明",
            """# 微信私聊：顾明

- session: `wxid_guming`
- 日期：2026-12-28
- 客观参与事实：共 6 条消息，我发言 4 条

- [2026-12-28 14:01:00] 顾明: 兄弟，华南这边我想试试看按项目合作
- [2026-12-28 14:02:10] **我**: 老顾，这个方向可以聊
- [2026-12-28 14:02:18] **我**: 你先把手里能推的医院名单发我看下
- [2026-12-28 14:02:25] **我**: [动画表情]
- [2026-12-28 14:05:00] 顾明: 行，我整理完发你 [图片]
- [2026-12-28 14:06:00] **我**: 收到，回头通个电话细碰 [图片OCR: 无关截图正文]
""",
            source="wechat:im",
            ts="2026-12-28T14:06:00+08:00",
        )

        # Group chat containing both 顾明 and 小王 (must ONLY match turns replying to 顾明)
        self._archive_chat(
            "wechat-im-华南推进群",
            """# 微信群聊：华南推进群

- session: `123456@chatroom`
- 客观参与事实：群人数 12 人，共 4 条消息，我发言 2 条

- [2026-12-28 15:00:00] 小王: 明天早会 PPT 我发群里了
- [2026-12-28 15:01:00] **我**: 收到辛苦小王
- [2026-12-28 15:10:00] 顾明: 华南那家医院下周二方便约吗
- [2026-12-28 15:11:00] **我**: 下周二上午我空着，你定好时间告诉我
""",
            source="wechat:im",
            ts="2026-12-28T15:11:00+08:00",
        )

        # Tier 2 peer: client 云帆张总 (used when sampling for 沈总 who has no direct chat yet)
        self._archive_chat(
            "wechat-im-云帆张总",
            """# 微信私聊：云帆张总

- session: `wxid_yunfan_zhang`
- 客观参与事实：共 3 条消息，我发言 2 条

- [2026-12-27 10:00:00] 云帆张总: 定制报表这块能不能免费打包进一期
- [2026-12-27 10:05:00] **我**: 张总，一期按标准版交付最快
- [2026-12-27 10:05:12] **我**: 运维周期我可以帮您多拉长半年，定制需求咱们二期单评
""",
            source="wechat:im",
            ts="2026-12-27T10:05:12+08:00",
        )

        # Tier 3: Feishu general chat
        self._archive_chat(
            "feishu-im-研发同步",
            """# 飞书会话：研发同步

- chat_id: `oc_dev_sync`
- 客观参与事实：共 2 条消息，我发言 1 条

- [2026-12-29 09:30] **老周**: 私有化排期紧，下周三前只能出评估
- [2026-12-29 09:32] **我**: 行，先给个粗估工时就行
""",
            source="feishu:im",
            ts="2026-12-29T09:32:00+08:00",
        )

        # 1) Query by alias "老顾" -> hits Tier 1 (P2P first + group reply to 顾明, NOT 小王)
        res_gu = self.tools.execute("sample_my_messages", {"target": "老顾", "channel": "wechat", "limit": 5})
        self.assertTrue(res_gu["ok"])
        self.assertEqual(res_gu["resolved_person"], "顾明")
        self.assertIn("直呼老顾", res_gu["recorded_communication_style"])
        self.assertEqual(res_gu["tier_counts"]["target_direct"], 3)
        # First sample must be P2P multi-bubble with media/OCR stripped
        first_bubbles = res_gu["samples"][0]["my_bubbles"]
        self.assertEqual(first_bubbles, ["老顾，这个方向可以聊", "你先把手里能推的医院名单发我看下"])
        # OCR noise stripped, [动画表情] dropped, 小王 turn excluded from target_direct
        all_direct_text = " ".join(
            " ".join(s["my_bubbles"]) for s in res_gu["samples"] if s["tier"] == "target_direct"
        )
        self.assertNotIn("无关截图正文", all_direct_text)
        self.assertNotIn("动画表情", all_direct_text)
        self.assertNotIn("收到辛苦小王", all_direct_text)
        self.assertIn("下周二上午我空着", all_direct_text)
        self.assertGreaterEqual(res_gu["style_stats"]["turns_count"], 3)
        self.assertEqual(res_gu["style_stats"]["em_dash_turns"], 0)
        self.assertEqual(res_gu["style_stats"]["markdown_bold_turns"], 0)

        # 2) Query for 沈总 (no direct chats) -> auto-inherits circle='client' -> hits Tier 2 云帆张总!
        res_shen = self.tools.execute("sample_my_messages", {"target": "沈总", "channel": "wechat", "limit": 5})
        self.assertTrue(res_shen["ok"])
        self.assertEqual(res_shen["tier_counts"]["target_direct"], 0)
        self.assertGreaterEqual(res_shen["tier_counts"]["same_circle"], 1)
        self.assertEqual(res_shen["samples"][0]["tier"], "same_circle")
        self.assertIn("张总，一期按标准版交付最快", res_shen["samples"][0]["my_bubbles"])

        # 3) Query for unknown target on feishu -> hits Tier 3 channel_general (Feishu prioritized first)
        res_fs = self.tools.execute("sample_my_messages", {"target": "陌生人", "channel": "feishu", "limit": 3})
        self.assertTrue(res_fs["ok"])
        self.assertGreaterEqual(res_fs["tier_counts"]["channel_general"], 1)
        self.assertEqual(res_fs["samples"][0]["source"], "feishu:im")
        self.assertIn("先给个粗估工时就行", res_fs["samples"][0]["my_bubbles"][0])

    def test_cold_start_notice_and_user_notes_fallback(self) -> None:
        # Empty workspace triggers cold_start_notice
        res_empty = self.tools.execute("sample_my_messages", {"target": "顾明"})
        self.assertTrue(res_empty["ok"])
        self.assertEqual(res_empty["samples"], [])
        self.assertIn("冷启动", res_empty["cold_start_notice"])

        # Minimal replay workspace with only plain actor=user note (no IM lines) falls back to Tier 4 user_notes
        rel, _ = ingest_text(
            self.ws,
            "原则上不接一次性大客户定制开发，人力本来就紧。",
            source="meeting_transcript",
            actor="user",
            title="周一经营会",
            timestamp="2026-12-21T10:30:00+08:00",
        )
        self.ws.archive_inbox_file(rel)
        res_notes = self.tools.execute("sample_my_messages", {"target": "沈总"})
        self.assertEqual(res_notes["tier_counts"]["user_notes"], 1)
        self.assertIn("不接一次性大客户定制开发", res_notes["samples"][0]["my_bubbles"][0])
        self.assertIn("冷启动", res_notes["cold_start_notice"])

    def test_privacy_local_only_and_cloud_secret_redaction(self) -> None:
        self._archive_chat(
            "wechat-im-机密私聊",
            """# 微信私聊：顾明

- [2026-12-28 14:00:00] 顾明: 合同底价多少
- [2026-12-28 14:01:00] **我**: 底价 30 万，测试 key sk-secret1234567890abcdef1234
""",
            sensitivity="local_only",
        )
        self._archive_chat(
            "wechat-im-普通私聊",
            """# 微信私聊：老张

- [2026-12-28 16:00:00] 老张: 发我下测试 token
- [2026-12-28 16:01:00] **我**: 用这个 sk-cloud1234567890abcdef5678 跑一下
""",
            sensitivity="normal",
        )

        # Cloud mode blocks local_only and redacts API key in normal chat
        res_cloud = self.tools.execute("sample_my_messages", {"target": "顾明"})
        all_txt = str(res_cloud)
        self.assertNotIn("底价 30 万", all_txt)
        self.assertNotIn("sk-cloud1234567890", all_txt)
        self.assertIn("[REDACTED_", all_txt)

        # Local mode allows local_only
        local_tools = ToolExecutor(self.ws, Config(workspace_dir=self.ws.root, is_local_model=True))
        res_local = local_tools.execute("sample_my_messages", {"target": "顾明"})
        self.assertIn("底价 30 万", str(res_local))

    def test_voice_check_outcome_calibration_end_to_end(self) -> None:
        # Reject invalid verdict='missed_alert' for kind='voice_check'
        bad = self.tools.execute(
            "record_outcome",
            {
                "kind": "voice_check",
                "topic": "回复顾明",
                "prediction": "200字小作文",
                "actual": "干股不行，晚上电话聊",
                "verdict": "missed_alert",
            },
        )
        self.assertFalse(bad["ok"])

        # Valid voice_check outcome
        ok = self.tools.execute(
            "record_outcome",
            {
                "kind": "voice_check",
                "topic": "回复顾明-15%干股",
                "predicted_at": "2026-12-29",
                "prediction": "200字带破折号和分号的阶梯佣金方案小作文",
                "actual": "干股真开不了口子，按高阶梯回款佣金可以聊，今晚方便打个电话？",
                "verdict": "partial",
                "lesson": "对熟人拒干股不写长逻辑，两句定调+约电话，不带分号和破折号",
            },
        )
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["kind"], "voice_check")

        # Must NOT pollute feedback.jsonl (unlike missed_alert)
        self.assertEqual(self.ws.read_telemetry("feedback", limit=10), [])

        # Summarized cleanly in workspace.summarize_outcomes()
        stat = self.ws.summarize_outcomes()
        self.assertEqual(stat["total"], 1)
        self.assertEqual(stat["partial"], 1)
        self.assertEqual(stat["by_kind"]["voice_check"], 1)

        # Surfaced automatically in sample_my_messages(target='顾明')!
        sampled = self.tools.execute("sample_my_messages", {"target": "顾明"})
        self.assertEqual(len(sampled["recent_voice_lessons"]), 1)
        self.assertIn("两句定调+约电话", sampled["recent_voice_lessons"][0]["lesson"])

        # Surfaced cleanly in wakeup prompt
        wake_prompt = build_wakeup_user_prompt(
            trigger="manual",
            current_time="2026-12-30T14:00:00+08:00",
            identity_text="# id",
            memory_sections={"recent.md": "ok"},
            threads_text="# threads",
            inbox_items=[],
            pending_outbox=[],
            recent_feedback=[],
            recent_outcomes=stat["recent"],
        )
        self.assertIn("[voice_check/partial]", wake_prompt)
        self.assertIn("拟稿：", wake_prompt)
        self.assertIn("实发：", wake_prompt)

        # Surfaced cleanly in CLI `outcomes` and `status`
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["--workspace", str(self.ws.root), "outcomes"])
        self.assertEqual(code, 0)
        out = buf.getvalue()
        self.assertIn("voice_check=1", out)
        self.assertIn("拟稿内容:", out)
        self.assertIn("实际发出:", out)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            code2 = cli_main(["--workspace", str(self.ws.root), "status"])
        self.assertEqual(code2, 0)
        self.assertIn("voice_check 1", buf2.getvalue())

    def test_worker_allowed_and_prompts_mandate_voice_sampling(self) -> None:
        self.assertIn("sample_my_messages", WORKER_TOOL_NAMES)
        self.assertIn("sample_my_messages", SYSTEM_PROMPT)
        self.assertIn("sample_my_messages", CHAT_SYSTEM_PROMPT)
        self.assertIn("voice_check", SYSTEM_PROMPT)

        # End-to-end engine chat calling sample_my_messages before drafting
        mock = _ScriptedClient(
            [
                LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="tc_voice",
                            name="sample_my_messages",
                            arguments={"target": "顾明", "channel": "wechat"},
                        )
                    ],
                ),
                LLMResponse(content="建议先发两句定调：老顾，干股真给不了，按高阶梯佣金可以聊，今晚方便电话碰下？"),
            ]
        )
        eng = BetterMeEngine(self.ws, self.cfg, llm_client=mock)
        res = eng.chat("帮我起草一条回复顾明要15%干股的消息", channel="feishu")
        self.assertIn("老顾", res.reply)
        self.assertTrue(any(t.get("tool") == "sample_my_messages" for t in res.tool_trace))


if __name__ == "__main__":
    unittest.main()
