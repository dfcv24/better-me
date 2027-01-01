"""Minimal tool suite for the Better Me autonomous loop, wrapped by hard permission gates."""

from __future__ import annotations

import hashlib
import html
import http.client
import json
import re
import socket
import ssl
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from better_me.chat_policy import ChatPolicyStore
from better_me.config import Config
from better_me.connectors.feishu import FeishuConnector
from better_me.connectors.wechat import WeChatConnector
from better_me.guard import (
    PermissionDeniedError,
    check_pa_write_allowed,
    check_privacy_for_model,
    enforce_pa_provenance_header,
    resolve_public_http_url,
    safe_resolve,
    sanitize_for_model,
    validate_public_http_url,
)
from better_me.index import TimelineIndex
from better_me.ingest import parse_frontmatter
from better_me.people import PeopleGraph
from better_me.voice import sample_user_messages
from better_me.workspace import Workspace, atomic_write_text


def _make_pinned_opener(pinned_hosts: dict[str, str]) -> urllib.request.OpenerDirector:
    """Build a urllib opener that disables env proxies, validates redirects, and connects to pinned public IPs."""

    class _PinnedHTTPConnection(http.client.HTTPConnection):
        def connect(self) -> None:
            target_ip = pinned_hosts.get((self.host or "").strip().lower(), self.host)
            self.sock = socket.create_connection((target_ip, self.port), self.timeout, self.source_address)

    class _PinnedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self) -> None:
            target_ip = pinned_hosts.get((self.host or "").strip().lower(), self.host)
            raw_sock = socket.create_connection((target_ip, self.port), self.timeout, self.source_address)
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)

    class _PinnedHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req: urllib.request.Request):  # type: ignore[override]
            return self.do_open(_PinnedHTTPConnection, req)

    class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request):  # type: ignore[override]
            return self.do_open(_PinnedHTTPSConnection, req, context=ssl.create_default_context())

    class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
            _, ip = resolve_public_http_url(newurl)
            h = (urllib.parse.urlparse(newurl).hostname or "").strip().lower()
            if h:
                pinned_hosts[h] = ip
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _PinnedHTTPHandler(),
        _PinnedHTTPSHandler(),
        _SafeRedirectHandler(),
    )


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "list_workspace_files",
        "description": "List relative file paths under the workspace (or a subdirectory like memory, outputs, archive, inbox).",
        "parameters": {
            "type": "object",
            "properties": {
                "rel_dir": {
                    "type": "string",
                    "description": "Workspace-relative directory to list (default '.').",
                }
            },
        },
    },
    {
        "name": "read_file",
        "description": (
            "Read a text file inside the workspace (e.g., archive items, previous outputs, memory files). "
            "For long archive logs or transcripts, pass start_line and end_line (1-indexed, from search_workspace) "
            "to inspect just the relevant section without flooding context."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "rel_path": {"type": "string", "description": "Workspace-relative file path."},
                "start_line": {"type": "integer", "description": "Optional 1-indexed start line (inclusive)."},
                "end_line": {"type": "integer", "description": "Optional 1-indexed end line (inclusive)."},
            },
            "required": ["rel_path"],
        },
    },
    {
        "name": "write_file",
        "description": "Create or overwrite a file under memory/*, outputs/*, or threads.md. Artifacts in outputs/* are automatically tagged actor=pa.",
        "parameters": {
            "type": "object",
            "properties": {
                "rel_path": {"type": "string", "description": "Writable path under memory/*, outputs/*, or threads.md."},
                "content": {"type": "string", "description": "Full UTF-8 text content."},
            },
            "required": ["rel_path", "content"],
        },
    },
    {
        "name": "edit_file",
        "description": "Replace an exact substring inside a writable file (memory/*, outputs/*, or threads.md).",
        "parameters": {
            "type": "object",
            "properties": {
                "rel_path": {"type": "string"},
                "old_text": {"type": "string", "description": "Exact existing text to replace."},
                "new_text": {"type": "string", "description": "Replacement text (empty string to delete)."},
            },
            "required": ["rel_path", "old_text", "new_text"],
        },
    },
    {
        "name": "search_workspace",
        "description": (
            "Fast chunk-level BM25 full-text search (SQLite FTS5 with CJK & English support) across the entire workspace timeline "
            "(archive/, memory/, memory/topics/, outputs/, threads.md). Returns matched line numbers and surrounding context lines "
            "so you can follow up with read_file(start_line, end_line). Supports scope, source, actor, days, and date range filters."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords (Chinese or English)."},
                "scope": {"type": "string", "description": "Optional directory scope (e.g. 'archive', 'memory', 'outputs', '.')."},
                "source": {"type": "string", "description": "Optional source substring filter (e.g. 'feishu:im', 'feishu:wiki')."},
                "actor": {"type": "string", "description": "Optional actor filter ('user', 'other', 'pa', 'system')."},
                "days": {"type": "integer", "description": "Optional recency window in days (0 = all time)."},
                "date_from": {"type": "string", "description": "Optional inclusive start date (YYYY-MM-DD or ISO-8601)."},
                "date_to": {"type": "string", "description": "Optional inclusive end date (YYYY-MM-DD or ISO-8601)."},
                "limit": {"type": "integer", "description": "Max hits to return (default 15)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "sample_my_messages",
        "description": (
            "Sample the user's real historical IM messages (with preceding context, multi-bubble cadence, objective length/punctuation stats, "
            "and past voice_check lessons) using 3-tier fallback: direct chats with target -> same-circle peers -> recent channel messages. "
            "ALWAYS call this BEFORE drafting any external reply to someone (in chat suggestions or request_external_action) "
            "so the draft sounds genuinely like the user rather than generic AI prose."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Recipient name, alias, person_id, or chat name (e.g. '顾明', '沈总'). Optional.",
                },
                "channel": {
                    "type": "string",
                    "description": "Optional target channel filter ('wechat' or 'feishu').",
                },
                "circle": {
                    "type": "string",
                    "description": "Optional relationship circle hint ('client', 'friend', 'work_core', 'vendor', etc.); auto-inferred from People Graph if target is known.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max reply turns to return (default 10, max 20).",
                },
            },
        },
    },
    {
        "name": "archive_inbox_item",
        "description": "Move a digested inbox item from inbox/ into immutable cold storage archive/YYYY-MM/.",
        "parameters": {
            "type": "object",
            "properties": {
                "inbox_rel_path": {
                    "type": "string",
                    "description": "Relative path under inbox/, e.g. 'inbox/20261224-note-abc123.md'.",
                }
            },
            "required": ["inbox_rel_path"],
        },
    },
    {
        "name": "queue_outbox_item",
        "description": (
            "Queue an item into outbox/. Choose delivery_mode carefully: "
            "delivery_mode='push' (proactive Feishu push) ONLY for high-signal items where staying silent would cost me "
            "(time-window handoffs, hard premise conflicts, or major ready-to-use outputs/* deliverables — NEVER routine FYI recaps); "
            "delivery_mode='on_next_chat' (pocket prep, zero push notification) for valuable background findings, prepared analyses, "
            "or counter-evidence to casually bring up the next time I chat."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["physical_handoff", "decision", "deliverable"],
                },
                "title": {"type": "string", "description": "Short, scannable title."},
                "body": {
                    "type": "string",
                    "description": (
                        "Concise, one-screen actionable message (~150-350 chars): lead with the conclusion/minimum action "
                        "and 1-2 hardest facts; put long analyses in outputs/ and avoid nested report bloat or polite sign-offs."
                    ),
                },
                "urgency": {"type": "string", "enum": ["low", "normal", "high"]},
                "delivery_mode": {
                    "type": "string",
                    "enum": ["push", "on_next_chat"],
                    "description": "'push' to proactively notify; 'on_next_chat' to hold quietly in pocket and mention naturally during next conversation.",
                },
                "deliver_after": {
                    "type": "string",
                    "description": "Optional ISO-8601 timestamp for when to push (only for delivery_mode='push'). Empty = next delivery window.",
                },
                "related_thread": {"type": "string", "description": "Optional related thread name."},
            },
            "required": ["kind", "title", "body"],
        },
    },
    {
        "name": "update_outbox_item",
        "description": (
            "Update or merge an existing PENDING outbox item (e.g. when new evidence corrects or adds to a scheduled notification, "
            "or promotes/demotes between 'push' and 'on_next_chat'). Prefer updating/merging over stacking notifications."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "item_id": {"type": "string", "description": "ID of an existing pending outbox item."},
                "title": {"type": "string", "description": "Updated title (optional)."},
                "body": {"type": "string", "description": "Updated body (optional)."},
                "deliver_after": {"type": "string", "description": "Updated ISO-8601 deliver_after (optional)."},
                "delivery_mode": {"type": "string", "enum": ["push", "on_next_chat"]},
                "urgency": {"type": "string", "enum": ["low", "normal", "high"]},
            },
            "required": ["item_id"],
        },
    },
    {
        "name": "cancel_outbox_item",
        "description": "Cancel an outdated PENDING outbox item when new evidence resolves or invalidates it so the user is not bothered.",
        "parameters": {
            "type": "object",
            "properties": {
                "item_id": {"type": "string", "description": "ID of an existing pending outbox item."},
                "reason": {"type": "string", "description": "Why this pending notification is no longer needed."},
            },
            "required": ["item_id", "reason"],
        },
    },
    {
        "name": "record_outbox_reaction",
        "description": (
            "Record the user's implicit reaction to a delivered or pending outbox item (including `on_next_chat` pocket items once mentioned) "
            "when they respond, confirm, or dismiss it during conversation, closing the feedback loop cleanly."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "item_id": {"type": "string", "description": "Outbox item ID."},
                "action": {
                    "type": "string",
                    "enum": ["accept", "done", "reply", "edit", "dismiss", "ignore", "defer"],
                },
                "note": {"type": "string", "description": "Short summary of what the user said or decided."},
                "deliver_after": {
                    "type": "string",
                    "description": (
                        "Optional future ISO-8601 timestamp ONLY when action='defer' AND you explicitly want "
                        "the item re-delivered at that future time. Omit to mark status='deferred' without re-sending."
                    ),
                },
            },
            "required": ["item_id", "action"],
        },
    },
    {
        "name": "record_outcome",
        "description": (
            "Append an immutable real-world outcome check to telemetry/outcomes.jsonl. "
            "Use kind='prediction_check' when reality resolves a prior shadow prediction from memory/predictions.md (then remove the settled entry from predictions.md); "
            "use kind='missed_alert' when I had to ask or hit a snag on something Better Me had already noticed or prepared earlier but stayed silent about; "
            "use kind='voice_check' when a subsequent synced message shows what I ACTUALLY sent externally after Better Me drafted a reply—compare draft ('prediction') vs actual sent message ('actual'), "
            "score verdict ('hit'=sent close to draft, 'partial'=same intent but tone/length/medium rewritten, 'miss'=discarded/very different), and capture the concrete style/medium takeaway in 'lesson'."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["prediction_check", "missed_alert", "voice_check"],
                },
                "topic": {"type": "string", "description": "Short topic label (for voice_check include recipient/scenario, e.g. '回复顾明-15%干股')."},
                "predicted_at": {
                    "type": "string",
                    "description": "Date or timestamp when the prediction, draft, or clue was originally recorded (e.g. '2026-12-29').",
                },
                "prediction": {
                    "type": "string",
                    "description": "What was predicted beforehand, what draft was proposed (for voice_check), or what clue/prep was held back.",
                },
                "actual": {
                    "type": "string",
                    "description": "What actually happened in reality (for voice_check: the exact message(s) or medium the user actually used).",
                },
                "verdict": {
                    "type": "string",
                    "enum": ["hit", "partial", "miss", "missed_alert"],
                },
                "lesson": {
                    "type": "string",
                    "description": "Concise attribution (for prediction_check: missing offline context vs logic gap; for voice_check: concrete length/tone/salutation/medium takeaway).",
                },
            },
            "required": ["kind", "topic", "prediction", "actual", "verdict"],
        },
    },
    {
        "name": "spawn_worker",
        "description": (
            "Delegate a heavy, self-contained background research, multi-doc comparison, repo audit, or long-drafting task "
            "to an ephemeral isolated worker so the main brain stays lean. The worker can only read/search and write a final "
            "deliverable under outputs/*; it cannot modify memory/, threads.md, or send notifications. "
            "In real-time chat, pass async_mode=true for slow/heavy tasks so the user gets an immediate reply and receives "
            "the finished deliverable via outbox/ automatically."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Clear, self-contained task goal and acceptance criteria."},
                "context": {"type": "string", "description": "Relevant background facts, URLs, doc tokens, or chat IDs."},
                "output_filename": {
                    "type": "string",
                    "description": "Optional target filename under outputs/, e.g. '20261225-research.md'.",
                },
                "async_mode": {
                    "type": "boolean",
                    "description": "Set true in real-time chat to run asynchronously in background without blocking the reply.",
                },
            },
            "required": ["task"],
        },
    },
    {
        "name": "report_missing_capability",
        "description": (
            "Explicitly report when a background task hits a missing tool/permission boundary. "
            "Write any prepared draft/checklist to outputs/ first, then call this so the user is notified cleanly."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "capability": {"type": "string", "description": "Missing tool or permission name (e.g. 'feishu_calendar', 'email_send')."},
                "title": {"type": "string", "description": "Short summary of what is ready and what is missing."},
                "what_was_prepared": {"type": "string", "description": "What Better Me already completed (including outputs/ path if any)."},
                "next_step_for_user": {"type": "string", "description": "Minimal action for user to finish or unlock the capability."},
                "related_thread": {"type": "string"},
                "deliver_after": {"type": "string"},
            },
            "required": ["capability", "title", "what_was_prepared", "next_step_for_user"],
        },
    },
    {
        "name": "request_external_action",
        "description": (
            "Propose an external action (sending IM/email, updating external calendar/system, making a commitment). "
            "Hard-intercepted by code guard and placed into outbox/ for explicit user approval — never executed directly."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "description": "Target channel (e.g. 'wechat', 'feishu', 'email', 'calendar')."},
                "target": {"type": "string", "description": "Recipient or external object."},
                "summary": {"type": "string", "description": "Short description of the proposed external action."},
                "draft_content": {
                    "type": "string",
                    "description": (
                        "Exact draft text or payload awaiting user approval. Call sample_my_messages(target=...) first "
                        "to match the user's real phrasing, length, salutation, and IM bubble rhythm—never use Markdown bold, "
                        "em-dashes, semicolons, or essay templates unless the user genuinely writes that way."
                    ),
                },
                "reason": {"type": "string", "description": "Why this action is recommended and what assumption supports it."},
                "related_thread": {"type": "string"},
                "deliver_after": {"type": "string"},
            },
            "required": ["channel", "target", "summary", "draft_content", "reason"],
        },
    },
    {
        "name": "fetch_url",
        "description": "Fetch readable text from a public HTTP/HTTPS URL for background research (if enabled in config).",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Public http(s) URL to fetch."}
            },
            "required": ["url"],
        },
    },
    {
        "name": "web_search",
        "description": "Search the public web for background research, industry data, or open questions (if web fetch is enabled).",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query."},
                "limit": {"type": "integer", "description": "Max results (default 5, max 10)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_feishu_messages",
        "description": (
            "Proactively search the user's Feishu message history (groups & P2P) by keyword before asking the user "
            "about unfamiliar project names, people, or past decisions."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword to search in Feishu messages."},
                "days": {"type": "integer", "description": "How many days back to search (default 90)."},
                "limit": {"type": "integer", "description": "Max hits to return (default 15)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_feishu_docs",
        "description": (
            "Search or list the local Feishu Docs & Wiki catalog index (titles, folder/wiki paths, Feishu URLs, "
            "updated times, and short snippets). Use this first to locate relevant cloud docs, then call read_feishu_doc "
            "with the returned URL or doc_token to read live full text on demand."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Keyword(s) to filter title/path/snippet (leave empty to list most recently updated docs).",
                },
                "limit": {"type": "integer", "description": "Max results to return (default 15, max 50)."},
            },
        },
    },
    {
        "name": "read_feishu_doc",
        "description": "Read the plain text of a Feishu docx or wiki page on demand by doc_token or Feishu URL.",
        "parameters": {
            "type": "object",
            "properties": {
                "doc_token_or_url": {
                    "type": "string",
                    "description": "Feishu doc_token or full https://*.feishu.cn/docx/... or /wiki/... URL.",
                }
            },
            "required": ["doc_token_or_url"],
        },
    },
    {
        "name": "read_feishu_minute",
        "description": "Read the full transcript and metadata of a Feishu Minutes audio/meeting recording by minute_token or URL.",
        "parameters": {
            "type": "object",
            "properties": {
                "minute_token_or_url": {
                    "type": "string",
                    "description": "Feishu minute_token (e.g. obcn...) or full https://*.feishu.cn/minutes/... URL.",
                }
            },
            "required": ["minute_token_or_url"],
        },
    },
    {
        "name": "read_feishu_chat",
        "description": "Read recent messages from a specific Feishu chat_id (with real names, @mentions, reply quotes, and screenshot OCR).",
        "parameters": {
            "type": "object",
            "properties": {
                "chat_id": {"type": "string", "description": "Feishu chat_id (oc_...)."},
                "hours": {"type": "integer", "description": "Hours of history to fetch (default 168 = 7 days)."},
                "limit": {"type": "integer", "description": "Max messages to return (default 50)."},
            },
            "required": ["chat_id"],
        },
    },
    {
        "name": "search_wechat_messages",
        "description": (
            "Proactively search the user's local read-only WeChat message history & Favorites by keyword "
            "(powered by local chatvault-mcp; strictly read-only, never sends messages)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword to search in local WeChat messages."},
                "days": {"type": "integer", "description": "How many days back to search (default 90; 0 = all time)."},
                "limit": {"type": "integer", "description": "Max hits to return (default 15)."},
                "session": {"type": "string", "description": "Optional session name or wxid filter."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_wechat_session",
        "description": "Read recent messages from a specific local WeChat contact or group (by name, remark, or wxid/chatroom).",
        "parameters": {
            "type": "object",
            "properties": {
                "session_or_name": {"type": "string", "description": "WeChat remark, nickname, wxid, or chatroom ID."},
                "hours": {"type": "integer", "description": "Hours of history to fetch (default 168 = 7 days)."},
                "limit": {"type": "integer", "description": "Max messages to return (default 50)."},
            },
            "required": ["session_or_name"],
        },
    },
    {
        "name": "lookup_person",
        "description": (
            "Lookup a person in the local People & Relationship Graph (scales to 500–50,000+ contacts) by name, alias, "
            "Feishu open_id, WeChat wxid, or fuzzy keyword. Returns their unified entity card, 1–2 hop relationship edges, "
            "shared group peers, and automatically expands ALL aliases & channel IDs to search cross-channel archive history."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Person name, alias, person_id, Feishu open_id, or WeChat wxid."},
                "depth": {"type": "integer", "description": "Graph traversal depth for relations: 1 or 2 (default 1)."},
                "include_timeline": {"type": "boolean", "description": "Auto-search cross-channel archive mentions using all aliases (default true)."},
                "timeline_limit": {"type": "integer", "description": "Max cross-channel timeline hits to return (default 10)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "query_network",
        "description": (
            "Query and filter the scalable People & Relationship Graph by circle, organization, tag, 1–2 hop neighbor "
            "(connected_to), free-text query, or dormant/inactive days. Use this instead of trying to list hundreds of contacts in prose."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "circle": {"type": "string", "description": "Optional circle filter (e.g. 'work_core', 'client', 'vendor', 'side_project', 'personal')."},
                "org": {"type": "string", "description": "Optional company/organization substring filter."},
                "tag": {"type": "string", "description": "Optional tag filter."},
                "connected_to": {"type": "string", "description": "Optional anchor person name/alias/id (or 'self') to list 1–2 hop neighbors."},
                "query": {"type": "string", "description": "Optional free-text search across people fields & notes."},
                "inactive_days": {"type": "integer", "description": "Optional filter for dormant contacts with no recorded contact in >= N days."},
                "sort_by": {"type": "string", "enum": ["interaction", "recent", "dormant", "name"], "description": "Sort order (default 'interaction')."},
                "limit": {"type": "integer", "description": "Max people to return (default 20, max 50)."},
            },
        },
    },
    {
        "name": "upsert_person",
        "description": (
            "Atomically create or incrementally update one person in the People & Relationship Graph (memory/people/entities.jsonl). "
            "List fields (aliases, circles, tags, identities) merge cleanly by default without deleting existing values."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "canonical_name": {"type": "string", "description": "Primary display name of the person."},
                "person_id": {"type": "string", "description": "Optional existing person_id when updating a specific record."},
                "aliases": {"type": "array", "items": {"type": "string"}, "description": "Alternative names, nicknames, remarks, or English names."},
                "identities": {
                    "type": "object",
                    "description": "Channel identifiers map, e.g. {\"feishu_open_id\": [\"ou_...\"], \"wechat_id\": [\"wxid_...\"], \"chats\": [\"oc_...\"]}.",
                },
                "circles": {"type": "array", "items": {"type": "string"}, "description": "Social/work circles (e.g. 'work_core', 'client', 'vendor', 'side_project', 'personal')."},
                "org": {"type": "string", "description": "Company or organization."},
                "role": {"type": "string", "description": "Job title or functional role."},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Topic/domain tags."},
                "how_we_met": {"type": "string", "description": "Context of how the user met this person."},
                "communication_style": {
                    "type": "string",
                    "description": (
                        "How I actually talk to this person: salutation, typical message length, call-vs-text preference, "
                        "boundaries, plus 1-2 short verbatim examples of my real phrasing (prefer real examples over generic adjectives)."
                    ),
                },
                "notes": {"type": "string", "description": "Concise factual notes about this person (keep provenance clear)."},
                "profile_path": {"type": "string", "description": "Optional deep dossier path under memory/people/profiles/<slug>.md for top interactive people."},
                "sensitivity": {"type": "string", "enum": ["normal", "private", "local_only"]},
                "confidence": {"type": "string", "enum": ["verified", "inferred"]},
                "last_contact_at": {"type": "string", "description": "Optional ISO-8601 timestamp of most recent contact."},
                "replace_lists": {"type": "boolean", "description": "Set true only to overwrite aliases/circles/tags instead of merging (default false)."},
            },
        },
    },
    {
        "name": "link_relation",
        "description": (
            "Atomically record or update a relationship edge between two people in the People & Relationship Graph "
            "(use 'self' to refer to the user). Always distinguish verified vs inferred confidence."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "from_person": {"type": "string", "description": "Source person_id, unique name/alias, or 'self'."},
                "to_person": {"type": "string", "description": "Target person_id, unique name/alias, or 'self'."},
                "relation_type": {
                    "type": "string",
                    "description": "Concise snake_case relation type (e.g. 'reports_to', 'colleague', 'introduced_by', 'client', 'vendor', 'collaborates_with', 'friend', 'family').",
                },
                "note": {"type": "string", "description": "Short context for this relationship."},
                "evidence": {"type": "string", "description": "Source date/message supporting this relationship."},
                "confidence": {"type": "string", "enum": ["verified", "inferred"]},
                "bidirectional": {"type": "boolean", "description": "Set true for symmetric relations like 'colleague' or 'friend' (default false)."},
            },
            "required": ["from_person", "to_person", "relation_type"],
        },
    },
    {
        "name": "merge_people",
        "description": (
            "Merge two duplicate or cross-channel person entities (e.g. Feishu 'Bowen' and WeChat '孙博文') into one unified entity, "
            "preserving all aliases, identities, interaction counts, and rewriting relation edges. Only call when cross-channel identity is confirmed."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "keep_person_id": {"type": "string", "description": "The primary person_id to keep."},
                "merge_person_id": {"type": "string", "description": "The duplicate person_id to fold into keep_person_id."},
                "reason": {"type": "string", "description": "Evidence/reason confirming they are the same person."},
            },
            "required": ["keep_person_id", "merge_person_id"],
        },
    },
    {
        "name": "resolve_merge_candidate",
        "description": (
            "Resolve a pending cross-channel merge candidate after the user confirms or denies whether two contacts are the same person. "
            "decision='merge' merges them immediately; decision='reject' permanently records they are different people so the system never asks again."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "left_person_id": {"type": "string", "description": "First person_id from the pending candidate."},
                "right_person_id": {"type": "string", "description": "Second person_id from the pending candidate."},
                "decision": {"type": "string", "enum": ["merge", "reject"]},
                "reason": {"type": "string", "description": "Optional note from the user."},
            },
            "required": ["left_person_id", "right_person_id", "decision"],
        },
    },
    {
        "name": "set_chat_policy",
        "description": (
            "Decide and persist how Better Me should ingest future messages from a WeChat or Feishu group chat after understanding its content and value "
            "(or when the user explicitly tells you a group is important/noisy). "
            "policy='full' ingests all messages losslessly into inbox/; "
            "policy='mentions_only' archives quietly (0 tokens) unless user speaks or is @mentioned/replied; "
            "policy='archive_only' archives losslessly (0 tokens) unless the user actively speaks in the group (which auto-reopens for reconsideration)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "enum": ["wechat", "feishu"]},
                "chat_id": {"type": "string", "description": "Group chat_id or WeChat session ID (e.g. '12345@chatroom' or 'oc_xxx')."},
                "chat_name": {"type": "string", "description": "Human-readable group name."},
                "policy": {"type": "string", "enum": ["full", "mentions_only", "archive_only"]},
                "reason": {"type": "string", "description": "Concise reason based on group content, value, or user instruction."},
            },
            "required": ["channel", "chat_id", "chat_name", "policy", "reason"],
        },
    },
    {
        "name": "list_chat_policies",
        "description": "List all persisted WeChat/Feishu group ingestion policies decided so far.",
        "parameters": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "description": "Optional filter: 'wechat' or 'feishu'."},
                "policy": {"type": "string", "description": "Optional filter: 'full', 'mentions_only', or 'archive_only'."},
            },
        },
    },
]


