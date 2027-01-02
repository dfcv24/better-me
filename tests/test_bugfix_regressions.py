"""Regression tests covering verified security, privacy, protocol, and runtime bug fixes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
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
from better_me.engine import BetterMeEngine
from better_me.guard import (
    PermissionDeniedError,
    check_pa_write_allowed,
    enforce_pa_provenance_header,
    safe_resolve,
    validate_public_http_url,
)
from better_me.index import TimelineIndex
from better_me.ingest import ingest_file, ingest_text, parse_frontmatter
from better_me.llm import AnthropicClient, GeminiClient, LLMError, OpenAICompatClient
from better_me.people import PeopleGraph
from better_me.qr import encode_qr_matrix
from better_me.relay import FeishuRelayCore
from better_me.replay import run_chronological_replay
from better_me.scheduler import deliver_due_outbox
from better_me.setup_ui import SETUP_HTML, SetupController, update_dotenv_file
from better_me.tools import ToolExecutor
from better_me.voice import _parse_chat_document
from better_me.workspace import OutboxItem, Workspace
from better_me_edge.client import BrainClient, BrainClientError
from better_me_edge.collectors.agent_logs import AgentLogsCollector
from better_me_edge.collectors.wechat_macos import WeChatMacOSEdgeCollector
from better_me_edge.config import EdgeConfig
from better_me_edge.ipc import EdgeIPCServer
from better_me_edge.mcp_server import ReadOnlyEdgeMCPServer
from better_me_edge.queue import EdgeStore
from better_me_edge.runner import EdgeRunner
from better_me_protocol.redact import redact_secrets
from better_me_protocol.schema import (
    ProtocolValidationError,
    build_pairing_uri,
    validate_chat_batch,
    validate_query_search_request,
)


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

    def test_edge_ipc_framing_redaction_and_clean_eof_shutdown(self) -> None:
        cfg = EdgeConfig.load(self.root / "edge")
        cfg.enable_wechat = False
        runner = EdgeRunner(cfg)

        in_lines = "\n".join(
            [
                "not valid json",
                json.dumps({"id": "r1", "method": "status"}),
                json.dumps({"id": "r2", "method": "unknown sk-secret12345678901234567890"}),
                json.dumps({"id": "r3", "method": "shutdown"}),
            ]
        ) + "\n"
        out_buf = io.StringIO()
        ipc = EdgeIPCServer(runner, in_stream=io.StringIO(in_lines), out_stream=out_buf)
        restart_flag = ipc.serve(run_background_loop=False)
        self.assertFalse(restart_flag)

        frames = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
        self.assertTrue(any(f.get("type") == "ready" for f in frames))

        by_id = {f.get("id"): f for f in frames if f.get("type") == "response" and f.get("id")}
        self.assertTrue(by_id["r1"]["ok"])
        self.assertNotIn("device_token", by_id["r1"]["result"]["config"])
        self.assertFalse(by_id["r2"]["ok"])
        self.assertNotIn("sk-secret12345678901234567890", by_id["r2"]["error"])
        self.assertTrue(by_id["r3"]["ok"])

    def test_parse_pairing_uri_tolerates_cli_block_quotes_and_double_paste(self) -> None:
        from better_me_protocol.schema import parse_pairing_uri

        base = "bm://pair?url=https%3A%2F%2Fbrain.example.com&code=8492-K7X9"
        # 1. Full Setup dashboard block with CLI line
        block = f'{base}\n\nCLI: better-me-edge pair "{base}"'
        self.assertEqual(parse_pairing_uri(block), ("https://brain.example.com", "8492-K7X9"))
        # 2. Accidental back-to-back double paste
        self.assertEqual(parse_pairing_uri(base + base), ("https://brain.example.com", "8492-K7X9"))
        # 3. Wrapped in CLI command with quotes
        self.assertEqual(parse_pairing_uri(f'better-me-edge pair "{base}"'), ("https://brain.example.com", "8492-K7X9"))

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


class TestPass2HardeningRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = Workspace(self.root / "ws")
        self.ws.init()
        self.cloud_cfg = Config(provider="mock", model="mock-1", is_local_model=False, workspace_dir=self.ws.root)
        self.local_cfg = Config(provider="mock", model="mock-1", is_local_model=True, workspace_dir=self.ws.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pass2_redaction_cjk_trailing_dash_backticks_and_bms_tokens(self) -> None:
        samples = [
            "密钥sk-abc123def456ghi789012-测试",
            "安装令牌 bms_0123456789abcdef0123456789 请保密",
            "运行 `BETTER_ME_API_KEY=secretvalue12345`",
            "FEISHU_RELAY_SECRET=myrelaysecret123",
            "BETTER_ME_NTFY_TOKEN=ntfytoken12345",
        ]
        for s in samples:
            redacted, count = redact_secrets(s)
            self.assertGreaterEqual(count, 1, f"Expected redaction for: {s}")
            self.assertNotIn("abc123def456", redacted)
            self.assertNotIn("bms_0123456789", redacted)
            self.assertNotIn("secretvalue12345", redacted)
            self.assertNotIn("myrelaysecret123", redacted)
            self.assertNotIn("ntfytoken12345", redacted)

    def test_pass2_case_insensitive_apfs_guard_provenance_and_ipv6_ssrf(self) -> None:
        for bad in (".State/secret.json", ".Git/HEAD", "memory/people/Entities.jsonl", "memory/Chat_Policies.json"):
            with self.assertRaises(PermissionDeniedError):
                check_pa_write_allowed(self.ws.root, bad)
        with self.assertRaises(PermissionDeniedError):
            safe_resolve(self.ws.root, ".State/devices.json")

        ent_path = self.ws.root / "memory" / "people" / "Entities.jsonl"
        ent_path.parent.mkdir(parents=True, exist_ok=True)
        ent_path.write_text('{"id":"p1","sensitivity":"local_only"}\n', encoding="utf-8")
        ex = ToolExecutor(self.ws, self.cloud_cfg)
        res = ex.execute("read_file", {"rel_path": "memory/people/Entities.jsonl"})
        self.assertFalse(res.get("ok"))
        self.assertEqual(res.get("status"), "privacy_blocked")

        # Spoofed actor: pa inside another YAML field must NOT bypass provenance header prepend
        spoofed = "---\ntitle: actor: pa\n---\nbody\n"
        out_spoofed = enforce_pa_provenance_header(spoofed, rel_path="outputs/report.md")
        self.assertTrue(out_spoofed.startswith("---\nactor: pa\nsource: better_me_background\n---\n"))
        # Real actor: pa frontmatter passes unchanged
        real_pa = "---\nactor: pa\ntitle: ok\n---\nbody\n"
        self.assertEqual(enforce_pa_provenance_header(real_pa, rel_path="outputs/report.md"), real_pa)

        # IPv6 NAT64 / SIIT / 6to4 / Teredo must be rejected
        for url in (
            "http://[64:ff9b::169.254.169.254]/latest/meta-data/",
            "http://[::ffff:0:127.0.0.1]/",
            "http://[2002:7f00:0001::1]/",
            "http://[2001:0000:4136:e378:8000:63bf:3fff:fdd2]/",
        ):
            with self.assertRaises(PermissionDeniedError, msg=f"Should block {url}"):
                validate_public_http_url(url)

    def test_pass2_write_file_and_link_relation_block_local_only_for_cloud(self) -> None:
        p = self.ws.root / "memory" / "secret_note.md"
        p.write_text("---\nsensitivity: local_only\n---\nTop secret\n", encoding="utf-8")
        cloud_ex = ToolExecutor(self.ws, self.cloud_cfg)
        res_w = cloud_ex.execute("write_file", {"rel_path": "memory/secret_note.md", "content": "overwritten"})
        self.assertFalse(res_w.get("ok"))
        self.assertIn("local_only", json.dumps(res_w, ensure_ascii=False))

        pg = PeopleGraph(self.ws)
        e_sec, _ = pg.upsert_person(
            canonical_name="机密联系人",
            identities={"wechat_id": ["wx_sec_1"]},
            sensitivity="local_only",
        )
        e_pub, _ = pg.upsert_person(
            canonical_name="普通联系人",
            identities={"wechat_id": ["wx_pub_1"]},
            sensitivity="normal",
        )
        res_link_cloud = cloud_ex.execute(
            "link_relation",
            {"from_person": e_pub.id, "to_person": e_sec.id, "relation_type": "colleague"},
        )
        self.assertFalse(res_link_cloud.get("ok"))

        local_ex = ToolExecutor(self.ws, self.local_cfg)
        res_link_local = local_ex.execute(
            "link_relation",
            {"from_person": e_pub.id, "to_person": e_sec.id, "relation_type": "colleague"},
        )
        self.assertTrue(res_link_local.get("ok"), str(res_link_local))

    def test_pass2_wechat_edge_sensitivity_and_message_dedup(self) -> None:
        cfg = EdgeConfig.load(self.root / "edge_wx2")
        cfg.enable_wechat = True
        cfg.wechat_sensitivity = "local_only"
        store = EdgeStore(cfg.db_path)
        now_ep = int(time.time())

        def fake_run(cmd: list[str], _timeout: int = 30) -> tuple[int, str, str]:
            if "info" in cmd:
                return 0, "Active WXID: wxid_me\nKeys File: /tmp/k (exists: True)\n", ""
            if "sync" in cmd:
                return 0, "ok", ""
            if "timeline" in cmd:
                return 0, json.dumps(
                    {
                        "messages": [
                            {
                                "server_id": "9901",
                                "session": "wxid_s1",
                                "session_display_name": "密友",
                                "is_group": False,
                                "sender_wxid": "wxid_s1",
                                "sender_name": "密友",
                                "create_time": now_ep - 10,
                                "content": "不要重复同步我",
                            }
                        ],
                        "has_more": False,
                    }
                ), ""
            if "sessions" in cmd:
                return 0, json.dumps([{"username": "wxid_s1", "nickname": "密友", "is_group": False}]), ""
            if "crm" in cmd or "contacts" in cmd:
                return 0, json.dumps([{"username": "wxid_s1", "remark": "密友", "nick_name": "密友"}]), ""
            return 0, "[]", ""

        wx = WeChatMacOSEdgeCollector(cfg, store, cmd_runner=fake_run)
        wx.collect(lookback_hours=24)
        items = store.due_items(limit=20)
        contact_item = next(i for i in items if i.endpoint == "/v1/ingest/contacts")
        self.assertEqual(contact_item.payload.get("sensitivity"), "local_only")
        chat_items = [i for i in items if i.endpoint == "/v1/ingest/chat_batch"]
        self.assertEqual(len(chat_items), 1)

        # Verify Brain ingests contact sensitivity into PeopleGraph
        svc = BrainAPIService(self.ws, self.local_cfg)
        st, _ = svc.handle_ingest_contacts(contact_item.payload, device={"device_id": "dev1"})
        self.assertEqual(int(st), 200)
        pg = PeopleGraph(self.ws)
        entities = pg.load_entities()
        matched = [e for e in entities.values() if "wxid_s1" in e.identities.get("wechat_id", [])]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0].sensitivity, "local_only")
        # Cloud model must not see the local_only contact via query_network
        self.assertEqual(pg.query_network(query="密友", is_local_model=False)["people"], [])

        # Mark all items sent and run tick 2 with identical timeline -> must NOT re-enqueue message or contacts
        for it in items:
            store.mark_sent(it.id)
        wx.collect(lookback_hours=24)
        items2 = store.due_items(limit=20)
        self.assertEqual(items2, [])

    def test_pass2_sse_broker_boot_scoped_cursor_across_restart(self) -> None:
        b1 = EdgeStreamBroker()
        b1.publish("outbox_push", {"id": "o1"})
        q1, evs1, cursor1 = b1.subscribe_with_cursor("dev1", last_event_id="")
        b1.unsubscribe("dev1", q1)
        self.assertEqual(evs1, [])
        self.assertTrue(cursor1.startswith("cursor_"))

        # Simulate Brain restart -> new broker with different boot_id
        b2 = EdgeStreamBroker()
        b2.publish("outbox_push", {"id": "o2"})
        q2, replayed, cursor2 = b2.subscribe_with_cursor("dev1", last_event_id=cursor1)
        try:
            self.assertEqual([ev[2]["id"] for ev in replayed], ["o2"])
            self.assertNotEqual(cursor2, cursor1)
        finally:
            b2.unsubscribe("dev1", q2)

    def test_pass2_workspace_rollback_outbox_integrity_and_config_env(self) -> None:
        # Commit 1 baseline
        base_commit = self.ws.snapshot("baseline")["commit"]
        extra_file = self.ws.root / "memory" / "added_later.md"
        extra_file.write_text("temporary\n", encoding="utf-8")
        self.ws.snapshot("added later")
        self.assertTrue(extra_file.exists())

        self.ws.rollback_to(base_commit)
        self.assertFalse(extra_file.exists(), "rollback_to must remove files created after target commit")

        # Mismatched outbox id vs filename stem must be ignored by list_outbox
        bad_path = self.ws.outbox_dir / "obx_filename.json"
        bad_item = OutboxItem(id="obx_different", kind="reminder", title="t", body="b")
        bad_path.write_text(json.dumps(bad_item.to_dict()), encoding="utf-8")
        self.assertEqual([i.id for i in self.ws.list_outbox()], [])

        # Naive `now` and whitespace-padded deliver_after in due_outbox_items
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        good = OutboxItem(id="obx_good_1", kind="reminder", title="Due", body="Now", deliver_after=f"  {past}  ")
        self.ws.save_outbox_item(good)
        due = self.ws.due_outbox_items(now=datetime.now())
        self.assertEqual([i.id for i in due], ["obx_good_1"])

        # Empty BETTER_ME_WORKSPACE= in .env must not clobber default; provider-specific API key wins
        dotenv_path = self.root / ".env"
        dotenv_path.write_text(
            "BETTER_ME_WORKSPACE=\n"
            "BETTER_ME_PROVIDER=anthropic\n"
            "OPENAI_API_KEY=sk-wrong-openai-key\n"
            "ANTHROPIC_API_KEY=sk-ant-correct-key\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {}, clear=True):
            loaded = Config.load(env_file=dotenv_path)
        self.assertEqual(loaded.api_key, "sk-ant-correct-key")
        self.assertEqual(loaded.workspace_dir.name, "workspace")

    def test_pass2_agent_logs_truncation_clears_stale_project_and_draft(self) -> None:
        cfg = EdgeConfig.load(self.root / "edge_trunc")
        ignored_dir = self.root / "secret_proj"
        normal_dir = self.root / "normal_proj"
        ignored_dir.mkdir()
        normal_dir.mkdir()
        cfg.upsert_project_rule(ignored_dir, policy="ignore")
        cfg.upsert_project_rule(normal_dir, policy="normal")
        store = EdgeStore(cfg.db_path)

        codex_root = self.root / "codex"
        day_dir = codex_root / "2026" / "05" / "01"
        day_dir.mkdir(parents=True)
        sess = day_dir / "rollout-1.jsonl"
        sess.write_text(
            json.dumps({"type": "session_meta", "payload": {"cwd": str(ignored_dir)}}) + "\n"
            + json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "Secret padding " + "x" * 200}}) + "\n",
            encoding="utf-8",
        )
        collector = AgentLogsCollector(cfg, store, codex_root=codex_root, antigravity_root=self.root / "ag", claude_root=self.root / "cl")
        collector.collect(now_ts=1000.0, flush_all=False)
        stored_proj = store.get_kv(f"agent_project:{sess.resolve()}", "")
        self.assertTrue(stored_proj)
        self.assertEqual(Path(stored_proj).resolve(), ignored_dir.resolve())

        # Now truncate the same file to a shorter session in normal_dir
        sess.write_text(
            json.dumps({"type": "session_meta", "payload": {"cwd": str(normal_dir)}}) + "\n"
            + json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "Fresh normal task"}}) + "\n",
            encoding="utf-8",
        )
        res = collector.collect(now_ts=2000.0, flush_all=True)
        self.assertEqual(res["flushed_events"], 1)
        self.assertEqual(res["ignored_drafts"], 0)
        items = store.due_items(limit=10)
        self.assertEqual(len(items), 1)
        self.assertIn("Fresh normal task", items[0].payload["events"][0]["content"])

    def test_pass2_feishu_non_dict_relay_shutdown_edge_rule_and_replay_cutoff(self) -> None:
        # Non-dict JSON in Feishu message content must not raise AttributeError
        self.assertEqual(_extract_message_text("text", "null"), "[text] null")
        self.assertEqual(_extract_message_text("post", "[1, 2]"), "[post] [1, 2]")

        # FeishuRelayCore.notify_shutdown wakes poll_events promptly
        relay = FeishuRelayCore(
            app_id="cli_x",
            app_secret="sec_x",
            relay_secret="rel_x",
            http_fn=lambda *_args, **_kw: {"data": {"open_id": "ou_u1", "name": "Alice"}},
        )
        result_box: list[dict] = []

        def _poll() -> None:
            result_box.append(relay.poll_events("u_tok_1", timeout_sec=10.0))

        t = threading.Thread(target=_poll)
        t.start()
        time.sleep(0.05)
        relay.notify_shutdown()
        t.join(timeout=2.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(result_box, [{"ok": True, "open_id": "ou_u1", "events": []}])

        # EdgeConfig.upsert_project_rule preserves git_watch & doc_globs when omitted
        ecfg = EdgeConfig.load(self.root / "edge_rule")
        proj = self.root / "myrepo"
        proj.mkdir()
        ecfg.upsert_project_rule(proj, policy="normal", git_watch=True, doc_globs=["SPEC.md"])
        updated = ecfg.upsert_project_rule(proj, policy="local_only")
        self.assertEqual(updated.policy, "local_only")
        self.assertTrue(updated.git_watch)
        self.assertEqual(updated.doc_globs, ["SPEC.md"])

        # Replay respects wake_hour cutoff (post-wake_hour event must NOT be ingested in earlier wakeup)
        replay_ws = Workspace(self.root / "replay_ws")
        replay_ws.init()
        replay_cfg = Config(provider="mock", model="mock-1", is_local_model=True, workspace_dir=replay_ws.root)
        events_file = self.root / "events.jsonl"
        events_file.write_text(
            json.dumps({"timestamp": "2026-05-01T08:00:00+00:00", "source": "chat", "content": "Morning note"}) + "\n"
            + json.dumps({"timestamp": "2026-05-01T21:00:00+00:00", "source": "chat", "content": "Late evening note"}) + "\n",
            encoding="utf-8",
        )
        reports = run_chronological_replay(events_file, replay_ws, replay_cfg, wake_hour="09:00:00+00:00")
        self.assertEqual(len(reports), 2)
        self.assertEqual(reports[0]["day"], "2026-05-01")
        self.assertEqual(reports[0]["ingested_count"], 1)
        self.assertEqual(reports[1]["day"], "2026-05-02")
        self.assertEqual(reports[1]["ingested_count"], 1)


class TestPass3HardeningRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = Workspace(self.root / "ws")
        self.ws.init()
        self.cloud_cfg = Config(provider="mock", model="mock-1", is_local_model=False, workspace_dir=self.ws.root)
        self.local_cfg = Config(provider="mock", model="mock-1", is_local_model=True, workspace_dir=self.ws.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pass3_qr_timing_patterns_intact_across_payloads(self) -> None:
        for payload in (
            "hello",
            "bm://pair?url=https%3A%2F%2Fbrain.example.com&code=ABCD-EFGH",
            "bm://pair?url=https%3A%2F%2F203-0-113-10.sslip.io%3A8790&code=1234-5678&extra=" + "a" * 160,
        ):
            mat = encode_qr_matrix(payload)
            size = len(mat)
            # ISO/IEC 18004 timing patterns at row 6 and col 6 must alternate dark/light including (6,8) & (8,6)
            self.assertTrue(mat[6][8], f"(6,8) timing module corrupted for len={len(payload)}")
            self.assertTrue(mat[8][6], f"(8,6) timing module corrupted for len={len(payload)}")
            for i in range(8, size - 8):
                expected = i % 2 == 0
                self.assertEqual(mat[6][i], expected, f"horizontal timing broken at (6,{i})")
                self.assertEqual(mat[i][6], expected, f"vertical timing broken at ({i},6)")

    def test_pass3_redaction_linear_time_redos_bearer_ci_and_idempotent(self) -> None:
        t0 = time.monotonic()
        _, cnt = redact_secrets("password" + " " * 30_000 + "!")
        elapsed = time.monotonic() - t0
        self.assertEqual(cnt, 0)
        self.assertLess(elapsed, 0.5, f"ReDoS regression: took {elapsed:.2f}s")

        red_b, cnt_b = redact_secrets("Authorization: bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9")
        self.assertEqual(cnt_b, 1)
        self.assertNotIn("eyJhbGciOiJI", red_b)

        # Second pass must be idempotent (count == 0)
        red2, cnt2 = redact_secrets("password=[REDACTED_SECRET]")
        self.assertEqual(cnt2, 0)
        self.assertEqual(red2, "password=[REDACTED_SECRET]")

    def test_pass3_crlf_frontmatter_and_hot_context_local_only_guard(self) -> None:
        meta, body = parse_frontmatter("---\r\nsensitivity: local_only\r\n---\r\nSecret CRLF\r\n")
        self.assertEqual(meta.get("sensitivity"), "local_only")
        self.assertIn("Secret CRLF", body)

        (self.ws.root / "identity.md").write_text("---\r\nsensitivity: local_only\r\n---\r\nTOP_SECRET_ID\r\n", encoding="utf-8")
        (self.ws.root / "threads.md").write_text("---\nsensitivity: local_only\n---\nTOP_SECRET_THREAD\n", encoding="utf-8")
        (self.ws.memory_dir / "self.md").write_text("---\r\nsensitivity: local_only\r\n---\r\nTOP_SECRET_SELF\r\n", encoding="utf-8")
        topics = self.ws.memory_dir / "topics"
        topics.mkdir(parents=True, exist_ok=True)
        (topics / "private_medical.md").write_text("---\nsensitivity: local_only\n---\nMEDICAL\n", encoding="utf-8")

        eng = BetterMeEngine(self.ws, self.cloud_cfg)
        id_txt, mem_secs, cold_topics, threads_txt, _, blocked, _, _, _, _ = eng._collect_hot_context()
        self.assertNotIn("TOP_SECRET_ID", id_txt)
        self.assertNotIn("TOP_SECRET_THREAD", threads_txt)
        self.assertNotIn("TOP_SECRET_SELF", mem_secs.get("memory/self.md", ""))
        self.assertNotIn("memory/topics/private_medical.md", cold_topics)
        self.assertIn("identity.md", blocked)
        self.assertIn("threads.md", blocked)
        self.assertIn("memory/self.md", blocked)

    def test_pass3_setup_provider_switch_config_validation_and_env_empty_shadow(self) -> None:
        env_path = self.root / ".env"
        env_path.write_text(
            "BETTER_ME_PROVIDER=openai_compat\n"
            "BETTER_ME_BASE_URL=https://api.openai.com/v1\n"
            "BETTER_ME_API_KEY=sk-existing-secret-1234567890\n",
            encoding="utf-8",
        )
        # Empty os.environ placeholder (like Docker env_file) must NOT shadow saved .env values
        with patch.dict(os.environ, {"BETTER_ME_API_KEY": "", "BETTER_ME_EDGE_FALLBACK_MIN": "notanint"}, clear=True):
            cfg = Config.load(env_file=env_path)
        self.assertEqual(cfg.api_key, "sk-existing-secret-1234567890")
        self.assertEqual(cfg.edge_fallback_minutes, 5)

        svc = BrainAPIService(self.ws, cfg, env_file=env_path)
        # Non-integer BETTER_ME_EDGE_FALLBACK_MIN must be rejected with 400
        st_bad_int, _ = svc.setup.handle_save_config({"BETTER_ME_EDGE_FALLBACK_MIN": "5.5"})
        self.assertEqual(int(st_bad_int), 400)

        # Changing BETTER_ME_BASE_URL host without providing API key must be rejected with 400
        st_exfil, _ = svc.setup.handle_save_config({"BETTER_ME_BASE_URL": "https://evil.example/v1"})
        self.assertEqual(int(st_exfil), 400)

        # Switching provider to gemini in test-llm with blank base_url must use Gemini official base URL (not OpenAI!)
        captured: list[Config] = []

        class _FakeClient:
            def chat(self, _msgs, tools=None):
                return type("R", (), {"content": "OK"})()

        def _fake_create(test_cfg: Config):
            captured.append(test_cfg)
            return _FakeClient()

        with patch("better_me.setup_ui.create_llm_client", side_effect=_fake_create):
            st_ok, body_ok = svc.setup.handle_test_llm(
                {
                    "BETTER_ME_PROVIDER": "gemini",
                    "BETTER_ME_MODEL": "gemini-2.5-pro",
                    "BETTER_ME_BASE_URL": "",
                    "BETTER_ME_API_KEY": "AIzaFakeKeyForTest12345678901234",
                }
            )
        self.assertEqual(int(st_ok), 200, body_ok)
        self.assertEqual(captured[0].base_url, "https://generativelanguage.googleapis.com")

        # build_pairing_uri rejects scheme-less brain_url
        with self.assertRaises(ProtocolValidationError):
            build_pairing_uri("brain.example.com", "ABCD-EFGH")

    def test_pass3_sse_real_event_id_restart_replay_ntfy_normal_and_people_stats(self) -> None:
        b1 = EdgeStreamBroker()
        q1, _ = b1.subscribe("dev1")
        b1.publish("outbox_push", {"id": "o1"})
        real_eid = q1.get(timeout=1.0)[0]
        b1.unsubscribe("dev1", q1)
        self.assertFalse(real_eid.startswith("cursor_"))

        # Brain restarts -> new broker with different boot_id must still replay buffered events for real_eid!
        b2 = EdgeStreamBroker()
        b2.publish("outbox_push", {"id": "o2"})
        q2, replayed, _ = b2.subscribe_with_cursor("dev1", last_event_id=real_eid)
        try:
            self.assertEqual([ev[2]["id"] for ev in replayed], ["o2"])
        finally:
            b2.unsubscribe("dev1", q2)

        # ntfy normal urgency maps to priority "3" (not low "2")
        seen_headers: list[dict[str, str]] = []

        def fake_post(_url: str, _body: bytes, hdrs: dict[str, str], _timeout: float) -> tuple[int, str]:
            seen_headers.append(hdrs)
            return 200, "ok"

        item = OutboxItem(id="obx_ntfy_norm", kind="reminder", title="Hi", body="Body", urgency="normal")
        self.assertTrue(send_ntfy_notification("https://ntfy.sh/test", item, http_post=fake_post))
        self.assertEqual(seen_headers[0]["Priority"], "3")

        # PeopleGraph.stats(is_local_model=False) excludes relations involving local_only entities
        pg = PeopleGraph(self.ws)
        e_sec, _ = pg.upsert_person(canonical_name="隐秘", identities={"wechat_id": ["wx_h1"]}, sensitivity="local_only")
        e_pub, _ = pg.upsert_person(canonical_name="公开", identities={"wechat_id": ["wx_p1"]}, sensitivity="normal")
        pg.link_relation(from_person=e_pub.id, to_person=e_sec.id, relation_type="friend", is_local_model=True)
        self.assertEqual(pg.stats(is_local_model=True)["relations_count"], 1)
        self.assertEqual(pg.stats(is_local_model=False)["relations_count"], 0)

    def test_pass3_edge_collectors_collision_truncation_pem_and_mcp_batch(self) -> None:
        cfg = EdgeConfig.load(self.root / "edge_p3")
        store = EdgeStore(cfg.db_path)

        # Two Claude files with identical stem in different subdirs must NOT collide or wipe each other
        cl_root = self.root / "claude"
        (cl_root / "projA").mkdir(parents=True)
        (cl_root / "projB").mkdir(parents=True)
        pem_block = "-----BEGIN PRIVATE KEY-----\n" + ("A" * 2600) + "\n-----END PRIVATE KEY-----"
        (cl_root / "projA" / "agent-1.jsonl").write_text(
            json.dumps({"type": "user", "message": {"content": "Check key: " + pem_block}}) + "\n",
            encoding="utf-8",
        )
        (cl_root / "projB" / "agent-1.jsonl").write_text(
            json.dumps({"type": "user", "message": {"content": "Second project task"}}) + "\n",
            encoding="utf-8",
        )
        collector = AgentLogsCollector(cfg, store, codex_root=self.root / "cx", antigravity_root=self.root / "ag", claude_root=cl_root)
        res = collector.collect(now_ts=1000.0, flush_all=True)
        self.assertEqual(res["flushed_events"], 2)
        items = store.due_items(limit=10)
        self.assertEqual(len(items), 2)
        combined_payload = json.dumps([i.payload for i in items], ensure_ascii=False)
        self.assertNotIn("BEGIN PRIVATE KEY", combined_payload)
        self.assertNotIn("AAAAAAAAAA", combined_payload)

        # Truncate projB file to 0 bytes -> cursor must reset so subsequent in-place write is NOT skipped
        p_b = cl_root / "projB" / "agent-1.jsonl"
        p_b.write_text("", encoding="utf-8")
        collector.collect(now_ts=1100.0, flush_all=False)
        p_b.write_text(json.dumps({"type": "user", "message": {"content": "After zero truncate"}}) + "\n", encoding="utf-8")
        res2 = collector.collect(now_ts=1200.0, flush_all=True)
        self.assertEqual(res2["flushed_events"], 1)

        # WeChat same-second distinct messages & contact remark edit
        wx_cfg = EdgeConfig.load(self.root / "edge_wx_p3")
        wx_cfg.enable_wechat = True
        wx_store = EdgeStore(wx_cfg.db_path)
        fixed_ts = int(time.time()) - 5
        tick = [1]

        def fake_wx(cmd: list[str], _timeout: int = 30) -> tuple[int, str, str]:
            if "info" in cmd:
                return 0, "Active WXID: wxid_me\nKeys File: /tmp/k (exists: True)\n", ""
            if "sync" in cmd:
                return 0, "ok", ""
            if "timeline" in cmd:
                sid = "5001" if tick[0] == 1 else "5002"
                txt = "msg one" if tick[0] == 1 else "msg two same second"
                return 0, json.dumps(
                    {
                        "messages": [
                            {
                                "server_id": sid,
                                "session": "wxid_c1",
                                "session_display_name": "老王",
                                "is_group": False,
                                "sender_wxid": "wxid_c1",
                                "sender_name": "老王",
                                "create_time": fixed_ts,
                                "content": txt,
                            }
                        ],
                        "has_more": False,
                    }
                ), ""
            if "crm" in cmd:
                remark = "老王V1" if tick[0] == 1 else "老王V2"
                return 0, json.dumps([{"username": "wxid_c1", "remark": remark, "nick_name": "老王"}]), ""
            return 0, "[]", ""

        wx = WeChatMacOSEdgeCollector(wx_cfg, wx_store, cmd_runner=fake_wx)
        wx.collect(lookback_hours=24)
        tick[0] = 2
        wx.collect(lookback_hours=24)
        wx_items = wx_store.due_items(limit=20)
        chat_batches = [i for i in wx_items if i.endpoint == "/v1/ingest/chat_batch"]
        contact_batches = [i for i in wx_items if i.endpoint == "/v1/ingest/contacts"]
        self.assertEqual(len(chat_batches), 2, "Same-second second message must NOT collide on batch_id")
        self.assertEqual(len(contact_batches), 2, "Contact remark edit must trigger updated contact_sig")

        # MCP serve_stdio handles JSON-RPC batch and invalid non-object JSON
        mcp = ReadOnlyEdgeMCPServer(BrainClient(cfg))
        in_buf = io.StringIO(
            json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
            + "\n"
            + "123\n"
        )
        out_buf = io.StringIO()
        mcp.serve_stdio(stdin=in_buf, stdout=out_buf)
        lines = [json.loads(ln) for ln in out_buf.getvalue().splitlines() if ln.strip()]
        self.assertIsInstance(lines[0], list)
        self.assertEqual(len(lines[0]), 2)
        self.assertEqual(lines[1]["error"]["code"], -32600)


if __name__ == "__main__":
    unittest.main()
