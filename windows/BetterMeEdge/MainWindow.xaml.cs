using System;
using System.Collections.Generic;
using System.Collections.ObjectModel;
using System.ComponentModel;
using System.Text;
using System.Text.Json;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using WinForms = System.Windows.Forms;

namespace BetterMeEdge;

public sealed class ProjectRuleItem
{
    public string Path { get; init; } = "";
    public string Policy { get; init; } = "normal";
    public bool GitWatch { get; init; }
    public string GitWatchDisplay => GitWatch ? "开启" : "关闭";
}

public sealed class RecentImportItem
{
    public string TimeDisplay { get; init; } = "";
    public string SourceDisplay { get; init; } = "";
    public string Title { get; init; } = "";
    public int ItemCount { get; init; }
    public string RouteDisplay { get; init; } = "";
}

public partial class MainWindow : Window
{
    private readonly EdgeIpcBridge _bridge;
    private readonly ObservableCollection<ProjectRuleItem> _projectRules = new();
    private readonly ObservableCollection<RecentImportItem> _recentImports = new();
    private readonly List<string> _logLines = new();
    private JsonElement? _cachedOverview;
    private int _selectedBrainSection;
    private bool _isBindingUi;
    private bool _initialSyncCompleted;
    private string? _pendingHotUpdateVersion;

    public bool AllowClose { get; set; }
    public event Action<bool, bool, string, int>? StatusUpdated;

    public MainWindow(EdgeIpcBridge bridge)
    {
        _bridge = bridge;
        InitializeComponent();
        ProjectGrid.ItemsSource = _projectRules;
        RecentImportsGrid.ItemsSource = _recentImports;
        AutoStartCheck.IsChecked = WindowsIntegration.IsAutoStartEnabled();
        HighlightBrainSectionButtons();
    }

    public void ShowAndFocus(int? tabIndex = null)
    {
        if (tabIndex.HasValue && tabIndex.Value >= 0 && tabIndex.Value < MainTabs.Items.Count)
        {
            MainTabs.SelectedIndex = tabIndex.Value;
        }
        if (!IsVisible)
        {
            Show();
        }
        if (WindowState == WindowState.Minimized)
        {
            WindowState = WindowState.Normal;
        }
        Activate();
        Topmost = true;
        Topmost = false;
        Focus();
        if (MainTabs.SelectedIndex == 1)
        {
            _ = RefreshBrainOverviewAsync();
        }
    }

    public void FillPairingUri(string uri)
    {
        PairUriBox.Text = uri;
        ShowAndFocus(2);
        SetFooter("已从配对链接填入配对串，点击「一键配对」即可绑定 Brain。");
    }

    public void AppendLog(string line)
    {
        _logLines.Add(line);
        if (_logLines.Count > 400)
        {
            _logLines.RemoveRange(0, _logLines.Count - 400);
        }
        LogTextBox.Text = string.Join(Environment.NewLine, _logLines);
        LogTextBox.ScrollToEnd();
    }

    public void UpdatePocketCount(int count)
    {
        if (count > 0)
        {
            PocketBannerText.Text = $"Brain 兜里备料：有 {count} 条备忘，发一句消息就会顺嘴带出。";
            PocketBanner.Visibility = Visibility.Visible;
        }
        else
        {
            PocketBanner.Visibility = Visibility.Collapsed;
        }
    }

    public void UpdateLiveProgress(JsonElement data)
    {
        var active = data.TryGetProperty("active", out var aEl) && aEl.ValueKind == JsonValueKind.True;
        if (active)
        {
            double pct = 0;
            if (data.TryGetProperty("percent", out var pEl)) pEl.TryGetDouble(out pct);
            var detail = data.TryGetProperty("detail", out var dEl) ? dEl.GetString() ?? "" : "";
            LiveProgressPanel.Visibility = Visibility.Visible;
            LiveProgressBar.IsIndeterminate = pct <= 0;
            LiveProgressBar.Value = Math.Clamp(pct, 0, 100);
            LiveProgressText.Text = string.IsNullOrWhiteSpace(detail) ? "正在执行同步任务…" : detail;
            SetFooter(LiveProgressText.Text);
        }
        else
        {
            LiveProgressPanel.Visibility = Visibility.Collapsed;
            LiveProgressBar.IsIndeterminate = false;
        }
    }

    public void NotifyEngineReady(string version)
    {
        if (!string.IsNullOrEmpty(version))
        {
            VersionBadge.Text = $"v{version}";
        }
        if (!string.IsNullOrEmpty(_pendingHotUpdateVersion))
        {
            var shown = string.IsNullOrEmpty(version) ? _pendingHotUpdateVersion : version;
            _pendingHotUpdateVersion = null;
            HotUpdateButton.Visibility = Visibility.Collapsed;
            UpdateStatusText.Text = $"✓ 热更新完成！当前已运行在 v{shown}（配置全部保留）";
            UpdateStatusText.Foreground = new SolidColorBrush(Color.FromRgb(74, 222, 128));
            SetFooter($"热更新成功，后台引擎已重启至 v{shown}");
        }
    }

    public async Task RefreshStatusAsync()
    {
        SetFooter("正在刷新接入状态与导入进度…");
        try
        {
            var data = await _bridge.CallAsync("status");
            ApplyStatusPayload(data);
            SetFooter("状态已刷新");
        }
        catch (Exception ex)
        {
            SetFooter($"刷新状态失败：{ex.Message}", isError: true);
        }
    }

    public async Task RefreshBrainOverviewAsync()
    {
        SetFooter("正在拉取 Brain 最新总结与记忆快照…");
        try
        {
            var data = await _bridge.CallAsync("brain_overview");
            _cachedOverview = data;
            RenderBrainOverview();
            SetFooter("已刷新 Brain 最新总结");
        }
        catch (Exception ex)
        {
            BrainMetaText.Text = $"拉取大脑总结失败：{ex.Message}";
            BrainMetaText.Foreground = new SolidColorBrush(Color.FromRgb(248, 113, 113));
            SetFooter("拉取大脑总结失败", isError: true);
        }
    }

    public async Task TriggerSyncAsync()
    {
        SetFooter("正在执行立即同步…");
        try
        {
            var data = await _bridge.CallAsync("sync_once", new { flush_agents = true });
            int sent = 0, pending = 0;
            if (data.TryGetProperty("flushed", out var fl) && fl.ValueKind == JsonValueKind.Object)
            {
                if (fl.TryGetProperty("sent", out var sEl)) sEl.TryGetInt32(out sent);
                if (fl.TryGetProperty("queue", out var qEl) && qEl.TryGetProperty("pending", out var pEl))
                {
                    pEl.TryGetInt32(out pending);
                }
            }
            SetFooter($"同步完成：本次上传 {sent} 批，剩余待传 {pending} 批");
            await RefreshStatusAsync();
        }
        catch (Exception ex)
        {
            SetFooter($"同步失败：{ex.Message}", isError: true);
        }
    }

