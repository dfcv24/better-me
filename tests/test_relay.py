"""Tests for stateless Feishu Relay gateway and FeishuConnector relay client mode."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from typing import Any

from better_me.config import Config
from better_me.connectors.feishu import FeishuConnector
from better_me.relay import FeishuRelayCore, RelayAuthError
from better_me.workspace import Workspace


class TestFeishuRelay(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws_a = Workspace(Path(self._tmp.name) / "ws_a")
        self.ws_b = Workspace(Path(self._tmp.name) / "ws_b")
        self.ws_a.init()
        self.ws_b.init()

        self.sent_dms: list[dict[str, Any]] = []

        def fake_feishu_http(
            method: str,
            url: str,
            headers: dict[str, str],
            payload: dict[str, Any] | None,
        ) -> dict[str, Any]:
            if url.endswith("/auth/v3/tenant_access_token/internal"):
                assert payload and payload["app_id"] == "cli_shared_app" and payload["app_secret"] == "sec_only_on_relay"
                return {"code": 0, "tenant_access_token": "t-relay-secret-token", "expire": 7200}

            if url.endswith("/authen/v2/oauth/token"):
                assert payload and payload["client_secret"] == "sec_only_on_relay"
                if payload["grant_type"] == "authorization_code":
                    if payload["code"] == "code_alice":
                        return {
                            "access_token": "u_alice_1",
                            "refresh_token": "r_alice_1",
                            "expires_in": 7200,
                            "refresh_expires_in": 2592000,
                        }
                    if payload["code"] == "code_bob":
                        return {
                            "access_token": "u_bob_1",
                            "refresh_token": "r_bob_1",
                            "expires_in": 7200,
                            "refresh_expires_in": 2592000,
                        }
                if payload["grant_type"] == "refresh_token" and payload["refresh_token"] == "r_alice_1":
                    return {
                        "access_token": "u_alice_2",
                        "refresh_token": "r_alice_2",
                        "expires_in": 7200,
                        "refresh_expires_in": 2592000,
                    }
                raise RuntimeError("Invalid oauth code/refresh")

            if url.endswith("/authen/v1/user_info"):
                auth = headers.get("Authorization", "")
                if auth in ("Bearer u_alice_1", "Bearer u_alice_2"):
                    return {"code": 0, "data": {"open_id": "ou_alice", "name": "Alice"}}
                if auth == "Bearer u_bob_1":
                    return {"code": 0, "data": {"open_id": "ou_bob", "name": "Bob"}}
                raise RuntimeError("Invalid user token")

            if "/im/v1/messages?receive_id_type=open_id" in url:
                assert headers.get("Authorization") == "Bearer t-relay-secret-token"
                assert payload is not None
                self.sent_dms.append(payload)
                return {
                    "code": 0,
                    "data": {
                        "message_id": f"om_reply_{len(self.sent_dms)}",
                        "chat_id": f"oc_dm_{payload['receive_id']}",
                    },
                }

            raise AssertionError(f"Unexpected Feishu HTTP call: {method} {url}")

        def fake_feishu_bytes(url: str, headers: dict[str, str]) -> bytes:
            assert headers.get("Authorization") == "Bearer t-relay-secret-token"
            return b"png-bytes-for-ocr"

        self.relay = FeishuRelayCore(
            app_id="cli_shared_app",
            app_secret="sec_only_on_relay",
            relay_secret="team-pin-123",
            http_fn=fake_feishu_http,
            bytes_http_fn=fake_feishu_bytes,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_relay_client_http(self):
        """In-process adapter routing FeishuConnector relay HTTP calls straight into self.relay."""

        def client_http(
            method: str,
            url: str,
            headers: dict[str, str],
            payload: dict[str, Any] | None,
        ) -> dict[str, Any]:
            if url.endswith("/health"):
                return self.relay.public_info()
            self.relay.check_relay_secret(headers.get("X-Relay-Secret", ""))
            bearer = headers.get("Authorization", "").removeprefix("Bearer ").strip()
            if url.endswith("/api/oauth/exchange"):
                assert payload is not None
                return {"ok": True, "data": self.relay.exchange_code(payload["code"], payload["redirect_uri"])}
            if url.endswith("/api/oauth/refresh"):
                assert payload is not None
                return {"ok": True, "data": self.relay.refresh_token(payload["refresh_token"])}
            if "/api/events/poll" in url:
                return self.relay.poll_events(bearer, timeout_sec=0.0)
            if url.endswith("/api/dm/send"):
                assert payload is not None
                return self.relay.send_dm(
                    bearer,
                    payload.get("text", ""),
                    msg_type=payload.get("msg_type", "text"),
                    content=payload.get("content"),
                )
            raise AssertionError(f"Unexpected client HTTP call: {method} {url}")

        return client_http

    def test_multi_user_strict_open_id_isolation_and_zero_secret_on_clients(self) -> None:
        # Both Alice and Bob have NO FEISHU_APP_ID and NO FEISHU_APP_SECRET locally — ONLY FEISHU_RELAY_URL!
        cfg_a = Config(
            provider="mock",
            workspace_dir=self.ws_a.root,
            feishu_relay_url="http://10.0.0.5:8780",
            feishu_relay_secret="team-pin-123",
        )
        cfg_b = Config(
            provider="mock",
            workspace_dir=self.ws_b.root,
            feishu_relay_url="http://10.0.0.5:8780",
            feishu_relay_secret="team-pin-123",
        )

        client_http = self._make_relay_client_http()
        alice = FeishuConnector(self.ws_a, cfg_a, http_fn=client_http)
        bob = FeishuConnector(self.ws_b, cfg_b, http_fn=client_http)

        # Auto-discover app_id from relay /health
        self.assertTrue(alice.is_configured())
        self.assertIn("client_id=cli_shared_app", alice.build_authorize_url())

        # OAuth exchange through relay (secret never leaves relay)
        tok_a = alice.exchange_code("code_alice")
        tok_b = bob.exchange_code("code_bob")
        self.assertEqual(tok_a["open_id"], "ou_alice")
        self.assertEqual(tok_b["open_id"], "ou_bob")

        # Token refresh through relay
        refreshed_a = alice.refresh_user_token()
        self.assertEqual(refreshed_a["access_token"], "u_alice_2")
        self.assertEqual(refreshed_a["refresh_token"], "r_alice_2")

        # Relay receives WebSocket events from both Alice and Bob
        ev_alice = {
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_alice"}},
                "message": {
                    "message_id": "om_a_1",
                    "chat_id": "oc_dm_ou_alice",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "create_time": "1798171000000",
                    "content": json.dumps({"text": "Alice的私密提问"}, ensure_ascii=False),
                },
            }
        }
        ev_bob = {
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_bob"}},
                "message": {
                    "message_id": "om_b_1",
                    "chat_id": "oc_dm_ou_bob",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "create_time": "1798171005000",
                    "content": json.dumps({"text": "Bob的私密提问"}, ensure_ascii=False),
                },
            }
        }
        self.assertEqual(self.relay.ingest_ws_event(ev_alice), "ou_alice")
        self.assertEqual(self.relay.ingest_ws_event(ev_bob), "ou_bob")
        # Duplicate message_id ignored by relay
        self.assertIsNone(self.relay.ingest_ws_event(ev_alice))

        # Alice ONLY gets Alice's message; Bob ONLY gets Bob's message
        msgs_a = alice.poll_bot_dm_incoming()
        msgs_b = bob.poll_bot_dm_incoming()
        self.assertEqual([m["text"] for m in msgs_a], ["Alice的私密提问"])
        self.assertEqual([m["text"] for m in msgs_b], ["Bob的私密提问"])

        # Alice sends DM reply via relay -> strictly delivered to ou_alice (even if receive_open_id spoofed)
        alice.send_dm("回复给Alice", receive_open_id="ou_bob")
        self.assertEqual(len(self.sent_dms), 1)
        self.assertEqual(self.sent_dms[0]["receive_id"], "ou_alice")
        self.assertEqual(self.sent_dms[0]["msg_type"], "text")

        # Alice delivers interactive Card JSON 2.0 outbox via relay -> forwarded as msg_type="interactive"
        from better_me.workspace import OutboxItem

        card_item = OutboxItem(
            id="20261228-120000-abc123",
            kind="external_action_approval",
            title="[待批准外发] 发飞书给小王",
            body="**发送对象**：飞书 · 小王\n\n> 今晚跟进下老张审批",
            urgency="normal",
        )
        self.assertTrue(alice.deliver_outbox_item(card_item))
        self.assertEqual(len(self.sent_dms), 2)
        self.assertEqual(self.sent_dms[1]["receive_id"], "ou_alice")
        self.assertEqual(self.sent_dms[1]["msg_type"], "interactive")
        relay_card = json.loads(self.sent_dms[1]["content"])
        self.assertEqual(relay_card["schema"], "2.0")
        self.assertEqual(relay_card["header"]["title"]["content"], "发飞书给小王")
        self.assertEqual(relay_card["header"]["text_tag_list"][0]["text"]["content"], "外发待确认")
        self.assertNotIn("20261228-120000-abc123", self.sent_dms[1]["content"])

        # Image ACL: Alice can fetch om_a_1 image, CANNOT fetch Bob's om_b_1 image!
        self.assertEqual(self.relay.fetch_dm_image("u_alice_2", "om_a_1", "img_1"), b"png-bytes-for-ocr")
        with self.assertRaises(RelayAuthError):
            self.relay.fetch_dm_image("u_alice_2", "om_b_1", "img_2")
        # Path traversal / arbitrary Feishu GET proxy via image_key or message_id MUST be blocked
        with self.assertRaises(RelayAuthError):
            self.relay.fetch_dm_image(
                "u_alice_2",
                "om_a_1",
                "../../../im/v1/messages/om_b_1/resources/img_2?type=image#",
            )
        with self.assertRaises(RelayAuthError):
            self.relay.fetch_dm_image("u_alice_2", "../om_a_1", "img_1")

        # Image message binds exact image_key so caller cannot swap another image_key on same message_id
        ev_alice_img = {
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_alice"}},
                "message": {
                    "message_id": "om_a_img_1",
                    "chat_id": "oc_dm_ou_alice",
                    "chat_type": "p2p",
                    "message_type": "image",
                    "create_time": "1798171010000",
                    "content": json.dumps({"image_key": "img_bound_ok"}),
                },
            }
        }
        self.assertEqual(self.relay.ingest_ws_event(ev_alice_img), "ou_alice")
        self.assertEqual(self.relay.fetch_dm_image("u_alice_2", "om_a_img_1", "img_bound_ok"), b"png-bytes-for-ocr")
        with self.assertRaises(RelayAuthError):
            self.relay.fetch_dm_image("u_alice_2", "om_a_img_1", "img_other_stolen")
        self.assertEqual(len(self.relay.poll_events("u_alice_2", timeout_sec=0.0)["events"]), 1)

        # Client-side hard filter also rejects mismatched open_id if ever fed directly
        self.assertIsNone(alice.handle_ws_message_event(ev_bob))

        # Minute generated event routes strictly to owner's mailbox (Alice gets it, Bob does not)
        ev_min_alice = {
            "header": {"event_type": "minutes.minute.generated_v1"},
            "event": {"minute_token": "obcn_alice_01", "user_id": {"open_id": "ou_alice"}},
        }
        self.assertEqual(self.relay.ingest_ws_minute_event(ev_min_alice), "ou_alice")
        self.assertIsNone(self.relay.ingest_ws_minute_event(ev_min_alice))  # deduped
        bob_min_poll = self.relay.poll_events("u_bob_1", timeout_sec=0.05)
        self.assertEqual(bob_min_poll["events"], [])
        alice_min_poll = self.relay.poll_events("u_alice_2", timeout_sec=0.05)
        self.assertEqual(len(alice_min_poll["events"]), 1)
        self.assertEqual(alice_min_poll["events"][0]["event"]["minute_token"], "obcn_alice_01")


if __name__ == "__main__":
    unittest.main()
