using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace BetterMeEdge;

/// <summary>
/// Manages the headless `better-me-edge ipc` child process over stdin/stdout JSON-Lines pipes.
/// Zero local HTTP port, zero browser tab, full SHA-256 hot-update restart (exit code 42) + rollback support.
/// </summary>
public sealed class EdgeIpcBridge : IDisposable
{
    private readonly object _procLock = new();
    private readonly SemaphoreSlim _writeLock = new(1, 1);
    private readonly ConcurrentDictionary<string, TaskCompletionSource<JsonElement>> _pending = new();
    private readonly HashSet<string> _failedRuntimePaths = new(StringComparer.OrdinalIgnoreCase);

    private Process? _process;
    private StreamWriter? _stdinWriter;
    private CancellationTokenSource? _ioCts;
    private long _reqCounter;
    private bool _intentionalStop;
    private bool _disposed;
    private DateTime _launchedAtUtc = DateTime.MinValue;
    private string? _lastKnownRuntimePath;

    public event Action<JsonElement>? Ready;
    public event Action<string, JsonElement>? EventReceived;
    public event Action<string>? LogReceived;
    public event Action<int>? EngineExited;

    public static string GetEdgeHome()
    {
        var envHome = Environment.GetEnvironmentVariable("BETTER_ME_EDGE_HOME")?.Trim();
        if (!string.IsNullOrEmpty(envHome))
        {
            return Path.GetFullPath(envHome);
        }
        return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".better-me-edge");
    }

    public static string? ResolveEngineExePath()
    {
        var baseDir = AppContext.BaseDirectory;
        var sibling = Path.Combine(baseDir, "better-me-edge.exe");
        if (File.Exists(sibling))
        {
            return sibling;
        }
        var localApp = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "BetterMeEdge",
            "better-me-edge.exe"
        );
        if (File.Exists(localApp))
        {
            return localApp;
        }
        return null;
    }

    private string? ReadActiveRuntimePath()
    {
        try
        {
            var ptrPath = Path.Combine(GetEdgeHome(), "runtime", "active.json");
            if (!File.Exists(ptrPath)) return null;
            using var doc = JsonDocument.Parse(File.ReadAllText(ptrPath, Encoding.UTF8));
            if (doc.RootElement.TryGetProperty("path", out var pEl) && pEl.ValueKind == JsonValueKind.String)
            {
                var p = pEl.GetString();
                if (!string.IsNullOrWhiteSpace(p) && !_failedRuntimePaths.Contains(p))
                {
                    return p;
                }
            }
        }
        catch
        {
            // Ignore malformed runtime pointer
        }
        return null;
    }

    private static void ClearBrokenRuntimePointer()
    {
        try
        {
            var ptrPath = Path.Combine(GetEdgeHome(), "runtime", "active.json");
            if (File.Exists(ptrPath))
            {
                File.Delete(ptrPath);
            }
        }
        catch
        {
            // Best-effort cleanup
        }
    }

    public void Start()
    {
        Stop();
        lock (_procLock)
        {
            if (_disposed) return;

            var exePath = ResolveEngineExePath();
            var psi = new ProcessStartInfo
            {
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardInput = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardInputEncoding = new UTF8Encoding(false),
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8,
            };

            if (!string.IsNullOrEmpty(exePath))
            {
                psi.FileName = exePath;
                psi.Arguments = "ipc";
                psi.WorkingDirectory = Path.GetDirectoryName(exePath) ?? AppContext.BaseDirectory;
            }
            else
            {
                psi.FileName = "python";
                psi.Arguments = "-m better_me_edge.cli ipc";
                psi.WorkingDirectory = AppContext.BaseDirectory;
            }

            psi.Environment["PYTHONUNBUFFERED"] = "1";
            psi.Environment["PYTHONIOENCODING"] = "utf-8";
            psi.Environment["BETTER_ME_MANAGED_BY_APP"] = "1";
            if (_failedRuntimePaths.Count > 0)
            {
                psi.Environment["BETTER_ME_DISABLE_HOT_RUNTIME"] = "1";
            }

            var proc = new Process { StartInfo = psi, EnableRaisingEvents = true };
            _intentionalStop = false;
            _launchedAtUtc = DateTime.UtcNow;
            _lastKnownRuntimePath = ReadActiveRuntimePath();

            proc.Exited += (_, _) => HandleProcessExited(proc);

            try
            {
                if (!proc.Start())
                {
                    EmitLog("无法启动 better-me-edge 后台进程。");
                    return;
                }
            }
            catch (Exception ex)
            {
                EmitLog($"启动后台引擎失败：{ex.Message}");
                return;
            }

            _process = proc;
            _stdinWriter = proc.StandardInput;
            _ioCts = new CancellationTokenSource();
            var token = _ioCts.Token;

            _ = Task.Run(() => ReadStdoutLoopAsync(proc.StandardOutput, token), token);
            _ = Task.Run(() => ReadStderrLoopAsync(proc.StandardError, token), token);
            EmitLog("已启动无头 Edge 核心（stdio IPC 模式，零本地 HTTP 端口）");
        }
    }

    public void Stop()
    {
        Process? procToStop;
        CancellationTokenSource? ctsToCancel;
        lock (_procLock)
        {
            _intentionalStop = true;
            procToStop = _process;
            ctsToCancel = _ioCts;
            _process = null;
            _stdinWriter = null;
            _ioCts = null;
        }

        try { ctsToCancel?.Cancel(); } catch { }
        try { ctsToCancel?.Dispose(); } catch { }

        if (procToStop != null)
        {
            try
            {
                if (!procToStop.HasExited)
                {
                    try { procToStop.StandardInput.Close(); } catch { }
                    if (!procToStop.WaitForExit(2000))
                    {
                        procToStop.Kill(entireProcessTree: true);
                    }
                }
            }
            catch
            {
                // Ignore exit race
            }
            finally
            {
                procToStop.Dispose();
            }
        }

        FailAllPending("后台引擎已停止");
    }

    public async Task<JsonElement> CallAsync(
        string method,
        object? parameters = null,
        CancellationToken ct = default)
    {
        StreamWriter? writer;
        lock (_procLock)
        {
            if (_process == null || _process.HasExited || _stdinWriter == null)
            {
                throw new InvalidOperationException("后台引擎未运行");
            }
            writer = _stdinWriter;
        }

        var id = $"req_{Interlocked.Increment(ref _reqCounter)}";
        var tcs = new TaskCompletionSource<JsonElement>(TaskCreationOptions.RunContinuationsAsynchronously);
        _pending[id] = tcs;

        using var reg = ct.Register(() =>
        {
            if (_pending.TryRemove(id, out var pendingTcs))
            {
                pendingTcs.TrySetCanceled(ct);
            }
        });

        var payload = new Dictionary<string, object?>
        {
            ["id"] = id,
            ["method"] = method,
            ["params"] = parameters ?? new Dictionary<string, object?>()
        };
        var line = JsonSerializer.Serialize(payload);

        await _writeLock.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            await writer.WriteLineAsync(line).ConfigureAwait(false);
            await writer.FlushAsync().ConfigureAwait(false);
        }
        catch (Exception ex)
        {
            _pending.TryRemove(id, out _);
            throw new IOException($"IPC 写入失败：{ex.Message}", ex);
        }
        finally
        {
            _writeLock.Release();
        }

        return await tcs.Task.ConfigureAwait(false);
    }

    private async Task ReadStdoutLoopAsync(StreamReader reader, CancellationToken ct)
    {
        try
        {
            while (!ct.IsCancellationRequested)
            {
                var line = await reader.ReadLineAsync(ct).ConfigureAwait(false);
                if (line == null) break;
                if (string.IsNullOrWhiteSpace(line)) continue;
                try
                {
                    using var doc = JsonDocument.Parse(line);
                    HandleMessage(doc.RootElement.Clone());
                }
                catch
                {
                    EmitLog($"[raw] {line}");
                }
            }
        }
        catch (OperationCanceledException)
        {
        }
        catch (Exception ex)
        {
            EmitLog($"IPC 读取中断：{ex.Message}");
        }
    }

    private async Task ReadStderrLoopAsync(StreamReader reader, CancellationToken ct)
    {
        try
        {
            while (!ct.IsCancellationRequested)
            {
                var line = await reader.ReadLineAsync(ct).ConfigureAwait(false);
                if (line == null) break;
                if (!string.IsNullOrWhiteSpace(line))
                {
                    EmitLog($"[stderr] {line}");
                }
            }
        }
        catch
        {
        }
    }

    private void HandleMessage(JsonElement root)
    {
        var type = root.TryGetProperty("type", out var tEl) ? tEl.GetString() ?? "" : "";
        if (type == "response")
        {
            var id = root.TryGetProperty("id", out var idEl) ? idEl.GetString() ?? "" : "";
            if (!_pending.TryRemove(id, out var tcs)) return;
            var ok = root.TryGetProperty("ok", out var okEl) && okEl.ValueKind == JsonValueKind.True;
            if (ok)
            {
                var result = root.TryGetProperty("result", out var resEl) ? resEl : default;
                tcs.TrySetResult(result);
            }
            else
            {
                var err = root.TryGetProperty("error", out var errEl) ? errEl.GetString() ?? "未知错误" : "未知错误";
                tcs.TrySetException(new InvalidOperationException(err));
            }
            return;
        }

        if (type == "ready")
        {
            Ready?.Invoke(root);
            return;
        }

        if (type == "event")
        {
            var ename = root.TryGetProperty("event", out var eEl) ? eEl.GetString() ?? "" : "";
            var data = root.TryGetProperty("data", out var dEl) ? dEl : default;
            if (ename == "log")
            {
                var msg = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("message", out var mEl)
                    ? mEl.GetString() ?? ""
                    : "";
                if (!string.IsNullOrWhiteSpace(msg))
                {
                    EmitLog(msg);
                }
                return;
            }
            EventReceived?.Invoke(ename, data);
        }
    }

    private void HandleProcessExited(Process proc)
    {
        int exitCode = -1;
        try { exitCode = proc.ExitCode; } catch { }

        FailAllPending($"后台引擎已退出（退出码 {exitCode}）");

        if (_intentionalStop || _disposed) return;

        if (exitCode == 42)
        {
            EmitLog("热更新已完成（退出码 42），正在原地重启后台引擎…");
            Task.Run(Start);
            return;
        }

        var elapsed = DateTime.UtcNow - _launchedAtUtc;
        if (exitCode != 0 && elapsed.TotalSeconds < 5.0 && !string.IsNullOrEmpty(_lastKnownRuntimePath))
        {
            EmitLog($"热更新运行时启动异常（退出码 {exitCode}），自动回滚到内置版本…");
            _failedRuntimePaths.Add(_lastKnownRuntimePath);
            ClearBrokenRuntimePointer();
            Task.Run(Start);
            return;
        }

        EmitLog($"后台引擎意外退出（退出码 {exitCode}）");
        EngineExited?.Invoke(exitCode);
    }

    private void FailAllPending(string reason)
    {
        foreach (var kv in _pending)
        {
            if (_pending.TryRemove(kv.Key, out var tcs))
            {
                tcs.TrySetException(new InvalidOperationException(reason));
            }
        }
    }

    private void EmitLog(string message)
    {
        var line = $"[{DateTime.Now:HH:mm:ss}] {message}";
        LogReceived?.Invoke(line);
    }

    public void Dispose()
    {
        _disposed = true;
        Stop();
        _writeLock.Dispose();
    }
}
