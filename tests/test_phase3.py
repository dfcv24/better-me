"""Tests for Phase 3: Telegram/Bark/ntfy channels, Setup Web UI security & APIs, and safe bundle migration."""

from __future__ import annotations

import io
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import zipfile

from better_me.brain_api import BrainAPIServer, BrainAPIService
from better_me.bundle import BundleSecurityError, export_workspace_bundle, import_workspace_bundle
from better_me.channels import TelegramChannel, send_bark_notification, send_ntfy_notification
from better_me.config import Config
from better_me.ingest import ingest_text
from better_me.workspace import Workspace


def _req(
    url: str,
    *,
    method: str = "GET",
    payload: dict | bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict, dict[str, str]]:
    hdrs = dict(headers or {})
    data: bytes | None = None
    if isinstance(payload, dict):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    elif isinstance(payload, (bytes, bytearray)):
        data = bytes(payload)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            resp_hdrs = {k.lower(): v for k, v in resp.headers.items()}
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = {"html": raw}
            return resp.status, body, resp_hdrs
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        resp_hdrs = {k.lower(): v for k, v in exc.headers.items()}
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"raw": raw}
        return exc.code, body, resp_hdrs


class TestExternalAppChannels(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Workspace(Path(self._tmp.name) / "ws")
        self.ws.init()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_telegram_single_tenant_filter_push_and_inline_feedback(self) -> None:
        cfg = Config(
            provider="mock",
            model="mock-v1",
            workspace_dir=self.ws.root,
            telegram_bot_token="123456:TESTTOKEN",
            telegram_chat_id="999001",
        )
        item = self.ws.create_outbox_item(
            kind="decision",
            title="确认开源发布",
            body="是否按计划发布 v0.4？",
            urgency="high",
            delivery_mode="push",
        )

        posted: list[tuple[str, dict]] = []

        def fake_post(url: str, body, _headers, _timeout):
            posted.append((url, body))
            if url.endswith("/getUpdates"):
                return (
                    200,
                    json.dumps(
                        {
                            "ok": True,
                            "result": [
                                # Stranger message MUST be ignored
                                {"update_id": 10, "message": {"chat": {"id": 888888}, "text": "hack"}},
                                # Owner text message accepted
                                {"update_id": 11, "message": {"chat": {"id": 999001}, "text": "帮我看下日程"}},
                                # Owner inline button callback records feedback
                                {
                                    "update_id": 12,
                                    "callback_query": {
                                        "id": "cb_1",
                                        "message": {"chat": {"id": 999001}},
                                        "data": f"bmfb:accept:{item.id}",
                                    },
                                },
                            ],
                        }
                    ),
                )
            return 200, json.dumps({"ok": True, "result": {}})

        tg = TelegramChannel(self.ws, cfg, http_post=fake_post)
        self.assertTrue(tg.deliver_outbox_item(item))
        self.assertTrue(any(u.endswith("/sendMessage") for u, _ in posted))

        msgs = tg.poll_realtime_messages()
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["text"], "帮我看下日程")

        # Outbox item should now be resolved from inline button click
        updated = self.ws.get_outbox_item(item.id)
        self.assertEqual(updated.status, "resolved")
        self.assertTrue(any(u.endswith("/answerCallbackQuery") for u, _ in posted))

    def test_bark_and_ntfy_delivery(self) -> None:
        item = self.ws.create_outbox_item(
            kind="reminder",
            title="会前 10 分钟提醒",
            body="准备好报价单。",
            urgency="high",
            delivery_mode="push",
        )
        calls: list[tuple[str, object, dict]] = []

        def fake_post(url: str, body, headers, _timeout):
            calls.append((url, body, headers))
            return 200, "ok"

        self.assertTrue(send_bark_notification("https://api.day.app/mykey", item, http_post=fake_post))
        self.assertTrue(send_ntfy_notification("https://ntfy.sh/mytopic", item, token="tk_abc", http_post=fake_post))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "https://api.day.app/mykey")
        self.assertEqual(calls[1][2].get("Authorization"), "Bearer tk_abc")


class TestSetupWebUIAndSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = Workspace(self.root / "ws")
        self.ws.init()
        self.env_file = self.root / ".env"
        self.cfg = Config(provider="mock", model="mock-v1", workspace_dir=self.ws.root)
        self.svc = BrainAPIService(self.ws, self.cfg, env_file=self.env_file)
        self.server = BrainAPIServer(self.svc, host="127.0.0.1", port=0)
        host, port = self.server.start()
        self.base_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.server.stop()
        self._tmp.cleanup()

    def test_setup_init_csrf_secret_masking_and_headless_feishu_exchange(self) -> None:
        # 1. HTML served with security headers
        st, body, hdrs = _req(f"{self.base_url}/setup")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertIn("Better Me Brain", body.get("html", ""))

        # 2. Unauthenticated state shows uninitialized
        st_s, state0, _ = _req(f"{self.base_url}/setup/api/state")
        self.assertEqual(st_s, 200)
        self.assertFalse(state0["initialized"])
        self.assertFalse(state0["authenticated"])

        # 3. Wrong setup_token rejected; short password rejected
        setup_tok = self.svc.setup.auth.ensure_setup_token()
        self.assertTrue(setup_tok.startswith("bms_"))
        st_bad, _, _ = _req(
            f"{self.base_url}/setup/api/init",
            method="POST",
            payload={"setup_token": "wrong", "password": "strongpassword123"},
        )
        self.assertEqual(st_bad, 401)
        st_short, _, _ = _req(
            f"{self.base_url}/setup/api/init",
            method="POST",
            payload={"setup_token": setup_tok, "password": "123"},
        )
        self.assertEqual(st_short, 400)

        # 4. Valid setup_token initializes admin, issues HttpOnly cookie, burns setup_token file
        st_ok, init_body, init_hdrs = _req(
            f"{self.base_url}/setup/api/init",
            method="POST",
            payload={"setup_token": setup_tok, "password": "strongpassword123"},
        )
        self.assertEqual(st_ok, 200)
        csrf = init_body["csrf_token"]
        cookie_raw = init_hdrs.get("set-cookie", "")
        self.assertIn("HttpOnly", cookie_raw)
        self.assertIn("SameSite=Strict", cookie_raw)
        cookie_pair = cookie_raw.split(";", 1)[0]
        self.assertFalse(self.svc.setup.auth.setup_token_path.exists())

        # 5. Missing CSRF header rejected on write endpoint
        st_nocsrf, _, _ = _req(
            f"{self.base_url}/setup/api/config",
            method="POST",
            headers={"Cookie": cookie_pair},
            payload={"BETTER_ME_MODEL": "deepseek-chat"},
        )
        self.assertEqual(st_nocsrf, 401)

        # 6. Save config with API key -> blank follow-up preserves secret & state NEVER echoes secret
        auth_hdrs = {"Cookie": cookie_pair, "X-CSRF-Token": csrf}
        st_cfg, cfg_res, _ = _req(
            f"{self.base_url}/setup/api/config",
            method="POST",
            headers=auth_hdrs,
            payload={
                "BETTER_ME_PROVIDER": "openai_compat",
                "BETTER_ME_MODEL": "deepseek-chat",
                "BETTER_ME_API_KEY": "sk-super-secret-value-123456",
                "BETTER_ME_NOTIFY_POLICY": "edge_only",
            },
        )
        self.assertEqual(st_cfg, 200, cfg_res)
        self.assertIn("BETTER_ME_API_KEY", cfg_res["updated_keys"])

        # Blank API key submission must NOT wipe existing secret
        st_cfg2, cfg_res2, _ = _req(
            f"{self.base_url}/setup/api/config",
            method="POST",
            headers=auth_hdrs,
            payload={"BETTER_ME_MODEL": "deepseek-reasoner", "BETTER_ME_API_KEY": ""},
        )
        self.assertEqual(st_cfg2, 200)
        self.assertNotIn("BETTER_ME_API_KEY", cfg_res2["updated_keys"])
        self.assertIn("sk-super-secret-value-123456", self.env_file.read_text(encoding="utf-8"))

        st_st, state1, _ = _req(f"{self.base_url}/setup/api/state", headers={"Cookie": cookie_pair})
        self.assertEqual(st_st, 200)
        self.assertTrue(state1["settings"]["has_api_key"])
        self.assertNotIn("sk-super-secret-value-123456", json.dumps(state1))

        # 7. Generate pair code through Setup API
        st_p, p_body, _ = _req(
            f"{self.base_url}/setup/api/pair-code",
            method="POST",
            headers=auth_hdrs,
            payload={"brain_url": "http://100.64.0.10:8790"},
        )
        self.assertEqual(st_p, 200)
        self.assertIn("bm://pair?", p_body["pairing_uri"])

        # 8. Headless no-SSH Feishu OAuth URL paste exchange
        with patch("better_me.setup_ui.FeishuConnector.exchange_code", return_value={"user_name": "Alex", "open_id": "ou_123"}) as mock_ex:
            st_ex, ex_body, _ = _req(
                f"{self.base_url}/setup/api/feishu/exchange",
                method="POST",
                headers=auth_hdrs,
                payload={"callback_url": "http://127.0.0.1:8765/oauth/feishu/callback?code=feishu_code_xyz&state=abc"},
            )
            self.assertEqual(st_ex, 200, ex_body)
            self.assertEqual(ex_body["user_name"], "Alex")
            mock_ex.assert_called_once_with("feishu_code_xyz")


class TestWorkspaceBundleSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_export_and_import_bundle_roundtrip(self) -> None:
        ws_src = Workspace(self.root / "src_ws")
        ws_src.init()
        (ws_src.memory_dir / "principles.md").write_text("# Principles\nKeep it minimal.\n", encoding="utf-8")
        ingest_text(ws_src, "Important archived note", source="wechat:p2p", actor="user", direct_archive=True)

        bundle_path = self.root / "migration.bm-bundle"
        exp = export_workspace_bundle(ws_src, bundle_path)
        self.assertGreater(exp["file_count"], 2)

        ws_dst = Workspace(self.root / "dst_ws")
        ws_dst.init()
        imp = import_workspace_bundle(ws_dst, bundle_path)
        self.assertTrue(imp["ok"])
        self.assertIn("Keep it minimal.", (ws_dst.memory_dir / "principles.md").read_text(encoding="utf-8"))

    def test_import_rejects_zip_slip_and_symlinks(self) -> None:
        ws = Workspace(self.root / "target_ws")
        ws.init()

        # 1. Zip Slip traversal attack
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("../escape.txt", "pwned")
        with self.assertRaises(BundleSecurityError):
            import_workspace_bundle(ws, buf.getvalue())
        self.assertFalse((self.root / "escape.txt").exists())

        # 2. Disallowed file (.env or arbitrary top-level script)
        buf2 = io.BytesIO()
        with zipfile.ZipFile(buf2, "w") as zf:
            zf.writestr(".state/admin_auth.json", '{"salt":"x"}')
        with self.assertRaises(BundleSecurityError):
            import_workspace_bundle(ws, buf2.getvalue())

        # 3. Symlink entry forbidden
        buf3 = io.BytesIO()
        with zipfile.ZipFile(buf3, "w") as zf:
            zi = zipfile.ZipInfo("memory/link.md")
            zi.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, "/etc/passwd")
        with self.assertRaises(BundleSecurityError):
            import_workspace_bundle(ws, buf3.getvalue())


if __name__ == "__main__":
    unittest.main()
