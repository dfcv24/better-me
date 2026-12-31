"""Unit tests for shared better_me_protocol package (redaction & Protocol v1 schemas)."""

from __future__ import annotations

import unittest

from better_me.guard import redact_secrets as guard_redact_secrets
from better_me_protocol import (
    DEVICE_TOKEN_PREFIX,
    PROTOCOL_VERSION,
    ProtocolValidationError,
    build_pairing_uri,
    is_private_or_loopback_url,
    normalize_events_request,
    parse_pairing_uri,
    redact_secrets,
    validate_chat_batch,
    validate_contacts_request,
    validate_feedback_request,
    validate_pair_request,
)


class TestSharedRedaction(unittest.TestCase):
    def test_redacts_device_token_and_pem_key(self) -> None:
        token = f"{DEVICE_TOKEN_PREFIX}AbCdEfGhIjKlMnOpQrStUvWxYz012345"
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAtestkey\n-----END RSA PRIVATE KEY-----"
        sample = f"token={token}\n{pem}\nok_feishu=ou_1234567890abcdef"
        cleaned, cnt = redact_secrets(sample)
        self.assertNotIn(token, cleaned)
        self.assertNotIn("MIIEowIBAAKCAQEAtestkey", cleaned)
        self.assertIn("[REDACTED_DEVICE_TOKEN]", cleaned)
        self.assertIn("[REDACTED_PRIVATE_KEY]", cleaned)
        self.assertIn("ou_1234567890abcdef", cleaned)
        self.assertGreaterEqual(cnt, 2)
        # Ensure guard.redact_secrets delegates to the exact same shared engine
        self.assertEqual(guard_redact_secrets(sample), (cleaned, cnt))


class TestProtocolSchemas(unittest.TestCase):
    def test_pairing_uri_roundtrip(self) -> None:
        uri = build_pairing_uri("http://100.64.0.10:8790/", "8492-K7X9")
        self.assertTrue(uri.startswith("bm://pair?"))
        url, code = parse_pairing_uri(uri)
        self.assertEqual(url, "http://100.64.0.10:8790")
        self.assertEqual(code, "8492-K7X9")

        with self.assertRaises(ProtocolValidationError):
            parse_pairing_uri("https://example.com/not-a-pair")

    def test_private_url_detection(self) -> None:
        self.assertTrue(is_private_or_loopback_url("http://127.0.0.1:8790"))
        self.assertTrue(is_private_or_loopback_url("http://192.168.1.50:8790"))
        self.assertTrue(is_private_or_loopback_url("http://100.64.0.10:8790"))
        self.assertTrue(is_private_or_loopback_url("http://ubuntu-brain.tail1234.ts.net:8790"))
        self.assertFalse(is_private_or_loopback_url("http://8.8.8.8:8790"))
        self.assertFalse(is_private_or_loopback_url("http://brain.example.com"))

    def test_validate_pair_and_chat_batch(self) -> None:
        self.assertEqual(PROTOCOL_VERSION, 1)
        pair = validate_pair_request(
            {
                "pair_code": "1234-ABCD",
                "device_name": "Alex's MacBook",
                "platform": "macos",
                "client_fingerprint": "fp-001",
                "self_identities": [{"channel": "wechat", "external_id": "wxid_alex", "display_name": "Alex"}],
            }
        )
        self.assertEqual(pair["platform"], "macos")
        self.assertEqual(len(pair["self_identities"]), 1)

        batch = validate_chat_batch(
            {
                "channel": "wechat",
                "chat_id": "grp_1@chatroom",
                "chat_name": "Core Group",
                "is_group": True,
                "messages": [{"msg_id": "s:1001", "sender_name": "Bob", "text": "hello"}],
            }
        )
        self.assertEqual(len(batch["days"]), 1)
        self.assertEqual(batch["days"][0]["messages"][0]["server_id"], "1001")

    def test_normalize_minimal_single_event_for_shortcuts(self) -> None:
        events = normalize_events_request({"source": "mobile:ios_shortcut", "content": "刚开完会，下周二发版"})
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["source"], "mobile:ios_shortcut")
        self.assertTrue(events[0]["event_id"].startswith("evt_"))

        with self.assertRaises(ProtocolValidationError):
            normalize_events_request({"actor": "pa", "source": "x", "content": "forged"})

    def test_validate_contacts_and_feedback(self) -> None:
        c = validate_contacts_request(
            {
                "channel": "wechat",
                "contacts": [{"external_id": "wxid_bob", "display_name": "Bob", "remark": "Bob-PM"}],
            }
        )
        self.assertEqual(c["contacts"][0]["remark"], "Bob-PM")

        fb = validate_feedback_request({"action": "defer", "note": "tomorrow", "deliver_after": "2027-01-01T09:00:00+08:00"})
        self.assertEqual(fb["action"], "defer")
        with self.assertRaises(ProtocolValidationError):
            validate_feedback_request({"action": "invalid_action"})


if __name__ == "__main__":
    unittest.main()
