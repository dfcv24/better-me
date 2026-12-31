"""End-to-end test of the Phase 1 Single Autonomous Loop with scripted mock LLM."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from better_me.config import Config
from better_me.engine import BetterMeEngine
from better_me.ingest import ingest_text
from better_me.llm import AnthropicClient, GeminiClient, LLMResponse, OpenAICompatClient, ScriptedMockClient, ToolCall
from better_me.scheduler import deliver_due_outbox
from better_me.workspace import Workspace


class TestEngineEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Workspace(Path(self._tmp.name) / "ws")
        self.ws.init()
        self.cfg = Config(
            provider="mock",
            model="mock-v1",
            is_local_model=False,
            workspace_dir=self.ws.root,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_full_phase1_cycle_digest_threads_horizon_background_missing_tool_and_handoff(self) -> None:
        rel_meeting, _ = ingest_text(
            self.ws,
            "客户B也提了数据导出+审批需求。明天上午10点见王总，还没确认最终采购签字权。顺便今天中午吃的牛肉面挺咸的。",
            source="meeting_transcript",
            actor="other",
            title="客户B与明日会面",
        )
        rel_secret, _ = ingest_text(
            self.ws,
            "机密薪资结构草稿",
            source="manual",
            actor="user",
            title="机密薪资",
            sensitivity="local_only",
        )

        mock = ScriptedMockClient(
            responses=[
                # Step 1: Digest & compress memory (forgetting salty noodles!), update threads & horizon,
                # write background output, archive digested inbox item, attempt web fetch (hits capability_missing),
                # report missing capability, and schedule physical handoff for tomorrow's meeting!
                LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="c1",
                            name="write_file",
                            arguments={
                                "rel_path": "memory/recent.md",
                                "content": "# 近期脉络\n\n- 2026-12-23：客户A与客户B均提出导出+审批需求，可能具备产品化复用基础。（已忽略无关餐饮杂音）\n",
                            },
                        ),
                        ToolCall(
                            id="c2",
                            name="write_file",
                            arguments={
                                "rel_path": "threads.md",
                                "content": (
                                    "# 活线程与未来方向\n\n"
                                    "## 进行中 / 未完成事项（Active Threads）\n"
                                    "- [客户A/B 导出试点] 进度：已起草核实清单 outputs/export-check.md；待明日10点当面确认王总采购签字权。\n\n"
                                    "## 未来可做的事与探索方向（Horizons）\n"
                                    "- 评估将“审批+标准数据导出”收敛为可复用标准模块，替代逐家定制。\n"
                                ),
                            },
                        ),
                        ToolCall(
                            id="c3",
                            name="write_file",
                            arguments={
                                "rel_path": "outputs/export-check.md",
                                "content": "# 给产品负责人的三个核实问题\n1. 客户A和B的审批权限逻辑是否同一套？\n2. 现有导出是否支持逐笔明细？\n",
                            },
                        ),
                        ToolCall(
                            id="c4",
                            name="archive_inbox_item",
                            arguments={"inbox_rel_path": rel_meeting},
                        ),
                        ToolCall(
                            id="c5",
                            name="fetch_url",
                            arguments={"url": "https://example.com/competitor"},
                        ),
                        ToolCall(
                            id="c6",
                            name="queue_outbox_item",
                            arguments={
                                "kind": "physical_handoff",
                                "title": "明日10点见王总：当面确认采购签字权",
                                "body": "顺便问一句：试点通过后是您这边直接签采购，还是需要走集团采购？两版方案我已备好。",
                                "urgency": "high",
                                "deliver_after": "2026-12-24T09:00:00+08:00",
                                "related_thread": "客户A/B 导出试点",
                            },
                        ),
                    ],
                ),
                # Step 2: Notice fetch_url returned capability_missing -> report missing capability cleanly
                LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="c7",
                            name="report_missing_capability",
                            arguments={
                                "capability": "web_fetch",
                                "title": "竞品公开页面抓取受限（离线模式）",
                                "what_was_prepared": "已基于内部记录完成核实清单 outputs/export-check.md。",
                                "next_step_for_user": "如需自动抓取竞品页面，请在 .env 开启 BETTER_ME_ENABLE_WEB_FETCH=true。",
                                "related_thread": "客户A/B 导出试点",
                            },
                        )
                    ],
                ),
                # Step 3: Final reflection summary
                LLMResponse(
                    content="已完成本轮消化：压缩记录了客户A/B共性线索并遗忘了无关杂音；在 outputs/export-check.md 备好核实清单；已安排明早9点会前提醒你向王总确认签字权，并回报了 web_fetch 能力缺失。"
                ),
            ]
        )

        engine = BetterMeEngine(self.ws, self.cfg, llm_client=mock)
        res = engine.wake(trigger="nightly", current_time="2026-12-23T22:00:00+08:00")

        self.assertEqual(res.steps_used, 3)
        self.assertTrue(res.snapshot["committed"])
        self.assertEqual(res.privacy_blocked_inbox, [rel_secret])

        # Verify inbox item archived, local_only secret stayed untouched & never leaked to prompt
        self.assertNotIn("机密薪资结构草稿", mock.calls[0][1]["content"])
        self.assertEqual(len(self.ws.list_inbox()), 1)  # only unarchived local_only remains
        self.assertTrue(any("export-check.md" in p for p in self.ws.list_files("outputs")))
        self.assertTrue(self.ws.read_text("outputs/export-check.md").startswith("---\nactor: pa\n"))

        # Verify outbox timed delivery: at 22:30 only immediate missing_tool is due; at 09:05 next day physical_handoff is due!
        due_night = deliver_due_outbox(
            self.ws,
            self.cfg,
            now=datetime.fromisoformat("2026-12-23T22:30:00+08:00"),
        )
        self.assertEqual(len(due_night), 1)
        self.assertEqual(due_night[0]["kind"], "missing_tool")

        due_morning = deliver_due_outbox(
            self.ws,
            self.cfg,
            now=datetime.fromisoformat("2026-12-24T09:05:00+08:00"),
        )
        self.assertEqual(len(due_morning), 1)
        self.assertEqual(due_morning[0]["kind"], "physical_handoff")

        # Verify telemetry recorded
        runs = self.ws.read_telemetry("runs")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["trigger"], "nightly")

    def test_thinking_mode_payload_and_reasoning_content_passback(self) -> None:
        # 1. OpenAICompatClient sends thinking={"type": "enabled"} and captures reasoning_content
        captured_payloads: list[dict] = []

        def fake_post(url: str, headers: dict, payload: dict, timeout: int = 300) -> dict:
            captured_payloads.append(payload)
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "reasoning_content": "先检查工作区文件再决定如何压缩。",
                            "tool_calls": [
                                {
                                    "id": "call_r1",
                                    "type": "function",
                                    "function": {"name": "list_workspace_files", "arguments": "{}"},
                                }
                            ],
                        }
                    }
                ],
                "usage": {"total_tokens": 42},
            }

        client = OpenAICompatClient(
            base_url="https://api.deepseek.com/v1",
            api_key="test-key",
            model="deepseek-chat",
            thinking="enabled",
            reasoning_effort="high",
        )
        with patch("better_me.llm._post_json", side_effect=fake_post):
            resp = client.chat([{"role": "user", "content": "hi"}], [])

        self.assertEqual(captured_payloads[0]["thinking"], {"type": "enabled"})
        self.assertEqual(captured_payloads[0]["reasoning_effort"], "high")
        self.assertEqual(resp.reasoning_content, "先检查工作区文件再决定如何压缩。")
        self.assertEqual(len(resp.tool_calls), 1)

        # 2. Engine passes reasoning_content back on subsequent tool-call turns
        mock = ScriptedMockClient(
            responses=[
                LLMResponse(
                    content="",
                    reasoning_content="需要读取 memory 列表",
                    tool_calls=[ToolCall(id="c_think", name="list_workspace_files", arguments={"rel_dir": "memory"})],
                ),
                LLMResponse(content="思考完成"),
            ]
        )
        engine = BetterMeEngine(self.ws, self.cfg, llm_client=mock)
        res = engine.wake(trigger="thinking_test")
        self.assertEqual(res.steps_used, 2)
        second_turn_messages = mock.calls[1]
        assistant_msgs = [m for m in second_turn_messages if m.get("role") == "assistant"]
        self.assertGreaterEqual(len(assistant_msgs), 1)
        self.assertEqual(assistant_msgs[0].get("reasoning_content"), "需要读取 memory 列表")

    def test_interactive_chat_updates_state_and_persists_history(self) -> None:
        mock = ScriptedMockClient(
            responses=[
                LLMResponse(
                    content="",
                    reasoning_content="用户确认小风车已通，先更新 threads.md",
                    tool_calls=[
                        ToolCall(
                            id="chat_1",
                            name="write_file",
                            arguments={
                                "rel_path": "threads.md",
                                "content": "# 活线程\n\n## 近期已闭环\n- 小风车已调通。\n",
                            },
                        )
                    ],
                ),
                LLMResponse(content="收到，已经把小风车标记为已闭环了。"),
                LLMResponse(content="你刚才确认了小风车已调通，目前无需再跟进。"),
            ]
        )
        engine = BetterMeEngine(self.ws, self.cfg, llm_client=mock)
        r1 = engine.chat("小风车已经调通了", channel="feishu")
        self.assertEqual(r1.reply, "收到，已经把小风车标记为已闭环了。")
        self.assertTrue(r1.snapshot.get("committed"))
        self.assertIn("小风车已调通", self.ws.read_text("threads.md"))

        r2 = engine.chat("我刚才说啥来着？", channel="web")
        self.assertIn("小风车", r2.reply)
        sent_roles = [m["role"] for m in mock.calls[-1]]
        self.assertEqual(sent_roles[:4], ["system", "user", "assistant", "user"])

    def test_hot_cold_memory_tiering_keeps_topics_out_of_hot_prompt(self) -> None:
        topics_dir = self.ws.memory_dir / "topics"
        topics_dir.mkdir(parents=True, exist_ok=True)
        (topics_dir / "myboss-review.md").write_text("超级冗长的 MyBoss 逐行源码细节_COLD_ONLY_MARKER\n", encoding="utf-8")

        mock = ScriptedMockClient(responses=[LLMResponse(content="OK")])
        engine = BetterMeEngine(self.ws, self.cfg, llm_client=mock)
        engine.wake(trigger="tiering_test")
        prompt_sent = mock.calls[0][1]["content"]
        self.assertIn("memory/topics/myboss-review.md", prompt_sent)
        self.assertNotIn("COLD_ONLY_MARKER", prompt_sent)

    def test_chat_wake_unification_and_implicit_outbox_reaction(self) -> None:
        # Fresh undigested inbox item + delivered outbox item
        ingest_text(
            self.ws,
            "周三下午三点产品评审会改到四点，地点302。",
            source="feishu:im",
            actor="other",
            title="评审会改期",
        )
        outbox_item = self.ws.create_outbox_item(
            kind="physical_handoff",
            title="找老王确认报价底线",
            body="建议在周三前当面确认。",
            related_thread="报价底线",
        )
        outbox_item.status = "delivered"
        self.ws.save_outbox_item(outbox_item)

        mock = ScriptedMockClient(
            responses=[
                # Chat step 1: PA notices user resolved the outbox item in natural conversation
                LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="react_1",
                            name="record_outbox_reaction",
                            arguments={
                                "item_id": outbox_item.id,
                                "action": "done",
                                "note": "用户已和老王确认底线为 18 万",
                            },
                        )
                    ],
                ),
                # Chat step 2: reply to user
                LLMResponse(content="收到，已记下底线 18 万，并帮你关闭了老王这条待办提醒。"),
                # Wake 1: digests undigested chat history
                LLMResponse(content="已消化对话中关于报价底线 18 万的结论。"),
                # Wake 2: no new chat history should be fed again
                LLMResponse(content="本轮无新增对话。"),
            ]
        )
        engine = BetterMeEngine(self.ws, self.cfg, llm_client=mock)

        # 1. Chat sees fresh undigested inbox + records implicit outbox reaction
        chat_res = engine.chat("老王那边刚聊完了，底线 18 万，别再提醒我了。", channel="feishu")
        self.assertIn("18 万", chat_res.reply)
        chat_sys_prompt = mock.calls[0][0]["content"]
        self.assertIn("评审会改期", chat_sys_prompt)
        self.assertEqual(self.ws.get_outbox_item(outbox_item.id).status, "resolved")
        fb = self.ws.read_telemetry("feedback")
        self.assertEqual(len(fb), 1)
        self.assertTrue(fb[0].get("implicit"))
        self.assertEqual(fb[0]["action"], "done")

        # 2. First wake receives undigested chat history & advances watermark
        engine.wake(trigger="post_chat_1")
        wake1_prompt = mock.calls[2][1]["content"]
        self.assertIn("底线 18 万", wake1_prompt)
        self.assertIn("上次唤醒以来我们的直接对话", wake1_prompt)

        # 3. Second wake does NOT re-feed already-digested chat turns
        engine.wake(trigger="post_chat_2")
        wake2_prompt = mock.calls[3][1]["content"]
        self.assertNotIn("底线 18 万", wake2_prompt)

    def test_spawn_worker_isolated_execution_and_write_guard(self) -> None:
        mock = ScriptedMockClient(
            responses=[
                # Main brain step 1: delegates heavy comparison to isolated worker
                LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="main_spawn",
                            name="spawn_worker",
                            arguments={
                                "task": "整理方案A与方案B的优缺点并落盘",
                                "context": "方案A省成本，方案B上线快",
                                "output_filename": "compare-ab.md",
                            },
                        )
                    ],
                ),
                # Worker step 1: tries forbidden memory write + forbidden nested spawn + allowed outputs write
                LLMResponse(
                    content="",
                    reasoning_content="先尝试写入产物并验证沙箱隔离",
                    tool_calls=[
                        ToolCall(
                            id="w_bad_mem",
                            name="write_file",
                            arguments={"rel_path": "memory/recent.md", "content": "越权篡改记忆"},
                        ),
                        ToolCall(
                            id="w_bad_nest",
                            name="spawn_worker",
                            arguments={"task": "禁止递归派发"},
                        ),
                        ToolCall(
                            id="w_good_out",
                            name="write_file",
                            arguments={
                                "rel_path": "outputs/compare-ab.md",
                                "content": "# 方案 A vs B 对比\n\n建议短期先用方案B验证，中期切方案A。",
                            },
                        ),
                    ],
                ),
                # Worker step 2: finishes and returns concise summary to main brain
                LLMResponse(content="已完成对比，文档写入 outputs/compare-ab.md，建议先 B 后 A。"),
                # Main brain step 2: final wake summary
                LLMResponse(content="后台分身已完成对比报告 outputs/compare-ab.md。"),
            ]
        )
        engine = BetterMeEngine(self.ws, self.cfg, llm_client=mock)
        res = engine.wake(trigger="worker_test")

        self.assertEqual(res.steps_used, 2)
        self.assertIn("outputs/compare-ab.md", res.summary)

        # Forbidden writes were blocked; memory/recent.md untouched
        self.assertNotIn("越权篡改记忆", self.ws.read_text("memory/recent.md"))

        # Allowed outputs/compare-ab.md exists and has actor: pa provenance header
        out_text = self.ws.read_text("outputs/compare-ab.md")
        self.assertTrue(out_text.startswith("---\nactor: pa\n"))
        self.assertIn("方案 A vs B 对比", out_text)

        # Verify worker tool feedback actually contained permission_denied for the 2 illegal calls
        worker_second_turn = mock.calls[2]
        tool_msgs = {m["tool_call_id"]: m["content"] for m in worker_second_turn if m.get("role") == "tool"}
        self.assertIn("permission_denied", tool_msgs["w_bad_mem"])
        self.assertIn("permission_denied", tool_msgs["w_bad_nest"])
        self.assertIn('"ok": true', tool_msgs["w_good_out"])

    def test_default_context_window_is_1m_and_compacts_at_750k(self) -> None:
        self.assertEqual(self.cfg.context_limit_tokens, 1_000_000)
        self.assertEqual(self.cfg.compact_threshold_tokens, 750_000)
        loaded = Config.load(env_file=Path(self._tmp.name) / "nonexistent.env")
        self.assertEqual(loaded.context_limit_tokens, 1_000_000)
        self.assertEqual(loaded.compact_threshold_tokens, 750_000)

    def test_unlimited_steps_and_auto_compaction_at_threshold(self) -> None:
        # 1. Chat runs >12 steps with NO hard step limit
        twelve_tool_steps = [
            LLMResponse(
                content="",
                tool_calls=[ToolCall(id=f"s{i}", name="list_workspace_files", arguments={"rel_dir": "memory"})],
            )
            for i in range(12)
        ] + [LLMResponse(content="完成了全部 12 步查询，没有被步数上限打断。")]

        mock_long = ScriptedMockClient(responses=twelve_tool_steps)
        engine_long = BetterMeEngine(self.ws, self.cfg, llm_client=mock_long)
        chat_res = engine_long.chat("帮我彻底盘一遍所有记忆目录", channel="feishu")
        self.assertEqual(chat_res.steps_used, 13)
        self.assertIn("12 步查询", chat_res.reply)

        # 2. Context crosses compact_threshold_tokens -> auto-compacts while preserving atomic tool turns
        big_cfg = Config(
            provider="mock",
            model="mock-v1",
            is_local_model=False,
            workspace_dir=self.ws.root,
            context_limit_tokens=8000,
            compact_threshold_tokens=5500,
        )
        # Create a note with ~1400 CJK chars so Turn 1 stays under 5000, Turn 2 crosses 5000 before Turn 3
        (self.ws.outputs_dir / "big-note.md").write_text(
            "---\nactor: pa\n---\n\n" + ("这是一段用于测试自动上下文压缩的长调研笔记内容。" * 60),
            encoding="utf-8",
        )
        mock_compact = ScriptedMockClient(
            responses=[
                # Turn 1: read big-note.md
                LLMResponse(
                    content="",
                    tool_calls=[ToolCall(id="c_big_1", name="read_file", arguments={"rel_path": "outputs/big-note.md"})],
                    usage={"prompt_tokens": 2500},
                ),
                # Turn 2: read big-note.md again -> total context now crosses 5000 tokens before Turn 3
                LLMResponse(
                    content="",
                    tool_calls=[ToolCall(id="c_big_2", name="read_file", arguments={"rel_path": "outputs/big-note.md"})],
                    usage={"prompt_tokens": 4100},
                ),
                # Compaction LLM call (tools=[]): returns concise working summary
                LLMResponse(content="已读取 outputs/big-note.md 两轮，关键事实已提取，准备输出最终总结。"),
                # Turn 3: main loop continues after compaction and finishes cleanly
                LLMResponse(content="压缩后继续完成：所有要点已整理完毕。"),
            ]
        )
        engine_compact = BetterMeEngine(self.ws, big_cfg, llm_client=mock_compact)
        wake_res = engine_compact.wake(trigger="compaction_test")

        self.assertEqual(wake_res.compactions, 1)
        self.assertIn("压缩后继续完成", wake_res.summary)

        # Verify the compacted message list passed to Turn 3 contains the checkpoint summary and has NO orphaned tool msgs
        final_call_msgs = mock_compact.calls[-1]
        self.assertTrue(any("上下文自动压缩摘要" in str(m.get("content", "")) for m in final_call_msgs))
        for idx, msg in enumerate(final_call_msgs):
            if msg.get("role") == "tool":
                prev_roles = [m.get("role") for m in final_call_msgs[:idx]]
                self.assertIn("assistant", prev_roles)

    def test_cloud_redaction_covers_chat_history_user_msg_outbox_and_feedback(self) -> None:
        secret_key = "sk-live-secret99998888777766665555"
        secret_db = "postgres://admin:topsecret99@10.0.0.9:5432/prod"
        item = self.ws.create_outbox_item(kind="briefing", title="含密钥通知", body=f"DB={secret_db}")
        item.status = "delivered"
        self.ws.save_outbox_item(item)
        self.ws.append_telemetry("feedback", {"action": "reply", "title": "t", "note": f"KEY={secret_key}"})

        mock = ScriptedMockClient(
            responses=[
                LLMResponse(content="收到，已记住。"),
                LLMResponse(content="好的。"),
                LLMResponse(content="唤醒消化完成。"),
            ]
        )
        engine = BetterMeEngine(self.ws, self.cfg, llm_client=mock)
        engine.chat(f"临时贴个 key {secret_key}", channel="feishu")
        engine.chat("继续聊", channel="feishu")
        engine.wake(trigger="redaction_check")

        # Every single prompt sent to cloud LLM must have redacted both secrets
        for call_msgs in mock.calls:
            blob = "\n".join(str(m.get("content", "")) for m in call_msgs)
            self.assertNotIn(secret_key, blob)
            self.assertNotIn("topsecret99", blob)

    def test_cold_start_inbox_batching_and_wake_sees_delivered_outbox_and_chat_mutations(self) -> None:
        # Create 45 inbox items -> exceeds single-batch cap of 40
        for i in range(45):
            ingest_text(
                self.ws,
                f"历史冷启动记录编号 {i:02d}",
                source="feishu:im",
                actor="other",
                title=f"hist-{i:02d}",
            )
        delivered = self.ws.create_outbox_item(kind="decision", title="是否签约方案B", body="请确认")
        delivered.status = "delivered"
        self.ws.save_outbox_item(delivered)

        mock = ScriptedMockClient(
            responses=[
                # Chat modifies threads.md
                LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="ch_w",
                            name="write_file",
                            arguments={"rel_path": "threads.md", "content": "# 活线程\n- 已确认签约方案B\n"},
                        )
                    ],
                ),
                LLMResponse(content="已更新 threads.md。"),
                # Wake runs on batch 1 of 45
                LLMResponse(content="已消化首批 40 条。"),
            ]
        )
        engine = BetterMeEngine(self.ws, self.cfg, llm_client=mock)
        engine.chat("确认签约方案B", channel="feishu")

        wake_res = engine.wake(trigger="bootstrap_batch")
        self.assertEqual(wake_res.remaining_inbox_count, 5)
        wake_prompt = mock.calls[-1][1]["content"]
        self.assertIn("还有 5 条待下一批自动继续消化", wake_prompt)
        self.assertIn("已实时更新: threads.md", wake_prompt)
        self.assertIn("是否签约方案B", wake_prompt)

    def test_chat_async_spawn_worker_returns_immediately_and_writes_outbox(self) -> None:
        chat_responses = [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="async_sp",
                        name="spawn_worker",
                        arguments={
                            "task": "深度对比三家供应商方案",
                            "output_filename": "vendor-compare.md",
                            "async_mode": True,
                        },
                    )
                ],
            ),
            LLMResponse(content="已派后台分身去深度对比，完成后会自动推送给你。"),
        ]
        worker_responses = [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="bg_w1",
                        name="write_file",
                        arguments={"rel_path": "outputs/vendor-compare.md", "content": "# 供应商对比\n推荐方案A。"},
                    )
                ],
            ),
            LLMResponse(content="三家对比已完成，推荐方案A，详见 outputs/vendor-compare.md。"),
        ]

        class _RoutingMock:
            def chat(self, messages, tools, *, temperature=0.2):
                sys_txt = str(messages[0].get("content", ""))
                if "Ephemeral Worker" in sys_txt:
                    return worker_responses.pop(0)
                return chat_responses.pop(0)

        engine = BetterMeEngine(self.ws, self.cfg, llm_client=_RoutingMock())
        chat_res = engine.chat("帮我深度对比一下三家供应商", channel="feishu")
        self.assertIn("已派后台分身", chat_res.reply)
        self.assertEqual(len(engine._bg_workers), 1)
        engine._bg_workers[0].join(timeout=5)
        self.assertFalse(engine._bg_workers[0].is_alive())

        self.assertIn("推荐方案A", self.ws.read_text("outputs/vendor-compare.md"))
        pending = self.ws.list_outbox(status="pending")
        self.assertEqual(len(pending), 1)
        self.assertIn("后台调研完成", pending[0].title)
        self.assertIn("outputs/vendor-compare.md", pending[0].body)

    def test_anthropic_and_gemini_clients_handle_parallel_tools_and_adjacent_users(self) -> None:
        # 1. Gemini merges consecutive tool responses into ONE user turn & generates unique call IDs
        gem_payloads: list[dict] = []

        def fake_gem_post(url: str, headers: dict, payload: dict, timeout: int = 300) -> dict:
            gem_payloads.append(payload)
            return {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"functionCall": {"name": "read_file", "args": {"rel_path": "a.md"}}},
                                {"functionCall": {"name": "read_file", "args": {"rel_path": "b.md"}}},
                            ]
                        }
                    }
                ]
            }

        gem = GeminiClient(base_url="https://generativelanguage.googleapis.com", api_key="k", model="gemini-2.5-pro")
        with patch("better_me.llm._post_json", side_effect=fake_gem_post):
            r1 = gem.chat([{"role": "user", "content": "hi"}], [])
            r2 = gem.chat(
                [
                    {"role": "user", "content": "hi"},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {"id": r1.tool_calls[0].id, "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
                            {"id": r1.tool_calls[1].id, "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
                        ],
                    },
                    {"role": "tool", "tool_call_id": r1.tool_calls[0].id, "name": "read_file", "content": '{"ok": true}'},
                    {"role": "tool", "tool_call_id": r1.tool_calls[1].id, "name": "read_file", "content": '{"ok": true}'},
                ],
                [],
            )
        self.assertNotEqual(r1.tool_calls[0].id, r2.tool_calls[0].id)
        second_contents = gem_payloads[1]["contents"]
        self.assertEqual([c["role"] for c in second_contents], ["user", "model", "user"])
        self.assertEqual(len(second_contents[2]["parts"]), 2)

        # 2. Anthropic merges consecutive user turns & supports thinking + high max_tokens
        anth_payloads: list[dict] = []

        def fake_anth_post(url: str, headers: dict, payload: dict, timeout: int = 300) -> dict:
            anth_payloads.append(payload)
            return {"content": [{"type": "thinking", "thinking": "分析中"}, {"type": "text", "text": "完成"}]}

        anth = AnthropicClient(base_url="https://api.anthropic.com", api_key="k", model="claude-sonnet-4", thinking="enabled")
        with patch("better_me.llm._post_json", side_effect=fake_anth_post):
            aresp = anth.chat(
                [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "msg 1"},
                    {"role": "user", "content": "msg 2"},
                ],
                [],
            )
        self.assertEqual(aresp.content, "完成")
        self.assertEqual(aresp.reasoning_content, "分析中")
        self.assertGreaterEqual(anth_payloads[0]["max_tokens"], 16384)
        self.assertIn("thinking", anth_payloads[0])
        self.assertNotIn("temperature", anth_payloads[0])
        self.assertEqual(len(anth_payloads[0]["messages"]), 1)
        self.assertEqual(len(anth_payloads[0]["messages"][0]["content"]), 2)

    def test_usage_telemetry_and_silent_heartbeat_skips_dirty_commit(self) -> None:
        from better_me.llm import normalize_usage

        # Cross-provider disjoint usage normalization: cached_input_tokens, input_tokens (uncached), output_tokens
        u_ds = normalize_usage(
            {
                "prompt_tokens": 1200,
                "completion_tokens": 300,
                "prompt_cache_hit_tokens": 800,
                "prompt_cache_miss_tokens": 400,
                "completion_tokens_details": {"reasoning_tokens": 120},
                "total_tokens": 1500,
            }
        )
        self.assertEqual(u_ds["cached_input_tokens"], 800)
        self.assertEqual(u_ds["input_tokens"], 400)
        self.assertEqual(u_ds["output_tokens"], 300)
        self.assertEqual(u_ds["reasoning_tokens"], 120)
        self.assertEqual(u_ds["total_tokens"], 1500)

        # OpenAI-style prompt_tokens includes cached_tokens -> uncached = prompt - cached
        u_oai = normalize_usage(
            {
                "prompt_tokens": 1000,
                "completion_tokens": 200,
                "prompt_tokens_details": {"cached_tokens": 700},
            }
        )
        self.assertEqual((u_oai["cached_input_tokens"], u_oai["input_tokens"], u_oai["output_tokens"], u_oai["total_tokens"]), (700, 300, 200, 1200))

        # Anthropic: input_tokens is already uncached (+ cache_creation_input_tokens); cache_read_input_tokens is cached
        u_anth = normalize_usage(
            {
                "input_tokens": 500,
                "cache_creation_input_tokens": 100,
                "cache_read_input_tokens": 400,
                "output_tokens": 150,
            }
        )
        self.assertEqual((u_anth["cached_input_tokens"], u_anth["input_tokens"], u_anth["output_tokens"], u_anth["total_tokens"]), (400, 600, 150, 1150))

        # Gemini: promptTokenCount includes cachedContentTokenCount -> uncached = 700 - 300 = 400
        u_gem = normalize_usage(
            {
                "promptTokenCount": 700,
                "candidatesTokenCount": 200,
                "cachedContentTokenCount": 300,
                "thoughtsTokenCount": 50,
            }
        )
        self.assertEqual((u_gem["cached_input_tokens"], u_gem["input_tokens"], u_gem["output_tokens"], u_gem["reasoning_tokens"]), (300, 400, 200, 50))

        # Silent heartbeat with empty inbox/chat & zero mutations skips git commit and logs usage + duration_ms
        self.ws.init()
        commits_before = len(self.ws.recent_commits(limit=50))
        mock = ScriptedMockClient(
            [
                LLMResponse(
                    content="静默轮：无新变化。",
                    usage={"prompt_tokens": 1000, "completion_tokens": 40, "prompt_cache_hit_tokens": 600},
                )
            ]
        )
        engine = BetterMeEngine(self.ws, self.cfg, llm_client=mock)
        res = engine.wake(trigger="heartbeat", current_time="2026-12-28T11:00:00+08:00")
        self.assertFalse(res.mutated_workspace)
        self.assertFalse(res.snapshot["committed"])
        self.assertEqual(len(self.ws.recent_commits(limit=50)), commits_before)
        self.assertEqual(res.usage["cached_input_tokens"], 600)
        self.assertEqual(res.usage["input_tokens"], 400)
        self.assertEqual(res.usage["output_tokens"], 40)
        self.assertGreaterEqual(res.duration_ms, 0)
        # Heartbeat prompt includes explicit anti-empty-polling instruction
        user_prompt = mock.calls[0][1]["content"]
        self.assertIn("不要修改任何文件", user_prompt)

        runs = self.ws.read_telemetry("runs", limit=5)
        self.assertEqual(runs[-1]["usage"]["cached_input_tokens"], 600)
        self.assertEqual(runs[-1]["usage"]["input_tokens"], 400)
        self.assertEqual(runs[-1]["usage"]["output_tokens"], 40)
        self.assertIn("duration_ms", runs[-1])

        # Chat also persists usage + duration_ms
        chat_mock = ScriptedMockClient(
            [LLMResponse(content="秒回确认。", usage={"prompt_tokens": 400, "completion_tokens": 25})]
        )
        chat_engine = BetterMeEngine(self.ws, self.cfg, llm_client=chat_mock)
        cres = chat_engine.chat("收到", channel="feishu")
        self.assertEqual(cres.usage["cached_input_tokens"], 0)
        self.assertEqual(cres.usage["input_tokens"], 400)
        self.assertEqual(cres.usage["output_tokens"], 25)
        hist = self.ws.read_telemetry("chat_history", limit=5)
        self.assertEqual(hist[-1]["usage"]["total_tokens"], 425)
        self.assertIn("duration_ms", hist[-1])

    def test_thinking_strip_and_chat_external_action_avoids_duplicate_outbox_push(self) -> None:
        from unittest.mock import patch
        from better_me.llm import GeminiClient, OpenAICompatClient, extract_inline_thinking

        # 1. Inline <think> stripping & Gemini thought part filtering
        clean, thought = extract_inline_thinking("<think>先核对一下数据</think>\n最终结论：维持 32 万底线。")
        self.assertEqual(clean, "最终结论：维持 32 万底线。")
        self.assertEqual(thought, "先核对一下数据")

        oa = OpenAICompatClient(base_url="https://api.example.com/v1", api_key="k", model="r1")
        with patch(
            "better_me.llm._post_json",
            return_value={
                "choices": [
                    {"message": {"role": "assistant", "content": "<think>内部推理</think>直接结论。"}}
                ]
            },
        ):
            oa_resp = oa.chat([{"role": "user", "content": "hi"}], [])
        self.assertEqual(oa_resp.content, "直接结论。")
        self.assertEqual(oa_resp.reasoning_content, "内部推理")

        gem = GeminiClient(base_url="https://generativelanguage.googleapis.com", api_key="k", model="gemini-2.5-pro")
        with patch(
            "better_me.llm._post_json",
            return_value={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "这是后台思考过程", "thought": True},
                                {"text": "这是给用户看的正文。"},
                            ]
                        }
                    }
                ]
            },
        ):
            gem_resp = gem.chat([{"role": "user", "content": "hi"}], [])
        self.assertEqual(gem_resp.content, "这是给用户看的正文。")
        self.assertEqual(gem_resp.reasoning_content, "这是后台思考过程")

        # 2. request_external_action invoked during live chat marks immediate draft as delivered so outbox doesn't double-push
        self.ws.init()
        mock = ScriptedMockClient(
            [
                LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="call_ext_1",
                            name="request_external_action",
                            arguments={
                                "channel": "feishu",
                                "target": "小王",
                                "summary": "发飞书给小王催办老张权限",
                                "draft_content": "小王，今晚盯一下老张把权限批下来。",
                                "reason": "周五前交付 A 客户 Demo",
                            },
                        )
                    ],
                ),
                LLMResponse(content="草稿已准备好，确认后你发给小王即可：\n\n> 小王，今晚盯一下老张把权限批下来。"),
            ]
        )
        engine = BetterMeEngine(self.ws, self.cfg, llm_client=mock)
        cres = engine.chat("帮我给小王起草一条催老张权限的飞书", channel="feishu")
        self.assertIn("小王", cres.reply)
        self.assertEqual(self.ws.list_outbox(status="pending"), [])
        delivered_items = self.ws.list_outbox(status="delivered")
        self.assertEqual(len(delivered_items), 1)
        self.assertEqual(delivered_items[0].kind, "external_action_approval")
        self.assertIn("飞书 · 小王", delivered_items[0].body)
        self.assertNotIn("`feishu`", delivered_items[0].body)

    def test_telemetry_records_tool_steps_and_files_modified_with_redaction(self) -> None:
        self.ws.init()
        mock = ScriptedMockClient(
            [
                LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="c_search",
                            name="search_workspace",
                            arguments={"query": "sk-secret1234567890abcdef123456"},
                        ),
                        ToolCall(
                            id="c_write",
                            name="write_file",
                            arguments={"rel_path": "outputs/note.md", "content": "调研结论"},
                        ),
                    ],
                ),
                LLMResponse(content="已完成后台调研并落盘。"),
            ]
        )
        engine = BetterMeEngine(self.ws, self.cfg, llm_client=mock)
        engine.wake(trigger="manual")

        runs = self.ws.read_telemetry("runs", limit=5)
        self.assertEqual(len(runs), 1)
        rec = runs[0]
        self.assertEqual(rec["files_modified"], ["outputs/note.md"])
        self.assertEqual(len(rec["tool_steps"]), 2)
        self.assertEqual(rec["tool_steps"][0]["tool"], "search_workspace")
        self.assertNotIn("sk-secret1234567890abcdef123456", rec["tool_steps"][0]["detail"])
        self.assertEqual(rec["tool_steps"][1]["tool"], "write_file")
        self.assertIn("outputs/note.md", rec["tool_steps"][1]["detail"])

    def test_inbox_item_is_never_silently_truncated_in_prompt(self) -> None:
        self.ws.init()
        lines = [f"- [2026-12-28 10:00:{i % 60:02d}] 同事: 第 {i} 条重点讨论 " + ("要" * 30) for i in range(1, 601)]
        rel, created = ingest_text(
            self.ws,
            "# 微信群聊：核心4人小群\n\n" + "\n".join(lines),
            source="wechat:im",
            actor="other",
            title="core-small-group",
        )
        self.assertTrue(created)

        captured_prompts: list[str] = []

        class CapturingClient:
            def chat(self, messages, tools, temperature=0.2):
                captured_prompts.append(str(messages[-1].get("content", "")))
                return LLMResponse(content="已完整通读核心小群。")

        engine = BetterMeEngine(self.ws, self.cfg, llm_client=CapturingClient())
        engine.wake(trigger="inbox_event")

        self.assertEqual(len(captured_prompts), 1)
        self.assertIn("第 1 条重点讨论", captured_prompts[0])
        self.assertIn("第 300 条重点讨论", captured_prompts[0])
        self.assertIn("第 600 条重点讨论", captured_prompts[0])
        self.assertNotIn("中间省略", captured_prompts[0])

    def test_gemini_and_openai_compat_preserve_thought_signatures_and_retry_remote_disconnect(self) -> None:
        import http.client
        import io
        from better_me.llm import _post_json

        # 1. Native GeminiClient + BetterMeEngine preserves thoughtSignature & raw thought/functionCall parts across turns
        self.ws.init()
        gem_payloads: list[dict] = []

        def fake_gem_post(url: str, headers: dict, payload: dict, timeout: int = 300) -> dict:
            gem_payloads.append(payload)
            if len(gem_payloads) == 1:
                return {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"text": "先看下工作区文件", "thought": True},
                                    {
                                        "functionCall": {"name": "list_workspace_files", "args": {"rel_dir": "."}},
                                        "thoughtSignature": "SIG_GEMINI_NATIVE_001",
                                    },
                                ],
                            }
                        }
                    ],
                    "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 20},
                }
            return {
                "candidates": [{"content": {"role": "model", "parts": [{"text": "已完成检查。"}]}}],
                "usageMetadata": {"promptTokenCount": 140, "candidatesTokenCount": 10},
            }

        gem = GeminiClient(base_url="https://generativelanguage.googleapis.com", api_key="k", model="gemini-2.5-pro")
        with patch("better_me.llm._post_json", side_effect=fake_gem_post):
            eng = BetterMeEngine(self.ws, self.cfg, llm_client=gem)
            res = eng.wake(trigger="manual")

        self.assertEqual(res.steps_used, 2)
        self.assertEqual(len(gem_payloads), 2)
        model_turn = [c for c in gem_payloads[1]["contents"] if c["role"] == "model"][0]
        fc_parts = [p for p in model_turn["parts"] if "functionCall" in p]
        self.assertEqual(len(fc_parts), 1)
        self.assertEqual(fc_parts[0]["thoughtSignature"], "SIG_GEMINI_NATIVE_001")
        self.assertEqual(model_turn["parts"][0].get("thought"), True)

        # 2. OpenAICompatClient + BetterMeEngine preserves extra_content.google.thought_signature & reasoning_details
        oa_payloads: list[dict] = []

        def fake_oa_post(url: str, headers: dict, payload: dict, timeout: int = 300) -> dict:
            oa_payloads.append(payload)
            if len(oa_payloads) == 1:
                return {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "reasoning_details": [{"type": "reasoning.encrypted", "data": "ENC_SIG"}],
                                "tool_calls": [
                                    {
                                        "id": "call_g1",
                                        "type": "function",
                                        "function": {"name": "list_workspace_files", "arguments": "{}"},
                                        "extra_content": {"google": {"thought_signature": "SIG_OA_GEMINI_002"}},
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"total_tokens": 50},
                }
            return {
                "choices": [{"message": {"role": "assistant", "content": "OpenAI-compat Gemini OK"}}],
                "usage": {"total_tokens": 20},
            }

        oa = OpenAICompatClient(base_url="https://generativelanguage.googleapis.com/v1beta/openai", api_key="k", model="gemini-2.5-pro")
        with patch("better_me.llm._post_json", side_effect=fake_oa_post):
            eng2 = BetterMeEngine(self.ws, self.cfg, llm_client=oa)
            res2 = eng2.wake(trigger="manual")

        self.assertEqual(res2.steps_used, 2)
        second_msgs = oa_payloads[1]["messages"]
        asst_msgs = [m for m in second_msgs if m.get("role") == "assistant"]
        self.assertEqual(len(asst_msgs), 1)
        self.assertNotIn("_provider_meta", asst_msgs[0])
        self.assertEqual(asst_msgs[0]["reasoning_details"], [{"type": "reasoning.encrypted", "data": "ENC_SIG"}])
        self.assertEqual(
            asst_msgs[0]["tool_calls"][0]["extra_content"]["google"]["thought_signature"],
            "SIG_OA_GEMINI_002",
        )

        # 3. _post_json retries transient http.client.RemoteDisconnected and recovers cleanly
        attempts = {"n": 0}
        sleeps: list[float] = []

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def flaky_urlopen(req, timeout=300):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise http.client.RemoteDisconnected("Remote end closed connection without response")
            return _FakeResp(b'{"ok": true}')

        with patch("better_me.llm.urllib.request.urlopen", side_effect=flaky_urlopen):
            out = _post_json("https://example.invalid/v1/chat", {}, {"a": 1}, max_retries=3, sleep_fn=sleeps.append)

        self.assertEqual(out, {"ok": True})
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(sleeps, [1.5, 3.0])

    def test_post_json_redacts_url_api_key_on_http_and_network_errors(self) -> None:
        import io
        import urllib.error
        from better_me.llm import LLMError, _post_json

        secret_key = "AQ.TEST_FAKE_GEMINI_KEY_9876543210"
        target_url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-4-helium:generateContent?key={secret_key}&foo=bar"

        # 1. HTTP 402 error raises LLMError (subclass of RuntimeError) with redacted URL
        err_payload = b'{"error": {"code": 402, "message": "Your prepayment credits are depleted."}}'

        def raise_402(req, timeout=300):
            raise urllib.error.HTTPError(
                target_url, 402, "Payment Required", {}, io.BytesIO(err_payload)
            )

        with patch("better_me.llm.urllib.request.urlopen", side_effect=raise_402):
            with self.assertRaises(LLMError) as ctx:
                _post_json(target_url, {}, {"a": 1}, max_retries=0)

        self.assertIsInstance(ctx.exception, RuntimeError)
        self.assertEqual(ctx.exception.status_code, 402)
        self.assertFalse(ctx.exception.is_network_error)
        self.assertNotIn(secret_key, str(ctx.exception))
        self.assertIn("key=[REDACTED]", str(ctx.exception))
        self.assertIn("foo=bar", str(ctx.exception))

        # 2. Network error also redacts URL key
        def raise_net(req, timeout=300):
            raise TimeoutError("timed out")

        with patch("better_me.llm.urllib.request.urlopen", side_effect=raise_net):
            with self.assertRaises(LLMError) as ctx2:
                _post_json(target_url, {}, {"a": 1}, max_retries=0)

        self.assertIsNone(ctx2.exception.status_code)
        self.assertTrue(ctx2.exception.is_network_error)
        self.assertNotIn(secret_key, str(ctx2.exception))
        self.assertIn("key=[REDACTED]", str(ctx2.exception))

    def test_trim_oversized_tool_payloads_strictly_shrinks_cjk_output(self) -> None:
        from better_me.engine import estimate_text_tokens

        huge_cjk = "中文内容测试" * 500  # 3000 CJK chars == 3000 tokens
        msgs = [{"role": "tool", "tool_call_id": "c1", "name": "read_file", "content": huge_cjk}]
        trimmed = BetterMeEngine._trim_oversized_tool_payloads(msgs, target_tokens=4000)
        new_content = trimmed[0]["content"]
        self.assertLess(len(new_content), len(huge_cjk))
        self.assertLess(estimate_text_tokens(new_content), 1000)

    def test_shadow_prediction_outcomes_pocket_outbox_and_symmetric_feedback(self) -> None:
        import io
        from contextlib import redirect_stdout
        from better_me.cli import main as cli_main

        self.ws.init()
        # Write a background artifact so chat() sees recent_outputs
        (self.ws.outputs_dir / "20261229-wan3-key-check.md").write_text("# wan3 key 排查\n", encoding="utf-8")

        mock = ScriptedMockClient(
            responses=[
                # Wake 1: records a shadow prediction in memory/predictions.md AND queues an `on_next_chat` pocket item
                LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="w1_pred",
                            name="write_file",
                            arguments={
                                "rel_path": "memory/predictions.md",
                                "content": "# 影子预判\n- 2026-12-29｜啄米子 key：猜测试后老 key 确实权限不足，需切新 key。\n",
                            },
                        ),
                        ToolCall(
                            id="w1_pocket",
                            name="queue_outbox_item",
                            arguments={
                                "kind": "deliverable",
                                "title": "啄米 5 个 key 权限对比",
                                "body": "已整理好 5 个 key 权限边界，见 outputs/20261229-wan3-key-check.md",
                                "delivery_mode": "on_next_chat",
                            },
                        ),
                    ],
                ),
                LLMResponse(content="后台已备好料揣进兜里并记下预判。"),
                # Chat: sees pocket_outbox + recent_outputs, brings it up & closes via record_outbox_reaction,
                # plus logs a missed_alert outcome and a prediction_check hit!
                LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="c1_oc_hit",
                            name="record_outcome",
                            arguments={
                                "kind": "prediction_check",
                                "topic": "啄米子 key 排查",
                                "predicted_at": "2026-12-29",
                                "prediction": "老 key 权限不足需切新 key",
                                "actual": "实测最老 key 不行，其他 key 可以",
                                "verdict": "hit",
                                "lesson": "实测判断准确",
                            },
                        ),
                        ToolCall(
                            id="c1_oc_miss",
                            name="record_outcome",
                            arguments={
                                "kind": "missed_alert",
                                "topic": "老 key 异常提醒",
                                "predicted_at": "2026-12-29",
                                "prediction": "两小时前已看出老 key 报权限错，但憋着没说，api_key=sk-test1234567890abcdef1234",
                                "actual": "本人自己排查完才问",
                                "verdict": "missed_alert",
                                "lesson": "线上阻塞类线索应主动推或放进兜里",
                            },
                        ),
                    ],
                ),
                LLMResponse(content="顺便提一句，啄米那 5 个 key 的权限对比我已经放工作区了。"),
                # Wake 2: verifies recent_outcomes AND mirrored missed_alert in recent_feedback are injected!
                LLMResponse(content="已看到近期对账与漏报反馈。"),
            ]
        )

        engine = BetterMeEngine(self.ws, self.cfg, llm_client=mock)
        w1 = engine.wake(trigger="manual")
        self.assertIn("揣进兜里", w1.summary)
        # Pocket item must NOT be due for proactive push!
        self.assertEqual(self.ws.due_outbox_items(), [])
        all_ob = self.ws.list_outbox(status="pending")
        self.assertEqual(len(all_ob), 1)
        self.assertEqual(all_ob[0].delivery_mode, "on_next_chat")

        # Chat sees pocket item AND recent_outputs
        c1 = engine.chat("下午好", channel="feishu")
        self.assertIn("顺便提一句", c1.reply)
        chat_sys = mock.calls[2][0]["content"]
        self.assertIn("兜里备料（on_next_chat", chat_sys)
        self.assertIn("啄米 5 个 key 权限对比", chat_sys)
        self.assertIn("outputs/20261229-wan3-key-check.md", chat_sys)

        # Outcomes written immutably with cloud secret redaction, and missed_alert mirrored to feedback.jsonl
        stat = self.ws.summarize_outcomes()
        self.assertEqual(stat["total"], 2)
        self.assertEqual(stat["hit"], 1)
        self.assertEqual(stat["missed_alert"], 1)
        self.assertNotIn("sk-test1234567890", stat["recent"][1]["prediction"])
        self.assertIn("[REDACTED_", stat["recent"][1]["prediction"])

        fb = self.ws.read_telemetry("feedback", limit=10)
        self.assertTrue(any(f.get("action") == "missed_alert" for f in fb))

        # Wake 2 prompt surfaces both recent_outcomes AND mirrored missed_alert in recent_feedback
        engine.wake(trigger="manual")
        wake2_user = mock.calls[4][1]["content"]
        self.assertIn("近期现实对账记录", wake2_user)
        self.assertIn("啄米子 key 排查", wake2_user)
        self.assertIn("missed_alert", wake2_user)

        # CLI `bm outcomes` and `bm status` surface the scorecard cleanly
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["--workspace", str(self.ws.root), "outcomes"])
        self.assertEqual(code, 0)
        out_txt = buf.getvalue()
        self.assertIn("hit=1", out_txt)
        self.assertIn("missed_alert=1", out_txt)
        self.assertIn("啄米子 key 排查", out_txt)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            code2 = cli_main(["--workspace", str(self.ws.root), "status"])
        self.assertEqual(code2, 0)
        self.assertIn("pocket (on_next_chat)", buf2.getvalue())
        self.assertIn("Outcomes", buf2.getvalue())

    def test_prompts_enforce_one_screen_concise_judgments(self) -> None:
        from better_me.prompts import CHAT_SYSTEM_PROMPT, SYSTEM_PROMPT

        # Guard against regressions like d83e38e dropping reply length & anti-bloat rules
        self.assertIn("一屏可读", CHAT_SYSTEM_PROMPT)
        self.assertIn("100–250 字", CHAT_SYSTEM_PROMPT)
        self.assertIn("不超过 ~400 字", CHAT_SYSTEM_PROMPT)
        self.assertIn("嵌套列表", CHAT_SYSTEM_PROMPT)
        self.assertIn("说完直接收尾", CHAT_SYSTEM_PROMPT)
        self.assertIn("一屏可读", SYSTEM_PROMPT)
        self.assertIn("150–350 字", SYSTEM_PROMPT)

    def test_realtime_fast_lane_isolated_from_bootstrap_in_wake_and_chat(self) -> None:
        from better_me.ingest import ingest_text

        self.ws.init()
        b_old, _ = ingest_text(
            self.ws, "两个月前的历史群聊", source="feishu:im", actor="other", title="hist-oct",
            timestamp="2026-10-15T10:00:00+08:00", tags=["bootstrap"],
        )
        b_recent, _ = ingest_text(
            self.ws, "昨天的历史群聊", source="feishu:im", actor="other", title="hist-dec29",
            timestamp="2026-12-29T18:00:00+08:00", tags=["bootstrap"],
        )
        rt_urgent, _ = ingest_text(
            self.ws, "今天 11:02 顾明 60 天账期分歧急讯", source="feishu:im", actor="other", title="rt-urgent",
            timestamp="2026-12-30T11:02:00+08:00",
        )

        mock = ScriptedMockClient([
            # 1. Live chat reply
            LLMResponse(content="收到，刚看到顾明账期分歧。"),
            # 2. Wake batch 1 (fast lane: real-time ONLY) -> archives rt_urgent
            LLMResponse(
                content="",
                tool_calls=[ToolCall(id="tc1", name="archive_inbox_item", arguments={"inbox_rel_path": rt_urgent})],
            ),
            LLMResponse(content="已优先消化实时急讯。"),
            # 3. Wake batch 2 (bootstrap newest-first: dec29 before oct15)
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(id="tc2", name="archive_inbox_item", arguments={"inbox_rel_path": b_recent}),
                    ToolCall(id="tc3", name="archive_inbox_item", arguments={"inbox_rel_path": b_old}),
                ],
            ),
            LLMResponse(content="已消化历史冷启动。"),
        ])
        engine = BetterMeEngine(self.ws, self.cfg, llm_client=mock)

        # Live chat must ONLY surface real-time fresh_inbox, NEVER historical bootstrap files
        engine.chat("今天有什么急事？", channel="feishu")
        chat_sys = mock.calls[0][0]["content"]
        self.assertIn("顾明 60 天账期分歧急讯", chat_sys)
        self.assertNotIn("两个月前的历史群聊", chat_sys)
        self.assertNotIn("昨天的历史群聊", chat_sys)

        # Wake 1 must run real-time fast lane ONLY (without mixing bootstrap files into the batch)
        w1 = engine.wake(trigger="inbox_event")
        w1_prompt = mock.calls[1][1]["content"]
        self.assertIn("实时新消息优先插队批次", w1_prompt)
        self.assertIn("顾明 60 天账期分歧急讯", w1_prompt)
        self.assertNotIn("两个月前的历史群聊", w1_prompt)
        self.assertNotIn("昨天的历史群聊", w1_prompt)
        self.assertEqual(w1.remaining_inbox_count, 2)

        # Wake 2 digests bootstrap items newest-day-first (Dec 29 before Oct 15)
        w2 = engine.wake(trigger="bootstrap_digest")
        w2_prompt = mock.calls[3][1]["content"]
        self.assertIn("昨天的历史群聊", w2_prompt)
        self.assertIn("两个月前的历史群聊", w2_prompt)
        self.assertLess(w2_prompt.index("昨天的历史群聊"), w2_prompt.index("两个月前的历史群聊"))
        self.assertEqual(w2.remaining_inbox_count, 0)


if __name__ == "__main__":
    unittest.main()
