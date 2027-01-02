using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Pipes;
using System.Linq;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using WinForms = System.Windows.Forms;
using Drawing = System.Drawing;

namespace BetterMeEdge;

public partial class App : Application
{
    private const string MutexName = @"Local\BetterMeEdgeSingleInstanceMutex";
    private const string PipeName = "BetterMeEdgeSingleInstancePipe";

    private Mutex? _singleInstanceMutex;
    private CancellationTokenSource? _pipeCts;
    private EdgeIpcBridge? _bridge;
    private MainWindow? _mainWindow;
    private ToastWindow? _toastWindow;
    private WinForms.NotifyIcon? _trayIcon;
    private WinForms.ToolStripMenuItem? _trayStatusItem;
    private Drawing.Icon? _currentTrayIcon;

    private string? _pendingPairingUri;
    private bool _startMinimized;
    private CancellationTokenSource? _restartWatchdogCts;

    protected override void OnStartup(StartupEventArgs e)
    {
        base.OnStartup(e);

        foreach (var arg in e.Args)
        {
            if (arg.Equals("--minimized", StringComparison.OrdinalIgnoreCase))
            {
                _startMinimized = true;
            }
            else if (arg.StartsWith("bm://", StringComparison.OrdinalIgnoreCase))
            {
                _pendingPairingUri = arg.Trim();
            }
        }

        bool createdNew;
        _singleInstanceMutex = new Mutex(initiallyOwned: true, MutexName, out createdNew);
        if (!createdNew)
        {
            ForwardToPrimaryInstance(_pendingPairingUri ?? "SHOW");
            Shutdown(0);
            return;
        }

        _bridge = new EdgeIpcBridge();
        _toastWindow = new ToastWindow();
        _mainWindow = new MainWindow(_bridge);

        SetupTrayIcon();
        WireBridgeAndToast();
        StartWakeupPipeListener();

        if (!_startMinimized)
        {
            _mainWindow.ShowAndFocus(tabIndex: 0);
        }

        _bridge.Start();
    }

    private static void ForwardToPrimaryInstance(string message)
    {
        try
        {
            using var client = new NamedPipeClientStream(".", PipeName, PipeDirection.Out);
            client.Connect(1500);
            using var writer = new StreamWriter(client, new UTF8Encoding(false));
            writer.WriteLine(message);
            writer.Flush();
        }
        catch
        {
            // Best-effort wakeup
        }
    }

    private void StartWakeupPipeListener()
    {
        _pipeCts = new CancellationTokenSource();
        var token = _pipeCts.Token;
        _ = Task.Run(async () =>
        {
            while (!token.IsCancellationRequested)
            {
                try
                {
                    using var server = new NamedPipeServerStream(
                        PipeName,
                        PipeDirection.In,
                        1,
                        PipeTransmissionMode.Byte,
                        PipeOptions.Asynchronous
                    );
                    await server.WaitForConnectionAsync(token).ConfigureAwait(false);
                    using var reader = new StreamReader(server, Encoding.UTF8);
                    var msg = await reader.ReadLineAsync(token).ConfigureAwait(false);
                    if (!string.IsNullOrWhiteSpace(msg))
                    {
                        Dispatcher.Invoke(() =>
                        {
                            if (msg.StartsWith("bm://", StringComparison.OrdinalIgnoreCase))
                            {
                                _mainWindow?.FillPairingUri(msg.Trim());
                            }
                            else
                            {
                                _mainWindow?.ShowAndFocus();
                            }
                        });
                    }
                }
                catch (OperationCanceledException)
                {
                    break;
                }
                catch
                {
                    await Task.Delay(300, token).ConfigureAwait(false);
                }
            }
        }, token);
    }