    public async Task TriggerCheckUpdateAsync()
    {
        SetFooter("正在检查新版本…");
        HotUpdateButton.Visibility = Visibility.Collapsed;
        try
        {
            var data = await _bridge.CallAsync("check_update", new { force_refresh = true });
            var hasUpd = data.TryGetProperty("has_update", out var hEl) && hEl.ValueKind == JsonValueKind.True;
            var latest = data.TryGetProperty("latest_version", out var lEl) ? lEl.GetString() ?? "" : "";
            var current = data.TryGetProperty("current_version", out var cEl) ? cEl.GetString() ?? "" : "";
            var srcRaw = data.TryGetProperty("source", out var sEl) ? sEl.GetString() ?? "" : "";
            var src = srcRaw == "brain_proxy" ? "Brain 代理" : "GitHub";
            var canHot = data.TryGetProperty("can_hot_update", out var chEl) && chEl.ValueKind == JsonValueKind.True;

            if (hasUpd)
            {
                UpdateStatusText.Text = $"发现新版本 v{latest}（当前 v{current} · 来源：{src}）";
                UpdateStatusText.Foreground = new SolidColorBrush(Color.FromRgb(96, 165, 250));
                HotUpdateButton.Visibility = canHot ? Visibility.Visible : Visibility.Collapsed;
                SetFooter($"发现新版本 v{latest}");
            }
            else
            {
                UpdateStatusText.Text = $"已是最新版本（v{current} · 来源：{src}）";
                UpdateStatusText.Foreground = new SolidColorBrush(Color.FromRgb(74, 222, 128));
                SetFooter("已是最新版本");
            }
        }
        catch (Exception ex)
        {
            UpdateStatusText.Text = $"检查更新失败：{ex.Message}";
            UpdateStatusText.Foreground = new SolidColorBrush(Color.FromRgb(248, 113, 113));
            SetFooter("检查更新失败", isError: true);
        }
    }

    private static string ShortIso(string raw)
    {
        var clean = (raw ?? "").Trim().Replace('T', ' ');
        return clean.Length >= 16 ? clean.Substring(5, 11) : clean;
    }

    private static string FriendlySource(string raw) => raw switch
    {
        "wechat" => "微信",
        "wechat:contacts" => "微信联系人",
        "agent:antigravity" => "Antigravity",
        "agent:codex" => "Codex",
        "agent:claude_code" => "Claude Code",
        _ when raw.StartsWith("git:", StringComparison.Ordinal) => $"Git · {raw[4..]}",
        _ => raw,
    };

    private static string FriendlyRoute(string raw) => raw switch
    {
        "inbox" => "已进大脑收件箱",
        "sample" => "已抽样探路",
        "archive_direct" => "已无损归档",
        "reopen" => "发言重激活",
        "accepted" => "已接收",
        "duplicate" => "已去重",
        "merged" => "已入图谱",
        _ => string.IsNullOrEmpty(raw) ? "已上传" : raw,
    };

    private static (int Batches, int Items) SumSourceStats(JsonElement bySource, string prefix, bool exact = false)
    {
        int b = 0, it = 0;
        if (bySource.ValueKind != JsonValueKind.Object) return (0, 0);
        foreach (var prop in bySource.EnumerateObject())
        {
            bool match = exact
                ? prop.Name.Equals(prefix, StringComparison.Ordinal)
                : prop.Name.StartsWith(prefix, StringComparison.Ordinal);
            if (!match || prop.Value.ValueKind != JsonValueKind.Object) continue;
            if (prop.Value.TryGetProperty("batches", out var bEl) && bEl.TryGetInt32(out var bv)) b += bv;
            if (prop.Value.TryGetProperty("items", out var iEl) && iEl.TryGetInt32(out var iv)) it += iv;
        }
        return (b, it);
    }

