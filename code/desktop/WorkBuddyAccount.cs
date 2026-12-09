using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace NativeDesktop
{
    internal sealed class WorkBuddyAccount
    {
        private readonly string state;
        private readonly double? observedAt, expiresAt;
        public readonly double? LastVerifiedAt;

        private WorkBuddyAccount(string state, double? observedAt = null, double? expiresAt = null, double? lastVerifiedAt = null)
        {
            this.state = state;
            this.observedAt = observedAt;
            this.expiresAt = expiresAt;
            LastVerifiedAt = lastVerifiedAt;
        }

        public static readonly WorkBuddyAccount Reading = new WorkBuddyAccount("checking");

        public static WorkBuddyAccount FromResponse(Dictionary<string, object> value)
        {
            return new WorkBuddyAccount(Json.Text(value, "status"), Json.Epoch(value, "observed_at"),
                Json.Epoch(value, "expires_at"), Json.Epoch(value, "last_verified_at"));
        }

        public WorkBuddyAccount Disconnected()
        {
            return new WorkBuddyAccount("unavailable", lastVerifiedAt: LastVerifiedAt);
        }

        private string Current
        {
            get
            {
                double now = ReceiptTime.Now;
                if (state == "checking" || state == "unconfigured") return state;
                if (observedAt.HasValue && observedAt.Value <= now && expiresAt.HasValue && expiresAt.Value >= now)
                    return state;
                return "unavailable";
            }
        }

        public string Label
        {
            get
            {
                switch (Current)
                {
                    case "signed_in": return "已登录";
                    case "signed_out": return "未登录";
                    case "different_account": return "账号不匹配";
                    case "checking": return "正在验证";
                    case "unconfigured": return "未配置";
                    default: return "暂无法确认";
                }
            }
        }

        public string Detail
        {
            get
            {
                switch (Current)
                {
                    case "signed_in": return "WorkBuddy 已确认本机账号与节点绑定一致。";
                    case "signed_out": return "WorkBuddy 当前未读到登录账号。";
                    case "different_account": return "WorkBuddy 当前账号与节点绑定不同。";
                    case "checking": return "正在向 WorkBuddy 查询本机账号。";
                    case "unconfigured": return "本机管理服务未配置 WorkBuddy 节点。";
                    default: return "暂未取得有效的 WorkBuddy 实时回读。";
                }
            }
        }

        public double? ConfirmedSample
        {
            get
            {
                string status = Current;
                return status == "signed_in" || status == "signed_out" || status == "different_account" ? observedAt : null;
            }
        }
    }

    internal static class ReceiptTime
    {
        private static readonly DateTime Epoch = new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc);
        public static double Now { get { return (DateTime.UtcNow - Epoch).TotalSeconds; } }

        public static string Relative(double? value)
        {
            if (!value.HasValue) return "—";
            var age = TimeSpan.FromSeconds(Math.Max(0, Now - value.Value));
            if (age.TotalSeconds < 2) return "刚刚";
            if (age.TotalMinutes < 1) return (int)age.TotalSeconds + " 秒前";
            if (age.TotalHours < 1) return (int)age.TotalMinutes + " 分钟前";
            if (age.TotalDays < 1) return (int)age.TotalHours + " 小时前";
            return (int)age.TotalDays + " 天前";
        }

        public static string Clock(double? value, bool full = false)
        {
            return value.HasValue ? Epoch.AddSeconds(value.Value).AddHours(8).ToString(full
                ? "yyyy-MM-dd HH:mm:ss" : "HH:mm:ss") + (full ? "（北京时间）" : "") : "—";
        }
    }

    internal sealed class ReceiptPulse : Control
    {
        private const int Duration = 720;
        private readonly Timer frames = new Timer { Interval = 33 };
        private readonly Stopwatch elapsed = new Stopwatch();
        private double? lastSample;
        private bool live;

        public ReceiptPulse()
        {
            SetStyle(ControlStyles.UserPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.SupportsTransparentBackColor, true);
            BackColor = Color.Transparent;
            Dock = DockStyle.Fill;
            Margin = Padding.Empty;
            TabStop = false;
            frames.Tick += delegate {
                if (elapsed.ElapsedMilliseconds >= Duration || !Visible) StopPulse();
                Invalidate();
            };
        }

        public void Publish(double? sample)
        {
            if (live != sample.HasValue)
            {
                live = sample.HasValue;
                if (!live) StopPulse();
                Invalidate();
            }
            if (!sample.HasValue || (lastSample.HasValue && sample.Value <= lastSample.Value)) return;
            lastSample = sample;
            if (Visible && !SystemInformation.HighContrast && SystemInformation.IsMenuAnimationEnabled)
            {
                elapsed.Restart();
                frames.Start();
                Invalidate();
            }
        }

        private void StopPulse()
        {
            frames.Stop();
            elapsed.Reset();
        }

        protected override void OnPaint(PaintEventArgs args)
        {
            base.OnPaint(args);
            args.Graphics.SmoothingMode = SmoothingMode.AntiAlias;
            float x = ClientSize.Width / 2f, y = ClientSize.Height / 2f;
            float radius = Math.Min(x, y) * .34f;
            var color = live ? Theme.Blue : Theme.Muted;
            if (elapsed.IsRunning)
            {
                float progress = Math.Min(1f, elapsed.ElapsedMilliseconds / (float)Duration);
                float ring = radius * (1.15f + progress);
                using (var pen = new Pen(Color.FromArgb((int)(155 * (1f - progress)), color), 1.5f))
                    args.Graphics.DrawEllipse(pen, x - ring, y - ring, ring * 2, ring * 2);
            }
            using (var brush = new SolidBrush(color))
                args.Graphics.FillEllipse(brush, x - radius, y - radius, radius * 2, radius * 2);
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing) frames.Dispose();
            base.Dispose(disposing);
        }
    }

    internal sealed partial class Dashboard
    {
        private WorkBuddyAccount workBuddyAccount = WorkBuddyAccount.Reading;
        private Button workBuddySummary;
        private Label workBuddyState, workBuddyDetail, workBuddyVerified;
        private Label dispatchState, dispatchDetail, dispatchHeartbeat;
        private ReceiptPulse accountPulse, nodePulse;
        private Timer receiptClock;
        private string lastHeartbeatNode;
        private double? lastHeartbeat;

        private Control WorkBuddySummary()
        {
            workBuddySummary = Theme.Button("WorkBuddy · 正在验证");
            workBuddySummary.Name = "workbuddy-summary";
            workBuddySummary.Dock = DockStyle.Left;
            workBuddySummary.Width = 210;
            workBuddySummary.Margin = new Padding(0, 0, 0, 9);
            workBuddySummary.Click += delegate { SelectPage("workbuddy"); };
            return workBuddySummary;
        }

        private Control WorkBuddyPage()
        {
            var page = Column(184, -1);
            var pair = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1,
                BackColor = Color.Transparent, Margin = Padding.Empty };
            pair.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 50));
            pair.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 50));
            pair.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            var account = WorkBuddySignalCard("WorkBuddy 登录", "正在验证", out workBuddyState,
                out workBuddyDetail, out workBuddyVerified, out accountPulse);
            account.Margin = new Padding(0, 0, 7, 0);
            workBuddyState.Name = "workbuddy-login-state";
            workBuddyDetail.Name = "workbuddy-login-detail";
            workBuddyVerified.Name = "workbuddy-verified-time";
            var dispatch = WorkBuddySignalCard("节点接单", "正在读取", out dispatchState,
                out dispatchDetail, out dispatchHeartbeat, out nodePulse);
            dispatch.Margin = new Padding(7, 0, 0, 0);
            dispatchState.Name = "workbuddy-dispatch-state";
            dispatchHeartbeat.Name = "workbuddy-node-heartbeat";
            pair.Controls.Add(account, 0, 0);
            pair.Controls.Add(dispatch, 1, 0);
            page.Controls.Add(pair, 0, 0);
            receiptClock = new Timer { Interval = 1000 };
            receiptClock.Tick += delegate { RenderWorkBuddyAccount(); };
            page.VisibleChanged += delegate {
                if (disposed) return;
                if (page.Visible) { RenderWorkBuddyAccount(); receiptClock.Start(); }
                else receiptClock.Stop();
            };
            return page;
        }

        private static Control WorkBuddySignalCard(string caption, string initial, out Label state,
            out Label detail, out Label receipt, out ReceiptPulse pulse)
        {
            var surface = Section();
            surface.Padding = new Padding(20, 15, 16, 14);
            var fields = Column(29, 53, 42, -1);
            fields.Controls.Add(Theme.Label(caption, 12, true), 0, 0);
            state = Theme.Label(initial, 22, true);
            detail = Theme.Label("", 10, quiet: true);
            fields.Controls.Add(state, 0, 1);
            fields.Controls.Add(detail, 0, 2);
            var meter = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1,
                BackColor = Color.Transparent, Margin = Padding.Empty };
            meter.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 24));
            meter.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            meter.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            pulse = new ReceiptPulse();
            receipt = Theme.Label("", 10, quiet: true);
            receipt.TextAlign = ContentAlignment.MiddleLeft;
            meter.Controls.Add(pulse, 0, 0);
            meter.Controls.Add(receipt, 1, 0);
            fields.Controls.Add(meter, 0, 3);
            surface.Controls.Add(fields);
            return surface;
        }

        private async Task RefreshWorkBuddyAccount(bool refresh)
        {
            try { workBuddyAccount = await api.WorkBuddyStatus(refresh); }
            catch (Exception) { workBuddyAccount = workBuddyAccount.Disconnected(); }
            if (!IsDisposed) RenderWorkBuddyAccount();
        }

        private void RenderWorkBuddyAccount()
        {
            string label = workBuddyAccount.Label;
            workBuddySummary.Text = "WorkBuddy · " + label;
            workBuddyState.Text = label;
            workBuddyState.ForeColor = label == "已登录" ? Theme.Green : Theme.Ink;
            workBuddyDetail.Text = workBuddyAccount.Detail;
            double? verified = workBuddyAccount.LastVerifiedAt;
            SetReceiptText(workBuddyVerified, "最近验证", verified);
            accountPulse.Publish(workBuddyAccount.ConfirmedSample);

            if (node != null)
            {
                if (lastHeartbeatNode != node.Id) lastHeartbeat = null;
                lastHeartbeatNode = node.Id;
                if (node.HeartbeatAt.HasValue) lastHeartbeat = node.HeartbeatAt;
            }
            string dispatch = node == null ? "节点未连接" : node.Label;
            dispatchState.Text = dispatch;
            dispatchState.ForeColor = dispatch == "可接单" ? Theme.Green :
                dispatch == "正在处理" ? Theme.Blue :
                dispatch == "连接中断" || dispatch == "心跳超时" || dispatch == "需要检查" ? Theme.Amber : Theme.Ink;
            if (dispatch == "可接单" && (label == "未登录" || label == "账号不匹配"))
                dispatchDetail.Text = "调度已就绪，WorkBuddy 执行账号需检查。";
            else
                dispatchDetail.Text = node == null ? "暂时无法读取节点接单状态。" : node.Description;
            bool heartbeatCurrent = node != null && node.Fresh && node.HeartbeatFresh == true;
            SetReceiptText(dispatchHeartbeat, heartbeatCurrent ? "最近心跳" : "上次心跳", lastHeartbeat);
            nodePulse.Publish(heartbeatCurrent ? node.HeartbeatAt : null);
        }

        private void SetReceiptText(Label element, string caption, double? time)
        {
            string full = caption + "  " + ReceiptTime.Clock(time, true);
            if (element.AccessibleDescription != full)
            {
                element.AccessibleDescription = full;
                hints.SetToolTip(element, full);
            }
            element.Text = caption + "  " + ReceiptTime.Clock(time) + (time.HasValue ? "  ·  " + ReceiptTime.Relative(time) : "");
        }
    }
}
