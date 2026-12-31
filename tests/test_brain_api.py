"""End-to-end tests for Brain <-> Edge Protocol v1 HTTP server, dedup, presence routing, and SSE."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from better_me.brain_api import (
    BrainAPIServer,
    BrainAPIService,
    load_edge_identity_facts,
)
from better_me.chat_policy import ChatPolicyStore
from better_me.config import Config
from better_me.engine import BetterMeEngine
from better_me.people import PeopleGraph
from better_me.scheduler import deliver_due_outbox
from better_me.workspace import Workspace


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    token: str = "",
    use_gzip: bool = False,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if use_gzip:
            data = gzip.compress(raw)
            headers["Content-Encoding"] = "gzip"
        else:
            data = raw
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {"raw": body}
        return exc.code, parsed


class TestBrainAPIEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = Workspace(self.root / "ws")
        self.ws.init()
        self.cfg = Config(
            provider="mock",
            model="mock-v1",
            workspace_dir=self.ws.root,
            notify_policy="edge_then_fallback",
            edge_fallback_minutes=5,
        )
        self.wakeups = 0

        def _on_wake() -> None:
            self.wakeups += 1

        self.service = BrainAPIService(self.ws, self.cfg, on_wakeup=_on_wake)
        self.server = BrainAPIServer(self.service, host="127.0.0.1", port=0, sse_heartbeat_sec=0.2)
        host, port = self.server.start()
        self.base_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.server.stop()
        self._tmp.cleanup()

    def _pair_device(
        self,
        *,
        name: str = "MacBook Edge",
        fp: str = "fp-mac-1",
        self_identities: list[dict] | None = None,
    ) -> tuple[str, str]:
        code_info = self.service.registry.create_pair_code(ttl_seconds=300)
        status, body = _http_json(
            f"{self.base_url}/v1/pair",
            method="POST",
            payload={
                "pair_code": code_info["pair_code"],
                "client_fingerprint": fp,
                "device_name": name,
                "platform": "macos",
                "capabilities": ["wechat", "agent:antigravity"],
                "self_identities": self_identities or [],
            },
        )
        self.assertEqual(status, 200, body)
        return body["device_id"], body["device_token"]

    def test_pairing_rotation_hashing_and_revocation(self) -> None:
        code_info = self.service.registry.create_pair_code(ttl_seconds=300)
        pair_code = code_info["pair_code"]

        # First redeem succeeds
        st, body = _http_json(
            f"{self.base_url}/v1/pair",
            method="POST",
            payload={
                "pair_code": pair_code,
                "client_fingerprint": "fp-unique-1",
                "device_name": "Alex Mac",
                "platform": "macos",
                "self_identities": [{"channel": "wechat", "external_id": "wxid_alex", "display_name": "Alex"}],
            },
        )
        self.assertEqual(st, 200)
        dev_id = body["device_id"]
        tok1 = body["device_token"]
        self.assertTrue(tok1.startswith("bme_live_"))

        # Raw token must NEVER be stored in plaintext on disk
        raw_devices_file = (self.ws.root / ".state" / "edge_devices.json").read_text(encoding="utf-8")
        self.assertNotIn(tok1, raw_devices_file)

        # One-time code cannot be reused
        st_reuse, _ = _http_json(
            f"{self.base_url}/v1/pair",
            method="POST",
            payload={"pair_code": pair_code, "device_name": "Evil", "platform": "linux"},
        )
        self.assertEqual(st_reuse, 401)

        # Re-pairing with same client_fingerprint rotates token in-place (no zombie device)
        dev_id2, tok2 = self._pair_device(name="Alex Mac Reinstalled", fp="fp-unique-1")
        self.assertEqual(dev_id2, dev_id)
        self.assertNotEqual(tok1, tok2)
        self.assertEqual(len(self.service.registry.list_devices()), 1)

        # Old token rejected, new token accepted
        st_old, _ = _http_json(
            f"{self.base_url}/v1/ingest/events",
            method="POST",
            token=tok1,
            payload={"source": "note", "content": "should fail"},
        )
        self.assertEqual(st_old, 401)

        st_health_anon, h_anon = _http_json(f"{self.base_url}/v1/health")
        self.assertEqual(st_health_anon, 200)
        self.assertNotIn("device_id", h_anon)

        st_health_auth, h_auth = _http_json(f"{self.base_url}/v1/health", token=tok2)
        self.assertEqual(st_health_auth, 200)
        self.assertEqual(h_auth["device_id"], dev_id)

        # Identity fact injected into BetterMeEngine
        facts = load_edge_identity_facts(self.ws)
        self.assertTrue(any("wxid_alex" in f for f in facts))
        engine = BetterMeEngine(self.ws, self.cfg)
        self.assertIn("wxid_alex", engine._verified_self_fact())

        # Revoke immediately blocks device
        self.assertTrue(self.service.registry.revoke_device(dev_id))
        st_rev, _ = _http_json(
            f"{self.base_url}/v1/ingest/events",
            method="POST",
            token=tok2,
            payload={"source": "note", "content": "blocked"},
        )
        self.assertEqual(st_rev, 401)

    def test_pair_code_burned_after_five_failures(self) -> None:
        code_info = self.service.registry.create_pair_code(ttl_seconds=300)
        real_code = code_info["pair_code"]
        for _ in range(5):
            st, _ = _http_json(
                f"{self.base_url}/v1/pair",
                method="POST",
                payload={"pair_code": "0000-ZZZZ", "device_name": "Attacker", "platform": "linux"},
            )
            self.assertEqual(st, 401)
        # Real code should now be burned
        st_real, _ = _http_json(
            f"{self.base_url}/v1/pair",
            method="POST",
            payload={"pair_code": real_code, "device_name": "Legit", "platform": "macos"},
        )
        self.assertEqual(st_real, 401)

    def test_chat_batch_gzip_cross_device_dedup_and_bootstrap_cooldown(self) -> None:
        _, tok_mac = self._pair_device(name="Mac", fp="fp-1")
        _, tok_win = self._pair_device(name="Win", fp="fp-2")

        # Send 45 messages across 2 days for an unassessed group (gzip compressed)
        day1_msgs = [
            {
                "msg_id": f"s:{1000 + i}",
                "ts": f"2026-12-30T10:{i:02d}:00+08:00",
                "sender_id": "wxid_bob",
                "sender_name": "Bob",
                "text": f"Day 1 message {i}",
            }
            for i in range(25)
        ]
        day2_msgs = [
            {
                "msg_id": f"s:{2000 + i}",
                "ts": f"2026-12-31T10:{i:02d}:00+08:00",
                "sender_id": "wxid_alice",
                "sender_name": "Alice",
                "is_mention_me": (i == 19),
                "text": f"Day 2 message {i}",
            }
            for i in range(20)
        ]
        st, res = _http_json(
            f"{self.base_url}/v1/ingest/chat_batch",
            method="POST",
            token=tok_mac,
            use_gzip=True,
            payload={
                "channel": "wechat",
                "chat_id": "biggroup@chatroom",
                "chat_name": "大群测试",
                "is_group": True,
                "member_count": 120,
                "is_bootstrap": True,
                "days": [
                    {"date_label": "2026-12-30", "messages": day1_msgs},
                    {"date_label": "2026-12-31", "messages": day2_msgs},
                ],
            },
        )
        self.assertEqual(st, 200, res)
        self.assertEqual(res["routing_mode"], "sample")
        self.assertEqual(res["ingested_messages"], 45)
        self.assertTrue(res["wake_triggered"])
        self.assertEqual(len(self.ws.list_inbox()), 1)

        # Second device sending overlapping messages is deduplicated at message level
        st_dup, res_dup = _http_json(
            f"{self.base_url}/v1/ingest/chat_batch",
            method="POST",
            token=tok_win,
            payload={
                "channel": "wechat",
                "chat_id": "biggroup@chatroom",
                "chat_name": "大群测试",
                "is_group": True,
                "is_bootstrap": True,
                "date_label": "2026-12-31",
                "messages": day2_msgs[-3:],
            },
        )
        self.assertEqual(st_dup, 200)
        self.assertEqual(res_dup["status"], "duplicate")
        self.assertEqual(res_dup["ingested_messages"], 0)
        self.assertEqual(res_dup["deduplicated_messages"], 3)

        # Another bootstrap chunk for the SAME unassessed group hits cooldown -> direct archive, no second sample
        st_cd, res_cd = _http_json(
            f"{self.base_url}/v1/ingest/chat_batch",
            method="POST",
            token=tok_mac,
            payload={
                "channel": "wechat",
                "chat_id": "biggroup@chatroom",
                "chat_name": "大群测试",
                "is_group": True,
                "is_bootstrap": True,
                "date_label": "2026-12-29",
                "messages": [
                    {
                        "msg_id": "s:9001",
                        "ts": "2026-12-29T09:00:00+08:00",
                        "sender_id": "wxid_c",
                        "sender_name": "Carol",
                        "text": "Earlier bootstrap chunk",
                    }
                ],
            },
        )
        self.assertEqual(st_cd, 200)
        self.assertEqual(res_cd["routing_mode"], "archive_direct")
        self.assertEqual(len(self.ws.list_inbox()), 1)  # Still only 1 exploration sample!

        # Set policy = archive_only, then verify user speech auto-reopens into inbox/
        ChatPolicyStore(self.ws).set_policy(
            channel="wechat",
            chat_id="biggroup@chatroom",
            chat_name="大群测试",
            policy="archive_only",
            reason="low signal",
        )
        st_reopen, res_reopen = _http_json(
            f"{self.base_url}/v1/ingest/chat_batch",
            method="POST",
            token=tok_mac,
            payload={
                "channel": "wechat",
                "chat_id": "biggroup@chatroom",
                "chat_name": "大群测试",
                "is_group": True,
                "date_label": "2026-12-31",
                "messages": [
                    {
                        "msg_id": "s:9999",
                        "ts": "2026-12-31T15:00:00+08:00",
                        "sender_id": "wxid_alex",
                        "sender_name": "Alex",
                        "is_self": True,
                        "text": "我亲自在这个群说一句，周四上线",
                    }
                ],
            },
        )
        self.assertEqual(st_reopen, 200)
        self.assertEqual(res_reopen["routing_mode"], "reopen")
        self.assertEqual(len(self.ws.list_inbox()), 2)

    def test_events_and_contacts_ingestion(self) -> None:
        _, tok = self._pair_device()

        # Minimal single-event format (e.g. iOS Shortcut)
        st, body = _http_json(
            f"{self.base_url}/v1/ingest/events",
            method="POST",
            token=tok,
            payload={
                "event_id": "evt_agent_001",
                "kind": "agent_session",
                "source": "agent:antigravity",
                "actor": "user",
                "title": "Brain Edge 架构拍板",
                "content": "### 【我】\n彻底分开 Brain 和 Edge\n### 【Antigravity】\n已定稿。",
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(body["results"][0]["status"], "accepted")
        self.assertTrue(body["wake_triggered"])

        # Duplicate event_id is idempotent
        st2, body2 = _http_json(
            f"{self.base_url}/v1/ingest/events",
            method="POST",
            token=tok,
            payload={
                "event_id": "evt_agent_001",
                "source": "agent:antigravity",
                "content": "same",
            },
        )
        self.assertEqual(st2, 200)
        self.assertEqual(body2["results"][0]["status"], "duplicate")
        self.assertFalse(body2["wake_triggered"])

        # Contacts merge into PeopleGraph
        st_c, body_c = _http_json(
            f"{self.base_url}/v1/ingest/contacts",
            method="POST",
            token=tok,
            payload={
                "channel": "wechat",
                "self_identity": {"external_id": "wxid_owner", "display_name": "Alex"},
                "contacts": [
                    {
                        "external_id": "wxid_lin",
                        "display_name": "Lin",
                        "remark": "林总-投资人",
                        "chats": ["核心项目群"],
                        "small_chats": ["核心项目群"],
                    }
                ],
            },
        )
        self.assertEqual(st_c, 200, body_c)
        self.assertEqual(body_c["merged"], 1)
        pg = PeopleGraph(self.ws)
        found = pg.lookup_person("林总", is_local_model=True)
        self.assertTrue(found["found"])

    def test_sse_presence_delivery_external_fallback_and_feedback_dismiss(self) -> None:
        dev_id, tok = self._pair_device()

        received_events: list[tuple[str, str, dict]] = []
        connected = threading.Event()
        stop_reader = threading.Event()

        def _sse_reader() -> None:
            req = urllib.request.Request(
                f"{self.base_url}/v1/stream",
                headers={"Authorization": f"Bearer {tok}"},
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    connected.set()
                    eid, ename = "", ""
                    for raw_line in resp:
                        if stop_reader.is_set():
                            break
                        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                        if line.startswith("id: "):
                            eid = line[4:]
                        elif line.startswith("event: "):
                            ename = line[7:]
                        elif line.startswith("data: "):
                            received_events.append((eid, ename, json.loads(line[6:])))
                        elif line == "" and ename == "outbox_resolved":
                            break
            except Exception:  # noqa: BLE001
                pass

        t = threading.Thread(target=_sse_reader, daemon=True)
        t.start()
        self.assertTrue(connected.wait(timeout=3.0))

        # Wait briefly until broker registers subscriber
        for _ in range(30):
            if dev_id in self.service.broker.active_device_ids():
                break
            time.sleep(0.05)
        self.assertIn(dev_id, self.service.broker.active_device_ids())

        # Create a due push outbox item and deliver through NotificationRouter + a dummy external connector
        item = self.ws.create_outbox_item(
            kind="decision",
            title="周四上线窗口确认",
            body="请确认是否按原计划周四发版。",
            urgency="high",
            delivery_mode="push",
        )

        external_calls: list[str] = []

        class _FakeExternalConn:
            name = "feishu"

            def is_ready(self) -> bool:
                return True

            def deliver_outbox_item(self, it) -> bool:
                external_calls.append(it.id)
                return True

        delivered = deliver_due_outbox(
            self.ws,
            self.cfg,
            connectors=[_FakeExternalConn()],  # type: ignore[list-item]
            notification_router=self.service.router,
        )
        self.assertEqual(len(delivered), 1)
        self.assertIn(f"edge:{dev_id}", delivered[0]["channels"])
        # Because Edge is online and policy=edge_then_fallback, external Feishu should NOT be spammed
        self.assertEqual(external_calls, [])

        # Submit feedback via API -> should broadcast outbox_resolved over SSE
        st_fb, fb_body = _http_json(
            f"{self.base_url}/v1/outbox/{item.id}/feedback",
            method="POST",
            token=tok,
            payload={"action": "accept", "note": "确认周四发版"},
        )
        self.assertEqual(st_fb, 200, fb_body)
        self.assertEqual(fb_body["status"], "resolved")

        t.join(timeout=3.0)
        stop_reader.set()
        event_names = [e[1] for e in received_events]
        self.assertIn("outbox_push", event_names)
        self.assertIn("outbox_resolved", event_names)

        # Verify fallback to external channel when no Edge is active and fallback_minutes=0
        self.service.router.fallback_minutes = 0
        for _ in range(40):
            if not self.service.broker.active_device_ids():
                break
            time.sleep(0.05)
        self.assertEqual(self.service.broker.active_device_ids(), [])
        item2 = self.ws.create_outbox_item(
            kind="decision",
            title="离线紧急事项",
            body="你不在电脑前，转推手机。",
            urgency="high",
            delivery_mode="push",
        )
        delivered2 = deliver_due_outbox(
            self.ws,
            self.cfg,
            connectors=[_FakeExternalConn()],  # type: ignore[list-item]
            notification_router=self.service.router,
        )
        self.assertEqual(len(delivered2), 1)
        self.assertEqual(external_calls, [item2.id])
        self.assertIn("feishu_dm", delivered2[0]["channels"])

    def test_edge_chat_endpoint_with_mock_llm(self) -> None:
        _, tok = self._pair_device()
        st, body = _http_json(
            f"{self.base_url}/v1/chat",
            method="POST",
            token=tok,
            payload={"text": "帮我看看今天有什么重点"},
        )
        self.assertEqual(st, 200, body)
        self.assertIn("reply", body)
        self.assertTrue(len(body["reply"]) > 0)


if __name__ == "__main__":
    unittest.main()