    private void ApplyStatusPayload(JsonElement data)
    {
        _isBindingUi = true;
        try
        {
            var edgeVer = data.TryGetProperty("edge_version", out var evEl) ? evEl.GetString() ?? "" : "";
            if (!string.IsNullOrEmpty(edgeVer)) VersionBadge.Text = $"v{edgeVer}";

            int pocketCount = 0;
            if (data.TryGetProperty("pocket_count", out var pcEl))
            {
                pcEl.TryGetInt32(out pocketCount);
                UpdatePocketCount(pocketCount);
            }

            bool brainOnline = false;
            bool hasAlert = false;

            JsonElement importsEl = default;
            JsonElement bySourceEl = default;
            int totalItems = 0, totalBatches = 0;
            if (data.TryGetProperty("doctor", out var docEl) && docEl.ValueKind == JsonValueKind.Object)
            {
                if (docEl.TryGetProperty("sync_state", out var ssEl) && ssEl.ValueKind == JsonValueKind.Object)
                {
                    var initDone = ssEl.TryGetProperty("initial_sync_completed", out var icEl) && icEl.ValueKind == JsonValueKind.True;
                    int newCount = ssEl.TryGetProperty("new_sources_pending_init", out var nsEl) && nsEl.ValueKind == JsonValueKind.Array
                        ? nsEl.GetArrayLength()
                        : 0;
                    _initialSyncCompleted = initDone;
                    if (initDone)
                    {
                        PrimarySyncButton.Content = "立即增量同步";
                        BackfillNewButton.Visibility = newCount > 0 ? Visibility.Visible : Visibility.Collapsed;
                        HistoryRangeBox.Visibility = newCount > 0 ? Visibility.Visible : Visibility.Collapsed;
                        if (newCount > 0) BackfillNewButton.Content = $"补齐新源 ({newCount})";
                    }
                    else
                    {
                        PrimarySyncButton.Content = "开始首次同步";
                        HistoryRangeBox.Visibility = Visibility.Visible;
                        BackfillNewButton.Visibility = Visibility.Collapsed;
                    }
                }

                if (docEl.TryGetProperty("imports", out importsEl) && importsEl.ValueKind == JsonValueKind.Object)
                {
                    if (importsEl.TryGetProperty("total_items", out var ti)) ti.TryGetInt32(out totalItems);
                    if (importsEl.TryGetProperty("total_batches", out var tb)) tb.TryGetInt32(out totalBatches);
                    importsEl.TryGetProperty("by_source", out bySourceEl);

                    if (importsEl.TryGetProperty("recent", out var recEl) && recEl.ValueKind == JsonValueKind.Array)
                    {
                        _recentImports.Clear();
                        foreach (var r in recEl.EnumerateArray())
                        {
                            if (r.ValueKind != JsonValueKind.Object) continue;
                            var sentAt = r.TryGetProperty("sent_at", out var sa) ? sa.GetString() ?? "" : "";
                            var src = r.TryGetProperty("source", out var sr) ? sr.GetString() ?? "" : "";
                            var title = r.TryGetProperty("title", out var tt) ? tt.GetString() ?? "" : "";
                            int cnt = 0;
                            if (r.TryGetProperty("item_count", out var ic)) ic.TryGetInt32(out cnt);
                            var route = r.TryGetProperty("routing_mode", out var rm) ? rm.GetString() ?? "" : "";
                            _recentImports.Add(new RecentImportItem
                            {
                                TimeDisplay = ShortIso(sentAt),
                                SourceDisplay = FriendlySource(src),
                                Title = title,
                                ItemCount = cnt,
                                RouteDisplay = FriendlyRoute(route),
                            });
                        }
                    }
                }

                if (docEl.TryGetProperty("checks", out var checks) && checks.ValueKind == JsonValueKind.Object)
                {
                    if (checks.TryGetProperty("brain", out var brain))
                    {
                        var st = brain.TryGetProperty("status", out var stEl) ? stEl.GetString() ?? "red" : "red";
                        var paired = brain.TryGetProperty("paired", out var pEl) && pEl.ValueKind == JsonValueKind.True;
                        double latency = 0;
                        if (brain.TryGetProperty("latency_ms", out var latEl)) latEl.TryGetDouble(out latency);
                        var bVer = brain.TryGetProperty("brain_version", out var bvEl) ? bvEl.GetString() ?? "" : "";
                        var err = brain.TryGetProperty("error", out var eEl) ? eEl.GetString() ?? "" : "";
                        var lastWake = ShortIso(brain.TryGetProperty("last_wake_at", out var lw) ? lw.GetString() ?? "" : "");

                        UnpairButton.IsEnabled = paired;
                        if (st == "green")
                        {
                            brainOnline = true;
                            BrainDot.Foreground = new SolidColorBrush(Color.FromRgb(74, 222, 128));
                            var verPart = string.IsNullOrEmpty(bVer) ? "" : $" · Brain v{bVer}";
                            BrainStatusText.Text = $"Brain 在线（{Math.Round(latency)}ms{verPart}）";
                        }
                        else if (paired)
                        {
                            hasAlert = true;
                            BrainDot.Foreground = new SolidColorBrush(Color.FromRgb(248, 113, 113));
                            BrainStatusText.Text = $"Brain 离线 — {err}";
                        }
                        else
                        {
                            BrainDot.Foreground = new SolidColorBrush(Color.FromRgb(251, 191, 36));
                            BrainStatusText.Text = "尚未配对 Brain（请切到「配对与系统」粘贴 bm://pair 配对串）";
                        }

                        if (brain.TryGetProperty("cloud_sources", out var cs) && cs.TryGetProperty("feishu", out var fsh))
                        {
                            var fAuth = fsh.TryGetProperty("authorized", out var fa) && fa.ValueKind == JsonValueKind.True;
                            var fCfg = fsh.TryGetProperty("configured", out var fc) && fc.ValueKind == JsonValueKind.True;
                            FeishuBadgeText.Text = fAuth ? "云端飞书：已授权" : (fCfg ? "云端飞书：待授权" : "云端飞书：未配置");
                            FeishuBadgeText.Foreground = fAuth
                                ? new SolidColorBrush(Color.FromRgb(74, 222, 128))
                                : new SolidColorBrush(Color.FromRgb(147, 161, 179));
                        }
                        else
                        {
                            FeishuBadgeText.Text = "";
                        }

                        int bsInit = 0, bsDig = 0, bsRem = 0, rtRem = 0, totRem = 0;
                        bool paused = false;
                        string pausedReason = "";
                        if (brain.TryGetProperty("inbox_pending", out var ipEl)) ipEl.TryGetInt32(out totRem);
                        if (brain.TryGetProperty("digest_status", out var dsEl) && dsEl.ValueKind == JsonValueKind.Object)
                        {
                            if (dsEl.TryGetProperty("bootstrap_remaining", out var br)) br.TryGetInt32(out bsRem);
                            if (dsEl.TryGetProperty("realtime_remaining", out var rr)) rr.TryGetInt32(out rtRem);
                            if (dsEl.TryGetProperty("total_remaining", out var tr)) tr.TryGetInt32(out totRem);
                            paused = dsEl.TryGetProperty("paused", out var pa) && pa.ValueKind == JsonValueKind.True;
                            pausedReason = dsEl.TryGetProperty("paused_reason", out var pr) ? pr.GetString() ?? "" : "";
                            if (dsEl.TryGetProperty("bootstrap", out var bsEl) && bsEl.ValueKind == JsonValueKind.Object)
                            {
                                if (bsEl.TryGetProperty("initial_total", out var bi)) bi.TryGetInt32(out bsInit);
                                if (bsEl.TryGetProperty("digested", out var bd)) bd.TryGetInt32(out bsDig);
                            }
                        }

                        if (!paired || !brainOnline)
                        {
                            DigestStatusText.Text = "Brain 消化进度：等待连接 Brain…";
                            DigestStatusText.Foreground = new SolidColorBrush(Color.FromRgb(147, 161, 179));
                            DigestProgressBar.Value = 0;
                        }
                        else if (paused)
                        {
                            var reason = string.IsNullOrWhiteSpace(pausedReason) ? "遇到异常" : pausedReason;
                            DigestStatusText.Text = $"⚠ Brain 消化已暂停（{reason}）· 待消化 {totRem} 批";
                            DigestStatusText.Foreground = new SolidColorBrush(Color.FromRgb(248, 113, 113));
                            DigestProgressBar.Value = bsInit > 0 ? (bsDig * 100.0 / bsInit) : 0;
                        }
                        else if (bsRem > 0)
                        {
                            var pct = bsInit > 0 ? Math.Min(99.0, bsDig * 100.0 / bsInit) : 20.0;
                            var rtTag = rtRem > 0 ? $" · 实时插队 {rtRem} 批" : "";
                            DigestStatusText.Text = bsInit > 0
                                ? $"↻ Brain 消化中：历史 {bsDig}/{bsInit}（剩 {bsRem} 批）{rtTag}"
                                : $"↻ Brain 消化中：历史剩 {bsRem} 批{rtTag}";
                            DigestStatusText.Foreground = new SolidColorBrush(Color.FromRgb(96, 165, 250));
                            DigestProgressBar.Value = pct;
                        }
                        else if (rtRem > 0 || totRem > 0)
                        {
                            DigestStatusText.Text = $"↻ Brain 正在消化 {Math.Max(rtRem, totRem)} 批实时新消息…";
                            DigestStatusText.Foreground = new SolidColorBrush(Color.FromRgb(96, 165, 250));
                            DigestProgressBar.Value = 65;
                        }
                        else
                        {
                            var wakeTag = string.IsNullOrEmpty(lastWake) ? "" : $" · 最近处理 {lastWake}";
                            DigestStatusText.Text = $"✓ Brain 已全部消化完成（待消化 0 批{wakeTag}）";
                            DigestStatusText.Foreground = new SolidColorBrush(Color.FromRgb(74, 222, 128));
                            DigestProgressBar.Value = 100;
                        }
                    }

                    if (checks.TryGetProperty("wechat", out var wx))
                    {
                        var enabled = wx.TryGetProperty("enabled", out var we) && we.ValueKind == JsonValueKind.True;
                        var ready = wx.TryGetProperty("ready", out var wy) && wy.ValueKind == JsonValueKind.True;
                        var reason = wx.TryGetProperty("reason", out var wrs) ? wrs.GetString() ?? "" : "";
                        var wxStats = SumSourceStats(bySourceEl, "wechat", exact: true);
                        WeChatDot.Foreground = !enabled
                            ? new SolidColorBrush(Color.FromRgb(147, 161, 179))
                            : (ready ? new SolidColorBrush(Color.FromRgb(74, 222, 128)) : new SolidColorBrush(Color.FromRgb(251, 191, 36)));
                        WeChatStatusText.Text = !enabled
                            ? $"微信 4.x 只读：未开启 · 累计导入 {wxStats.Items} 条消息（{wxStats.Batches} 批）"
                            : (ready
                                ? $"微信 4.x 只读：已就绪 · 累计导入 {wxStats.Items} 条消息（{wxStats.Batches} 批）"
                                : $"微信 4.x 只读：未就绪（{reason}）· 已导入 {wxStats.Items} 条");
                    }

                    int totalSessions = 0, agyCnt = 0, cxCnt = 0, ccCnt = 0;
                    bool alEnabled = true;
                    if (checks.TryGetProperty("agent_logs", out var al))
                    {
                        alEnabled = !al.TryGetProperty("enabled", out var ae) || ae.ValueKind == JsonValueKind.True;
                        if (al.TryGetProperty("total_sessions", out var tsEl)) tsEl.TryGetInt32(out totalSessions);
                        if (al.TryGetProperty("detected_sessions", out var ds) && ds.ValueKind == JsonValueKind.Object)
                        {
                            if (ds.TryGetProperty("antigravity", out var ag)) ag.TryGetInt32(out agyCnt);
                            if (ds.TryGetProperty("codex", out var cx)) cx.TryGetInt32(out cxCnt);
                            if (ds.TryGetProperty("claude_code", out var cc)) cc.TryGetInt32(out ccCnt);
                        }
                    }
                    var agStats = SumSourceStats(bySourceEl, "agent:");
                    AgentsDot.Foreground = alEnabled
                        ? (totalSessions > 0 ? new SolidColorBrush(Color.FromRgb(74, 222, 128)) : new SolidColorBrush(Color.FromRgb(251, 191, 36)))
                        : new SolidColorBrush(Color.FromRgb(147, 161, 179));
                    AgentsStatusText.Text = $"桌面 Agent：发现 {totalSessions} 个会话（AGY {agyCnt} / Codex {cxCnt} / Claude {ccCnt}）· 累计导入 {agStats.Items} 段";

                    int repos = 0;
                    bool gdEnabled = true;
                    if (checks.TryGetProperty("git_docs", out var gd))
                    {
                        gdEnabled = !gd.TryGetProperty("enabled", out var ge) || ge.ValueKind == JsonValueKind.True;
                        if (gd.TryGetProperty("watched_repos", out var wr)) wr.TryGetInt32(out repos);
                    }
                    var gitStats = SumSourceStats(bySourceEl, "git:");
                    GitDot.Foreground = (gdEnabled && repos > 0)
                        ? new SolidColorBrush(Color.FromRgb(74, 222, 128))
                        : new SolidColorBrush(Color.FromRgb(147, 161, 179));
                    GitStatusText.Text = $"Git 白名单：监控 {repos} 个仓库 · 累计导入 {gitStats.Items} 条摘要";

                    if (checks.TryGetProperty("queue", out var queue))
                    {
                        var qSt = queue.TryGetProperty("status", out var qsEl) ? qsEl.GetString() ?? "green" : "green";
                        int pending = 0, dead = 0, drafts = 0;
                        if (queue.TryGetProperty("pending", out var pe)) pe.TryGetInt32(out pending);
                        if (queue.TryGetProperty("dead_letter", out var de)) de.TryGetInt32(out dead);
                        if (queue.TryGetProperty("active_drafts", out var dr)) dr.TryGetInt32(out drafts);
                        var lastSync = ShortIso(queue.TryGetProperty("last_successful_sync_at", out var ls) ? ls.GetString() ?? "" : "");
                        if (dead > 0) hasAlert = true;

                        QueueDot.Foreground = qSt == "green"
                            ? new SolidColorBrush(Color.FromRgb(74, 222, 128))
                            : (qSt == "yellow"
                                ? new SolidColorBrush(Color.FromRgb(251, 191, 36))
                                : new SolidColorBrush(Color.FromRgb(248, 113, 113)));
                        var syncPart = string.IsNullOrEmpty(lastSync) ? "" : $" · 最近同步 {lastSync}";
                        var schedPart = _initialSyncCompleted ? "" : " · 待首次同步（完成后再开启定时增量）";
                        QueueStatusText.Text = $"队列与账本：待传 {pending} · 死信 {dead} · 活跃草稿 {drafts} · 累计上传 {totalItems} 条（{totalBatches} 批）{syncPart}{schedPart}";
                    }
                }
            }

            if (data.TryGetProperty("config", out var cfg) && cfg.ValueKind == JsonValueKind.Object)
            {
                if (cfg.TryGetProperty("device_name", out var dn) && dn.ValueKind == JsonValueKind.String)
                {
                    var val = dn.GetString() ?? "";
                    if (!string.IsNullOrEmpty(val)) DeviceNameBox.Text = val;
                }
                AgentLogsCheck.IsChecked = !cfg.TryGetProperty("enable_agent_logs", out var ea) || ea.ValueKind == JsonValueKind.True;
                GitDocsCheck.IsChecked = !cfg.TryGetProperty("enable_git_docs", out var eg) || eg.ValueKind == JsonValueKind.True;
                WeChatCheck.IsChecked = cfg.TryGetProperty("enable_wechat", out var ew) && ew.ValueKind == JsonValueKind.True;
                NotificationsCheck.IsChecked = !cfg.TryGetProperty("enable_notifications", out var en) || en.ValueKind == JsonValueKind.True;
                int syncSec = 600;
                if (cfg.TryGetProperty("sync_interval_seconds", out var siEl)) siEl.TryGetInt32(out syncSec);
                SelectComboByTag(SyncIntervalBox, syncSec.ToString(), fallbackIndex: 1);

                if (cfg.TryGetProperty("project_rules", out var rulesEl) && rulesEl.ValueKind == JsonValueKind.Array)
                {
                    BindProjectRules(rulesEl);
                }
            }

            StatusUpdated?.Invoke(brainOnline, hasAlert, edgeVer, pocketCount);
        }
        finally
        {
            _isBindingUi = false;
        }
    }

