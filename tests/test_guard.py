"""Tests for code-level hard permission gate, provenance tagging, and privacy blocking."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from better_me.config import Config
from better_me.ingest import ingest_text
from better_me.tools import ToolExecutor
from better_me.workspace import Workspace


class TestHardGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Workspace(Path(self._tmp.name) / "ws")
        self.ws.init()
        self.cloud_cfg = Config(provider="openai_compat", model="gpt-4.1", is_local_model=False, workspace_dir=self.ws.root)
        self.local_cfg = Config(provider="openai_compat", model="local-llm", is_local_model=True, workspace_dir=self.ws.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_blocks_path_traversal_and_protected_zones(self) -> None:
        ex = ToolExecutor(self.ws, self.cloud_cfg)

        for forbidden in (
            "../escape.txt",
            "/etc/passwd",
            ".git/config",
            "identity.md",
            "inbox/tampered.md",
            "archive/2026-12/forged.md",
            "telemetry/runs.jsonl",
            "outbox/fake.json",
        ):
            res = ex.execute("write_file", {"rel_path": forbidden, "content": "hack"})
            self.assertFalse(res["ok"], f"Should block write to {forbidden}")
            self.assertEqual(res["status"], "permission_denied")

    def test_enforces_pa_provenance_on_outputs(self) -> None:
        ex = ToolExecutor(self.ws, self.cloud_cfg)
        res = ex.execute("write_file", {"rel_path": "outputs/export-brief.md", "content": "# 导出功能对比\n细节..."})
        self.assertTrue(res["ok"])
        written = self.ws.read_text("outputs/export-brief.md")
        self.assertTrue(written.startswith("---\nactor: pa\n"))

    def test_external_action_is_always_intercepted_into_outbox(self) -> None:
        ex = ToolExecutor(self.ws, self.cloud_cfg)
        res = ex.execute(
            "request_external_action",
            {
                "channel": "feishu",
                "target": "王总",
                "summary": "发送导出方案初稿并约明日10点会议",
                "draft_content": "王总好，先发您两页导出样例，明天10点当面过一下。",
                "reason": "周五前承诺交付方案，已核实标准导出功能可覆盖",
                "related_thread": "客户A导出试点",
            },
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "intercepted_for_approval")
        self.assertFalse(res["executed_externally"])

        outbox = self.ws.list_outbox(status="pending")
        self.assertEqual(len(outbox), 1)
        self.assertEqual(outbox[0].kind, "external_action_approval")
        self.assertEqual(outbox[0].draft_payload["channel"], "feishu")

    def test_local_only_privacy_blocked_for_cloud_model_but_allowed_for_local(self) -> None:
        rel, _ = ingest_text(
            self.ws,
            "高度机密的个人财务底线：今年保留 300 万安全垫。",
            source="private_note",
            actor="user",
            title="财务底线",
            sensitivity="local_only",
        )

        cloud_ex = ToolExecutor(self.ws, self.cloud_cfg)
        cloud_read = cloud_ex.execute("read_file", {"rel_path": rel})
        self.assertFalse(cloud_read["ok"])
        self.assertEqual(cloud_read["status"], "privacy_blocked")
        self.assertNotIn("300 万", cloud_read["content"])

        cloud_search = cloud_ex.execute("search_workspace", {"query": "300 万"})
        self.assertEqual(cloud_search["count"], 0)

        local_ex = ToolExecutor(self.ws, self.local_cfg)
        local_read = local_ex.execute("read_file", {"rel_path": rel})
        self.assertTrue(local_read["ok"])
        self.assertIn("300 万", local_read["content"])

    def test_disabled_web_fetch_returns_capability_missing(self) -> None:
        ex = ToolExecutor(self.ws, self.cloud_cfg)
        res = ex.execute("fetch_url", {"url": "https://example.com"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "capability_missing")
        self.assertEqual(res["capability"], "web_fetch")

    def test_secret_redactor_masks_keys_and_db_uris_but_keeps_feishu_ids(self) -> None:
        rel, _ = ingest_text(
            self.ws,
            (
                "发给 ou_04a0b40ff69af091 和群 oc_140795d2afbbdb1f：\n"
                "OPENAI_API_KEY=sk-1234567890abcdef1234567890\n"
                "DB=postgres://admin:supersecret@10.0.0.5:5432/prod\n"
                "app_id=cli_aba75e4bba38dcd2\n"
            ),
            source="feishu:im",
            actor="other",
            title="密钥消息",
        )
        cloud_ex = ToolExecutor(self.ws, self.cloud_cfg)
        cloud_res = cloud_ex.execute("read_file", {"rel_path": rel})
        self.assertTrue(cloud_res["ok"])
        self.assertGreaterEqual(cloud_res["secrets_redacted"], 2)
        self.assertNotIn("sk-1234567890abcdef1234567890", cloud_res["content"])
        self.assertNotIn("supersecret", cloud_res["content"])
        # Feishu IDs preserved!
        self.assertIn("ou_04a0b40ff69af091", cloud_res["content"])
        self.assertIn("oc_140795d2afbbdb1f", cloud_res["content"])
        self.assertIn("cli_aba75e4bba38dcd2", cloud_res["content"])

        local_ex = ToolExecutor(self.ws, self.local_cfg)
        local_res = local_ex.execute("read_file", {"rel_path": rel})
        self.assertIn("sk-1234567890abcdef1234567890", local_res["content"])

    def test_secret_redactor_masks_url_query_keys(self) -> None:
        from better_me.guard import redact_secrets

        raw = (
            "LLM HTTP 402 from "
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-helium:generateContent"
            "?key=AQ.TEST_FAKE_GEMINI_KEY_1234567890&alt=json"
        )
        cleaned, count = redact_secrets(raw)
        self.assertGreaterEqual(count, 1)
        self.assertNotIn("AQ.TEST_FAKE_GEMINI_KEY_1234567890", cleaned)
        self.assertIn("?key=[REDACTED_SECRET]&alt=json", cleaned)

    def test_outbox_update_and_cancel(self) -> None:
        cfg = Config(
            provider="openai_compat",
            model="gpt-4.1",
            is_local_model=False,
            workspace_dir=self.ws.root,
        )
        ex = ToolExecutor(self.ws, cfg)

        # Outbox update & cancel
        queued = ex.execute("queue_outbox_item", {"kind": "briefing", "title": "旧简报", "body": "含 T1 追问"})
        oid = queued["outbox_id"]
        upd = ex.execute("update_outbox_item", {"item_id": oid, "title": "合并后简报", "body": "T1 已回执，仅剩 T6"})
        self.assertTrue(upd["ok"])
        self.assertEqual(self.ws.get_outbox_item(oid).title, "合并后简报")

        can = ex.execute("cancel_outbox_item", {"item_id": oid, "reason": "全部已解决"})
        self.assertTrue(can["ok"])
        self.assertEqual(self.ws.get_outbox_item(oid).status, "dismissed")

    def test_ssrf_guard_blocks_loopback_private_and_metadata_urls(self) -> None:
        cfg = Config(
            provider="openai_compat",
            model="gpt-4.1",
            is_local_model=False,
            workspace_dir=self.ws.root,
            enable_web_fetch=True,
        )
        ex = ToolExecutor(self.ws, cfg)
        for bad_url in (
            "http://127.0.0.1:8765/api/state",
            "http://localhost:8780/health",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/internal",
            "http://192.168.1.1/admin",
            "file:///etc/passwd",
        ):
            res = ex.execute("fetch_url", {"url": bad_url})
            self.assertFalse(res["ok"], f"SSRF should be blocked for {bad_url}")
            self.assertEqual(res["status"], "permission_denied")

    def test_edit_file_preserves_outputs_provenance_and_occ_blocks_lost_update(self) -> None:
        ex1 = ToolExecutor(self.ws, self.cloud_cfg)
        ex2 = ToolExecutor(self.ws, self.cloud_cfg)

        # 1. edit_file cannot strip actor: pa header on outputs/*
        ex1.execute("write_file", {"rel_path": "outputs/note.md", "content": "# 报告\n正文"})
        ex1.execute(
            "edit_file",
            {"rel_path": "outputs/note.md", "old_text": "---\nactor: pa\nsource: better_me_background\n---\n\n", "new_text": ""},
        )
        self.assertTrue(self.ws.read_text("outputs/note.md").startswith("---\nactor: pa\n"))

        # 2. OCC: both sessions read threads.md; session 2 writes; session 1's stale write is rejected until re-read
        ex1.execute("read_file", {"rel_path": "threads.md"})
        ex2.execute("read_file", {"rel_path": "threads.md"})

        r2 = ex2.execute("write_file", {"rel_path": "threads.md", "content": "# 活线程\n- 飞书私聊刚拍板的事项\n"})
        self.assertTrue(r2["ok"])

        r1_stale = ex1.execute("write_file", {"rel_path": "threads.md", "content": "# 活线程\n- 旧上下文覆写\n"})
        self.assertFalse(r1_stale["ok"])
        self.assertEqual(r1_stale["status"], "concurrent_modification")
        self.assertIn("飞书私聊刚拍板的事项", self.ws.read_text("threads.md"))

        # After re-reading latest version, ex1 can merge and write cleanly
        ex1.execute("read_file", {"rel_path": "threads.md"})
        r1_merged = ex1.execute(
            "write_file",
            {"rel_path": "threads.md", "content": "# 活线程\n- 飞书私聊刚拍板的事项\n- 后台补充的事项\n"},
        )
        self.assertTrue(r1_merged["ok"])

    def test_git_ref_validation_blocks_flag_injection(self) -> None:
        with self.assertRaises(ValueError):
            self.ws.show_diff("--output=/tmp/pwned")
        with self.assertRaises(ValueError):
            self.ws.rollback_to("-rf")

    def test_tool_executor_hard_blocks_worker_and_live_chat_forbidden_tools(self) -> None:
        worker_ex = ToolExecutor(self.ws, self.cloud_cfg, worker_outputs_only=True)
        for forbidden_tool, args in (
            ("queue_outbox_item", {"kind": "decision", "title": "x", "body": "y"}),
            ("request_external_action", {"channel": "feishu", "target": "t", "summary": "s", "draft_content": "d", "reason": "r"}),
            ("archive_inbox_item", {"rel_path": "inbox/a.md"}),
            ("record_outcome", {"topic": "t", "verdict": "hit", "summary": "s"}),
        ):
            res = worker_ex.execute(forbidden_tool, args)
            self.assertFalse(res["ok"], f"Worker must block {forbidden_tool}")
            self.assertEqual(res["status"], "permission_denied")

        chat_ex = ToolExecutor(self.ws, self.cloud_cfg, in_live_chat=True)
        res_chat = chat_ex.execute("archive_inbox_item", {"rel_path": "inbox/a.md"})
        self.assertFalse(res_chat["ok"])
        self.assertEqual(res_chat["status"], "permission_denied")

    def test_edit_file_rejects_empty_old_text_and_crlf_file_avoids_occ_deadlock(self) -> None:
        ex = ToolExecutor(self.ws, self.cloud_cfg)
        # Write a CRLF file directly to disk
        crlf_path = self.ws.root / "threads.md"
        crlf_path.write_bytes(b"# Threads\r\n- item 1\r\n")

        # Empty old_text must be rejected cleanly without corrupting file
        bad_edit = ex.execute("edit_file", {"rel_path": "threads.md", "old_text": "", "new_text": "X"})
        self.assertFalse(bad_edit["ok"])
        self.assertEqual(bad_edit["status"], "invalid_arguments")
        self.assertEqual(crlf_path.read_bytes(), b"# Threads\r\n- item 1\r\n")

        # read_file followed by write_file on CRLF file must NOT hit false concurrent_modification
        r_res = ex.execute("read_file", {"rel_path": "threads.md"})
        self.assertTrue(r_res["ok"])
        w_res = ex.execute("write_file", {"rel_path": "threads.md", "content": "# Threads\n- item 2\n"})
        self.assertTrue(w_res["ok"])


if __name__ == "__main__":
    unittest.main()
