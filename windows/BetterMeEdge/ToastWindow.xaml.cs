using System;
using System.Collections.Generic;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Threading;

namespace BetterMeEdge;

public partial class ToastWindow : Window
{
    private readonly DispatcherTimer _dismissTimer;
    private bool _isHovered;

    public string ActiveItemId { get; private set; } = "";
    public event Action<string, string>? FeedbackActionSelected;
    public event Action? BodyClicked;

    public ToastWindow()
    {
        InitializeComponent();
        _dismissTimer = new DispatcherTimer();
        _dismissTimer.Tick += (_, _) =>
        {
            if (!_isHovered)
            {
                _dismissTimer.Stop();
                HideToast();
            }
        };
    }

    public void ShowToast(string itemId, string title, string body, IReadOnlyList<string> actions)
    {
        ActiveItemId = itemId;
        TitleText.Text = string.IsNullOrWhiteSpace(title) ? "Better Me" : title;
        BodyText.Text = body ?? "";

        ActionsPanel.Children.Clear();
        if (!string.IsNullOrWhiteSpace(itemId) && actions.Count > 0)
        {
            var labels = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
            {
                ["accept"] = "批准",
                ["done"] = "完成",
                ["defer"] = "稍后",
                ["dismiss"] = "忽略",
            };
            int shown = 0;
            foreach (var act in actions)
            {
                if (shown >= 3) break;
                shown++;
                var btn = new Button
                {
                    Content = labels.TryGetValue(act, out var zh) ? zh : act,
                    Tag = act,
                    Margin = new Thickness(0, 0, 8, 0),
                    Padding = new Thickness(12, 4, 12, 4),
                    FontSize = 12,
                };
                if (act.Equals("accept", StringComparison.OrdinalIgnoreCase))
                {
                    btn.Background = new SolidColorBrush(Color.FromRgb(59, 130, 246));
                    btn.BorderBrush = new SolidColorBrush(Color.FromRgb(37, 99, 235));
                    btn.Foreground = Brushes.White;
                }
                btn.Click += ActionButton_Click;
                ActionsPanel.Children.Add(btn);
            }
            ActionsPanel.Visibility = Visibility.Visible;
        }
        else
        {
            ActionsPanel.Visibility = Visibility.Collapsed;
        }

        UpdateLayout();
        PositionBottomRight();
        Show();
        PositionBottomRight();

        _dismissTimer.Stop();
        _dismissTimer.Interval = TimeSpan.FromSeconds(actions.Count > 0 ? 11 : 7);
        _dismissTimer.Start();
    }

    public void DismissIfMatching(string itemId)
    {
        if (!string.IsNullOrWhiteSpace(itemId) && string.Equals(ActiveItemId, itemId, StringComparison.Ordinal))
        {
            HideToast();
        }
    }

    public void HideToast()
    {
        _dismissTimer.Stop();
        ActiveItemId = "";
        Hide();
    }

    private void PositionBottomRight()
    {
        var area = SystemParameters.WorkArea;
        Left = area.Right - Width - 12;
        var h = ActualHeight > 10 ? ActualHeight : 120;
        Top = area.Bottom - h - 12;
    }

    private void ActionButton_Click(object sender, RoutedEventArgs e)
    {
        if (sender is Button btn && btn.Tag is string action && !string.IsNullOrEmpty(ActiveItemId))
        {
            var id = ActiveItemId;
            HideToast();
            FeedbackActionSelected?.Invoke(id, action);
        }
    }

    private void Body_MouseLeftButtonUp(object sender, MouseButtonEventArgs e)
    {
        HideToast();
        BodyClicked?.Invoke();
    }

    private void CloseButton_Click(object sender, RoutedEventArgs e)
    {
        HideToast();
    }

    private void Window_MouseEnter(object sender, MouseEventArgs e)
    {
        _isHovered = true;
        _dismissTimer.Stop();
    }

    private void Window_MouseLeave(object sender, MouseEventArgs e)
    {
        _isHovered = false;
        _dismissTimer.Interval = TimeSpan.FromSeconds(3.5);
        _dismissTimer.Start();
    }
}