    private void HighlightBrainSectionButtons()
    {
        var buttons = new[] { BtnBrainThreads, BtnBrainRecent, BtnBrainRuns, BtnBrainPolicies };
        for (int i = 0; i < buttons.Length; i++)
        {
            bool active = i == _selectedBrainSection;
            buttons[i].Background = active
                ? new SolidColorBrush(Color.FromRgb(59, 130, 246))
                : new SolidColorBrush(Color.FromRgb(36, 48, 64));
            buttons[i].BorderBrush = active
                ? new SolidColorBrush(Color.FromRgb(37, 99, 235))
                : new SolidColorBrush(Color.FromRgb(54, 68, 87));
        }
    }

    private void RenderBrainOverview()
    {
        if (!_cachedOverview.HasValue) return;
        var data = _cachedOverview.Value;

        int topicCount = data.TryGetProperty("topics", out var tEl) && tEl.ValueKind == JsonValueKind.Array ? tEl.GetArrayLength() : 0;
        int polCount = data.TryGetProperty("chat_policies", out var pEl) && pEl.ValueKind == JsonValueKind.Array ? pEl.GetArrayLength() : 0;
        int runCount = data.TryGetProperty("recent_runs", out var rEl) && rEl.ValueKind == JsonValueKind.Array ? rEl.GetArrayLength() : 0;
        int todayTok = 0, totalTok = 0;
        if (data.TryGetProperty("token_usage", out var tokEl) && tokEl.ValueKind == JsonValueKind.Object)
        {
            if (tokEl.TryGetProperty("today", out var td) && td.TryGetProperty("total_tokens", out var tt)) tt.TryGetInt32(out todayTok);
            if (tokEl.TryGetProperty("total", out var tot) && tot.TryGetProperty("total_tokens", out var ttt)) ttt.TryGetInt32(out totalTok);
        }

        BrainMetaText.Foreground = new SolidColorBrush(Color.FromRgb(147, 161, 179));
        BrainMetaText.Text = $"冷专题：{topicCount} 个 · 群聊策略：{polCount} 个 · 最近消化记录：{runCount} 轮 · Token 今日 {todayTok} / 累计 {totalTok}";

        data.TryGetProperty("sections", out var secEl);
        if (_selectedBrainSection == 0)
        {
            var txt = secEl.ValueKind == JsonValueKind.Object && secEl.TryGetProperty("threads", out var th)
                ? (th.GetString() ?? "").Trim()
                : "";
            BrainContentBox.Text = string.IsNullOrEmpty(txt)
                ? "Brain 还没有提炼出当前活线程（threads.md 为空）。\n等待本机导入内容并完成一轮后台消化后，这里会直接显示它认为你正在推进的核心事项。"
                : txt;
        }
        else if (_selectedBrainSection == 1)
        {
            var sb = new StringBuilder();
            var rec = secEl.ValueKind == JsonValueKind.Object && secEl.TryGetProperty("recent", out var rc)
                ? (rc.GetString() ?? "").Trim()
                : "";
            sb.Append(string.IsNullOrEmpty(rec) ? "Brain 还没有写入最近动态（memory/recent.md 为空）。" : rec);
            if (tEl.ValueKind == JsonValueKind.Array && topicCount > 0)
            {
                sb.AppendLine();
                sb.AppendLine();
                sb.AppendLine("────────────────────────");
                sb.AppendLine("已沉淀冷专题（memory/topics/）：");
                foreach (var item in tEl.EnumerateArray())
                {
                    sb.AppendLine($"• {item.GetString()}");
                }
            }
            BrainContentBox.Text = sb.ToString();
        }
        else if (_selectedBrainSection == 2)
        {
            if (rEl.ValueKind != JsonValueKind.Array || runCount == 0)
            {
                BrainContentBox.Text = "暂无大脑后台消化记录（telemetry/runs.jsonl 为空）。";
            }
            else
            {
                var blocks = new List<string>();
                foreach (var run in rEl.EnumerateArray())
                {
                    if (run.ValueKind != JsonValueKind.Object) continue;
                    var ts = ShortIso(run.TryGetProperty("timestamp", out var tsE) ? tsE.GetString() ?? "" : "");
                    var trig = run.TryGetProperty("trigger", out var trE) ? trE.GetString() ?? "wake" : "wake";
                    int durMs = 0, tokens = 0;
                    if (run.TryGetProperty("duration_ms", out var dE)) dE.TryGetInt32(out durMs);
                    if (run.TryGetProperty("total_tokens", out var tkE)) tkE.TryGetInt32(out tokens);
                    var files = new List<string>();
                    if (run.TryGetProperty("files_modified", out var fmE) && fmE.ValueKind == JsonValueKind.Array)
                    {
                        foreach (var f in fmE.EnumerateArray())
                        {
                            var s = f.GetString();
                            if (!string.IsNullOrWhiteSpace(s)) files.Add(s);
                        }
                    }
                    var summary = run.TryGetProperty("summary", out var smE) ? (smE.GetString() ?? "").Trim() : "";
                    var filesStr = files.Count == 0 ? "无文件修改" : $"修改：{string.Join(", ", files)}";
                    var head = $"【{ts}】{trig} · {durMs / 1000.0:F1}s · {tokens} tok · {filesStr}";
                    blocks.Add(string.IsNullOrEmpty(summary) ? head : $"{head}\n{summary}");
                }
                BrainContentBox.Text = string.Join("\n\n────────────────────────\n\n", blocks);
            }
        }
        else if (_selectedBrainSection == 3)
        {
            if (pEl.ValueKind != JsonValueKind.Array || polCount == 0)
            {
                BrainContentBox.Text = "Brain 尚未为任何群聊定档（未定档群默认先抽样探路，再由模型自动定档）。";
            }
            else
            {
                var groups = new (string Code, string Title)[]
                {
                    ("full", "【全量关注 · full】（全部消息进入大脑消化）"),
                    ("mentions_only", "【仅看提及/发言 · mentions_only】（被 @、被回复或你发言时进入消化，其余无损归档）"),
                    ("archive_only", "【仅归档 · archive_only】（0 Token 仅归档，但一旦你在该群发言会自动重激活）"),
                };
                var parts = new List<string>();
                foreach (var g in groups)
                {
                    var lines = new List<string>();
                    foreach (var p in pEl.EnumerateArray())
                    {
                        if (p.ValueKind != JsonValueKind.Object) continue;
                        var pol = p.TryGetProperty("policy", out var po) ? po.GetString() ?? "" : "";
                        if (!pol.Equals(g.Code, StringComparison.Ordinal)) continue;
                        var ch = (p.TryGetProperty("channel", out var chE) ? chE.GetString() ?? "" : "") == "feishu" ? "飞书" : "微信";
                        var name = p.TryGetProperty("chat_name", out var cn) ? cn.GetString() ?? "" : "";
                        var reason = p.TryGetProperty("reason", out var rs) ? rs.GetString() ?? "" : "";
                        lines.Add(string.IsNullOrEmpty(reason) ? $"  • [{ch}] {name}" : $"  • [{ch}] {name} — {reason}");
                    }
                    if (lines.Count > 0)
                    {
                        parts.Add($"{g.Title}（{lines.Count} 个）\n{string.Join("\n", lines)}");
                    }
                }
                BrainContentBox.Text = parts.Count > 0 ? string.Join("\n\n", parts) : "暂无群聊策略记录。";
            }
        }
        BrainContentBox.ScrollToHome();
    }

