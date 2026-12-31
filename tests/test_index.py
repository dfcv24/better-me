"""Tests for zero-dependency SQLite FTS5 TimelineIndex and SourceConnector registry."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from better_me.config import Config
from better_me.connectors.registry import build_connectors
from better_me.index import TimelineIndex
from better_me.ingest import ingest_text
from better_me.tools import ToolExecutor
from better_me.workspace import Workspace


class TestTimelineIndexAndConnectors(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Workspace(Path(self._tmp.name) / "ws")
        self.ws.init()
        self.index = TimelineIndex(self.ws)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_fts5_cjk_and_ascii_search_filters_and_incremental_removal(self) -> None:
        now = datetime.now(timezone.utc)
        old_ts = (now - timedelta(days=45)).isoformat()
        recent_ts = (now - timedelta(days=2)).isoformat()

        rel_recent, _ = ingest_text(
            self.ws,
            "望江城项目报价底线已确认为 18 万，同时支持 wan3.0 视频模型接入。\nTOKEN=sk-secret99998888777766665555",
            source="feishu:im",
            actor="other",
            title="望江城报价",
            timestamp=recent_ts,
        )
        archived_recent = self.ws.archive_inbox_file(rel_recent, month_bucket="2026-12")

        rel_old, _ = ingest_text(
            self.ws,
            "早期望江城需求调研记录，预算尚未定。",
            source="feishu:wiki",
            actor="user",
            title="早期调研",
            timestamp=old_ts,
        )
        archived_old = self.ws.archive_inbox_file(rel_old, month_bucket="2026-11")

        # Local-only secret file
        ingest_text(
            self.ws,
            "望江城个人绝密佣金分成底线 50 万。",
            source="private_note",
            actor="user",
            title="绝密分成",
            sensitivity="local_only",
            timestamp=recent_ts,
        )

        # 1. CJK query hits both non-secret docs and redacts API key for cloud model
        hits_cloud = self.index.search("望江城", is_local_model=False)
        paths_cloud = [h["path"] for h in hits_cloud]
        self.assertIn(archived_recent, paths_cloud)
        self.assertIn(archived_old, paths_cloud)
        self.assertEqual(len(paths_cloud), 2)  # local_only excluded!

        hits_secret_snip = self.index.search("报价底线", is_local_model=False)
        self.assertEqual(len(hits_secret_snip), 1)
        self.assertNotIn("sk-secret99998888777766665555", hits_secret_snip[0]["snippet"])

        # 2. Local model can see local_only file
        hits_local = self.index.search("绝密佣金", is_local_model=True)
        self.assertEqual(len(hits_local), 1)

        # 3. ASCII/version token + source & days filters
        hits_recent_im = self.index.search("望江城", scope="archive", source="feishu:im", days=7, is_local_model=False)
        self.assertEqual([h["path"] for h in hits_recent_im], [archived_recent])

        hits_ascii = self.index.search("wan3.0", is_local_model=False)
        self.assertEqual([h["path"] for h in hits_ascii], [archived_recent])

        # 4. Incremental sync removes deleted files from FTS5 index
        (self.ws.root / archived_old).unlink()
        sync_stats = self.index.sync()
        self.assertEqual(sync_stats["removed"], 1)
        hits_after_delete = self.index.search("需求调研", is_local_model=False)
        self.assertEqual(hits_after_delete, [])
        hits_wjc_after_delete = self.index.search("望江城", is_local_model=False)
        self.assertEqual([h["path"] for h in hits_wjc_after_delete], [archived_recent])

    def test_long_file_past_40kb_chunk_search_context_filters_and_ranged_read(self) -> None:
        # Build a >55KB long transcript where key decision appears near the very end
        filler_lines = [f"[10:{i // 60:02d}:{i % 60:02d}] 普通会议寒暄与无关闲聊记录编号 {i:04d} ABCDEFGHIJKLMNOPQRSTUVWXYZ" for i in range(950)]
        tail_lines = [
            "[12:01:10] 张三：前面聊完技术细节了，现在看最终定价。",
            "[12:01:25] 陆志伟：确认采用量子风帆二期方案，最终封顶预算 42 万。",
            "[12:01:40] 李四：收到，我下午发正式确认邮件。",
        ]
        long_body = "\n".join(filler_lines + tail_lines)
        self.assertGreater(len(long_body), 50000)

        rel_long, _ = ingest_text(
            self.ws,
            long_body,
            source="recorder:transcript",
            actor="user",
            title="超长全天录音转写",
            timestamp="2026-11-15T12:05:00+08:00",
        )
        archived_long = self.ws.archive_inbox_file(rel_long, month_bucket="2026-11")

        # Another doc by actor='other' in December
        rel_dec, _ = ingest_text(
            self.ws,
            "李四提到量子风帆二期可能推迟到明年一月。",
            source="feishu:im",
            actor="other",
            title="12月进度",
            timestamp="2026-12-10T09:00:00+08:00",
        )
        archived_dec = self.ws.archive_inbox_file(rel_dec, month_bucket="2026-12")

        # 1. Search finds keyword well past 40KB, with line number and surrounding context lines
        hits = self.index.search("量子风帆二期", actor="user", date_from="2026-11-01", date_to="2026-11-30")
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(hit["path"], archived_long)
        self.assertGreater(hit["line"], 950)
        self.assertIn("张三：前面聊完技术细节", hit["snippet"])
        self.assertIn("最终封顶预算 42 万", hit["snippet"])
        self.assertIn("李四：收到", hit["snippet"])

        # 2. Actor & date range filtering cleanly separates user vs other & Nov vs Dec
        hits_other = self.index.search("量子风帆二期", actor="other")
        self.assertEqual([h["path"] for h in hits_other], [archived_dec])
        hits_dec = self.index.search("量子风帆二期", date_from="2026-12-01", date_to="2026-12-31")
        self.assertEqual([h["path"] for h in hits_dec], [archived_dec])

        # 3. read_file with start_line/end_line reads just the neighborhood without dumping 55KB
        cfg = Config(provider="mock", model="mock-v1", is_local_model=False, workspace_dir=self.ws.root)
        ex = ToolExecutor(self.ws, cfg)
        ranged = ex.execute(
            "read_file",
            {"rel_path": archived_long, "start_line": hit["line"] - 1, "end_line": hit["line"] + 1},
        )
        self.assertTrue(ranged["ok"])
        self.assertTrue(ranged["truncated"])
        self.assertIn("最终封顶预算 42 万", ranged["content"])
        self.assertLess(len(ranged["content"]), 500)

        # Full read without range auto-caps at 30000 chars safely
        full_read = ex.execute("read_file", {"rel_path": archived_long})
        self.assertTrue(full_read["ok"])
        self.assertTrue(full_read["truncated"])
        self.assertIn("start_line/end_line", full_read["content"])

    def test_v1_schema_auto_migrates_cleanly_to_v2(self) -> None:
        # Simulate legacy v1 timeline_index.db without schema_meta
        self.index.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(self.index.db_path)) as conn:
            conn.execute("CREATE TABLE docs_meta (path TEXT PRIMARY KEY, raw_text TEXT)")
            conn.execute("CREATE VIRTUAL TABLE docs_fts USING fts5(path UNINDEXED, tokens)")
            conn.commit()

        ingest_text(self.ws, "旧库平滑升级测试关键字星海计划。", source="manual", actor="user", title="升级测试")
        hits = self.index.search("星海计划")
        self.assertEqual(len(hits), 1)
        self.assertIn("星海计划", hits[0]["snippet"])

    def test_connector_registry_conforms_to_protocol(self) -> None:
        cfg = Config(provider="mock", model="mock-v1", workspace_dir=self.ws.root)
        connectors = build_connectors(self.ws, cfg)
        self.assertGreaterEqual(len(connectors), 1)
        feishu = connectors[0]
        self.assertEqual(feishu.name, "feishu")
        self.assertFalse(feishu.is_configured())
        self.assertFalse(feishu.is_ready())
        self.assertEqual(feishu.self_identity_fact(), "")
        item = self.ws.create_outbox_item(kind="briefing", title="测试", body="内容")
        self.assertFalse(feishu.deliver_outbox_item(item))


if __name__ == "__main__":
    unittest.main()