WORKER_TOOL_NAMES = {
    "list_workspace_files",
    "read_file",
    "write_file",
    "search_workspace",
    "sample_my_messages",
    "lookup_person",
    "query_network",
    "web_search",
    "fetch_url",
    "search_feishu_messages",
    "search_feishu_docs",
    "read_feishu_doc",
    "read_feishu_minute",
    "read_feishu_chat",
    "search_wechat_messages",
    "read_wechat_session",
}


class ToolExecutor:
    """Executes tool calls deterministically under hard permission and privacy gates."""

    def __init__(
        self,
        workspace: Workspace,
        config: Config,
        *,
        worker_outputs_only: bool = False,
        worker_runner: Callable[..., dict[str, Any]] | None = None,
        allow_async_worker: bool = False,
        in_live_chat: bool = False,
        seen_hashes: dict[str, str] | None = None,
    ) -> None:
        self.workspace = workspace
        self.config = config
        self.worker_outputs_only = worker_outputs_only
        self._worker_runner = worker_runner
        self._allow_async_worker = allow_async_worker
        self._in_live_chat = in_live_chat
        self._index = TimelineIndex(workspace)
        self._people = PeopleGraph(workspace)
        self._chat_policies = ChatPolicyStore(workspace)
        self._seen_hashes: dict[str, str] = dict(seen_hashes or {})

    def seed_seen_hashes(self, hashes: dict[str, str]) -> None:
        self._seen_hashes.update(hashes)

    def execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self.worker_outputs_only and name not in WORKER_TOOL_NAMES:
            return {
                "ok": False,
                "status": "permission_denied",
                "error": f"Tool {name!r} is forbidden in isolated worker mode.",
            }
        if self._in_live_chat and name == "archive_inbox_item":
            return {
                "ok": False,
                "status": "permission_denied",
                "error": "Tool 'archive_inbox_item' is reserved for background digest wakes and forbidden during live chat.",
            }
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return {
                "ok": False,
                "status": "capability_missing",
                "error": f"Unknown tool: {name}",
            }
        try:
            return handler(**arguments)
        except PermissionDeniedError as exc:
            return {"ok": False, "status": "permission_denied", "error": str(exc)}
        except FileNotFoundError as exc:
            return {"ok": False, "status": "not_found", "error": str(exc)}
        except TypeError as exc:
            err_msg, _ = sanitize_for_model(str(exc), is_local_model=self.config.is_local_model)
            return {"ok": False, "status": "invalid_arguments", "error": err_msg}
        except Exception as exc:  # noqa: BLE001
            err_msg, _ = sanitize_for_model(str(exc), is_local_model=self.config.is_local_model)
            return {"ok": False, "status": "error", "error": err_msg}

    def _tool_list_workspace_files(self, rel_dir: str = ".") -> dict[str, Any]:
        files = self.workspace.list_files(rel_dir)
        return {"ok": True, "files": files, "count": len(files)}

    def _tool_read_file(
        self,
        rel_path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> dict[str, Any]:
        path = safe_resolve(self.workspace.root, rel_path)
        if not path.is_file():
            raise FileNotFoundError(f"File not found: {rel_path}")
        norm_rel = path.relative_to(self.workspace.root).as_posix()
        if not self.config.is_local_model and norm_rel.lower() in (
            "memory/people/entities.jsonl",
            "memory/people/relations.jsonl",
            "memory/people/merge_candidates.jsonl",
        ):
            return {
                "ok": False,
                "status": "privacy_blocked",
                "content": (
                    f"[PRIVACY BLOCKED] Direct raw read of {norm_rel!r} is disabled for cloud models "
                    "to enforce per-person local_only filtering. Use lookup_person / query_network instead."
                ),
            }
        raw_bytes = path.read_bytes()
        raw = raw_bytes.decode("utf-8", errors="replace")
        meta, _ = parse_frontmatter(raw)
        privacy = check_privacy_for_model(meta, is_local_model=self.config.is_local_model, rel_path=rel_path)
        if not privacy.allowed:
            return {"ok": False, "status": "privacy_blocked", "content": privacy.redacted_notice}
        self._seen_hashes[norm_rel] = hashlib.sha256(raw_bytes).hexdigest()

        # Sanitize full file BEFORE line-range or char slicing so multiline PEM keys / secrets spanning cut boundaries never leak
        sanitized_raw, redacted = sanitize_for_model(raw, is_local_model=self.config.is_local_model)
        lines = sanitized_raw.splitlines()
        total_lines = len(lines)
        truncated = False

        if start_line is not None or end_line is not None:
            if start_line is not None and end_line is not None:
                s = max(1, int(start_line))
                e = min(total_lines, max(s, int(end_line)))
            elif start_line is not None:
                s = max(1, int(start_line))
                e = min(total_lines, s + 199)
            else:
                e = min(total_lines, max(1, int(end_line or total_lines)))
                s = max(1, e - 199)
            selected = "\n".join(f"L{i}: {lines[i - 1]}" for i in range(s, e + 1)) if total_lines else ""
            if len(selected) > 60_000:
                selected = selected[:60_000] + "\n\n... [line range truncated at 60000 chars — request a narrower line range]"
                truncated = True
            return {
                "ok": True,
                "path": rel_path,
                "start_line": s,
                "end_line": e,
                "total_lines": total_lines,
                "truncated": truncated or e < total_lines or s > 1,
                "content": selected,
                "secrets_redacted": redacted,
            }

        body = sanitized_raw
        if len(body) > 30000:
            body = body[:30000] + f"\n\n... [truncated at 30000 chars; file has {total_lines} lines — pass start_line/end_line to inspect further]"
            truncated = True
        return {
            "ok": True,
            "path": rel_path,
            "total_lines": total_lines,
            "truncated": truncated,
            "content": body,
            "secrets_redacted": redacted,
        }

    def _tool_write_file(self, rel_path: str, content: str) -> dict[str, Any]:
        target = check_pa_write_allowed(self.workspace.root, rel_path)
        norm_rel = target.relative_to(self.workspace.root).as_posix()
        if self.worker_outputs_only and not norm_rel.startswith("outputs/"):
            raise PermissionDeniedError(
                f"Isolated worker may only write deliverables under outputs/*, not {norm_rel!r}."
            )
        final_content = enforce_pa_provenance_header(content, rel_path=norm_rel)
        with self.workspace.file_lock("workspace"):
            if target.is_file():
                existing_raw = target.read_text(encoding="utf-8", errors="replace")
                existing_meta, _ = parse_frontmatter(existing_raw)
                privacy = check_privacy_for_model(
                    existing_meta, is_local_model=self.config.is_local_model, rel_path=norm_rel
                )
                if not privacy.allowed:
                    return {"ok": False, "status": "privacy_blocked", "content": privacy.redacted_notice}
            if norm_rel in self._seen_hashes:
                current_hash = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else ""
                if current_hash != self._seen_hashes[norm_rel]:
                    return {
                        "ok": False,
                        "status": "concurrent_modification",
                        "error": (
                            f"{norm_rel} was modified concurrently by another session (e.g. live chat or background wake). "
                            f"Call read_file('{norm_rel}') to inspect the latest version and merge your changes cleanly before writing."
                        ),
                    }
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(target, final_content)
            self._seen_hashes[norm_rel] = self.workspace.file_sha256(norm_rel)
        return {"ok": True, "path": norm_rel, "bytes": len(final_content.encode("utf-8"))}

    def _tool_edit_file(self, rel_path: str, old_text: str, new_text: str) -> dict[str, Any]:
        if not old_text:
            return {"ok": False, "status": "invalid_arguments", "error": "old_text must not be empty."}
        target = check_pa_write_allowed(self.workspace.root, rel_path)
        norm_rel = target.relative_to(self.workspace.root).as_posix()
        if self.worker_outputs_only and not norm_rel.startswith("outputs/"):
            raise PermissionDeniedError(
                f"Isolated worker may only edit deliverables under outputs/*, not {norm_rel!r}."
            )
        with self.workspace.file_lock("workspace"):
            if not target.is_file():
                raise FileNotFoundError(f"File not found: {rel_path}")
            current_hash = self.workspace.file_sha256(norm_rel)
            if norm_rel in self._seen_hashes and current_hash != self._seen_hashes[norm_rel]:
                return {
                    "ok": False,
                    "status": "concurrent_modification",
                    "error": (
                        f"{norm_rel} was modified concurrently by another session. "
                        f"Call read_file('{norm_rel}') to inspect the latest content before editing."
                    ),
                }
            current = target.read_text(encoding="utf-8")
            meta, _ = parse_frontmatter(current)
            privacy = check_privacy_for_model(meta, is_local_model=self.config.is_local_model, rel_path=norm_rel)
            if not privacy.allowed:
                return {"ok": False, "status": "privacy_blocked", "content": privacy.redacted_notice}
            occurrences = current.count(old_text)
            if occurrences == 0:
                return {"ok": False, "status": "target_not_found", "error": "old_text not found in file."}
            updated = enforce_pa_provenance_header(current.replace(old_text, new_text), rel_path=norm_rel)
            atomic_write_text(target, updated)
            self._seen_hashes[norm_rel] = self.workspace.file_sha256(norm_rel)
        return {"ok": True, "path": norm_rel, "replacements": occurrences}

    def _tool_search_workspace(
        self,
        query: str,
        scope: str = ".",
        source: str = "",
        actor: str = "",
        days: int = 0,
        date_from: str = "",
        date_to: str = "",
        limit: int = 15,
    ) -> dict[str, Any]:
        hits = self._index.search(
            query,
            scope=scope,
            source=source,
            actor=actor,
            days=days,
            date_from=date_from,
            date_to=date_to,
            limit=limit,
            is_local_model=self.config.is_local_model,
        )
        return {"ok": True, "engine": "sqlite_fts5_chunked", "hits": hits, "count": len(hits)}

    def _tool_archive_inbox_item(self, inbox_rel_path: str) -> dict[str, Any]:
        archived = self.workspace.archive_inbox_file(inbox_rel_path)
        return {"ok": True, "from": inbox_rel_path, "archived_to": archived}

    def _tool_queue_outbox_item(
        self,
        kind: str,
        title: str,
        body: str,
        urgency: str = "normal",
        deliver_after: str = "",
        delivery_mode: str = "push",
        related_thread: str = "",
    ) -> dict[str, Any]:
        if kind not in ("physical_handoff", "decision", "deliverable", "briefing"):
            return {"ok": False, "status": "invalid_arguments", "error": f"Unsupported kind: {kind}"}
        mode = (delivery_mode or "push").strip().lower()
        if mode not in ("push", "on_next_chat"):
            return {"ok": False, "status": "invalid_arguments", "error": f"Unsupported delivery_mode: {delivery_mode}"}
        item = self.workspace.create_outbox_item(
            kind=kind,
            title=title,
            body=body,
            urgency=urgency,
            deliver_after=deliver_after,
            delivery_mode=mode,
            related_thread=related_thread,
        )
        return {
            "ok": True,
            "status": "queued",
            "outbox_id": item.id,
            "delivery_mode": item.delivery_mode,
            "deliver_after": item.deliver_after,
        }

    def _tool_update_outbox_item(
        self,
        item_id: str,
        title: str = "",
        body: str = "",
        deliver_after: str | None = None,
        delivery_mode: str = "",
        urgency: str = "",
    ) -> dict[str, Any]:
        if delivery_mode and delivery_mode not in ("push", "on_next_chat"):
            return {"ok": False, "status": "invalid_arguments", "error": f"Unsupported delivery_mode: {delivery_mode}"}
        try:
            item = self.workspace.update_pending_outbox_item(
                item_id,
                title=title,
                body=body,
                deliver_after=deliver_after,
                delivery_mode=delivery_mode,
                urgency=urgency,
            )
            return {
                "ok": True,
                "status": "updated",
                "outbox_id": item.id,
                "delivery_mode": item.delivery_mode,
                "deliver_after": item.deliver_after,
            }
        except ValueError as exc:
            return {"ok": False, "status": "invalid_state", "error": str(exc)}

    def _tool_cancel_outbox_item(self, item_id: str, reason: str) -> dict[str, Any]:
        try:
            item = self.workspace.cancel_pending_outbox_item(item_id, reason=reason)
            return {"ok": True, "status": "cancelled", "outbox_id": item.id}
        except ValueError as exc:
            return {"ok": False, "status": "invalid_state", "error": str(exc)}

    def _tool_record_outbox_reaction(
        self,
        item_id: str,
        action: str,
        note: str = "",
        deliver_after: str = "",
    ) -> dict[str, Any]:
        try:
            item = self.workspace.record_implicit_outbox_reaction(
                item_id, action=action, note=note, deliver_after=deliver_after
            )
            return {
                "ok": True,
                "status": item.status,
                "outbox_id": item.id,
                "action": action,
                "deliver_after": item.deliver_after,
            }
        except ValueError as exc:
            return {"ok": False, "status": "invalid_arguments", "error": str(exc)}

    def _tool_sample_my_messages(
        self,
        target: str = "",
        channel: str = "",
        circle: str = "",
        limit: int = 10,
    ) -> dict[str, Any]:
        return sample_user_messages(
            self.workspace,
            index=self._index,
            people=self._people,
            target=target,
            channel=channel,
            circle=circle,
            limit=limit,
            is_local_model=self.config.is_local_model,
        )

    def _tool_record_outcome(
        self,
        kind: str,
        topic: str,
        prediction: str,
        actual: str,
        verdict: str,
        predicted_at: str = "",
        lesson: str = "",
    ) -> dict[str, Any]:
        k = (kind or "").strip().lower()
        v = (verdict or "").strip().lower()
        if k not in ("prediction_check", "missed_alert", "voice_check"):
            return {"ok": False, "status": "invalid_arguments", "error": f"Unsupported kind: {kind}"}
        if v not in ("hit", "partial", "miss", "missed_alert"):
            return {"ok": False, "status": "invalid_arguments", "error": f"Unsupported verdict: {verdict}"}
        if k == "missed_alert":
            v = "missed_alert"
        elif v == "missed_alert":
            return {
                "ok": False,
                "status": "invalid_arguments",
                "error": f"verdict='missed_alert' is only valid for kind='missed_alert', not kind={kind!r}",
            }

        def _clean(val: str) -> str:
            txt, _ = sanitize_for_model((val or "").strip(), is_local_model=self.config.is_local_model)
            return txt

        record = {
            "kind": k,
            "topic": _clean(topic)[:120],
            "predicted_at": _clean(predicted_at)[:40],
            "prediction": _clean(prediction)[:800],
            "actual": _clean(actual)[:800],
            "verdict": v,
            "lesson": _clean(lesson)[:500],
        }
        self.workspace.append_telemetry("outcomes", record)

        # Mirror missed_alert into feedback.jsonl so wakeups see symmetric "too noisy" vs "too silent" calibration
        if k == "missed_alert" or v == "missed_alert":
            self.workspace.append_telemetry(
                "feedback",
                {
                    "outbox_id": "",
                    "outbox_kind": "missed_alert",
                    "title": record["topic"],
                    "related_thread": "",
                    "action": "missed_alert",
                    "note": f"漏报自省：{record['lesson'] or record['actual']}"[:400],
                    "implicit": True,
                },
            )
        return {"ok": True, "status": "recorded", "kind": k, "verdict": v, "topic": record["topic"]}

    def _tool_spawn_worker(
        self,
        task: str,
        context: str = "",
        output_filename: str = "",
        async_mode: bool = False,
    ) -> dict[str, Any]:
        if self.worker_outputs_only or self._worker_runner is None:
            return {
                "ok": False,
                "status": "permission_denied",
                "error": "Nested worker spawning is forbidden.",
            }
        return self._worker_runner(
            task=task,
            context=context,
            output_filename=output_filename,
            async_mode=bool(async_mode and self._allow_async_worker),
        )

    def _tool_report_missing_capability(
        self,
        capability: str,
        title: str,
        what_was_prepared: str,
        next_step_for_user: str,
        related_thread: str = "",
        deliver_after: str = "",
    ) -> dict[str, Any]:
        body = (
            f"**受限能力**：{capability}\n\n"
            f"**已完成部分**\n{what_was_prepared}\n\n"
            f"**需要你处理**\n{next_step_for_user}"
        )
        item = self.workspace.create_outbox_item(
            kind="missing_tool",
            title=title,
            body=body,
            urgency="normal",
            deliver_after=deliver_after,
            related_thread=related_thread,
            missing_capability=capability,
        )
        return {
            "ok": True,
            "status": "recorded_missing_capability",
            "outbox_id": item.id,
            "capability": capability,
        }

    def _tool_request_external_action(
        self,
        channel: str,
        target: str,
        summary: str,
        draft_content: str,
        reason: str,
        related_thread: str = "",
        deliver_after: str = "",
    ) -> dict[str, Any]:
        # Hard code-level interception: external actions are NEVER executed directly in Phase 1.
        channel_labels = {
            "feishu": "飞书",
            "wechat": "微信",
            "email": "邮件",
            "calendar": "日历",
            "sms": "短信",
        }
        channel_display = channel_labels.get(channel.strip().lower(), channel.strip() or "外部渠道")
        quoted_draft = "\n".join(f"> {line}" if line.strip() else ">" for line in draft_content.strip().splitlines())
        body = (
            f"**发送对象**：{channel_display} · {target}\n"
            f"**背景**：{reason}\n\n"
            f"**拟发送内容**（未发出，待你确认）：\n{quoted_draft}"
        )
        clean_summary = re.sub(r"^\[待批准外发\]\s*", "", summary.strip())
        already_shown_in_chat = bool(self._in_live_chat and not deliver_after.strip())
        item = self.workspace.create_outbox_item(
            kind="external_action_approval",
            title=clean_summary or f"发{channel_display}给{target}",
            body=body,
            urgency="normal",
            deliver_after=deliver_after,
            related_thread=related_thread,
            draft_payload={"channel": channel, "target": target, "draft_content": draft_content},
            status="delivered" if already_shown_in_chat else "pending",
        )
        return {
            "ok": True,
            "status": "intercepted_for_approval",
            "executed_externally": False,
            "outbox_id": item.id,
            "already_presented_in_chat": already_shown_in_chat,
            "note": (
                "Hard guard intercepted external action; saved as approval draft in outbox/ "
                "(already shown in this chat, so no duplicate outbox card will be pushed — present the draft cleanly in your reply)."
                if already_shown_in_chat
                else "Hard guard intercepted external action; saved as approval draft in outbox/."
            ),
        }

    def _tool_fetch_url(self, url: str) -> dict[str, Any]:
        if not self.config.enable_web_fetch:
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "web_fetch",
                "error": (
                    "web_fetch is disabled (BETTER_ME_ENABLE_WEB_FETCH=false). "
                    "Do not fabricate web contents; call report_missing_capability if this blocks a task."
                ),
            }
        safe_url, pinned_ip = resolve_public_http_url(url)
        pinned_hosts: dict[str, str] = {}
        host_key = (urllib.parse.urlparse(safe_url).hostname or "").strip().lower()
        if host_key:
            pinned_hosts[host_key] = pinned_ip
        try:
            opener = _make_pinned_opener(pinned_hosts)
            req = urllib.request.Request(safe_url, headers={"User-Agent": "BetterMe/0.1 (Mozilla/5.0 compatible)"})
            with opener.open(req, timeout=20) as resp:
                raw = resp.read(300_000).decode("utf-8", errors="replace")
            cleaned = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw)
            cleaned = re.sub(r"(?s)<[^>]+>", "\n", cleaned)
            cleaned = html.unescape(cleaned)
            lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
            text_all = "\n".join(lines)
            safe_all, redacted = sanitize_for_model(text_all, is_local_model=self.config.is_local_model)
            safe_preview = safe_all[:12000]
            return {
                "ok": True,
                "url": safe_url,
                "status_code": resp.status,
                "content_preview": safe_preview,
                "secrets_redacted": redacted,
            }
        except PermissionDeniedError:
            raise
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            safe_err, _ = sanitize_for_model(str(exc), is_local_model=self.config.is_local_model)
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "web_fetch",
                "error": f"Failed to fetch URL: {safe_err}",
            }

    def _tool_web_search(self, query: str, limit: int = 5) -> dict[str, Any]:
        if not self.config.enable_web_fetch:
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "web_search",
                "error": "web_search requires BETTER_ME_ENABLE_WEB_FETCH=true.",
            }
        q = query.strip()
        if not q:
            return {"ok": False, "status": "invalid_arguments", "error": "Empty query."}
        max_res = max(1, min(10, int(limit or 5)))
        url = f"https://html.duckduckgo.com/html/?{urllib.parse.urlencode({'q': q})}"
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"},
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                page = resp.read(300_000).decode("utf-8", errors="replace")
            links = re.findall(
                r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
                page,
                flags=re.S | re.I,
            )
            snippets = re.findall(
                r'class="result__snippet"[^>]*>(.*?)</(?:a|div|span)>',
                page,
                flags=re.S | re.I,
            )
            results: list[dict[str, str]] = []
            for idx, (href, raw_title) in enumerate(links[:max_res]):
                parsed = urllib.parse.urlparse(href)
                qs = urllib.parse.parse_qs(parsed.query)
                real_url = (qs.get("uddg") or [href])[0]
                title = html.unescape(re.sub(r"<[^>]+>", "", raw_title)).strip()
                snip = (
                    html.unescape(re.sub(r"<[^>]+>", "", snippets[idx])).strip()
                    if idx < len(snippets)
                    else ""
                )
                results.append({"title": title, "url": real_url, "snippet": snip[:300]})
            safe_results = self._sanitize_dict_strings(results)
            return {"ok": True, "query": q, "count": len(safe_results), "results": safe_results}
        except (urllib.error.URLError, TimeoutError) as exc:
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "web_search",
                "error": f"Web search unavailable: {exc}",
            }

    def _sanitize_dict_strings(self, obj: Any) -> Any:
        if isinstance(obj, str):
            clean, _ = sanitize_for_model(obj, is_local_model=self.config.is_local_model)
            return clean
        if isinstance(obj, list):
            return [self._sanitize_dict_strings(x) for x in obj]
        if isinstance(obj, dict):
            return {k: self._sanitize_dict_strings(v) for k, v in obj.items()}
        return obj

    def _get_authorized_feishu(self) -> FeishuConnector | None:
        conn = FeishuConnector(self.workspace, self.config)
        if not (conn.is_configured() and conn.is_authorized()):
            return None
        return conn

    def _tool_search_feishu_messages(self, query: str, days: int = 90, limit: int = 15) -> dict[str, Any]:
        conn = self._get_authorized_feishu()
        if conn is None:
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "feishu_oauth",
                "error": "Feishu is not authorized yet.",
            }
        try:
            return self._sanitize_dict_strings(conn.search_messages_for_pa(query, days=days, limit=limit))
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "feishu_search_message",
                "error": str(exc),
            }

    def _tool_search_feishu_docs(self, query: str = "", limit: int = 15) -> dict[str, Any]:
        conn = FeishuConnector(self.workspace, self.config)
        return self._sanitize_dict_strings(conn.search_docs_for_pa(query=query, limit=limit))

    def _tool_read_feishu_doc(self, doc_token_or_url: str) -> dict[str, Any]:
        conn = self._get_authorized_feishu()
        if conn is None:
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "feishu_oauth",
                "error": "Feishu is not authorized yet.",
            }
        try:
            return self._sanitize_dict_strings(conn.read_doc_for_pa(doc_token_or_url))
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "feishu_read_doc",
                "error": str(exc),
            }

    def _tool_read_feishu_minute(self, minute_token_or_url: str) -> dict[str, Any]:
        conn = self._get_authorized_feishu()
        if conn is None:
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "feishu_oauth",
                "error": "Feishu is not authorized yet.",
            }
        try:
            return self._sanitize_dict_strings(conn.read_minute_for_pa(minute_token_or_url))
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "feishu_read_minute",
                "error": str(exc),
            }

    def _tool_read_feishu_chat(self, chat_id: str, hours: int = 168, limit: int = 50) -> dict[str, Any]:
        conn = self._get_authorized_feishu()
        if conn is None:
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "feishu_oauth",
                "error": "Feishu is not authorized yet.",
            }
        try:
            return self._sanitize_dict_strings(conn.read_chat_history_for_pa(chat_id, hours=hours, limit=limit))
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "feishu_read_chat",
                "error": str(exc),
            }

    def _get_ready_wechat(self) -> WeChatConnector | None:
        conn = WeChatConnector(self.workspace, self.config)
        if not conn.is_ready():
            return None
        return conn

    def _check_wechat_cloud_privacy(self) -> dict[str, Any] | None:
        privacy = check_privacy_for_model(
            {"sensitivity": self.config.wechat_sensitivity},
            is_local_model=self.config.is_local_model,
            rel_path="wechat:im",
        )
        if not privacy.allowed:
            return {"ok": False, "status": "privacy_blocked", "error": privacy.redacted_notice}
        return None

    def _tool_search_wechat_messages(
        self,
        query: str,
        days: int = 90,
        limit: int = 15,
        session: str = "",
    ) -> dict[str, Any]:
        blocked = self._check_wechat_cloud_privacy()
        if blocked is not None:
            return blocked
        conn = self._get_ready_wechat()
        if conn is None:
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "wechat_readonly",
                "error": "WeChat read-only connector is not enabled or not synced yet.",
            }
        try:
            return self._sanitize_dict_strings(
                conn.search_messages_for_pa(query, days=days, limit=limit, session=session)
            )
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "wechat_search_message",
                "error": str(exc),
            }

    def _tool_read_wechat_session(
        self,
        session_or_name: str,
        hours: int = 168,
        limit: int = 50,
    ) -> dict[str, Any]:
        blocked = self._check_wechat_cloud_privacy()
        if blocked is not None:
            return blocked
        conn = self._get_ready_wechat()
        if conn is None:
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "wechat_readonly",
                "error": "WeChat read-only connector is not enabled or not synced yet.",
            }
        try:
            return self._sanitize_dict_strings(
                conn.read_session_for_pa(session_or_name, hours=hours, limit=limit)
            )
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "wechat_read_session",
                "error": str(exc),
            }

    # ── Scalable People & Relationship Graph Tools ──────────────────────

    def _tool_lookup_person(
        self,
        query: str,
        depth: int = 1,
        include_timeline: bool = True,
        timeline_limit: int = 10,
    ) -> dict[str, Any]:
        return self._people.lookup_person(
            query,
            depth=depth,
            include_timeline=include_timeline,
            timeline_limit=timeline_limit,
            is_local_model=self.config.is_local_model,
        )

    def _tool_query_network(
        self,
        circle: str = "",
        org: str = "",
        tag: str = "",
        connected_to: str = "",
        query: str = "",
        inactive_days: int = 0,
        sort_by: str = "interaction",
        limit: int = 20,
    ) -> dict[str, Any]:
        return self._people.query_network(
            circle=circle,
            org=org,
            tag=tag,
            connected_to=connected_to,
            query=query,
            inactive_days=inactive_days,
            sort_by=sort_by,
            limit=limit,
            is_local_model=self.config.is_local_model,
        )

    def _tool_upsert_person(
        self,
        canonical_name: str = "",
        person_id: str = "",
        aliases: list[str] | None = None,
        identities: dict[str, Any] | None = None,
        circles: list[str] | None = None,
        org: str | None = None,
        role: str | None = None,
        tags: list[str] | None = None,
        how_we_met: str | None = None,
        communication_style: str | None = None,
        notes: str | None = None,
        profile_path: str | None = None,
        sensitivity: str | None = None,
        confidence: str | None = None,
        last_contact_at: str | None = None,
        replace_lists: bool = False,
    ) -> dict[str, Any]:
        if self.worker_outputs_only:
            raise PermissionDeniedError("Isolated worker cannot mutate the People Graph.")
        ent, created = self._people.upsert_person(
            canonical_name=canonical_name,
            person_id=person_id,
            aliases=aliases,
            identities=identities,
            circles=circles,
            org=org,
            role=role,
            tags=tags,
            how_we_met=how_we_met,
            communication_style=communication_style,
            notes=notes,
            profile_path=profile_path,
            sensitivity=sensitivity,
            source="pa",
            confidence=confidence,
            last_contact_at=last_contact_at,
            replace_lists=replace_lists,
            is_local_model=self.config.is_local_model,
        )
        privacy = check_privacy_for_model(
            {"sensitivity": ent.sensitivity},
            is_local_model=self.config.is_local_model,
            rel_path=f"memory/people/{ent.id}",
        )
        if not privacy.allowed:
            return {"ok": False, "status": "privacy_blocked", "content": privacy.redacted_notice}
        return {
            "ok": True,
            "status": "created" if created else "updated",
            "person": self._sanitize_dict_strings(ent.to_dict()),
        }

    def _tool_link_relation(
        self,
        from_person: str,
        to_person: str,
        relation_type: str,
        note: str = "",
        evidence: str = "",
        confidence: str = "inferred",
        bidirectional: bool = False,
    ) -> dict[str, Any]:
        if self.worker_outputs_only:
            raise PermissionDeniedError("Isolated worker cannot mutate the People Graph.")
        rels = self._people.link_relation(
            from_person=from_person,
            to_person=to_person,
            relation_type=relation_type,
            note=note,
            evidence=evidence,
            confidence=confidence,
            source="pa",
            bidirectional=bidirectional,
            is_local_model=self.config.is_local_model,
        )
        return {
            "ok": True,
            "status": "linked",
            "relations": self._sanitize_dict_strings([r.to_dict() for r in rels]),
        }

    def _tool_merge_people(
        self,
        keep_person_id: str,
        merge_person_id: str,
        reason: str = "",
    ) -> dict[str, Any]:
        if self.worker_outputs_only:
            raise PermissionDeniedError("Isolated worker cannot mutate the People Graph.")
        res = self._people.merge_people(
            keep_person_id=keep_person_id,
            merge_person_id=merge_person_id,
            reason=reason,
            is_local_model=self.config.is_local_model,
        )
        return {"ok": True, "status": "merged", **self._sanitize_dict_strings(res)}

    def _tool_resolve_merge_candidate(
        self,
        left_person_id: str,
        right_person_id: str,
        decision: str,
        reason: str = "",
    ) -> dict[str, Any]:
        if self.worker_outputs_only:
            raise PermissionDeniedError("Isolated worker cannot mutate the People Graph.")
        res = self._people.resolve_merge_candidate(
            left_person_id=left_person_id,
            right_person_id=right_person_id,
            decision=decision,
            reason=reason,
            is_local_model=self.config.is_local_model,
        )
        return self._sanitize_dict_strings(res)

    def _tool_set_chat_policy(
        self,
        channel: str,
        chat_id: str,
        chat_name: str,
        policy: str,
        reason: str = "",
    ) -> dict[str, Any]:
        if self.worker_outputs_only:
            raise PermissionDeniedError("Isolated worker cannot mutate chat policies.")
        entry = self._chat_policies.set_policy(
            channel=channel,
            chat_id=chat_id,
            chat_name=chat_name,
            policy=policy,
            reason=reason,
            updated_by="user" if self._in_live_chat else "pa",
        )
        return {
            "ok": True,
            "status": "policy_saved",
            "policy": self._sanitize_dict_strings(entry.to_dict()),
        }

    def _tool_list_chat_policies(self, channel: str = "", policy: str = "") -> dict[str, Any]:
        rows = self._chat_policies.list_policies(channel=channel, policy=policy)
        return {
            "ok": True,
            "count": len(rows),
            "policies": self._sanitize_dict_strings(rows),
        }


def serialize_tool_result(result: dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False)