    private void SetupTrayIcon()
    {
        _currentTrayIcon = WindowsIntegration.CreateTrayIcon(online: false, hasAlert: false);
        _trayIcon = new WinForms.NotifyIcon
        {
            Icon = _currentTrayIcon,
            Text = "Better Me Edge · 正在启动",
            Visible = true,
        };
        _trayIcon.DoubleClick += (_, _) => Dispatcher.Invoke(() => _mainWindow?.ShowAndFocus(0));

        var menu = new WinForms.ContextMenuStrip();
        _trayStatusItem = new WinForms.ToolStripMenuItem("状态：正在启动…") { Enabled = false };
        menu.Items.Add(_trayStatusItem);
        menu.Items.Add(new WinForms.ToolStripSeparator());
        menu.Items.Add("打开接入与进度", null, (_, _) => Dispatcher.Invoke(() => _mainWindow?.ShowAndFocus(0)));
        menu.Items.Add("查看大脑总结", null, (_, _) => Dispatcher.Invoke(() => _mainWindow?.ShowAndFocus(1)));
        menu.Items.Add("快捷对话", null, (_, _) => Dispatcher.Invoke(() => _mainWindow?.ShowAndFocus(3)));
        menu.Items.Add("立即同步一次", null, (_, _) => Dispatcher.Invoke(() => _ = _mainWindow?.TriggerSyncAsync()));
        menu.Items.Add("检查更新", null, (_, _) => Dispatcher.Invoke(() =>
        {
            _mainWindow?.ShowAndFocus(0);
            _ = _mainWindow?.TriggerCheckUpdateAsync();
        }));
        menu.Items.Add(new WinForms.ToolStripSeparator());
        menu.Items.Add("重启后台采集引擎", null, (_, _) => _bridge?.Start());
        menu.Items.Add("退出 Better Me Edge", null, (_, _) => Dispatcher.Invoke(ExitApplication));
        _trayIcon.ContextMenuStrip = menu;
    }

    private void UpdateTrayAppearance(bool online, bool hasAlert, string statusText, int pocketCount = 0)
    {
        if (_trayIcon == null) return;
        var nextIcon = WindowsIntegration.CreateTrayIcon(online, hasAlert);
        var prevIcon = _currentTrayIcon;
        _currentTrayIcon = nextIcon;
        _trayIcon.Icon = nextIcon;
        prevIcon?.Dispose();

        var suffix = pocketCount > 0 ? $" · 兜里 {pocketCount}" : "";
        var tip = $"Better Me Edge ({statusText}{suffix})";
        _trayIcon.Text = tip.Length > 63 ? tip[..63] : tip;
        if (_trayStatusItem != null)
        {
            _trayStatusItem.Text = $"{statusText}{suffix}";
        }
    }

