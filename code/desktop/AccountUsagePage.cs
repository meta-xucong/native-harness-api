using System;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace NativeDesktop
{
    internal sealed partial class Dashboard
    {
        private readonly Button accountButton;
        private Button accountAction, usageRefresh, withdraw, rewardHistory;
        private Label accountIdentity, accountBalance, usageNotice, usageEmpty, nodeTasks, pendingTokens, estimatedPoints;
        private Label totalPoints, paidPoints, availablePoints, rewardStatus;
        private ComboBox usagePeriod;
        private ListView usageModels;
        private ListViewGroup journalGroup, isolatedGroup;
        private NodeUsageRow[] nodeUsage;
        private bool loadingNodeUsage, balanceUnavailable, journalUnavailable, isolatedUsageUnavailable;
        private bool loadingRewards, withdrawing;
        private RewardSummary rewards;
        private string withdrawalOperation, rewardMessage;

        private Control AccountUsagePage()
        {
            var page = Column(90, 80, -1);
            var identity = Section();
            identity.Margin = new Padding(0, 0, 0, 10);
            var identityRow = Grid(54f, 30f, 16f);
            var identityText = Column(23, -1);
            identityText.Controls.Add(Theme.Label("收款账户 · 404token", 9, quiet: true), 0, 0);
            accountIdentity = Theme.Label("", 16, true);
            accountIdentity.Name = "account-identity";
            identityText.Controls.Add(accountIdentity, 0, 1);
            identityRow.Controls.Add(identityText, 0, 0);
            var balanceText = Column(23, -1);
            balanceText.Controls.Add(Theme.Label("404token 余额", 9, quiet: true), 0, 0);
            accountBalance = Theme.Label("", 16, true);
            accountBalance.Name = "account-balance";
            balanceText.Controls.Add(accountBalance, 0, 1);
            identityRow.Controls.Add(balanceText, 1, 0);
            accountAction = Theme.Button("登录");
            accountAction.Name = "account-action";
            accountAction.Dock = DockStyle.Top;
            accountAction.Height = 32;
            accountAction.Margin = new Padding(0, 12, 0, 0);
            accountAction.Click += async delegate {
                if (account404.Profile == null) await Open404Account();
                else
                {
                    account404.SignOut();
                    balanceUnavailable = false;
                    RenderAccount();
                }
            };
            identityRow.Controls.Add(accountAction, 2, 0);
            identity.Controls.Add(identityRow);
            page.Controls.Add(identity, 0, 0);

            var metrics = Grid(34f, 33f, 33f);
            metrics.Controls.Add(UsageMetric("本机执行任务", out nodeTasks, 9), 0, 0);
            metrics.Controls.Add(UsageMetric("Token 待核对的任务", out pendingTokens, 9), 1, 0);
            metrics.Controls.Add(UsageMetric("预估积分 · 不可提取", out estimatedPoints, 0), 2, 0);
            nodeTasks.Name = "node-usage-tasks";
            pendingTokens.Name = "node-pending-usage";
            estimatedPoints.Name = "node-estimated-points";

            var rewardsRow = Grid(34f, 33f, 33f);
            rewardsRow.Controls.Add(UsageMetric("累计积分", out totalPoints, 9), 0, 0);
            rewardsRow.Controls.Add(UsageMetric("已提取积分", out paidPoints, 9), 1, 0);
            rewardsRow.Controls.Add(UsageMetric("可提取积分", out availablePoints, 0), 2, 0);
            totalPoints.Name = "reward-total";
            paidPoints.Name = "reward-paid";
            availablePoints.Name = "reward-available";
            hints.SetToolTip(availablePoints, "小于 404token 余额精度的零头会继续累计。");
            var cards = new Panel { Dock = DockStyle.Fill, Margin = Padding.Empty };
            metrics.Visible = !settings.RewardsEnabled;
            rewardsRow.Visible = settings.RewardsEnabled;
            cards.Controls.Add(metrics);
            cards.Controls.Add(rewardsRow);
            page.Controls.Add(cards, 0, 1);

            var table = Section();
            var tableColumn = Column(37, 25, settings.RewardsEnabled ? 23 : 0, -1);
            var toolbar = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, Margin = Padding.Empty };
            toolbar.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            toolbar.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 364));
            toolbar.Controls.Add(Theme.Label("本机模型用量", 14, true), 0, 0);
            var filters = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.RightToLeft, WrapContents = false, Margin = Padding.Empty };
            withdraw = Theme.Button("提取到 404token", true);
            withdraw.Name = "withdraw-points";
            withdraw.Size = new Size(139, 30);
            withdraw.Enabled = false;
            withdraw.Click += async delegate { await WithdrawRewards(); };
            usageRefresh = Theme.Button("刷新数据");
            usageRefresh.Name = "account-refresh-usage";
            usageRefresh.Size = new Size(104, 30);
            usageRefresh.Click += async delegate { await RefreshNodeUsage(true); };
            usagePeriod = new ComboBox { Name = "account-usage-period", AccessibleName = "用量日期范围（北京时间）",
                DropDownStyle = ComboBoxStyle.DropDownList, Width = 103, Margin = new Padding(0, 5, 5, 0) };
            usagePeriod.Items.AddRange(new object[] { "今天", "近 7 天", "近 30 天", "全部" });
            usagePeriod.SelectedIndex = 2;
            usagePeriod.SelectedIndexChanged += async delegate { await RefreshNodeUsage(false); };
            filters.Controls.AddRange(new Control[] { withdraw, usageRefresh, usagePeriod });
            toolbar.Controls.Add(filters, 1, 0);
            tableColumn.Controls.Add(toolbar, 0, 0);
            usageNotice = Theme.Label("", 10, quiet: true);
            usageNotice.Name = "account-usage-notice";
            tableColumn.Controls.Add(usageNotice, 0, 1);
            rewardStatus = Theme.Label("", 10, quiet: true);
            rewardStatus.Name = "reward-status";
            var rewardFooter = Grid(85f, 15f);
            rewardFooter.Controls.Add(rewardStatus, 0, 0);
            rewardHistory = Theme.Button("提取记录");
            rewardHistory.Name = "reward-history";
            rewardHistory.Dock = DockStyle.Fill;
            rewardHistory.Click += delegate { ShowRewardHistory(); };
            rewardFooter.Controls.Add(rewardHistory, 1, 0);
            tableColumn.Controls.Add(rewardFooter, 0, 2);
            usageModels = new ListView { Name = "account-models", AccessibleName = "本机 Native Harness 模型用量",
                View = System.Windows.Forms.View.Details, FullRowSelect = true, HideSelection = false, Dock = DockStyle.Fill, Margin = Padding.Empty,
                BorderStyle = BorderStyle.None, UseCompatibleStateImageBehavior = false, HeaderStyle = ColumnHeaderStyle.Nonclickable,
                ShowItemToolTips = true };
            foreach (var heading in new[] { "模型", "任务／成功", "未命中输入", "输出", "缓存读", "缓存写", "预估积分" })
                usageModels.Columns.Add(heading);
            journalGroup = new ListViewGroup("当前节点");
            isolatedGroup = new ListViewGroup("本机隔离验证");
            usageModels.Groups.AddRange(new[] { isolatedGroup, journalGroup });
            usageModels.SizeChanged += delegate { FitAccountModels(); };
            usageModels.VisibleChanged += delegate { if (usageModels.Visible) FitAccountModels(); };
            Theme.History(usageModels);
            var modelBody = new Panel { Dock = DockStyle.Fill, Margin = Padding.Empty };
            usageEmpty = Theme.Label("", 11, quiet: true);
            usageEmpty.Name = "account-usage-empty";
            usageEmpty.TextAlign = ContentAlignment.MiddleCenter;
            modelBody.Controls.Add(usageModels);
            modelBody.Controls.Add(usageEmpty);
            tableColumn.Controls.Add(modelBody, 0, 3);
            table.Controls.Add(tableColumn);
            page.Controls.Add(table, 0, 2);
            return page;
        }

        private static TableLayoutPanel Grid(params float[] widths)
        {
            var grid = new TableLayoutPanel { Dock = DockStyle.Fill, Margin = Padding.Empty, ColumnCount = widths.Length, RowCount = 1 };
            foreach (float width in widths) grid.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, width));
            grid.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            return grid;
        }

        private static Control UsageMetric(string caption, out Label value, int spacing)
        {
            var card = Card(caption, out value, 18, new Padding(0, 0, spacing, 9));
            card.Padding = new Padding(13, 7, 13, 7);
            return card;
        }

        private void FitAccountModels()
        {
            int width = Math.Max(0, usageModels.ClientSize.Width - SystemInformation.VerticalScrollBarWidth);
            int[] weights = { 48, 12, 12, 6, 6, 6, 10 };
            int[] preferred = new int[weights.Length];
            var cellsByRow = (nodeUsage ?? new NodeUsageRow[0]).Select(UsageCells).ToArray();
            for (int i = 0; i < preferred.Length; i++)
            {
                int header = TextRenderer.MeasureText(usageModels.Columns[i].Text, usageModels.Font).Width + 22;
                int cells = 0;
                foreach (var row in cellsByRow)
                    cells = Math.Max(cells, TextRenderer.MeasureText(row[i], usageModels.Font).Width + 22);
                preferred[i] = Math.Max(header, i == 0 ? Math.Min(cells, width / 3) : cells);
            }
            int overflow = preferred.Sum() - width;
            if (overflow > 0)
            {
                // Keep the numeric columns readable and use the full model
                // name in its existing tooltip when the window is narrow.
                int modelHeading = TextRenderer.MeasureText(usageModels.Columns[0].Text, usageModels.Font).Width + 22;
                preferred[0] = Math.Max(modelHeading, preferred[0] - overflow);
            }
            int spare = Math.Max(0, width - preferred.Sum());
            for (int i = 0; i < preferred.Length; i++)
                usageModels.Columns[i].Width = preferred[i] + spare * weights[i] / 100;
        }

        private async Task Open404Account()
        {
            if (account404.Profile == null)
            {
                using (var dialog = new Account404Dialog(account404, closeOnSignIn: true)) dialog.ShowDialog(this);
                if (account404.Profile == null) return;
                balanceUnavailable = false;
            }
            SelectPage("account");
            RenderAccount();
            if (nodeUsage == null) await RefreshNodeUsage(false);
            else await RefreshRewards();
        }

        private void RenderAccount()
        {
            var profile = account404.Profile;
            bool signedIn = profile != null;
            string email = signedIn ? MaskEmail(profile.Email) : "";
            accountButton.Text = signedIn ? "404token 已登录" : "登录 404token";
            hints.SetToolTip(accountButton, signedIn ? email : "在 EXE 内登录 404token");
            accountIdentity.Text = signedIn ? email : "未登录";
            hints.SetToolTip(accountIdentity, email);
            accountBalance.Text = signedIn && profile.Balance.HasValue
                ? "$" + profile.Balance.Value.ToString("0.00######", CultureInfo.InvariantCulture) : "—";
            hints.SetToolTip(accountBalance, signedIn && balanceUnavailable ? "刷新失败，显示上次读取的余额。" : null);
            accountAction.Text = signedIn ? "退出登录" : "登录";
            accountAction.Enabled = !loadingNodeUsage && !loadingRewards && !withdrawing;
            usageRefresh.Enabled = accountAction.Enabled;
            bool configured = !String.IsNullOrWhiteSpace(settings.NodeJournalFile)
                || !String.IsNullOrWhiteSpace(settings.IsolatedUsageFile);
            usagePeriod.Enabled = !loadingNodeUsage && configured;
            long? tasks = nodeUsage == null ? (long?)null : nodeUsage.Sum(row => row.Tasks);
            nodeTasks.Text = Count(tasks);
            pendingTokens.Text = Count(nodeUsage == null ? (long?)null : nodeUsage.Where(row => row.Usage == null).Sum(row => row.Tasks));
            var measured = nodeUsage == null ? null : nodeUsage
                .Where(row => !row.IsIsolated && row.Usage != null && row.Usage.Points.HasValue).ToArray();
            estimatedPoints.Text = measured == null || measured.Length == 0
                ? "—" : EstimatePoints(measured.Sum(row => row.Usage.Points.Value));

            bool hasModels = nodeUsage != null && nodeUsage.Length > 0;
            usageModels.Visible = hasModels;
            usageEmpty.Visible = !hasModels;
            if (loadingNodeUsage) usageEmpty.Text = "正在读取本机执行记录…";
            else if (!configured) usageEmpty.Text = "尚未配置本机用量来源。";
            else if (nodeUsage == null) usageEmpty.Text = "暂时无法读取本机记录，可点「刷新数据」重试。";
            else usageEmpty.Text = "所选时间内没有本机执行记录。";
            usageNotice.Text = (settings.RewardsEnabled ? "预估 " + estimatedPoints.Text + " 积分 · " : "")
                + "预估不可提取 · 北京时间 · 1 积分 = 1 元人民币 · 1 美元 = "
                + NodeUsage.CnyPerUsd.ToString(CultureInfo.InvariantCulture) + " 元";
            if (journalUnavailable) usageNotice.Text += " · 当前节点记录读取失败";
            if (isolatedUsageUnavailable) usageNotice.Text += " · 隔离用量读取失败";
            if (signedIn && balanceUnavailable) usageNotice.Text += " · 余额刷新失败";
            RenderRewards(profile);
        }

        private void RenderRewards(Account404Profile profile)
        {
            if (profile == null || (rewards != null && rewards.AccountId != profile.Id))
            {
                rewards = null;
                withdrawalOperation = rewardMessage = null;
            }
            totalPoints.Text = rewards == null ? "—" : Points(rewards.Total);
            paidPoints.Text = rewards == null ? "—" : Points(rewards.Withdrawn);
            availablePoints.Text = rewards == null ? "—" : Points(rewards.Available);
            bool pending = (rewards != null && rewards.Pending > 0) || withdrawalOperation != null;
            withdraw.Text = withdrawing ? "处理中…" : (pending ? "核对原提取" : "提取到 404token");
            withdraw.Enabled = settings.RewardsEnabled && !withdrawing && !loadingRewards && !loadingNodeUsage
                && rewards != null && (rewards.CanWithdraw || withdrawalOperation != null);
            rewardHistory.Enabled = rewards != null && rewards.Orders.Length > 0;
            if (!settings.RewardsEnabled) rewardStatus.Text = "积分提取暂未开通。";
            else if (profile == null) rewardStatus.Text = "登录 404token 后可查询和提取积分。";
            else if (withdrawing) rewardStatus.Text = "正在核对到账…";
            else if (loadingRewards) rewardStatus.Text = "正在读取积分…";
            else if (rewardMessage != null) rewardStatus.Text = rewardMessage;
            else if (pending) rewardStatus.Text = "有提取待核对，可查询原单到账状态。";
            else if (rewards == null) rewardStatus.Text = "暂未取得积分账本数据。";
            else rewardStatus.Text = "积分按账户累计，日期筛选仅影响下方用量。";
        }

        private async Task RefreshRewards()
        {
            if (!settings.RewardsEnabled || account404.Profile == null || loadingRewards || withdrawing) return;
            loadingRewards = true;
            rewardMessage = null;
            RenderAccount();
            try { rewards = await account404.ReadRewards(); }
            catch (Exception error)
            {
                if (!IsAccountRequestError(error)) throw;
                rewards = null;
                rewardMessage = "暂时无法查询积分，请点击「刷新数据」。";
            }
            finally
            {
                loadingRewards = false;
                if (!IsDisposed) RenderAccount();
            }
        }

        private async Task WithdrawRewards()
        {
            if (!withdraw.Enabled) return;
            var pending = rewards.Orders.FirstOrDefault(order => order.Status == "pending");
            if (pending != null) withdrawalOperation = pending.Id;
            bool checkOnly = withdrawalOperation != null;
            if (!checkOnly && rewards.Pending > 0)
            {
                rewardMessage = "有提取待核对，请刷新数据后查询原单。";
                RenderAccount();
                return;
            }
            withdrawing = true;
            withdrawalOperation = withdrawalOperation ?? Guid.NewGuid().ToString();
            RenderAccount();
            try
            {
                rewards = await account404.ReadRewards(withdrawalOperation, checkOnly);
                withdrawalOperation = rewards.Status == "pending" ? rewards.OrderId ?? withdrawalOperation : null;
                if (rewards.Status == "paid")
                {
                    rewardMessage = "已到账，积分记录已更新。";
                    balanceUnavailable = false;
                    try { await account404.Refresh(); }
                    catch (Exception error)
                    {
                        if (!IsAccountRequestError(error)) throw;
                        balanceUnavailable = true;
                    }
                }
                else if (rewards.Status == "pending")
                    rewardMessage = "到账待核对，可点「核对原提取」查询。";
                else if (rewards.Status == "missing")
                    rewardMessage = "结算账本未找到原提取单。";
                else rewardMessage = "当前没有达到提取精度的积分。";
            }
            catch (Exception error)
            {
                if (!IsAccountRequestError(error)) throw;
                rewardMessage = "暂无到账回执，可点「核对原提取」查询。";
            }
            finally
            {
                withdrawing = false;
                if (!IsDisposed) RenderAccount();
            }
        }

        private void ShowRewardHistory()
        {
            if (rewards == null || rewards.Orders.Length == 0) return;
            using (var dialog = new Form { Text = "提取记录", StartPosition = FormStartPosition.CenterParent,
                ClientSize = new Size(740, 320), Font = Font, Icon = appIcon, ShowInTaskbar = false, MinimizeBox = false })
            {
                var list = new ListView { Dock = DockStyle.Fill, View = System.Windows.Forms.View.Details,
                    FullRowSelect = true, ShowItemToolTips = true, AccessibleName = "最近 20 笔提取记录" };
                list.Columns.Add("单号", 118);
                list.Columns.Add("提交时间（北京时间）", 202);
                list.Columns.Add("积分", 128);
                list.Columns.Add("余额增量", 128);
                list.Columns.Add("状态", 96);
                foreach (var order in rewards.Orders)
                {
                    string time = order.CreatedAt > 0 && order.CreatedAt < 253402272000L
                        ? DateTimeOffset.FromUnixTimeSeconds(order.CreatedAt.Value).ToOffset(TimeSpan.FromHours(8))
                            .ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture) : "—";
                    list.Items.Add(new ListViewItem(new[] { order.Id.Substring(0, 8), time, Points(order.Points),
                        "$" + order.BalanceUsd.ToString("0.00######", CultureInfo.InvariantCulture),
                        order.Status == "paid" ? "已到账" : "待核对" }) { ToolTipText = order.Id });
                }
                Theme.History(list);
                dialog.Controls.Add(list);
                dialog.ShowDialog(this);
            }
        }

        private static bool IsAccountRequestError(Exception error)
        {
            return error is Account404Error || error is IOException || error is HttpRequestException
                || error is InvalidDataException || error is TaskCanceledException || error is OverflowException;
        }

        private static string MaskEmail(string email)
        {
            int at = email.IndexOf('@');
            return at <= 0 ? "已登录" : email.Substring(0, Math.Min(2, at)) + "***" + email.Substring(at);
        }

        private static string Count(long? value)
        {
            return value.HasValue ? value.Value.ToString("N0", CultureInfo.InvariantCulture) : "—";
        }

        private static string Points(decimal value) { return value.ToString("0.###############", CultureInfo.InvariantCulture); }

        private static string EstimatePoints(decimal value) { return value.ToString("0.########", CultureInfo.InvariantCulture); }

        private static string[] UsageCells(NodeUsageRow row)
        {
            string model = row.Model == null
                ? (row.Alias == null ? "模型待确认" : ModelLabel(row.Alias) + "（待确认）") : ModelLabel(row.Model);
            string counts = Count(row.Tasks) + " / " + Count(row.Succeeded);
            var measured = row.Usage;
            return measured == null
                ? new[] { model, counts, "待核对", "—", "—", "—", "待核对" }
                : new[] { model, counts, Count(measured.Input), Count(measured.Output),
                    Count(measured.CacheRead), Count(measured.CacheWrite),
                    measured.Points.HasValue ? EstimatePoints(measured.Points.Value) : "待定价" };
        }

        private async Task RefreshNodeUsage(bool refreshBalance)
        {
            if (loadingNodeUsage) return;
            loadingNodeUsage = true;
            nodeUsage = null;
            journalUnavailable = isolatedUsageUnavailable = false;
            usageModels.Items.Clear();
            RenderAccount();
            try
            {
                int days = new[] { 1, 7, 30, 0 }[usagePeriod.SelectedIndex];
                if (!String.IsNullOrWhiteSpace(settings.NodeJournalFile))
                {
                    try { nodeUsage = await Task.Run(() => NodeUsage.Read(settings.NodeJournalFile, days, settings.UsagePriceFile)); }
                    catch (IOException) { journalUnavailable = true; }
                    catch (DllNotFoundException) { journalUnavailable = true; }
                    catch (EntryPointNotFoundException) { journalUnavailable = true; }
                }
                if (!String.IsNullOrWhiteSpace(settings.IsolatedUsageFile))
                {
                    try
                    {
                        var isolated = await Task.Run(() => NodeUsage.ReadIsolatedEvidence(settings.IsolatedUsageFile, days));
                        nodeUsage = nodeUsage == null ? isolated : nodeUsage.Concat(isolated).ToArray();
                    }
                    catch (IOException) { isolatedUsageUnavailable = true; }
                    catch (UnauthorizedAccessException) { isolatedUsageUnavailable = true; }
                    catch (InvalidDataException) { isolatedUsageUnavailable = true; }
                    catch (ArgumentException) { isolatedUsageUnavailable = true; }
                    catch (InvalidOperationException) { isolatedUsageUnavailable = true; }
                    catch (OverflowException) { isolatedUsageUnavailable = true; }
                }
                if (!IsDisposed && nodeUsage != null)
                {
                    usageModels.BeginUpdate();
                    foreach (var row in nodeUsage)
                    {
                        var item = new ListViewItem(UsageCells(row), row.IsIsolated ? isolatedGroup : journalGroup);
                        item.ToolTipText = row.Model ?? row.Alias ?? "";
                        usageModels.Items.Add(item);
                    }
                    usageModels.EndUpdate();
                    FitAccountModels();
                }
                if (!IsDisposed && refreshBalance && account404.Profile != null)
                {
                    balanceUnavailable = false;
                    try { await account404.Refresh(); }
                    catch (Account404Error) { balanceUnavailable = true; }
                    catch (InvalidDataException) { balanceUnavailable = true; }
                    catch (HttpRequestException) { balanceUnavailable = true; }
                    catch (TaskCanceledException) { balanceUnavailable = true; }
                }
                if (!IsDisposed && (refreshBalance || rewards == null)) await RefreshRewards();
            }
            finally
            {
                loadingNodeUsage = false;
                if (!IsDisposed) RenderAccount();
            }
        }
    }
}
