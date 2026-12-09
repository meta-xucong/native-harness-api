using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Threading.Tasks;
using System.Windows.Forms;

[assembly: System.Runtime.Versioning.TargetFramework(".NETFramework,Version=v4.8")]

namespace NativeDesktop
{
    internal static class Program
    {
        [STAThread]
        private static void Main()
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            try
            {
                var settings = Settings.Load(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "native-desktop.json"));
                using (var app = new Dashboard(settings))
                    Application.Run(app);
            }
            catch (Exception)
            {
                MessageBox.Show("无法打开状态窗口。请检查 native-desktop.json 中的本机控制台配置。",
                    "Native Harness", MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
        }
    }

    internal sealed partial class Dashboard : Form
    {
        private readonly Settings settings;
        private readonly ConsoleApi api;
        private readonly Account404Api account404;
        private readonly Action<Uri> openBrowser;
        private readonly Label status, slots, pending, details, models, updated, recordSource;
        private readonly Button primary, refresh, more;
        private readonly NotifyIcon tray;
        private readonly Icon appIcon, trayIcon;
        private readonly Bitmap brandLogo;
        private readonly Timer clock;
        private readonly TableLayoutPanel footer;
        private readonly ToolTip hints = new ToolTip();
        private NodeStatus node;
        private DateTime lastHistory, lastStatus;
        private Func<Task> primaryAction;
        private string launchNote;
        private bool refreshing, changing, starting, loginOpen, exiting, disposed, needsLogin;

