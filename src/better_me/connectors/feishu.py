"""Feishu (Lark CN) connector: User OAuth + IM / Calendar / Docs / Minutes sync + Bot DM push/reply."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import difflib
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
import zipfile

from better_me.chat_policy import ChatPolicyStore, route_group_messages
from better_me.config import Config
from better_me.ingest import ingest_text
from better_me.ocr import ocr_image_bytes
from better_me.workspace import OutboxItem, Workspace, atomic_write_text


FEISHU_API_BASE = "https://open.feishu.cn/open-apis"
FEISHU_AUTHORIZE_URL = "https://accounts.feishu.cn/open-apis/authen/v1/authorize"

# Default user-level OAuth scopes requested during authorization.
# Note: Only scopes enabled & approved in Feishu Developer Console are granted.
DEFAULT_OAUTH_SCOPES = [
    "offline_access",
    "contact:user.base:readonly",
    "im:chat:readonly",
    "im:message:readonly",
    "im:message.p2p_msg:get_as_user",
    "im:message.group_msg:get_as_user",
    "search:message",
    "calendar:calendar:readonly",
    "drive:drive:readonly",
    "docx:document:readonly",
    "wiki:wiki:readonly",
    "minutes:minutes:readonly",
    "minutes:minutes.basic:read",
    "minutes:minutes.transcript:export",
]

_MINUTE_URL_RE = re.compile(
    r"https?://[A-Za-z0-9.-]*(?:feishu\.cn|larksuite\.com|larkoffice\.com)/minutes/([A-Za-z0-9_-]{8,})",
    re.I,
)

_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_LEGACY_PA_FOOTER_RE = re.compile(
    r"\n*\s*[（(]直接在这里回复即可把结果或指令反馈给\s*PA[^）)]*[）)]\s*$"
)
_REDUNDANT_TITLE_PREFIX_RE = re.compile(
    r"^(?:【Better Me[^】]*】|\[Better Me[^\]]*\]|\[待批准外发\]|【待批准外发】)\s*"
)
_MARKDOWN_SIGNAL_RE = re.compile(
    r"\*\*[^*\n]+\*\*|^#{1,6}\s+|```|`[^`\n]+`|^\s*[-*]\s+|^\s*\d+\.\s+|^\s*>\s+|\[[^\]\n]+\]\(https?://[^)\s]+\)|^---+\s*$",
    re.MULTILINE,
)

_OUTBOX_KIND_CARD_META: dict[str, tuple[str, str, str]] = {
    # kind -> (Chinese badge label, default header template color, default tag color)
    "decision": ("需拍板", "orange", "orange"),
    "external_action_approval": ("外发待确认", "yellow", "yellow"),
    "physical_handoff": ("线下提醒", "turquoise", "turquoise"),
    "deliverable": ("成品交付", "blue", "blue"),
    "briefing": ("成品交付", "blue", "blue"),
    "missing_tool": ("能力缺口", "grey", "neutral"),
}

_FEISHU_CARD_BODY_MAX_BYTES = 24_000


def normalize_feishu_markdown(text: str) -> str:
    """Clean internal artifacts and normalize Markdown so Feishu Card 2.0 renders it cleanly."""
    if not text:
        return ""
    cleaned = _THINK_TAG_RE.sub("", text)
    cleaned = cleaned.replace("</think>", "").strip()
    cleaned = _LEGACY_PA_FOOTER_RE.sub("", cleaned).strip()
    cleaned = re.sub(r"(?m)(?<!\n)\n(---+)\n", r"\n\n\1\n\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def markdown_to_plain_text(text: str) -> str:
    """Convert Markdown into clean, readable plain text with zero raw formatting symbols."""
    cleaned = normalize_feishu_markdown(text)
    if not cleaned:
        return ""
    cleaned = re.sub(r"(?m)^```[A-Za-z0-9_+-]*\s*$", "", cleaned)
    cleaned = re.sub(r"(?m)^#{1,6}\s+", "", cleaned)
    cleaned = re.sub(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)", r"\1 (\2)", cleaned)
    cleaned = re.sub(r"</?(?:font|link)\b[^>]*>", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\*\*(.+?)\*\*", r"\1", cleaned)
    cleaned = re.sub(r"__(.+?)__", r"\1", cleaned)
    cleaned = re.sub(r"~~(.+?)~~", r"\1", cleaned)
    cleaned = re.sub(r"`([^`\n]+)`", r"\1", cleaned)
    cleaned = re.sub(r"(?m)^>\s?", "  ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def has_markdown_syntax(text: str) -> bool:
    """Return True when text uses Markdown constructs that benefit from Card 2.0 rendering."""
    return bool(text and _MARKDOWN_SIGNAL_RE.search(text))


def _truncate_utf8(text: str, max_bytes: int, suffix: str = "\n\n…（内容较长，已截断）") -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    budget = max(64, max_bytes - len(suffix_bytes))
    trimmed = raw[:budget].decode("utf-8", errors="ignore").rstrip()
    return trimmed + suffix


def build_outbox_card(item: OutboxItem) -> dict[str, Any]:
    """Build a clean Feishu Card JSON 2.0 payload for a proactive outbox notification."""
    kind_label, default_tpl, tag_color = _OUTBOX_KIND_CARD_META.get(
        item.kind, ("提醒", "blue", "blue")
    )
    urgency = (item.urgency or "normal").strip().lower()
    if urgency == "high":
        header_template = "red" if item.kind == "decision" else "orange"
    else:
        header_template = default_tpl

    clean_title = _REDUNDANT_TITLE_PREFIX_RE.sub("", (item.title or "").strip()).strip()
    if not clean_title:
        clean_title = kind_label
    if len(clean_title) > 80:
        clean_title = clean_title[:79].rstrip() + "…"

    tags: list[dict[str, Any]] = [
        {
            "tag": "text_tag",
            "text": {"tag": "plain_text", "content": kind_label},
            "color": "red" if (urgency == "high" and item.kind == "decision") else tag_color,
        }
    ]
    if urgency == "high":
        tags.append(
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": "高优"},
                "color": "red",
            }
        )

    body_md = _truncate_utf8(normalize_feishu_markdown(item.body), _FEISHU_CARD_BODY_MAX_BYTES)
    return {
        "schema": "2.0",
        "header": {
            "title": {"tag": "plain_text", "content": clean_title},
            "template": header_template,
            "text_tag_list": tags,
        },
        "body": {
            "elements": [
                {
                    "tag": "markdown",
                    "content": body_md or clean_title,
                }
            ]
        },
    }


def build_chat_card(markdown_text: str) -> dict[str, Any]:
    """Build a clean, headerless Feishu Card JSON 2.0 payload for formatted chat replies."""
    body_md = _truncate_utf8(normalize_feishu_markdown(markdown_text), _FEISHU_CARD_BODY_MAX_BYTES)
    return {
        "schema": "2.0",
        "body": {
            "elements": [
                {
                    "tag": "markdown",
                    "content": body_md,
                }
            ]
        },
    }


def _is_retryable_feishu_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in (
            "feishu network error",
            "http 500",
            "http 502",
            "http 503",
            "http 504",
            "http 429",
            "timed out",
            "timeout",
            "temporary failure",
            "connection reset",
            "remote end closed",
        )
    )


def extract_minute_tokens(text: str) -> list[str]:
    """Extract unique Feishu Minutes tokens from URLs appearing in messages or docs."""
    if not text:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for m in _MINUTE_URL_RE.finditer(text):
        tok = m.group(1).strip()
        if tok and tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def _format_duration_ms(raw_duration: Any) -> str:
    try:
        val = int(str(raw_duration or "0").strip())
    except (ValueError, TypeError):
        return ""
    if val <= 0:
        return ""
    # Feishu Minutes API returns duration in milliseconds (fallback if already seconds)
    total_sec = val // 1000 if val >= 1000 else val
    mins, secs = divmod(total_sec, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours} 小时 {mins} 分 {secs} 秒"
    if mins:
        return f"{mins} 分 {secs} 秒"
    return f"{secs} 秒"

HttpCallable = Callable[[str, str, dict[str, str], dict[str, Any] | None], dict[str, Any]]
BytesHttpCallable = Callable[[str, dict[str, str]], bytes]


def _default_http_bytes(url: str, headers: dict[str, str]) -> bytes:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=25) as resp:
        return resp.read(5_000_000)


def _extract_image_key(raw_content: str) -> str:
    try:
        obj = json.loads(raw_content) if raw_content else {}
        return str(obj.get("image_key", "")).strip()
    except json.JSONDecodeError:
        return ""


def _extract_file_info(raw_content: str) -> tuple[str, str]:
    try:
        obj = json.loads(raw_content) if raw_content else {}
        return str(obj.get("file_key", "")).strip(), str(obj.get("file_name", "")).strip()
    except json.JSONDecodeError:
        return "", ""


_TEXT_ATTACHMENT_EXTS = {
    ".md",
    ".markdown",
    ".txt",
    ".json",
    ".yaml",
    ".yml",
    ".csv",
    ".tsv",
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".html",
    ".htm",
    ".xml",
    ".sql",
    ".sh",
    ".toml",
    ".ini",
    ".cfg",
    ".log",
    ".rst",
    ".tex",
}


def _decode_text_bytes(raw_bytes: bytes) -> str:
    for enc in ("utf-8", "utf-8-sig", "gb18030"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _read_zip_entry_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo | str, max_bytes: int) -> bytes | None:
    """Read a ZIP member via streaming with a hard byte cap (immune to forged info.file_size zip bombs)."""
    try:
        with zf.open(info, "r") as zfh:
            data = zfh.read(max_bytes + 1)
            if len(data) > max_bytes:
                return None
            return data
    except (KeyError, RuntimeError, zipfile.BadZipFile, OSError):
        return None


def _extract_docx_text(raw_bytes: bytes, *, max_chars: int = 12_000, max_xml_bytes: int = 4_000_000) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            if "word/document.xml" not in zf.namelist():
                return ""
            xml_bytes = _read_zip_entry_bounded(zf, "word/document.xml", max_xml_bytes)
            if xml_bytes is None:
                return ""
    except (zipfile.BadZipFile, KeyError, RuntimeError):
        return ""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return ""
    paragraphs: list[str] = []
    for p in root.iter():
        if p.tag.endswith("}p") or p.tag == "p":
            texts = [el.text for el in p.iter() if (el.tag.endswith("}t") or el.tag == "t") and el.text]
            line = "".join(texts).strip()
            if line:
                paragraphs.append(line)
    out = "\n".join(paragraphs).strip()
    if len(out) > max_chars:
        return out[:max_chars] + "\n... [docx 正文已截断]"
    return out


def extract_attachment_text(
    file_name: str,
    raw_bytes: bytes,
    *,
    max_chars: int = 16_000,
    max_zip_entries: int = 20,
    max_uncompressed_bytes: int = 2_000_000,
) -> str:
    """Safely extract readable text from plain-text, .docx, or .zip attachments (zero external deps)."""
    if not raw_bytes:
        return ""
    ext = Path(file_name or "").suffix.lower()

    if ext == ".docx":
        return _extract_docx_text(raw_bytes, max_chars=max_chars)

    if ext in _TEXT_ATTACHMENT_EXTS:
        txt = _decode_text_bytes(raw_bytes).strip()
        if len(txt) > max_chars:
            return txt[:max_chars] + "\n... [文件正文已截断]"
        return txt

    if ext == ".zip":
        try:
            zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
        except zipfile.BadZipFile:
            return ""
        with zf:
            valid_infos: list[zipfile.ZipInfo] = []
            for info in zf.infolist():
                if info.is_dir():
                    continue
                name = info.filename
                if (
                    name.startswith("/")
                    or ".." in Path(name).parts
                    or name.startswith("__MACOSX/")
                    or Path(name).name == ".DS_Store"
                ):
                    continue
                valid_infos.append(info)
            if not valid_infos:
                return ""

            manifest = [f"- {info.filename} ({max(1, info.file_size // 1024)} KB)" for info in valid_infos[:40]]
            parts: list[str] = ["[压缩包目录]\n" + "\n".join(manifest)]
            if len(valid_infos) > 40:
                parts.append(f"... 共 {len(valid_infos)} 个文件")

            total_uncompressed = 0
            extracted_count = 0
            used_chars = len(parts[0])

            for info in valid_infos:
                if extracted_count >= max_zip_entries or used_chars >= max_chars:
                    break
                entry_ext = Path(info.filename).suffix.lower()
                if entry_ext not in _TEXT_ATTACHMENT_EXTS and entry_ext != ".docx":
                    continue
                remaining_budget = max_uncompressed_bytes - total_uncompressed
                if remaining_budget <= 0:
                    break
                entry_bytes = _read_zip_entry_bounded(zf, info, remaining_budget)
                if entry_bytes is None:
                    continue
                total_uncompressed += len(entry_bytes)
                remaining = max(500, max_chars - used_chars)
                snippet = (
                    _extract_docx_text(entry_bytes, max_chars=remaining)
                    if entry_ext == ".docx"
                    else _decode_text_bytes(entry_bytes).strip()[:remaining]
                )
                if snippet:
                    block = f"\n--- 压缩包内文件: {info.filename} ---\n{snippet}"
                    parts.append(block)
                    used_chars += len(block)
                    extracted_count += 1

            combined = "\n".join(parts).strip()
            if len(combined) > max_chars:
                return combined[:max_chars] + "\n... [压缩包抽取内容已截断]"
            return combined

    return ""


def _default_http_json(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None = None,
    *,
    max_retries: int = 2,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req_headers = dict(headers)
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
    attempts = max(1, int(max_retries) + 1)
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code in (429, 502, 503, 504) and attempt + 1 < attempts:
                sleep_fn(1.0 * (2**attempt))
                continue
            try:
                err_json = json.loads(body)
                code = err_json.get("code", exc.code)
                msg = err_json.get("msg") or err_json.get("error_description") or body[:300]
                raise RuntimeError(f"Feishu API error (HTTP {exc.code}, code={code}): {msg}") from exc
            except json.JSONDecodeError:
                raise RuntimeError(f"Feishu HTTP {exc.code}: {body[:400]}") from exc
        except (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError, OSError) as exc:
            if attempt + 1 < attempts:
                sleep_fn(1.0 * (2**attempt))
                continue
            raise RuntimeError(f"Feishu network error: {exc}") from exc
    raise RuntimeError("Feishu network error: exhausted retries")


def _extract_message_text(msg_type: str, raw_content: str) -> str:
    """Decode Feishu message body JSON into clean readable text."""
    try:
        obj = json.loads(raw_content) if raw_content else {}
    except json.JSONDecodeError:
        return raw_content.strip()

    if msg_type == "text":
        return str(obj.get("text", "")).strip()

    if msg_type == "post":
        # Rich-text post: collect title + paragraph text elements
        lines: list[str] = []
        body = obj
        if "zh_cn" in obj and isinstance(obj["zh_cn"], dict):
            body = obj["zh_cn"]
        elif "en_us" in obj and isinstance(obj["en_us"], dict):
            body = obj["en_us"]
        if body.get("title"):
            lines.append(str(body["title"]))
        for row in body.get("content") or []:
            if not isinstance(row, list):
                continue
            row_txt = "".join(
                str(el.get("text") or el.get("user_name") or el.get("href") or "")
                for el in row
                if isinstance(el, dict)
            ).strip()
            if row_txt:
                lines.append(row_txt)
        return "\n".join(lines).strip() or raw_content[:200]

    if not isinstance(obj, dict):
        return f"[{msg_type}] {raw_content[:240]}".strip()

    if msg_type == "interactive":
        header = obj.get("header") if isinstance(obj.get("header"), dict) else {}
        hdr_title = header.get("title") if isinstance(header.get("title"), dict) else {}
        title = obj.get("title") or hdr_title.get("content", "")
        mtoks = extract_minute_tokens(raw_content)
        suffix = (" " + " ".join(f"https://feishu.cn/minutes/{t}" for t in mtoks)) if mtoks else ""
        return f"[卡片消息] {title or raw_content[:180]}{suffix}".strip()

    if msg_type in ("file", "image", "audio", "media"):
        name = obj.get("file_name") or obj.get("image_key") or obj.get("file_key") or ""
        return f"[{msg_type}] {name}".strip()

    return f"[{msg_type}] {raw_content[:240]}".strip()


def _format_unix_ts(ts_raw: str | int | float | None) -> str:
    if not ts_raw:
        return ""
    try:
        val = int(str(ts_raw))
        if val > 10_000_000_000:  # milliseconds
            val = val // 1000
        return datetime.fromtimestamp(val, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError, OSError):
        return str(ts_raw)


class FeishuConnector:
    """Manages Feishu OAuth tokens, incremental data sync into inbox/, and Bot DM push."""

    name: str = "feishu"

    def __init__(
        self,
        workspace: Workspace,
        config: Config,
        *,
        http_fn: HttpCallable | None = None,
        bytes_http_fn: BytesHttpCallable | None = None,
        ocr_fn: Callable[[bytes], str] | None = None,
    ) -> None:
        self.workspace = workspace
        self.config = config
        self._http: HttpCallable = http_fn or _default_http_json
        self._http_bytes: BytesHttpCallable = bytes_http_fn or _default_http_bytes
        self._ocr_fn = ocr_fn
        self.on_inbox_event: Callable[[], None] | None = None
        self._tenant_token: str = ""
        self._tenant_expires_at: float = 0.0
        self._relay_app_id_cache: str = ""

    @property
    def state_dir(self) -> Path:
        d = self.workspace.root / ".state"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def token_path(self) -> Path:
        return self.state_dir / "feishu_tokens.json"

    @property
    def sync_state_path(self) -> Path:
        return self.state_dir / "feishu_sync_state.json"

    @property
    def doc_index_path(self) -> Path:
        return self.state_dir / "feishu_doc_index.json"

    @property
    def doc_baselines_dir(self) -> Path:
        return self.state_dir / "doc_baselines"

    def load_doc_index(self) -> dict[str, dict[str, Any]]:
        if not self.doc_index_path.is_file():
            return {}
        try:
            data = json.loads(self.doc_index_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}

    def _update_doc_index(self, entries: dict[str, dict[str, Any]]) -> None:
        if not entries:
            return
        with self.workspace.file_lock("feishu_doc_index"):
            current = self.load_doc_index()
            for tok, meta in entries.items():
                prev = current.get(tok)
                if isinstance(prev, dict):
                    merged = dict(prev)
                    for k, v in meta.items():
                        if v != "" and v is not None:
                            merged[k] = v
                    current[tok] = merged
                else:
                    current[tok] = dict(meta)
            self.state_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self.doc_index_path, json.dumps(current, ensure_ascii=False, indent=2))

    def _baseline_path(self, doc_token: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", doc_token.strip()) or "doc"
        return self.doc_baselines_dir / f"{safe}.txt"

    def _load_doc_baseline(self, doc_token: str) -> str | None:
        p = self._baseline_path(doc_token)
        if not p.is_file():
            return None
        try:
            return p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def _save_doc_baseline(self, doc_token: str, content: str) -> None:
        self.doc_baselines_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self._baseline_path(doc_token), content[:100_000])

    @staticmethod
    def _compute_doc_diff(old_text: str, new_text: str, *, max_chars: int = 4000) -> tuple[str, int, int]:
        old_lines = [ln.rstrip() for ln in old_text.splitlines()]
        new_lines = [ln.rstrip() for ln in new_text.splitlines()]
        if old_lines == new_lines:
            return "", 0, 0
        raw_diff = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile="上次版本",
                tofile="本次更新",
                n=1,
                lineterm="",
            )
        )
        added = sum(1 for ln in raw_diff if ln.startswith("+") and not ln.startswith("+++"))
        removed = sum(1 for ln in raw_diff if ln.startswith("-") and not ln.startswith("---"))
        if added == 0 and removed == 0:
            return "", 0, 0
        compact_lines: list[str] = []
        for ln in raw_diff:
            if ln.startswith(" ") and len(ln) > 160:
                compact_lines.append(ln[:160] + "…")
            else:
                compact_lines.append(ln)
        body = "\n".join(compact_lines)
        if len(body) > max_chars:
            body = body[:max_chars].rstrip() + "\n...（变更较长，已截断；如需查看完整正文请调用 read_feishu_doc）"
        return body, added, removed

    def _build_doc_inbox_payload(
        self,
        *,
        kind_label: str,
        display_path: str,
        doc_token: str,
        doc_url: str,
        modified_ts: int,
        content: str,
        extra_meta_lines: list[str] | None = None,
        save_baseline: bool = True,
    ) -> tuple[str | None, str]:
        """Compare against silent local baseline: emit compact diff on updates, or short index preview on first sight.

        Returns (inbox_markdown_or_None_if_unchanged, short_snippet).
        """
        snippet = re.sub(r"\s+", " ", content).strip()[:240]
        prev = self._load_doc_baseline(doc_token)
        if save_baseline:
            self._save_doc_baseline(doc_token, content)

        meta_lines = [
            f"- 链接：{doc_url}",
            f"- doc_token: `{doc_token}`",
            f"- 更新时间：{_format_unix_ts(modified_ts)}",
        ]
        if extra_meta_lines:
            meta_lines.extend(extra_meta_lines)

        if prev is not None:
            diff_text, added, removed = self._compute_doc_diff(prev, content)
            if not diff_text:
                return None, snippet
            meta_lines.append(
                f"- 变更统计：+{added} 行 / -{removed} 行（按需调用 `read_feishu_doc(\"{doc_url}\")` 查看完整最新正文）"
            )
            md = (
                f"# {kind_label}更新：{display_path}\n\n"
                + "\n".join(meta_lines)
                + f"\n\n## 本次变更内容（Diff）\n```diff\n{diff_text}\n```"
            )
            return md, snippet

        # First sight: keep short docs inline, and keep long docs to a lightweight 600-char index preview!
        if len(content) <= 800:
            preview_block = content
            meta_lines.append(f"- 字数：{len(content)} 字（已建立本地目录索引与变更基线）")
        else:
            preview_block = (
                content[:600].rstrip()
                + f"\n\n…（正文共 {len(content)} 字，已省略以节省上下文；如与我相关，请按需调用 `read_feishu_doc(\"{doc_url}\")` 读取完整最新正文）"
            )
            meta_lines.append(f"- 字数：{len(content)} 字（仅收录目录索引与前段预览，已建立变更基线）")

        md = f"# {kind_label}：{display_path}\n\n" + "\n".join(meta_lines) + f"\n\n{preview_block}"
        return md, snippet

    @property
    def bot_dm_state_path(self) -> Path:
        """Separate state file for real-time Bot DM cursor to avoid concurrent write races with background sync."""
        return self.state_dir / "feishu_bot_dm_state.json"

    def uses_relay(self) -> bool:
        return bool(self.config.feishu_relay_url)

    def _relay_headers(self, user_token: str = "") -> dict[str, str]:
        headers: dict[str, str] = {}
        if user_token:
            headers["Authorization"] = f"Bearer {user_token}"
        if self.config.feishu_relay_secret:
            headers["X-Relay-Secret"] = self.config.feishu_relay_secret
        return headers

    def _effective_app_id(self) -> str:
        if self.config.feishu_app_id:
            return self.config.feishu_app_id
        if self._relay_app_id_cache:
            return self._relay_app_id_cache
        if self.uses_relay():
            info = self._http("GET", f"{self.config.feishu_relay_url}/health", {}, None)
            aid = str(info.get("app_id", "")).strip()
            if aid:
                self._relay_app_id_cache = aid
                return aid
        return ""

    def is_configured(self) -> bool:
        if self.uses_relay():
            return True
        return bool(self.config.feishu_app_id and self.config.feishu_app_secret)

    def load_tokens(self) -> dict[str, Any]:
        if not self.token_path.is_file():
            return {}
        try:
            return json.loads(self.token_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}

    def save_tokens(self, data: dict[str, Any]) -> None:
        atomic_write_text(self.token_path, json.dumps(data, ensure_ascii=False, indent=2), mode=0o600)

    def load_sync_state(self) -> dict[str, Any]:
        if not self.sync_state_path.is_file():
            return {}
        try:
            return json.loads(self.sync_state_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}

    def save_sync_state(self, data: dict[str, Any]) -> None:
        atomic_write_text(self.sync_state_path, json.dumps(data, ensure_ascii=False, indent=2))

    def update_sync_state(self, mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        """Atomically read-modify-write feishu_sync_state.json under a cross-process lock."""
        with self.workspace.file_lock("feishu_sync_state"):
            state = self.load_sync_state()
            mutator(state)
            self.save_sync_state(state)
            return state

    def load_bot_dm_state(self) -> dict[str, Any]:
        if self.bot_dm_state_path.is_file():
            try:
                return json.loads(self.bot_dm_state_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return {}
        # Migrate legacy cursor fields from feishu_sync_state.json seamlessly
        legacy = self.load_sync_state()
        return {
            "bot_dm_cursor": legacy.get("bot_dm_cursor", 0),
            "replied_bot_dm_ids": legacy.get("replied_bot_dm_ids", []),
        }

    def save_bot_dm_state(self, data: dict[str, Any]) -> None:
        atomic_write_text(self.bot_dm_state_path, json.dumps(data, ensure_ascii=False, indent=2))

    def update_bot_dm_state(self, mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        """Atomically read-modify-write feishu_bot_dm_state.json under a cross-process lock."""
        with self.workspace.file_lock("feishu_bot_dm_state"):
            state = self.load_bot_dm_state()
            mutator(state)
            self.save_bot_dm_state(state)
            return state

    def is_authorized(self) -> bool:
        tok = self.load_tokens()
        return bool(tok.get("access_token") or tok.get("refresh_token"))

    # ── SourceConnector Protocol Implementation ──────────────────────────

    def is_ready(self) -> bool:
        return self.is_configured() and self.is_authorized()

    def self_identity_fact(self) -> str:
        tok = self.load_tokens()
        uname = str(tok.get("user_name", "")).strip()
        oid = str(tok.get("open_id", "")).strip()
        if uname or oid:
            return f"本人真实姓名：{uname or '未知'}（飞书已验证 open_id: `{oid}`）"
        return ""

    def sync_background(self) -> dict[str, Any]:
        return self.sync_all(bot_dm=False)

    def deliver_outbox_item(self, item: OutboxItem) -> bool:
        if not self.is_ready():
            return False
        card = build_outbox_card(item)
        kind_label = _OUTBOX_KIND_CARD_META.get(item.kind, ("提醒", "blue", "blue"))[0]
        clean_title = _REDUNDANT_TITLE_PREFIX_RE.sub("", (item.title or "").strip()).strip() or kind_label
        plain_body = markdown_to_plain_text(item.body)
        fallback_plain = f"【{kind_label}】{clean_title}\n\n{plain_body}" if plain_body else f"【{kind_label}】{clean_title}"
        self.send_dm(fallback_plain, msg_type="interactive", content=card)
        return True

    def supports_realtime_listener(self) -> bool:
        if self.uses_relay():
            return True
        if not self.is_configured():
            return False
        try:
            import lark_oapi  # noqa: F401
            return True
        except ImportError:
            return False

    def start_realtime_listener(self, on_message: Callable[[dict[str, Any]], None]) -> None:
        if self.uses_relay():
            self.start_relay_listener(on_message)
            return
        self.start_ws_listener(on_message)

    def poll_realtime_messages(self) -> list[dict[str, Any]]:
        return self.poll_bot_dm_incoming()

    def send_realtime_reply(self, text: str) -> dict[str, Any]:
        cleaned = normalize_feishu_markdown(text)
        if not cleaned:
            return {"ok": False, "error": "empty reply"}
        if has_markdown_syntax(cleaned):
            return self.send_dm(
                markdown_to_plain_text(cleaned),
                msg_type="interactive",
                content=build_chat_card(cleaned),
            )
        return self.send_dm(cleaned, msg_type="text")

    def status(self) -> dict[str, Any]:
        tok = self.load_tokens()
        sync_st = self.load_sync_state()
        now = time.time()
        expires_at = float(tok.get("expires_at", 0) or 0)
        app_id_val = self.config.feishu_app_id or self._relay_app_id_cache
        return {
            "configured": self.is_configured(),
            "authorized": self.is_authorized(),
            "mode": "relay" if self.uses_relay() else "direct",
            "relay_url": self.config.feishu_relay_url,
            "app_id": app_id_val[:10] + "..." if app_id_val else "",
            "redirect_uri": self.config.feishu_redirect_uri,
            "user_name": tok.get("user_name", ""),
            "user_open_id": tok.get("open_id", ""),
            "has_refresh_token": bool(tok.get("refresh_token")),
            "token_expires_in_sec": max(0, int(expires_at - now)) if expires_at else 0,
            "bot_dm_chat_id": sync_st.get("bot_dm_chat_id", ""),
            "discovered_p2p_count": len(sync_st.get("discovered_p2p_chats") or {}),
            "cached_users_count": len(sync_st.get("user_names") or {}),
            "minutes_transcript_granted": "minutes:minutes.transcript:export" in str(tok.get("scope", "")),
            "synced_minutes_count": len(sync_st.get("synced_minutes") or {}),
            "pending_minutes_count": len(sync_st.get("pending_minute_tokens") or {}),
            "last_sync_at": sync_st.get("last_sync_at", ""),
        }

    # ── OAuth & Token Lifecycle ───────────────────────────────────────────

    def build_authorize_url(
        self,
        *,
        state: str = "better-me",
        scopes: list[str] | None = None,
    ) -> str:
        app_id = self._effective_app_id()
        if not app_id:
            raise ValueError("FEISHU_APP_ID is not set (and could not be fetched from FEISHU_RELAY_URL).")
        params = {
            "client_id": app_id,
            "redirect_uri": self.config.feishu_redirect_uri,
            "response_type": "code",
            "scope": " ".join(scopes or DEFAULT_OAUTH_SCOPES),
            "state": state,
        }
        return f"{FEISHU_AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"

    def exchange_code(self, code: str) -> dict[str, Any]:
        if not self.is_configured():
            raise ValueError("Configure FEISHU_RELAY_URL or FEISHU_APP_ID + FEISHU_APP_SECRET in .env.")
        if self.uses_relay():
            resp = self._http(
                "POST",
                f"{self.config.feishu_relay_url}/api/oauth/exchange",
                self._relay_headers(),
                {
                    "code": code,
                    "redirect_uri": self.config.feishu_redirect_uri,
                },
            )
        else:
            resp = self._http(
                "POST",
                f"{FEISHU_API_BASE}/authen/v2/oauth/token",
                {},
                {
                    "grant_type": "authorization_code",
                    "client_id": self.config.feishu_app_id,
                    "client_secret": self.config.feishu_app_secret,
                    "code": code,
                    "redirect_uri": self.config.feishu_redirect_uri,
                },
            )
        token_data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        access_token = token_data.get("access_token", "")
        if not access_token:
            raise RuntimeError(f"Feishu OAuth exchange failed: {resp}")

        now = time.time()
        expires_in = int(token_data.get("expires_in", 7200) or 7200)
        refresh_expires_in = int(token_data.get("refresh_expires_in", 2592000) or 2592000)

        stored: dict[str, Any] = {
            "access_token": access_token,
            "refresh_token": token_data.get("refresh_token", ""),
            "expires_at": now + expires_in,
            "refresh_expires_at": now + refresh_expires_in,
            "scope": token_data.get("scope", ""),
            "open_id": token_data.get("open_id", ""),
            "union_id": token_data.get("union_id", ""),
            "user_name": token_data.get("user_name", ""),
            "updated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        }

        # Fetch basic user info so we know user's open_id & display name
        if not stored["open_id"] or not stored["user_name"]:
            try:
                uinfo = self._http(
                    "GET",
                    f"{FEISHU_API_BASE}/authen/v1/user_info",
                    {"Authorization": f"Bearer {access_token}"},
                    None,
                )
                udata = uinfo.get("data") or {}
                stored["open_id"] = udata.get("open_id") or stored["open_id"]
                stored["union_id"] = udata.get("union_id") or stored["union_id"]
                stored["user_name"] = udata.get("name") or udata.get("en_name") or stored["user_name"]
            except RuntimeError:
                pass

        self.save_tokens(stored)
        return stored

    def authorize_via_local_callback(
        self,
        *,
        timeout_sec: int = 180,
        open_browser: bool = True,
        on_ready: Any | None = None,
        server_factory: Any | None = None,
    ) -> dict[str, Any]:
        """Spin up a temporary loopback HTTP server strictly for one-shot Feishu OAuth callback, then shut down."""
        import html as _html

        parsed = urllib.parse.urlparse(self.config.feishu_redirect_uri)
        host = (parsed.hostname or "127.0.0.1").strip().lower()
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError(
                f"FEISHU_REDIRECT_URI must use loopback 127.0.0.1/localhost, got: {self.config.feishu_redirect_uri!r}"
            )
        port = 8765 if parsed.port is None else int(parsed.port)
        callback_path = parsed.path or "/oauth/feishu/callback"

        state_tok = secrets.token_urlsafe(16)
        auth_url = self.build_authorize_url(state=state_tok)
        result_box: dict[str, Any] = {}
        connector = self

        class _ReusableHTTPServer(HTTPServer):
            allow_reuse_address = True

        class _CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _reply_html(self, status: int, title: str, detail_html: str) -> None:
                safe_title = _html.escape(title)
                page = (
                    "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
                    f"<title>{safe_title}</title><style>body{{font-family:-apple-system,sans-serif;max-width:520px;"
                    "margin:80px auto;padding:24px;line-height:1.6;color:#1f2937;}}</style></head>"
                    f"<body><h2>{safe_title}</h2><p>{detail_html}</p></body></html>"
                ).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)

            def do_GET(self) -> None:
                req_parsed = urllib.parse.urlparse(self.path)
                if req_parsed.path != callback_path:
                    self._reply_html(404, "Not Found", "仅用于 Better Me 一次性飞书 OAuth 回调。")
                    return
                qs = urllib.parse.parse_qs(req_parsed.query)
                code = (qs.get("code") or [""])[0]
                got_state = (qs.get("state") or [""])[0]
                if not code:
                    result_box["error"] = f"飞书授权未返回 code：{req_parsed.query}"
                    self._reply_html(400, "飞书授权未完成", _html.escape(result_box["error"]))
                    return
                if got_state != state_tok:
                    result_box["error"] = "OAuth state 校验失败，请重新发起授权。"
                    self._reply_html(400, "校验失败", _html.escape(result_box["error"]))
                    return
                try:
                    stored = connector.exchange_code(code)
                    result_box["stored"] = stored
                    uname = _html.escape(str(stored.get("user_name") or stored.get("open_id") or "已完成"))
                    self._reply_html(
                        200,
                        "Better Me 飞书授权成功",
                        f"已绑定账号：<strong>{uname}</strong>。你可以关闭此页面，直接回到飞书私聊或菜单栏使用 Better Me。",
                    )
                except Exception as exc:  # noqa: BLE001
                    result_box["error"] = str(exc)
                    self._reply_html(500, "飞书 Token 换取失败", _html.escape(str(exc)))

        factory = server_factory or _ReusableHTTPServer
        server = factory((host, port), _CallbackHandler)
        server.timeout = 1.0
        actual_port = int(server.server_address[1])
        print(f"[better-me oauth] listening temporarily on http://{host}:{actual_port}{callback_path}", flush=True)
        print(f"[better-me oauth] authorize URL: {auth_url}", flush=True)
        if on_ready is not None:
            on_ready(actual_port, state_tok)
        if open_browser:
            webbrowser.open(auth_url)

        deadline = time.monotonic() + max(5, int(timeout_sec))
        try:
            while time.monotonic() < deadline and not result_box:
                server.handle_request()
        finally:
            server.server_close()

        if "stored" in result_box:
            return {
                "ok": True,
                "user_name": result_box["stored"].get("user_name", ""),
                "open_id": result_box["stored"].get("open_id", ""),
            }
        if "error" in result_box:
            raise RuntimeError(result_box["error"])
        raise TimeoutError(f"Feishu OAuth callback timed out after {timeout_sec}s.")

    def _refresh_user_token_unlocked(self) -> dict[str, Any]:
        stored = self.load_tokens()
        refresh_token = stored.get("refresh_token", "")
        if not refresh_token:
            raise RuntimeError("No Feishu refresh_token stored. Please re-authorize via Feishu OAuth.")

        if self.uses_relay():
            resp = self._http(
                "POST",
                f"{self.config.feishu_relay_url}/api/oauth/refresh",
                self._relay_headers(),
                {"refresh_token": refresh_token},
            )
        else:
            resp = self._http(
                "POST",
                f"{FEISHU_API_BASE}/authen/v2/oauth/token",
                {},
                {
                    "grant_type": "refresh_token",
                    "client_id": self.config.feishu_app_id,
                    "client_secret": self.config.feishu_app_secret,
                    "refresh_token": refresh_token,
                },
            )
        token_data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        access_token = token_data.get("access_token", "")
        if not access_token:
            raise RuntimeError(f"Feishu token refresh failed (please re-authorize): {resp}")

        now = time.time()
        expires_in = int(token_data.get("expires_in", 7200) or 7200)
        refresh_expires_in = int(token_data.get("refresh_expires_in", 2592000) or 2592000)

        stored["access_token"] = access_token
        # Feishu refresh_token is single-use: always rotate immediately!
        if token_data.get("refresh_token"):
            stored["refresh_token"] = token_data["refresh_token"]
        stored["expires_at"] = now + expires_in
        stored["refresh_expires_at"] = now + refresh_expires_in
        stored["updated_at"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        self.save_tokens(stored)
        return stored

    def refresh_user_token(self) -> dict[str, Any]:
        with self.workspace.file_lock("feishu_tokens"):
            return self._refresh_user_token_unlocked()

    def get_valid_user_token(self) -> str:
        stored = self.load_tokens()
        if not stored:
            raise RuntimeError(
                "Feishu is not authorized yet. Click '去飞书授权 (OAuth)…' in Better Me menu bar or run `better-me feishu auth`."
            )
        expires_at = float(stored.get("expires_at", 0) or 0)
        if stored.get("access_token") and time.time() < (expires_at - 300):
            return str(stored["access_token"])
        # Double-checked locking across threads & processes so single-use refresh_token never races!
        with self.workspace.file_lock("feishu_tokens"):
            stored = self.load_tokens()
            if not stored:
                raise RuntimeError("Feishu is not authorized yet. Open the dashboard or run `better-me feishu auth-url`.")
            expires_at = float(stored.get("expires_at", 0) or 0)
            if stored.get("access_token") and time.time() < (expires_at - 300):
                return str(stored["access_token"])
            refreshed = self._refresh_user_token_unlocked()
            return str(refreshed["access_token"])

    def get_tenant_token(self) -> str:
        if self._tenant_token and time.time() < (self._tenant_expires_at - 300):
            return self._tenant_token
        if not (self.config.feishu_app_id and self.config.feishu_app_secret):
            raise ValueError("FEISHU_APP_ID and FEISHU_APP_SECRET must be set in .env.")
        resp = self._http(
            "POST",
            f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal",
            {},
            {"app_id": self.config.feishu_app_id, "app_secret": self.config.feishu_app_secret},
        )
        token = resp.get("tenant_access_token", "")
        if not token:
            raise RuntimeError(f"Failed to obtain Feishu tenant_access_token: {resp}")
        self._tenant_token = token
        self._tenant_expires_at = time.time() + int(resp.get("expire", 7200) or 7200)
        return token

    def _api_get(self, path: str, token: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{FEISHU_API_BASE}{path}"
        if params:
            clean_params = {k: v for k, v in params.items() if v is not None and v != ""}
            if clean_params:
                url = f"{url}?{urllib.parse.urlencode(clean_params)}"
        resp = self._http("GET", url, {"Authorization": f"Bearer {token}"}, None)
        if resp.get("code", 0) != 0:
            raise RuntimeError(f"Feishu API {path} failed (code={resp.get('code')}): {resp.get('msg')}")
        return resp.get("data") or {}

    def _api_post(self, path: str, token: str, payload: dict[str, Any], params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{FEISHU_API_BASE}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        resp = self._http("POST", url, {"Authorization": f"Bearer {token}"}, payload)
        if resp.get("code", 0) != 0:
            raise RuntimeError(f"Feishu API {path} failed (code={resp.get('code')}): {resp.get('msg')}")
        return resp.get("data") or {}

    # ── User Name Resolution (open_id -> real display name) ──────────────

    def resolve_user_name(self, open_id: str, *, token: str, cache: dict[str, str]) -> str:
        """Resolve a Feishu open_id to display name with persistent local caching."""
        if not open_id:
            return "他人"
        if open_id in cache:
            return cache[open_id]
        name = ""
        for tok in (token, self._safe_tenant_token()):
            if not tok:
                continue
            try:
                data = self._api_get(f"/contact/v3/users/{urllib.parse.quote(open_id, safe='')}", tok, {"user_id_type": "open_id"})
                user = data.get("user") or {}
                name = str(user.get("name") or user.get("en_name") or "").strip()
                if name:
                    break
            except RuntimeError:
                continue
        resolved = name or open_id[:12]
        if name:
            cache[open_id] = resolved
        return resolved

    def _safe_tenant_token(self) -> str:
        try:
            return self.get_tenant_token()
        except Exception:  # noqa: BLE001
            return ""

    # ── P2P Chat Discovery via User Message Search ────────────────────────

    def discover_p2p_chats(self, *, lookback_hours: int | None = None) -> dict[str, Any]:
        """Discover active P2P (direct) chat_ids via user-scoped message search (`search:message`)."""
        token = self.get_valid_user_token()
        tok_meta = self.load_tokens()
        my_open_id = tok_meta.get("open_id", "")
        state = self.load_sync_state()
        discovered: dict[str, str] = dict(state.get("discovered_p2p_chats") or {})
        user_names: dict[str, str] = dict(state.get("user_names") or {})
        bot_dm_chat_id = str(state.get("bot_dm_chat_id", ""))

        hours = lookback_hours if lookback_hours is not None else self.config.feishu_sync_lookback_hours
        start_ts = str(int(time.time() - hours * 3600))
        end_ts = str(int(time.time() + 60))

        # Collect candidate message items across empty query & common Chinese particles (if empty query rejected).
        # Note: when `from_ids` restricts q="" to self-sent messages, do NOT break early — keep running particle
        # queries so incoming unanswered P2P chats initiated by colleagues (and their peer_ids) are also discovered.
        raw_items: list[Any] = []
        queries = ["", "的", "了", "好", "我", "在", "看"]
        for q in queries:
            payload: dict[str, Any] = {"query": q, "start_time": start_ts, "end_time": end_ts}
            filtered_to_self = False
            if q == "" and my_open_id:
                payload["from_ids"] = [my_open_id]
                filtered_to_self = True
            try:
                data = self._api_post("/search/v2/message", token, payload, params={"page_size": 50})
                found = data.get("items") or []
                if found:
                    raw_items.extend(found)
                    if q == "" and not filtered_to_self:
                        break  # Unfiltered empty query returned all recent messages directly
            except RuntimeError as exc:
                if "99991672" in str(exc) or "permission" in str(exc).lower() or "scope" in str(exc).lower():
                    raise
                continue

        newly_discovered = 0
        seen_msg_ids: set[str] = set()
        for entry in raw_items:
            chat_id = ""
            is_p2p: bool | None = None
            peer_id = ""

            if isinstance(entry, dict):
                meta = entry.get("meta_data") or entry
                chat_id = str(meta.get("chat_id", ""))
                if "is_p2p_chat" in meta:
                    is_p2p = bool(meta["is_p2p_chat"])
                from_id = str(meta.get("from_id", ""))
                if from_id and from_id != my_open_id:
                    peer_id = from_id
            elif isinstance(entry, str) and entry.startswith("om_") and entry not in seen_msg_ids:
                seen_msg_ids.add(entry)
                try:
                    mdata = self._api_get(f"/im/v1/messages/{entry}", token)
                    mitems = mdata.get("items") or []
                    if mitems:
                        m0 = mitems[0]
                        chat_id = str(m0.get("chat_id", ""))
                        sender_id = str((m0.get("sender") or {}).get("id", ""))
                        if sender_id and sender_id != my_open_id:
                            peer_id = sender_id
                except RuntimeError:
                    continue

            if not chat_id or chat_id == bot_dm_chat_id:
                continue

            if is_p2p is None:
                try:
                    cinfo = self._api_get(f"/im/v1/chats/{chat_id}", token)
                    is_p2p = str(cinfo.get("chat_mode", "")) == "p2p"
                except RuntimeError:
                    is_p2p = False

            if is_p2p and chat_id not in discovered:
                peer_label = self.resolve_user_name(peer_id, token=token, cache=user_names) if peer_id else chat_id[-8:]
                discovered[chat_id] = f"私聊-{peer_label}"
                newly_discovered += 1

        def _merge_p2p(st: dict[str, Any]) -> None:
            merged_p2p = dict(st.get("discovered_p2p_chats") or {})
            merged_p2p.update(discovered)
            st["discovered_p2p_chats"] = merged_p2p
            merged_users = dict(st.get("user_names") or {})
            merged_users.update(user_names)
            st["user_names"] = merged_users

        self.update_sync_state(_merge_p2p)
        return {"discovered_total": len(discovered), "newly_discovered": newly_discovered}

    def _replace_mentions(
        self,
        text: str,
        mentions: list[dict[str, Any]] | None,
        *,
        my_open_id: str,
        token: str,
        user_names: dict[str, str],
    ) -> str:
        """Replace Feishu `@_user_1` placeholders with real names and explicit `@我`."""
        if not text or not mentions:
            return text
        out = text
        for m in mentions:
            key = str(m.get("key", ""))
            if not key or key not in out:
                continue
            mid = m.get("id")
            if isinstance(mid, dict):
                open_id = str(mid.get("open_id") or mid.get("user_id") or "")
            else:
                open_id = str(mid or "")
            mname = str(m.get("name", "")).strip()
            if my_open_id and open_id == my_open_id:
                label = "@我"
            elif mname:
                if open_id:
                    user_names.setdefault(open_id, mname)
                label = f"@{mname}"
            elif open_id:
                label = f"@{self.resolve_user_name(open_id, token=token, cache=user_names)}"
            else:
                continue
            out = out.replace(key, label)
        return out

    def _download_message_resource(
        self,
        message_id: str,
        resource_key: str,
        *,
        resource_type: str,
        token: str,
    ) -> bytes:
        """Download a Feishu message attachment resource (image or file) trying user then tenant token."""
        if not message_id or not resource_key:
            return b""
        url = (
            f"{FEISHU_API_BASE}/im/v1/messages/{urllib.parse.quote(message_id, safe='')}"
            f"/resources/{urllib.parse.quote(resource_key, safe='')}?type={urllib.parse.quote(resource_type, safe='')}"
        )
        for tok in (token, self._safe_tenant_token()):
            if not tok:
                continue
            try:
                raw_bytes = self._http_bytes(url, {"Authorization": f"Bearer {tok}"})
                if raw_bytes:
                    return raw_bytes
            except Exception:  # noqa: BLE001
                continue
        return b""

    def _ocr_message_image(self, message_id: str, image_key: str, *, token: str) -> str:
        """Download a Feishu image attachment and run local Apple Vision OCR."""
        raw_bytes = self._download_message_resource(message_id, image_key, resource_type="image", token=token)
        if not raw_bytes:
            return ""
        if self._ocr_fn is not None:
            return self._ocr_fn(raw_bytes)
        return ocr_image_bytes(raw_bytes, cache_dir=self.state_dir)

    def _extract_message_file(self, message_id: str, file_key: str, file_name: str, *, token: str) -> str:
        """Download a Feishu file attachment (e.g. .md/.txt/.docx/.zip) and extract readable text safely."""
        raw_bytes = self._download_message_resource(message_id, file_key, resource_type="file", token=token)
        if not raw_bytes:
            return ""
        extracted = extract_attachment_text(file_name, raw_bytes)
        if extracted:
            return f"[文件附件: {file_name or file_key}]\n{extracted}"
        size_kb = max(1, len(raw_bytes) // 1024)
        return f"[file] {file_name or file_key} ({size_kb} KB, 二进制格式暂不支持正文抽取)"

    def _format_messages_list(
        self,
        items: list[dict[str, Any]],
        *,
        token: str,
        my_open_id: str,
        user_names: dict[str, str],
        cursor_floor: int = 0,
        cursor_floor_ms: int = 0,
        seen_message_ids: set[str] | None = None,
        max_ocr_images: int = 8,
        max_file_downloads: int = 5,
    ) -> tuple[list[str], int, int, int, int, list[str]]:
        """Format Feishu message items with real names, @mentions, reply quotes, local OCR, and file extraction.

        Uses millisecond cursor + message_id dedup so same-second messages are never skipped.
        Returns (lines, max_ts_sec, max_ts_ms, my_message_count, mentioned_me_count, included_msg_ids).
        """
        by_id: dict[str, dict[str, Any]] = {
            str(m.get("message_id", "")): m for m in items if m.get("message_id")
        }
        floor_ms = cursor_floor_ms or (cursor_floor * 1000 if cursor_floor else 0)
        seen_set = set(seen_message_ids or ())
        lines: list[str] = []
        included_msg_ids: list[str] = []
        max_ts = cursor_floor
        max_ms = floor_ms
        my_message_count = 0
        mentioned_me_count = 0
        ocr_used = 0
        files_used = 0

        for msg in items:
            if msg.get("deleted"):
                continue
            msg_id = str(msg.get("message_id", ""))
            if msg_id and msg_id in seen_set:
                continue
            raw_ct = int(msg.get("create_time", "0") or "0")
            if raw_ct > 10_000_000_000:
                create_ms = raw_ct
                create_sec = raw_ct // 1000
            else:
                create_sec = raw_ct
                create_ms = raw_ct * 1000
            if floor_ms:
                if create_ms < floor_ms:
                    continue
                if create_ms == floor_ms and not msg_id:
                    continue
            max_ts = max(max_ts, create_sec)
            max_ms = max(max_ms, create_ms)

            sender = msg.get("sender") or {}
            sender_id = str(sender.get("id", ""))
            sender_type = str(sender.get("sender_type", "user"))
            if my_open_id and sender_id == my_open_id:
                who = "我"
                my_message_count += 1
            elif sender_type == "app":
                who = f"Bot({sender_id[:10]})"
            else:
                who = self.resolve_user_name(sender_id, token=token, cache=user_names)

            msg_type = str(msg.get("msg_type", "text"))
            raw_body = str((msg.get("body") or {}).get("content", ""))

            if msg_type == "image" and ocr_used < max_ocr_images:
                img_key = _extract_image_key(raw_body)
                ocr_txt = self._ocr_message_image(msg_id, img_key, token=token)
                ocr_used += 1
                if ocr_txt:
                    text = f"[图片截图OCR] {ocr_txt}"
                else:
                    text = f"[image] {img_key}"
            elif msg_type == "file" and files_used < max_file_downloads:
                file_key, file_name = _extract_file_info(raw_body)
                file_txt = self._extract_message_file(msg_id, file_key, file_name, token=token)
                files_used += 1
                text = file_txt or _extract_message_text(msg_type, raw_body)
            else:
                text = _extract_message_text(msg_type, raw_body)

            text = self._replace_mentions(
                text,
                msg.get("mentions"),
                my_open_id=my_open_id,
                token=token,
                user_names=user_names,
            )
            if not text:
                continue
            is_self_msg = bool(my_open_id and sender_id == my_open_id)
            mentioned_this_msg = (not is_self_msg) and (
                "@我" in text or "@所有人" in text or "@all" in text.lower()
            )

            # Resolve reply-to quote context if parent_id is present
            quote_prefix = ""
            parent_id = str(msg.get("parent_id", "") or "")
            if parent_id:
                parent_msg = by_id.get(parent_id)
                if parent_msg is None:
                    try:
                        p_resp = self._api_get(f"/im/v1/messages/{parent_id}", token)
                        p_items = p_resp.get("items") or []
                        if p_items:
                            parent_msg = p_items[0]
                            by_id[parent_id] = parent_msg
                    except RuntimeError:
                        parent_msg = None
                if parent_msg:
                    p_sender = str((parent_msg.get("sender") or {}).get("id", ""))
                    p_who = "我" if (my_open_id and p_sender == my_open_id) else self.resolve_user_name(
                        p_sender, token=token, cache=user_names
                    )
                    if not is_self_msg and p_who == "我":
                        mentioned_this_msg = True
                    p_txt = _extract_message_text(
                        str(parent_msg.get("msg_type", "text")),
                        str((parent_msg.get("body") or {}).get("content", "")),
                    )
                    p_txt = self._replace_mentions(
                        p_txt,
                        parent_msg.get("mentions"),
                        my_open_id=my_open_id,
                        token=token,
                        user_names=user_names,
                    ).replace("\n", " ")
                    quote_prefix = f"（回复 {p_who}「{p_txt[:60]}」）"

            if mentioned_this_msg:
                mentioned_me_count += 1

            lines.append(f"- [{_format_unix_ts(create_sec)}] **{who}**: {quote_prefix}{text}")
            if msg_id:
                included_msg_ids.append(msg_id)
                seen_set.add(msg_id)

        return lines, max_ts, max_ms, my_message_count, mentioned_me_count, included_msg_ids

    def _fetch_chat_messages_paginated(
        self,
        chat_id: str,
        *,
        token: str,
        start_ts: int,
        max_messages: int | None = None,
        sort_type: str = "ByCreateTimeAsc",
    ) -> list[dict[str, Any]]:
        all_items: list[dict[str, Any]] = []
        page_token = ""
        seen_tokens: set[str] = set()
        while max_messages is None or len(all_items) < max_messages:
            page_size = 50 if max_messages is None else min(50, max_messages - len(all_items))
            params: dict[str, Any] = {
                "container_id_type": "chat",
                "container_id": chat_id,
                "start_time": str(start_ts),
                "sort_type": sort_type,
                "page_size": page_size,
            }
            if page_token:
                params["page_token"] = page_token
            msg_data = self._api_get("/im/v1/messages", token, params)
            batch = msg_data.get("items") or []
            all_items.extend(batch)
            next_token = str(msg_data.get("page_token") or "").strip()
            if not msg_data.get("has_more") or not next_token or not batch or next_token in seen_tokens:
                break
            seen_tokens.add(next_token)
            page_token = next_token
        if sort_type == "ByCreateTimeDesc":
            all_items.reverse()
        return all_items

    # ── 1. IM Chats Sync (Group + Discovered/Configured P2P) ──────────────

    def sync_chats(
        self,
        *,
        lookback_hours: int | None = None,
        ignore_cursors: bool = False,
        newest_first: bool = False,
        max_messages_per_chat: int | None = None,
        is_bootstrap: bool = False,
    ) -> dict[str, Any]:
        token = self.get_valid_user_token()
        tok_meta = self.load_tokens()
        my_open_id = tok_meta.get("open_id", "")
        state = self.load_sync_state()
        chat_cursors: dict[str, int] = dict(state.get("chat_cursors") or {})
        chat_cursors_ms: dict[str, int] = dict(state.get("chat_cursors_ms") or {})
        chat_seen_ids: dict[str, list[str]] = {
            k: list(v) for k, v in (state.get("chat_seen_ids") or {}).items() if isinstance(v, list)
        }
        user_names: dict[str, str] = dict(state.get("user_names") or {})
        discovered_p2p: dict[str, str] = dict(state.get("discovered_p2p_chats") or {})
        bot_dm_chat_id = str(state.get("bot_dm_chat_id", ""))

        hours = lookback_hours if lookback_hours is not None else self.config.feishu_sync_lookback_hours
        default_start = int(time.time() - hours * 3600)

        allow_spec = self.config.feishu_sync_chats.strip()
        allow_ids = None if allow_spec in ("", "*") else {c.strip() for c in allow_spec.split(",") if c.strip()}

        chats_map: dict[str, str] = {}
        page_token = ""
        seen_chat_tokens: set[str] = set()
        while True:
            params: dict[str, Any] = {"user_id_type": "open_id", "page_size": 50}
            if page_token:
                params["page_token"] = page_token
            chats_data = self._api_get("/im/v1/chats", token, params)
            for chat in chats_data.get("items") or []:
                cid = str(chat.get("chat_id", ""))
                if cid and cid != bot_dm_chat_id:
                    chats_map[cid] = str(chat.get("name") or chat.get("description") or cid)
            next_token = str(chats_data.get("page_token") or "").strip()
            if not chats_data.get("has_more") or not next_token or next_token in seen_chat_tokens:
                break
            seen_chat_tokens.add(next_token)
            page_token = next_token

        for cid, label in discovered_p2p.items():
            if cid and cid != bot_dm_chat_id and cid not in chats_map:
                chats_map[cid] = label

        for raw_cid in self.config.feishu_extra_chat_ids.split(","):
            cid = raw_cid.strip()
            if cid and cid != bot_dm_chat_id and cid not in chats_map:
                chats_map[cid] = f"指定会话-{cid[-8:]}"

        synced_files: list[str] = []
        archived_direct_files: list[str] = []
        sampled_files: list[str] = []
        policy_store = ChatPolicyStore(self.workspace)
        skipped_errors: list[str] = []
        discovered_minutes: list[str] = []
        total_messages = 0
        sort_type = "ByCreateTimeDesc" if newest_first else "ByCreateTimeAsc"

        for chat_id, chat_name in chats_map.items():
            if allow_ids is not None and chat_id not in allow_ids:
                continue
            cursor_sec = 0 if ignore_cursors else int(chat_cursors.get(chat_id, 0))
            cursor_ms = 0 if ignore_cursors else int(chat_cursors_ms.get(chat_id, cursor_sec * 1000))
            prev_seen = set() if ignore_cursors else set(chat_seen_ids.get(chat_id) or [])
            # Never jump past cursor_sec across sleep/downtime gaps
            if ignore_cursors or cursor_sec <= 0:
                start_ts = default_start
            elif lookback_hours is not None:
                start_ts = min(default_start, cursor_sec)
            else:
                start_ts = cursor_sec

            try:
                items = self._fetch_chat_messages_paginated(
                    chat_id,
                    token=token,
                    start_ts=start_ts,
                    max_messages=max_messages_per_chat,
                    sort_type=sort_type,
                )
            except RuntimeError as exc:
                skipped_errors.append(f"{chat_name}: {exc}")
                continue

            # When lookback_hours explicitly requests earlier history before cursor_sec, lower floor to start_ts
            eff_floor_sec = start_ts if (lookback_hours is not None and start_ts < cursor_sec) else cursor_sec
            eff_floor_ms = start_ts * 1000 if (lookback_hours is not None and start_ts < cursor_sec) else cursor_ms
            try:
                lines, max_ts, max_ms, my_msg_cnt, mention_cnt, new_msg_ids = self._format_messages_list(
                    items,
                    token=token,
                    my_open_id=my_open_id,
                    user_names=user_names,
                    cursor_floor=eff_floor_sec,
                    cursor_floor_ms=eff_floor_ms,
                    seen_message_ids=prev_seen,
                )
            except (RuntimeError, ValueError, TypeError, AttributeError, KeyError) as exc:
                skipped_errors.append(f"{chat_name}: format error: {exc}")
                continue
            total_messages += len(lines)

            if lines:
                discovered_minutes.extend(extract_minute_tokens("\n".join(lines)))
                for raw_item in items:
                    discovered_minutes.extend(extract_minute_tokens(str((raw_item.get("body") or {}).get("content", ""))))
                participation_fact = f"共 {len(lines)} 条消息，我发言 {my_msg_cnt} 条，提及 @我 {mention_cnt} 次"
                body = (
                    f"# 飞书会话：{chat_name}\n\n"
                    f"- chat_id: `{chat_id}`\n"
                    f"- 客观参与事实：{participation_fact}\n\n"
                    + "\n".join(lines)
                )
                # Epistemic provenance: only tag actor='user' when every message in this batch is from self;
                # mixed group/P2P batches stay actor='other' while preserving per-message **我** markers.
                batch_actor = "user" if my_msg_cnt == len(lines) else "other"
                batch_ts = (
                    datetime.fromtimestamp(max_ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
                    if max_ts > 0
                    else None
                )
                extra_tags = ["bootstrap"] if is_bootstrap else None
                is_p2p = chat_id in discovered_p2p
                if is_p2p:
                    rel, created = ingest_text(
                        self.workspace,
                        body,
                        source="feishu:im",
                        actor=batch_actor,
                        title=f"feishu-im-{chat_name}",
                        timestamp=batch_ts,
                        tags=extra_tags,
                    )
                    if created:
                        synced_files.append(rel)
                else:
                    hl_indices = [
                        i
                        for i, ln in enumerate(lines)
                        if "**我**" in ln or "@我" in ln or "@所有人" in ln
                    ]
                    date_lbl = batch_ts[:10] if batch_ts else ""
                    routed = route_group_messages(
                        workspace=self.workspace,
                        store=policy_store,
                        channel="feishu",
                        chat_id=chat_id,
                        chat_name=chat_name,
                        date_label=date_lbl,
                        participation_fact=participation_fact,
                        full_body=body,
                        all_lines=lines,
                        my_cnt=my_msg_cnt,
                        mention_cnt=mention_cnt,
                        highlight_indices=hl_indices,
                        top_senders="",
                        source="feishu:im",
                        actor=batch_actor,
                        title=f"feishu-im-{chat_name}",
                        sample_title=f"feishu-sample-{chat_name}",
                        timestamp=batch_ts,
                        extra_tags=extra_tags,
                    )
                    if routed["created_inbox"] and routed["inbox_path"]:
                        synced_files.append(routed["inbox_path"])
                        if routed["mode"] == "sample":
                            sampled_files.append(routed["inbox_path"])
                    if routed["created_archive"] and routed["archive_path"]:
                        archived_direct_files.append(routed["archive_path"])
                chat_cursors[chat_id] = max(int(chat_cursors.get(chat_id, 0)), max_ts)
                chat_cursors_ms[chat_id] = max(int(chat_cursors_ms.get(chat_id, 0)), max_ms)
                merged_ids = (chat_seen_ids.get(chat_id) or []) + new_msg_ids
                chat_seen_ids[chat_id] = merged_ids[-100:]

        def _merge_chats(st: dict[str, Any]) -> None:
            cur_sec = dict(st.get("chat_cursors") or {})
            for k, v in chat_cursors.items():
                cur_sec[k] = max(int(cur_sec.get(k, 0)), v)
            st["chat_cursors"] = cur_sec

            cur_ms = dict(st.get("chat_cursors_ms") or {})
            for k, v in chat_cursors_ms.items():
                cur_ms[k] = max(int(cur_ms.get(k, 0)), v)
            st["chat_cursors_ms"] = cur_ms

            cur_seen = dict(st.get("chat_seen_ids") or {})
            for k, v in chat_seen_ids.items():
                existing_list = list(cur_seen.get(k) or [])
                for mid in v:
                    if mid not in existing_list:
                        existing_list.append(mid)
                cur_seen[k] = existing_list[-100:]
            st["chat_seen_ids"] = cur_seen

            merged_users = dict(st.get("user_names") or {})
            merged_users.update(user_names)
            st["user_names"] = merged_users

            merged_known = dict(st.get("known_chats") or {})
            merged_known.update(chats_map)
            st["known_chats"] = merged_known

        self.update_sync_state(_merge_chats)
        if discovered_minutes:
            self.queue_minute_tokens(discovered_minutes, source="im")
        return {
            "chats_scanned": len(chats_map),
            "messages_fetched": total_messages,
            "files_ingested": synced_files,
            "files_archived_direct": archived_direct_files,
            "files_sampled": sampled_files,
            "errors": skipped_errors,
        }

    # ── 2. Calendar Sync ──────────────────────────────────────────────────

    def sync_calendar(self, *, past_hours: int = 24, future_days: int = 7, is_bootstrap: bool = False) -> dict[str, Any]:
        token = self.get_valid_user_token()
        cal_data = self._api_post("/calendar/v4/calendars/primary", token, {})
        cals = cal_data.get("calendars") or []
        if not cals:
            return {"events_fetched": 0, "files_ingested": [], "note": "no primary calendar found"}

        cal_id = str((cals[0].get("calendar") or cals[0]).get("calendar_id", ""))
        now = datetime.now(timezone.utc)
        start_ts = int((now - timedelta(hours=past_hours)).timestamp())
        end_ts = int((now + timedelta(days=future_days)).timestamp())

        events: list[dict[str, Any]] = []
        cal_page_token = ""
        seen_cal_tokens: set[str] = set()
        while True:
            ev_params: dict[str, Any] = {"start_time": str(start_ts), "end_time": str(end_ts), "page_size": 50}
            if cal_page_token:
                ev_params["page_token"] = cal_page_token
            ev_data = self._api_get(
                f"/calendar/v4/calendars/{urllib.parse.quote(cal_id, safe='')}/events",
                token,
                ev_params,
            )
            events.extend(e for e in (ev_data.get("items") or []) if e.get("status") != "cancelled")
            next_tok = str(ev_data.get("page_token") or "").strip()
            if not ev_data.get("has_more") or not next_tok or next_tok in seen_cal_tokens:
                break
            seen_cal_tokens.add(next_tok)
            cal_page_token = next_tok

        if not events:
            return {"events_fetched": 0, "files_ingested": []}

        lines = ["# 飞书近期日程（过去 24h 至未来 7 天）", ""]
        for ev in events:
            summary = str(ev.get("summary") or "（无标题日程）")
            start_info = ev.get("start_time") or {}
            end_info = ev.get("end_time") or {}
            start_str = _format_unix_ts(start_info.get("timestamp")) or str(start_info.get("date", ""))
            end_str = _format_unix_ts(end_info.get("timestamp")) or str(end_info.get("date", ""))
            loc = (ev.get("location") or {}).get("name", "")
            desc = str(ev.get("description") or "").strip().replace("\n", " ")[:180]
            line = f"- **{start_str} ~ {end_str}** | {summary}"
            if loc:
                line += f" | 地点：{loc}"
            if desc:
                line += f" | 备注：{desc}"
            lines.append(line)

        rel, created = ingest_text(
            self.workspace,
            "\n".join(lines),
            source="feishu:calendar",
            actor="system",
            title="feishu-calendar-schedule",
            tags=["bootstrap"] if is_bootstrap else None,
        )
        return {
            "events_fetched": len(events),
            "files_ingested": [rel] if created else [],
        }

    # ── 3. Cloud Docs (Recursive Folders) & Wiki & Minutes Sync ──────────

    def sync_docs(
        self,
        *,
        lookback_hours: int | None = None,
        max_docs: int | None = None,
        max_depth: int = 3,
        is_bootstrap: bool = False,
    ) -> dict[str, Any]:
        """Recursively index My Space folders and incrementally emit compact previews/diffs for edited docx files."""
        token = self.get_valid_user_token()
        my_open_id = str(self.load_tokens().get("open_id", "")).strip()
        state = self.load_sync_state()
        doc_watermarks: dict[str, int] = dict(state.get("doc_watermarks") or {})
        hours = lookback_hours if lookback_hours is not None else self.config.feishu_sync_lookback_hours
        cutoff = int(time.time() - hours * 3600)
        now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

        synced_files: list[str] = []
        errors: list[str] = []
        discovered_minutes: list[str] = []
        indexed_entries: dict[str, dict[str, Any]] = {}
        scanned = 0
        processed = 0
        unchanged_skipped = 0
        visited_folders: set[str] = set()

        def walk_folder(folder_token: str, prefix: str, depth: int) -> None:
            nonlocal scanned, processed, unchanged_skipped
            if depth > max_depth:
                return
            page_token = ""
            seen_page_tokens: set[str] = set()
            while True:
                params: dict[str, Any] = {"order_by": "EditedTime", "direction": "DESC", "page_size": 50}
                if folder_token:
                    params["folder_token"] = folder_token
                if page_token:
                    params["page_token"] = page_token
                files_data = self._api_get("/drive/v1/files", token, params)
                files = files_data.get("files") or []
                scanned += len(files)

                for f in files:
                    ftype = str(f.get("type", ""))
                    ftoken = str(f.get("token", ""))
                    name = str(f.get("name", ftoken))
                    display_path = f"{prefix}/{name}" if prefix else name

                    if ftype == "folder" and ftoken and ftoken not in visited_folders:
                        visited_folders.add(ftoken)
                        try:
                            walk_folder(ftoken, display_path, depth + 1)
                        except RuntimeError as exc:
                            errors.append(f"folder {display_path}: {exc}")
                        continue

                    modified = int(f.get("modified_time", "0") or "0")
                    if ftype == "minutes" and ftoken:
                        if not modified or modified > max(cutoff, int(doc_watermarks.get(ftoken, 0))):
                            discovered_minutes.append(ftoken)
                        continue

                    if ftype == "docx" and ftoken:
                        doc_url = str(f.get("url") or f"https://feishu.cn/docx/{ftoken}").strip()
                        owner_id = str(f.get("owner_id", "")).strip()
                        doc_actor = "user" if (my_open_id and owner_id == my_open_id) else "other"
                        indexed_entries[ftoken] = {
                            "doc_token": ftoken,
                            "kind": "docx",
                            "title": name,
                            "path": display_path,
                            "url": doc_url,
                            "owner_id": owner_id,
                            "actor": doc_actor,
                            "modified_time": modified,
                            "modified_at": _format_unix_ts(modified),
                            "last_seen_at": now_iso,
                        }

                        if max_docs is not None and processed >= max_docs:
                            continue
                        prev_wm = int(doc_watermarks.get(ftoken, 0))
                        # Never skip tracked docs across >24h sleep gaps: when prev_wm > 0, compare strictly against prev_wm
                        if prev_wm > 0:
                            if modified == 0 or modified <= prev_wm:
                                continue
                        elif modified > 0 and modified <= cutoff:
                            continue

                        try:
                            raw_data = self._api_get(f"/docx/v1/documents/{ftoken}/raw_content", token)
                            content = str(raw_data.get("content", "")).strip()
                            if content:
                                discovered_minutes.extend(extract_minute_tokens(content))
                                md_body, snippet = self._build_doc_inbox_payload(
                                    kind_label="飞书云文档",
                                    display_path=display_path,
                                    doc_token=ftoken,
                                    doc_url=doc_url,
                                    modified_ts=modified,
                                    content=content,
                                    save_baseline=False,
                                )
                                indexed_entries[ftoken]["snippet"] = snippet
                                if md_body is not None:
                                    doc_ts = (
                                        datetime.fromtimestamp(modified, tz=timezone.utc)
                                        .astimezone()
                                        .isoformat(timespec="seconds")
                                        if modified > 0
                                        else None
                                    )
                                    rel, created = ingest_text(
                                        self.workspace,
                                        md_body,
                                        source="feishu:docx",
                                        actor=doc_actor,
                                        title=f"feishu-doc-{name}",
                                        timestamp=doc_ts,
                                        tags=["bootstrap"] if is_bootstrap else None,
                                    )
                                    if created:
                                        synced_files.append(rel)
                                else:
                                    unchanged_skipped += 1
                                self._save_doc_baseline(ftoken, content)
                                doc_watermarks[ftoken] = modified or int(time.time())
                                processed += 1
                        except RuntimeError as exc:
                            errors.append(f"{display_path}: {exc}")

                next_token = str(files_data.get("next_page_token") or "").strip()
                if not files_data.get("has_more") or not next_token or next_token in seen_page_tokens:
                    break
                seen_page_tokens.add(next_token)
                page_token = next_token

        walk_folder("", "", 0)
        self._update_doc_index(indexed_entries)

        def _merge_docs(st: dict[str, Any]) -> None:
            wm = dict(st.get("doc_watermarks") or {})
            for k, v in doc_watermarks.items():
                wm[k] = max(int(wm.get(k, 0)), v)
            st["doc_watermarks"] = wm

        self.update_sync_state(_merge_docs)
        if discovered_minutes:
            self.queue_minute_tokens(discovered_minutes, source="drive")
        return {
            "files_scanned": scanned,
            "indexed_docs": len(indexed_entries),
            "docs_synced": processed,
            "unchanged_skipped": unchanged_skipped,
            "files_ingested": synced_files,
            "errors": errors,
        }

    def sync_wiki(
        self,
        *,
        lookback_hours: int | None = None,
        max_docs: int | None = None,
        max_depth: int = 3,
        is_bootstrap: bool = False,
    ) -> dict[str, Any]:
        """Index Feishu Wiki spaces locally and incrementally emit compact previews/diffs for recently updated pages."""
        token = self.get_valid_user_token()
        state = self.load_sync_state()
        wiki_watermarks: dict[str, int] = dict(state.get("wiki_watermarks") or {})
        hours = lookback_hours if lookback_hours is not None else self.config.feishu_sync_lookback_hours
        cutoff = int(time.time() - hours * 3600)
        now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

        spaces: list[dict[str, Any]] = []
        sp_page_token = ""
        seen_sp_tokens: set[str] = set()
        while True:
            sp_params: dict[str, Any] = {"page_size": 50}
            if sp_page_token:
                sp_params["page_token"] = sp_page_token
            spaces_data = self._api_get("/wiki/v2/spaces", token, sp_params)
            spaces.extend(spaces_data.get("items") or [])
            next_sp = str(spaces_data.get("page_token") or "").strip()
            if not spaces_data.get("has_more") or not next_sp or next_sp in seen_sp_tokens:
                break
            seen_sp_tokens.add(next_sp)
            sp_page_token = next_sp

        synced_files: list[str] = []
        errors: list[str] = []
        discovered_minutes: list[str] = []
        indexed_entries: dict[str, dict[str, Any]] = {}
        nodes_scanned = 0
        docs_synced = 0
        unchanged_skipped = 0
        # Collect eligible candidate nodes first so we prioritize the most recently edited pages
        candidates: list[tuple[int, str, str, str, str, str, str]] = []

        def collect_nodes(space_id: str, space_name: str, parent_token: str, path_prefix: str, depth: int) -> None:
            nonlocal nodes_scanned
            if depth > max_depth:
                return
            node_page_token = ""
            seen_node_tokens: set[str] = set()
            while True:
                params: dict[str, Any] = {"page_size": 50}
                if parent_token:
                    params["parent_node_token"] = parent_token
                if node_page_token:
                    params["page_token"] = node_page_token
                ndata = self._api_get(f"/wiki/v2/spaces/{space_id}/nodes", token, params)
                nodes = ndata.get("items") or []
                nodes_scanned += len(nodes)

                for node in nodes:
                    title = str(node.get("title") or node.get("node_token") or "无标题")
                    node_token = str(node.get("node_token", ""))
                    obj_type = str(node.get("obj_type", ""))
                    obj_token = str(node.get("obj_token", ""))
                    edit_ts = int(node.get("obj_edit_time", "0") or "0")
                    full_path = f"{path_prefix}/{title}" if path_prefix else f"{space_name}/{title}"

                    if obj_type == "docx" and obj_token:
                        wiki_url = str(
                            node.get("url")
                            or (f"https://feishu.cn/wiki/{node_token}" if node_token else f"https://feishu.cn/docx/{obj_token}")
                        ).strip()
                        indexed_entries[obj_token] = {
                            "doc_token": obj_token,
                            "node_token": node_token,
                            "space_id": space_id,
                            "kind": "wiki",
                            "title": title,
                            "path": full_path,
                            "url": wiki_url,
                            "actor": "other",
                            "modified_time": edit_ts,
                            "modified_at": _format_unix_ts(edit_ts),
                            "last_seen_at": now_iso,
                        }
                        prev_ts = int(wiki_watermarks.get(obj_token, 0))
                        # Never skip tracked wiki edits across >24h sleep gaps
                        if prev_ts > 0:
                            should_sync_wiki = edit_ts > prev_ts
                        else:
                            should_sync_wiki = edit_ts == 0 or edit_ts > cutoff
                        if should_sync_wiki:
                            candidates.append((edit_ts, space_id, node_token, obj_token, title, full_path, wiki_url))

                    if node.get("has_child") and node_token:
                        try:
                            collect_nodes(space_id, space_name, node_token, full_path, depth + 1)
                        except RuntimeError as exc:
                            errors.append(f"wiki subtree {full_path}: {exc}")

                next_node = str(ndata.get("page_token") or "").strip()
                if not ndata.get("has_more") or not next_node or next_node in seen_node_tokens:
                    break
                seen_node_tokens.add(next_node)
                node_page_token = next_node

        for sp in spaces:
            sid = str(sp.get("space_id", ""))
            sname = str(sp.get("name") or sid)
            if sid:
                try:
                    collect_nodes(sid, sname, "", "", 0)
                except RuntimeError as exc:
                    errors.append(f"space {sname}: {exc}")

        # Prioritize most recently edited Wiki pages
        candidates.sort(key=lambda item: item[0], reverse=True)
        selected_candidates = candidates if max_docs is None else candidates[:max_docs]
        for edit_ts, space_id, node_token, obj_token, title, full_path, wiki_url in selected_candidates:
            try:
                raw_data = self._api_get(f"/docx/v1/documents/{obj_token}/raw_content", token)
                content = str(raw_data.get("content", "")).strip()
                if content:
                    discovered_minutes.extend(extract_minute_tokens(content))
                    md_body, snippet = self._build_doc_inbox_payload(
                        kind_label="飞书知识库",
                        display_path=full_path,
                        doc_token=obj_token,
                        doc_url=wiki_url,
                        modified_ts=edit_ts,
                        content=content,
                        extra_meta_lines=[f"- space_id: `{space_id}`"],
                        save_baseline=False,
                    )
                    if obj_token in indexed_entries:
                        indexed_entries[obj_token]["snippet"] = snippet
                    if md_body is not None:
                        wiki_ts = (
                            datetime.fromtimestamp(edit_ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
                            if edit_ts > 0
                            else None
                        )
                        # Shared enterprise Wiki pages are tagged actor='other' so org docs never masquerade as user principles
                        rel, created = ingest_text(
                            self.workspace,
                            md_body,
                            source="feishu:wiki",
                            actor="other",
                            title=f"feishu-wiki-{title}",
                            timestamp=wiki_ts,
                            tags=["bootstrap"] if is_bootstrap else None,
                        )
                        if created:
                            synced_files.append(rel)
                    else:
                        unchanged_skipped += 1
                    self._save_doc_baseline(obj_token, content)
                    wiki_watermarks[obj_token] = edit_ts or int(time.time())
                    docs_synced += 1
            except RuntimeError as exc:
                errors.append(f"{full_path}: {exc}")

        self._update_doc_index(indexed_entries)

        def _merge_wiki(st: dict[str, Any]) -> None:
            wm = dict(st.get("wiki_watermarks") or {})
            for k, v in wiki_watermarks.items():
                wm[k] = max(int(wm.get(k, 0)), v)
            st["wiki_watermarks"] = wm

        self.update_sync_state(_merge_wiki)
        if discovered_minutes:
            self.queue_minute_tokens(discovered_minutes, source="wiki")
        return {
            "spaces_scanned": len(spaces),
            "nodes_scanned": nodes_scanned,
            "indexed_docs": len(indexed_entries),
            "docs_synced": docs_synced,
            "unchanged_skipped": unchanged_skipped,
            "files_ingested": synced_files,
            "errors": errors,
        }

    def queue_minute_tokens(self, tokens: list[str], *, source: str = "discovered") -> list[str]:
        """Queue newly discovered Feishu Minutes tokens for automatic transcript ingestion."""
        cleaned = [t.strip() for t in tokens if isinstance(t, str) and t.strip()]
        if not cleaned:
            return []
        added: list[str] = []
        now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

        def _merge(st: dict[str, Any]) -> None:
            synced = dict(st.get("synced_minutes") or {})
            pending = dict(st.get("pending_minute_tokens") or {})
            for tok in cleaned:
                prev = synced.get(tok)
                if isinstance(prev, dict) and prev.get("has_transcript"):
                    continue
                if tok not in pending:
                    pending[tok] = {"source": source, "queued_at": now_iso, "retries": 0}
                    added.append(tok)
            st["pending_minute_tokens"] = pending

        self.update_sync_state(_merge)
        return added

    def _parse_transcript_payload(self, payload: Any) -> str:
        if isinstance(payload, dict):
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            paragraphs = data.get("paragraphs") or data.get("transcript") or []
        else:
            paragraphs = payload
        if isinstance(paragraphs, str):
            return paragraphs.strip()
        if isinstance(paragraphs, list):
            t_lines: list[str] = []
            for p in paragraphs:
                if isinstance(p, dict):
                    spk = p.get("speaker_name") or p.get("speaker", "")
                    txt = p.get("text") or p.get("content") or ""
                    if txt:
                        t_lines.append(f"- **{spk}**: {txt}" if spk else f"- {txt}")
                else:
                    s = str(p).strip()
                    if s:
                        t_lines.append(s)
            return "\n".join(t_lines).strip()
        return ""

    def _fetch_minute_transcript(self, minute_token: str, token: str) -> tuple[str, bool, str]:
        """Fetch Feishu Minutes transcript (handles real UTF-8 byte stream & JSON error/fallback).

        Returns (transcript_text, retryable_not_ready, error_msg).
        """
        safe_mtok = urllib.parse.quote(minute_token.strip(), safe="")
        # Preserve unit-test compatibility when only http_fn is mocked (bytes_http_fn untouched)
        if self._http_bytes is _default_http_bytes and self._http is not _default_http_json:
            try:
                tr_data = self._api_get(
                    f"/minutes/v1/minutes/{safe_mtok}/transcript",
                    token,
                    {"need_speaker": "true", "need_timestamp": "true", "file_format": "txt"},
                )
                return self._parse_transcript_payload(tr_data), False, ""
            except RuntimeError as exc:
                msg = str(exc)
                return "", ("2091003" in msg), msg

        qs = urllib.parse.urlencode(
            {"need_speaker": "true", "need_timestamp": "true", "file_format": "txt"}
        )
        url = f"{FEISHU_API_BASE}/minutes/v1/minutes/{safe_mtok}/transcript?{qs}"
        try:
            raw_bytes = self._http_bytes(url, {"Authorization": f"Bearer {token}"})
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace") if hasattr(exc, "read") else str(exc)
            transient_http = exc.code in (408, 429, 500, 502, 503, 504)
            try:
                err_obj = json.loads(err_body)
                code = err_obj.get("code")
                msg = f"code={code}: {err_obj.get('msg', '')}"
                if code == 2091003:
                    return "", True, f"妙记仍在转写中（{msg}）"
                if code == 2091005:
                    return "", False, f"无转写导出权限，请确认已开通 minutes:minutes.transcript:export（{msg}）"
                return "", transient_http, msg
            except json.JSONDecodeError:
                return "", transient_http, f"HTTP {exc.code}: {err_body[:200]}"
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, OSError) as exc:
            return "", True, str(exc)
        except Exception as exc:  # noqa: BLE001
            return "", False, str(exc)

        text = _decode_text_bytes(raw_bytes).strip()
        if not text:
            return "", True, "转写返回为空，可能仍在处理中"

        # Feishu returns JSON on error (or in JSON-based mocks) and plain UTF-8 text on real 200 OK
        if text.startswith("{"):
            try:
                obj = json.loads(text)
                if isinstance(obj, dict):
                    code = obj.get("code")
                    if code == 2091003:
                        return "", True, f"妙记仍在转写中（code=2091003: {obj.get('msg', '')}）"
                    if code not in (None, 0):
                        msg = f"code={code}: {obj.get('msg', '')}"
                        if code == 2091005:
                            return "", False, f"无转写导出权限，请确认已开通 minutes:minutes.transcript:export（{msg}）"
                        return "", False, msg
                    parsed = self._parse_transcript_payload(obj)
                    if parsed:
                        return parsed, False, ""
            except json.JSONDecodeError:
                pass
        return text, False, ""

    def sync_minute(self, minute_token: str, *, is_bootstrap: bool = False) -> dict[str, Any]:
        """Fetch a specific Feishu Minutes recording metadata & full transcript into inbox/."""
        clean_tok = minute_token.strip()
        if not clean_tok or not re.fullmatch(r"[A-Za-z0-9_-]{4,128}", clean_tok):
            raise ValueError(f"Invalid minute_token: {minute_token!r}")
        token = self.get_valid_user_token()
        my_open_id = str(self.load_tokens().get("open_id", "")).strip()
        meta_data = self._api_get(f"/minutes/v1/minutes/{urllib.parse.quote(clean_tok, safe='')}", token)
        minute = meta_data.get("minute") or meta_data
        title = str(minute.get("title") or f"minute-{clean_tok}")
        owner_id = str(minute.get("owner_id", "")).strip()
        duration_txt = _format_duration_ms(minute.get("duration"))
        raw_ct = minute.get("create_time")
        create_sec = 0
        try:
            ct_val = int(str(raw_ct or "0").strip())
            create_sec = ct_val // 1000 if ct_val > 10_000_000_000 else ct_val
        except (ValueError, TypeError):
            create_sec = 0

        transcript_text, retryable, err_msg = self._fetch_minute_transcript(clean_tok, token)
        if retryable:
            return {
                "ok": False,
                "retryable": True,
                "minute_token": clean_tok,
                "title": title,
                "error": err_msg,
            }

        has_transcript = bool(transcript_text)
        body_transcript = transcript_text if has_transcript else f"（获取转写失败：{err_msg or '无转写内容'}）"
        if len(body_transcript) > 80_000:
            body_transcript = body_transcript[:80_000] + "\n\n... [妙记转写超长，已截断至 80000 字符]"

        meta_lines = [
            f"# 飞书妙记：{title}",
            "",
            f"- minute_token: `{clean_tok}`",
            f"- 创建时间：{_format_unix_ts(create_sec or raw_ct)}",
        ]
        if duration_txt:
            meta_lines.append(f"- 时长：{duration_txt}")
        if my_open_id and owner_id == my_open_id:
            meta_lines.append("- 所有者：我（本人发起/录制）")
        if minute.get("url"):
            meta_lines.append(f"- 链接：{minute.get('url', '')}")
        meta_lines.extend(["", "## 转写全文", "", body_transcript])
        body = "\n".join(meta_lines)

        minute_ts = (
            datetime.fromtimestamp(create_sec, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
            if create_sec > 0
            else None
        )
        rel, created = ingest_text(
            self.workspace,
            body,
            source="feishu:minutes",
            actor="other",
            title=f"feishu-minute-{title}",
            timestamp=minute_ts,
            tags=["bootstrap"] if is_bootstrap else None,
        )

        now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

        def _mark_synced(st: dict[str, Any]) -> None:
            synced = dict(st.get("synced_minutes") or {})
            synced[clean_tok] = {
                "title": title,
                "path": rel,
                "has_transcript": has_transcript,
                "synced_at": now_iso,
            }
            st["synced_minutes"] = synced
            pending = dict(st.get("pending_minute_tokens") or {})
            pending.pop(clean_tok, None)
            st["pending_minute_tokens"] = pending

        self.update_sync_state(_mark_synced)
        return {
            "ok": True,
            "minute_token": clean_tok,
            "title": title,
            "path": rel,
            "created": created,
            "has_transcript": has_transcript,
            "transcript_error": err_msg if not has_transcript else "",
        }

    def ensure_minutes_event_subscription(self) -> dict[str, Any]:
        """Best-effort subscribe user to `minutes.minute.generated_v1` real-time push events."""
        state = self.load_sync_state()
        if state.get("minutes_event_subscribed"):
            return {"ok": True, "already_subscribed": True}
        try:
            token = self.get_valid_user_token()
            self._api_post(
                "/minutes/v1/minutes/subscription",
                token,
                {"event_type": "minutes.minute.generated_v1"},
            )
            now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            self.update_sync_state(
                lambda st: st.update({"minutes_event_subscribed": True, "minutes_event_subscribed_at": now_iso})
            )
            return {"ok": True, "subscribed": True}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def discover_minutes_from_messages(
        self,
        *,
        lookback_hours: int | None = None,
        max_messages_per_query: int = 20,
    ) -> list[str]:
        """Proactively discover Feishu Minutes tokens from message search (including Feishu Minutes notification cards)."""
        token = self.get_valid_user_token()
        hours = lookback_hours if lookback_hours is not None else max(24, self.config.feishu_sync_lookback_hours)
        start_ts = str(int(time.time() - hours * 3600))
        end_ts = str(int(time.time() + 60))

        seen_mids: set[str] = set()
        found_tokens: list[str] = []
        for q in ("妙记", "minutes"):
            try:
                data = self._api_post(
                    "/search/v2/message",
                    token,
                    {"query": q, "start_time": start_ts, "end_time": end_ts},
                    {"page_size": max(1, min(50, max_messages_per_query))},
                )
            except RuntimeError:
                continue
            for entry in (data.get("items") or [])[:max_messages_per_query]:
                if not isinstance(entry, str) or not entry or entry in seen_mids:
                    continue
                seen_mids.add(entry)
                try:
                    mdata = self._api_get(f"/im/v1/messages/{entry}", token)
                    for item in mdata.get("items") or []:
                        raw_body = str((item.get("body") or {}).get("content", ""))
                        found_tokens.extend(extract_minute_tokens(raw_body))
                except RuntimeError:
                    continue

        if found_tokens:
            self.queue_minute_tokens(found_tokens, source="search:message")
        return list(dict.fromkeys(found_tokens))

    def sync_minutes(
        self,
        *,
        lookback_hours: int | None = None,
        max_minutes: int | None = None,
        max_retries: int = 24,
        discover_from_search: bool = True,
        is_bootstrap: bool = False,
    ) -> dict[str, Any]:
        """Discover & drain Feishu Minutes tokens (auto-retrying recordings still transcribing)."""
        discovered_count = 0
        if discover_from_search:
            try:
                discovered_count = len(self.discover_minutes_from_messages(lookback_hours=lookback_hours))
            except Exception:  # noqa: BLE001
                discovered_count = 0

        state = self.load_sync_state()
        pending = dict(state.get("pending_minute_tokens") or {})
        synced = dict(state.get("synced_minutes") or {})

        # Opportunistically register real-time minutes event subscription once if basic:read is granted
        if not state.get("minutes_event_subscribed") and self.is_authorized():
            tok_scope = str(self.load_tokens().get("scope", ""))
            if "minutes:minutes.basic:read" in tok_scope:
                self.ensure_minutes_event_subscription()

        synced_files: list[str] = []
        errors: list[str] = []
        deferred: list[str] = []
        processed = 0

        for mtok in list(pending.keys()):
            if max_minutes is not None and processed >= max_minutes:
                break
            prev = synced.get(mtok)
            if isinstance(prev, dict) and prev.get("has_transcript"):
                self.update_sync_state(lambda st, t=mtok: (st.get("pending_minute_tokens") or {}).pop(t, None))
                continue
            try:
                res = self.sync_minute(mtok, is_bootstrap=is_bootstrap)
                processed += 1
                if res.get("retryable"):
                    retries = int((pending.get(mtok) or {}).get("retries", 0) or 0) + 1
                    if retries >= max_retries:
                        self.update_sync_state(lambda st, t=mtok: (st.get("pending_minute_tokens") or {}).pop(t, None))
                        errors.append(f"{mtok}: exceeded retry limit ({res.get('error', '')})")
                    else:
                        def _bump(st: dict[str, Any], t: str = mtok, r: int = retries) -> None:
                            p = dict(st.get("pending_minute_tokens") or {})
                            entry = dict(p.get(t) or {})
                            entry["retries"] = r
                            p[t] = entry
                            st["pending_minute_tokens"] = p

                        self.update_sync_state(_bump)
                        deferred.append(mtok)
                elif res.get("created") and res.get("path"):
                    synced_files.append(str(res["path"]))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{mtok}: {exc}")
                retries = int((pending.get(mtok) or {}).get("retries", 0) or 0) + 1
                if retries >= max_retries:
                    self.update_sync_state(lambda st, t=mtok: (st.get("pending_minute_tokens") or {}).pop(t, None))
                else:
                    def _bump_err(st: dict[str, Any], t: str = mtok, r: int = retries) -> None:
                        p = dict(st.get("pending_minute_tokens") or {})
                        entry = dict(p.get(t) or {})
                        entry["retries"] = r
                        p[t] = entry
                        st["pending_minute_tokens"] = p

                    self.update_sync_state(_bump_err)

        return {
            "discovered_from_search": discovered_count,
            "processed": processed,
            "deferred_not_ready": len(deferred),
            "files_ingested": synced_files,
            "errors": errors,
        }

    # ── 4. Bi-directional Bot DM Notification & Reply Sync ────────────────

    def send_dm(
        self,
        text: str,
        *,
        receive_open_id: str = "",
        msg_type: str = "text",
        content: dict[str, Any] | str | None = None,
        max_retries: int = 3,
        retry_backoff_sec: float = 1.5,
    ) -> dict[str, Any]:
        """Send a direct message (text or Card JSON 2.0 interactive) to the authorized user with retry & fallback."""
        eff_type = (msg_type or "text").strip().lower()
        if eff_type not in ("text", "interactive", "post"):
            eff_type = "text"

        fallback_plain = markdown_to_plain_text(text) if eff_type != "text" else text
        if eff_type == "text" or content is None:
            eff_type = "text"
            serialized_content = json.dumps({"text": text}, ensure_ascii=False)
            relay_payload: dict[str, Any] = {"text": text}
        else:
            serialized_content = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
            relay_payload = {
                "text": fallback_plain or text,
                "msg_type": eff_type,
                "content": content,
            }

        def _dispatch(dispatch_type: str, dispatch_content_str: str, dispatch_relay_payload: dict[str, Any]) -> dict[str, Any]:
            if self.uses_relay():
                user_token = self.get_valid_user_token()
                resp = self._http(
                    "POST",
                    f"{self.config.feishu_relay_url}/api/dm/send",
                    self._relay_headers(user_token),
                    dispatch_relay_payload,
                )
                chat_id = str(resp.get("chat_id", ""))
                if chat_id:
                    self.update_sync_state(lambda st: st.__setitem__("bot_dm_chat_id", chat_id))
                return {"ok": True, "message_id": resp.get("message_id", ""), "chat_id": chat_id}

            target_open_id = receive_open_id or self.load_tokens().get("open_id", "")
            if not target_open_id:
                raise RuntimeError("No target user open_id available. Complete Feishu OAuth first.")

            tenant_token = self.get_tenant_token()
            data = self._api_post(
                "/im/v1/messages",
                tenant_token,
                {
                    "receive_id": target_open_id,
                    "msg_type": dispatch_type,
                    "content": dispatch_content_str,
                },
                params={"receive_id_type": "open_id"},
            )
            chat_id = str(data.get("chat_id", ""))
            if chat_id:
                self.update_sync_state(lambda st: st.__setitem__("bot_dm_chat_id", chat_id))
            return {"ok": True, "message_id": data.get("message_id", ""), "chat_id": chat_id}

        attempts = max(1, int(max_retries))
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                return _dispatch(eff_type, serialized_content, relay_payload)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if _is_retryable_feishu_error(exc) and attempt < attempts - 1:
                    if retry_backoff_sec > 0:
                        time.sleep(retry_backoff_sec * (attempt + 1))
                    continue
                if eff_type != "text" and fallback_plain and not _is_retryable_feishu_error(exc):
                    plain_str = json.dumps({"text": fallback_plain}, ensure_ascii=False)
                    return _dispatch("text", plain_str, {"text": fallback_plain})
                raise
        assert last_exc is not None
        raise last_exc

    def poll_bot_dm_incoming(self) -> list[dict[str, Any]]:
        """Fast lightweight poll for brand-new user messages sent to the Better Me Feishu bot."""
        if self.uses_relay():
            if not self.is_authorized():
                return []
            user_token = self.get_valid_user_token()
            resp = self._http(
                "GET",
                f"{self.config.feishu_relay_url}/api/events/poll?timeout=0",
                self._relay_headers(user_token),
                None,
            )
            parsed_items: list[dict[str, Any]] = []
            for ev in resp.get("events") or []:
                if self._is_minute_event(ev):
                    self.handle_ws_minute_event(ev)
                    continue
                parsed = self.handle_ws_message_event(ev)
                if parsed:
                    parsed_items.append(parsed)
            return parsed_items

        state = self.load_sync_state()
        chat_id = str(state.get("bot_dm_chat_id", ""))
        if not chat_id:
            return []

        dm_state = self.load_bot_dm_state()
        tenant_token = self.get_tenant_token()
        cursor = int(dm_state.get("bot_dm_cursor", 0) or 0)
        replied_ids: list[str] = list(dm_state.get("replied_bot_dm_ids") or [])
        replied_set = set(replied_ids)

        # Look back slightly before cursor so messages in the same second aren't missed; dedup via message_id
        start_ts = max(0, cursor - 5) if cursor else int(time.time() - 300)

        msg_data = self._api_get(
            "/im/v1/messages",
            tenant_token,
            {
                "container_id_type": "chat",
                "container_id": chat_id,
                "start_time": str(start_ts),
                "sort_type": "ByCreateTimeAsc",
                "page_size": 30,
            },
        )
        items = msg_data.get("items") or []
        incoming: list[dict[str, Any]] = []
        max_ts = cursor

        for msg in items:
            if msg.get("deleted"):
                continue
            msg_id = str(msg.get("message_id", ""))
            sender = msg.get("sender") or {}
            if sender.get("sender_type") == "app":
                continue  # Never reply to Better Me's own messages
            if msg_id and msg_id in replied_set:
                continue

            create_ms = int(msg.get("create_time", "0") or "0")
            create_sec = create_ms // 1000 if create_ms > 10_000_000_000 else create_ms
            max_ts = max(max_ts, create_sec)

            msg_type = str(msg.get("msg_type", "text"))
            raw_body = str((msg.get("body") or {}).get("content", ""))
            if msg_type == "image":
                img_key = _extract_image_key(raw_body)
                ocr_txt = self._ocr_message_image(msg_id, img_key, token=tenant_token)
                text = f"[图片截图OCR] {ocr_txt}" if ocr_txt else f"[image] {img_key}"
            elif msg_type == "file":
                file_key, file_name = _extract_file_info(raw_body)
                file_txt = self._extract_message_file(msg_id, file_key, file_name, token=tenant_token)
                text = file_txt or _extract_message_text(msg_type, raw_body)
            else:
                text = _extract_message_text(msg_type, raw_body)

            if not text:
                continue
            incoming.append(
                {
                    "message_id": msg_id,
                    "text": text,
                    "create_sec": create_sec,
                    "timestamp": datetime.fromtimestamp(create_sec, tz=timezone.utc).astimezone().isoformat(timespec="seconds"),
                }
            )
            if msg_id:
                replied_ids.append(msg_id)
                replied_set.add(msg_id)

        claimed_incoming: list[dict[str, Any]] = []
        if incoming or max_ts > cursor:
            def _save_dm(st: dict[str, Any]) -> None:
                st["bot_dm_cursor"] = max(int(st.get("bot_dm_cursor", 0) or 0), max_ts)
                existing_ids = list(st.get("replied_bot_dm_ids") or [])
                existing_set = set(existing_ids)
                for msg_item in incoming:
                    mid = str(msg_item.get("message_id") or "")
                    if mid and mid in existing_set:
                        continue
                    claimed_incoming.append(msg_item)
                    if mid:
                        existing_ids.append(mid)
                        existing_set.add(mid)
                st["replied_bot_dm_ids"] = existing_ids[-500:]

            self.update_bot_dm_state(_save_dm)

        return claimed_incoming

    def sync_bot_dm(self) -> dict[str, Any]:
        """Pull unread user messages sent to the Better Me Feishu bot into inbox/ (when not handled in real time)."""
        incoming = self.poll_bot_dm_incoming()
        synced_files: list[str] = []
        for msg in incoming:
            rel, created = ingest_text(
                self.workspace,
                f"我在飞书直接回复 Better Me：\n\n{msg['text']}",
                source="feishu:bot_dm",
                actor="user",
                title="feishu-user-reply",
                timestamp=msg["timestamp"],
            )
            if created:
                synced_files.append(rel)
        return {"messages_fetched": len(incoming), "files_ingested": synced_files}

    def sync_all(
        self,
        *,
        chats: bool = True,
        p2p_discovery: bool = True,
        calendar: bool = True,
        docs: bool = True,
        wiki: bool = True,
        minutes: bool = True,
        bot_dm: bool = True,
        lookback_hours: int | None = None,
    ) -> dict[str, Any]:
        """Run all enabled Feishu sync streams with per-stream fault isolation."""
        summary: dict[str, Any] = {}
        tasks: list[tuple[str, Callable[[], dict[str, Any]]]] = []
        if bot_dm:
            tasks.append(("bot_dm", self.sync_bot_dm))
        if calendar:
            tasks.append(("calendar", self.sync_calendar))
        if p2p_discovery and chats:
            tasks.append(("p2p_discovery", lambda: self.discover_p2p_chats(lookback_hours=lookback_hours)))
        if chats:
            tasks.append(("chats", lambda: self.sync_chats(lookback_hours=lookback_hours)))
        if docs:
            tasks.append(("docs", lambda: self.sync_docs(lookback_hours=lookback_hours)))
        if wiki:
            tasks.append(("wiki", lambda: self.sync_wiki(lookback_hours=lookback_hours)))
        if minutes:
            tasks.append(("minutes", lambda: self.sync_minutes(lookback_hours=lookback_hours)))

        for name, fn in tasks:
            try:
                summary[name] = {"ok": True, **fn()}
            except Exception as exc:  # noqa: BLE001
                summary[name] = {"ok": False, "error": str(exc)}

        now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        self.update_sync_state(lambda st: st.__setitem__("last_sync_at", now_iso))
        return summary

    # ── 5. Historical Bootstrap & Active Read-Only Investigation Tools ───

    def bootstrap(
        self,
        *,
        days: int = 30,
        max_messages_per_chat: int | None = None,
        max_docs: int | None = None,
    ) -> dict[str, Any]:
        """One-time lossless historical backfill over the past N days to establish baseline context."""
        hours = max(24, days * 24)
        summary: dict[str, Any] = {}
        steps: list[tuple[str, Callable[[], dict[str, Any]]]] = [
            ("calendar", lambda: self.sync_calendar(past_hours=min(hours, 24 * 14), future_days=14, is_bootstrap=True)),
            ("p2p_discovery", lambda: self.discover_p2p_chats(lookback_hours=hours)),
            (
                "chats",
                lambda: self.sync_chats(
                    lookback_hours=hours,
                    ignore_cursors=True,
                    newest_first=True,
                    max_messages_per_chat=max_messages_per_chat,
                    is_bootstrap=True,
                ),
            ),
            ("docs", lambda: self.sync_docs(lookback_hours=hours, max_docs=max_docs, is_bootstrap=True)),
            ("wiki", lambda: self.sync_wiki(lookback_hours=hours, max_docs=max_docs, is_bootstrap=True)),
            ("minutes", lambda: self.sync_minutes(lookback_hours=hours, max_minutes=max_docs, is_bootstrap=True)),
        ]
        for name, fn in steps:
            try:
                summary[name] = {"ok": True, **fn()}
            except Exception as exc:  # noqa: BLE001
                summary[name] = {"ok": False, "error": str(exc)}
        now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        self.update_sync_state(lambda st: st.__setitem__("last_bootstrap_at", now_iso))
        return summary

    def search_messages_for_pa(self, query: str, *, days: int = 90, limit: int = 15) -> dict[str, Any]:
        """Allow Better Me to proactively search Feishu message history before asking me."""
        token = self.get_valid_user_token()
        tok_meta = self.load_tokens()
        my_open_id = tok_meta.get("open_id", "")
        state = self.load_sync_state()
        user_names: dict[str, str] = dict(state.get("user_names") or {})

        start_ts = str(int(time.time() - days * 86400))
        end_ts = str(int(time.time() + 60))
        data = self._api_post(
            "/search/v2/message",
            token,
            {"query": query, "start_time": start_ts, "end_time": end_ts},
            params={"page_size": min(50, max(5, limit))},
        )
        raw_items = (data.get("items") or [])[:limit]
        hits: list[dict[str, Any]] = []
        for entry in raw_items:
            if isinstance(entry, dict):
                meta = entry.get("meta_data") or entry
                from_id = str(meta.get("from_id", ""))
                who = "我" if (my_open_id and from_id == my_open_id) else self.resolve_user_name(
                    from_id, token=token, cache=user_names
                )
                snippet = re.sub(r"<[^>]+>", "", str(entry.get("display_info") or "")).strip()
                hits.append(
                    {
                        "message_id": meta.get("message_id") or entry.get("id", ""),
                        "chat_id": meta.get("chat_id", ""),
                        "is_p2p": bool(meta.get("is_p2p_chat", False)),
                        "sender": who,
                        "time": meta.get("create_time", ""),
                        "snippet": snippet[:300],
                    }
                )
            elif isinstance(entry, str) and entry.startswith("om_"):
                try:
                    mdata = self._api_get(f"/im/v1/messages/{entry}", token)
                    mitems = mdata.get("items") or []
                    if mitems:
                        lines, _, _, _, _, _ = self._format_messages_list(
                            mitems, token=token, my_open_id=my_open_id, user_names=user_names, max_ocr_images=0
                        )
                        hits.append(
                            {
                                "message_id": entry,
                                "chat_id": mitems[0].get("chat_id", ""),
                                "snippet": lines[0] if lines else "",
                            }
                        )
                except RuntimeError:
                    continue

        def _merge_names(st: dict[str, Any]) -> None:
            merged = dict(st.get("user_names") or {})
            merged.update(user_names)
            st["user_names"] = merged

        self.update_sync_state(_merge_names)
        return {"ok": True, "query": query, "count": len(hits), "hits": hits}

    def search_docs_for_pa(self, query: str = "", *, limit: int = 15) -> dict[str, Any]:
        """Search or list the local Feishu Docs & Wiki catalog index (title, path, URL, snippet, updated time)."""
        index = self.load_doc_index()
        q = (query or "").strip().lower()
        terms = [t for t in re.split(r"\s+", q) if t]
        matches: list[dict[str, Any]] = []
        for tok, meta in index.items():
            if not isinstance(meta, dict):
                continue
            hay = " ".join(
                str(meta.get(k, ""))
                for k in ("title", "path", "snippet", "url", "doc_token")
            ).lower()
            if terms and not all(term in hay for term in terms):
                continue
            matches.append(
                {
                    "doc_token": str(meta.get("doc_token") or tok),
                    "kind": str(meta.get("kind") or "docx"),
                    "title": str(meta.get("title") or ""),
                    "path": str(meta.get("path") or ""),
                    "url": str(meta.get("url") or f"https://feishu.cn/docx/{tok}"),
                    "actor": str(meta.get("actor") or "other"),
                    "modified_time": int(meta.get("modified_time") or 0),
                    "modified_at": str(meta.get("modified_at") or ""),
                    "snippet": str(meta.get("snippet") or ""),
                }
            )
        matches.sort(key=lambda x: x["modified_time"], reverse=True)
        capped = matches[: max(1, min(int(limit), 50))]
        return {
            "ok": True,
            "query": query,
            "total_indexed": len(index),
            "count": len(capped),
            "docs": capped,
        }

    def read_doc_for_pa(self, doc_token_or_url: str) -> dict[str, Any]:
        """Allow Better Me to read a Feishu docx or wiki page on demand by token or URL."""
        token = self.get_valid_user_token()
        raw = doc_token_or_url.strip()

        wiki_match = re.search(r"/wiki/([A-Za-z0-9_-]+)", raw)
        docx_match = re.search(r"/docx/([A-Za-z0-9_-]+)", raw)

        obj_token = ""
        title = ""
        if wiki_match:
            node_token = wiki_match.group(1)
            ndata = self._api_get("/wiki/v2/spaces/get_node", token, {"token": node_token})
            node = ndata.get("node") or {}
            obj_token = str(node.get("obj_token", ""))
            title = str(node.get("title", ""))
        elif docx_match:
            obj_token = docx_match.group(1)
        else:
            obj_token = raw

        if not obj_token or not re.fullmatch(r"[A-Za-z0-9_-]{4,128}", obj_token):
            return {"ok": False, "status": "invalid_arguments", "error": f"Invalid doc token: {raw!r}"}

        raw_data = self._api_get(f"/docx/v1/documents/{urllib.parse.quote(obj_token, safe='')}/raw_content", token)
        content = str(raw_data.get("content", "")).strip()
        # Do NOT overwrite sync baseline during on-demand read_feishu_doc; background sync owns baseline diffs.
        return {"ok": True, "doc_token": obj_token, "title": title, "content": content[:18000]}

    def read_minute_for_pa(self, minute_token_or_url: str) -> dict[str, Any]:
        """Allow Better Me to read a Feishu Minutes recording transcript on demand by token or URL."""
        raw = minute_token_or_url.strip()
        tokens = extract_minute_tokens(raw)
        mtok = tokens[0] if tokens else raw
        if not mtok or not re.fullmatch(r"[A-Za-z0-9_-]{4,128}", mtok):
            return {"ok": False, "status": "invalid_arguments", "error": f"Invalid minute_token: {raw!r}"}
        token = self.get_valid_user_token()
        meta_data = self._api_get(f"/minutes/v1/minutes/{urllib.parse.quote(mtok, safe='')}", token)
        minute = meta_data.get("minute") or meta_data
        title = str(minute.get("title") or f"minute-{mtok}")
        transcript_text, retryable, err_msg = self._fetch_minute_transcript(mtok, token)
        if retryable:
            self.queue_minute_tokens([mtok], source="pa_on_demand")
            return {
                "ok": False,
                "status": "not_ready",
                "minute_token": mtok,
                "title": title,
                "error": err_msg,
            }
        if not transcript_text and err_msg:
            return {
                "ok": False,
                "status": "capability_missing",
                "capability": "feishu_minutes_transcript",
                "minute_token": mtok,
                "title": title,
                "error": err_msg,
            }
        return {
            "ok": True,
            "minute_token": mtok,
            "title": title,
            "duration": _format_duration_ms(minute.get("duration")),
            "create_time": _format_unix_ts(minute.get("create_time")),
            "url": str(minute.get("url", "")),
            "transcript": transcript_text[:24000],
        }

    def read_chat_history_for_pa(self, chat_id: str, *, hours: int = 168, limit: int = 50) -> dict[str, Any]:
        """Allow Better Me to inspect recent messages in a specific chat_id on demand."""
        token = self.get_valid_user_token()
        tok_meta = self.load_tokens()
        my_open_id = tok_meta.get("open_id", "")
        state = self.load_sync_state()
        user_names: dict[str, str] = dict(state.get("user_names") or {})

        start_ts = int(time.time() - hours * 3600)
        items = self._fetch_chat_messages_paginated(
            chat_id,
            token=token,
            start_ts=start_ts,
            max_messages=limit,
            sort_type="ByCreateTimeDesc",
        )
        lines, _, _, _, _, _ = self._format_messages_list(
            items, token=token, my_open_id=my_open_id, user_names=user_names, max_ocr_images=4
        )
        self.update_sync_state(lambda st: st.setdefault("user_names", {}).update(user_names))
        return {"ok": True, "chat_id": chat_id, "count": len(lines), "messages": "\n".join(lines[-limit:])}

    # ── Contact Graph Export (Read-Only, Zero LLM Tokens) ────────────────

    def export_contacts_for_graph(self, *, fetch_group_members: bool = True) -> dict[str, Any]:
        """Export Feishu colleagues & group memberships from local sync state + optional group member listing."""
        state = self.load_sync_state()
        tok_meta = self.load_tokens()
        my_open_id = str(tok_meta.get("open_id") or "").strip()
        user_names: dict[str, str] = dict(state.get("user_names") or {})
        known_chats: dict[str, Any] = dict(state.get("known_chats") or {})
        discovered_p2p: dict[str, str] = dict(state.get("discovered_p2p_chats") or {})

        user_chats: dict[str, set[str]] = {}
        user_small_chats: dict[str, set[str]] = {}
        for oid in list(user_names.keys()):
            if oid and oid != my_open_id:
                user_chats.setdefault(oid, set())
                user_small_chats.setdefault(oid, set())

        # Optionally enrich with group members from active chats (best-effort; ignores permission failures)
        member_fetch_errors = 0
        new_names: dict[str, str] = {}
        if fetch_group_members and self.is_configured() and self.is_authorized() and known_chats:
            try:
                token = self.get_valid_user_token()
            except Exception:  # noqa: BLE001
                token = ""
            if token:
                for chat_id in list(known_chats.keys())[:40]:
                    if not str(chat_id).startswith("oc_"):
                        continue
                    try:
                        data = self._api_get(
                            f"/im/v1/chats/{urllib.parse.quote(str(chat_id), safe='')}/members",
                            token,
                            {"member_id_type": "open_id", "page_size": 100},
                        )
                        raw_members = [m for m in (data.get("items") or []) if isinstance(m, dict)]
                        member_total = int(data.get("member_total") or len(raw_members))
                        is_small_chat = (not data.get("has_more")) and (0 < member_total <= 10)
                        for m in raw_members:
                            oid = str(m.get("member_id") or "").strip()
                            mname = str(m.get("name") or "").strip()
                            if not oid or oid == my_open_id:
                                continue
                            user_chats.setdefault(oid, set()).add(str(chat_id))
                            if is_small_chat:
                                user_small_chats.setdefault(oid, set()).add(str(chat_id))
                            if mname and oid not in user_names:
                                user_names[oid] = mname
                                new_names[oid] = mname
                    except Exception:  # noqa: BLE001
                        member_fetch_errors += 1
                        continue

        if new_names:
            self.update_sync_state(lambda st: st.setdefault("user_names", {}).update(new_names))

        # Attach P2P chat_ids if display name matches a known user_name
        name_to_oids: dict[str, list[str]] = {}
        for oid, nm in user_names.items():
            if oid != my_open_id and nm:
                name_to_oids.setdefault(nm.strip().casefold(), []).append(oid)
        for p2p_cid, label in discovered_p2p.items():
            clean_label = str(label or "").strip()
            if clean_label.startswith("私聊-"):
                clean_label = clean_label[3:].strip()
            clean_key = clean_label.casefold()
            if clean_key in name_to_oids and len(name_to_oids[clean_key]) == 1:
                user_chats.setdefault(name_to_oids[clean_key][0], set()).add(str(p2p_cid))

        contacts: list[dict[str, Any]] = []
        for oid, chats_set in sorted(user_chats.items()):
            if not oid or oid == my_open_id:
                continue
            disp = str(user_names.get(oid) or "").strip()
            contacts.append(
                {
                    "id_key": "feishu_open_id",
                    "external_id": oid,
                    "display_name": disp or oid[:12],
                    "aliases": [],
                    "tags": [],
                    "chats": sorted(chats_set),
                    "small_chats": sorted(user_small_chats.get(oid, set())),
                    "interaction_count": 0,
                    "last_contact_at": "",
                    "sensitivity": "normal",
                }
            )

        return {
            "ok": True,
            "contacts": contacts,
            "member_fetch_errors": member_fetch_errors,
        }

    # ── 6. Real-Time WebSocket Long Connection (im.message.receive_v1) ───

    def handle_ws_message_event(self, event_payload: dict[str, Any]) -> dict[str, Any] | None:
        """Parse & deduplicate an `im.message.receive_v1` event payload for Bot P2P DM."""
        event = event_payload.get("event") if "event" in event_payload else event_payload
        if not isinstance(event, dict):
            return None
        sender = event.get("sender") or {}
        if sender.get("sender_type") == "app":
            return None

        # Hard fail-closed identity filter: require authorized local owner + matching sender + strict p2p chat
        sender_open_id = str((sender.get("sender_id") or {}).get("open_id", "")).strip()
        my_open_id = str(self.load_tokens().get("open_id", "")).strip()
        if not my_open_id or not sender_open_id or sender_open_id != my_open_id:
            return None

        msg = event.get("message") or {}
        chat_type = str(msg.get("chat_type", "")).strip()
        if chat_type != "p2p":
            return None

        msg_id = str(msg.get("message_id", "")).strip()
        chat_id = str(msg.get("chat_id", "")).strip()
        if chat_id:
            def _set_dm_chat(st: dict[str, Any]) -> None:
                if st.get("bot_dm_chat_id") != chat_id:
                    st["bot_dm_chat_id"] = chat_id

            self.update_sync_state(_set_dm_chat)

        with self.workspace.file_lock("feishu_bot_dm_state"):
            dm_state = self.load_bot_dm_state()
            replied_ids: list[str] = list(dm_state.get("replied_bot_dm_ids") or [])
            if msg_id and msg_id in set(replied_ids):
                return None

            create_raw = msg.get("create_time", "0") or "0"
            try:
                create_val = int(str(create_raw))
                create_sec = create_val // 1000 if create_val > 10_000_000_000 else create_val
            except (ValueError, TypeError):
                create_sec = int(time.time())

            msg_type = str(msg.get("message_type") or msg.get("msg_type") or "text")
            raw_body = str(msg.get("content", ""))
            if msg_type == "image":
                img_key = _extract_image_key(raw_body)
                ocr_txt = ""
                if img_key:
                    try:
                        if self.uses_relay():
                            ocr_txt = self._ocr_relay_dm_image(msg_id, img_key)
                        else:
                            ocr_txt = self._ocr_message_image(msg_id, img_key, token=self.get_tenant_token())
                    except Exception:  # noqa: BLE001
                        ocr_txt = ""
                text = f"[图片截图OCR] {ocr_txt}" if ocr_txt else f"[image] {img_key}"
            elif msg_type == "file" and not self.uses_relay():
                file_key, file_name = _extract_file_info(raw_body)
                file_txt = ""
                if file_key:
                    try:
                        file_txt = self._extract_message_file(
                            msg_id, file_key, file_name, token=self.get_tenant_token()
                        )
                    except Exception:  # noqa: BLE001
                        file_txt = ""
                text = file_txt or _extract_message_text(msg_type, raw_body)
            else:
                text = _extract_message_text(msg_type, raw_body)

            if not text:
                return None

            dm_minutes = extract_minute_tokens(text) + extract_minute_tokens(raw_body)
            if dm_minutes:
                self.queue_minute_tokens(dm_minutes, source="bot_dm")

            if msg_id:
                replied_ids.append(msg_id)
            dm_state["bot_dm_cursor"] = max(int(dm_state.get("bot_dm_cursor", 0) or 0), create_sec)
            dm_state["replied_bot_dm_ids"] = replied_ids[-500:]
            self.save_bot_dm_state(dm_state)

        return {
            "message_id": msg_id,
            "chat_id": chat_id,
            "text": text,
            "create_sec": create_sec,
            "timestamp": datetime.fromtimestamp(create_sec, tz=timezone.utc).astimezone().isoformat(timespec="seconds"),
        }

    def _ocr_relay_dm_image(self, message_id: str, image_key: str) -> str:
        user_token = self.get_valid_user_token()
        qs = urllib.parse.urlencode({"message_id": message_id, "image_key": image_key})
        url = f"{self.config.feishu_relay_url}/api/dm/image?{qs}"
        raw_bytes = self._http_bytes(url, self._relay_headers(user_token))
        if not raw_bytes:
            return ""
        if self._ocr_fn is not None:
            return self._ocr_fn(raw_bytes)
        return ocr_image_bytes(raw_bytes, cache_dir=self.state_dir)

    def handle_ws_minute_event(self, event_payload: dict[str, Any]) -> dict[str, Any] | None:
        """Handle a `minutes.minute.generated_v1` push event by queueing and ingesting the recording."""
        header = event_payload.get("header") or {}
        event_type = str(header.get("event_type") or event_payload.get("event_type") or "")
        event = event_payload.get("event") if isinstance(event_payload.get("event"), dict) else event_payload
        if not isinstance(event, dict):
            return None
        if event_type and event_type != "minutes.minute.generated_v1":
            return None

        obj = event.get("object") if isinstance(event.get("object"), dict) else event
        mtok = str(obj.get("minute_token") or event.get("minute_token") or "").strip()
        if not mtok:
            return None

        # Fail-closed owner verification: require local authorized open_id; if event carries owner id, must match
        my_open_id = str(self.load_tokens().get("open_id", "")).strip()
        if not my_open_id:
            return None
        ev_open_id = ""
        for key in ("user_id", "owner_id", "operator_id"):
            val = event.get(key) or obj.get(key)
            if isinstance(val, dict) and val.get("open_id"):
                ev_open_id = str(val["open_id"]).strip()
                break
            if isinstance(val, str) and val.startswith("ou_"):
                ev_open_id = val.strip()
                break
        if ev_open_id and ev_open_id != my_open_id:
            return None

        self.queue_minute_tokens([mtok], source="event:generated")
        try:
            res = self.sync_minute(mtok)
            if res.get("ok") and res.get("created") and res.get("path") and self.on_inbox_event is not None:
                try:
                    self.on_inbox_event()
                except Exception:  # noqa: BLE001
                    pass
            return res
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "retryable": True, "minute_token": mtok, "error": str(exc)}

    @staticmethod
    def _is_minute_event(ev: Any) -> bool:
        if not isinstance(ev, dict):
            return False
        ev_type = str((ev.get("header") or {}).get("event_type") or ev.get("event_type") or "")
        if ev_type == "minutes.minute.generated_v1":
            return True
        inner = ev.get("event") if isinstance(ev.get("event"), dict) else {}
        if inner.get("minute_token"):
            return True
        obj = inner.get("object") if isinstance(inner.get("object"), dict) else {}
        return bool(obj.get("minute_token"))

    def start_relay_listener(self, on_message: Callable[[dict[str, Any]], None]) -> None:
        """Long-poll the central Better Me Feishu Relay for events strictly belonging to this user.

        Zero extra dependencies; wakes immediately (<50ms) when a message or minute event arrives on the relay.
        """
        print(f"[feishu relay-client] connecting to {self.config.feishu_relay_url} ...", flush=True)
        while True:
            if not self.is_authorized():
                time.sleep(3)
                continue
            try:
                user_token = self.get_valid_user_token()
                resp = self._http(
                    "GET",
                    f"{self.config.feishu_relay_url}/api/events/poll?timeout=20",
                    self._relay_headers(user_token),
                    None,
                )
                for ev in resp.get("events") or []:
                    try:
                        if self._is_minute_event(ev):
                            mres = self.handle_ws_minute_event(ev)
                            if mres:
                                print(
                                    f"[feishu relay-client] minute event {mres.get('minute_token')}: ok={mres.get('ok')} title={mres.get('title', '')}",
                                    flush=True,
                                )
                            continue
                        parsed = self.handle_ws_message_event(ev)
                        if parsed:
                            on_message(parsed)
                    except Exception as ev_exc:  # noqa: BLE001
                        print(f"[feishu relay-client] event handler error: {ev_exc}", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[feishu relay-client] poll error (retrying in 3s): {exc}", flush=True)
                time.sleep(3)

    def start_ws_listener(self, on_message: Callable[[dict[str, Any]], None]) -> None:
        """Start Feishu official WebSocket long-connection client (requires `lark-oapi`).

        Blocking call — run inside a dedicated daemon thread.
        Dispatches `on_message` asynchronously so Feishu's 3-second ACK limit is never exceeded.
        """
        import queue
        import threading
        import lark_oapi as lark  # type: ignore[import-not-found]

        if not self.is_configured():
            raise RuntimeError("FEISHU_APP_ID / FEISHU_APP_SECRET not configured.")

        msg_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()

        def _worker() -> None:
            while True:
                first = msg_queue.get()
                if first is None:
                    msg_queue.task_done()
                    return
                batch = [first]
                stop_after = False
                try:
                    # Coalesce rapid follow-up messages that arrived while Better Me was busy replying
                    while True:
                        try:
                            nxt = msg_queue.get_nowait()
                            if nxt is None:
                                stop_after = True
                                msg_queue.task_done()
                                break
                            batch.append(nxt)
                        except queue.Empty:
                            break
                    merged = dict(batch[-1])
                    merged["text"] = "\n".join(m["text"] for m in batch if m.get("text"))
                    on_message(merged)
                except Exception as exc:  # noqa: BLE001
                    print(f"[feishu ws] handler error: {exc}", flush=True)
                finally:
                    for _ in batch:
                        msg_queue.task_done()
                if stop_after:
                    return

        worker_thread = threading.Thread(target=_worker, name="feishu-ws-worker", daemon=True)
        worker_thread.start()

        def _on_p2_message(data: Any) -> None:
            try:
                raw_json = lark.JSON.marshal(data)
                payload = json.loads(raw_json) if isinstance(raw_json, str) else {}
                parsed = self.handle_ws_message_event(payload)
                if parsed:
                    msg_queue.put(parsed)
            except Exception as exc:  # noqa: BLE001
                print(f"[feishu ws] parse error: {exc}", flush=True)

        def _on_p2_minute(data: Any) -> None:
            try:
                raw_json = lark.JSON.marshal(data)
                payload = json.loads(raw_json) if isinstance(raw_json, str) else {}
                threading.Thread(
                    target=self.handle_ws_minute_event,
                    args=(payload,),
                    name="feishu-ws-minute",
                    daemon=True,
                ).start()
            except Exception as exc:  # noqa: BLE001
                print(f"[feishu ws] minute event error: {exc}", flush=True)

        builder = lark.EventDispatcherHandler.builder("", "").register_p2_im_message_receive_v1(_on_p2_message)
        if hasattr(builder, "register_p2_customized_event"):
            builder = builder.register_p2_customized_event("minutes.minute.generated_v1", _on_p2_minute)
        event_handler = builder.build()
        ws_client = lark.ws.Client(
            app_id=self.config.feishu_app_id,
            app_secret=self.config.feishu_app_secret,
            event_handler=event_handler,
            log_level=lark.LogLevel.WARNING,
        )
        try:
            ws_client.start()
        finally:
            msg_queue.put(None)
            worker_thread.join(timeout=2.0)
