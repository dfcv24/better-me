"""Command-line interface for Better Me Edge (`better-me-edge`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from better_me_edge.client import BrainClient, BrainClientError
from better_me_edge.config import EdgeConfig
from better_me_edge.runner import EdgeRunner


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="better-me-edge",
        description="Better Me Edge — lightweight cross-platform companion for Better Me Brain.",
    )
    parser.add_argument("--home", help="Override Edge home directory (default: ~/.better-me-edge).")
    sub = parser.add_subparsers(dest="command", required=True)

    p_pair = sub.add_parser("pair", help="Pair this device with Better Me Brain via bm://pair URI or --url/--code.")
    p_pair.add_argument("uri", nargs="?", default="", help="Optional bm://pair?url=...&code=... URI.")
    p_pair.add_argument("--url", default="", help="Brain base URL (e.g. http://100.64.0.10:8790 or https://brain.example.com).")
    p_pair.add_argument("--code", default="", help="One-time pairing code generated on Brain.")
    p_pair.add_argument("--device-name", default="", help="Optional friendly name for this device.")
    p_pair.add_argument("--allow-insecure-http", action="store_true", help="Allow plaintext HTTP to non-private hosts (not recommended).")

    p_run = sub.add_parser("run", help="Run Edge background sync + outbound SSE notification listener in foreground.")
    p_run.add_argument("--interval", type=int, default=0, help="Override sync interval in seconds.")
    p_run.add_argument("--no-notify", action="store_true", help="Disable SSE desktop notifications.")

    p_sync = sub.add_parser("sync-once", help="Run one collection pass and flush queued items to Brain.")
    p_sync.add_argument("--flush-agents", action="store_true", help="Flush active agent session drafts immediately.")
    p_sync.add_argument("--git-backfill", type=int, default=0, help="Backfill up to N commits for newly added Git repos.")

    p_proj = sub.add_parser("project", help="Manage per-project privacy policies (normal|local_only|ignore) & Git watch.")
    proj_sub = p_proj.add_subparsers(dest="project_cmd", required=True)
    p_proj_add = proj_sub.add_parser("add", help="Add or update a project directory policy.")
    p_proj_add.add_argument("path", help="Local project directory path.")
    p_proj_add.add_argument("--policy", default="normal", choices=["normal", "local_only", "ignore"])
    p_proj_add.add_argument(
        "--git-watch",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable commit summaries & key doc diffs for this Git repo (preserves existing setting if omitted).",
    )
    proj_sub.add_parser("list", help="List configured project rules.")

    p_wx = sub.add_parser("wechat", help="WeChat 4.x read-only Edge commands (macOS & Windows).")
    wx_sub = p_wx.add_subparsers(dest="wechat_cmd", required=True)
    p_wx_boot = wx_sub.add_parser("bootstrap", help="Historical backfill of past N days of WeChat chats to Brain.")
    p_wx_boot.add_argument("--days", type=int, default=30)
    wx_sub.add_parser("enable", help="Enable WeChat 4.x Edge collector.")
    wx_sub.add_parser("disable", help="Disable WeChat 4.x Edge collector.")

    p_chat = sub.add_parser("chat", help="Send a quick message to Better Me Brain.")
    p_chat.add_argument("message", help="Message text to send to Brain.")

    p_fb = sub.add_parser("feedback", help="Send feedback for a Brain outbox notification.")
    p_fb.add_argument("item_id", help="Outbox item ID.")
    p_fb.add_argument("--action", required=True, choices=["accept", "done", "reply", "edit", "dismiss", "defer"])
    p_fb.add_argument("--note", default="")
    p_fb.add_argument("--deliver-after", default="")

    p_doc = sub.add_parser("doctor", help="Run traffic-light diagnostics for Brain link, queue, and collectors.")
    p_doc.add_argument("--json", action="store_true", dest="as_json")

    sub.add_parser("mcp", help="Run read-only stdio MCP server for Antigravity / Codex / Claude Code / Cursor.")

    p_ui = sub.add_parser("ui", help="Start Edge background loop + localhost control UI (http://127.0.0.1:8791).")
    p_ui.add_argument("--port", type=int, default=8791)
    p_ui.add_argument("--no-browser", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    config = EdgeConfig.load(args.home)

    if args.command == "pair":
        if args.device_name:
            config.device_name = args.device_name
        if args.allow_insecure_http:
            config.allow_insecure_public_http = True
        runner = EdgeRunner(config)
        identities = runner.detect_self_identities()
        try:
            if args.uri:
                res = runner.client.pair_from_uri(args.uri, self_identities=identities)
            elif args.url and args.code:
                res = runner.client.pair(brain_url=args.url, pair_code=args.code, self_identities=identities)
            else:
                parser.error("Provide either a `bm://pair?...` URI or both `--url` and `--code`.")
                return 2
        except (BrainClientError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        safe_out = {k: v for k, v in res.items() if k != "device_token"}
        safe_out["config_path"] = str(config.config_path)
        print(json.dumps(safe_out, ensure_ascii=False, indent=2))
        return 0

    if args.command == "project":
        if args.project_cmd == "add":
            rule = config.upsert_project_rule(
                Path(args.path),
                policy=args.policy,
                git_watch=args.git_watch,
            )
            config.save()
            print(json.dumps(rule.to_dict(), ensure_ascii=False, indent=2))
            return 0
        if args.project_cmd == "list":
            print(json.dumps([r.to_dict() for r in config.project_rules], ensure_ascii=False, indent=2))
            return 0

    if args.command == "wechat":
        if args.wechat_cmd == "enable":
            config.enable_wechat = True
            config.save()
            print("WeChat Edge collector enabled.")
            return 0
        if args.wechat_cmd == "disable":
            config.enable_wechat = False
            config.save()
            print("WeChat Edge collector disabled.")
            return 0
        if args.wechat_cmd == "bootstrap":
            config.enable_wechat = True
            runner = EdgeRunner(config)
            col = runner.wechat_collector.collect(lookback_hours=max(1, args.days) * 24, is_bootstrap=True)
            total_sent = 0
            total_retried = 0
            total_dead = 0
            auth_err = ""
            last_queue = runner.store.queue_stats()
            while True:
                fl = runner.flush_queue(limit=200)
                total_sent += int(fl.get("sent") or 0)
                total_retried += int(fl.get("retried") or 0)
                total_dead += int(fl.get("dead_letter") or 0)
                last_queue = fl.get("queue") or last_queue
                if fl.get("auth_error"):
                    auth_err = str(fl["auth_error"])
                    break
                if int(fl.get("sent") or 0) == 0:
                    break
            fl_summary = {
                "sent": total_sent,
                "retried": total_retried,
                "dead_letter": total_dead,
                "auth_error": auth_err,
                "queue": last_queue,
            }
            print(json.dumps({"collected": col, "flushed": fl_summary}, ensure_ascii=False, indent=2))
            return 0 if (col.get("ok") and not auth_err) else 1

    if args.command == "sync-once":
        runner = EdgeRunner(config)
        res = runner.sync_once(flush_agents=args.flush_agents, git_backfill_commits=args.git_backfill)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if not res["flushed"].get("auth_error") else 1

    if args.command == "run":
        if args.interval and args.interval > 0:
            config.sync_interval_seconds = args.interval
        if args.no_notify:
            config.enable_notifications = False
        runner = EdgeRunner(config)
        runner.run_forever()
        return 0

    if args.command == "chat":
        client = BrainClient(config)
        try:
            res = client.chat(args.message)
        except BrainClientError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(res.get("reply") or "")
        return 0

    if args.command == "feedback":
        client = BrainClient(config)
        try:
            res = client.send_outbox_feedback(
                args.item_id,
                action=args.action,
                note=args.note,
                deliver_after=args.deliver_after,
            )
        except BrainClientError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "doctor":
        runner = EdgeRunner(config)
        report = runner.doctor()
        if args.as_json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            b = report["checks"]["brain"]
            q = report["checks"]["queue"]
            al = report["checks"]["agent_logs"]
            gd = report["checks"]["git_docs"]
            wx = report["checks"]["wechat"]
            print(f"Better Me Edge Doctor — overall: {report['overall'].upper()}")
            print(f"  [Brain]      {b['status'].upper():6s} | paired={b['paired']} latency={b['latency_ms']}ms {b['error']}")
            print(f"  [Queue]      {q['status'].upper():6s} | pending={q['pending']} dead={q['dead_letter']} drafts={q['active_drafts']}")
            print(f"  [AgentLogs]  enabled={al['enabled']} sessions={al['detected_sessions']}")
            print(f"  [GitDocs]    enabled={gd['enabled']} watched={gd['watched_repos']} valid_git={gd['valid_git_repos']}")
            print(f"  [WeChat]     enabled={wx.get('enabled')} ready={wx.get('ready')} {wx.get('reason', '')}")
        return 0 if report["overall"] == "green" else 1

    if args.command == "mcp":
        from better_me_edge.mcp_server import ReadOnlyEdgeMCPServer

        srv = ReadOnlyEdgeMCPServer(BrainClient(config))
        srv.serve_stdio()
        return 0

    if args.command == "ui":
        import webbrowser

        from better_me_edge.local_ui import EdgeLocalUIServer

        runner = EdgeRunner(config)
        ui = EdgeLocalUIServer(runner, port=args.port)
        host, port = ui.start()
        url = f"http://{host}:{port}"
        print(f"[better-me-edge] Local Companion UI listening on {url}", flush=True)
        if not args.no_browser:
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001
                pass
        try:
            runner.run_forever()
        finally:
            ui.stop()
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
