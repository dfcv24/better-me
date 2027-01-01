"""Lightweight localhost-only (127.0.0.1:8791) Edge Companion Web UI for Mac, Windows, and Linux.

Gives non-technical users zero-terminal pairing, traffic-light diagnostics, per-project privacy rules,
quick chat with Brain, and one-click redacted issue report copying.
"""

from __future__ import annotations

import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import threading
from typing import Any
from urllib.parse import urlparse

from better_me_edge.client import BrainClientError
from better_me_edge.config import EdgeConfig
from better_me_edge.runner import EdgeRunner


EDGE_UI_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Better Me Edge · Companion</title>
<style>
  :root { --bg:#0d1117; --card:#161b22; --border:#30363d; --text:#e6edf3; --muted:#8b949e; --accent:#58a6ff; --ok:#3fb950; --warn:#d29922; --danger:#f85149; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); line-height:1.5; }
  .wrap { max-width:780px; margin:28px auto; padding:0 16px 40px; }
  h1 { font-size:20px; margin:0 0 4px; }
  .sub { color:var(--muted); font-size:12px; margin-bottom:20px; }
  .card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:16px 18px; margin-bottom:14px; }
  .card h2 { font-size:14px; margin:0 0 10px; display:flex; align-items:center; justify-content:space-between; }
  label { display:block; font-size:12px; color:var(--muted); margin:8px 0 4px; }
  input, select, textarea { width:100%; padding:8px 10px; border-radius:6px; border:1px solid var(--border); background:#0d1117; color:var(--text); font-size:13px; }
  .row { display:grid; grid-template-columns:1fr 1fr; gap:10px; }
  button { background:var(--accent); color:#0d1117; border:none; border-radius:6px; padding:7px 14px; font-weight:600; font-size:13px; cursor:pointer; margin-top:10px; }
  button.sec { background:#21262d; color:var(--text); border:1px solid var(--border); }
  .dot { display:inline-block; width:9px; height:9px; border-radius:50%; margin-right:6px; }
  .green { background:var(--ok); } .yellow { background:var(--warn); } .red { background:var(--danger); }
  .msg { font-size:12px; margin-top:8px; color:var(--ok); white-space:pre-wrap; }
  .msg.err { color:var(--danger); }
  table { width:100%; border-collapse:collapse; font-size:12px; margin-top:8px; }
  th, td { text-align:left; padding:6px 8px; border-bottom:1px solid var(--border); }
</style>
</head>
<body>
<div class="wrap">
  <div style="display:flex;align-items:center;justify-content:space-between;">
    <div>
      <h1>Better Me Edge</h1>
      <div class="sub" data-i18n="sub">Lightweight companion (localhost 127.0.0.1 only) · Collectors, offline queue, native push &amp; read-only MCP</div>
    </div>
    <button class="sec" style="margin:0;padding:5px 10px;font-size:12px;" onclick="toggleLang()" id="langBtn">中文</button>
  </div>

  <div class="card">
    <h2><span data-i18n="s1">1. Health Diagnostics</span> <button class="sec" style="margin:0;padding:4px 10px;font-size:12px;" onclick="refresh()" data-i18n="btn_ref">Refresh</button></h2>
    <div id="doctorBox" style="font-size:13px;">Loading...</div>
    <button class="sec" onclick="syncNow()" data-i18n="btn_sync">Sync Now</button>
    <button class="sec" onclick="copyDiag()" data-i18n="btn_diag">Copy Redacted Diagnostics</button>
    <div id="syncMsg" class="msg"></div>
  </div>

  <div class="card">
    <h2 data-i18n="s2">2. Pair with Better Me Brain</h2>
    <label data-i18n="lbl_uri">Paste Pairing URI from Brain Setup (<code>bm://pair?...</code>)</label>
    <input id="pairUri" placeholder="bm://pair?url=http%3A%2F%2F100.64.0.10%3A8790&code=..." />
    <label data-i18n="lbl_dev">Device Name (optional)</label>
    <input id="devName" placeholder="My MacBook / Office Windows" />
    <button onclick="doPair()" data-i18n="btn_pair">Pair Device</button>
    <div id="pairMsg" class="msg"></div>
  </div>

  <div class="card">
    <h2 data-i18n="s3">3. Project Privacy Rules &amp; Git Watch</h2>
    <div class="row">
      <div><label data-i18n="lbl_path">Local Project Directory Path</label><input id="projPath" placeholder="/Users/alex/code/my-app" /></div>
      <div><label data-i18n="lbl_pol">Privacy Policy</label><select id="projPolicy"><option value="normal">normal (redacted sync)</option><option value="local_only">local_only (local LLM only)</option><option value="ignore">ignore (never collect)</option></select></div>
    </div>
    <label><input id="projGit" type="checkbox" style="width:auto;margin-right:6px;" /> <span data-i18n="lbl_git">Collect Git commit summaries &amp; docs/*.md diffs (never uploads source code)</span></label>
    <button class="sec" onclick="addProject()" data-i18n="btn_proj">Save Project Rule</button>
    <table id="projTable"><thead><tr><th data-i18n="th_dir">Directory</th><th data-i18n="th_pol">Policy</th><th data-i18n="th_git">Git Watch</th></tr></thead><tbody></tbody></table>
  </div>

  <div class="card">
    <h2 data-i18n="s4">4. Quick Chat with Brain</h2>
    <textarea id="chatInput" rows="2" placeholder="Ask your Better Me Brain..."></textarea>
    <button onclick="sendChat()" data-i18n="btn_send">Send</button>
    <div id="chatReply" class="msg" style="color:var(--text);"></div>
  </div>
</div>
<script>
const I18N = {
  en: {
    sub: "Lightweight companion (localhost 127.0.0.1 only) · Collectors, offline queue, native push & read-only MCP",
    s1: "1. Health Diagnostics", btn_ref: "Refresh", btn_sync: "Sync Now", btn_diag: "Copy Redacted Diagnostics",
    s2: "2. Pair with Better Me Brain", lbl_uri: "Paste Pairing URI from Brain Setup (bm://pair?...)", lbl_dev: "Device Name (optional)", btn_pair: "Pair Device",
    s3: "3. Project Privacy Rules & Git Watch", lbl_path: "Local Project Directory Path", lbl_pol: "Privacy Policy",
    lbl_git: "Collect Git commit summaries & docs/*.md diffs (never uploads source code)", btn_proj: "Save Project Rule",
    th_dir: "Directory", th_pol: "Policy", th_git: "Git Watch",
    s4: "4. Quick Chat with Brain", btn_send: "Send"
  },
  zh: {
    sub: "随身边缘伴侣（仅本机 127.0.0.1 可访问）· 感官采集、断网缓传、原生通知与只读 MCP",
    s1: "1. 红绿灯状态体检", btn_ref: "刷新", btn_sync: "立即同步一次", btn_diag: "复制脱敏诊断报告",
    s2: "2. 配对 Better Me Brain", lbl_uri: "粘贴 Brain Setup 页生成的配对串（bm://pair?...）", lbl_dev: "本设备名称（可选）", btn_pair: "一键配对",
    s3: "3. 项目隐私白名单与 Git 监控", lbl_path: "本地项目目录绝对路径", lbl_pol: "隐私档位",
    lbl_git: "同时采集该仓库的 Git Commit 摘要与 docs/*.md 变更（绝不上传源码）", btn_proj: "保存项目规则",
    th_dir: "目录", th_pol: "策略", th_git: "Git 摘要",
    s4: "4. 向 Brain 快捷对话", btn_send: "发送"
  }
};
let LANG = localStorage.getItem("bm_lang") || ((navigator.language || "").toLowerCase().startsWith("zh") ? "zh" : "en");
function applyLang() {
  const dict = I18N[LANG] || I18N.en;
  document.querySelectorAll("[data-i18n]").forEach(el => { const k = el.getAttribute("data-i18n"); if (dict[k]) el.textContent = dict[k]; });
  document.getElementById("langBtn").textContent = LANG === "zh" ? "English" : "中文";
}
function toggleLang() { LANG = LANG === "zh" ? "en" : "zh"; localStorage.setItem("bm_lang", LANG); applyLang(); }
applyLang();
const EDGE_CSRF = "__EDGE_CSRF_TOKEN__";
function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }
let LAST_DOC = null;
async function api(path, method="GET", body=null) {
  const hdrs = { "X-Edge-CSRF": EDGE_CSRF };
  if (body) hdrs["Content-Type"] = "application/json";
  const res = await fetch(path, { method, headers: hdrs, body: body ? JSON.stringify(body) : null });
  return { ok: res.ok, data: await res.json().catch(() => ({})) };
}
async function refresh() {
  const r = await api("/api/status");
  if (!r.ok) return;
  LAST_DOC = r.data.doctor;
  const c = r.data.doctor.checks;
  document.getElementById("devName").value = r.data.config.device_name || "";
  const brainDot = c.brain.status === "green" ? "green" : "red";
  const queueDot = ["green","yellow","red"].includes(c.queue.status) ? c.queue.status : "yellow";
  const wxDot = c.wechat.ready ? "green" : "yellow";
  document.getElementById("doctorBox").innerHTML = `
    <div><span class="dot ${brainDot}"></span><strong>Brain 连接：</strong> ${c.brain.paired ? (c.brain.status==="green" ? `在线 (${esc(c.brain.latency_ms)}ms · ${esc(r.data.config.brain_url)})` : `离线 (${esc(c.brain.error)})`) : "尚未配对"}</div>
    <div><span class="dot ${queueDot}"></span><strong>本地队列：</strong> 待传 ${esc(c.queue.pending)} · 死信 ${esc(c.queue.dead_letter)} · 活跃会话草稿 ${esc(c.queue.active_drafts)}</div>
    <div><span class="dot green"></span><strong>桌面 Agent：</strong> Antigravity(${esc(c.agent_logs.detected_sessions.antigravity)}) / Codex(${esc(c.agent_logs.detected_sessions.codex)}) / Claude(${esc(c.agent_logs.detected_sessions.claude_code)})</div>
    <div><span class="dot ${wxDot}"></span><strong>微信只读：</strong> ${c.wechat.ready ? "就绪 ("+esc(c.wechat.active_wxid)+")" : esc(c.wechat.reason || "未开启")}</div>`;
  const tbody = document.querySelector("#projTable tbody");
  tbody.innerHTML = (r.data.config.project_rules || []).map(p => `<tr><td><code>${esc(p.path)}</code></td><td>${esc(p.policy)}</td><td>${p.git_watch?"开启":"关闭"}</td></tr>`).join("") || "<tr><td colspan=3 style='color:#8b949e'>暂未配置项目规则</td></tr>";
}
async function doPair() {
  const r = await api("/api/pair", "POST", { uri: document.getElementById("pairUri").value, device_name: document.getElementById("devName").value });
  const el = document.getElementById("pairMsg");
  el.className = r.ok ? "msg" : "msg err";
  el.textContent = r.ok ? `配对成功！device_id=${r.data.device_id}` : (r.data.error || "配对失败");
  if (r.ok) refresh();
}
async function addProject() {
  await api("/api/project", "POST", { path: document.getElementById("projPath").value, policy: document.getElementById("projPolicy").value, git_watch: document.getElementById("projGit").checked });
  document.getElementById("projPath").value = "";
  refresh();
}
async function syncNow() {
  const r = await api("/api/sync-once", "POST", { flush_agents: true });
  const el = document.getElementById("syncMsg");
  el.className = r.ok ? "msg" : "msg err";
  el.textContent = r.ok ? `同步完成：上传 ${r.data.flushed.sent} 条，剩余待传 ${r.data.flushed.queue.pending} 条` : (r.data.error || "失败");
  refresh();
}
async function sendChat() {
  const el = document.getElementById("chatReply");
  el.textContent = "思考中...";
  const r = await api("/api/chat", "POST", { text: document.getElementById("chatInput").value });
  el.className = r.ok ? "msg" : "msg err";
  el.textContent = r.ok ? (r.data.reply || "(空回复)") : (r.data.error || "失败");
}
function copyDiag() {
  if (!LAST_DOC) return;
  navigator.clipboard.writeText(JSON.stringify(LAST_DOC, null, 2));
  document.getElementById("syncMsg").textContent = "已复制脱敏诊断报告到剪贴板";
}
refresh();
</script>
</body>
</html>
"""


class EdgeLocalUIServer:
    """Strictly loopback-only (127.0.0.1) local web control plane for Better Me Edge."""

    def __init__(self, runner: EdgeRunner, *, port: int = 8791) -> None:
        self.runner = runner
        self.port = int(port)
        self._csrf_token = secrets.token_urlsafe(24)
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        runner = self.runner
        csrf_token = self._csrf_token

        def _is_loopback_host(host_hdr: str) -> bool:
            raw = (host_hdr or "").strip().lower()
            if not raw:
                return True
            try:
                parsed = urlparse(f"http://{raw}")
                host = parsed.hostname or ""
                _ = parsed.port
            except ValueError:
                return False
            return host in ("127.0.0.1", "localhost", "::1")

        def _is_same_origin_loopback(url_hdr: str, expected_port: int) -> bool:
            try:
                parsed = urlparse((url_hdr or "").strip())
                host = (parsed.hostname or "").lower()
                port = parsed.port
            except ValueError:
                return False
            if parsed.scheme != "http" or host not in ("127.0.0.1", "localhost", "::1"):
                return False
            if expected_port > 0 and port is not None and port != expected_port:
                return False
            return True

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(int(status))
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _check_loopback_and_csrf(self, *, is_post: bool) -> bool:
                if not _is_loopback_host(self.headers.get("Host") or ""):
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid Host header (DNS rebinding blocked)"})
                    return False
                bound_port = int(self.server.server_address[1]) if getattr(self, "server", None) else 0
                origin = (self.headers.get("Origin") or "").strip()
                if origin and not _is_same_origin_loopback(origin, bound_port):
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin request blocked"})
                    return False
                referer = (self.headers.get("Referer") or "").strip()
                if referer and not _is_same_origin_loopback(referer, bound_port):
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin referer blocked"})
                    return False
                if is_post:
                    ctype = (self.headers.get("Content-Type") or "").strip().lower()
                    if not ctype.startswith("application/json"):
                        self._send_json(
                            HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                            {"error": "Content-Type must be application/json"},
                        )
                        return False
                    # Browser requests carry Origin or Sec-Fetch-Site -> enforce per-instance CSRF token
                    if origin or self.headers.get("Sec-Fetch-Site"):
                        provided = (self.headers.get("X-Edge-CSRF") or "").strip()
                        if not provided or not hmac.compare_digest(provided, csrf_token):
                            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Missing or invalid X-Edge-CSRF token"})
                            return False
                return True

            def _read_json(self) -> tuple[bool, dict[str, Any]]:
                try:
                    length = int(self.headers.get("Content-Length", "0") or "0")
                except ValueError:
                    return False, {"error": "Invalid Content-Length header"}
                if length < 0 or length > 1024 * 1024:
                    return False, {"error": "Invalid payload size"}
                if length == 0:
                    return True, {}
                raw = self.rfile.read(length)
                try:
                    data = json.loads(raw.decode("utf-8"))
                    return True, (data if isinstance(data, dict) else {})
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return False, {"error": "Malformed JSON body"}

            def do_GET(self) -> None:  # noqa: N802
                if not self._check_loopback_and_csrf(is_post=False):
                    return
                path = urlparse(self.path).path.rstrip("/") or "/"
                if path == "/":
                    raw = EDGE_UI_HTML.replace("__EDGE_CSRF_TOKEN__", csrf_token).encode("utf-8")
                    self.send_response(int(HTTPStatus.OK))
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("X-Frame-Options", "DENY")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if path == "/api/status":
                    safe_cfg = runner.config.to_dict()
                    safe_cfg.pop("device_token", None)
                    self._send_json(HTTPStatus.OK, {"doctor": runner.doctor(), "config": safe_cfg})
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_loopback_and_csrf(is_post=True):
                    return
                path = urlparse(self.path).path.rstrip("/") or "/"
                ok_json, body = self._read_json()
                if not ok_json:
                    self._send_json(HTTPStatus.BAD_REQUEST, body)
                    return
                if path == "/api/pair":
                    uri = str(body.get("uri") or "").strip()
                    dev_name = str(body.get("device_name") or "").strip()
                    prev_dev_name = runner.config.device_name
                    if dev_name:
                        runner.config.device_name = dev_name
                    try:
                        res = runner.client.pair_from_uri(uri, self_identities=runner.detect_self_identities())
                        runner.restart_notification_thread()
                        safe = {k: v for k, v in res.items() if k != "device_token"}
                        self._send_json(HTTPStatus.OK, safe)
                    except (BrainClientError, ValueError) as exc:
                        runner.config.device_name = prev_dev_name
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if path == "/api/project":
                    p = str(body.get("path") or "").strip()
                    if not p:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing path"})
                        return
                    try:
                        raw_git_watch = body.get("git_watch")
                        git_watch_arg = None if raw_git_watch is None else bool(raw_git_watch)
                        rule = runner.config.upsert_project_rule(
                            Path(p),
                            policy=str(body.get("policy") or "normal"),
                            git_watch=git_watch_arg,
                        )
                        runner.config.save()
                        self._send_json(HTTPStatus.OK, rule.to_dict())
                    except ValueError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if path == "/api/sync-once":
                    res = runner.sync_once(flush_agents=bool(body.get("flush_agents", False)))
                    self._send_json(HTTPStatus.OK, res)
                    return
                if path == "/api/chat":
                    txt = str(body.get("text") or "").strip()
                    if not txt:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Empty message"})
                        return
                    try:
                        res = runner.client.chat(txt, session_hint="edge_local_ui")
                        self._send_json(HTTPStatus.OK, res)
                    except BrainClientError as exc:
                        self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        return _Handler

    def start(self) -> tuple[str, int]:
        httpd = ThreadingHTTPServer(("127.0.0.1", self.port), self._build_handler())
        httpd.daemon_threads = True
        self._httpd = httpd
        t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.25}, daemon=True, name="edge-local-ui")
        t.start()
        self._thread = t
        addr = httpd.server_address
        return str(addr[0]), int(addr[1])

    def stop(self) -> None:
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except OSError:
                pass
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