        public Dashboard(Settings settings, Action<Uri> openBrowser = null, Action<string> copyText = null,
            Account404Api accountClient = null)
        {
            this.settings = settings;
            this.openBrowser = openBrowser ?? delegate(Uri address) {
                Process.Start(new ProcessStartInfo(address.AbsoluteUri) { UseShellExecute = true });
            };
            this.copyText = copyText ?? new Action<string>(Clipboard.SetText);
            api = new ConsoleApi(settings.Address);
            account404 = accountClient ?? new Account404Api();
            Text = "Native Harness";
            appIcon = LoadIcon(SystemInformation.IconSize);
            Icon = appIcon;
            using (var artwork = LoadIcon(new Size(64, 64))) brandLogo = artwork.ToBitmap();
            StartPosition = FormStartPosition.CenterScreen;
            ClientSize = new Size(980, 670);
            MinimumSize = new Size(740, 567);
            Font = new Font("Microsoft YaHei UI", 10);
            ForeColor = Theme.Ink;
            BackColor = Theme.Surface;
            DoubleBuffered = true;

            var layout = new TableLayoutPanel {
                Dock = DockStyle.Fill, Padding = new Padding(28, 19, 28, 10),
                ColumnCount = 1, RowCount = 4, BackColor = Color.Transparent
            };
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            foreach (int height in new[] { 74, 45 })
                layout.RowStyles.Add(new RowStyle(SizeType.Absolute, height));
            layout.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            Controls.Add(layout);

            var heading = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1, BackColor = Color.Transparent, Margin = Padding.Empty };
            heading.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            heading.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 362));
            var brand = new TableLayoutPanel { Dock = DockStyle.Fill, RowCount = 1, ColumnCount = 2, Margin = Padding.Empty, BackColor = Color.Transparent };
            brand.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 58));
            brand.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            brand.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            var mark = new PictureBox { Name = "app-logo", Image = brandLogo, Anchor = AnchorStyles.Top | AnchorStyles.Left,
                Size = new Size(46, 46), Margin = new Padding(0, 10, 0, 0), SizeMode = PictureBoxSizeMode.Zoom,
                BackColor = Color.Transparent };
            var wordmark = new TableLayoutPanel { Dock = DockStyle.Fill, RowCount = 2, ColumnCount = 1,
                Margin = Padding.Empty, BackColor = Color.Transparent };
            wordmark.RowStyles.Add(new RowStyle(SizeType.Absolute, 43));
            wordmark.Controls.Add(Theme.Label("Native Harness", 23, true), 0, 0);
            wordmark.Controls.Add(Theme.Label("本机文本节点", 10, quiet: true), 0, 1);
            brand.Controls.Add(mark, 0, 0);
            brand.Controls.Add(wordmark, 1, 0);
            heading.Controls.Add(brand, 0, 0);

            var bar = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.RightToLeft,
                WrapContents = false, BackColor = Color.Transparent, Padding = new Padding(0, 11, 0, 0) };
            more = Theme.Button("更多");
            more.Name = "more";
            more.Size = new Size(69, 34);
            var menu = new ContextMenuStrip();
            menu.Items.Add("输入本机口令", null, async delegate { await ChangeLogin(); });
            menu.Items.Add("打开网页控制台", null, delegate { OpenWeb(); });
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add("收起到托盘", null, delegate { Hide(); });
            more.ContextMenuStrip = menu;
            more.Click += delegate { menu.Show(more, new Point(0, more.Height)); };
            refresh = Theme.Button("刷新状态");
            refresh.Name = "refresh";
            refresh.Size = new Size(100, 34);
            refresh.Click += async delegate { await RefreshStatus(true); };
            accountButton = Theme.Button("登录 404token");
            accountButton.Name = "account-404";
            accountButton.Size = new Size(148, 34);
            accountButton.Click += async delegate { await Open404Account(); };
            bar.Controls.AddRange(new Control[] { more, refresh, accountButton });
            heading.Controls.Add(bar, 1, 0);
            layout.Controls.Add(heading, 0, 0);
            layout.Controls.Add(Navigation(), 0, 1);
            var overview = Column(139, 102, 45, -1);

            primary = Theme.Button("正在读取…", true);
            primary.Name = "primary";
            primary.Dock = DockStyle.Fill;
            primary.Margin = new Padding(9, 31, 0, 31);
            primary.Enabled = false;
            primary.Click += async delegate {
                if (primaryAction != null) await primaryAction();
            };
            var hero = new Theme.SurfacePanel { Dock = DockStyle.Fill, Margin = new Padding(0, 0, 0, 12),
                Padding = new Padding(19, 13, 20, 13) };
            var heroLayout = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1, BackColor = Color.Transparent };
            heroLayout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            heroLayout.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 169));
            var heroCopy = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = 3, BackColor = Color.Transparent, Margin = Padding.Empty };
            heroCopy.RowStyles.Add(new RowStyle(SizeType.Absolute, 23));
            heroCopy.RowStyles.Add(new RowStyle(SizeType.Absolute, 44));
            heroCopy.Controls.Add(Theme.Label("节点状态", 10, quiet: true), 0, 0);
            status = Theme.Label("正在读取", 24, true);
            status.Name = "node-status";
            heroCopy.Controls.Add(status, 0, 1);
            details = Theme.Label("正在连接本机控制台。", 10, quiet: true);
            details.Name = "status-detail";
            heroCopy.Controls.Add(details, 0, 2);
            heroLayout.Controls.Add(heroCopy, 0, 0);
            heroLayout.Controls.Add(primary, 1, 0);
            hero.Controls.Add(heroLayout);
            overview.Controls.Add(hero, 0, 0);

            var meters = new TableLayoutPanel {
                Dock = DockStyle.Fill, BackColor = Color.Transparent, ColumnCount = 3, RowCount = 1, Margin = new Padding(0, 0, 0, 12),
            };
            foreach (float percent in new[] { 24f, 24f, 52f })
                meters.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, percent));
            meters.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            meters.Controls.Add(Card("空闲执行槽", out slots, 21, new Padding(0, 0, 10, 0)), 0, 0);
            slots.Name = "free-slots";
            meters.Controls.Add(Card("待确认任务", out pending, 21, new Padding(0, 0, 10, 0)), 1, 0);
            meters.Controls.Add(Card("已配置模型", out models, 11, Padding.Empty), 2, 0);
            overview.Controls.Add(meters, 0, 1);
            overview.Controls.Add(WorkBuddySummary(), 0, 2);
            overview.Controls.Add(Activity(), 0, 3);
            var body = new Panel { Dock = DockStyle.Fill, Margin = Padding.Empty, BackColor = Color.Transparent };
            pages.Add("overview", overview);
            pages.Add("workbuddy", WorkBuddyPage());
            pages.Add("history", HistoryPage());
            pages.Add("account", AccountUsagePage());
            pages.Add("diagnostics", DiagnosticsPage());
            foreach (var page in pages.Values) body.Controls.Add(page);
            SelectPage("overview");
            RenderAccount();
            layout.Controls.Add(body, 0, 2);

            footer = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Color.Transparent, ColumnCount = 2,
                Margin = Padding.Empty, MinimumSize = new Size(0, 32) };
            footer.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 53));
            footer.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 47));
            updated = Theme.Label("等待状态", 10, quiet: true);
            updated.Name = "updated";
            recordSource = Theme.Label("Token 用量未知", 10, quiet: true);
            recordSource.Name = "record-source";
            updated.TextAlign = ContentAlignment.MiddleLeft;
            recordSource.TextAlign = ContentAlignment.MiddleRight;
            footer.Controls.Add(updated, 0, 0);
            footer.Controls.Add(recordSource, 1, 0);
            layout.Controls.Add(footer, 0, 3);
            AutoScaleDimensions = new SizeF(96F, 96F);
            AutoScaleMode = AutoScaleMode.Dpi;

            var trayMenu = new ContextMenuStrip();
            trayMenu.Items.Add("打开 Native Harness", null, delegate { RestoreWindow(); });
            trayMenu.Items.Add("刷新状态", null, async delegate { await RefreshStatus(true); });
            trayMenu.Items.Add(new ToolStripSeparator());
            trayMenu.Items.Add("退出 Native Harness", null, delegate {
                exiting = true;
                BeginInvoke(new Action(Close));
            });
            trayIcon = LoadIcon(SystemInformation.SmallIconSize);
            tray = new NotifyIcon { Icon = trayIcon, Text = "Native Harness", Visible = true, ContextMenuStrip = trayMenu };
            tray.DoubleClick += delegate { RestoreWindow(); };
            FormClosing += delegate(object sender, FormClosingEventArgs args) {
                if (exiting || args.CloseReason != CloseReason.UserClosing) return;
                args.Cancel = true;
                Hide();
            };
            clock = new Timer { Interval = 4000 };
            clock.Tick += async delegate {
                if (account404.Profile == null && accountButton.Text != "登录 404token")
                {
                    RenderAccount();
                }
                await RefreshStatus(false);
            };
            FormClosed += delegate { clock.Stop(); tray.Visible = false; };
            Shown += async delegate {
                LoadSavedLogin();
                clock.Start();
                await RefreshStatus(true);
            };
        }

        private static Icon LoadIcon(Size size)
        {
            using (var stream = typeof(Dashboard).Assembly.GetManifestResourceStream("NativeDesktop.AppIcon"))
                return new Icon(stream, size.Width, size.Height);
        }

        protected override void OnPaintBackground(PaintEventArgs args)
        {
            if (ClientSize.Width > 0 && ClientSize.Height > 0)
                Theme.PaintBackground(args.Graphics, ClientRectangle);
        }

        private static Control Card(string caption, out Label value, int valueSize, Padding margin)
        {
            var card = new Theme.SurfacePanel { Dock = DockStyle.Fill, Padding = new Padding(13, 12, 13, 11), Margin = margin };
            var content = new TableLayoutPanel { Dock = DockStyle.Fill, RowCount = 2, ColumnCount = 1, Margin = Padding.Empty, BackColor = Color.Transparent };
            content.RowStyles.Add(new RowStyle(SizeType.Absolute, 23));
            content.Controls.Add(Theme.Label(caption, 9, quiet: true), 0, 0);
            value = Theme.Label("—", valueSize, true);
            value.TextAlign = ContentAlignment.MiddleLeft;
            content.Controls.Add(value, 0, 1);
            card.Controls.Add(content);
            return card;
        }

        private void SetPrimary(string text, Func<Task> action)
        {
            primaryAction = action;
            primary.Text = text;
            primary.Enabled = action != null && !changing && !refreshing && !starting;
        }

        private void RestoreWindow()
        {
            Show();
            WindowState = FormWindowState.Normal;
            Activate();
        }

        private void OpenWeb()
        {
            try { openBrowser(settings.Address); }
            catch (Exception) { updated.Text = "无法打开默认浏览器。"; }
        }

        private void LoadSavedLogin()
        {
            try
            {
                string saved = settings.ReadSavedLogin();
                if (!String.IsNullOrEmpty(saved)) api.Login = saved;
            }
            catch (Exception) { updated.Text = "无法读取保存的本机口令。"; }
        }

        private async Task ChangeLogin()
        {
            if (loginOpen || refreshing || changing || starting) return;
            loginOpen = true;
            try
            {
                using (var dialog = new Form { Text = "连接本机控制台", ClientSize = new Size(394, 167),
                    FormBorderStyle = FormBorderStyle.FixedDialog, StartPosition = FormStartPosition.CenterParent,
                    BackColor = Theme.Surface, MinimizeBox = false, MaximizeBox = false, Font = Font, ShowInTaskbar = false })
                {
                    var fields = Column(31, 41, -1);
                    fields.Padding = new Padding(18, 16, 18, 10);
                    var blurb = Theme.Label("输入 Native Harness 的本机控制台口令。", 10, quiet: true);
                    var input = new TextBox { UseSystemPasswordChar = true, Dock = DockStyle.Top,
                        AccessibleName = "本机控制台口令", TabIndex = 0 };
                    var cancel = Theme.Button("取消");
                    cancel.Size = new Size(77, 34);
                    cancel.DialogResult = DialogResult.Cancel;
                    cancel.TabIndex = 2;
                    var accept = Theme.Button("连接", true);
                    accept.Size = new Size(81, 34);
                    accept.DialogResult = DialogResult.OK;
                    accept.TabIndex = 1;
                    accept.Enabled = false;
                    input.TextChanged += delegate { accept.Enabled = !String.IsNullOrWhiteSpace(input.Text); };
                    var actions = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.RightToLeft, WrapContents = false };
                    actions.Controls.Add(accept);
                    actions.Controls.Add(cancel);
                    fields.Controls.Add(blurb, 0, 0);
                    fields.Controls.Add(input, 0, 1);
                    fields.Controls.Add(actions, 0, 2);
                    dialog.Controls.Add(fields);
                    dialog.AcceptButton = accept;
                    dialog.CancelButton = cancel;
                    dialog.ActiveControl = input;
                    dialog.AutoScaleDimensions = new SizeF(96F, 96F);
                    dialog.AutoScaleMode = AutoScaleMode.Dpi;
                    if (dialog.ShowDialog(this) != DialogResult.OK) return;
                    api.Login = input.Text.Trim();
                }
            }
            finally { loginOpen = false; }
            await RefreshStatus(true);
        }

        private async Task StartService()
        {
            if (starting || changing || loginOpen || exiting) return;
            starting = true;
            primary.Enabled = false;
            primary.Text = "正在启动…";
            launchNote = null;
            details.Text = "正在启动本机进程并等待管理接口响应。";
            try
            {
                await RunManagementScript(settings.StartScript, "start");
                if (IsDisposed) return;
                LoadSavedLogin();
                launchNote = await WaitForManagement();
            }
            catch (FileNotFoundException) { launchNote = "管理服务启动失败，找不到配置的启动脚本。"; }
            catch (System.ComponentModel.Win32Exception error)
            {
                launchNote = "管理服务启动失败，系统 PowerShell 无法启动（" + error.NativeErrorCode + "）。";
            }
            catch (ManagementScriptException error) { launchNote = "管理服务启动脚本退出异常（代码 " + error.ExitCode + "）。"; }
            catch (Exception) { launchNote = "管理服务启动失败，请检查本机启动配置。"; }
            finally
            {
                starting = false;
            }
            while (refreshing && !IsDisposed && !exiting) await Task.Delay(50);
            if (IsDisposed || exiting) return;
            await RefreshStatus(true);
            if (!IsDisposed) updated.Text = launchNote;
        }

        private async Task<string> WaitForManagement()
        {
            var deadline = Stopwatch.StartNew();
            while (!IsDisposed && !exiting && deadline.Elapsed < TimeSpan.FromSeconds(10))
            {
                try
                {
                    await api.Status();
                    return "管理服务已连接。";
                }
                catch (UnauthorizedAccessException) { return "管理服务已响应，请输入本机口令。"; }
                catch (Exception) { }
                await Task.Delay(350);
            }
            return "启动脚本已退出，管理接口尚未响应。请刷新或查看启动日志。";
        }

        private sealed class ManagementScriptException : Exception
        {
            public int ExitCode { get; private set; }
            public ManagementScriptException(int exitCode) { ExitCode = exitCode; }
        }

        private static async Task RunManagementScript(string script, string action)
        {
            string path = Path.GetFullPath(script);
            if (!File.Exists(path)) throw new FileNotFoundException();
            string shell = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe");
            var launch = new ProcessStartInfo(shell,
                "-NoProfile -NonInteractive -File \"" + path + "\" " + action) {
                UseShellExecute = false, CreateNoWindow = true, WorkingDirectory = Path.GetDirectoryName(path)
            };
            // Use the selected engine's module paths even when the window was opened from PowerShell 7.
            launch.EnvironmentVariables.Remove("PSModulePath");
            using (var process = Process.Start(launch))
            {
                await Task.Run(delegate { process.WaitForExit(); });
                if (process.ExitCode != 0) throw new ManagementScriptException(process.ExitCode);
            }
        }

        private async Task StopService()
        {
            if (node == null || !node.CanControl || !node.SafeToStop || starting || refreshing || changing) return;
            starting = true;
            stopService.Enabled = false;
            primary.Enabled = false;
            string id = node.Id;
            string message;
            try
            {
                var confirmed = await api.Status();
                if (confirmed.Id != id || !confirmed.CanControl || !confirmed.SafeToStop)
                    message = "待任务收尾确认后，才能停止管理服务。";
                else
                {
                    await RunManagementScript(settings.StopScript, "stop");
                    message = "本机管理服务已停止。";
                }
            }
            catch (Exception) { message = "停止结果待确认，请查看最新状态。"; }
            finally { starting = false; }
            if (IsDisposed) return;
            await RefreshStatus(true);
            if (!IsDisposed) updated.Text = message;
        }

        internal async Task RefreshStatus(bool includeHistory)
        {
            if (refreshing || changing || exiting || loginOpen || starting) return;
            refreshing = true;
            refresh.Enabled = false;
            // When the service is down, keep its startup action usable during connection checks.
            if (node != null || needsLogin || String.IsNullOrEmpty(settings.StartScript)) primary.Enabled = false;
            try
            {
                var previous = node;
                var statusRequest = api.Status();
                await RefreshWorkBuddyAccount(includeHistory);
                var snapshot = await statusRequest;
                if (IsDisposed || starting) return;
                node = snapshot;
                RenderNode(node);
                RenderWorkBuddyAccount();
                lastStatus = DateTime.Now;
                updated.Text = "更新于 " + lastStatus.ToString("HH:mm:ss");
                if (includeHistory || previous == null || previous.Fresh != node.Fresh ||
                    DateTime.UtcNow - lastHistory > TimeSpan.FromSeconds(20))
                {
                    lastHistory = DateTime.UtcNow;
                    try
                    {
                        var history = await api.History(node);
                        if (!IsDisposed) RenderHistory(history);
                    }
                    catch (Exception) { if (!IsDisposed) StaleHistory(); }
                }
            }
            catch (UnauthorizedAccessException)
            {
                if (!IsDisposed && !starting) Unavailable(true);
            }
            catch (Exception)
            {
                if (!IsDisposed && !starting) Unavailable(false);
            }
            finally
            {
                refreshing = false;
                if (!IsDisposed)
                {
                    refresh.Enabled = !starting;
                    primary.Enabled = primaryAction != null && !starting;
                    RenderWorkBuddyAccount();
                    UpdateDiagnostics(needsLogin);
                }
            }
        }

        private void RenderNode(NodeStatus value)
        {
            status.Text = value.Label;
            needsLogin = false;
            status.ForeColor = value.Label == "可接单" ? Theme.Green :
                value.Label == "连接中断" || value.Label == "任务待确认" || value.Label == "正在暂停" ||
                value.Label == "心跳超时" ? Theme.Amber : Theme.Ink;
            details.Text = value.Description;
            slots.Text = value.Slots.HasValue && value.Active.HasValue
                ? Math.Max(0, value.Slots.Value - value.Active.Value) + " / " + value.Slots : "—";
            pending.Text = value.Pending.HasValue ? value.Pending.ToString() : "—";
            models.Text = value.Models.Length == 0 ? "—" : String.Join("  ·  ", Array.ConvertAll(value.Models, ModelLabel));
            hints.SetToolTip(models, models.Text);
            UpdateCurrentTask(value);
            string action = value.Paused ? (value.Label == "正在暂停" ? "恢复接单" : "开始接单") : "暂停接单";
            SetPrimary(action, value.CanControl ? (Func<Task>)Toggle : null);
            tray.Text = "Native Harness · " + value.Label;
        }

        private void Unavailable(bool authorizationRequired)
        {
            node = null;
            needsLogin = authorizationRequired;
            status.Text = authorizationRequired ? "等待登录" : "本机未连接";
            status.ForeColor = Theme.Amber;
            slots.Text = pending.Text = models.Text = "—";
            currentTask.Text = authorizationRequired ? "登录后显示当前任务。" : "等待本机服务连接。";
            hints.SetToolTip(models, null);
            if (authorizationRequired)
            {
                api.Login = null;
                details.Text = "输入本机控制台口令后可查看节点。";
                lastHistoryData = null;
                historyStale = false;
                historySummary.Text = "登录后显示记录";
                recentCalls.Text = "登录后显示最近调用";
                records.Items.Clear();
                ShowEmptyHistory("登录后显示最近调用");
                recordSource.Text = "Token 用量未知";
                updated.Text = "本机管理服务已响应";
                SetPrimary("输入本机口令", ChangeLogin);
            }
            else
            {
                bool hasStarter = !String.IsNullOrEmpty(settings.StartScript);
                details.Text = launchNote ?? (hasStarter ? "启动管理服务，查看本机节点是否可接单。" : "请确认本机 Native 控制台已启动。");
                StaleHistory();
                updated.Text = lastStatus == DateTime.MinValue ? "等待本机管理服务" : "上次更新 " + lastStatus.ToString("HH:mm:ss");
                SetPrimary(hasStarter ? "启动管理服务" : "重试连接", hasStarter ? (Func<Task>)StartService : delegate { return RefreshStatus(true); });
            }
            tray.Text = "Native Harness · " + status.Text;
        }

        private void StaleHistory()
        {
            historyStale = true;
            if (records.Items.Count == 0)
            {
                ShowEmptyHistory("暂时无法读取调用记录");
                recentCalls.Text = "暂时无法读取调用记录";
                recordSource.Text = "Token 用量未知";
            }
            else
            {
                recordSource.Text = "上次读取 · " + records.Items.Count + " 条 · Token 用量未知";
            }
        }

        private async Task Toggle()
        {
            if (node == null || !node.CanControl || refreshing || changing) return;
            changing = true;
            primary.Enabled = false;
            primary.Text = "正在提交…";
            string message;
            try
            {
                await api.Toggle(node);
                message = node.Paused ? "已发出开始接单指令。" : "已发出暂停指令，已有任务会继续完成。";
            }
            catch (InvalidOperationException) { message = "状态已变化，请查看当前状态。"; }
            catch (Exception) { message = "指令结果待确认，请先查看当前状态。"; }
            finally { changing = false; }
            if (IsDisposed) return;
            await RefreshStatus(true);
            if (!IsDisposed) updated.Text = message;
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing && !disposed)
            {
                disposed = true;
                if (clock != null) clock.Dispose();
                if (receiptClock != null) receiptClock.Dispose();
                if (tray != null)
                {
                    var trayMenu = tray.ContextMenuStrip;
                    tray.Dispose();
                    if (trayMenu != null) trayMenu.Dispose();
                }
                if (more != null && more.ContextMenuStrip != null) more.ContextMenuStrip.Dispose();
                if (brandLogo != null) brandLogo.Dispose();
                if (trayIcon != null) trayIcon.Dispose();
                if (appIcon != null) appIcon.Dispose();
                hints.Dispose();
                api.Dispose();
                account404.Dispose();
            }
            base.Dispose(disposing);
        }
    }
}
