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
from better_me import qr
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
        # 1. HTML served with security headers, 3-step wizard, ?token= scrubber & offline SVG QR
        st, body, hdrs = _req(f"{self.base_url}/setup")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        html = body.get("html", "")
        self.assertIn("Better Me Brain", html)
        self.assertIn("wizardStepper", html)
        self.assertIn("wizardStep2", html)
        self.assertIn("wizardStep3", html)
        self.assertIn("history.replaceState", html)
        self.assertIn("http://www.w3.org/2000/svg", html)
        self.assertNotIn("qrserver.com", html)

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

        # 7. Generate pair code through Setup API (includes offline SVG QR path)
        st_p, p_body, _ = _req(
            f"{self.base_url}/setup/api/pair-code",
            method="POST",
            headers=auth_hdrs,
            payload={"brain_url": "http://100.64.0.10:8790"},
        )
        self.assertEqual(st_p, 200)
        self.assertIn("bm://pair?", p_body["pairing_uri"])
        self.assertIsInstance(p_body.get("qr_size"), int)
        self.assertGreater(p_body["qr_size"], 25)
        self.assertTrue(str(p_body.get("qr_path") or "").startswith("M"))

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


class TestOfflineQREncoder(unittest.TestCase):
    def _decode_and_verify_iso_qr(self, matrix: list[list[bool]]) -> str:
        """Independently read format bits, unmask, extract codewords, verify RS ECC, and decode Byte payload."""
        n = len(matrix)
        self.assertEqual((n - 17) % 4, 0)
        version = (n - 17) // 4

        # Verify dark module and finder corners
        self.assertTrue(matrix[n - 8][8])
        for fr, fc in ((0, 0), (0, n - 7), (n - 7, 0)):
            for i in range(7):
                self.assertTrue(matrix[fr][fc + i])
                self.assertTrue(matrix[fr + 6][fc + i])
                self.assertTrue(matrix[fr + i][fc])
                self.assertTrue(matrix[fr + i][fc + 6])

        # Verify both format info copies match and recover mask
        c1 = (
            [matrix[i][8] for i in range(6)]
            + [matrix[7][8], matrix[8][8], matrix[8][7]]
            + [matrix[8][14 - i] for i in range(9, 15)]
        )
        c2 = [matrix[8][n - 1 - i] for i in range(8)] + [matrix[n - 15 + i][8] for i in range(8, 15)]
        self.assertEqual(c1, c2)
        fmt_val = sum((1 << i) for i, bit in enumerate(c1) if bit)
        unmasked_fmt = fmt_val ^ 0x5412
        data5 = unmasked_fmt >> 10
        ecc_bits = data5 >> 3
        mask = data5 & 0b111
        self.assertEqual(ecc_bits, 0b01)  # ECC Level L
        self.assertEqual(fmt_val, qr._bch_format_bits(ecc_bits, mask))

        # Reconstruct function mask and read interleaved data+ECC bits
        _, is_func = qr._draw_function_patterns(version)
        spec = next(s for s in qr._VERSION_L_SPECS if s[0] == version)
        _, ecc_len, blocks = spec
        total_cw = sum(cnt * (k + ecc_len) for cnt, k in blocks)

        bits: list[int] = []
        upward = True
        col = n - 1
        while col >= 1 and len(bits) < total_cw * 8:
            if col == 6:
                col -= 1
            rows = range(n - 1, -1, -1) if upward else range(n)
            for r in rows:
                for dc in (0, -1):
                    c = col + dc
                    if not is_func[r][c] and len(bits) < total_cw * 8:
                        val = matrix[r][c]
                        if qr._mask_bit(mask, r, c):
                            val = not val
                        bits.append(1 if val else 0)
            upward = not upward
            col -= 2

        codewords = [sum(bits[i + j] << (7 - j) for j in range(8)) for i in range(0, len(bits), 8)]

        # De-interleave data & ECC blocks and verify every RS block matches exact ECC
        block_sizes = [k for cnt, k in blocks for _ in range(cnt)]
        data_blocks: list[list[int]] = [[] for _ in block_sizes]
        ecc_blocks: list[list[int]] = [[] for _ in block_sizes]
        idx = 0
        for pos in range(max(block_sizes)):
            for bi, k in enumerate(block_sizes):
                if pos < k:
                    data_blocks[bi].append(codewords[idx])
                    idx += 1
        for _ in range(ecc_len):
            for bi in range(len(block_sizes)):
                ecc_blocks[bi].append(codewords[idx])
                idx += 1
        self.assertEqual(idx, len(codewords))

        for dblk, eblk in zip(data_blocks, ecc_blocks):
            self.assertEqual(qr._rs_remainder(dblk, ecc_len), eblk)

        # Decode Byte mode (0100) payload from concatenated data blocks
        all_data = [b for dblk in data_blocks for b in dblk]
        dbits = [(b >> (7 - j)) & 1 for b in all_data for j in range(8)]
        mode = sum(dbits[i] << (3 - i) for i in range(4))
        self.assertEqual(mode, 0b0100)
        cc_len = 8 if version <= 9 else 16
        byte_len = sum(dbits[4 + i] << (cc_len - 1 - i) for i in range(cc_len))
        start = 4 + cc_len
        out_bytes = bytes(
            sum(dbits[start + k * 8 + j] << (7 - j) for j in range(8))
            for k in range(byte_len)
        )
        return out_bytes.decode("utf-8")

    def test_iso_vectors_and_full_roundtrip_across_versions(self) -> None:
        self.assertEqual(qr._bch_format_bits(0b01, 0), 0b111011111000100)
        self.assertEqual(qr._bch_format_bits(0b01, 1), 0b111001011110011)
        self.assertEqual(qr._bch_version_bits(7), 0b000111110010010100)
        self.assertEqual(qr._rs_generator(7), [1, 127, 122, 154, 164, 11, 68, 117])

        samples = [
            "hello",  # V1 (1 block)
            "bm://pair?url=https%3A%2F%2Fbrain.example.com&code=bmp_test1234567890",  # V4 (1 block)
            "bm://pair?url=https%3A%2F%2F123-45-67-89.sslip.io&code=" + "a" * 70,  # V6 (2 blocks)
            "bm://pair?url=https%3A%2F%2F123-45-67-89.sslip.io&code=" + "b" * 95,  # V7 (version info + 2 blocks)
            "bm://pair?url=https%3A%2F%2Flong-host.example.com&code=" + "c" * 200,  # V10 (16-bit count + unequal blocks)
        ]
        for s in samples:
            mat = qr.encode_qr_matrix(s)
            decoded = self._decode_and_verify_iso_qr(mat)
            self.assertEqual(decoded, s)

        svg = qr.render_qr_svg(samples[1])
        self.assertTrue(svg.startswith("<svg "))
        self.assertIn('fill="#ffffff"', svg)
        self.assertIn('fill="#000000"', svg)


if __name__ == "__main__":
    unittest.main()
