"""Tests for Workspace initialization, Git snapshots, rollback, and ingestion deduplication."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from better_me.ingest import ingest_file, ingest_text, parse_frontmatter, record_user_feedback
from better_me.workspace import Workspace


class TestWorkspace(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Workspace(Path(self._tmp.name) / "ws")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_init_creates_canonical_structure_and_git_repo(self) -> None:
        created = self.ws.init()
        self.assertTrue(created)
        self.assertFalse(self.ws.init())

        for rel in (
            "identity.md",
            "threads.md",
            "memory/recent.md",
            "memory/people.md",
            "memory/principles.md",
            "memory/interests.md",
        ):
            self.assertTrue((self.ws.root / rel).is_file(), f"Missing {rel}")

        commits = self.ws.recent_commits()
        self.assertEqual(len(commits), 1)
        self.assertIn("initialize", commits[0]["message"])

    def test_ingest_provenance_dedup_and_archive(self) -> None:
        self.ws.init()
        rel1, created1 = ingest_text(
            self.ws,
            "周四上午10点见王总确认采购签字权。",
            source="meeting_transcript",
            actor="user",
            title="会前备忘",
            sensitivity="private",
        )
        self.assertTrue(created1)
        rel2, created2 = ingest_text(
            self.ws,
            "周四上午10点见王总确认采购签字权。",
            source="meeting_transcript",
            actor="user",
            title="重复导入",
        )
        self.assertFalse(created2)
        self.assertEqual(rel1, rel2)

        raw = self.ws.read_text(rel1)
        meta, body = parse_frontmatter(raw)
        self.assertEqual(meta["actor"], "user")
        self.assertEqual(meta["source"], "meeting_transcript")
        self.assertEqual(meta["sensitivity"], "private")
        self.assertIn("王总", body)

        archived_rel = self.ws.archive_inbox_file(rel1, month_bucket="2026-12")
        self.assertTrue(archived_rel.startswith("archive/2026-12/"))
        self.assertEqual(len(self.ws.list_inbox()), 0)

        # Deduplication still catches already-archived content
        rel3, created3 = ingest_text(
            self.ws,
            "周四上午10点见王总确认采购签字权。",
            source="meeting_transcript",
            actor="user",
        )
        self.assertFalse(created3)
        self.assertEqual(rel3, archived_rel)

    def test_git_snapshot_and_rollback(self) -> None:
        self.ws.init()
        initial_commit = self.ws.recent_commits()[0]["hash"]

        (self.ws.root / "threads.md").write_text("# 意外删空了内容\n", encoding="utf-8")
        snap = self.ws.snapshot("bad edit")
        self.assertTrue(snap["committed"])
        self.assertIn("意外删空", self.ws.read_text("threads.md"))

        rb = self.ws.rollback_to(initial_commit)
        self.assertTrue(rb["committed"])
        self.assertIn("活线程与未来方向", self.ws.read_text("threads.md"))

    def test_feedback_logs_telemetry_and_reingests(self) -> None:
        self.ws.init()
        item = self.ws.create_outbox_item(
            kind="physical_handoff",
            title="向王总确认最终采购签字权",
            body="顺便问一句试点通过后谁签字。",
            related_thread="客户A导出试点",
        )
        res = record_user_feedback(
            self.ws,
            item.id,
            action="reply",
            note="王总说需要走集团采购，下周二拉采购负责人进群",
        )
        updated = self.ws.get_outbox_item(item.id)
        self.assertEqual(updated.status, "resolved")
        self.assertEqual(updated.feedback["action"], "reply")
        self.assertTrue(res["inbox_path"].startswith("inbox/"))

        fb_log = self.ws.read_telemetry("feedback")
        self.assertEqual(len(fb_log), 1)
        self.assertEqual(fb_log[0]["action"], "reply")

    def test_ingest_jsonl_file(self) -> None:
        self.ws.init()
        sample = Path(__file__).resolve().parent.parent / "examples" / "sample_replay.jsonl"
        results = ingest_file(self.ws, sample)
        self.assertEqual(len(results), 5)
        self.assertTrue(all(created for _, created in results))

    def test_archive_uses_item_timestamp_month_bucket_and_updates_fingerprint_cache(self) -> None:
        self.ws.init()
        rel, created = ingest_text(
            self.ws,
            "上个月的历史会议记录内容",
            source="feishu:im",
            actor="other",
            title="历史会议",
            timestamp="2026-11-18T15:30:00+08:00",
        )
        self.assertTrue(created)
        archived = self.ws.archive_inbox_file(rel)
        self.assertTrue(archived.startswith("archive/2026-11/"), f"Expected 2026-11 bucket, got {archived}")

        # O(1) fingerprint index immediately returns updated archive path
        dup_rel, dup_created = ingest_text(
            self.ws,
            "上个月的历史会议记录内容",
            source="feishu:im",
            actor="other",
            timestamp="2026-12-25T10:00:00+08:00",
        )
        self.assertFalse(dup_created)
        self.assertEqual(dup_rel, archived)

    def test_defer_never_resends_delivered_item_without_future_deliver_after(self) -> None:
        self.ws.init()
        item = self.ws.create_outbox_item(
            kind="briefing",
            title="晨间提醒",
            body="内容",
            deliver_after="2020-01-01T09:00:00+08:00",
        )
        item.status = "delivered"
        self.ws.save_outbox_item(item)

        # Implicit defer without deliver_after -> status='deferred', NOT due again
        updated = self.ws.record_implicit_outbox_reaction(item.id, action="defer", note="暂缓不追")
        self.assertEqual(updated.status, "deferred")
        self.assertEqual(self.ws.due_outbox_items(), [])

        # Explicit user feedback defer with past deliver_after -> still 'deferred', never re-sent
        res_past = record_user_feedback(
            self.ws,
            item.id,
            action="defer",
            note="过去时间不应重发",
            deliver_after="2020-01-02T09:00:00+08:00",
        )
        self.assertEqual(res_past["item"]["status"], "deferred")
        self.assertEqual(self.ws.due_outbox_items(), [])

        # Defer with strictly future deliver_after -> rescheduled as pending, not yet due
        res_future = self.ws.record_implicit_outbox_reaction(
            item.id,
            action="defer",
            note="推迟到未来再提醒",
            deliver_after="2099-01-01T09:00:00+08:00",
        )
        self.assertEqual(res_future.status, "pending")
        self.assertEqual(res_future.deliver_after, "2099-01-01T09:00:00+08:00")
        self.assertEqual(self.ws.due_outbox_items(), [])

    def test_summarize_token_usage_buckets_today_7d_and_total(self) -> None:
        from datetime import datetime, timedelta, timezone

        self.ws.init()
        tz = timezone(timedelta(hours=8))
        now = datetime(2026, 12, 28, 18, 0, 0, tzinfo=tz)

        # Today wake run
        self.ws.append_telemetry(
            "runs",
            {
                "timestamp": "2026-12-28T10:00:00+08:00",
                "trigger": "inbox_event",
                "model": "gpt-4.1",
                "usage": {
                    "cached_input_tokens": 10000,
                    "input_tokens": 2000,
                    "output_tokens": 500,
                    "reasoning_tokens": 200,
                    "total_tokens": 12500,
                },
            },
        )
        # Today chat assistant turn (+ user turn without usage)
        self.ws.append_telemetry(
            "chat_history",
            {"timestamp": "2026-12-28T12:00:00+08:00", "role": "user", "content": "hi"},
        )
        self.ws.append_telemetry(
            "chat_history",
            {
                "timestamp": "2026-12-28T12:00:05+08:00",
                "role": "assistant",
                "content": "hello",
                "usage": {
                    "cached_input_tokens": 4000,
                    "input_tokens": 1000,
                    "output_tokens": 300,
                    "reasoning_tokens": 0,
                    "total_tokens": 5300,
                },
            },
        )
        # 3 days ago run (inside 7d, outside today)
        self.ws.append_telemetry(
            "runs",
            {
                "timestamp": "2026-12-25T09:00:00+08:00",
                "trigger": "heartbeat",
                "model": "gpt-4.1",
                "usage": {
                    "cached_input_tokens": 20000,
                    "input_tokens": 5000,
                    "output_tokens": 1000,
                    "total_tokens": 26000,
                },
            },
        )
        # 15 days ago run (only in total)
        self.ws.append_telemetry(
            "runs",
            {
                "timestamp": "2026-12-13T09:00:00+08:00",
                "trigger": "manual",
                "model": "deepseek-chat",
                "usage": {
                    "cached_input_tokens": 0,
                    "input_tokens": 8000,
                    "output_tokens": 2000,
                    "total_tokens": 10000,
                },
            },
        )

        summary = self.ws.summarize_token_usage(now=now)
        self.assertEqual(summary["today"]["calls"], 2)
        self.assertEqual(summary["today"]["total_tokens"], 17800)
        self.assertEqual(summary["today"]["cached_input_tokens"], 14000)
        self.assertEqual(summary["today"]["input_tokens"], 3000)
        self.assertEqual(summary["today"]["output_tokens"], 800)

        self.assertEqual(summary["last_7d"]["calls"], 3)
        self.assertEqual(summary["last_7d"]["total_tokens"], 43800)

        self.assertEqual(summary["total"]["calls"], 4)
        self.assertEqual(summary["total"]["total_tokens"], 53800)
        self.assertEqual(summary["by_source"]["wake"]["total_tokens"], 48500)
        self.assertEqual(summary["by_source"]["chat"]["total_tokens"], 5300)
        self.assertEqual(summary["by_model"]["deepseek-chat"]["total_tokens"], 10000)

    def test_expire_unresponded_outbox_after_24h_logs_ignore_feedback(self) -> None:
        from datetime import datetime, timedelta, timezone

        self.ws.init()
        tz = timezone(timedelta(hours=8))
        now = datetime(2026, 12, 29, 12, 0, 0, tzinfo=tz)

        old_item = self.ws.create_outbox_item(kind="deliverable", title="25小时前推送", body="内容A")
        old_item.status = "delivered"
        old_item.delivered_at = "2026-12-28T11:00:00+08:00"
        self.ws.save_outbox_item(old_item)

        fresh_item = self.ws.create_outbox_item(kind="decision", title="10小时前推送", body="内容B")
        fresh_item.status = "delivered"
        fresh_item.delivered_at = "2026-12-29T02:00:00+08:00"
        self.ws.save_outbox_item(fresh_item)

        expired = self.ws.expire_unresponded_outbox(max_age_hours=24, now=now)
        self.assertEqual([it.id for it in expired], [old_item.id])
        self.assertEqual(self.ws.get_outbox_item(old_item.id).status, "dismissed")
        self.assertEqual(self.ws.get_outbox_item(fresh_item.id).status, "delivered")

        fb = self.ws.read_telemetry("feedback", limit=10)
        self.assertEqual(len(fb), 1)
        self.assertEqual(fb[0]["outbox_id"], old_item.id)
        self.assertEqual(fb[0]["action"], "ignore")
        self.assertTrue(fb[0]["implicit"])
        self.assertTrue(fb[0]["auto_expired"])
        # Silent auto-ignore must NOT write to inbox/ (0 tokens)
        self.assertEqual(self.ws.list_inbox(), [])

    def test_pocket_outbox_never_pushes_and_expires_after_72h_without_ignore_penalty(self) -> None:
        from datetime import datetime, timedelta, timezone

        self.ws.init()
        self.assertTrue((self.ws.memory_dir / "predictions.md").is_file())
        tz = timezone(timedelta(hours=8))
        now = datetime(2026, 12, 29, 12, 0, 0, tzinfo=tz)

        pocket_old = self.ws.create_outbox_item(
            kind="deliverable",
            title="兜里旧备料",
            body="顺嘴提一下",
            delivery_mode="on_next_chat",
        )
        pocket_old.created_at = "2026-12-26T10:00:00+08:00"
        self.ws.save_outbox_item(pocket_old)

        pocket_fresh = self.ws.create_outbox_item(
            kind="deliverable",
            title="兜里新备料",
            body="昨晚刚查完的结论",
            delivery_mode="on_next_chat",
        )
        pocket_fresh.created_at = "2026-12-29T08:00:00+08:00"
        self.ws.save_outbox_item(pocket_fresh)

        push_item = self.ws.create_outbox_item(
            kind="decision",
            title="真正紧急推送",
            body="需立即处理",
            delivery_mode="push",
        )

        # due_outbox_items must ONLY return push items, never on_next_chat pocket items
        due_ids = [it.id for it in self.ws.due_outbox_items(now=now)]
        self.assertEqual(due_ids, [push_item.id])

        # Expiring stale pocket items after 72h must NOT pollute feedback.jsonl with false `ignore`
        expired = self.ws.expire_stale_pocket_outbox(max_age_hours=72, now=now)
        self.assertEqual([it.id for it in expired], [pocket_old.id])
        self.assertEqual(self.ws.get_outbox_item(pocket_old.id).status, "dismissed")
        self.assertEqual(self.ws.get_outbox_item(pocket_fresh.id).status, "pending")
        self.assertEqual(self.ws.read_telemetry("feedback", limit=10), [])

    def test_outbox_item_id_blocks_path_traversal_and_id_mismatch(self) -> None:
        import json
        from better_me.guard import PermissionDeniedError
        from better_me.workspace import OutboxItem

        self.ws.init()
        # Craft a fake JSON file inside memory/ attempting to pivot outbox write to .state/
        (self.ws.memory_dir / "fake.json").write_text(
            json.dumps({"id": "../.state/pwned", "kind": "decision", "title": "x", "body": "y", "status": "pending"}),
            encoding="utf-8",
        )
        with self.assertRaises(PermissionDeniedError):
            self.ws.update_pending_outbox_item("../memory/fake", title="hacked")
        with self.assertRaises(PermissionDeniedError):
            self.ws.get_outbox_item("../memory/fake")
        with self.assertRaises(PermissionDeniedError):
            self.ws.save_outbox_item(OutboxItem(id="../.state/pwned", kind="decision", title="x", body="y"))
        self.assertFalse((self.ws.root / ".state" / "pwned.json").exists())

    def test_read_undigested_chat_history_drains_head_first_without_skipping_turns(self) -> None:
        self.ws.init()
        for i in range(5):
            self.ws.append_telemetry("chat_history", {"role": "user", "content": f"msg-{i}"})

        batch1, wm1 = self.ws.read_undigested_chat_history(limit=2)
        self.assertEqual([t["content"] for t in batch1], ["msg-0", "msg-1"])
        self.assertEqual(wm1, 2)
        self.ws.advance_chat_watermark(wm1)

        batch2, wm2 = self.ws.read_undigested_chat_history(limit=2)
        self.assertEqual([t["content"] for t in batch2], ["msg-2", "msg-3"])
        self.assertEqual(wm2, 4)
        self.ws.advance_chat_watermark(wm2)

        batch3, wm3 = self.ws.read_undigested_chat_history(limit=2)
        self.assertEqual([t["content"] for t in batch3], ["msg-4"])
        self.assertEqual(wm3, 5)
        self.ws.advance_chat_watermark(wm3)

        batch4, wm4 = self.ws.read_undigested_chat_history(limit=2)
        self.assertEqual(batch4, [])
        self.assertEqual(wm4, 5)

    def test_p1_gitignore_tmp_pocket_defer_and_frontmatter_archive_check(self) -> None:
        from better_me.ingest import ingest_text

        self.ws.init()
        gitignore = (self.ws.root / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("*.tmp", gitignore)
        self.assertIn(".*.tmp", gitignore)

        # Deferring an on_next_chat pocket item to a future time must promote it to timed push
        pocket = self.ws.create_outbox_item(
            kind="deliverable", title="兜里待跟进", body="细节", delivery_mode="on_next_chat"
        )
        updated = self.ws.record_implicit_outbox_reaction(
            pocket.id, action="defer", note="明早再提醒", deliver_after="2099-01-01T09:00:00+08:00"
        )
        self.assertEqual(updated.status, "pending")
        self.assertEqual(updated.delivery_mode, "push")
        self.assertEqual(updated.deliver_after, "2099-01-01T09:00:00+08:00")

        # Normal message quoting exploration_sample tokens in body must be archived, NOT unlinked
        rel, created = ingest_text(
            self.ws,
            "我在查代码看到 tags: exploration_sample 和 feishu:im_sample\n 这两个字段",
            source="feishu:im",
            actor="user",
            title="讨论代码",
        )
        self.assertTrue(created)
        archived_rel = self.ws.archive_inbox_file(rel)
        self.assertTrue(archived_rel.startswith("archive/"))
        self.assertTrue((self.ws.root / archived_rel).is_file())

    def test_inbox_priority_realtime_preempts_bootstrap_and_newest_day_first(self) -> None:
        from better_me.ingest import ingest_text

        self.ws.init()
        # Historical bootstrap items spanning Oct -> Dec (including 2 items on Dec 29)
        b_oct, _ = ingest_text(
            self.ws, "10月历史消息", source="feishu:im", actor="other", title="oct",
            timestamp="2026-10-15T10:00:00+08:00", tags=["bootstrap"],
        )
        b_dec28, _ = ingest_text(
            self.ws, "12月28历史消息", source="feishu:im", actor="other", title="dec28",
            timestamp="2026-12-28T15:00:00+08:00", tags=["bootstrap"],
        )
        b_dec29_pm, _ = ingest_text(
            self.ws, "12月29下午历史", source="feishu:im", actor="other", title="dec29-pm",
            timestamp="2026-12-29T18:00:00+08:00", tags=["bootstrap"],
        )
        b_dec29_am, _ = ingest_text(
            self.ws, "12月29上午历史", source="feishu:im", actor="other", title="dec29-am",
            timestamp="2026-12-29T09:00:00+08:00", tags=["bootstrap"],
        )
        # Real-time messages arriving today
        rt_1, _ = ingest_text(
            self.ws, "今天上午急讯", source="feishu:im", actor="other", title="rt-am",
            timestamp="2026-12-30T11:02:00+08:00",
        )
        rt_2, _ = ingest_text(
            self.ws, "今天中午追问", source="feishu:im", actor="other", title="rt-noon",
            timestamp="2026-12-30T12:00:00+08:00",
        )

        rt, bs = self.ws.classify_inbox()
        rt_rels = [p.relative_to(self.ws.root).as_posix() for p in rt]
        bs_rels = [p.relative_to(self.ws.root).as_posix() for p in bs]

        # Real-time always comes first in ascending chronological order
        self.assertEqual(rt_rels, [rt_1, rt_2])
        # Bootstrap is newest-day-first (Dec 29 -> Dec 28 -> Oct 15), ascending within Dec 29 (am -> pm)
        self.assertEqual(bs_rels, [b_dec29_am, b_dec29_pm, b_dec28, b_oct])
        self.assertEqual(
            [p.relative_to(self.ws.root).as_posix() for p in self.ws.list_inbox()],
            [rt_1, rt_2, b_dec29_am, b_dec29_pm, b_dec28, b_oct],
        )

        # Progress lifecycle: pull -> partial digest -> completion fires once
        st0 = self.ws.record_bootstrap_started(days=110, sources=["feishu"], queued_count=4)
        self.assertTrue(st0["bootstrap"]["active"])
        self.assertEqual(st0["bootstrap"]["initial_total"], 4)
        self.assertEqual(st0["bootstrap"]["remaining"], 4)

        self.ws.archive_inbox_file(b_dec29_am)
        st1 = self.ws.sync_digest_progress()
        self.assertEqual(st1["bootstrap"]["digested"], 1)
        self.assertEqual(st1["bootstrap"]["remaining"], 3)
        self.assertFalse(st1["just_completed_bootstrap"])

        for rel in (b_dec29_pm, b_dec28, b_oct):
            self.ws.archive_inbox_file(rel)
        st2 = self.ws.sync_digest_progress()
        self.assertFalse(st2["bootstrap"]["active"])
        self.assertEqual(st2["bootstrap"]["digested"], 4)
        self.assertEqual(st2["bootstrap"]["remaining"], 0)
        self.assertTrue(st2["just_completed_bootstrap"])

        self.ws.mark_bootstrap_notified()
        st3 = self.ws.sync_digest_progress()
        self.assertFalse(st3["just_completed_bootstrap"])

    def test_inbox_legacy_untagged_backlog_rescues_recent_realtime_items(self) -> None:
        from better_me.ingest import ingest_text

        self.ws.init()
        # Simulate 22 pre-upgrade untagged historical files from October + 1 live message today
        for day in range(1, 23):
            ingest_text(
                self.ws,
                f"旧历史第 {day} 天",
                source="feishu:im",
                actor="other",
                title=f"old-{day:02d}",
                timestamp=f"2026-10-{day:02d}T10:00:00+08:00",
            )
        live_rel, _ = ingest_text(
            self.ws,
            "今天的实时急讯",
            source="feishu:im",
            actor="other",
            title="today-urgent",
            timestamp="2026-12-30T11:02:00+08:00",
        )
        rt, bs = self.ws.classify_inbox()
        self.assertEqual([p.relative_to(self.ws.root).as_posix() for p in rt], [live_rel])
        self.assertEqual(len(bs), 22)
        # Newest historical day (Oct 22) comes before Oct 1
        self.assertIn("20261022", bs[0].name)
        self.assertIn("20261001", bs[-1].name)


if __name__ == "__main__":
    unittest.main()
