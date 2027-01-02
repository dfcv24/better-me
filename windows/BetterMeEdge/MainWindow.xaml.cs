using System;
using System.Collections.Generic;
using System.Collections.ObjectModel;
using System.ComponentModel;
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

public partial class MainWindow : Window
{
    private readonly EdgeIpcBridge _bridge;
    private readonly ObservableCollection<ProjectRuleItem> _projectRules = new();
    private readonly List<string> _logLines = new();
    private bool _isBindingUi;

    public bool AllowClose { get; set; }
    public event Action<bool, bool, string, int>? StatusUpdated;

    public MainWindow(EdgeIpcBridge bridge)
    {
        _bridge = bridge;
        InitializeComponent();
        ProjectGrid.ItemsSource = _projectRules;
        AutoStartCheck.IsChecked = WindowsIntegration.IsAutoStartEnabled();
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
    }

    public void FillPairingUri(string uri)
    {
        PairUriBox.Text = uri;
        ShowAndFocus(0);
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

    public async Task RefreshStatusAsync()
    {
        SetFooter("正在刷新状态…");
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
            SetFooter($"同步完成：本次上传 {sent} 条，剩余待传 {pending} 条");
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

    private void ApplyStatusPayload(JsonElement data)
    {
        _isBindingUi = true;
        try
        {
            var edgeVer = data.TryGetProperty("edge_version", out var evEl) ? evEl.GetString() ?? "" : "";
            if (!string.IsNullOrEmpty(edgeVer))
            {
                VersionBadge.Text = $"v{edgeVer}";
            }

            int pocketCount = 0;
            if (data.TryGetProperty("pocket_count", out var pcEl))
            {
                pcEl.TryGetInt32(out pocketCount);
                UpdatePocketCount(pocketCount);
            }

            bool brainOnline = false;
            bool hasAlert = false;

            if (data.TryGetProperty("doctor", out var docEl) &&
                docEl.TryGetProperty("checks", out var checks) &&
                checks.ValueKind == JsonValueKind.Object)
            {
                if (checks.TryGetProperty("brain", out var brain))
                {
                    var st = brain.TryGetProperty("status", out var stEl) ? stEl.GetString() ?? "red" : "red";
                    var paired = brain.TryGetProperty("paired", out var pEl) && pEl.ValueKind == JsonValueKind.True;
                    double latency = 0;
                    if (brain.TryGetProperty("latency_ms", out var latEl)) latEl.TryGetDouble(out latency);
                    var bVer = brain.TryGetProperty("brain_version", out var bvEl) ? bvEl.GetString() ?? "" : "";
                    var err = brain.TryGetProperty("error", out var eEl) ? eEl.GetString() ?? "" : "";

                    UnpairButton.IsEnabled = paired;
                    if (st == "green")
                    {
                        brainOnline = true;
                        BrainDot.Foreground = new SolidColorBrush(Color.FromRgb(74, 222, 128));
                        var verPart = string.IsNullOrEmpty(bVer) ? "" : $" · Brain v{bVer}";
                        BrainStatusText.Text = $"Brain 连接：在线（{Math.Round(latency)}ms{verPart}）";
                    }
                    else if (paired)
                    {
                        hasAlert = true;
                        BrainDot.Foreground = new SolidColorBrush(Color.FromRgb(248, 113, 113));
                        BrainStatusText.Text = $"Brain 连接：离线 — {err}";
                    }
                    else
                    {
                        BrainDot.Foreground = new SolidColorBrush(Color.FromRgb(251, 191, 36));
                        BrainStatusText.Text = "Brain 连接：尚未配对（请在下方粘贴 bm://pair 配对串）";
                    }
                }

                if (checks.TryGetProperty("queue", out var queue))
                {
                    var qSt = queue.TryGetProperty("status", out var qsEl) ? qsEl.GetString() ?? "green" : "green";
                    int pending = 0, dead = 0, drafts = 0;
                    if (queue.TryGetProperty("pending", out var pe)) pe.TryGetInt32(out pending);
                    if (queue.TryGetProperty("dead_letter", out var de)) de.TryGetInt32(out dead);
                    if (queue.TryGetProperty("active_drafts", out var dr)) dr.TryGetInt32(out drafts);
                    var lastSync = queue.TryGetProperty("last_successful_sync_at", out var ls) ? ls.GetString() ?? "" : "";
                    if (dead > 0) hasAlert = true;

                    QueueDot.Foreground = qSt == "green"
                        ? new SolidColorBrush(Color.FromRgb(74, 222, 128))
                        : (qSt == "yellow"
                            ? new SolidColorBrush(Color.FromRgb(251, 191, 36))
                            : new SolidColorBrush(Color.FromRgb(248, 113, 113)));
                    var syncPart = string.IsNullOrEmpty(lastSync) ? "" : $" · 最近同步 {lastSync}";
                    QueueStatusText.Text = $"本地队列：待传 {pending} · 死信 {dead} · 活跃草稿 {drafts}{syncPart}";
                }

                int totalSessions = 0, agyCnt = 0, cxCnt = 0, ccCnt = 0, repos = 0;
                if (checks.TryGetProperty("agent_logs", out var al))
                {
                    if (al.TryGetProperty("total_sessions", out var tsEl)) tsEl.TryGetInt32(out totalSessions);
                    if (al.TryGetProperty("detected_sessions", out var ds) && ds.ValueKind == JsonValueKind.Object)
                    {
                        if (ds.TryGetProperty("antigravity", out var ag)) ag.TryGetInt32(out agyCnt);
                        if (ds.TryGetProperty("codex", out var cx)) cx.TryGetInt32(out cxCnt);
                        if (ds.TryGetProperty("claude_code", out var cc)) cc.TryGetInt32(out ccCnt);
                    }
                }
                if (checks.TryGetProperty("git_docs", out var gd) && gd.TryGetProperty("watched_repos", out var wr))
                {
                    wr.TryGetInt32(out repos);
                }
                AgentsStatusText.Text = $"桌面 Agent：共 {totalSessions} 个会话（AGY {agyCnt} / Codex {cxCnt} / Claude {ccCnt}）· Git 白名单：{repos} 个";

                if (checks.TryGetProperty("wechat", out var wx))
                {
                    var enabled = wx.TryGetProperty("enabled", out var we) && we.ValueKind == JsonValueKind.True;
                    var ready = wx.TryGetProperty("ready", out var wy) && wy.ValueKind == JsonValueKind.True;
                    var reason = wx.TryGetProperty("reason", out var wrs) ? wrs.GetString() ?? "" : "";
                    WeChatStatusText.Text = !enabled
                        ? "微信 4.x 只读：未开启"
                        : (ready ? "微信 4.x 只读：已就绪" : $"微信 4.x 只读：未就绪（{reason}）");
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

    private void HideToTray_Click(object sender, RoutedEventArgs e) => Hide();
    private async void Refresh_Click(object sender, RoutedEventArgs e) => await RefreshStatusAsync();
    private async void SyncNow_Click(object sender, RoutedEventArgs e) => await TriggerSyncAsync();
    private async void CheckUpdate_Click(object sender, RoutedEventArgs e) => await TriggerCheckUpdateAsync();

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
                HotUpdateButton.Visibility = Visibility.Collapsed;
                UpdateStatusText.Text = $"已热更新至 v{ver}！正在原地重启后台引擎（配置全部保留）…";
                UpdateStatusText.Foreground = new SolidColorBrush(Color.FromRgb(74, 222, 128));
                SetFooter($"已热更新至 v{ver}，后台引擎正在重启…");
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
        try
        {
            await _bridge.CallAsync("update_settings", new
            {
                enable_agent_logs = AgentLogsCheck.IsChecked == true,
                enable_git_docs = GitDocsCheck.IsChecked == true,
                enable_wechat = WeChatCheck.IsChecked == true,
                enable_notifications = NotificationsCheck.IsChecked == true,
            });
            SetFooter("采集与通知设置已自动保存");
            await RefreshStatusAsync();
        }
        catch (Exception ex)
        {
            SetFooter($"保存设置失败：{ex.Message}", isError: true);
        }
    }

    private async void WeChatBootstrap_Click(object sender, RoutedEventArgs e)
    {
        SetFooter("正在拉取近 30 天微信历史记录并推送至 Brain…");
        try
        {
            var data = await _bridge.CallAsync("wechat_bootstrap", new { days = 30 });
            int sent = 0;
            if (data.TryGetProperty("flushed", out var fl) && fl.TryGetProperty("sent", out var sEl))
            {
                sEl.TryGetInt32(out sent);
            }
            SetFooter($"微信冷启动完成：已上传 {sent} 批历史会话");
            await RefreshStatusAsync();
        }
        catch (Exception ex)
        {
            SetFooter($"微信冷启动失败：{ex.Message}", isError: true);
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
