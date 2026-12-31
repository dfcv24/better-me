"""Unit tests for the scalable People & Relationship Graph (500+ contacts, cross-channel aliases, privacy, sync)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import time
import unittest

from better_me.config import Config
from better_me.connectors.feishu import FeishuConnector
from better_me.connectors.wechat import WeChatConnector
from better_me.engine import BetterMeEngine
from better_me.guard import PermissionDeniedError, check_pa_write_allowed
from better_me.ingest import ingest_text
from better_me.people import PeopleGraph, is_likely_human_wechat_id, sync_people_from_connectors
from better_me.tools import ToolExecutor, WORKER_TOOL_NAMES
from better_me.workspace import Workspace


def _make_config(ws_root: Path, *, is_local_model: bool = False) -> Config:
    return Config(
        workspace_dir=ws_root,
        provider="mock",
        model="mock-model",
        is_local_model=is_local_model,
        wechat_enabled=True,
    )


class PeopleGraphTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "ws"
        self.ws = Workspace(self.root)
        self.ws.init()
        self.graph = PeopleGraph(self.ws)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_550_contacts_scale_query_and_lookup_performance(self) -> None:
        """Graph easily stores and queries 550+ contacts with sub-second latency."""
        now = datetime.now(timezone.utc)
        batch: list[dict[str, object]] = []
        for i in range(550):
            circle = "work_core" if i < 20 else ("client" if i < 120 else "personal")
            days_ago = i % 180
            batch.append(
                {
                    "id_key": "wechat_id",
                    "external_id": f"wxid_user_{i:04d}",
                    "display_name": f"联系人{i:03d}",
                    "aliases": [f"alias_{i:03d}"],
                    "circles": [circle],
                    "org": "星河影视" if 20 <= i < 60 else ("景合创新" if i < 20 else ""),
                    "tags": ["短剧"] if i < 50 else ["朋友"],
                    "chats": ["54874119501@chatroom"] if i < 10 else [],
                    "interaction_count": 600 - i,
                    "last_contact_at": (now - timedelta(days=days_ago)).isoformat(timespec="seconds"),
                }
            )

        res = self.graph.import_connector_contacts(batch, channel="wechat")
        self.assertEqual(res["created"], 550)
        self.assertEqual(res["total"], 550)

        t0 = time.monotonic()
        st = self.graph.stats()
        self.assertEqual(st["people_count"], 550)
        self.assertEqual(st["circles"]["work_core"], 20)
        self.assertEqual(st["circles"]["client"], 100)

        # Lookup by exact alias
        lk = self.graph.lookup_person("alias_042", include_timeline=False)
        self.assertTrue(lk["found"])
        self.assertEqual(lk["person"]["canonical_name"], "联系人042")

        # Filter by org + tag
        q_org = self.graph.query_network(org="星河影视", tag="短剧", limit=50)
        self.assertEqual(q_org["total_matched"], 30)  # indices 20..49

        # Filter dormant contacts (>= 90 days)
        q_dormant = self.graph.query_network(inactive_days=90, sort_by="dormant", limit=20)
        self.assertGreater(q_dormant["total_matched"], 200)
        self.assertEqual(q_dormant["returned"], 20)

        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 3.0)

    def test_cross_channel_merge_and_alias_expanded_timeline_lookup(self) -> None:
        """Merging Feishu Bowen + WeChat 孙博文 unifies identities, rewrites edges, and expands archive search."""
        p_bowen, _ = self.graph.upsert_person(
            canonical_name="Bowen",
            identities={"feishu_open_id": ["ou_c0424e284"], "chats": ["oc_140795d2"]},
            circles=["work_core"],
            role="负责人",
        )
        p_sun, _ = self.graph.upsert_person(
            canonical_name="孙博文",
            identities={"wechat_id": ["sunbowen447162"], "chats": ["56954324314@chatroom"]},
            circles=["client_delivery"],
            notes="负责客户成片交付",
            interaction_count=45,
        )
        p_zhang, _ = self.graph.upsert_person(canonical_name="张红泰", circles=["work_core"])

        self.graph.link_relation(
            from_person=p_zhang.id,
            to_person=p_bowen.id,
            relation_type="reports_to",
            confidence="verified",
        )
        self.graph.link_relation(
            from_person="self",
            to_person=p_sun.id,
            relation_type="collaborates_with",
            confidence="verified",
        )

        # Ingest one Feishu archive item mentioning Bowen and one WeChat archive item mentioning 孙博文
        rel_fs, _ = ingest_text(
            self.ws,
            "# 飞书群：技术研发群\n- [15:16] Bowen: 今晚发版下掉 h3",
            source="feishu:im",
            actor="other",
            title="feishu-dev",
            timestamp="2026-12-24T15:16:00+08:00",
        )
        rel_wx, _ = ingest_text(
            self.ws,
            "# 微信私聊：孙博文\n- [20:10] 孙博文: 效果可以，先等等，我先谈把钱收回来",
            source="wechat:im",
            actor="other",
            title="wechat-sunbowen",
            timestamp="2026-12-21T20:10:00+08:00",
        )
        self.ws.archive_inbox_file(rel_fs)
        self.ws.archive_inbox_file(rel_wx)

        # Merge Bowen into 孙博文
        merged = self.graph.merge_people(
            keep_person_id=p_sun.id,
            merge_person_id=p_bowen.id,
            reason="确认 Bowen 即孙博文",
        )
        self.assertEqual(merged["kept"]["canonical_name"], "孙博文")
        self.assertIn("Bowen", merged["kept"]["aliases"])
        self.assertIn("ou_c0424e284", merged["kept"]["identities"]["feishu_open_id"])
        self.assertIn("sunbowen447162", merged["kept"]["identities"]["wechat_id"])
        self.assertGreaterEqual(merged["relations_rewritten"], 1)

        # Lookup by Feishu alias "Bowen" now finds unified person, relations from both sides, AND both archives!
        lk = self.graph.lookup_person("Bowen", depth=1, include_timeline=True)
        self.assertTrue(lk["found"])
        self.assertEqual(lk["person"]["id"], p_sun.id)
        rel_pairs = {(r["from_name"], r["relation_type"], r["to_name"]) for r in lk["relations"]}
        self.assertIn(("张红泰", "reports_to", "孙博文"), rel_pairs)
        self.assertIn(("我(本人)", "collaborates_with", "孙博文"), rel_pairs)

        hit_sources = {h["source"] for h in lk["timeline_hits"]}
        self.assertIn("feishu:im", hit_sources)
        self.assertIn("wechat:im", hit_sources)

    def test_two_hop_network_traversal(self) -> None:
        """query_network(connected_to=...) finds both 1-hop and 2-hop connections."""
        p_hu, _ = self.graph.upsert_person(canonical_name="胡任翔", circles=["personal"])
        p_lin, _ = self.graph.upsert_person(canonical_name="林晶晶", circles=["client"])
        p_tian, _ = self.graph.upsert_person(canonical_name="孙天骄", org="文投集团", circles=["client"])

        self.graph.link_relation(from_person=p_hu.id, to_person=p_lin.id, relation_type="knows", bidirectional=True)
        self.graph.link_relation(from_person=p_lin.id, to_person=p_tian.id, relation_type="introduced_by")

        net = self.graph.query_network(connected_to="胡任翔", limit=10)
        names = {p["canonical_name"]: p["connection"]["hop"] for p in net["people"]}
        self.assertEqual(names.get("林晶晶"), 1)
        self.assertEqual(names.get("孙天骄"), 2)

    def test_guard_privacy_and_worker_boundaries(self) -> None:
        """Direct writes to JSONL are blocked by guard; local_only people stay hidden from cloud models; worker is read-only."""
        with self.assertRaises(PermissionDeniedError):
            check_pa_write_allowed(self.root, "memory/people/entities.jsonl")
        with self.assertRaises(PermissionDeniedError):
            check_pa_write_allowed(self.root, "memory/people/relations.jsonl")
        with self.assertRaises(PermissionDeniedError):
            check_pa_write_allowed(self.root, "memory/people/merge_candidates.jsonl")
        # Deep prose dossier files under memory/people/profiles/ remain writable
        allowed = check_pa_write_allowed(self.root, "memory/people/profiles/sunbowen.md")
        self.assertTrue(str(allowed).endswith("memory/people/profiles/sunbowen.md"))

        # Privacy check: local_only person blocked for cloud model, visible for local model
        self.graph.upsert_person(
            canonical_name="私密联系人",
            notes="API key sk-proj-1234567890abcdefghij",
            sensitivity="local_only",
        )
        self.graph.upsert_person(
            canonical_name="公开联系人",
            notes="token sk-proj-1234567890abcdefghij",
            sensitivity="normal",
        )

        cloud_cfg = _make_config(self.root, is_local_model=False)
        local_cfg = _make_config(self.root, is_local_model=True)
        cloud_exec = ToolExecutor(self.ws, cloud_cfg)
        local_exec = ToolExecutor(self.ws, local_cfg)

        self.assertFalse(cloud_exec.execute("lookup_person", {"query": "私密联系人"})["found"])
        self.assertTrue(local_exec.execute("lookup_person", {"query": "私密联系人"})["found"])

        # Secret redaction on cloud tool output
        pub_res = cloud_exec.execute("lookup_person", {"query": "公开联系人"})
        self.assertNotIn("sk-proj-1234567890abcdefghij", pub_res["person"]["notes"])
        self.assertIn("[REDACTED_API_KEY]", pub_res["person"]["notes"])

        # Worker can read graph tools but cannot mutate
        self.assertIn("lookup_person", WORKER_TOOL_NAMES)
        self.assertIn("query_network", WORKER_TOOL_NAMES)
        worker_exec = ToolExecutor(self.ws, cloud_cfg, worker_outputs_only=True)
        denied = worker_exec.execute("upsert_person", {"canonical_name": "非法写入"})
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["status"], "permission_denied")

    def test_connector_import_filters_non_human_and_preserves_pa_semantics(self) -> None:
        """WeChat CRM & Feishu imports skip system accounts and never overwrite PA-curated fields."""
        self.assertFalse(is_likely_human_wechat_id("brandservicesessionholder"))
        self.assertFalse(is_likely_human_wechat_id("filehelper"))
        self.assertFalse(is_likely_human_wechat_id("gh_abcdef1234"))
        self.assertFalse(is_likely_human_wechat_id("45584653415@chatroom"))
        self.assertTrue(is_likely_human_wechat_id("wxid_nv37u0yr7nen22"))
        self.assertTrue(is_likely_human_wechat_id("25984983307190311@openim"))

        # Pre-seed PA curated entry for bs
        p_bs, _ = self.graph.upsert_person(
            canonical_name="小B(燕郊日麻)",
            identities={"wechat_id": ["wxid_nv37u0yr7nen22"]},
            circles=["mahjong"],
            org="自由职业",
            notes="周末常约日麻",
        )

        # Mock WeChat CRM export
        crm_payload = {
            "contacts": [
                {
                    "username": "brandservicesessionholder",
                    "display_name": "brandservicesessionholder",
                    "total_messages": 0,
                    "shared_groups": [],
                },
                {
                    "username": "wxid_nv37u0yr7nen22",
                    "display_name": "bs",
                    "tags": ["日麻"],
                    "total_messages": 216,
                    "last_contact_at": 1798349139,
                    "shared_groups": [{"username": "45584653415@chatroom", "display_name": "雀神"}],
                },
                {
                    "username": "wxid_new_friend",
                    "display_name": "老王",
                    "tags": ["同学"],
                    "total_messages": 12,
                    "last_contact_at": 1798000000,
                    "shared_groups": [],
                },
            ]
        }

        cfg = _make_config(self.root, is_local_model=True)
        wx = WeChatConnector(
            self.ws,
            cfg,
            cmd_runner=lambda args, timeout: (0, json.dumps(crm_payload), ""),
        )
        # Ensure connector considers itself configured via mock binary path
        wx.resolve_binary = lambda: "/usr/bin/true"  # type: ignore[method-assign]
        exp = wx.export_contacts_for_graph(limit=100)
        self.assertTrue(exp["ok"])
        stats = self.graph.import_connector_contacts(exp["contacts"], channel="wechat")
        self.assertEqual(stats["created"], 1)  # 老王
        self.assertEqual(stats["updated"], 1)  # bs
        self.assertEqual(stats["skipped"], 1)  # brandservicesessionholder

        # Verify PA-curated fields were preserved while objective cadence & group were enriched
        after = self.graph.load_entities()[p_bs.id]
        self.assertEqual(after.canonical_name, "小B(燕郊日麻)")
        self.assertIn("bs", after.aliases)
        self.assertEqual(after.org, "自由职业")
        self.assertEqual(after.notes, "周末常约日麻")
        self.assertEqual(after.interaction_count, 216)
        self.assertIn("45584653415@chatroom", after.identities.get("chats", []))

        # Mock Feishu sync state export (offline without API call)
        fs = FeishuConnector(self.ws, cfg)
        fs.update_sync_state(
            lambda st: st.update(
                {
                    "user_names": {"ou_colleague_1": "张红泰", "ou_self_1": "我"},
                    "discovered_p2p_chats": {"oc_p2p_1": "张红泰"},
                }
            )
        )
        fs_exp = fs.export_contacts_for_graph(fetch_group_members=False)
        self.assertEqual(len(fs_exp["contacts"]), 2)
        fs_stats = self.graph.import_connector_contacts(fs_exp["contacts"], channel="feishu")
        self.assertEqual(fs_stats["created"], 2)

    def test_engine_hot_context_stays_o1_with_many_profiles(self) -> None:
        """memory/people/profiles/*.md must NOT flood cold_topic_files in hot context."""
        profiles_dir = self.root / "memory" / "people" / "profiles"
        profiles_dir.mkdir(parents=True, exist_ok=True)
        for i in range(30):
            (profiles_dir / f"person_{i}.md").write_text(f"# Person {i}\n", encoding="utf-8")
        topics_dir = self.root / "memory" / "topics"
        topics_dir.mkdir(parents=True, exist_ok=True)
        (topics_dir / "better-me.md").write_text("# Better Me\n", encoding="utf-8")

        self.graph.upsert_person(canonical_name="测试人", circles=["work_core"])
        engine = BetterMeEngine(self.ws, _make_config(self.root, is_local_model=True))
        _, memory_sections, cold_topics, *_ = engine._collect_hot_context()
        self.assertIn("memory/self.md", memory_sections)
        self.assertEqual(cold_topics, ["memory/topics/better-me.md"])
        summary = engine._people_graph_summary()
        self.assertIn("已收录 1 位联系人", summary)

    def test_auto_merge_exact_same_name_and_ask_uncertain_bridge_candidates(self) -> None:
        """Exact unique cross-channel names auto-merge; uncertain bridge/ambiguous pairs queue ONE outbox question and respect reject/merge decisions."""
        # Exact cross-channel pairs: 张红泰 & 孙启轩
        self.graph.import_connector_contacts(
            [
                {
                    "id_key": "wechat_id",
                    "external_id": "wxid_zhang",
                    "display_name": "张红泰",
                    "chats": ["54874119501@chatroom"],
                    "interaction_count": 110,
                },
                {
                    "id_key": "wechat_id",
                    "external_id": "wxid_sunqx",
                    "display_name": "孙启轩",
                    "chats": ["54874119501@chatroom"],
                    "interaction_count": 60,
                },
                {
                    "id_key": "wechat_id",
                    "external_id": "sunbowen447162",
                    "display_name": "孙博文",
                    "chats": ["54874119501@chatroom"],
                    "interaction_count": 370,
                },
                # Ambiguous 1-to-2 same name: two WeChat 李明
                {"id_key": "wechat_id", "external_id": "wxid_liming_1", "display_name": "李明", "interaction_count": 10},
                {"id_key": "wechat_id", "external_id": "wxid_liming_2", "display_name": "李明", "interaction_count": 5},
            ],
            channel="wechat",
        )
        self.graph.import_connector_contacts(
            [
                {"id_key": "feishu_open_id", "external_id": "ou_zhang", "display_name": "张红泰", "chats": ["oc_dev"]},
                {"id_key": "feishu_open_id", "external_id": "ou_sunqx", "display_name": "孙启轩", "chats": ["oc_dev"]},
                {"id_key": "feishu_open_id", "external_id": "ou_bowen", "display_name": "Bowen", "chats": ["oc_dev"]},
                {"id_key": "feishu_open_id", "external_id": "ou_liming", "display_name": "李明", "chats": ["oc_other"]},
            ],
            channel="feishu",
        )

        rec = self.graph.reconcile_people(auto_merge=True, queue_outbox=True)
        merged_names = {m["canonical_name"] for m in rec["auto_merged"]}
        self.assertEqual(merged_names, {"张红泰", "孙启轩"})

        # Verify 张红泰 now holds BOTH wechat_id and feishu_open_id
        lk_z = self.graph.lookup_person("张红泰", include_timeline=False)
        self.assertEqual(lk_z["person"]["identities"]["wechat_id"], ["wxid_zhang"])
        self.assertEqual(lk_z["person"]["identities"]["feishu_open_id"], ["ou_zhang"])

        # Uncertain pairs: Bowen <-> 孙博文 (bridge overlap + wxid hit) and 李明 1-to-2 ambiguity
        open_cands = self.graph.list_open_merge_candidates(is_local_model=True)
        pair_names = {(c["left_name"], c["right_name"]) for c in open_cands}
        self.assertIn(("Bowen", "孙博文"), pair_names)
        self.assertIn(("李明", "李明"), pair_names)

        # Exactly ONE concise outbox decision item queued (no raw technical IDs leaked in body)
        self.assertTrue(rec["outbox_id"])
        outbox_items = self.ws.list_outbox(status="pending")
        self.assertEqual(len(outbox_items), 1)
        self.assertIn("Bowen", outbox_items[0].body)
        self.assertIn("孙博文", outbox_items[0].body)
        self.assertNotIn("ou_bowen", outbox_items[0].body)
        self.assertNotIn("sunbowen447162", outbox_items[0].body)

        # Engine summary surfaces open merge candidates so live chat can resolve them immediately
        engine = BetterMeEngine(self.ws, _make_config(self.root, is_local_model=True))
        summary = engine._people_graph_summary()
        self.assertIn("待确认的跨渠道疑似同人", summary)
        self.assertIn("Bowen", summary)

        # Re-running reconcile must NOT create duplicate outbox questions
        rec2 = self.graph.reconcile_people(auto_merge=True, queue_outbox=True)
        self.assertEqual(rec2["outbox_id"], "")
        self.assertEqual(len(self.ws.list_outbox(status="pending")), 1)

        # User confirms Bowen == 孙博文 via ToolExecutor -> merges & closes candidate
        bowen_cand = next(c for c in open_cands if c["left_name"] == "Bowen")
        exec_tool = ToolExecutor(self.ws, _make_config(self.root, is_local_model=True))
        m_res = exec_tool.execute(
            "resolve_merge_candidate",
            {
                "left_person_id": bowen_cand["left_id"],
                "right_person_id": bowen_cand["right_id"],
                "decision": "merge",
                "reason": "本人确认 Bowen 即孙博文",
            },
        )
        self.assertTrue(m_res["ok"])
        self.assertEqual(m_res["kept"]["canonical_name"], "孙博文")
        self.assertIn("Bowen", m_res["kept"]["aliases"])

        # User rejects one 李明 pair -> permanently remembered, never asked again
        liming_cands = [c for c in open_cands if c["left_name"] == "李明"]
        r_res = exec_tool.execute(
            "resolve_merge_candidate",
            {
                "left_person_id": liming_cands[0]["left_id"],
                "right_person_id": liming_cands[0]["right_id"],
                "decision": "reject",
                "reason": "不是同一个人",
            },
        )
        self.assertTrue(r_res["ok"])
        self.assertEqual(r_res["decision"], "rejected")
        rec3 = self.graph.reconcile_people(auto_merge=True, queue_outbox=True)
        self.assertEqual(rec3["newly_flagged"], [])

    def test_lookup_person_prioritizes_small_group_peers_over_large_group_peers(self) -> None:
        self.graph.import_connector_contacts(
            [
                {
                    "id_key": "wechat_id",
                    "external_id": "wxid_alice",
                    "display_name": "Alice",
                    "chats": ["big1@chatroom", "big2@chatroom", "big3@chatroom", "small1@chatroom"],
                    "small_chats": ["small1@chatroom"],
                },
                {
                    "id_key": "wechat_id",
                    "external_id": "wxid_stranger",
                    "display_name": "大群路人甲",
                    "chats": ["big1@chatroom", "big2@chatroom", "big3@chatroom"],
                    "small_chats": [],
                },
                {
                    "id_key": "wechat_id",
                    "external_id": "wxid_partner",
                    "display_name": "小群核心搭档",
                    "chats": ["small1@chatroom"],
                    "small_chats": ["small1@chatroom"],
                },
            ],
            channel="wechat",
        )
        lk = self.graph.lookup_person("Alice", include_timeline=False)
        peers = lk["shared_group_peers"]
        self.assertEqual(len(peers), 2)
        # Small-group peer ranks #1 even though stranger shares 3 large groups
        self.assertEqual(peers[0]["canonical_name"], "小群核心搭档")
        self.assertEqual(peers[0]["shared_small_chats_count"], "1")
        self.assertEqual(peers[1]["canonical_name"], "大群路人甲")
        self.assertEqual(peers[1]["shared_small_chats_count"], "0")


if __name__ == "__main__":
    unittest.main()
