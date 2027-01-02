"""Tests for Phase 4: Brain read-only query API, Edge zero-dep stdio MCP server, and Edge Local UI."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
import urllib.error
import urllib.request

from better_me.brain_api import BrainAPIServer, BrainAPIService
from better_me.config import Config
from better_me.ingest import ingest_text
from better_me.people import PeopleGraph
from better_me.workspace import Workspace
from better_me_edge.client import BrainClient
from better_me_edge.config import EdgeConfig
from better_me_edge.ipc import EdgeIPCServer
from better_me_edge.mcp_server import ReadOnlyEdgeMCPServer
from better_me_edge.runner import EdgeRunner


def _http(url: str, *, method: str = "GET", payload: dict | None = None, token: str = "") -> tuple[int, dict]:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, {"html": raw}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


class TestPhase4MCPAndEdgeUI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = Workspace(self.root / "brain_ws")
        self.ws.init()

        # Seed rich Brain memory, cold topic, people graph, and normal vs local_only archives
        (self.ws.memory_dir / "principles.md").write_text(
            "# 核心原则\n1. Brain 与 Edge 彻底分离，绝不做多租户混库。\n", encoding="utf-8"
        )
        (self.ws.root / "threads.md").write_text(
            "# 活线程\n- 推进 Better Me 开源 v0.4 发布\n", encoding="utf-8"
        )
        topics_dir = self.ws.memory_dir / "topics"
        topics_dir.mkdir(parents=True, exist_ok=True)
        (topics_dir / "open-source.md").write_text(
            "# Open Source Plan\nMIT license + GHCR multi-arch images.\n", encoding="utf-8"
        )
        ingest_text(
            self.ws,
            "周四架构评审确认采用单租户 Docker 方案，临时测试 key sk-proj-TestLeak1234567890abcd。",
            source="wechat:p2p",
            actor="user",
            title="架构评审纪要",
            direct_archive=True,
        )
        ingest_text(
            self.ws,
            "绝密个人银行卡密码与本地隐私记录 ONLY_LOCAL_SECRET_MARKER",
            source="manual",
            actor="user",
            title="绝密笔记",
            sensitivity="local_only",
            direct_archive=True,
        )
        pg = PeopleGraph(self.ws)
        pg.import_connector_contacts(
            [{"id_key": "wechat_id", "external_id": "wxid_chen", "display_name": "陈总", "chats": ["合作群"]}],
            channel="wechat",
        )

        self.brain_cfg = Config(provider="mock", model="mock-v1", workspace_dir=self.ws.root)
        self.brain_svc = BrainAPIService(self.ws, self.brain_cfg)
        self.brain_server = BrainAPIServer(self.brain_svc, host="127.0.0.1", port=0)
        host, port = self.brain_server.start()
        self.brain_url = f"http://{host}:{port}"

        self.edge_cfg = EdgeConfig.load(self.root / "edge_home")
        self.edge_cfg.enable_wechat = False
        pair_info = self.brain_svc.registry.create_pair_code(ttl_seconds=300, brain_url=self.brain_url)
        self.pairing_uri = pair_info["pairing_uri"]
        self.client = BrainClient(self.edge_cfg)
        self.client.pair_from_uri(self.pairing_uri)

    def tearDown(self) -> None:
        self.brain_server.stop()
        self._tmp.cleanup()

    def test_brain_readonly_query_security_and_local_only_blocking(self) -> None:
        # Normal archive searchable & secrets redacted
        res = self.client.query_search("单租户", scope="archive")
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(len(res["hits"]), 1)
        joined = json.dumps(res["hits"], ensure_ascii=False)
        self.assertIn("[REDACTED_API_KEY]", joined)
        self.assertNotIn("sk-proj-TestLeak1234567890abcd", joined)

        # local_only document MUST NOT leak via /v1/query/search
        res_secret = self.client.query_search("ONLY_LOCAL_SECRET_MARKER")
        self.assertEqual(res_secret["hits"], [])

        # Path traversal rejected on topic_name
        st_bad, _ = _http(
            f"{self.brain_url}/v1/query/context",
            method="POST",
            token=self.edge_cfg.device_token,
            payload={"topic_name": "../../.state/edge_devices.json"},
        )
        self.assertEqual(st_bad, 400)

    def test_stdio_mcp_server_end_to_end_jsonrpc(self) -> None:
        mcp = ReadOnlyEdgeMCPServer(self.client)
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "better_me_search_timeline", "arguments": {"query": "架构评审"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "better_me_read_memory",
                    "arguments": {"sections": ["principles", "topics"], "topic_name": "open-source.md"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "better_me_lookup_person", "arguments": {"query": "陈总"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "better_me_recent_context", "arguments": {}},
            },
        ]
        stdin = io.StringIO("\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n")
        stdout = io.StringIO()
        mcp.serve_stdio(stdin=stdin, stdout=stdout)

        responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual([r["id"] for r in responses], [1, 2, 3, 4, 5, 6])

        # tools/list returns all 4 read-only tools
        tool_names = [t["name"] for t in responses[1]["result"]["tools"]]
        self.assertEqual(
            tool_names,
            [
                "better_me_search_timeline",
                "better_me_read_memory",
                "better_me_lookup_person",
                "better_me_recent_context",
            ],
        )

        # Search result contains archive hit
        search_payload = json.loads(responses[2]["result"]["content"][0]["text"])
        self.assertGreaterEqual(len(search_payload["hits"]), 1)

        # Read memory returns principles & open-source cold topic
        mem_payload = json.loads(responses[3]["result"]["content"][0]["text"])
        self.assertIn("彻底分离", mem_payload["sections"]["principles"])
        self.assertIn("open-source.md", mem_payload["topics"])
        self.assertIn("MIT license", mem_payload["topic"]["content"])

        # PeopleGraph lookup returns 陈总
        ppl_payload = json.loads(responses[4]["result"]["content"][0]["text"])
        self.assertTrue(ppl_payload["person"]["found"])

        # Recent context returns threads & principles
        ctx_payload = json.loads(responses[5]["result"]["content"][0]["text"])
        self.assertIn("开源 v0.4", ctx_payload["sections"]["threads"])

    def test_edge_ipc_server_pair_project_settings_and_status(self) -> None:
        fresh_cfg = EdgeConfig.load(self.root / "edge_ipc_home")
        fresh_cfg.enable_wechat = False
        runner = EdgeRunner(fresh_cfg)
        ipc = EdgeIPCServer(runner)

        pair_info = self.brain_svc.registry.create_pair_code(ttl_seconds=300, brain_url=self.brain_url)
        pair_res = ipc.handle_request("pair", {"uri": pair_info["pairing_uri"], "device_name": "Windows Office PC"})
        self.assertNotIn("device_token", pair_res)
        self.assertIn("device_id", pair_res)

        proj_dir = self.root / "my_proj"
        proj_dir.mkdir()
        pr_res = ipc.handle_request(
            "project_upsert",
            {"path": str(proj_dir), "policy": "local_only", "git_watch": True},
        )
        self.assertEqual(pr_res["rule"]["policy"], "local_only")
        self.assertEqual(len(pr_res["project_rules"]), 1)

        st_res = ipc.handle_request("status", {})
        self.assertEqual(st_res["doctor"]["overall"], "green")
        self.assertNotIn("device_token", st_res["config"])

        upd_res = ipc.handle_request("update_settings", {"enable_git_docs": False, "sync_interval_seconds": 30})
        self.assertTrue(upd_res["ok"])
        self.assertFalse(upd_res["config"]["enable_git_docs"])
        self.assertEqual(upd_res["config"]["sync_interval_seconds"], 30)

        rm_res = ipc.handle_request("project_remove", {"path": str(proj_dir)})
        self.assertTrue(rm_res["removed"])
        self.assertEqual(rm_res["project_rules"], [])

        unpair_res = ipc.handle_request("unpair", {})
        self.assertTrue(unpair_res["ok"])
        self.assertFalse(runner.config.is_paired)

    def test_transparency_import_ledger_progress_and_brain_overview(self) -> None:
        from better_me.chat_policy import ChatPolicyStore

        # Seed Brain summary artifacts (runs.jsonl, chat_policies.json, digest_status)
        (self.ws.root / "memory" / "recent.md").write_text(
            "# Recent\n\n完成 Mac 与 Windows 原生客户端拆分。\n",
            encoding="utf-8",
        )
        self.ws.append_telemetry(
            "runs",
            {
                "trigger": "inbox",
                "duration_ms": 1240,
                "files_modified": ["threads.md", "memory/recent.md"],
                "outbox_actions": [],
                "usage": {"total_tokens": 2345},
                "summary": "消化了 Antigravity 架构讨论并更新活线程（不含 sk-secret12345678901234567890）",
            },
        )
        ChatPolicyStore(self.ws).set_policy(
            channel="wechat",
            chat_id="12345@chatroom",
            chat_name="核心研发群",
            policy="full",
            reason="本人核心项目沟通群",
            updated_by="pa",
        )
        ChatPolicyStore(self.ws).set_policy(
            channel="wechat",
            chat_id="99999@chatroom",
            chat_name="闲聊水群",
            policy="archive_only",
            reason="低相关性闲聊",
            updated_by="pa",
        )

        cfg = EdgeConfig.load(self.root / "edge_trans_home")
        cfg.enable_wechat = False
        cfg.enable_agent_logs = False
        cfg.enable_git_docs = False
        runner = EdgeRunner(cfg)
        out_buf = io.StringIO()
        ipc = EdgeIPCServer(runner, in_stream=io.StringIO(""), out_stream=out_buf)

        pair_info = self.brain_svc.registry.create_pair_code(ttl_seconds=300, brain_url=self.brain_url)
        ipc.handle_request("pair", {"uri": pair_info["pairing_uri"], "device_name": "Alex MacBook"})

        # Enqueue an agent event and sync via IPC -> verify progress events + persistent import ledger
        runner.store.enqueue(
            "/v1/ingest/events",
            {
                "events": [
                    {
                        "event_id": "evt_trans_01",
                        "kind": "agent_session",
                        "source": "agent:antigravity",
                        "actor": "user",
                        "timestamp": "2026-12-31T15:00:00+08:00",
                        "title": "Mac 客户端透明化设计",
                        "content": "讨论如何展示接入进度和 Brain 总结",
                    }
                ]
            },
            event_key="evt_trans_01",
        )
        sync_res = ipc.handle_request("sync_once", {"flush_agents": False})
        self.assertEqual(sync_res["flushed"]["sent"], 1)

        # Progress events emitted over stdout
        frames = [json.loads(ln) for ln in out_buf.getvalue().splitlines() if ln.strip()]
        prog_events = [f for f in frames if f.get("type") == "event" and f.get("event") == "progress"]
        self.assertGreaterEqual(len(prog_events), 2)

        # Status includes cumulative import ledger + recent feed + Brain digest_status
        st = ipc.handle_request("status", {})
        imports = st["doctor"]["imports"]
        self.assertEqual(imports["total_items"], 1)
        self.assertEqual(imports["by_source"]["agent:antigravity"]["items"], 1)
        self.assertEqual(imports["recent"][0]["title"], "Mac 客户端透明化设计")
        self.assertIn("digest_status", st["doctor"]["checks"]["brain"])
        self.assertIn("cloud_sources", st["doctor"]["checks"]["brain"])

        # Brain overview returns threads, recent, redacted runs, and sorted chat policies
        ov = ipc.handle_request("brain_overview", {})
        self.assertTrue(ov["ok"])
        self.assertIn("开源 v0.4", ov["sections"]["threads"])
        self.assertIn("原生客户端拆分", ov["sections"]["recent"])
        self.assertEqual(len(ov["recent_runs"]), 1)
        self.assertNotIn("sk-secret12345678901234567890", ov["recent_runs"][0]["summary"])
        self.assertEqual([p["policy"] for p in ov["chat_policies"]], ["full", "archive_only"])
        self.assertEqual(ov["chat_policies"][0]["chat_name"], "核心研发群")

        # Default background sync interval matches 10m design (600s)
        self.assertEqual(cfg.sync_interval_seconds, 600)

        # Initial sync lifecycle: not completed -> initial_sync (supports days=0 unlimited) -> completed
        st_before = ipc.handle_request("status", {})
        self.assertFalse(st_before["doctor"]["sync_state"]["initial_sync_completed"])

        init_res = ipc.handle_request("initial_sync", {"days": 0, "git_commits": -1, "only_new_sources": False})
        self.assertTrue(init_res["sync_state"]["initial_sync_completed"])
        self.assertEqual(init_res["sync_state"]["new_sources_pending_init"], [])

        # Simulate user enabling agent_logs after initial sync -> flagged as new source needing backfill
        ipc.handle_request("update_settings", {"enable_agent_logs": True})
        st_after = ipc.handle_request("status", {})
        self.assertIn("agent_logs", st_after["doctor"]["sync_state"]["new_sources_pending_init"])

        # Verify require_initial_sync=True blocks periodic sync_once until initial_sync completes
        import threading

        fresh_cfg = EdgeConfig.load(self.root / "edge_gate_home")
        fresh_cfg.enable_wechat = False
        fresh_cfg.enable_agent_logs = False
        fresh_cfg.enable_git_docs = False
        gate_runner = EdgeRunner(fresh_cfg)
        sync_calls = 0

        def _counting_sync_once(*_a, **_kw):  # type: ignore[no-untyped-def]
            nonlocal sync_calls
            sync_calls += 1
            return {"collected": {}, "flushed": {"sent": 0, "retried": 0, "dead_letter": 0, "queue": {"pending": 0}}}

        gate_runner.sync_once = _counting_sync_once  # type: ignore[method-assign]
        stop_ev = threading.Event()
        threading.Timer(0.15, stop_ev.set).start()
        gate_runner.run_forever(stop_event=stop_ev, require_initial_sync=True)
        self.assertEqual(sync_calls, 0)


if __name__ == "__main__":
    unittest.main()
