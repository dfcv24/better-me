"""Command-line interface for Better Me."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from better_me.config import Config
from better_me.connectors.feishu import FeishuConnector
from better_me.connectors.wechat import WeChatConnector
from better_me.engine import BetterMeEngine
from better_me.ingest import ingest_file, ingest_text, record_user_feedback
from better_me.llm import create_llm_client
from better_me.people import PeopleGraph, sync_people_from_connectors
from better_me.relay import serve_feishu_relay
from better_me.replay import run_chronological_replay
from better_me.scheduler import deliver_due_outbox, run_daemon
from better_me.service import (
    DEFAULT_APP_BUNDLE,
    install_app_service,
    install_services,
    read_service_logs,
    restart_services,
    services_status,
    start_services,
    stop_services,
    uninstall_services,
)
from better_me.workspace import Workspace


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="better-me",
        description="Better Me — minimalist, local-first cognitive extension.",
    )
    parser.add_argument("--workspace", help="Override workspace directory path.")
    parser.add_argument("--env-file", help="Path to .env file (default: ./.env).")
    parser.add_argument("--provider", help="Override LLM provider (openai_compat|anthropic|gemini|mock).")
    parser.add_argument("--model", help="Override LLM model name.")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="Initialize workspace directories, starter docs, and Git repo.")

    p_ing = sub.add_parser("ingest", help="Ingest text or file into workspace/inbox/.")
    p_ing.add_argument("--text", help="Inline text content to ingest.")
    p_ing.add_argument("--file", help="Path to .md/.txt/.json/.jsonl file to ingest.")
    p_ing.add_argument("--source", default="manual", help="Source label (e.g. alldayrec, screenpipe, feishu, manual).")
    p_ing.add_argument("--actor", default="user", choices=["user", "other", "system"])
    p_ing.add_argument("--sensitivity", default="normal", choices=["normal", "private", "local_only"])
    p_ing.add_argument("--title", default="", help="Optional short title.")
    p_ing.add_argument("--timestamp", help="Optional ISO-8601 timestamp.")

    p_wake = sub.add_parser("wake", help="Run one autonomous wakeup cycle.")
    p_wake.add_argument("--trigger", default="manual", help="Trigger label.")
    p_wake.add_argument("--note", default="", help="Optional extra note for this wakeup.")
    p_wake.add_argument("--time", help="Override current ISO-8601 time (useful for testing).")
    p_wake.add_argument(
        "--if-needed",
        action="store_true",
        help="Skip with 0 tokens if inbox/ and undigested chat are both empty; otherwise drain all pending batches.",
    )

    p_chat = sub.add_parser("chat", help="Chat interactively with Better Me (one-shot or REPL).")
    p_chat.add_argument("message", nargs="?", help="Message to send (omit to start interactive REPL).")

    p_out = sub.add_parser("outbox", help="Inspect or deliver due outbox items.")
    p_out.add_argument("--all", action="store_true", help="Include resolved/dismissed items.")
    p_out.add_argument("--deliver", action="store_true", help="Deliver currently due pending items now.")
    p_out.add_argument("--macos-notify", action="store_true", help="Send macOS native notifications on delivery.")

    p_fb = sub.add_parser("feedback", help="Record human feedback on an outbox item and feed it back.")
    p_fb.add_argument("item_id", help="Outbox item ID.")
    p_fb.add_argument("--action", required=True, choices=["accept", "done", "reply", "edit", "dismiss", "defer"])
    p_fb.add_argument("--note", default="", help="Optional explanation or offline outcome.")

    sub.add_parser("status", help="Show workspace status summary.")

    p_oc = sub.add_parser("outcomes", help="Inspect real-world shadow prediction checks & missed-alert scorecard.")
    p_oc.add_argument("--limit", type=int, default=20, help="Max recent outcome records to display (default 20).")

    p_diff = sub.add_parser("diff", help="Show Git diff for a workspace snapshot commit.")
    p_diff.add_argument("commit", nargs="?", default="HEAD", help="Commit hash (default: HEAD).")

    p_rb = sub.add_parser("rollback", help="Restore workspace state to a prior Git commit.")
    p_rb.add_argument("commit", help="Target commit hash.")

    p_rep = sub.add_parser("replay", help="Run chronological local replay evaluation on a JSONL dataset.")
    p_rep.add_argument("dataset", help="Path to chronological JSONL file.")

    p_exp = sub.add_parser("export-bundle", help="Export workspace memories & safe state to a portable .bm-bundle ZIP.")
    p_exp.add_argument("dest", help="Output .bm-bundle file path.")
    p_exp.add_argument("--no-state", action="store_true", help="Exclude OAuth/identity .state files.")

    p_imp = sub.add_parser("import-bundle", help="Safely import a .bm-bundle migration ZIP into workspace.")
    p_imp.add_argument("bundle", help="Path to .bm-bundle ZIP file.")

    p_dae = sub.add_parser("daemon", help="Start foreground heartbeat, real-time Feishu DM chat & outbox daemon.")
    p_dae.add_argument("--wake-every-min", type=int, default=60)
    p_dae.add_argument("--poll-sec", type=int, default=3)
    p_dae.add_argument("--macos-notify", action="store_true")

    p_brn = sub.add_parser("brain", help="Run Better Me Brain (daemon + Protocol v1 Edge API) or manage paired Edge devices.")
    p_brn.add_argument("--host", default=None, help="Brain API bind host (default from BETTER_ME_BRAIN_HOST or 127.0.0.1).")
    p_brn.add_argument("--port", type=int, default=None, help="Brain API bind port (default from BETTER_ME_BRAIN_PORT or 8790).")
    p_brn.add_argument("--wake-every-min", type=int, default=60)
    p_brn.add_argument("--poll-sec", type=int, default=3)
    brn_sub = p_brn.add_subparsers(dest="brain_cmd", required=False)
    p_brn_srv = brn_sub.add_parser("serve", help="Start Better Me Brain foreground service.")
    p_brn_srv.add_argument("--host", default=argparse.SUPPRESS)
    p_brn_srv.add_argument("--port", type=int, default=argparse.SUPPRESS)
    p_brn_srv.add_argument("--wake-every-min", type=int, default=argparse.SUPPRESS)
    p_brn_srv.add_argument("--poll-sec", type=int, default=argparse.SUPPRESS)
    p_brn_pair = brn_sub.add_parser("pair", help="Generate a 5-minute one-time pairing code for a new Edge device.")
    p_brn_pair.add_argument("--ttl", type=int, default=300, help="Pairing code TTL in seconds (default 300).")
    p_brn_pair.add_argument("--url", default="", help="Optional reachable Brain URL to embed in bm://pair?... URI.")
    brn_sub.add_parser("devices", help="List paired Edge devices and their last heartbeat times.")
    p_brn_rev = brn_sub.add_parser("revoke", help="Revoke a paired Edge device token by device_id.")
    p_brn_rev.add_argument("device_id", help="Target device_id to revoke.")

    p_rly = sub.add_parser("relay", help="Start stateless Feishu Relay gateway (OAuth broker + single WS router).")
    p_rly.add_argument("--host", default="0.0.0.0", help="Bind host (default 0.0.0.0 for LAN access).")
    p_rly.add_argument("--port", type=int, default=8780, help="Bind port (default 8780).")
    p_rly.add_argument("--no-ws", action="store_true", help="Disable Feishu WebSocket listener (OAuth/DM proxy only).")

    p_svc = sub.add_parser("service", help="Manage OS-level background services (macOS launchd / Linux systemd --user).")
    svc_sub = p_svc.add_subparsers(dest="service_cmd", required=True)
    p_svc_inst = svc_sub.add_parser("install", help="Install & start OS-level Better Me background services.")
    p_svc_inst.add_argument("target", nargs="?", default="all", choices=["all", "app", "brain", "daemon", "relay"])
    p_svc_inst.add_argument("--app", action="store_true", help="Host via native Better Me.app menu bar bundle (macOS only).")
    p_svc_inst.add_argument("--app-bundle", default=str(DEFAULT_APP_BUNDLE), help="Path to Better Me.app bundle.")
    p_svc_inst.add_argument("--with-relay", action="store_true", default=None, help="Also install local Feishu relay service.")
    p_svc_inst.add_argument("--no-relay", action="store_true", help="Skip installing local Feishu relay service.")
    p_svc_inst.add_argument("--relay-host", default="0.0.0.0")
    p_svc_inst.add_argument("--relay-port", type=int, default=8780)
    p_svc_inst.add_argument("--brain-host", default=None)
    p_svc_inst.add_argument("--brain-port", type=int, default=None)
    p_svc_inst.add_argument("--wake-every-min", type=int, default=60)
    p_svc_inst.add_argument("--poll-sec", type=int, default=3)
    p_svc_inst.add_argument("--no-macos-notify", action="store_true")

    for act in ("start", "stop", "restart", "uninstall"):
        p_act = svc_sub.add_parser(act, help=f"{act.capitalize()} managed Better Me background service(s).")
        p_act.add_argument("target", nargs="?", default="all", choices=["all", "app", "brain", "daemon", "relay"])

    p_svc_st = svc_sub.add_parser("status", help="Show status and PIDs of managed Better Me services.")
    p_svc_st.add_argument("target", nargs="?", default="all", choices=["all", "app", "brain", "daemon", "relay"])
    p_svc_st.add_argument("--json", action="store_true", dest="as_json")

    p_svc_log = svc_sub.add_parser("logs", help="Show recent unified log output for managed services.")
    p_svc_log.add_argument("target", nargs="?", default="all", choices=["all", "app", "brain", "daemon", "relay"])
    p_svc_log.add_argument("--lines", type=int, default=40)

    p_fs = sub.add_parser("feishu", help="Feishu connector commands (status, auth, auth-url, sync, notify-test, minutes).")
    fs_sub = p_fs.add_subparsers(dest="feishu_cmd", required=True)
    fs_sub.add_parser("status", help="Show Feishu authorization and sync status.")
    p_fs_auth = fs_sub.add_parser("auth", help="Run one-shot browser OAuth login with temporary local callback server.")
    p_fs_auth.add_argument("--timeout", type=int, default=180, help="Seconds to wait for OAuth callback (default 180).")
    p_fs_auth.add_argument("--no-browser", action="store_true", help="Print URL without opening browser automatically.")
    fs_sub.add_parser("auth-url", help="Print the Feishu OAuth authorization URL.")
    p_fs_sync = fs_sub.add_parser("sync", help="Incrementally sync Feishu chats, calendar, docs, and bot replies into inbox/.")
    p_fs_sync.add_argument("--hours", type=int, help="Override lookback hours for initial sync.")
    p_fs_sync.add_argument("--no-chats", action="store_true")
    p_fs_sync.add_argument("--no-p2p", action="store_true")
    p_fs_sync.add_argument("--no-calendar", action="store_true")
    p_fs_sync.add_argument("--no-docs", action="store_true")
    p_fs_sync.add_argument("--no-wiki", action="store_true")
    p_fs_sync.add_argument("--no-bot-dm", action="store_true")
    fs_sub.add_parser("notify-test", help="Send a test DM from the Better Me bot to your Feishu.")
    p_fs_min = fs_sub.add_parser("minutes", help="Fetch a specific Feishu Minutes transcript into inbox/.")
    p_fs_min.add_argument("minute_token", help="Feishu minute_token from the Minutes URL.")
    p_fs_boot = fs_sub.add_parser("bootstrap", help="One-time historical backfill of past N days from Feishu into inbox/.")
    p_fs_boot.add_argument("--days", type=int, default=30, help="Days of Feishu history to backfill (default 30).")
    p_fs_boot.add_argument("--wake", action="store_true", help="Automatically wake Better Me after backfill.")

    p_wx = sub.add_parser("wechat", help="Read-only local WeChat connector commands (status, setup, sync, bootstrap).")
    wx_sub = p_wx.add_subparsers(dest="wechat_cmd", required=True)
    wx_sub.add_parser("status", help="Show local WeChat (chatvault-mcp) readiness and sync status.")
    p_wx_setup = wx_sub.add_parser("setup", help="One-click no-SIP local WeChat read-only setup (install -> keys -> sync).")
    p_wx_setup.add_argument("--no-install", action="store_true", help="Do not auto-install chatvault-mcp via uv.")
    p_wx_setup.add_argument("--timeout", type=int, default=180, help="Seconds to wait for shadow login confirmation (default 180).")
    p_wx_sync = wx_sub.add_parser("sync", help="Incrementally sync local WeChat messages into inbox/.")
    p_wx_sync.add_argument("--hours", type=int, help="Override lookback hours for initial sync.")
    p_wx_sync.add_argument("--no-sync-db", action="store_true", help="Skip running `chatvault-mcp sync --core-only` first.")
    p_wx_boot = wx_sub.add_parser("bootstrap", help="One-time historical backfill of past N days from local WeChat into inbox/.")
    p_wx_boot.add_argument("--days", type=int, default=30, help="Days of WeChat history to backfill (default 30).")
    p_wx_boot.add_argument("--wake", action="store_true", help="Automatically wake Better Me after backfill.")

    p_llm = sub.add_parser("llm", help="LLM diagnostics (connectivity test).")
    llm_sub = p_llm.add_subparsers(dest="llm_cmd", required=True)
    p_llm_test = llm_sub.add_parser("test", help="Send a minimal ping to verify LLM provider/model/key connectivity.")
    p_llm_test.add_argument("--base-url", help="Override base URL for this test.")
    p_llm_test.add_argument("--thinking", help="Override thinking mode (enabled|disabled).")
    p_llm_test.add_argument("--reasoning-effort", help="Override reasoning effort (low|medium|high).")
    p_llm_test.add_argument("--local", action="store_true", help="Treat as local model (allow empty API key).")

    p_ppl = sub.add_parser("people", help="Scalable local People & Relationship Graph (500–50,000+ contacts).")
    ppl_sub = p_ppl.add_subparsers(dest="people_cmd", required=True)
    p_ppl_sync = ppl_sub.add_parser("sync", help="Auto-import contacts from local WeChat & Feishu (zero LLM tokens).")
    p_ppl_sync.add_argument("--wechat-only", action="store_true")
    p_ppl_sync.add_argument("--feishu-only", action="store_true")
    p_ppl_sync.add_argument("--limit", type=int, default=2000, help="Max contacts to export from WeChat CRM (default 2000).")
    p_ppl_sync.add_argument("--min-messages", type=int, default=0, help="Minimum direct messages for WeChat import (default 0).")
    p_ppl_sync.add_argument("--no-feishu-members", action="store_true", help="Skip fetching Feishu group member lists via API.")
    p_ppl_sync.add_argument("--no-auto-merge", action="store_true", help="Disable auto-merging unique exact same-name cross-channel pairs.")
    p_ppl_sync.add_argument("--no-ask", action="store_true", help="Do not queue uncertain merge candidates into outbox/ for user confirmation.")

    p_ppl_rec = ppl_sub.add_parser("reconcile", help="Run cross-channel auto-merge & flag uncertain duplicates for user confirmation.")
    p_ppl_rec.add_argument("--no-auto-merge", action="store_true")
    p_ppl_rec.add_argument("--no-ask", action="store_true")

    ppl_sub.add_parser("candidates", help="List open uncertain merge candidates awaiting user confirmation.")

    ppl_sub.add_parser("stats", help="Show People Graph totals, circles, and top active contacts.")

    p_ppl_lk = ppl_sub.add_parser("lookup", help="Lookup one person by name, alias, wxid, or open_id.")
    p_ppl_lk.add_argument("query", help="Person name, alias, person_id, wxid, or open_id.")
    p_ppl_lk.add_argument("--depth", type=int, default=1, choices=[1, 2])
    p_ppl_lk.add_argument("--no-timeline", action="store_true")

    p_ppl_q = ppl_sub.add_parser("query", help="Filter and search the People Graph by circle, org, tag, or dormancy.")
    p_ppl_q.add_argument("--circle", default="")
    p_ppl_q.add_argument("--org", default="")
    p_ppl_q.add_argument("--tag", default="")
    p_ppl_q.add_argument("--connected-to", default="")
    p_ppl_q.add_argument("--query", default="")
    p_ppl_q.add_argument("--inactive-days", type=int, default=0)
    p_ppl_q.add_argument("--sort-by", default="interaction", choices=["interaction", "recent", "dormant", "name"])
    p_ppl_q.add_argument("--limit", type=int, default=20)

    p_ppl_m = ppl_sub.add_parser("merge", help="Merge two duplicate/cross-channel person entities into one.")
    p_ppl_m.add_argument("keep_person_id")
    p_ppl_m.add_argument("merge_person_id")
    p_ppl_m.add_argument("--reason", default="")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    config = Config.load(
        env_file=Path(args.env_file) if args.env_file else None,
        workspace_override=args.workspace,
        provider_override=args.provider,
        model_override=args.model,
    )
    workspace = Workspace(config.workspace_dir)

    if args.command == "init":
        created = workspace.init()
        print(f"Workspace {'initialized' if created else 'ready'} at: {workspace.root}")
        return 0

    if args.command == "ingest":
        workspace.init()
        if args.file:
            results = ingest_file(
                workspace,
                Path(args.file),
                source=args.source if args.source != "manual" else None,
                actor=args.actor,
                sensitivity=args.sensitivity,
                timestamp=args.timestamp,
            )
            for rel, created in results:
                tag = "added" if created else "duplicate_skipped"
                print(f"[{tag}] {rel}")
            return 0
        if args.text is not None:
            content = args.text
        elif not sys.stdin.isatty():
            content = sys.stdin.read()
        else:
            parser.error("Provide --text, --file, or pipe content via stdin.")
            return 2
        rel, created = ingest_text(
            workspace,
            content,
            source=args.source,
            actor=args.actor,
            title=args.title,
            timestamp=args.timestamp,
            sensitivity=args.sensitivity,
        )
        print(f"[{'added' if created else 'duplicate_skipped'}] {rel}")
        return 0

    if args.command == "wake":
        engine = BetterMeEngine(workspace, config)
        if args.if_needed:
            from better_me.scheduler import _drain_pending_digest

            did_wake, _ = _drain_pending_digest(
                workspace,
                engine,
                trigger_inbox=args.trigger,
                trigger_chat=args.trigger,
                non_blocking_lock=False,
            )
            if not did_wake:
                print("Nothing pending in inbox/ or undigested chat; skipped.")
            return 0
        res = engine.wake(trigger=args.trigger, current_time=args.time, extra_instruction=args.note)
        print(f"=== Better Me Wake ({res.trigger}) ===")
        print(f"Steps: {res.steps_used} | Tool calls: {len(res.tool_trace)} | Commit: {res.snapshot.get('commit', '-')}")
        if res.privacy_blocked_inbox:
            print(f"Privacy blocked (local_only): {', '.join(res.privacy_blocked_inbox)}")
        print("\n" + res.summary)
        return 0

    if args.command == "chat":
        engine = BetterMeEngine(workspace, config)
        if args.message:
            res = engine.chat(args.message, channel="cli")
            print(res.reply)
            return 0
        print("Better Me 实时对话（输入 exit/quit 退出）")
        while True:
            try:
                user_line = input("\n你 > ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not user_line or user_line.lower() in ("exit", "quit", "q"):
                break
            res = engine.chat(user_line, channel="cli")
            print(f"\nBetter Me > {res.reply}")
        return 0

    if args.command == "outbox":
        workspace.init()
        if args.deliver:
            delivered = deliver_due_outbox(workspace, config, macos_notify=args.macos_notify)
            print(f"Delivered {len(delivered)} due outbox item(s).")
            for rec in delivered:
                print(f"- [{rec['kind']}] {rec['title']} (id={rec['id']})")
            return 0
        items = workspace.list_outbox() if args.all else [
            it for it in workspace.list_outbox() if it.status in ("pending", "delivered")
        ]
        if not items:
            print("(outbox empty)")
            return 0
        for it in items:
            mode_str = f" | {it.delivery_mode}" if it.delivery_mode != "push" else ""
            print(f"[{it.status} | {it.kind}{mode_str} | {it.urgency}] {it.id} — {it.title}")
            if it.deliver_after:
                print(f"  deliver_after: {it.deliver_after}")
            print("  " + it.body.replace("\n", "\n  "))
            print()
        return 0

    if args.command == "feedback":
        workspace.init()
        res = record_user_feedback(workspace, args.item_id, action=args.action, note=args.note)
        print(f"Recorded feedback '{args.action}' on {args.item_id}. Feedback note ingested: {res['inbox_path']}")
        return 0

    if args.command == "status":
        workspace.init()
        digest_st = workspace.get_digest_status()
        q_total = int(digest_st.get("total_remaining") or 0)
        q_rt = int(digest_st.get("realtime_remaining") or 0)
        q_bs = int(digest_st.get("bootstrap_remaining") or 0)
        bs_info = dict(digest_st.get("bootstrap") or {})
        outputs = workspace.list_files("outputs")
        pending_outbox = workspace.list_outbox(status="pending")
        push_pending = [it for it in pending_outbox if it.delivery_mode != "on_next_chat"]
        pocket_pending = [it for it in pending_outbox if it.delivery_mode == "on_next_chat"]
        outcomes_stat = workspace.summarize_outcomes()
        tok = workspace.summarize_token_usage()
        commits = workspace.recent_commits(limit=5)

        def _fmt_tok(n: int) -> str:
            if n >= 1_000_000:
                return f"{n / 1_000_000:.2f}M"
            if n >= 1_000:
                return f"{n / 1_000:.1f}k"
            return str(n)

        t_day = tok["today"]
        t_7d = tok["last_7d"]
        t_all = tok["total"]
        inbox_line = f"{q_total} pending item(s)"
        if q_total > 0:
            inbox_line += f" (realtime {q_rt}, bootstrap {q_bs})"
        if bs_info.get("active") and int(bs_info.get("initial_total") or 0) > 0:
            inbox_line += f" | bootstrap progress {bs_info.get('digested', 0)}/{bs_info.get('initial_total', 0)}"
        if digest_st.get("paused"):
            inbox_line += f" | PAUSED: {digest_st.get('paused_reason') or digest_st.get('paused_code')}"
        print(f"Workspace : {workspace.root}")
        print(f"Model     : {config.provider} / {config.model} (local={config.is_local_model})")
        print(f"Inbox     : {inbox_line}")
        print(f"Outputs   : {len(outputs)} artifact(s)")
        print(f"Outbox    : {len(push_pending)} push pending | {len(pocket_pending)} pocket (on_next_chat)")
        voice_cnt = int((outcomes_stat.get("by_kind") or {}).get("voice_check", 0))
        voice_suffix = f" | voice_check {voice_cnt}" if voice_cnt else ""
        print(
            f"Outcomes  : {outcomes_stat['total']} total "
            f"(hit {outcomes_stat['hit']} / partial {outcomes_stat['partial']} / miss {outcomes_stat['miss']} / missed_alert {outcomes_stat['missed_alert']}{voice_suffix})"
        )
        print(
            f"Tokens    : today {_fmt_tok(t_day['total_tokens'])} "
            f"(in {_fmt_tok(t_day['input_tokens'])} / cache {_fmt_tok(t_day['cached_input_tokens'])} / out {_fmt_tok(t_day['output_tokens'])}, {t_day['calls']} calls) | "
            f"7d {_fmt_tok(t_7d['total_tokens'])} | "
            f"total {_fmt_tok(t_all['total_tokens'])} ({t_all['calls']} calls)"
        )
        print("Recent Git Snapshots:")
        for c in commits:
            print(f"  {c['hash']}  {c['date']}  {c['message']}")
        return 0

    if args.command == "outcomes":
        workspace.init()
        stat = workspace.summarize_outcomes(recent_limit=max(1, int(args.limit)))
        voice_cnt = int((stat.get("by_kind") or {}).get("voice_check", 0))
        voice_suffix = f", voice_check={voice_cnt}" if voice_cnt else ""
        print(
            f"Outcomes: {stat['total']} total "
            f"(hit={stat['hit']}, partial={stat['partial']}, miss={stat['miss']}, missed_alert={stat['missed_alert']}{voice_suffix})"
        )
        if not stat["recent"]:
            print("(no outcomes recorded yet)")
            return 0
        print()
        for rec in stat["recent"]:
            ts = str(rec.get("predicted_at") or rec.get("timestamp", ""))[:16]
            kind_str = str(rec.get("kind") or "")
            print(f"[{rec.get('verdict', '')} | {kind_str}] {ts} — {rec.get('topic', '')}")
            pred_label = "拟稿内容" if kind_str == "voice_check" else "预判/备料"
            actual_label = "实际发出" if kind_str == "voice_check" else "现实结果"
            print(f"  {pred_label}: {rec.get('prediction', '')}")
            print(f"  {actual_label}: {rec.get('actual', '')}")
            if rec.get("lesson"):
                print(f"  归因复盘 : {rec.get('lesson', '')}")
            print()
        return 0

    if args.command == "diff":
        workspace.init()
        print(workspace.show_diff(args.commit))
        return 0

    if args.command == "rollback":
        workspace.init()
        res = workspace.rollback_to(args.commit)
        print(f"Rolled back to {args.commit}. New snapshot commit: {res.get('commit')}")
        return 0

    if args.command == "replay":
        report = run_chronological_replay(Path(args.dataset), workspace, config)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    if args.command == "export-bundle":
        from better_me.bundle import export_workspace_bundle

        res = export_workspace_bundle(workspace, Path(args.dest), include_state=not args.no_state)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "import-bundle":
        from better_me.bundle import import_workspace_bundle

        res = import_workspace_bundle(workspace, Path(args.bundle))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "daemon":
        run_daemon(
            workspace,
            config,
            wake_interval_minutes=args.wake_every_min,
            poll_seconds=args.poll_sec,
            macos_notify=args.macos_notify,
        )
        return 0

    if args.command == "brain":
        from better_me.brain_api import DeviceRegistry

        workspace.init()
        bcmd = getattr(args, "brain_cmd", None)
        if bcmd == "pair":
            reg = DeviceRegistry(workspace)
            brain_url = args.url.strip() or f"http://{config.brain_api_host}:{config.brain_api_port}"
            info = reg.create_pair_code(ttl_seconds=args.ttl, brain_url=brain_url)
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return 0
        if bcmd == "devices":
            reg = DeviceRegistry(workspace)
            print(json.dumps(reg.list_devices(), ensure_ascii=False, indent=2))
            return 0
        if bcmd == "revoke":
            reg = DeviceRegistry(workspace)
            ok = reg.revoke_device(args.device_id)
            print(json.dumps({"device_id": args.device_id, "revoked": ok}, ensure_ascii=False))
            return 0 if ok else 1
        run_daemon(
            workspace,
            config,
            wake_interval_minutes=args.wake_every_min,
            poll_seconds=args.poll_sec,
            macos_notify=False,
            enable_brain_api=True,
            brain_host=args.host or config.brain_api_host,
            brain_port=args.port if args.port is not None else config.brain_api_port,
            env_file=Path(args.env_file) if args.env_file else None,
        )
        return 0

    if args.command == "relay":
        serve_feishu_relay(config, host=args.host, port=args.port, enable_ws=not args.no_ws)
        return 0

    if args.command == "service":
        project_root = Path(__file__).resolve().parent.parent.parent
        if args.service_cmd == "install":
            if args.app or args.target == "app":
                res = install_app_service(
                    workspace,
                    project_root=project_root,
                    app_bundle=Path(args.app_bundle),
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0 if all(r.get("ok") for r in res) else 1
            with_relay: bool | None = None
            if args.no_relay:
                with_relay = False
            elif args.with_relay:
                with_relay = True
            res = install_services(
                workspace,
                config,
                project_root=project_root,
                target=args.target,
                with_relay=with_relay,
                relay_host=args.relay_host,
                relay_port=args.relay_port,
                brain_host=args.brain_host or config.brain_api_host,
                brain_port=args.brain_port if args.brain_port is not None else config.brain_api_port,
                wake_every_min=args.wake_every_min,
                poll_sec=args.poll_sec,
                macos_notify=not args.no_macos_notify,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if all(r.get("ok") for r in res) else 1
        if args.service_cmd == "restart":
            res = restart_services(target=args.target)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if all(r.get("ok") for r in res) else 1
        if args.service_cmd == "start":
            res = start_services(target=args.target)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if all(r.get("ok") for r in res) else 1
        if args.service_cmd == "stop":
            res = stop_services(target=args.target)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.service_cmd == "uninstall":
            res = uninstall_services(target=args.target)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.service_cmd == "status":
            rows = services_status(workspace, target=args.target)
            if args.as_json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            else:
                for r in rows:
                    pid_txt = f"pid={r['pid']}" if r["pid"] else "pid=-"
                    print(f"[{r['service']:6s}] {r['state']:11s} {pid_txt:12s} | {r['label']} | log={r['log']}")
            return 0
        if args.service_cmd == "logs":
            logs = read_service_logs(workspace, target=args.target, lines=args.lines)
            if not logs:
                print("(no service logs yet)")
                return 0
            for name, content in logs.items():
                print(f"=== {name} ===")
                print(content)
                print()
            return 0

    if args.command == "feishu":
        workspace.init()
        feishu = FeishuConnector(workspace, config)
        if args.feishu_cmd == "status":
            print(json.dumps(feishu.status(), ensure_ascii=False, indent=2))
            return 0
        if args.feishu_cmd == "auth":
            res = feishu.authorize_via_local_callback(
                timeout_sec=args.timeout,
                open_browser=not args.no_browser,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.feishu_cmd == "auth-url":
            print(feishu.build_authorize_url())
            return 0
        if args.feishu_cmd == "sync":
            summary = feishu.sync_all(
                chats=not args.no_chats,
                p2p_discovery=not args.no_p2p,
                calendar=not args.no_calendar,
                docs=not args.no_docs,
                wiki=not args.no_wiki,
                bot_dm=not args.no_bot_dm,
                lookback_hours=args.hours,
            )
            ingested_cnt = sum(
                len(v.get("files_ingested") or [])
                for v in summary.values()
                if isinstance(v, dict)
            )
            if ingested_cnt > 0:
                workspace.touch_wake_signal()
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0
        if args.feishu_cmd == "notify-test":
            res = feishu.send_dm(
                "【Better Me】飞书双向实时通知测试成功！直接在这里发消息即可秒级实时对话并持续推进。"
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.feishu_cmd == "minutes":
            res = feishu.sync_minute(args.minute_token)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.feishu_cmd == "bootstrap":
            summary = feishu.bootstrap(days=args.days)
            try:
                summary["people_sync"] = sync_people_from_connectors(
                    workspace,
                    config,
                    wechat=False,
                    feishu=True,
                    auto_merge=True,
                    queue_outbox=True,
                    snapshot=False,
                )
            except Exception as exc:  # noqa: BLE001
                summary["people_sync"] = {"ok": False, "error": str(exc)}
            ingested_cnt = sum(
                len(v.get("files_ingested") or [])
                for v in summary.values()
                if isinstance(v, dict)
            )
            digest_st = workspace.record_bootstrap_started(
                days=args.days,
                sources=["feishu"],
                queued_count=ingested_cnt,
            )
            if int(digest_st.get("total_remaining") or 0) > 0:
                workspace.touch_wake_signal()
            summary["inbox_queue"] = workspace.inbox_queue_stats()
            summary["digest_status"] = digest_st
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            if args.wake:
                from better_me.scheduler import maybe_notify_bootstrap_complete

                engine = BetterMeEngine(workspace, config)
                batch_idx = 0
                while True:
                    before_cnt = len(workspace.list_inbox())
                    if before_cnt <= 0:
                        break
                    batch_idx += 1
                    res = engine.wake(
                        trigger=f"feishu_bootstrap_{args.days}d_b{batch_idx}",
                        extra_instruction="这是一次历史冷启动回溯（由近及远分批消化）：请自然建立对我的整体理解(self.md)、核心人脉与图谱(people.md / 图谱工具)、活线程(threads.md)与经验原则(principles.md)，清理琐碎噪声；有真正影响后续判断的关键疑问，择机通过 outbox/ 精炼确认。",
                        non_blocking_lock=True,
                    )
                    if res.skipped_busy:
                        print("\n后台服务正在消化队列，已交由后台继续分批消化（可用 `bm status` 查看实时进度）。")
                        break
                    print(
                        f"\n=== Bootstrap Wake Batch {batch_idx} Done ({res.steps_used} steps, remaining_inbox={res.remaining_inbox_count}, commit={res.snapshot.get('commit')}) ==="
                    )
                    print(res.summary)
                    maybe_notify_bootstrap_complete(workspace)
                    after_cnt = len(workspace.list_inbox())
                    if res.remaining_inbox_count <= 0 or after_cnt >= before_cnt:
                        break
            return 0

    if args.command == "wechat":
        workspace.init()
        wechat = WeChatConnector(workspace, config)
        if args.wechat_cmd == "status":
            print(json.dumps(wechat.status(), ensure_ascii=False, indent=2))
            return 0
        if args.wechat_cmd == "setup":
            summary = wechat.setup(
                auto_install=not args.no_install,
                timeout_seconds=args.timeout,
            )
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0 if summary.get("ok") else 1
        if args.wechat_cmd == "sync":
            summary = wechat.sync_messages(
                lookback_hours=args.hours,
                sync_db=not args.no_sync_db,
            )
            if len(summary.get("files_ingested") or []) > 0:
                workspace.touch_wake_signal()
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0 if summary.get("ok") else 1
        if args.wechat_cmd == "bootstrap":
            summary = wechat.bootstrap(days=args.days)
            try:
                summary["people_sync"] = sync_people_from_connectors(
                    workspace,
                    config,
                    wechat=True,
                    feishu=False,
                    auto_merge=True,
                    queue_outbox=True,
                    snapshot=False,
                )
            except Exception as exc:  # noqa: BLE001
                summary["people_sync"] = {"ok": False, "error": str(exc)}
            chats_res = summary.get("chats") if isinstance(summary.get("chats"), dict) else {}
            ingested_cnt = len(chats_res.get("files_ingested") or [])
            digest_st = workspace.record_bootstrap_started(
                days=args.days,
                sources=["wechat"],
                queued_count=ingested_cnt,
            )
            if int(digest_st.get("total_remaining") or 0) > 0:
                workspace.touch_wake_signal()
            summary["inbox_queue"] = workspace.inbox_queue_stats()
            summary["digest_status"] = digest_st
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            if args.wake:
                from better_me.scheduler import maybe_notify_bootstrap_complete

                engine = BetterMeEngine(workspace, config)
                batch_idx = 0
                while True:
                    before_cnt = len(workspace.list_inbox())
                    if before_cnt <= 0:
                        break
                    batch_idx += 1
                    res = engine.wake(
                        trigger=f"wechat_bootstrap_{args.days}d_b{batch_idx}",
                        extra_instruction="这是一次微信历史冷启动回溯（由近及远分批消化）：请用自我引力场审辨筛选，自然沉淀对我的理解(self.md)、核心人物与图谱(people.md / 图谱工具)、真实承诺与活线程(threads.md)，忽略纯闲聊/广告水文；有关键疑问择机通过 outbox/ 精炼确认。",
                        non_blocking_lock=True,
                    )
                    if res.skipped_busy:
                        print("\n后台服务正在消化队列，已交由后台继续分批消化（可用 `bm status` 查看实时进度）。")
                        break
                    print(
                        f"\n=== WeChat Bootstrap Wake Batch {batch_idx} Done ({res.steps_used} steps, remaining_inbox={res.remaining_inbox_count}, commit={res.snapshot.get('commit')}) ==="
                    )
                    print(res.summary)
                    maybe_notify_bootstrap_complete(workspace)
                    after_cnt = len(workspace.list_inbox())
                    if res.remaining_inbox_count <= 0 or after_cnt >= before_cnt:
                        break
            return 0 if summary.get("chats", {}).get("ok") else 1

    if args.command == "llm":
        if args.llm_cmd == "test":
            from dataclasses import replace
            import time

            test_cfg = config
            if args.base_url:
                test_cfg = replace(test_cfg, base_url=args.base_url.strip().rstrip("/"))
            if args.thinking is not None:
                test_cfg = replace(test_cfg, thinking=args.thinking.strip().lower())
            if args.reasoning_effort is not None:
                test_cfg = replace(test_cfg, reasoning_effort=args.reasoning_effort.strip().lower())
            if args.local:
                test_cfg = replace(test_cfg, is_local_model=True)

            t0 = time.monotonic()
            try:
                client = create_llm_client(test_cfg)
                resp = client.chat(
                    [{"role": "user", "content": "Reply with OK."}],
                    tools=[],
                    temperature=0.0,
                )
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "provider": test_cfg.provider,
                            "model": test_cfg.model,
                            "elapsed_ms": elapsed_ms,
                            "reply": (resp.content or "").strip()[:80],
                        },
                        ensure_ascii=False,
                    )
                )
                return 0
            except Exception as exc:  # noqa: BLE001
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "provider": test_cfg.provider,
                            "model": test_cfg.model,
                            "elapsed_ms": elapsed_ms,
                            "error": str(exc),
                        },
                        ensure_ascii=False,
                    )
                )
                return 1

    if args.command == "people":
        workspace.init()
        graph = PeopleGraph(workspace)
        if args.people_cmd == "sync":
            res = sync_people_from_connectors(
                workspace,
                config,
                wechat=not args.feishu_only,
                feishu=not args.wechat_only,
                limit=args.limit,
                min_messages=args.min_messages,
                fetch_feishu_members=not args.no_feishu_members,
                auto_merge=not args.no_auto_merge,
                queue_outbox=not args.no_ask,
                snapshot=True,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.people_cmd == "reconcile":
            res = graph.reconcile_people(
                auto_merge=not args.no_auto_merge,
                queue_outbox=not args.no_ask,
            )
            if res.get("auto_merged_count") or res.get("newly_flagged"):
                workspace.snapshot(
                    f"people-reconcile: {res.get('auto_merged_count', 0)} merged, {len(res.get('newly_flagged') or [])} flagged"
                )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.people_cmd == "candidates":
            print(json.dumps(graph.list_open_merge_candidates(is_local_model=True), ensure_ascii=False, indent=2))
            return 0
        if args.people_cmd == "stats":
            print(json.dumps(graph.stats(is_local_model=True), ensure_ascii=False, indent=2))
            return 0
        if args.people_cmd == "lookup":
            res = graph.lookup_person(
                args.query,
                depth=args.depth,
                include_timeline=not args.no_timeline,
                is_local_model=True,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.people_cmd == "query":
            res = graph.query_network(
                circle=args.circle,
                org=args.org,
                tag=args.tag,
                connected_to=args.connected_to,
                query=args.query,
                inactive_days=args.inactive_days,
                sort_by=args.sort_by,
                limit=args.limit,
                is_local_model=True,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.people_cmd == "merge":
            res = graph.merge_people(
                keep_person_id=args.keep_person_id,
                merge_person_id=args.merge_person_id,
                reason=args.reason,
            )
            workspace.snapshot(f"people-merge: {args.merge_person_id} -> {args.keep_person_id}")
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
