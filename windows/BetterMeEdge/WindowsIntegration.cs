using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using Microsoft.Win32;
using Drawing = System.Drawing;

namespace BetterMeEdge;

/// <summary>
/// Windows-specific OS integration: HKCU Run autostart, bm:// deep-link URI scheme,
/// user PATH lookup, and programmatic crisp tray icon generation.
/// </summary>
public static class WindowsIntegration
{
    private const string RunKeyPath = @"Software\Microsoft\Windows\CurrentVersion\Run";
    private const string RunValueName = "BetterMeEdge";
    private const string ProtocolKeyPath = @"Software\Classes\bm";

    [DllImport("user32.dll", CharSet = CharSet.Auto)]
    private static extern bool DestroyIcon(IntPtr handle);

    public static string GetCurrentExePath()
    {
        return Environment.ProcessPath
            ?? Process.GetCurrentProcess().MainModule?.FileName
            ?? Path.Combine(AppContext.BaseDirectory, "BetterMeEdge.exe");
    }

    public static bool IsAutoStartEnabled()
    {
        try
        {
            using var key = Registry.CurrentUser.OpenSubKey(RunKeyPath, writable: false);
            var val = key?.GetValue(RunValueName) as string;
            return !string.IsNullOrWhiteSpace(val);
        }
        catch
        {
            return false;
        }
    }

    public static void SetAutoStartEnabled(bool enabled)
    {
        using var key = Registry.CurrentUser.CreateSubKey(RunKeyPath, writable: true);
        if (key == null) return;
        if (enabled)
        {
            var exe = GetCurrentExePath();
            key.SetValue(RunValueName, $"\"{exe}\" --minimized", RegistryValueKind.String);
        }
        else
        {
            key.DeleteValue(RunValueName, throwOnMissingValue: false);
        }
    }

    public static void RegisterBmProtocolScheme()
    {
        var exe = GetCurrentExePath();
        using var root = Registry.CurrentUser.CreateSubKey(ProtocolKeyPath, writable: true);
        if (root == null) return;
        root.SetValue("", "URL:Better Me Pairing Protocol");
        root.SetValue("URL Protocol", "");
        using var iconKey = root.CreateSubKey("DefaultIcon", writable: true);
        iconKey?.SetValue("", $"\"{exe}\",0");
        using var cmdKey = root.CreateSubKey(@"shell\open\command", writable: true);
        cmdKey?.SetValue("", $"\"{exe}\" \"%1\"");
    }

    public static Drawing.Icon CreateTrayIcon(bool online, bool hasAlert)
    {
        using var bmp = new Drawing.Bitmap(32, 32);
        using var g = Drawing.Graphics.FromImage(bmp);
        g.SmoothingMode = Drawing.Drawing2D.SmoothingMode.AntiAlias;
        g.Clear(Drawing.Color.Transparent);

        var bgStart = hasAlert
            ? Drawing.Color.FromArgb(220, 68, 68)
            : (online ? Drawing.Color.FromArgb(37, 99, 235) : Drawing.Color.FromArgb(71, 85, 105));
        var bgEnd = hasAlert
            ? Drawing.Color.FromArgb(185, 28, 28)
            : (online ? Drawing.Color.FromArgb(59, 130, 246) : Drawing.Color.FromArgb(100, 116, 139));

        using var brush = new Drawing.Drawing2D.LinearGradientBrush(
            new Drawing.Rectangle(0, 0, 32, 32),
            bgStart,
            bgEnd,
            45f
        );
        g.FillEllipse(brush, 2, 2, 28, 28);

        using var pen = new Drawing.Pen(Drawing.Color.FromArgb(180, 255, 255, 255), 1.5f);
        g.DrawEllipse(pen, 2, 2, 28, 28);

        using var font = new Drawing.Font("Segoe UI", 12f, Drawing.FontStyle.Bold, Drawing.GraphicsUnit.Pixel);
        using var textBrush = new Drawing.SolidBrush(Drawing.Color.White);
        var sf = new Drawing.StringFormat
        {
            Alignment = Drawing.StringAlignment.Center,
            LineAlignment = Drawing.StringAlignment.Center
        };
        g.DrawString("B", font, textBrush, new Drawing.RectangleF(1, 2, 30, 28), sf);

        var hIcon = bmp.GetHicon();
        try
        {
            using var temp = Drawing.Icon.FromHandle(hIcon);
            return (Drawing.Icon)temp.Clone();
        }
        finally
        {
            DestroyIcon(hIcon);
        }
    }
}