    private void BindProjectRules(JsonElement rulesArray)
    {
        _projectRules.Clear();
        foreach (var el in rulesArray.EnumerateArray())
        {
            if (el.ValueKind != JsonValueKind.Object) continue;
            var path = el.TryGetProperty("path", out var pEl) ? pEl.GetString() ?? "" : "";
            var pol = el.TryGetProperty("policy", out var poEl) ? poEl.GetString() ?? "normal" : "normal";
            var git = el.TryGetProperty("git_watch", out var gEl) && gEl.ValueKind == JsonValueKind.True;
            if (!string.IsNullOrEmpty(path))
            {
                _projectRules.Add(new ProjectRuleItem { Path = path, Policy = pol, GitWatch = git });
            }
        }
    }

    private void SetFooter(string message, bool isError = false)
    {
        FooterStatusText.Text = message;
        FooterStatusText.Foreground = isError
            ? new SolidColorBrush(Color.FromRgb(248, 113, 113))
            : new SolidColorBrush(Color.FromRgb(147, 161, 179));
    }

    private void Window_Closing(object sender, CancelEventArgs e)
    {
        if (!AllowClose)
        {
            e.Cancel = true;
            Hide();
        }
    }

    private void MainTabs_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (ReferenceEquals(e.Source, MainTabs) && MainTabs.SelectedIndex == 1)
        {
            _ = RefreshBrainOverviewAsync();
        }
    }

    private void HideToTray_Click(object sender, RoutedEventArgs e) => Hide();
    private void JumpBrainTab_Click(object sender, RoutedEventArgs e) => ShowAndFocus(1);

    private async void SetupWeChat_Click(object sender, RoutedEventArgs e)
    {
        var confirm = MessageBox.Show(
            "仅首次配置需要完成以下步骤（全程严格只读，绝不代发消息）：\n\n" +
            "1. 请先完全退出当前正在运行的微信，避免登录窗口冲突；\n" +
            "2. 点击「是」后将自动安装同步组件并弹出临时微信登录窗口，请在里面用手机扫码/确认登录一次；\n" +
            "3. 获取只读密钥后临时窗口会自动关闭，之后即可正常重新打开微信使用。\n\n" +
            "是否现在开始配置？",
            "一键配置微信 4.x 只读采集",
            MessageBoxButton.YesNo,
            MessageBoxImage.Information
        );
        if (confirm != MessageBoxResult.Yes) return;

        SetFooter("正在一键配置微信（如弹出临时微信窗口，请扫码/确认登录一次）…");
        try
        {
            var data = await _bridge.CallAsync("wechat_setup", new { timeout_seconds = 180 });
            var ok = data.TryGetProperty("ok", out var okEl) && okEl.ValueKind == JsonValueKind.True;
            if (ok)
            {
                SetFooter("✓ 微信 4.x 只读采集配置完成并已就绪！");
            }
            else
            {
                var err = data.TryGetProperty("error", out var eEl) ? eEl.GetString() ?? "配置未完成" : "配置未完成";
                SetFooter($"微信配置未完成：{err}", isError: true);
                MessageBox.Show(err, "微信配置提示", MessageBoxButton.OK, MessageBoxImage.Information);
            }
            await RefreshStatusAsync();
        }
        catch (Exception ex)
        {
            SetFooter($"微信配置失败：{ex.Message}", isError: true);
        }
    }
    private async void Refresh_Click(object sender, RoutedEventArgs e) => await RefreshStatusAsync();
    private async void RefreshBrain_Click(object sender, RoutedEventArgs e) => await RefreshBrainOverviewAsync();
    private async void PrimarySync_Click(object sender, RoutedEventArgs e)
    {
        if (_initialSyncCompleted)
        {
            await TriggerSyncAsync();
        }
        else
        {
            await TriggerInitialSyncAsync(onlyNew: false);
        }
    }

    private async void BackfillNewSources_Click(object sender, RoutedEventArgs e) => await TriggerInitialSyncAsync(onlyNew: true);
    private async void FullInitialSync_Click(object sender, RoutedEventArgs e) => await TriggerInitialSyncAsync(onlyNew: false);
    private async void CheckUpdate_Click(object sender, RoutedEventArgs e) => await TriggerCheckUpdateAsync();

    private static void SelectComboByTag(ComboBox box, string tag, int fallbackIndex = 0)
    {
        for (int i = 0; i < box.Items.Count; i++)
        {
            if (box.Items[i] is ComboBoxItem item && string.Equals(item.Tag as string, tag, StringComparison.Ordinal))
            {
                box.SelectedIndex = i;
                return;
            }
        }
        box.SelectedIndex = fallbackIndex;
    }

    private void HistoryRange_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (SettingsHistoryRangeBox != null && HistoryRangeBox.SelectedIndex >= 0)
        {
            SettingsHistoryRangeBox.SelectedIndex = HistoryRangeBox.SelectedIndex;
        }
    }

    private void SettingsHistoryRange_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (HistoryRangeBox != null && SettingsHistoryRangeBox.SelectedIndex >= 0)
        {
            HistoryRangeBox.SelectedIndex = SettingsHistoryRangeBox.SelectedIndex;
        }
    }

    private (string Label, int Days) GetSelectedHistoryRange()
    {
        if (HistoryRangeBox.SelectedItem is ComboBoxItem item &&
            item.Tag is string tag &&
            int.TryParse(tag, out var days))
        {
            return (item.Content?.ToString() ?? $"近 {days} 天", days);
        }
        return ("近 30 天", 30);
    }

    private int GetSelectedSyncIntervalSeconds()
    {
        if (SyncIntervalBox?.SelectedItem is ComboBoxItem item &&
            item.Tag is string tag &&
            int.TryParse(tag, out var sec))
        {
            return sec;
        }
        return 600;
    }

    public async Task TriggerInitialSyncAsync(bool onlyNew)
    {
        var range = GetSelectedHistoryRange();
        var label = onlyNew ? $"补齐新接入信息源（{range.Label}）" : $"首次初始化同步（{range.Label}）";
        SetFooter($"正在执行{label}…");
        PrimarySyncButton.IsEnabled = false;
        BackfillNewButton.IsEnabled = false;
        try
        {
            var gitCommits = range.Days == 0 ? -1 : 20;
            var data = await _bridge.CallAsync("initial_sync", new { days = range.Days, git_commits = gitCommits, only_new_sources = onlyNew });
            int sent = 0;
            string authErr = "";
            if (data.TryGetProperty("flushed", out var fl) && fl.ValueKind == JsonValueKind.Object)
            {
                if (fl.TryGetProperty("sent", out var sEl)) sEl.TryGetInt32(out sent);
                if (fl.TryGetProperty("auth_error", out var ae)) authErr = ae.GetString() ?? "";
            }
            if (!string.IsNullOrEmpty(authErr))
            {
                SetFooter($"{label}中断：{authErr}", isError: true);
            }
            else
            {
                SetFooter($"{label}完成：共上传 {sent} 批到 Brain，后续将自动增量同步");
            }
            await RefreshStatusAsync();
        }
        catch (Exception ex)
        {
            SetFooter($"{label}失败：{ex.Message}", isError: true);
        }
        finally
        {
            PrimarySyncButton.IsEnabled = true;
            BackfillNewButton.IsEnabled = true;
        }
    }

    private void BrainSection_Click(object sender, RoutedEventArgs e)
    {
        if (sender is Button btn && btn.Tag is string tag && int.TryParse(tag, out var idx))
        {
            _selectedBrainSection = idx;
            HighlightBrainSectionButtons();
            RenderBrainOverview();
        }
    }

    private void CorrectBrain_Click(object sender, RoutedEventArgs e)
    {
        var starters = new[]
        {
            "我刚看了你总结的当前活线程，想纠正一下：",
            "我刚看了你总结的最近动态，有几点需要纠正：",
            "我刚看了你的消化记录，想补充/纠正一下重点：",
            "我刚看了你的群聊关注策略，想调整一下某个群的档位：",
        };
        var idx = Math.Clamp(_selectedBrainSection, 0, starters.Length - 1);
        ChatInputBox.Text = starters[idx];
        ChatInputBox.CaretIndex = ChatInputBox.Text.Length;
        ShowAndFocus(3);
        ChatInputBox.Focus();
    }

    private async void ApplyUpdate_Click(object sender, RoutedEventArgs e)
    {
        HotUpdateButton.IsEnabled = false;
        SetFooter("正在下载并校验 SHA-256 热更新包…");
        try
        {
            var data = await _bridge.CallAsync("apply_update", new { force_refresh = true });
            var updated = data.TryGetProperty("updated", out var uEl) && uEl.ValueKind == JsonValueKind.True;
            var ver = data.TryGetProperty("version", out var vEl) ? vEl.GetString() ?? "" : "";
            if (updated)
            {
                _pendingHotUpdateVersion = ver;
                HotUpdateButton.Visibility = Visibility.Collapsed;
                UpdateStatusText.Text = $"已下载 v{ver}，正在原地重启后台引擎（配置全部保留）…";
                UpdateStatusText.Foreground = new SolidColorBrush(Color.FromRgb(96, 165, 250));
                SetFooter($"已安装 v{ver}，正在原地重启后台引擎…");
            }
            else
            {
                SetFooter("已是最新版本");
            }
        }
        catch (Exception ex)
        {
            SetFooter($"热更新失败：{ex.Message}", isError: true);
        }
        finally
        {
            HotUpdateButton.IsEnabled = true;
        }
    }

    private async void CopyDiag_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            var data = await _bridge.CallAsync("diagnostics");
            var text = data.TryGetProperty("text", out var tEl) ? tEl.GetString() ?? "" : "";
            Clipboard.SetText(text);
            SetFooter("已复制脱敏诊断报告到剪贴板");
        }
        catch (Exception ex)
        {
            SetFooter($"生成诊断报告失败：{ex.Message}", isError: true);
        }
    }

    private void CopyMcp_Click(object sender, RoutedEventArgs e)
    {
        const string snippet = """
        {
          "mcpServers": {
            "better-me": {
              "command": "better-me-edge",
              "args": ["mcp"]
            }
          }
        }
        """;
        Clipboard.SetText(snippet);
        SetFooter("已复制 Windows 只读 MCP 配置片段到剪贴板");
    }

    private void PairUriBox_KeyDown(object sender, KeyEventArgs e)
    {
        if (e.Key == Key.Enter)
        {
            Pair_Click(sender, new RoutedEventArgs());
        }
    }

    private async void Pair_Click(object sender, RoutedEventArgs e)
    {
        var uri = PairUriBox.Text.Trim();
        if (string.IsNullOrEmpty(uri))
        {
            PairResultText.Text = "请先粘贴 Brain Setup 页生成的 bm://pair?... 配对串";
            PairResultText.Foreground = new SolidColorBrush(Color.FromRgb(248, 113, 113));
            return;
        }
        SetFooter("正在与 Brain 配对…");
        try
        {
            var data = await _bridge.CallAsync("pair", new { uri, device_name = DeviceNameBox.Text.Trim() });
            var devId = data.TryGetProperty("device_id", out var dEl) ? dEl.GetString() ?? "" : "";
            PairUriBox.Text = "";
            PairResultText.Text = $"配对成功！device_id = {devId}";
            PairResultText.Foreground = new SolidColorBrush(Color.FromRgb(74, 222, 128));
            SetFooter("配对成功，已建立实时推送连接");
            await RefreshStatusAsync();
            ShowAndFocus(0);
        }
        catch (Exception ex)
        {
            PairResultText.Text = $"配对失败：{ex.Message}";
            PairResultText.Foreground = new SolidColorBrush(Color.FromRgb(248, 113, 113));
            SetFooter("配对失败", isError: true);
        }
    }

    private async void Unpair_Click(object sender, RoutedEventArgs e)
    {
        var confirm = MessageBox.Show(
            "确认解除与当前 Brain 的配对？解除后将暂停同步与推送。",
            "解除配对",
            MessageBoxButton.YesNo,
            MessageBoxImage.Question
        );
        if (confirm != MessageBoxResult.Yes) return;
        try
        {
            await _bridge.CallAsync("unpair");
            SetFooter("已解除配对");
            await RefreshStatusAsync();
        }
        catch (Exception ex)
        {
            SetFooter($"解除配对失败：{ex.Message}", isError: true);
        }
    }

    private async void CollectorSetting_Changed(object sender, RoutedEventArgs e)
    {
        if (_isBindingUi) return;
        await SaveCollectorSettingsAsync();
    }

    private async void SyncInterval_Changed(object sender, SelectionChangedEventArgs e)
    {
        if (_isBindingUi || !IsLoaded) return;
        await SaveCollectorSettingsAsync();
    }

    private async Task SaveCollectorSettingsAsync()
    {
        try
        {
            await _bridge.CallAsync("update_settings", new
            {
                enable_agent_logs = AgentLogsCheck.IsChecked == true,
                enable_git_docs = GitDocsCheck.IsChecked == true,
                enable_wechat = WeChatCheck.IsChecked == true,
                enable_notifications = NotificationsCheck.IsChecked == true,
                sync_interval_seconds = GetSelectedSyncIntervalSeconds(),
            });
            SetFooter("采集、通知与增量周期设置已自动保存");
            await RefreshStatusAsync();
        }
        catch (Exception ex)
        {
            SetFooter($"保存设置失败：{ex.Message}", isError: true);
        }
    }

    private void AutoStart_Changed(object sender, RoutedEventArgs e)
    {
        try
        {
            var enable = AutoStartCheck.IsChecked == true;
            WindowsIntegration.SetAutoStartEnabled(enable);
            SetFooter(enable ? "已开启登录自启动（最小化到系统托盘）" : "已关闭登录自启动");
        }
        catch (Exception ex)
        {
            SetFooter($"修改开机自启失败：{ex.Message}", isError: true);
        }
    }

    private void RegisterProtocol_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            WindowsIntegration.RegisterBmProtocolScheme();
            SetFooter("已注册 bm:// 配对链接协议，点击 Brain 页面配对链接可直接唤起本程序");
        }
        catch (Exception ex)
        {
            SetFooter($"注册协议失败：{ex.Message}", isError: true);
        }
    }

    private void PickFolder_Click(object sender, RoutedEventArgs e)
    {
        using var dlg = new WinForms.FolderBrowserDialog
        {
            Description = "选择要配置隐私策略的本地项目目录",
            UseDescriptionForTitle = true,
        };
        if (dlg.ShowDialog() == WinForms.DialogResult.OK && !string.IsNullOrWhiteSpace(dlg.SelectedPath))
        {
            ProjectPathBox.Text = dlg.SelectedPath;
        }
    }

    private async void SaveProject_Click(object sender, RoutedEventArgs e)
    {
        var path = ProjectPathBox.Text.Trim();
        if (string.IsNullOrEmpty(path))
        {
            SetFooter("请先输入或选择本地项目目录", isError: true);
            return;
        }
        var policy = (ProjectPolicyBox.SelectedItem as ComboBoxItem)?.Tag as string ?? "normal";
        var gitWatch = ProjectGitWatchCheck.IsChecked == true;
        try
        {
            var data = await _bridge.CallAsync("project_upsert", new { path, policy, git_watch = gitWatch });
            if (data.TryGetProperty("project_rules", out var rulesEl) && rulesEl.ValueKind == JsonValueKind.Array)
            {
                BindProjectRules(rulesEl);
            }
            ProjectPathBox.Text = "";
            SetFooter("已保存项目隐私规则");
        }
        catch (Exception ex)
        {
            SetFooter($"保存项目规则失败：{ex.Message}", isError: true);
        }
    }

    private async void RemoveProject_Click(object sender, RoutedEventArgs e)
    {
        if (ProjectGrid.SelectedItem is not ProjectRuleItem item)
        {
            SetFooter("请先在表格中选中一条项目规则", isError: true);
            return;
        }
        try
        {
            var data = await _bridge.CallAsync("project_remove", new { path = item.Path });
            if (data.TryGetProperty("project_rules", out var rulesEl) && rulesEl.ValueKind == JsonValueKind.Array)
            {
                BindProjectRules(rulesEl);
            }
            SetFooter("已移除项目规则");
        }
        catch (Exception ex)
        {
            SetFooter($"移除项目规则失败：{ex.Message}", isError: true);
        }
    }

    private void ChatInputBox_KeyDown(object sender, KeyEventArgs e)
    {
        if (e.Key == Key.Enter)
        {
            e.Handled = true;
            SendChat_Click(sender, new RoutedEventArgs());
        }
    }

    private async void SendChat_Click(object sender, RoutedEventArgs e)
    {
        var text = ChatInputBox.Text.Trim();
        if (string.IsNullOrEmpty(text)) return;
        ChatInputBox.Text = "";
        AppendChat($"【我】{text}");
        ChatSendButton.IsEnabled = false;
        SetFooter("Brain 正在思考…");
        try
        {
            var data = await _bridge.CallAsync("chat", new { text, session_hint = "edge_windows" });
            var reply = data.TryGetProperty("reply", out var rEl) ? rEl.GetString() ?? "（空回复）" : "（空回复）";
            AppendChat($"【Better Me】{reply}");
            if (data.TryGetProperty("consumed_pocket_ids", out var cpEl) &&
                cpEl.ValueKind == JsonValueKind.Array &&
                cpEl.GetArrayLength() > 0)
            {
                UpdatePocketCount(0);
            }
            SetFooter("已收到 Brain 回复");
        }
        catch (Exception ex)
        {
            AppendChat($"【错误】{ex.Message}");
            SetFooter($"对话失败：{ex.Message}", isError: true);
        }
        finally
        {
            ChatSendButton.IsEnabled = true;
        }
    }

    private void AppendChat(string line)
    {
        ChatTranscriptBox.AppendText(Environment.NewLine + line + Environment.NewLine);
        ChatTranscriptBox.ScrollToEnd();
    }

    private void ClearLogs_Click(object sender, RoutedEventArgs e)
    {
        _logLines.Clear();
        LogTextBox.Text = "";
    }
}
