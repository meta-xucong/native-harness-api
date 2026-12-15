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
        public bool Controls, ActionsAvailable, NodeProfileSelected;
        public string SelectedProfile;
        public object[] Profiles = new object[0];
        public Dictionary<string, object> Operation = new Dictionary<string, object>();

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
                Json.Epoch(value, "expires_at"), Json.Epoch(value, "last_verified_at")) {
                Controls = Json.True(value, "account_controls"),
                ActionsAvailable = Json.True(value, "account_actions_available"),
                NodeProfileSelected = !value.ContainsKey("node_profile_selected") || Json.True(value, "node_profile_selected"),
                SelectedProfile = Json.Text(value, "selected_profile"),
                Profiles = Json.Rows(value, "profiles"),
                Operation = Json.Object(Json.Get(value, "account_operation")),
            };
        }

        public WorkBuddyAccount Disconnected()
        {
            return new WorkBuddyAccount("unavailable", lastVerifiedAt: LastVerifiedAt) { Controls = Controls };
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
                    case "signed_in": return Controls && !NodeProfileSelected
                        ? "此账号已登录，尚未绑定到接单节点。"
                        : "WorkBuddy 已确认本机账号与节点绑定一致。";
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
        private Button workBuddyLogin, workBuddyLogout, workBuddySwitch, workBuddyCancel;
        private string workBuddyOperationId;
        private bool workBuddyChanging;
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
            var page = Column(231, -1);
            var pair = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1,
                BackColor = Color.Transparent, Margin = Padding.Empty };
            pair.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 50));
            pair.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 50));
            pair.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            var actions = new FlowLayoutPanel { Dock = DockStyle.Fill, WrapContents = false,
                BackColor = Color.Transparent, Margin = Padding.Empty, Padding = Padding.Empty };
            workBuddyLogin = AccountButton("登录", "workbuddy-sign-in", 66);
            workBuddyLogout = AccountButton("退出", "workbuddy-sign-out", 66);
            workBuddySwitch = AccountButton("切换账号", "workbuddy-switch-account", 94);
            workBuddyCancel = AccountButton("取消登录", "workbuddy-cancel-sign-in", 94);
            workBuddyLogin.Click += async delegate {
                if (MessageBox.Show(this, "将打开 WorkBuddy 官方认证页面，并为这次登录保留独立的本机账号资料。", "登录 WorkBuddy",
                    MessageBoxButtons.OKCancel, MessageBoxIcon.Information) == DialogResult.OK)
                    await ChangeWorkBuddy("login", null);
            };
            workBuddyLogout.Click += async delegate {
                if (MessageBox.Show(this, "退出当前 WorkBuddy 账号？本机资料与过往任务记录会保留。", "退出 WorkBuddy",
                    MessageBoxButtons.OKCancel, MessageBoxIcon.Question) == DialogResult.OK)
                    await ChangeWorkBuddy("logout", null);
            };
            workBuddySwitch.Click += async delegate {
                string profile = ChooseWorkBuddyProfile();
                if (profile != null) await ChangeWorkBuddy("switch", profile);
            };
            workBuddyCancel.Click += async delegate { await CancelWorkBuddyLogin(); };
            actions.Controls.AddRange(new Control[] { workBuddyLogin, workBuddyLogout, workBuddySwitch, workBuddyCancel });
            var account = WorkBuddySignalCard("WorkBuddy 登录", "正在验证", out workBuddyState,
                out workBuddyDetail, out workBuddyVerified, out accountPulse, actions);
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
            out Label detail, out Label receipt, out ReceiptPulse pulse, Control actions = null)
        {
            var surface = Section();
            surface.Padding = new Padding(20, 15, 16, 14);
            var fields = actions == null ? Column(29, 53, 42, -1) : Column(29, 53, 42, 29, -1);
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
            if (actions != null) fields.Controls.Add(actions, 0, 4);
            surface.Controls.Add(fields);
            return surface;
        }

        private async Task RefreshWorkBuddyAccount(bool refresh)
        {
            try { workBuddyAccount = await api.WorkBuddyStatus(refresh); }
            catch (Exception) { workBuddyAccount = workBuddyAccount.Disconnected(); }
            if (!IsDisposed) RenderWorkBuddyAccount();
        }

        private static Button AccountButton(string text, string name, int width)
        {
            var button = Theme.Button(text);
            button.Name = name;
            button.Width = width;
            button.Height = 32;
            button.Margin = new Padding(0, 2, 5, 0);
            button.Visible = button.Enabled = false;
            return button;
        }

        private string ChooseWorkBuddyProfile()
        {
            using (var dialog = new Form { Text = "切换 WorkBuddy 账号", ClientSize = new Size(365, 116),
                FormBorderStyle = FormBorderStyle.FixedDialog, StartPosition = FormStartPosition.CenterParent,
                MaximizeBox = false, MinimizeBox = false, ShowInTaskbar = false })
            {
                var choices = new ComboBox { Left = 18, Top = 18, Width = 329, DropDownStyle = ComboBoxStyle.DropDownList };
                var ids = new List<string>();
                foreach (object item in workBuddyAccount.Profiles)
                {
                    var profile = Json.Object(item);
                    string id = Json.Text(profile, "id");
                    if (String.IsNullOrEmpty(id) || id == workBuddyAccount.SelectedProfile) continue;
                    ids.Add(id);
                    choices.Items.Add(Json.Text(profile, "name") ?? id);
                }
                if (ids.Count == 0) return null;
                choices.SelectedIndex = 0;
                var ok = Theme.Button("切换");
                ok.SetBounds(264, 64, 83, 32);
                ok.DialogResult = DialogResult.OK;
                dialog.Controls.AddRange(new Control[] { choices, ok });
                dialog.AcceptButton = ok;
                return dialog.ShowDialog(this) == DialogResult.OK ? ids[choices.SelectedIndex] : null;
            }
        }

        private async Task ChangeWorkBuddy(string action, string profile)
        {
            if (workBuddyChanging || !workBuddyAccount.ActionsAvailable) return;
            workBuddyChanging = true;
            RenderWorkBuddyAccount();
            try
            {
                var initial = await api.WorkBuddyAction(new { action = action, profile = profile });
                var operation = Json.Object(Json.Get(initial, "account_operation"));
                workBuddyOperationId = Json.Text(operation, "id");
                if (String.IsNullOrEmpty(workBuddyOperationId)) throw new InvalidOperationException();
                while (!IsDisposed && !exiting)
                {
                    workBuddyAccount = await api.WorkBuddyStatus(false);
                    operation = workBuddyAccount.Operation;
                    if (Json.Text(operation, "id") != workBuddyOperationId) throw new InvalidOperationException();
                    RenderWorkBuddyAccount();
                    string stage = Json.Text(operation, "stage");
                    if (stage == "done" || stage == "cancelled") break;
                    if (stage == "failed" || stage == "cleanup_uncertain")
                    {
                        MessageBox.Show(this, stage == "cleanup_uncertain" ? "进程清理尚未确认。请保留现场。"
                            : "WorkBuddy 未确认操作结果，请刷新状态。", "WorkBuddy 账号", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                        break;
                    }
                    string prompt = Json.Text(operation, "prompt");
                    if (prompt != null)
                    {
                        string message = stage == "confirm_login_intent" ? "现在开始这次 WorkBuddy 官方登录？"
                            : stage == "confirm_url_handoff" ? "请在官方网页完成认证。是否继续等待此次登录？"
                            : stage == "confirm_account_identity" ? "确认使用 WorkBuddy 回读的账号？\n" + Json.Text(operation, "account")
                            : null;
                        bool approve = message != null && MessageBox.Show(this, message, "WorkBuddy 官方登录",
                            MessageBoxButtons.YesNo, MessageBoxIcon.Question) == DialogResult.Yes;
                        bool confirmationChanged = false;
                        try { await api.WorkBuddyAction(new { action = "confirm", id = workBuddyOperationId, prompt = prompt, approve = approve }); }
                        catch (InvalidOperationException) { confirmationChanged = true; }
                        if (confirmationChanged)
                        {
                            var current = (await api.WorkBuddyStatus(false)).Operation;
                            if (Json.Text(current, "id") != workBuddyOperationId || Json.Text(current, "prompt") == prompt)
                                throw new InvalidOperationException();
                        }
                    }
                    await Task.Delay(350);
                }
            }
            catch (Exception)
            {
                if (!IsDisposed) MessageBox.Show(this, "暂时无法确认账号操作。请检查接单是否已暂停、节点是否已离线，再刷新状态。",
                    "WorkBuddy 账号", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            }
            finally
            {
                workBuddyOperationId = null;
                workBuddyChanging = false;
            }
            if (!IsDisposed) await RefreshWorkBuddyAccount(true);
        }

        private async Task CancelWorkBuddyLogin()
        {
            string id = workBuddyOperationId;
            if (id == null) return;
            bool needsRefresh = false;
            try { await api.WorkBuddyAction(new { action = "cancel", id = id }); }
            catch (Exception) { needsRefresh = true; }
            if (needsRefresh && !IsDisposed) await RefreshWorkBuddyAccount(false);
        }

        private void RenderWorkBuddyAccount()
        {
            string label = workBuddyAccount.Label;
            workBuddySummary.Text = "WorkBuddy · " + label;
            workBuddyState.Text = label;
            workBuddyState.ForeColor = label == "已登录" ? Theme.Green : Theme.Ink;
            workBuddyDetail.Text = workBuddyAccount.Detail;
            bool controls = workBuddyAccount.Controls;
            bool available = controls && workBuddyAccount.ActionsAvailable && !workBuddyChanging;
            workBuddyLogin.Visible = workBuddyLogout.Visible = workBuddySwitch.Visible = controls && !workBuddyChanging;
            workBuddyLogin.Enabled = available;
            workBuddyLogout.Enabled = available && label == "已登录";
            workBuddySwitch.Enabled = available && workBuddyAccount.Profiles.Length > 1;
            workBuddyCancel.Visible = workBuddyCancel.Enabled = workBuddyChanging && workBuddyOperationId != null
                && Json.Text(workBuddyAccount.Operation, "action") == "login";
            if (controls && !available && !workBuddyChanging)
                workBuddyDetail.Text += " 暂停接单并等节点离线后可管理。";
            if (workBuddyChanging) workBuddyDetail.Text = Json.Text(workBuddyAccount.Operation, "stage") == "preparing"
                ? "正在检查 WorkBuddy 运行文件并准备账号操作…"
                : "正在等待 WorkBuddy 确认账号操作…";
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
