"""Unit tests for FeishuConnector: OAuth, refresh rotation, IM/Calendar/Docs/Minutes sync, and Bot DM."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest

from better_me.config import Config
from better_me.connectors.feishu import FeishuConnector
from better_me.guard import PermissionDeniedError, safe_resolve
from better_me.workspace import Workspace


class TestFeishuConnector(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Workspace(Path(self._tmp.name) / "ws")
        self.ws.init()
        self.cfg = Config(
            provider="mock",
            model="mock",
            workspace_dir=self.ws.root,
            feishu_app_id="cli_test_app",
            feishu_app_secret="sec_test_secret",
            feishu_redirect_uri="http://127.0.0.1:8765/oauth/feishu/callback",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_state_dir_is_blocked_from_pa_tools_and_gitignored(self) -> None:
        self.assertIn(".state/", (self.ws.root / ".gitignore").read_text(encoding="utf-8"))
        with self.assertRaises(PermissionDeniedError):
            safe_resolve(self.ws.root, ".state/feishu_tokens.json")

    def test_oauth_exchange_and_single_use_refresh_rotation(self) -> None:
        calls: list[tuple[str, str, dict | None]] = []

        def fake_http(method: str, url: str, headers: dict[str, str], payload: dict | None) -> dict:
            calls.append((method, url, payload))
            if url.endswith("/authen/v2/oauth/token") and payload and payload["grant_type"] == "authorization_code":
                return {
                    "code": 0,
                    "data": {
                        "access_token": "u-initial-token",
                        "refresh_token": "ur-refresh-1",
                        "expires_in": 7200,
                        "refresh_expires_in": 2592000,
                        "open_id": "ou_me_123",
                    },
                }
            if url.endswith("/authen/v1/user_info"):
                return {"code": 0, "data": {"open_id": "ou_me_123", "name": "Alex"}}
            if url.endswith("/authen/v2/oauth/token") and payload and payload["grant_type"] == "refresh_token":
                self.assertEqual(payload["refresh_token"], "ur-refresh-1")
                return {
                    "code": 0,
                    "data": {
                        "access_token": "u-refreshed-token",
                        "refresh_token": "ur-refresh-2",
                        "expires_in": 7200,
                        "refresh_expires_in": 2592000,
                    },
                }
            raise AssertionError(f"Unexpected call: {method} {url}")

        conn = FeishuConnector(self.ws, self.cfg, http_fn=fake_http)
        auth_url = conn.build_authorize_url(state="s1")
        self.assertIn("offline_access", auth_url)
        self.assertIn("client_id=cli_test_app", auth_url)

        stored = conn.exchange_code("code_xyz")
        self.assertEqual(stored["user_name"], "Alex")
        self.assertEqual(stored["open_id"], "ou_me_123")
        self.assertEqual(conn.get_valid_user_token(), "u-initial-token")

        # Force expiration to test automatic refresh_token rotation
        stored["expires_at"] = time.time() - 10
        conn.save_tokens(stored)
        refreshed_tok = conn.get_valid_user_token()
        self.assertEqual(refreshed_tok, "u-refreshed-token")
        self.assertEqual(conn.load_tokens()["refresh_token"], "ur-refresh-2")

    def test_sync_all_chats_calendar_docs_and_bot_dm_roundtrip(self) -> None:
        now_sec = int(time.time())

        def fake_http(method: str, url: str, headers: dict[str, str], payload: dict | None) -> dict:
            if url.endswith("/auth/v3/tenant_access_token/internal"):
                return {"code": 0, "tenant_access_token": "t-tenant-tok", "expire": 7200}
            if "/im/v1/messages?receive_id_type=open_id" in url:
                return {"code": 0, "data": {"message_id": "om_sent_1", "chat_id": "oc_bot_dm"}}
            if "/im/v1/chats" in url:
                return {"code": 0, "data": {"items": [{"chat_id": "oc_group_1", "name": "研发讨论群"}]}}
            if "/im/v1/messages" in url and "container_id=oc_group_1" in url:
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "create_time": str((now_sec - 60) * 1000),
                                "msg_type": "text",
                                "sender": {"id": "ou_colleague", "sender_type": "user"},
                                "body": {"content": json.dumps({"text": "客户A导出接口已验证支持逐笔明细"})},
                            },
                            {
                                "create_time": str((now_sec - 30) * 1000),
                                "msg_type": "text",
                                "sender": {"id": "ou_me_123", "sender_type": "user"},
                                "body": {"content": json.dumps({"text": "太好了，明天我当面和王总确认采购签字权"})},
                            },
                        ]
                    },
                }
            if "/im/v1/messages" in url and "container_id=oc_bot_dm" in url:
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "create_time": str((now_sec - 40) * 1000),
                                "msg_type": "text",
                                "sender": {"id": "cli_test_app", "sender_type": "app"},
                                "body": {"content": json.dumps({"text": "【Better Me】自己发出的消息应被忽略"})},
                            },
                            {
                                "create_time": str((now_sec - 20) * 1000),
                                "msg_type": "text",
                                "sender": {"id": "ou_me_123", "sender_type": "user"},
                                "body": {"content": json.dumps({"text": "王总刚确认要走集团采购，下周二拉采购负责人进群"})},
                            },
                        ]
                    },
                }
            if url.endswith("/calendar/v4/calendars/primary"):
                return {"code": 0, "data": {"calendars": [{"calendar": {"calendar_id": "cal_primary"}}]}}
            if "/calendar/v4/calendars/cal_primary/events" in url:
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "summary": "与王总线下会面",
                                "status": "confirmed",
                                "start_time": {"timestamp": str(now_sec + 3600)},
                                "end_time": {"timestamp": str(now_sec + 7200)},
                                "location": {"name": "A座3楼会议室"},
                            }
                        ]
                    },
                }
            if "/contact/v3/users/ou_colleague" in url:
                return {"code": 0, "data": {"user": {"name": "老周"}}}
            if "/contact/v3/users/ou_wang" in url:
                return {"code": 0, "data": {"user": {"name": "王总"}}}
            if "/search/v2/message" in url:
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "id": "om_p2p_1",
                                "meta_data": {
                                    "chat_id": "oc_p2p_wang",
                                    "from_id": "ou_wang",
                                    "is_p2p_chat": True,
                                },
                            }
                        ]
                    },
                }
            if "/im/v1/messages" in url and "container_id=oc_p2p_wang" in url:
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "create_time": str((now_sec - 15) * 1000),
                                "msg_type": "text",
                                "sender": {"id": "ou_wang", "sender_type": "user"},
                                "body": {"content": json.dumps({"text": "明天上午10点会议室见，咱们定一下试点验收"})},
                            }
                        ]
                    },
                }
            if "/drive/v1/files" in url and "folder_token=fld_sub" in url:
                return {
                    "code": 0,
                    "data": {
                        "files": [
                            {"type": "docx", "token": "doxcn_sub", "name": "子目录复盘", "modified_time": str(now_sec - 100)}
                        ]
                    },
                }
            if "/drive/v1/files" in url:
                return {
                    "code": 0,
                    "data": {
                        "files": [
                            {"type": "docx", "token": "doxcn123", "name": "Q1产品规划", "modified_time": str(now_sec - 120)},
                            {"type": "folder", "token": "fld_sub", "name": "项目复盘"},
                        ]
                    },
                }
            if "/docx/v1/documents/doxcn123/raw_content" in url:
                return {"code": 0, "data": {"content": "核心原则：优先做可复用标准产品，不做一次性定制。"}}
            if "/docx/v1/documents/doxcn_sub/raw_content" in url:
                return {"code": 0, "data": {"content": "子文件夹里的复盘记录：导出功能需支持明细。"}}
            if "/wiki/v2/spaces/sp_1/nodes" in url:
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "node_token": "wik_n1",
                                "title": "战略白皮书",
                                "obj_type": "docx",
                                "obj_token": "doxcn_wiki1",
                                "obj_edit_time": str(now_sec - 90),
                                "has_child": False,
                            }
                        ]
                    },
                }
            if "/wiki/v2/spaces" in url:
                return {"code": 0, "data": {"items": [{"space_id": "sp_1", "name": "公司知识库"}]}}
            if "/docx/v1/documents/doxcn_wiki1/raw_content" in url:
                return {"code": 0, "data": {"content": "Wiki 文档正文：今年重点攻克 Better Me。"}}
            raise AssertionError(f"Unexpected call: {method} {url}")

        conn = FeishuConnector(self.ws, self.cfg, http_fn=fake_http)
        conn.save_tokens(
            {
                "access_token": "u-valid",
                "refresh_token": "ur-valid",
                "expires_at": time.time() + 3600,
                "open_id": "ou_me_123",
                "user_name": "Alex",
            }
        )

        # Send DM first so bot_dm_chat_id is discovered
        dm_res = conn.send_dm("测试通知")
        self.assertTrue(dm_res["ok"])
        self.assertEqual(dm_res["chat_id"], "oc_bot_dm")

        summary = conn.sync_all()
        self.assertTrue(summary["p2p_discovery"]["ok"])
        self.assertEqual(summary["p2p_discovery"]["newly_discovered"], 1)
        self.assertTrue(summary["chats"]["ok"])
        self.assertTrue(summary["calendar"]["ok"])
        self.assertTrue(summary["docs"]["ok"])
        self.assertTrue(summary["wiki"]["ok"])
        self.assertTrue(summary["bot_dm"]["ok"])

        self.assertEqual(summary["chats"]["messages_fetched"], 3)
        self.assertEqual(summary["calendar"]["events_fetched"], 1)
        self.assertEqual(summary["docs"]["docs_synced"], 2)
        self.assertEqual(summary["wiki"]["docs_synced"], 1)
        # Bot's own message was ignored; only user's direct reply was ingested!
        self.assertEqual(summary["bot_dm"]["messages_fetched"], 1)

        inbox_files = self.ws.list_inbox()
        self.assertEqual(len(inbox_files), 7)
        all_inbox_text = "\n".join(p.read_text(encoding="utf-8") for p in inbox_files)
        self.assertIn("研发讨论群", all_inbox_text)
        self.assertIn("**老周**", all_inbox_text)
        self.assertIn("私聊-王总", all_inbox_text)
        self.assertIn("**王总**", all_inbox_text)
        self.assertIn("子文件夹里的复盘记录", all_inbox_text)
        self.assertIn("Wiki 文档正文", all_inbox_text)
        self.assertIn("与王总线下会面", all_inbox_text)
        self.assertIn("Q1产品规划", all_inbox_text)
        self.assertIn("集团采购", all_inbox_text)
        self.assertNotIn("自己发出的消息应被忽略", all_inbox_text)

    def test_mentions_reply_quotes_image_ocr_and_pa_investigation_tools(self) -> None:
        now_sec = int(time.time())

        def fake_http(method: str, url: str, headers: dict[str, str], payload: dict | None) -> dict:
            if "/im/v1/chats" in url:
                return {"code": 0, "data": {"items": [{"chat_id": "oc_dev", "name": "技术研发群"}]}}
            if "/im/v1/messages" in url and "container_id=oc_dev" in url:
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "message_id": "om_1",
                                "create_time": str((now_sec - 120) * 1000),
                                "msg_type": "text",
                                "sender": {"id": "ou_dev1", "sender_type": "user"},
                                "body": {"content": json.dumps({"text": "小风车还调不通 @_user_1"})},
                                "mentions": [{"key": "@_user_1", "id": {"open_id": "ou_me_123"}, "name": "陆志伟"}],
                            },
                            {
                                "message_id": "om_2",
                                "parent_id": "om_1",
                                "create_time": str((now_sec - 90) * 1000),
                                "msg_type": "image",
                                "sender": {"id": "ou_dev2", "sender_type": "user"},
                                "body": {"content": json.dumps({"image_key": "img_err_001"})},
                            },
                        ]
                    },
                }
            if "/contact/v3/users/ou_dev1" in url:
                return {"code": 0, "data": {"user": {"name": "小李"}}}
            if "/contact/v3/users/ou_dev2" in url:
                return {"code": 0, "data": {"user": {"name": "老周"}}}
            if "/wiki/v2/spaces/get_node" in url:
                return {"code": 0, "data": {"node": {"obj_token": "doxcn_w99", "title": "望江城项目背景"}}}
            if "/docx/v1/documents/doxcn_w99/raw_content" in url:
                return {"code": 0, "data": {"content": "望江城是猫咪带货核心合作园区。"}}
            raise AssertionError(f"Unexpected call: {method} {url}")

        conn = FeishuConnector(
            self.ws,
            self.cfg,
            http_fn=fake_http,
            bytes_http_fn=lambda url, hdrs: b"fake-png-bytes",
            ocr_fn=lambda raw: "HTTP 200 小风车回调验签成功 入账 10000 元",
        )
        conn.save_tokens(
            {
                "access_token": "u-valid",
                "refresh_token": "ur-valid",
                "expires_at": time.time() + 3600,
                "open_id": "ou_me_123",
                "user_name": "陆志伟",
            }
        )

        res = conn.sync_chats()
        self.assertEqual(res["messages_fetched"], 2)
        ingested_text = (self.ws.root / res["files_ingested"][0]).read_text(encoding="utf-8")
        self.assertIn("客观参与事实：共 2 条消息，我发言 0 条，提及 @我 1 次", ingested_text)
        self.assertIn("**小李**: 小风车还调不通 @我", ingested_text)
        self.assertIn("（回复 小李「小风车还调不通 @我」）", ingested_text)
        self.assertIn("[图片截图OCR] HTTP 200 小风车回调验签成功 入账 10000 元", ingested_text)

        doc_res = conn.read_doc_for_pa("https://myorg.feishu.cn/wiki/WikNode123")
        self.assertTrue(doc_res["ok"])
        self.assertEqual(doc_res["title"], "望江城项目背景")
        self.assertIn("猫咪带货核心合作园区", doc_res["content"])

    def test_ws_message_event_parsing_and_dedup(self) -> None:
        conn = FeishuConnector(self.ws, self.cfg)
        event_p2p = {
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_me_ws"}},
                "message": {
                    "message_id": "om_ws_001",
                    "chat_id": "oc_dm_999",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "create_time": "1798170000000",
                    "content": json.dumps({"text": "帮我看看今天有什么重点"}, ensure_ascii=False),
                },
            }
        }
        # Fail-closed before OAuth authorization (no local open_id): must reject and NOT overwrite bot_dm_chat_id
        self.assertIsNone(conn.handle_ws_message_event(event_p2p))
        self.assertIsNone(conn.load_sync_state().get("bot_dm_chat_id"))

        # Authorize local owner
        conn.save_tokens({"access_token": "u-tok", "open_id": "ou_me_ws", "expires_at": time.time() + 3600})

        # Missing sender open_id or missing chat_type must fail-closed
        self.assertIsNone(
            conn.handle_ws_message_event(
                {
                    "event": {
                        "sender": {"sender_type": "user"},
                        "message": {
                            "message_id": "om_ws_no_sender",
                            "chat_id": "oc_dm_999",
                            "chat_type": "p2p",
                            "message_type": "text",
                            "content": json.dumps({"text": "缺sender"}),
                        },
                    }
                }
            )
        )
        self.assertIsNone(
            conn.handle_ws_message_event(
                {
                    "event": {
                        "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_me_ws"}},
                        "message": {
                            "message_id": "om_ws_no_type",
                            "chat_id": "oc_dm_999",
                            "message_type": "text",
                            "content": json.dumps({"text": "缺chat_type"}),
                        },
                    }
                }
            )
        )

        parsed = conn.handle_ws_message_event(event_p2p)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["text"], "帮我看看今天有什么重点")
        self.assertEqual(conn.load_sync_state().get("bot_dm_chat_id"), "oc_dm_999")

        # Duplicate event with same message_id is ignored
        self.assertIsNone(conn.handle_ws_message_event(event_p2p))

        # Group chat and bot-sent messages are ignored
        event_group = {
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_me_ws"}},
                "message": {
                    "message_id": "om_ws_002",
                    "chat_id": "oc_grp_1",
                    "chat_type": "group",
                    "message_type": "text",
                    "content": json.dumps({"text": "群里说话"}),
                },
            }
        }
        self.assertIsNone(conn.handle_ws_message_event(event_group))

        event_app = {
            "event": {
                "sender": {"sender_type": "app", "sender_id": {"open_id": "ou_me_ws"}},
                "message": {
                    "message_id": "om_ws_003",
                    "chat_id": "oc_dm_999",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": "PA自己的消息"}),
                },
            }
        }
        self.assertIsNone(conn.handle_ws_message_event(event_app))

    def test_concurrent_token_refresh_rotates_single_use_token_only_once(self) -> None:
        import threading

        refresh_calls = 0
        lock = threading.Lock()

        def fake_http(method: str, url: str, headers: dict[str, str], payload: dict | None) -> dict:
            nonlocal refresh_calls
            if url.endswith("/authen/v2/oauth/token") and payload and payload["grant_type"] == "refresh_token":
                time.sleep(0.05)
                with lock:
                    refresh_calls += 1
                self.assertEqual(payload["refresh_token"], "ur-single-use-1")
                return {
                    "code": 0,
                    "data": {
                        "access_token": "u-fresh-token",
                        "refresh_token": "ur-single-use-2",
                        "expires_in": 7200,
                        "refresh_expires_in": 2592000,
                    },
                }
            raise AssertionError(f"Unexpected call: {method} {url}")

        conn = FeishuConnector(self.ws, self.cfg, http_fn=fake_http)
        conn.save_tokens(
            {
                "access_token": "u-expired",
                "refresh_token": "ur-single-use-1",
                "expires_at": time.time() - 10,
                "open_id": "ou_me_123",
            }
        )

        results: list[str] = []
        errors: list[Exception] = []

        def worker() -> None:
            try:
                c = FeishuConnector(self.ws, self.cfg, http_fn=fake_http)
                results.append(c.get_valid_user_token())
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        self.assertEqual(errors, [])
        self.assertEqual(refresh_calls, 1)
        self.assertEqual(results, ["u-fresh-token"] * 5)

    def test_bootstrap_newest_first_same_second_cursor_and_actor_provenance(self) -> None:
        same_sec = int(time.time()) - 100
        seen_sort_types: list[str] = []

        def fake_http(method: str, url: str, headers: dict[str, str], payload: dict | None) -> dict:
            if "/im/v1/chats" in url:
                return {"code": 0, "data": {"items": [{"chat_id": "oc_busy", "name": "大群"}]}}
            if "/im/v1/messages" in url and "container_id=oc_busy" in url:
                if "ByCreateTimeDesc" in url:
                    seen_sort_types.append("desc")
                    return {
                        "code": 0,
                        "data": {
                            "items": [
                                {
                                    "message_id": "om_new_2",
                                    "create_time": str(same_sec * 1000 + 800),
                                    "msg_type": "text",
                                    "sender": {"id": "ou_other", "sender_type": "user"},
                                    "body": {"content": json.dumps({"text": "最新第二条"})},
                                },
                                {
                                    "message_id": "om_new_1",
                                    "create_time": str(same_sec * 1000 + 200),
                                    "msg_type": "text",
                                    "sender": {"id": "ou_me_123", "sender_type": "user"},
                                    "body": {"content": json.dumps({"text": "最新第一条"})},
                                },
                            ]
                        },
                    }
                seen_sort_types.append("asc")
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "message_id": "om_new_2",
                                "create_time": str(same_sec * 1000 + 800),
                                "msg_type": "text",
                                "sender": {"id": "ou_other", "sender_type": "user"},
                                "body": {"content": json.dumps({"text": "最新第二条"})},
                            },
                            {
                                "message_id": "om_new_3",
                                "create_time": str(same_sec * 1000 + 950),
                                "msg_type": "text",
                                "sender": {"id": "ou_other", "sender_type": "user"},
                                "body": {"content": json.dumps({"text": "同秒第三条绝不能丢"})},
                            },
                        ]
                    },
                }
            if "/contact/v3/users/ou_other" in url:
                return {"code": 0, "data": {"user": {"name": "老李"}}}
            if "/wiki/v2/spaces/sp_1/nodes" in url:
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "node_token": "n1",
                                "title": "公司制度",
                                "obj_type": "docx",
                                "obj_token": "d_wiki",
                                "obj_edit_time": str(same_sec),
                                "has_child": False,
                            }
                        ]
                    },
                }
            if "/wiki/v2/spaces" in url:
                return {"code": 0, "data": {"items": [{"space_id": "sp_1", "name": "全员库"}]}}
            if "/docx/v1/documents/d_wiki/raw_content" in url:
                return {"code": 0, "data": {"content": "全员共享制度正文"}}
            raise AssertionError(f"Unexpected call: {method} {url}")

        conn = FeishuConnector(self.ws, self.cfg, http_fn=fake_http)
        conn.save_tokens(
            {
                "access_token": "u-valid",
                "refresh_token": "ur-valid",
                "expires_at": time.time() + 3600,
                "open_id": "ou_me_123",
                "user_name": "Alex",
            }
        )

        # 1. Bootstrap fetches newest-first (desc), reverses to chronological, and tags mixed chat as actor='other'
        boot = conn.sync_chats(lookback_hours=720, ignore_cursors=True, newest_first=True)
        self.assertEqual(seen_sort_types, ["desc"])
        first_file = (self.ws.root / boot["files_ingested"][0]).read_text(encoding="utf-8")
        self.assertIn("actor: other", first_file)
        self.assertLess(first_file.index("最新第一条"), first_file.index("最新第二条"))

        # 2. Incremental sync in the EXACT same second still captures om_new_3 without duplicating om_new_2
        inc = conn.sync_chats(lookback_hours=24)
        self.assertEqual(inc["messages_fetched"], 1)
        second_file = (self.ws.root / inc["files_ingested"][0]).read_text(encoding="utf-8")
        self.assertIn("同秒第三条绝不能丢", second_file)
        self.assertNotIn("最新第二条", second_file)

        # 3. Shared org Wiki is tagged actor: other (not actor: user)
        wiki_res = conn.sync_wiki(lookback_hours=24)
        wiki_file = (self.ws.root / wiki_res["files_ingested"][0]).read_text(encoding="utf-8")
        self.assertIn("actor: other", wiki_file)

    def test_file_attachment_extraction_md_docx_zip_and_binary(self) -> None:
        import io
        import zipfile
        from better_me.connectors.feishu import extract_attachment_text

        # 1. Plain markdown text
        md_txt = extract_attachment_text("notes.md", "# Better Me 计划\n核心原则".encode("utf-8"))
        self.assertIn("Better Me 计划", md_txt)

        # 2. Synthetic .docx
        docx_buf = io.BytesIO()
        with zipfile.ZipFile(docx_buf, "w") as zf:
            zf.writestr(
                "word/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body><w:p><w:r><w:t>第一段核心结论</w:t></w:r></w:p></w:body></w:document>",
            )
        docx_txt = extract_attachment_text("spec.docx", docx_buf.getvalue())
        self.assertIn("第一段核心结论", docx_txt)

        # 3. Synthetic .zip with safe md, __MACOSX noise, and traversal entry
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as zf:
            zf.writestr("PA/design.md", "## 架构设计\n本地优先")
            zf.writestr("__MACOSX/PA/._design.md", "garbage")
            zf.writestr("../escape.txt", "should_be_ignored")
            zf.writestr("PA/video.mp4", b"\x00\x01\x02\x03")
        zip_txt = extract_attachment_text("PA Second Me.zip", zip_buf.getvalue())
        self.assertIn("PA/design.md", zip_txt)
        self.assertIn("本地优先", zip_txt)
        self.assertNotIn("should_be_ignored", zip_txt)
        self.assertNotIn("__MACOSX", zip_txt)

        # 4. End-to-end Feishu message sync downloads and embeds zip attachment text
        zip_bytes = zip_buf.getvalue()
        downloaded_urls: list[str] = []

        def fake_http(method: str, url: str, headers: dict, payload=None) -> dict:
            if "/im/v1/chats?" in url:
                return {"code": 0, "data": {"items": [{"chat_id": "oc_files", "name": "技术群", "chat_mode": "group"}]}}
            if "/im/v1/messages?" in url:
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "message_id": "om_zip_1",
                                "create_time": str(int(time.time() * 1000)),
                                "sender": {"id": "ou_bowen", "sender_type": "user"},
                                "msg_type": "file",
                                "body": {"content": json.dumps({"file_key": "file_v3_123", "file_name": "PA Second Me.zip"})},
                            }
                        ]
                    },
                }
            if "/contact/v3/users/" in url:
                return {"code": 0, "data": {"user": {"name": "Bowen"}}}
            return {"code": 0, "data": {}}

        def fake_bytes(url: str, headers: dict) -> bytes:
            downloaded_urls.append(url)
            if "type=file" in url and "file_v3_123" in url:
                return zip_bytes
            return b""

        conn = FeishuConnector(self.ws, self.cfg, http_fn=fake_http, bytes_http_fn=fake_bytes)
        conn.save_tokens(
            {
                "access_token": "u-valid",
                "refresh_token": "ur-valid",
                "expires_at": time.time() + 3600,
                "open_id": "ou_me_123",
                "user_name": "Alex",
            }
        )
        res = conn.sync_chats(lookback_hours=24)
        self.assertEqual(len(res["files_ingested"]), 1)
        ingested = (self.ws.root / res["files_ingested"][0]).read_text(encoding="utf-8")
        self.assertIn("[文件附件: PA Second Me.zip]", ingested)
        self.assertIn("本地优先", ingested)
        self.assertTrue(any("type=file" in u for u in downloaded_urls))

    def test_minutes_auto_discovery_binary_transcript_retry_and_ws_event(self) -> None:
        """Verify Drive + IM link discovery, plain-text byte stream transcript, 2091003 retry, and minute event."""
        transcript_calls = {"obcn_ready": 0, "obcn_pending": 0}
        now_sec = int(time.time())

        def fake_http(method: str, url: str, headers: dict, body: dict | None) -> dict:
            if "/drive/v1/files" in url:
                return {
                    "code": 0,
                    "data": {
                        "files": [
                            {
                                "type": "minutes",
                                "token": "obcn_pending",
                                "name": "线下客户沟通录音",
                                "modified_time": str(now_sec),
                            }
                        ],
                        "has_more": False,
                    },
                }
            if "/im/v1/chats" in url:
                return {"code": 0, "data": {"items": [{"chat_id": "oc_rec", "name": "飞书妙记通知"}], "has_more": False}}
            if "/search/v2/message" in url:
                return {"code": 0, "data": {"items": ["om_card_1"]}}
            if "/im/v1/messages/om_card_1" in url:
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "message_id": "om_card_1",
                                "msg_type": "interactive",
                                "body": {
                                    "content": json.dumps(
                                        {
                                            "header": {"title": {"content": "飞书妙记已生成"}},
                                            "elements": [
                                                {"tag": "a", "href": "https://abc.feishu.cn/minutes/obcn_ready"}
                                            ],
                                        }
                                    )
                                },
                            }
                        ]
                    },
                }
            if "/im/v1/messages" in url:
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "message_id": "om_min_1",
                                "create_time": str(now_sec * 1000),
                                "sender": {"id": "ou_me_123", "sender_type": "user"},
                                "msg_type": "text",
                                "body": {
                                    "content": json.dumps(
                                        {"text": "刚录完音：https://abc.feishu.cn/minutes/obcn_ready"}
                                    )
                                },
                            }
                        ]
                    },
                }
            if "/minutes/v1/minutes/subscription" in url:
                return {"code": 0, "data": {}}
            if "/minutes/v1/minutes/obcn_ready" in url:
                return {
                    "code": 0,
                    "data": {
                        "minute": {
                            "title": "产品战略讨论录音",
                            "owner_id": "ou_me_123",
                            "create_time": str(now_sec * 1000),
                            "duration": "754000",
                            "url": "https://abc.feishu.cn/minutes/obcn_ready",
                        }
                    },
                }
            if "/minutes/v1/minutes/obcn_pending" in url:
                return {
                    "code": 0,
                    "data": {
                        "minute": {
                            "title": "线下客户沟通录音",
                            "owner_id": "ou_me_123",
                            "create_time": str(now_sec * 1000),
                            "duration": "300000",
                            "url": "https://abc.feishu.cn/minutes/obcn_pending",
                        }
                    },
                }
            return {"code": 0, "data": {}}

        def fake_bytes(url: str, headers: dict) -> bytes:
            if "/minutes/v1/minutes/obcn_ready/transcript" in url:
                transcript_calls["obcn_ready"] += 1
                return "说话人1 00:00:05\n我们下周优先推进微信和妙记接入。\n".encode("utf-8")
            if "/minutes/v1/minutes/obcn_pending/transcript" in url:
                transcript_calls["obcn_pending"] += 1
                if transcript_calls["obcn_pending"] == 1:
                    return json.dumps({"code": 2091003, "msg": "minute not ready"}).encode("utf-8")
                return "说话人1 00:00:02\n客户确认周五前反馈预算。\n".encode("utf-8")
            return b""

        conn = FeishuConnector(self.ws, self.cfg, http_fn=fake_http, bytes_http_fn=fake_bytes)
        conn.save_tokens(
            {
                "access_token": "u-valid",
                "refresh_token": "ur-valid",
                "expires_at": time.time() + 3600,
                "open_id": "ou_me_123",
                "user_name": "Alex",
                "scope": "minutes:minutes:readonly minutes:minutes.transcript:export",
            }
        )

        # Round 1: sync_all discovers obcn_ready (from IM link) and obcn_pending (from Drive);
        # obcn_ready ingests immediately, obcn_pending returns 2091003 and stays queued for retry!
        summary = conn.sync_all(calendar=False, p2p_discovery=False, wiki=False, bot_dm=False, lookback_hours=24)
        self.assertTrue(summary["minutes"]["ok"])
        self.assertEqual(len(summary["minutes"]["files_ingested"]), 1)
        self.assertEqual(summary["minutes"]["deferred_not_ready"], 1)

        ready_doc = (self.ws.root / summary["minutes"]["files_ingested"][0]).read_text(encoding="utf-8")
        self.assertIn("source: feishu:minutes", ready_doc)
        self.assertIn("产品战略讨论录音", ready_doc)
        self.assertIn("12 分 34 秒", ready_doc)
        self.assertIn("我们下周优先推进微信和妙记接入", ready_doc)

        # Round 2: next sync_minutes retries obcn_pending and ingests its finished transcript!
        round2 = conn.sync_minutes()
        self.assertEqual(len(round2["files_ingested"]), 1)
        self.assertEqual(round2["deferred_not_ready"], 0)
        pending_doc = (self.ws.root / round2["files_ingested"][0]).read_text(encoding="utf-8")
        self.assertIn("客户确认周五前反馈预算", pending_doc)

        # On-demand PA read_minute_for_pa accepts full URL
        pa_read = conn.read_minute_for_pa("https://abc.feishu.cn/minutes/obcn_ready")
        self.assertTrue(pa_read["ok"])
        self.assertIn("微信和妙记接入", pa_read["transcript"])

        # WebSocket minute event for another user is rejected; for self is accepted
        self.assertIsNone(
            conn.handle_ws_minute_event(
                {
                    "header": {"event_type": "minutes.minute.generated_v1"},
                    "event": {"minute_token": "obcn_ready", "user_id": {"open_id": "ou_someone_else"}},
                }
            )
        )

    def test_authorize_via_local_callback_one_shot_and_shutdown(self) -> None:
        import io

        cfg = Config(
            provider="mock",
            model="mock",
            workspace_dir=self.ws.root,
            feishu_app_id="cli_test_app",
            feishu_app_secret="sec_test_secret",
            feishu_redirect_uri="http://127.0.0.1:8765/oauth/feishu/callback",
        )

        def fake_http(method: str, url: str, headers: dict[str, str], payload: dict | None) -> dict:
            if url.endswith("/authen/v2/oauth/token"):
                return {
                    "code": 0,
                    "data": {
                        "access_token": "u-callback-tok",
                        "refresh_token": "ur-callback-refresh",
                        "expires_in": 7200,
                        "refresh_expires_in": 2592000,
                        "open_id": "ou_cb_user",
                    },
                }
            if url.endswith("/authen/v1/user_info"):
                return {"code": 0, "data": {"open_id": "ou_cb_user", "name": "小林"}}
            raise AssertionError(f"Unexpected call: {method} {url}")

        conn = FeishuConnector(self.ws, cfg, http_fn=fake_http)
        captured_state: list[str] = []
        closed_flag: list[bool] = []
        responses: list[tuple[int, str]] = []

        def make_fake_server(req_path_fn):
            class _FakeServer:
                def __init__(self, addr, handler_cls):
                    self.server_address = addr
                    self.handler_cls = handler_cls
                    self.timeout = 1.0

                def handle_request(self):
                    handler = object.__new__(self.handler_cls)
                    handler.path = req_path_fn()
                    buf = io.BytesIO()
                    handler.wfile = buf
                    status_box: list[int] = []
                    handler.send_response = lambda code: status_box.append(code)
                    handler.send_header = lambda k, v: None
                    handler.end_headers = lambda: None
                    handler.do_GET()
                    responses.append((status_box[0], buf.getvalue().decode("utf-8")))

                def server_close(self):
                    closed_flag.append(True)

            return _FakeServer

        # 1. Valid callback exchanges code, renders HTML, and closes server
        result = conn.authorize_via_local_callback(
            timeout_sec=5,
            open_browser=False,
            on_ready=lambda port, st: captured_state.append(st),
            server_factory=make_fake_server(
                lambda: f"/oauth/feishu/callback?code=code_ok_123&state={captured_state[-1]}"
            ),
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["user_name"], "小林")
        self.assertEqual(result["open_id"], "ou_cb_user")
        self.assertEqual(conn.load_tokens().get("access_token"), "u-callback-tok")
        self.assertEqual(responses[-1][0], 200)
        self.assertIn("小林", responses[-1][1])
        self.assertEqual(closed_flag, [True])

        # 2. Invalid state is rejected with 400 and still closes server
        with self.assertRaises(RuntimeError):
            conn.authorize_via_local_callback(
                timeout_sec=5,
                open_browser=False,
                server_factory=make_fake_server(
                    lambda: "/oauth/feishu/callback?code=code_bad&state=wrong_state"
                ),
            )
        self.assertEqual(responses[-1][0], 400)
        self.assertEqual(closed_flag, [True, True])

    def test_outbox_card_2_0_chat_markdown_retry_and_clean_fallback(self) -> None:
        from better_me.connectors.feishu import markdown_to_plain_text
        from better_me.workspace import OutboxItem

        sent_payloads: list[dict] = []
        fail_plan: list[str] = ["network", "ok", "ok", "ok", "card_400", "ok"]

        def fake_http(method: str, url: str, headers: dict[str, str], payload: dict | None) -> dict:
            if url.endswith("/auth/v3/tenant_access_token/internal"):
                return {"code": 0, "tenant_access_token": "t-tok", "expire": 7200}
            if "/im/v1/messages?receive_id_type=open_id" in url:
                assert payload is not None
                sent_payloads.append(payload)
                action = fail_plan.pop(0) if fail_plan else "ok"
                if action == "network":
                    raise RuntimeError("Feishu network error: temporary glitch")
                if action == "card_400":
                    raise RuntimeError("Feishu API error (HTTP 400, code=230099): invalid card")
                return {"code": 0, "data": {"message_id": f"om_{len(sent_payloads)}", "chat_id": "oc_dm"}}
            raise AssertionError(f"Unexpected call: {method} {url}")

        conn = FeishuConnector(self.ws, self.cfg, http_fn=fake_http)
        conn.save_tokens(
            {
                "access_token": "u-valid",
                "refresh_token": "ur-valid",
                "expires_at": time.time() + 3600,
                "open_id": "ou_me_123",
                "user_name": "Alex",
            }
        )

        # 1. Proactive outbox push sends Card JSON 2.0 with Chinese tags, zero English kind / PA ID, and retries transient network error
        item = OutboxItem(
            id="20261228-111903-716942",
            kind="decision",
            title="A 客户 Demo 交付与定价冲突",
            body="<think>内部思考不应出现</think>1. **交付阻塞**：权限卡在运维老张。\n2. **成本冲突**：底线 32 万 vs 免费一年。",
            urgency="high",
        )
        orig_sleep = time.sleep
        time.sleep = lambda _s: None  # type: ignore[assignment]
        try:
            self.assertTrue(conn.deliver_outbox_item(item))
        finally:
            time.sleep = orig_sleep

        self.assertEqual(len(sent_payloads), 2)
        delivered = sent_payloads[-1]
        self.assertEqual(delivered["msg_type"], "interactive")
        card = json.loads(delivered["content"])
        self.assertEqual(card["schema"], "2.0")
        self.assertEqual(card["header"]["template"], "red")
        self.assertEqual(card["header"]["title"]["content"], "A 客户 Demo 交付与定价冲突")
        tag_texts = [t["text"]["content"] for t in card["header"]["text_tag_list"]]
        self.assertEqual(tag_texts, ["需拍板", "高优"])
        body_md = card["body"]["elements"][0]["content"]
        self.assertIn("**交付阻塞**", body_md)
        self.assertNotIn("内部思考", body_md)
        self.assertNotIn("20261228-111903-716942", delivered["content"])
        self.assertNotIn("Better Me · decision", delivered["content"])

        # 2. Short plain-text chat reply stays lightweight msg_type="text"
        conn.send_realtime_reply("好的，已取消明早提醒。")
        self.assertEqual(sent_payloads[-1]["msg_type"], "text")
        self.assertEqual(json.loads(sent_payloads[-1]["content"])["text"], "好的，已取消明早提醒。")

        # 3. Formatted Markdown chat reply sends headerless Card JSON 2.0
        conn.send_realtime_reply("### 明早重点\n1. **小王**：确认老张权限审批进度\n2. **小李**：锁死 32 万底线")
        self.assertEqual(sent_payloads[-1]["msg_type"], "interactive")
        chat_card = json.loads(sent_payloads[-1]["content"])
        self.assertEqual(chat_card["schema"], "2.0")
        self.assertNotIn("header", chat_card)
        self.assertIn("**小王**", chat_card["body"]["elements"][0]["content"])

        # 4. If Feishu rejects interactive card with 400, gracefully falls back to clean plain text (no raw ** or ###)
        conn.send_realtime_reply("### 标题\n- **加粗项**：查看 `code`")
        self.assertEqual(sent_payloads[-2]["msg_type"], "interactive")
        self.assertEqual(sent_payloads[-1]["msg_type"], "text")
        fallback_txt = json.loads(sent_payloads[-1]["content"])["text"]
        self.assertIn("标题", fallback_txt)
        self.assertIn("加粗项", fallback_txt)
        self.assertNotIn("**", fallback_txt)
        self.assertNotIn("###", fallback_txt)
        self.assertNotIn("`", fallback_txt)
        self.assertEqual(markdown_to_plain_text("**加粗** 和 [链接](https://a.com)"), "加粗 和 链接 (https://a.com)")

    def test_docs_and_wiki_index_baseline_diff_and_catalog_search(self) -> None:
        from better_me.tools import ToolExecutor

        now_sec = int(time.time())
        long_filler = "背景说明段。" * 250  # ~1500 chars > 800-char preview cap
        state_holder = {
            "modified": now_sec - 120,
            "content": f"第一行：项目目标\n第二行：预算 10 万元\n{long_filler}\n末尾段落：初版结论",
        }

        def fake_http(method: str, url: str, headers: dict[str, str], payload: dict | None) -> dict:
            if "/drive/v1/files" in url:
                return {
                    "code": 0,
                    "data": {
                        "files": [
                            {
                                "type": "docx",
                                "token": "doxcn_prd",
                                "name": "核心产品PRD",
                                "url": "https://myorg.feishu.cn/docx/doxcn_prd",
                                "owner_id": "ou_me_123",
                                "modified_time": str(state_holder["modified"]),
                            },
                            {
                                "type": "docx",
                                "token": "doxcn_old",
                                "name": "历史归档规范",
                                "url": "https://myorg.feishu.cn/docx/doxcn_old",
                                "owner_id": "ou_other",
                                "modified_time": str(now_sec - 86400 * 10),
                            },
                        ]
                    },
                }
            if "/docx/v1/documents/doxcn_prd/raw_content" in url:
                return {"code": 0, "data": {"content": state_holder["content"]}}
            raise AssertionError(f"Unexpected call: {method} {url}")

        conn = FeishuConnector(self.ws, self.cfg, http_fn=fake_http)
        conn.save_tokens(
            {
                "access_token": "u-valid",
                "refresh_token": "ur-valid",
                "expires_at": time.time() + 3600,
                "open_id": "ou_me_123",
                "user_name": "Alex",
            }
        )

        # Round 1: first sight indexes BOTH docs (even old ones!) and emits a compact preview (<1400 chars) with link
        r1 = conn.sync_docs(lookback_hours=24)
        self.assertEqual(r1["indexed_docs"], 2)
        self.assertEqual(len(r1["files_ingested"]), 1)
        first_md = (self.ws.root / r1["files_ingested"][0]).read_text(encoding="utf-8")
        self.assertIn("https://myorg.feishu.cn/docx/doxcn_prd", first_md)
        self.assertIn("read_feishu_doc", first_md)
        self.assertNotIn("末尾段落：初版结论", first_md)
        self.assertLess(len(first_md), 1400)

        # Round 2: doc edited -> emits ONLY compact +/- diff (not the whole 1500+ char filler!)
        state_holder["modified"] = now_sec - 30
        state_holder["content"] = f"第一行：项目目标\n第二行：预算调整为 8 万元\n{long_filler}\n末尾段落：初版结论\n新增风险：周五前确认法务"
        r2 = conn.sync_docs(lookback_hours=24)
        self.assertEqual(len(r2["files_ingested"]), 1)
        diff_md = (self.ws.root / r2["files_ingested"][0]).read_text(encoding="utf-8")
        self.assertIn("本次变更内容（Diff）", diff_md)
        self.assertIn("-第二行：预算 10 万元", diff_md)
        self.assertIn("+第二行：预算调整为 8 万元", diff_md)
        self.assertIn("+新增风险：周五前确认法务", diff_md)
        self.assertLess(len(diff_md), 1200)

        # Round 3: modified_time bumps with zero text change -> skipped cleanly without polluting inbox
        state_holder["modified"] = now_sec - 5
        r3 = conn.sync_docs(lookback_hours=24)
        self.assertEqual(len(r3["files_ingested"]), 0)
        self.assertEqual(r3["unchanged_skipped"], 1)

        # PA tool `search_feishu_docs` finds BOTH recent and old indexed docs by title/path with links
        ex = ToolExecutor(self.ws, self.cfg)
        search_res = ex.execute("search_feishu_docs", {"query": "归档规范"})
        self.assertTrue(search_res["ok"])
        self.assertEqual(search_res["total_indexed"], 2)
        self.assertEqual(search_res["count"], 1)
        self.assertEqual(search_res["docs"][0]["url"], "https://myorg.feishu.cn/docx/doxcn_old")

    def test_sync_chats_paginates_all_pages_and_never_jumps_past_cursor(self) -> None:
        from urllib.parse import parse_qs, urlparse

        chat_list_pages = 7  # Exceeds the old 5-page cap
        msg_pages_for_last_chat = 6  # 6 * 50 = 300 messages, exceeds old 200-msg cap
        five_days_ago = int(time.time()) - 5 * 86400
        observed_start_times: dict[str, list[int]] = {}

        def fake_http(method: str, url: str, headers: dict[str, str], payload: dict | None) -> dict:
            parsed = urlparse(url)
            qs = parse_qs(parsed.query)
            if parsed.path.endswith("/im/v1/chats"):
                tok = (qs.get("page_token") or ["c0"])[0]
                idx = int(tok[1:])
                has_more = idx + 1 < chat_list_pages
                return {
                    "code": 0,
                    "data": {
                        "items": [{"chat_id": f"oc_chat_{idx}", "name": f"群{idx}"}],
                        "has_more": has_more,
                        "page_token": f"c{idx + 1}" if has_more else "",
                    },
                }
            if parsed.path.endswith("/im/v1/messages"):
                cid = (qs.get("container_id") or [""])[0]
                st_val = int((qs.get("start_time") or ["0"])[0])
                observed_start_times.setdefault(cid, []).append(st_val)
                if cid != f"oc_chat_{chat_list_pages - 1}":
                    return {"code": 0, "data": {"items": [], "has_more": False}}
                mtok = (qs.get("page_token") or ["m0"])[0]
                midx = int(mtok[1:])
                has_more = midx + 1 < msg_pages_for_last_chat
                items = [
                    {
                        "message_id": f"om_{midx}_{j}",
                        "msg_type": "text",
                        "create_time": str((five_days_ago + midx * 100 + j + 1) * 1000),
                        "sender": {"id": "ou_me_123", "sender_type": "user"},
                        "body": {"content": json.dumps({"text": f"msg-{midx}-{j}"})},
                    }
                    for j in range(50)
                ]
                return {
                    "code": 0,
                    "data": {
                        "items": items,
                        "has_more": has_more,
                        "page_token": f"m{midx + 1}" if has_more else "",
                    },
                }
            return {"code": 0, "data": {}}

        conn = FeishuConnector(self.ws, self.cfg, http_fn=fake_http)
        conn.save_tokens(
            {
                "access_token": "u-tok",
                "refresh_token": "ur-tok",
                "expires_at": time.time() + 3600,
                "open_id": "ou_me_123",
            }
        )
        # Seed a 5-day-old cursor (> 24h default lookback) on the last chat to verify no cursor jump
        last_cid = f"oc_chat_{chat_list_pages - 1}"
        conn.update_sync_state(lambda st: st.update({"chat_cursors": {last_cid: five_days_ago}}))

        res = conn.sync_chats()
        self.assertEqual(res["chats_scanned"], chat_list_pages)
        self.assertEqual(res["messages_fetched"], msg_pages_for_last_chat * 50)
        self.assertEqual(observed_start_times[last_cid][0], five_days_ago)

        # Verify sync_docs does not re-fetch modified_time=0 docs once watermarked
        doc_fetches = {"n": 0}

        def fake_doc_http(method: str, url: str, headers: dict[str, str], payload: dict | None) -> dict:
            parsed = urlparse(url)
            if parsed.path.endswith("/drive/v1/files"):
                return {
                    "code": 0,
                    "data": {
                        "files": [{"type": "docx", "token": "dox_zero_ts", "name": "无时间戳文档", "modified_time": "0"}],
                        "has_more": False,
                    },
                }
            if "/docx/v1/documents/dox_zero_ts/raw_content" in parsed.path:
                doc_fetches["n"] += 1
                return {"code": 0, "data": {"content": "文档内容"}}
            return {"code": 0, "data": {}}

        conn_doc = FeishuConnector(self.ws, self.cfg, http_fn=fake_doc_http)
        conn_doc.save_tokens(
            {
                "access_token": "u-tok",
                "refresh_token": "ur-tok",
                "expires_at": time.time() + 3600,
                "open_id": "ou_me_123",
            }
        )
        first_doc_sync = conn_doc.sync_docs()
        second_doc_sync = conn_doc.sync_docs()
        self.assertEqual(first_doc_sync["docs_synced"], 1)
        self.assertEqual(second_doc_sync["docs_synced"], 0)
        self.assertEqual(doc_fetches["n"], 1)

    def test_p0_p2p_discovery_calendar_pagination_doc_cursor_and_lookback_floor(self) -> None:
        from urllib.parse import parse_qs, urlparse

        now_ts = int(time.time())
        fri_ts = now_ts - 72 * 3600
        sat_ts = now_ts - 48 * 3600

        def fake_http(method: str, url: str, headers: dict[str, str], payload: dict | None) -> dict:
            parsed = urlparse(url)
            qs = parse_qs(parsed.query)
            if parsed.path.endswith("/search/v2/message"):
                q = (payload or {}).get("query", "")
                if q == "":
                    # Self-sent query only finds an already-known chat, must NOT stop discovery of incoming P2P
                    return {
                        "code": 0,
                        "data": {
                            "items": [
                                {"meta_data": {"chat_id": "oc_sent_only", "is_p2p_chat": True, "from_id": "ou_me_123"}}
                            ]
                        },
                    }
                if q == "在":
                    return {
                        "code": 0,
                        "data": {
                            "items": [
                                {"meta_data": {"chat_id": "oc_incoming_new", "is_p2p_chat": True, "from_id": "ou_colleague_9"}}
                            ]
                        },
                    }
                return {"code": 0, "data": {"items": []}}
            if "/contact/v3/users/ou_colleague_9" in parsed.path:
                return {"code": 0, "data": {"user": {"name": "陈同学"}}}
            if parsed.path.endswith("/calendar/v4/calendars/primary"):
                return {"code": 0, "data": {"calendars": [{"calendar": {"calendar_id": "cal_1"}}]}}
            if "/calendar/v4/calendars/cal_1/events" in parsed.path:
                tok = (qs.get("page_token") or [""])[0]
                if tok == "":
                    return {
                        "code": 0,
                        "data": {
                            "items": [{"summary": f"会议-{i}", "start_time": {"timestamp": str(now_ts + i * 60)}, "end_time": {"timestamp": str(now_ts + i * 60 + 30)}} for i in range(50)],
                            "has_more": True,
                            "page_token": "cal_p2",
                        },
                    }
                return {
                    "code": 0,
                    "data": {
                        "items": [{"summary": "会议-50", "start_time": {"timestamp": str(now_ts + 3600)}, "end_time": {"timestamp": str(now_ts + 5400)}}],
                        "has_more": False,
                    },
                }
            if parsed.path.endswith("/drive/v1/files"):
                return {
                    "code": 0,
                    "data": {
                        "files": [{"type": "docx", "token": "dox_weekend", "name": "周末方案", "modified_time": str(sat_ts)}],
                        "has_more": False,
                    },
                }
            if "/docx/v1/documents/dox_weekend/raw_content" in parsed.path:
                return {"code": 0, "data": {"content": "周六更新的新版本内容"}}
            if parsed.path.endswith("/im/v1/chats"):
                return {"code": 0, "data": {"items": [{"chat_id": "oc_lb", "name": "回溯群"}], "has_more": False}}
            if parsed.path.endswith("/im/v1/messages"):
                cid = (qs.get("container_id") or [""])[0]
                if cid != "oc_lb":
                    return {"code": 0, "data": {"items": [], "has_more": False}}
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "message_id": "om_backfill_1",
                                "msg_type": "text",
                                "create_time": str(sat_ts * 1000),
                                "sender": {"id": "ou_colleague_9", "sender_type": "user"},
                                "body": {"content": json.dumps({"text": "周六发的历史消息"}, ensure_ascii=False)},
                            }
                        ],
                        "has_more": False,
                    },
                }
            return {"code": 0, "data": {}}

        conn = FeishuConnector(self.ws, self.cfg, http_fn=fake_http)
        conn.save_tokens({"access_token": "u-tok", "open_id": "ou_me_123", "expires_at": now_ts + 3600})

        # 1. discover_p2p_chats finds incoming unanswered P2P chat with peer name
        p2p_res = conn.discover_p2p_chats()
        discovered = conn.load_sync_state().get("discovered_p2p_chats") or {}
        self.assertIn("oc_incoming_new", discovered)
        self.assertEqual(discovered["oc_incoming_new"], "私聊-陈同学")
        self.assertGreaterEqual(p2p_res["newly_discovered"], 2)

        # 2. sync_calendar paginates past 50 events
        cal_res = conn.sync_calendar()
        self.assertEqual(cal_res["events_fetched"], 51)

        # 3. sync_docs does NOT skip Saturday edit when doc_watermark was Friday (>24h ago)
        conn.update_sync_state(lambda st: st.update({"doc_watermarks": {"dox_weekend": fri_ts}}))
        doc_res = conn.sync_docs()
        self.assertEqual(doc_res["docs_synced"], 1)

        # 4. sync_chats(lookback_hours=72) does NOT filter out Saturday messages behind a newer cursor
        conn.update_sync_state(lambda st: st.update({"chat_cursors": {"oc_lb": now_ts - 60}, "chat_cursors_ms": {"oc_lb": (now_ts - 60) * 1000}}))
        lb_res = conn.sync_chats(lookback_hours=72)
        self.assertEqual(lb_res["messages_fetched"], 1)

    def test_p1_feishu_reply_mention_recent_history_p2p_graph_and_minute_wake(self) -> None:
        from urllib.parse import parse_qs, urlparse

        now_ts = int(time.time())
        seen_sort_types: list[str] = []

        def fake_http(method: str, url: str, headers: dict[str, str], payload: dict | None) -> dict:
            parsed = urlparse(url)
            qs = parse_qs(parsed.query)
            if parsed.path.endswith("/im/v1/messages"):
                seen_sort_types.append((qs.get("sort_type") or [""])[0])
                return {
                    "code": 0,
                    "data": {
                        "items": [
                            {
                                "message_id": "om_reply_to_me",
                                "parent_id": "om_my_orig",
                                "msg_type": "text",
                                "create_time": str(now_ts * 1000),
                                "sender": {"id": "ou_peer_1", "sender_type": "user"},
                                "body": {"content": json.dumps({"text": "收到，我来跟进"}, ensure_ascii=False)},
                            },
                            {
                                "message_id": "om_my_orig",
                                "msg_type": "text",
                                "create_time": str((now_ts - 10) * 1000),
                                "sender": {"id": "ou_me_123", "sender_type": "user"},
                                "body": {"content": json.dumps({"text": "帮我看下接口"}, ensure_ascii=False)},
                            },
                        ],
                        "has_more": False,
                    },
                }
            if "/minutes/v1/minutes/obcn_wake_1/transcript" in parsed.path:
                return {"code": 0, "data": {"paragraphs": [{"speaker_name": "我", "text": "会议纪要正文"}]}}
            if "/minutes/v1/minutes/obcn_wake_1" in parsed.path:
                return {"code": 0, "data": {"minute": {"title": "即时会议", "create_time": str(now_ts * 1000)}}}
            return {"code": 0, "data": {}}

        conn = FeishuConnector(self.ws, self.cfg, http_fn=fake_http)
        conn.save_tokens({"access_token": "u-tok", "open_id": "ou_me_123", "expires_at": now_ts + 3600})
        conn.update_sync_state(
            lambda st: st.update(
                {
                    "user_names": {"ou_peer_1": "李四"},
                    "discovered_p2p_chats": {"oc_p2p_lisi": "私聊-李四"},
                }
            )
        )

        # 1. read_chat_history_for_pa fetches newest-first (ByCreateTimeDesc)
        hist = conn.read_chat_history_for_pa("oc_grp_1", limit=10)
        self.assertTrue(hist["ok"])
        self.assertEqual(seen_sort_types[-1], "ByCreateTimeDesc")

        # 2. Replies to self count toward mentioned_me_count
        items = [
            {
                "message_id": "om_my_orig",
                "msg_type": "text",
                "create_time": str((now_ts - 10) * 1000),
                "sender": {"id": "ou_me_123", "sender_type": "user"},
                "body": {"content": json.dumps({"text": "帮我看下接口"}, ensure_ascii=False)},
            },
            {
                "message_id": "om_reply_to_me",
                "parent_id": "om_my_orig",
                "msg_type": "text",
                "create_time": str(now_ts * 1000),
                "sender": {"id": "ou_peer_1", "sender_type": "user"},
                "body": {"content": json.dumps({"text": "好的马上看"}, ensure_ascii=False)},
            },
        ]
        _, _, _, my_cnt, men_cnt, _ = conn._format_messages_list(
            items, token="u-tok", my_open_id="ou_me_123", user_names={"ou_peer_1": "李四"}
        )
        self.assertEqual(my_cnt, 1)
        self.assertEqual(men_cnt, 1)

        # 3. export_contacts_for_graph strips "私聊-" prefix and attaches P2P chat_id
        exported = conn.export_contacts_for_graph(fetch_group_members=False)
        lisi = [c for c in exported["contacts"] if c["external_id"] == "ou_peer_1"][0]
        self.assertIn("oc_p2p_lisi", lisi["chats"])

        # 4. handle_ws_minute_event invokes on_inbox_event callback on newly created transcript
        woken = {"n": 0}
        conn.on_inbox_event = lambda: woken.__setitem__("n", woken["n"] + 1)
        mres = conn.handle_ws_minute_event(
            {
                "header": {"event_type": "minutes.minute.generated_v1"},
                "event": {"object": {"minute_token": "obcn_wake_1"}, "user_id": {"open_id": "ou_me_123"}},
            }
        )
        self.assertTrue(mres and mres.get("ok") and mres.get("created"))
        self.assertEqual(woken["n"], 1)

        # 5. Relay-only client without app_id/app_secret fails fast in get_tenant_token without HTTP call
        relay_cfg = Config(provider="mock", workspace_dir=self.ws.root, feishu_relay_url="http://127.0.0.1:8780")
        relay_conn = FeishuConnector(self.ws, relay_cfg, http_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call HTTP")))
        with self.assertRaises(ValueError):
            relay_conn.get_tenant_token()


if __name__ == "__main__":
    unittest.main()
