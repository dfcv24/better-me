"""Zero-dependency read-only stdio MCP Server (`better-me-edge mcp`) for desktop coding agents.

Lets Antigravity, Codex, Claude Code, and Cursor query your Better Me Brain's memories,
timeline archives, active threads, principles, and PeopleGraph — strictly read-only.
"""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from better_me_edge import __version__ as EDGE_VERSION
from better_me_edge.client import BrainClient, BrainClientError


MCP_PROTOCOL_VERSION = "2024-11-05"

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "better_me_search_timeline",
        "description": (
            "Search your Better Me Brain's unified personal timeline (Feishu, WeChat, desktop Agent sessions, Git docs) "
            "using FTS5 full-text search. Strictly read-only."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords (Chinese or English)."},
                "scope": {"type": "string", "enum": [".", "archive", "memory", "outputs"], "default": "."},
                "source": {"type": "string", "description": "Optional source substring (e.g. 'wechat', 'feishu', 'agent:')."},
                "days": {"type": "integer", "description": "Optional lookback window in days (0 = all time).", "default": 0},
                "limit": {"type": "integer", "description": "Max hits to return (1-30).", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "better_me_read_memory",
        "description": (
            "Read curated Better Me Brain memory sections (threads, principles, self, recent, interests, topics) "
            "or a specific cold topic file under memory/topics/. Strictly read-only."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sections": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["threads", "principles", "self", "recent", "interests", "topics"]},
                    "description": "Which top-level memory sections to load.",
                },
                "topic_name": {
                    "type": "string",
                    "description": "Optional cold topic filename (e.g. 'project-alpha.md') to read in detail.",
                },
            },
        },
    },
    {
        "name": "better_me_lookup_person",
        "description": (
            "Lookup a person in your Better Me Brain's People & Relationship Graph by name, alias, WeChat ID, or Feishu open_id "
            "to recall context, circle, org, and relationship edges. Strictly read-only."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Person name, alias, or channel ID."},
                "depth": {"type": "integer", "enum": [1, 2], "default": 1},
            },
            "required": ["query"],
        },
    },
    {
        "name": "better_me_recent_context",
        "description": (
            "Quickly load your current active threads, core principles, and recent hot memory summary "
            "so the desktop agent understands what you are currently working on and how you make trade-offs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]


class ReadOnlyEdgeMCPServer:
    """Standard JSON-RPC 2.0 MCP server over stdio forwarding read-only queries to Better Me Brain."""

    def __init__(self, client: BrainClient) -> None:
        self.client = client

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if not self.client.config.is_paired:
            return {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": "Better Me Edge is not paired with a Brain yet. Run `better-me-edge pair <bm://pair?...>` first.",
                    }
                ],
            }
        try:
            if name == "better_me_search_timeline":
                res = self.client.query_search(
                    str(args.get("query") or ""),
                    scope=str(args.get("scope") or "."),
                    source=str(args.get("source") or ""),
                    days=int(args.get("days") or 0),
                    limit=int(args.get("limit") or 10),
                )
            elif name == "better_me_read_memory":
                sections = args.get("sections")
                res = self.client.query_context(
                    sections=list(sections) if isinstance(sections, list) else ["threads", "principles"],
                    topic_name=str(args.get("topic_name") or ""),
                )
            elif name == "better_me_lookup_person":
                res = self.client.query_context(
                    person_query=str(args.get("query") or ""),
                    person_depth=int(args.get("depth") or 1),
                )
            elif name == "better_me_recent_context":
                res = self.client.query_context(sections=["threads", "principles", "recent", "topics"])
            else:
                return {
                    "isError": True,
                    "content": [{"type": "text", "text": f"Unknown tool: {name!r}"}],
                }
            return {
                "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
            }
        except (BrainClientError, ValueError, TypeError) as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"Brain query error: {exc}"}],
            }

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 request/notification. Returns response dict or None for notifications."""
        method = str(msg.get("method") or "")
        req_id = msg.get("id")
        is_notification = "id" not in msg

        if method == "notifications/initialized":
            return None

        if method == "initialize":
            result = {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "better-me-edge", "version": EDGE_VERSION},
            }
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": result}

        if method == "ping":
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

        if method == "tools/call":
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            result = self._call_tool(tool_name, tool_args)
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": result}

        if is_notification:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(self, *, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        if stdin is None and hasattr(sys.stdin, "reconfigure"):
            try:
                sys.stdin.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
        if stdout is None and hasattr(sys.stdout, "reconfigure"):
            try:
                sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
                out_stream.write(json.dumps(err, ensure_ascii=False) + "\n")
                out_stream.flush()
                continue
            if isinstance(msg, list):
                if not msg:
                    err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
                    out_stream.write(json.dumps(err, ensure_ascii=False) + "\n")
                    out_stream.flush()
                    continue
                batch_res: list[dict[str, Any]] = []
                for item in msg:
                    if not isinstance(item, dict):
                        batch_res.append({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
                        continue
                    r = self.handle_message(item)
                    if r is not None:
                        batch_res.append(r)
                if batch_res:
                    out_stream.write(json.dumps(batch_res, ensure_ascii=False) + "\n")
                    out_stream.flush()
                continue
            if not isinstance(msg, dict):
                err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
                out_stream.write(json.dumps(err, ensure_ascii=False) + "\n")
                out_stream.flush()
                continue
            resp = self.handle_message(msg)
            if resp is not None:
                out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
                out_stream.flush()
