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
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from better_me_edge import __version__ as EDGE_VERSION
from better_me_edge.client import BrainClientError
from better_me_edge.config import EdgeConfig
from better_me_edge.runner import EdgeRunner
from better_me_edge.updater import RuntimeUpdateError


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
  .ver-pill { display:inline-block; font-size:11px; color:var(--muted); border:1px solid var(--border); border-radius:999px; padding:1px 8px; margin-left:8px; font-weight:500; vertical-align:middle; }
  .update-box { margin-top:10px; padding:10px 12px; border-radius:8px; border:1px solid var(--border); background:#0d1117; font-size:12px; display:none; }
  .update-notes { margin:6px 0 8px; color:var(--muted); white-space:pre-wrap; max-height:140px; overflow:auto; }
  a.btn-link { display:inline-block; background:var(--accent); color:#0d1117; text-decoration:none; border-radius:6px; padding:5px 12px; font-weight:600; font-size:12px; margin-right:8px; margin-top:4px; }
  a.btn-link.sec { background:#21262d; color:var(--text); border:1px solid var(--border); }
  table { width:100%; border-collapse:collapse; font-size:12px; margin-top:8px; }
  th, td { text-align:left; padding:6px 8px; border-bottom:1px solid var(--border); }
</style>
</head>
<body>
<div class="wrap">
  <div style="display:flex;align-items:center;justify-content:space-between;">
    <div>
      <h1>Better Me Edge <span class="ver-pill" id="verBadge">v…</span></h1>
      <div class="sub" data-i18n="sub">Lightweight companion (localhost 127.0.0.1 only) · Collectors, offline queue, native push &amp; read-only MCP</div>
    </div>
    <button class="sec" style="margin:0;padding:5px 10px;font-size:12px;" onclick="toggleLang()" id="langBtn">中文</button>
  </div>

  <div class="card">
    <h2><span data-i18n="s1">1. Health Diagnostics</span> <button class="sec" style="margin:0;padding:4px 10px;font-size:12px;" onclick="refresh()" data-i18n="btn_ref">Refresh</button></h2>
    <div id="doctorBox" style="font-size:13px;">Loading...</div>
    <button class="sec" onclick="syncNow()" data-i18n="btn_sync">Sync Now</button>
    <button class="sec" onclick="copyDiag()" data-i18n="btn_diag">Copy Redacted Diagnostics</button>
    <button class="sec" onclick="checkUpdate()" id="updateBtn" data-i18n="btn_update">Check Update</button>
    <div id="syncMsg" class="msg"></div>
    <div id="updateBox" class="update-box"></div>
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
      <div><label data-i18n="lbl_pol">Privacy Policy</label><select id="projPolicy"><option value="normal" data-i18n="opt_normal">normal (redacted sync)</option><option value="local_only" data-i18n="opt_local">local_only (local LLM only)</option><option value="ignore" data-i18n="opt_ignore">ignore (never collect)</option></select></div>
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
    s1: "1. Health Diagnostics", btn_ref: "Refresh", btn_sync: "Sync Now", btn_diag: "Copy Redacted Diagnostics", btn_update: "Check Update",
    s2: "2. Pair with Better Me Brain", lbl_uri: "Paste Pairing URI from Brain Setup (bm://pair?...)", lbl_dev: "Device Name (optional)", btn_pair: "Pair Device",
    s3: "3. Project Privacy Rules & Git Watch", lbl_path: "Local Project Directory Path", lbl_pol: "Privacy Policy",
    opt_normal: "normal (redacted sync)", opt_local: "local_only (local LLM only)", opt_ignore: "ignore (never collect)",
    lbl_git: "Collect Git commit summaries & docs/*.md diffs (never uploads source code)", btn_proj: "Save Project Rule",
    th_dir: "Directory", th_pol: "Policy", th_git: "Git Watch",
    s4: "4. Quick Chat with Brain", btn_send: "Send",
    chat_ph: "Ask your Better Me Brain...",
    dev_ph: "My MacBook / Office Windows",
    loading: "Loading...",
    lbl_brain_conn: "Brain Connection:",
    online: "Online", offline: "Offline", not_paired: "Not paired yet",
    lbl_queue: "Local Queue:", pending: "Pending", dead_letter: "Dead-letter", active_drafts: "Active drafts",
    lbl_agents: "Desktop Agents:",
    lbl_wechat: "WeChat Read-Only:", ready: "Ready", disabled: "Not enabled",
    git_on: "On", git_off: "Off", no_rules: "No project rules configured yet",
    pair_ok: "Paired! device_id=", pair_fail: "Pairing failed",
    sync_done: (s, p) => `Sync complete: sent ${s}, remaining pending ${p}`,
    failed: "Failed",
    thinking: "Thinking...", empty_reply: "(empty reply)",
    diag_copied: "Copied redacted diagnostics to clipboard",
    upd_checking: "Checking for updates...",
    upd_latest: (v, src) => `Already up to date (v${v}) · via ${src}`,
    upd_avail: (cur, latest, src) => `New version v${latest} available (current v${cur}) · via ${src}`,
    upd_hot_btn: "One-Click Update & Restart",
    upd_hot_busy: "Downloading & verifying SHA-256...",
    upd_hot_done: (v) => `Updated to v${v}! Restarting Edge in place (permissions & config preserved)...`,
    upd_hot_reloaded: (v) => `Successfully upgraded to v${v}!`,
    upd_hot_manual_restart: (v) => `Installed v${v}! Restart Better Me Edge to activate.`,
    upd_dl_asset: (name) => `Download ${name}`,
    upd_view_rel: "View Release Page",
    upd_err: (e) => `Update check failed: ${e}`,
    upd_apply_err: (e) => `Hot update failed: ${e}`,
    src_github: "GitHub", src_brain: "Brain Proxy"
  },
  zh: {
    sub: "随身边缘伴侣（仅本机 127.0.0.1 可访问）· 感官采集、断网缓传、原生通知与只读 MCP",
    s1: "1. 红绿灯状态体检", btn_ref: "刷新", btn_sync: "立即同步一次", btn_diag: "复制脱敏诊断报告", btn_update: "检查更新",
    s2: "2. 配对 Better Me Brain", lbl_uri: "粘贴 Brain Setup 页生成的配对串（bm://pair?...）", lbl_dev: "本设备名称（可选）", btn_pair: "一键配对",
    s3: "3. 项目隐私白名单与 Git 监控", lbl_path: "本地项目目录绝对路径", lbl_pol: "隐私档位",
    opt_normal: "normal（脱敏同步）", opt_local: "local_only（仅本地模型）", opt_ignore: "ignore（永不采集）",
    lbl_git: "同时采集该仓库的 Git Commit 摘要与 docs/*.md 变更（绝不上传源码）", btn_proj: "保存项目规则",
    th_dir: "目录", th_pol: "策略", th_git: "Git 摘要",
    s4: "4. 向 Brain 快捷对话", btn_send: "发送",
    chat_ph: "向 Better Me Brain 提问…",
    dev_ph: "我的 MacBook / 公司电脑",
    loading: "加载中…",
    lbl_brain_conn: "Brain 连接：",
    online: "在线", offline: "离线", not_paired: "尚未配对",
    lbl_queue: "本地队列：", pending: "待传", dead_letter: "死信", active_drafts: "活跃会话草稿",
    lbl_agents: "桌面 Agent：",
    lbl_wechat: "微信只读：", ready: "就绪", disabled: "未开启",
    git_on: "开启", git_off: "关闭", no_rules: "暂未配置项目规则",
    pair_ok: "配对成功！device_id=", pair_fail: "配对失败",
    sync_done: (s, p) => `同步完成：上传 ${s} 条，剩余待传 ${p} 条`,
    failed: "失败",
    thinking: "思考中…", empty_reply: "（空回复）",
    diag_copied: "已复制脱敏诊断报告到剪贴板",
    upd_checking: "正在检查更新…",
    upd_latest: (v, src) => `已是最新版本（v${v}）· 来源：${src}`,
    upd_avail: (cur, latest, src) => `发现新版本 v${latest}（当前 v${cur}）· 来源：${src}`,
    upd_hot_btn: "一键热更新并重启（保留权限与配置）",
    upd_hot_busy: "正在下载并校验 SHA-256…",
    upd_hot_done: (v) => `已更新至 v${v}！正在原地重启（权限与配置全部保留）…`,
    upd_hot_reloaded: (v) => `已成功热更新至 v${v}！`,
    upd_hot_manual_restart: (v) => `已安装 v${v}，请手动重启 Better Me Edge 生效。`,
    upd_dl_asset: (name) => `下载完整安装包 (${name})`,
    upd_view_rel: "查看发布页",
    upd_err: (e) => `检查更新失败：${e}`,
    upd_apply_err: (e) => `热更新失败：${e}`,
    src_github: "GitHub 直连", src_brain: "Brain 代理"
  }
};
let LANG = localStorage.getItem("bm_lang") || ((navigator.language || "").toLowerCase().startsWith("zh") ? "zh" : "en");
function t(key) { return (I18N[LANG] || I18N.en)[key]; }
let LAST_STATUS = null;
let LAST_UPDATE = null;
const EDGE_CSRF = "__EDGE_CSRF_TOKEN__";
function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }
function isSafeGithubUrl(u) {
  try {
    const p = new URL(String(u || ""));
    return p.protocol === "https:" && ["github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"].includes(p.hostname.toLowerCase());
  } catch (_) { return false; }
}
function renderStatus() {
  if (!LAST_STATUS) return;
  const r = LAST_STATUS;
  if (r.edge_version) document.getElementById("verBadge").textContent = "v" + r.edge_version;
  const c = r.doctor.checks;
  const brainDot = c.brain.status === "green" ? "green" : "red";
  const queueDot = ["green","yellow","red"].includes(c.queue.status) ? c.queue.status : "yellow";
  const wxDot = c.wechat.ready ? "green" : "yellow";
  const brainText = c.brain.paired
    ? (c.brain.status === "green"
      ? `${esc(t("online"))} (${esc(c.brain.latency_ms)}ms · ${esc(r.config.brain_url)})`
      : `${esc(t("offline"))} (${esc(c.brain.error)})`)
    : esc(t("not_paired"));
  document.getElementById("doctorBox").innerHTML = `
    <div><span class="dot ${brainDot}"></span><strong>${esc(t("lbl_brain_conn"))}</strong> ${brainText}</div>
    <div><span class="dot ${queueDot}"></span><strong>${esc(t("lbl_queue"))}</strong> ${esc(t("pending"))} ${esc(c.queue.pending)} · ${esc(t("dead_letter"))} ${esc(c.queue.dead_letter)} · ${esc(t("active_drafts"))} ${esc(c.queue.active_drafts)}</div>
    <div><span class="dot green"></span><strong>${esc(t("lbl_agents"))}</strong> Antigravity(${esc(c.agent_logs.detected_sessions.antigravity)}) / Codex(${esc(c.agent_logs.detected_sessions.codex)}) / Claude(${esc(c.agent_logs.detected_sessions.claude_code)})</div>
    <div><span class="dot ${wxDot}"></span><strong>${esc(t("lbl_wechat"))}</strong> ${c.wechat.ready ? esc(t("ready")) + " (" + esc(c.wechat.active_wxid) + ")" : esc(c.wechat.reason || t("disabled"))}</div>`;
  const tbody = document.querySelector("#projTable tbody");
  tbody.innerHTML = (r.config.project_rules || []).map(p => `<tr><td><code>${esc(p.path)}</code></td><td>${esc(p.policy)}</td><td>${esc(p.git_watch ? t("git_on") : t("git_off"))}</td></tr>`).join("") || `<tr><td colspan=3 style='color:#8b949e'>${esc(t("no_rules"))}</td></tr>`;
}
function renderUpdateBox() {
  const box = document.getElementById("updateBox");
  if (!LAST_UPDATE) { box.style.display = "none"; return; }
  box.style.display = "block";
  if (LAST_UPDATE.loading) {
    box.innerHTML = `<span style="color:var(--muted)">${esc(t("upd_checking"))}</span>`;
    return;
  }
  if (LAST_UPDATE.applying) {
    box.innerHTML = `<span style="color:var(--accent)">${esc(t("upd_hot_busy"))}</span>`;
    return;
  }
  if (LAST_UPDATE.applied) {
    const v = LAST_UPDATE.version || "";
    const msg = LAST_UPDATE.reloaded
      ? t("upd_hot_reloaded")(v)
      : (LAST_UPDATE.restarting ? t("upd_hot_done")(v) : t("upd_hot_manual_restart")(v));
    box.innerHTML = `<div style="color:var(--ok);font-weight:600">${esc(msg)}</div>`;
    return;
  }
  if (!LAST_UPDATE.ok) {
    const fmt = LAST_UPDATE.isApplyErr ? t("upd_apply_err") : t("upd_err");
    box.innerHTML = `<span style="color:var(--danger)">${esc(fmt(LAST_UPDATE.error || t("failed")))}</span>`;
    return;
  }
  const d = LAST_UPDATE.data;
  const srcLabel = d.source === "brain_proxy" ? t("src_brain") : t("src_github");
  if (!d.has_update) {
    box.innerHTML = `<div style="color:var(--ok)">${esc(t("upd_latest")(d.current_version, srcLabel))}</div>`;
    return;
  }
  let links = "";
  if (d.can_hot_update) {
    links += `<button style="margin:4px 8px 0 0;padding:5px 12px;font-size:12px;" onclick="applyHotUpdate()">${esc(t("upd_hot_btn"))}</button>`;
  }
  if (d.asset && isSafeGithubUrl(d.asset.url)) {
    const cls = d.can_hot_update ? "btn-link sec" : "btn-link";
    links += `<a class="${cls}" href="${esc(d.asset.url)}" target="_blank" rel="noopener noreferrer">${esc(t("upd_dl_asset")(d.asset.name || d.tag_name))}</a>`;
  }
  if (isSafeGithubUrl(d.html_url)) {
    links += `<a class="btn-link sec" href="${esc(d.html_url)}" target="_blank" rel="noopener noreferrer">${esc(t("upd_view_rel"))}</a>`;
  }
  const notesHtml = d.notes ? `<div class="update-notes">${esc(d.notes)}</div>` : "";
  box.innerHTML = `<div style="color:var(--warn);font-weight:600">${esc(t("upd_avail")(d.current_version, d.latest_version, srcLabel))}</div>${notesHtml}<div>${links}</div>`;
}
function applyLang() {
  const dict = I18N[LANG] || I18N.en;
  document.documentElement.lang = LANG === "zh" ? "zh-CN" : "en";
  document.querySelectorAll("[data-i18n]").forEach(el => { const k = el.getAttribute("data-i18n"); if (dict[k]) el.textContent = dict[k]; });
  document.getElementById("chatInput").placeholder = dict.chat_ph;
  document.getElementById("devName").placeholder = dict.dev_ph;
  document.getElementById("langBtn").textContent = LANG === "zh" ? "English" : "中文";
  if (!LAST_STATUS) document.getElementById("doctorBox").textContent = dict.loading;
  renderStatus();
  renderUpdateBox();
}
function toggleLang() { LANG = LANG === "zh" ? "en" : "zh"; localStorage.setItem("bm_lang", LANG); applyLang(); }
applyLang();
async function api(path, method="GET", body=null) {
  const hdrs = { "X-Edge-CSRF": EDGE_CSRF };
  if (body) hdrs["Content-Type"] = "application/json";
  const res = await fetch(path, { method, headers: hdrs, body: body ? JSON.stringify(body) : null });
  return { ok: res.ok, data: await res.json().catch(() => ({})) };
}
async function refresh() {
  const r = await api("/api/status");
  if (!r.ok) return;
  LAST_STATUS = r.data;
  document.getElementById("devName").value = r.data.config.device_name || "";
  renderStatus();
}
async function checkUpdate() {
  const btn = document.getElementById("updateBtn");
  btn.disabled = true;
  LAST_UPDATE = { loading: true };
  renderUpdateBox();
  const r = await api("/api/check-update");
  btn.disabled = false;
  if (r.ok && r.data.ok) {
    LAST_UPDATE = { ok: true, data: r.data };
  } else {
    LAST_UPDATE = { ok: false, error: (r.data && r.data.error) || t("failed") };
  }
  renderUpdateBox();
}
async function applyHotUpdate() {
  const btn = document.getElementById("updateBtn");
  btn.disabled = true;
  LAST_UPDATE = { applying: true };
  renderUpdateBox();
  const r = await api("/api/apply-update", "POST", { force_refresh: true });
  btn.disabled = false;
  if (!r.ok || !r.data.ok) {
    LAST_UPDATE = { ok: false, isApplyErr: true, error: (r.data && r.data.error) || t("failed") };
    renderUpdateBox();
    return;
  }
  const targetVer = r.data.version || r.data.latest_version || "";
  LAST_UPDATE = { applied: true, version: targetVer, restarting: !!r.data.restarting, reloaded: false };
  renderUpdateBox();
  if (r.data.restarting) {
    let tries = 0;
    const timer = setInterval(async () => {
      tries += 1;
      try {
        const st = await api("/api/status");
        if (st.ok && st.data && st.data.edge_version === targetVer) {
          clearInterval(timer);
          location.reload();
          return;
        }
      } catch (_) {}
      if (tries >= 20) {
        clearInterval(timer);
        location.reload();
      }
    }, 1200);
  }
}
async function doPair() {
  const r = await api("/api/pair", "POST", { uri: document.getElementById("pairUri").value, device_name: document.getElementById("devName").value });
  const el = document.getElementById("pairMsg");
  el.className = r.ok ? "msg" : "msg err";
  el.textContent = r.ok ? (t("pair_ok") + r.data.device_id) : (r.data.error || t("pair_fail"));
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
  el.textContent = r.ok ? t("sync_done")(r.data.flushed.sent, r.data.flushed.queue.pending) : (r.data.error || t("failed"));
  refresh();
}
async function sendChat() {
  const el = document.getElementById("chatReply");
  el.textContent = t("thinking");
  const r = await api("/api/chat", "POST", { text: document.getElementById("chatInput").value });
  el.className = r.ok ? "msg" : "msg err";
  el.textContent = r.ok ? (r.data.reply || t("empty_reply")) : (r.data.error || t("failed"));
}
function copyDiag() {
  if (!LAST_STATUS || !LAST_STATUS.doctor) return;
  navigator.clipboard.writeText(JSON.stringify(LAST_STATUS.doctor, null, 2));
  document.getElementById("syncMsg").textContent = t("diag_copied");
}
refresh();
</script>
</body>
</html>
"""


class EdgeLocalUIServer:
    """Strictly loopback-only (127.0.0.1) local web control plane for Better Me Edge."""

    def __init__(
        self,
        runner: EdgeRunner,
        *,
        port: int = 8791,
        on_restart_requested: Callable[[], None] | None = None,
    ) -> None:
        self.runner = runner
        self.port = int(port)
        self._on_restart_requested = on_restart_requested
        self._csrf_token = secrets.token_urlsafe(24)
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _build_handler(self) -> type[BaseHTTPRequestHandler]:
        runner = self.runner
        csrf_token = self._csrf_token
        on_restart = self._on_restart_requested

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
                    self._send_json(
                        HTTPStatus.OK,
                        {"edge_version": EDGE_VERSION, "doctor": runner.doctor(), "config": safe_cfg},
                    )
                    return
                if path == "/api/check-update":
                    qs = parse_qs(urlparse(self.path).query)
                    force_refresh = (qs.get("refresh") or [""])[0].strip().lower() in ("1", "true", "yes")
                    try:
                        res = runner.client.check_for_updates(force_refresh=force_refresh)
                        self._send_json(HTTPStatus.OK, res)
                    except BrainClientError as exc:
                        self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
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
                if path == "/api/apply-update":
                    try:
                        res = runner.client.apply_runtime_update(force_refresh=bool(body.get("force_refresh", True)))
                    except (BrainClientError, RuntimeUpdateError, ValueError) as exc:
                        self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
                        return
                    will_restart = bool(res.get("updated") and on_restart is not None)
                    payload = {**res, "restarting": will_restart}
                    self._send_json(HTTPStatus.OK, payload)
                    if will_restart and on_restart is not None:
                        threading.Timer(0.35, on_restart).start()
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        return _Handler

    def start(self) -> tuple[str, int]:
        handler_cls = self._build_handler()
        httpd: ThreadingHTTPServer | None = None
        last_err: OSError | None = None
        for _ in range(15):
            try:
                httpd = ThreadingHTTPServer(("127.0.0.1", self.port), handler_cls)
                break
            except OSError as exc:
                last_err = exc
                if self.port == 0:
                    raise
                time.sleep(0.2)
        if httpd is None:
            assert last_err is not None
            raise last_err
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