    private void WireBridgeAndToast()
    {
        if (_bridge == null || _mainWindow == null || _toastWindow == null) return;

        _toastWindow.BodyClicked += () => _mainWindow.ShowAndFocus(3);
        _toastWindow.FeedbackActionSelected += (itemId, action) =>
        {
            _ = Task.Run(async () =>
            {
                try
                {
                    await _bridge.CallAsync("feedback", new { item_id = itemId, action }).ConfigureAwait(false);
                }
                catch (Exception ex)
                {
                    Dispatcher.Invoke(() => _mainWindow.AppendLog($"[{DateTime.Now:HH:mm:ss}] 反馈提交失败：{ex.Message}"));
                }
            });
        };

        _bridge.LogReceived += line =>
        {
            if (!Dispatcher.HasShutdownStarted)
            {
                Dispatcher.BeginInvoke(() => _mainWindow.AppendLog(line));
            }
        };

        _bridge.Ready += info =>
        {
            if (Dispatcher.HasShutdownStarted) return;
            Dispatcher.BeginInvoke(() =>
            {
                try { _restartWatchdogCts?.Cancel(); } catch { }
                var paired = info.TryGetProperty("paired", out var pEl) && pEl.ValueKind == JsonValueKind.True;
                var ver = info.TryGetProperty("edge_version", out var vEl) ? vEl.GetString() ?? "" : "";
                UpdateTrayAppearance(online: paired, hasAlert: false, statusText: paired ? $"已连接 v{ver}" : $"未配对 v{ver}");
                _mainWindow.NotifyEngineReady(ver);
                _ = _mainWindow.RefreshStatusAsync();

                if (!string.IsNullOrEmpty(_pendingPairingUri))
                {
                    var uri = _pendingPairingUri;
                    _pendingPairingUri = null;
                    _mainWindow.FillPairingUri(uri);
                }
                else if (!paired)
                {
                    _mainWindow.ShowAndFocus(2);
                }
            });
        };

        _bridge.EventReceived += (ename, data) =>
        {
            if (Dispatcher.HasShutdownStarted) return;
            Dispatcher.BeginInvoke(() =>
            {
                switch (ename)
                {
                    case "restart_requested":
                        try { _restartWatchdogCts?.Cancel(); } catch { }
                        _restartWatchdogCts = new CancellationTokenSource();
                        var wdToken = _restartWatchdogCts.Token;
                        _ = Task.Delay(4000, wdToken).ContinueWith(t =>
                        {
                            if (!t.IsCanceled)
                            {
                                Dispatcher.BeginInvoke(() =>
                                {
                                    _mainWindow.AppendLog($"[{DateTime.Now:HH:mm:ss}] 原地重启超时，强制重启后台引擎以加载新版本…");
                                    _bridge?.Start();
                                });
                            }
                        }, TaskScheduler.Default);
                        break;
                    case "progress":
                        _mainWindow.UpdateLiveProgress(data);
                        break;
                    case "outbox_push":
                    {
                        var itemId = data.TryGetProperty("item_id", out var idEl) ? idEl.GetString() ?? "" : "";
                        var title = data.TryGetProperty("title", out var tEl) ? tEl.GetString() ?? "Better Me 提醒" : "Better Me 提醒";
                        var body = data.TryGetProperty("body", out var bEl) ? bEl.GetString() ?? "" : "";
                        var actions = new List<string>();
                        if (data.TryGetProperty("actions", out var aEl) && aEl.ValueKind == JsonValueKind.Array)
                        {
                            foreach (var el in aEl.EnumerateArray())
                            {
                                var s = el.GetString();
                                if (!string.IsNullOrWhiteSpace(s)) actions.Add(s);
                            }
                        }
                        if (actions.Count == 0 && !string.IsNullOrWhiteSpace(itemId))
                        {
                            actions.AddRange(new[] { "accept", "defer", "dismiss" });
                        }
                        _toastWindow.ShowToast(itemId, title, body, actions);
                        break;
                    }
                    case "outbox_resolved":
                    {
                        var itemId = data.TryGetProperty("item_id", out var idEl) ? idEl.GetString() ?? "" : "";
                        _toastWindow.DismissIfMatching(itemId);
                        break;
                    }
                    case "pocket_update":
                    {
                        var cnt = data.TryGetProperty("on_next_chat_count", out var cEl) && cEl.TryGetInt32(out var v) ? v : 0;
                        _mainWindow.UpdatePocketCount(cnt);
                        UpdateTrayAppearance(online: true, hasAlert: false, statusText: "在线", pocketCount: cnt);
                        break;
                    }
                    case "auth_error":
                    {
                        var msg = data.TryGetProperty("message", out var mEl) ? mEl.GetString() ?? "设备连接已失效" : "设备连接已失效";
                        UpdateTrayAppearance(online: false, hasAlert: true, statusText: "需重新配对");
                        _toastWindow.ShowToast("", "Brain 连接已失效", msg, Array.Empty<string>());
                        break;
                    }
                    case "sync_complete":
                    {
                        _ = _mainWindow.RefreshStatusAsync();
                        break;
                    }
                }
            });
        };

        _mainWindow.StatusUpdated += (online, hasAlert, ver, pocketCount) =>
        {
            UpdateTrayAppearance(online, hasAlert, online ? $"在线 v{ver}" : $"未连接 v{ver}", pocketCount);
        };
    }

    public void ExitApplication()
    {
        try { _pipeCts?.Cancel(); } catch { }
        try { _toastWindow?.Close(); } catch { }
        if (_mainWindow != null)
        {
            _mainWindow.AllowClose = true;
            try { _mainWindow.Close(); } catch { }
        }
        if (_trayIcon != null)
        {
            _trayIcon.Visible = false;
            _trayIcon.Dispose();
            _trayIcon = null;
        }
        _currentTrayIcon?.Dispose();
        _bridge?.Dispose();
        _singleInstanceMutex?.ReleaseMutex();
        _singleInstanceMutex?.Dispose();
        Shutdown(0);
    }
}
