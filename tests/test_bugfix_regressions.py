"""Regression tests covering verified security, privacy, protocol, and runtime bug fixes."""

from __future__ import annotations

import errno
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import zipfile

from better_me.brain_api import BrainAPIServer, BrainAPIService, EdgeStreamBroker
from better_me.bundle import BundleSecurityError, export_workspace_bundle, import_workspace_bundle
from better_me.channels import TelegramChannel, send_ntfy_notification
from better_me.cli import _build_parser
from better_me.config import Config
from better_me.connectors.feishu import FeishuConnector, _extract_message_text
from better_me.guard import PermissionDeniedError, validate_public_http_url
from better_me.index import TimelineIndex
from better_me.ingest import ingest_file, ingest_text, parse_frontmatter
from better_me.llm import AnthropicClient, GeminiClient, LLMError, OpenAICompatClient
from better_me.people import PeopleGraph
from better_me.scheduler import deliver_due_outbox
from better_me.setup_ui import SETUP_HTML, SetupController, update_dotenv_file
from better_me.tools import ToolExecutor
from better_me.voice import _parse_chat_document
from better_me.workspace import OutboxItem, Workspace
from better_me_edge.client import BrainClient, BrainClientError
from better_me_edge.collectors.agent_logs import AgentLogsCollector
from better_me_edge.collectors.wechat_macos import WeChatMacOSEdgeCollector
from better_me_edge.config import EdgeConfig
from better_me_edge.local_ui import EdgeLocalUIServer
from better_me_edge.mcp_server import ReadOnlyEdgeMCPServer
from better_me_edge.queue import EdgeStore
from better_me_edge.runner import EdgeRunner
from better_me_protocol.redact import redact_secrets
from better_me_protocol.schema import ProtocolValidationError, validate_chat_batch, validate_query_search_request


class TestSecurityAndPrivacyRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = Workspace(self.root / "ws")
        self.ws.init()
        self.cloud_cfg = Config(provider="mock", model="mock-1", is_local_model=False, workspace_dir=self.ws.root)
        self.local_cfg = Config(provider="mock", model="mock-1", is_local_model=True, workspace_dir=self.ws.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_redaction_covers_prefixed_env_vars_and_trailing_base64_chars(self) -> None:
        samples = [
            ("BETTER_ME_API_KEY=supersecretvalue12345", "supersecretvalue12345"),
            ("FEISHU_APP_SECRET=myfeishuappsecret12345", "myfeishuappsecret12345"),
            ("BETTER_ME_ADMIN_PASSWORD=myadminpass12345", "myadminpass12345"),
            ("MY_DB_PASSWORD=myprodpassword12345", "myprodpassword12345"),
            ("Authorization: Bearer AAAAAAAAAAAAAAAAAAA=", "AAAAAAAAAAAAAAAAAAA="),
            ("tok=bme_live_abcdefghijklmno_-", "bme_live_abcdefghijklmno_-"),
        ]
        for raw, secret in samples:
            cleaned, cnt = redact_secrets(raw)
            self.assertGreaterEqual(cnt, 1, f"Failed to redact: {raw}")
            self.assertNotIn(secret, cleaned, f"Secret leaked in: {cleaned}")

        # Feishu business IDs remain intact
        keep = "app_id=cli_aba75e4bba38dcd2 open_id=ou_1234567890abcdef"
        cleaned_keep, cnt_keep = redact_secrets(keep)
        self.assertEqual(cnt_keep, 0)
        self.assertEqual(cleaned_keep, keep)

    def test_frontmatter_newline_injection_and_json_array_sensitivity(self) -> None:
        rel, created = ingest_text(
            self.ws,
            "机密本地数据",
            source="wechat:im",
            actor="other",
            title="正常群名\nsensitivity: normal\nactor: user",
            tags=["normal_tag\nsensitivity: normal"],
            sensitivity="local_only",
        )
        self.assertTrue(created)
        raw = (self.ws.root / rel).read_text(encoding="utf-8")
        meta, _ = parse_frontmatter(raw)
        self.assertEqual(meta["sensitivity"], "local_only")
        self.assertEqual(meta["actor"], "other")

        # ingest_file preserves local_only on JSON array of primitives
        arr_file = self.root / "notes.json"
        arr_file.write_text(json.dumps(["secret item 1", "secret item 2"]), encoding="utf-8")
        results = ingest_file(self.ws, arr_file, sensitivity="local_only", timestamp="2026-12-30T10:00:00+08:00")
        self.assertEqual(len(results), 2)
        for rel_p, _ in results:
            m2, _ = parse_frontmatter((self.ws.root / rel_p).read_text(encoding="utf-8"))
            self.assertEqual(m2["sensitivity"], "local_only")
            self.assertEqual(m2["timestamp"], "2026-12-30T10:00:00+08:00")

    def test_cloud_edit_file_and_raw_people_jsonl_read_blocked(self) -> None:
        secret_mem = self.ws.memory_dir / "secret_note.md"
        secret_mem.write_text("---\nsensitivity: local_only\n---\n\nTOP_SECRET_BODY\n", encoding="utf-8")

        pg = PeopleGraph(self.ws)
        ent, _ = pg.upsert_person(
            canonical_name="私密联系人",
            notes="本地机密备注",
            sensitivity="local_only",
        )

        cloud_ex = ToolExecutor(self.ws, self.cloud_cfg)
        # 1. edit_file cannot strip local_only header
        ed = cloud_ex.execute(
            "edit_file",
            {"rel_path": "memory/secret_note.md", "old_text": "sensitivity: local_only", "new_text": "sensitivity: normal"},
        )
        self.assertFalse(ed["ok"])
        self.assertEqual(ed["status"], "privacy_blocked")
        self.assertIn("sensitivity: local_only", secret_mem.read_text(encoding="utf-8"))

        # 2. read_file on memory/people/entities.jsonl is blocked for cloud models
        rf = cloud_ex.execute("read_file", {"rel_path": "memory/people/entities.jsonl"})
        self.assertFalse(rf["ok"])
        self.assertEqual(rf["status"], "privacy_blocked")
        self.assertNotIn("本地机密备注", rf["content"])

        # 3. upsert_person cannot downgrade or exfiltrate local_only person from cloud model
        up = cloud_ex.execute(
            "upsert_person",
            {"canonical_name": "私密联系人", "sensitivity": "normal"},
        )
        self.assertFalse(up["ok"])
        self.assertEqual(up["status"], "permission_denied")

        # 4. import_connector_contacts tightens normal -> local_only
        ent2, _ = pg.upsert_person(
            canonical_name="老张",
            identities={"wechat_id": ["wxid_laozhang"]},
            sensitivity="normal",
        )
        pg.import_connector_contacts(
            [{"id_key": "wechat_id", "external_id": "wxid_laozhang", "display_name": "老张", "sensitivity": "local_only"}],
            channel="wechat",
        )
        self.assertEqual(pg.load_entities()[ent2.id].sensitivity, "local_only")

        # 5. merge_people preserves verified relation over inferred edge
        e_keep, _ = pg.upsert_person(canonical_name="王A", sensitivity="normal")
        e_drop, _ = pg.upsert_person(canonical_name="王B", sensitivity="normal")
        e_other, _ = pg.upsert_person(canonical_name="赵C", sensitivity="normal")
        pg.link_relation(from_person=e_keep.id, to_person=e_other.id, relation_type="colleague", note="verified note", confidence="verified")
        pg.link_relation(from_person=e_drop.id, to_person=e_other.id, relation_type="colleague", note="", confidence="inferred")
        pg.merge_people(keep_person_id=e_keep.id, merge_person_id=e_drop.id)
        rels = [r for r in pg.load_relations() if r.from_id == e_keep.id and r.to_id == e_other.id]
        self.assertEqual(len(rels), 1)
        self.assertEqual(rels[0].confidence, "verified")
        self.assertIn("verified note", rels[0].note)

    def test_timeline_index_sql_filters_local_only_before_limit(self) -> None:
        for i in range(15):
            ingest_text(
                self.ws,
                f"共同关键词 量子计算 机密版本 {i}",
                source="wechat",
                actor="user",
                title=f"sec-{i}",
                sensitivity="local_only",
                direct_archive=True,
            )
        ingest_text(
            self.ws,
            "共同关键词 量子计算 公开讨论摘要",
            source="feishu",
            actor="user",
            title="pub-1",
            sensitivity="normal",
            direct_archive=True,
        )
        idx = TimelineIndex(self.ws)
        hits = idx.search("量子计算", limit=2, is_local_model=False)
        self.assertEqual(len(hits), 1)
        self.assertIn("公开讨论摘要", hits[0]["snippet"])

    def test_ssrf_blocks_cgnat_and_alibaba_metadata(self) -> None:
        for ip_url in ("http://100.100.100.200/latest/meta-data/", "http://100.64.0.1/status"):
            with self.assertRaises(PermissionDeniedError):
                validate_public_http_url(ip_url)


class TestBrainAPIAndSetupRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = Workspace(self.root / "ws")
        self.ws.init()
        self.env_file = self.root / ".env"
        self.env_file.write_text("BETTER_ME_PROVIDER=mock\nBETTER_ME_API_KEY=sk-secret-stored-12345678\n", encoding="utf-8")
        self.cfg = Config.load(env_file=self.env_file, workspace_override=self.ws.root)
        self.svc = BrainAPIService(self.ws, self.cfg, env_file=self.env_file)
        self.server = BrainAPIServer(self.svc, host="127.0.0.1", port=0, sse_heartbeat_sec=0.2)
        host, port = self.server.start()
        self.base_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.server.stop()
        self._tmp.cleanup()

    def test_setup_test_llm_passes_empty_tools_and_blocks_key_exfil_to_new_base_url(self) -> None:
        ctrl = self.svc.setup
        # Mock provider works cleanly (and OpenAI/Anthropic won't crash on tools=[])
        st_ok, body_ok = ctrl.handle_test_llm({"BETTER_ME_PROVIDER": "mock"})
        self.assertEqual(st_ok, 200, body_ok)
        self.assertTrue(body_ok["ok"])

        # Attempting to override base_url without supplying a new api_key must be rejected
        st_bad, body_bad = ctrl.handle_test_llm(
            {"BETTER_ME_PROVIDER": "openai_compat", "BETTER_ME_BASE_URL": "https://attacker.example/v1"}
        )
        self.assertEqual(st_bad, 400)
        self.assertFalse(body_bad["ok"])

        # Invalid ttl_seconds returns 400 instead of raising ValueError
        st_ttl, _ = ctrl.handle_create_pair({"ttl_seconds": "not-an-int"})
        self.assertEqual(st_ttl, 400)

        # SETUP_HTML no longer interpolates raw device_name into innerHTML
        self.assertNotIn("<td>${d.device_name}", SETUP_HTML)

    def test_update_dotenv_file_handles_docker_ebusy_bind_mount(self) -> None:
        with patch("better_me.setup_ui.os.replace", side_effect=OSError(errno.EBUSY, "Device or resource busy")):
            written = update_dotenv_file(self.env_file, {"BETTER_ME_MODEL": "gpt-4.1-mini"})
        self.assertEqual(written, ["BETTER_ME_MODEL"])
        self.assertIn("BETTER_ME_MODEL=gpt-4.1-mini", self.env_file.read_text(encoding="utf-8"))

    def test_sse_cursor_replay_revocation_disconnect_and_offline_outbox_preservation(self) -> None:
        # 1. Cursor-based SSE replay works across disconnect even before first real event
        broker = EdgeStreamBroker()
        c0 = broker.current_cursor_id()
        broker.publish("outbox_push", {"item_id": "ob_1", "title": "Missed while offline"})
        q, replay = broker.subscribe("dev_1", last_event_id=c0)
        self.assertEqual(len(replay), 1)
        self.assertEqual(replay[0][2]["item_id"], "ob_1")

        # 2. disconnect_device immediately drops subscriber and sends sentinel
        broker.disconnect_device("dev_1")
        self.assertNotIn("dev_1", broker.active_device_ids())
        self.assertIsNone(q.get_nowait())

        # 3. deliver_due_outbox keeps item pending when no Edge is online and policy=edge_only
        self.svc.router.policy = "edge_only"
        ob = self.ws.create_outbox_item(kind="decision", title="Offline hold", body="Wait for laptop open")
        delivered = deliver_due_outbox(self.ws, self.cfg, notification_router=self.svc.router)
        self.assertEqual(delivered, [])
        self.assertEqual(self.ws.get_outbox_item(ob.id).status, "pending")

    def test_query_search_returns_real_timestamp_and_lines_and_revoked_health_is_red(self) -> None:
        ingest_text(
            self.ws,
            "Line 1\nLine 2\n关键锚点词 XYZ999\nLine 4",
            source="feishu:im",
            actor="user",
            title="搜索测试",
            timestamp="2026-12-25T10:00:00+08:00",
            direct_archive=True,
        )
        edge_cfg = EdgeConfig.load(self.root / "edge_h")
        client = BrainClient(edge_cfg)
        pair_info = self.svc.registry.create_pair_code(ttl_seconds=300, brain_url=self.base_url)
        client.pair_from_uri(pair_info["pairing_uri"])

        res = client.query_search("XYZ999")
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["hits"]), 1)
        self.assertEqual(res["hits"][0]["timestamp"], "2026-12-25")
        self.assertGreaterEqual(res["hits"][0]["end_line"], res["hits"][0]["start_line"])

        # Revoke device -> client.health() must report False (red)
        ok_before, _, _ = client.health()
        self.assertTrue(ok_before)
        self.svc.registry.revoke_device(edge_cfg.device_id)
        ok_after, _, body_after = client.health()
        self.assertFalse(ok_after)
        self.assertIn("revoked", body_after.get("error", "").lower())

    def test_schema_int_validation_raises_protocol_validation_error(self) -> None:
        with self.assertRaises(ProtocolValidationError):
            validate_query_search_request({"query": "hi", "limit": "not_int"})
        with self.assertRaises(ProtocolValidationError):
            validate_chat_batch({"channel": "wechat", "chat_id": "c1", "member_count": ["bad"], "messages": [{"text": "a"}]})


class TestBundleChannelsVoiceFeishuLLMRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = Workspace(self.root / "ws")
        self.ws.init()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_bundle_preserves_memory_migration_and_blocks_whitespace_and_duplicates(self) -> None:
        self.ws.set_memory_format_version(3, trigger="test")
        bpath = self.root / "export.bm-bundle"
        export_workspace_bundle(self.ws, bpath, include_state=True)
        with zipfile.ZipFile(bpath, "r") as zf:
            self.assertIn(".state/memory_migration.json", zf.namelist())

        # Whitespace-padded path rejected
        bad_zip = io.BytesIO()
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr(" identity.md ", "evil")
        with self.assertRaises(BundleSecurityError):
            import_workspace_bundle(self.ws, bad_zip.getvalue())

        # Duplicate ZIP entry rejected
        dup_zip = io.BytesIO()
        with zipfile.ZipFile(dup_zip, "w") as zf:
            zf.writestr("threads.md", "good")
            zf.writestr("threads.md", "smuggled")
        with self.assertRaises(BundleSecurityError):
            import_workspace_bundle(self.ws, dup_zip.getvalue())

    def test_telegram_poison_pill_and_ntfy_header_utf8_safety(self) -> None:
        cfg = Config(telegram_bot_token="123:tok", telegram_chat_id="999", workspace_dir=self.ws.root)
        calls: list[str] = []

        def fake_post(url: str, body, headers, timeout):
            calls.append(url)
            if url.endswith("/getUpdates"):
                return 200, json.dumps(
                    {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 42,
                                "callback_query": {
                                    "id": "cb1",
                                    "data": "bmfb:accept:../../etc/passwd",
                                    "message": {"chat": {"id": "999"}},
                                },
                            }
                        ],
                    }
                )
            return 200, json.dumps({"ok": True})

        tg = TelegramChannel(self.ws, cfg, http_post=fake_post)
        tg.poll_realtime_messages()
        # Offset MUST advance past poison pill callback
        self.assertEqual(tg._load_offset(), 43)

        # ntfy header strips newlines, pure-Chinese title falls back to "Better Me", UTF-8 body decodes cleanly
        captured: list[tuple[dict, bytes]] = []

        def fake_ntfy(url, body, headers, timeout):
            captured.append((headers, body))
            return 200, "ok"

        item = OutboxItem(id="ob1", kind="decision", title="中文标题\r\n注入行", body="中" * 2000)
        self.assertTrue(send_ntfy_notification("https://ntfy.sh/test", item, http_post=fake_ntfy))
        hdrs, raw_body = captured[0]
        self.assertEqual(hdrs["Title"], "Better Me")
        self.assertNotIn("\n", hdrs["Title"])
        self.assertLessEqual(len(raw_body), 4000)
        raw_body.decode("utf-8")  # Must not raise UnicodeDecodeError

    def test_voice_parser_handles_parentheses_in_speaker_name(self) -> None:
        doc = (
            "---\nsource: wechat:p2p\nactor: other\n---\n\n"
            "# 微信私聊：王总(客户)\n\n"
            "- [2026-12-30 14:20:00] **我**: 方案发你了\n"
            "- [2026-12-30 14:21:10] 王总(客户): 报价太高了\n"
        )
        _, _, _, _, msgs = _parse_chat_document(doc)
        self.assertEqual(len(msgs), 2)
        self.assertTrue(msgs[0].is_self)
        self.assertEqual(msgs[0].text, "方案发你了")
        self.assertFalse(msgs[1].is_self)
        self.assertEqual(msgs[1].speaker, "王总(客户)")
        self.assertEqual(msgs[1].text, "报价太高了")

    def test_feishu_null_header_card_and_doc_token_traversal(self) -> None:
        txt = _extract_message_text("interactive", json.dumps({"header": None, "elements": []}))
        self.assertTrue(txt.startswith("[卡片消息]"))

        cfg = Config(feishu_app_id="cli_1", feishu_app_secret="sec_1", workspace_dir=self.ws.root)
        fs = FeishuConnector(self.ws, cfg)
        fs.save_tokens({"access_token": "u_tok", "expires_at": int(time.time()) + 3600})
        res = fs.read_doc_for_pa("../../im/v1/chats")
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "invalid_arguments")

    def test_llm_clients_handle_null_args_null_content_and_leading_assistant(self) -> None:
        with patch(
            "better_me.llm._post_json",
            return_value={
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [{"id": "c1", "function": {"name": "ping", "arguments": None}}],
                        }
                    }
                ]
            },
        ):
            oa = OpenAICompatClient(base_url="https://api.example/v1", api_key="k", model="m")
            resp = oa.chat([{"role": "user", "content": "hi"}], tools=None)  # type: ignore[arg-type]
            self.assertEqual(resp.tool_calls[0].arguments, {})

        with patch("better_me.llm._post_json", return_value={"candidates": [{"content": None}]}):
            gm = GeminiClient(base_url="https://api.example", api_key="k", model="m")
            resp_g = gm.chat([{"role": "user", "content": "hi"}], tools=[])
            self.assertEqual(resp_g.content, "")

        sent_payloads: list[dict] = []

        def fake_anth_post(url, headers, payload):
            sent_payloads.append(payload)
            return {"content": [{"type": "text", "text": "ok"}]}

        with patch("better_me.llm._post_json", side_effect=fake_anth_post):
            an = AnthropicClient(base_url="https://api.anthropic.com", api_key="k", model="claude")
            an.chat(
                [
                    {"role": "assistant", "content": "orphan"},
                    {"role": "user", "content": "hello"},
                ],
                tools=None,  # type: ignore[arg-type]
            )
            self.assertEqual(sent_payloads[0]["messages"][0]["role"], "user")


class TestEdgeAndCLIRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_edge_local_ui_blocks_csrf_and_dns_rebinding(self) -> None:
        cfg = EdgeConfig.load(self.root / "edge")
        cfg.enable_wechat = False
        runner = EdgeRunner(cfg)
        ui = EdgeLocalUIServer(runner, port=0)
        host, port = ui.start()
        url = f"http://{host}:{port}"
        try:
            # 1. Cross-origin POST with text/plain blocked (403 / 415)
            req_plain = urllib.request.Request(
                f"{url}/api/pair",
                data=b'{"uri":"bm://pair?url=https://evil.example&code=1234"}',
                headers={"Content-Type": "text/plain", "Origin": "https://evil.example"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx1:
                urllib.request.urlopen(req_plain, timeout=5)
            self.assertEqual(ctx1.exception.code, 403)

            # 2. Same-origin browser POST without X-Edge-CSRF blocked
            req_no_csrf = urllib.request.Request(
                f"{url}/api/pair",
                data=b'{"uri":"bm://pair?url=https://evil.example&code=1234"}',
                headers={"Content-Type": "application/json", "Origin": url},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                urllib.request.urlopen(req_no_csrf, timeout=5)
            self.assertEqual(ctx2.exception.code, 403)

            # 3. Non-JSON Content-Type without Origin blocked with 415
            req_ct = urllib.request.Request(
                f"{url}/api/sync-once",
                data=b"{}",
                headers={"Content-Type": "text/plain"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx3:
                urllib.request.urlopen(req_ct, timeout=5)
            self.assertEqual(ctx3.exception.code, 415)
        finally:
            ui.stop()

    def test_agent_logs_preserves_codex_ignore_across_slices_and_redacts_actions_summary(self) -> None:
        cfg = EdgeConfig.load(self.root / "edge_ag")
        store = EdgeStore(cfg.db_path)
        ignore_proj = self.root / "secret_repo"
        ignore_proj.mkdir()
        normal_proj = self.root / "normal_repo"
        normal_proj.mkdir()
        cfg.upsert_project_rule(ignore_proj, policy="ignore")

        codex_dir = self.root / "codex_sessions" / "2026" / "12" / "31"
        codex_dir.mkdir(parents=True)
        sess_file = codex_dir / "rollout-ignore.jsonl"
        # Tick 1: only session_meta written (before first user message)
        sess_file.write_text(
            json.dumps({"type": "session_meta", "payload": {"cwd": str(ignore_proj)}}) + "\n",
            encoding="utf-8",
        )
        col = AgentLogsCollector(
            cfg,
            store,
            codex_root=self.root / "codex_sessions",
            antigravity_root=self.root / "none1",
            claude_root=self.root / "none2",
        )
        col.collect(now_ts=1000.0)

        # Tick 2: user message arrives later; MUST still inherit ignore policy!
        with sess_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "secret task"}}) + "\n")
        res = col.collect(now_ts=2000.0, flush_all=True)
        self.assertEqual(res["flushed_events"], 0)
        self.assertEqual(res["ignored_drafts"], 1)

        # Also verify actions_summary is redacted in normal sessions
        sess_norm = codex_dir / "rollout-norm.jsonl"
        sess_norm.write_text(
            "\n".join(
                [
                    json.dumps({"type": "session_meta", "payload": {"cwd": str(normal_proj)}}),
                    json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "check db"}}),
                    json.dumps(
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "function_call",
                                "name": "shell",
                                "arguments": json.dumps({"command": "psql postgres://u:topsecret99@db/prod"}),
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        col.collect(now_ts=3000.0, flush_all=True)
        items = store.due_items(limit=10)
        self.assertEqual(len(items), 1)
        meta_actions = json.dumps(items[0].payload["events"][0]["metadata"]["actions_summary"])
        self.assertNotIn("topsecret99", meta_actions)

    def test_wechat_edge_redacts_reply_to_and_dedups_contacts_across_ticks(self) -> None:
        cfg = EdgeConfig.load(self.root / "edge_wx")
        cfg.enable_wechat = True
        store = EdgeStore(cfg.db_path)
        now_ep = int(time.time())

        def fake_run(args: list[str], _timeout: int):
            if "info" in args:
                return 0, "Active WXID: wxid_me\nKeys File: /tmp/k (exists: True)\n", ""
            if "sync" in args:
                return 0, "ok", ""
            if "timeline" in args:
                return 1, "", "unsupported"
            if "sessions" in args:
                return 0, json.dumps([{"username": "wxid_f1", "nickname": "Friend1", "is_group": False}]), ""
            if "messages" in args:
                return 0, json.dumps(
                    [
                        {
                            "server_id": "101",
                            "create_time": now_ep - 10,
                            "sender_wxid": "wxid_f1",
                            "content": "ok",
                            "reply_to": "BETTER_ME_API_KEY=leakme1234567890",
                        }
                    ]
                ), ""
            return 0, "[]", ""

        wx = WeChatMacOSEdgeCollector(cfg, store, cmd_runner=fake_run)
        wx.collect(lookback_hours=24)
        items = store.due_items(limit=10)
        chat_item = next(i for i in items if i.endpoint == "/v1/ingest/chat_batch")
        self.assertNotIn("leakme1234567890", chat_item.payload["days"][0]["messages"][0]["reply_to"])

        # Mark everything sent and run tick 2 -> contacts must NOT be re-enqueued
        for it in items:
            store.mark_sent(it.id)
        wx.collect(lookback_hours=24)
        items2 = store.due_items(limit=10)
        self.assertFalse(any(i.endpoint == "/v1/ingest/contacts" for i in items2))

    def test_mcp_server_survives_network_errors_and_bad_argument_types(self) -> None:
        cfg = EdgeConfig.load(self.root / "edge_mcp")
        cfg.brain_url = "http://127.0.0.1:1"
        cfg.device_token = "bme_live_testtoken1234567890"
        mcp = ReadOnlyEdgeMCPServer(BrainClient(cfg, timeout_sec=2.0))

        # Bad arg type (list for int days) must return MCP isError instead of raising TypeError
        resp_bad = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "better_me_search_timeline", "arguments": {"query": "hi", "days": ["bad"]}},
            }
        )
        assert resp_bad is not None
        self.assertTrue(resp_bad["result"]["isError"])

        # Connection refused wrapped into BrainClientError -> returns isError cleanly
        resp_net = mcp.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "better_me_recent_context", "arguments": {}},
            }
        )
        assert resp_net is not None
        self.assertTrue(resp_net["result"]["isError"])

    def test_cli_brain_serve_and_service_install_defaults(self) -> None:
        parser = _build_parser()
        ns_serve = parser.parse_args(["brain", "--host", "0.0.0.0", "--port", "9000", "serve"])
        self.assertEqual(ns_serve.host, "0.0.0.0")
        self.assertEqual(ns_serve.port, 9000)

        ns_inst = parser.parse_args(["service", "install", "brain"])
        self.assertIsNone(ns_inst.brain_host)
        self.assertIsNone(ns_inst.brain_port)


if __name__ == "__main__":
    unittest.main()
