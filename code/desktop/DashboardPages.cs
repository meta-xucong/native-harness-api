using System;
using System.Collections.Generic;
using System.Drawing;
using System.Linq;
using System.Windows.Forms;

namespace NativeDesktop
{
    internal sealed partial class Dashboard
    {
        private readonly Dictionary<string, Control> pages = new Dictionary<string, Control>();
        private readonly Dictionary<string, Button> navigation = new Dictionary<string, Button>();
        private readonly Action<string> copyText;
        private Label currentTask, recentCalls, historySummary, emptyHistory, diagnosticBody;
        private ListView records;
        private ComboBox modelFilter, outcomeFilter;
        private TextBox search;
        private Button copyTask, stopService;
        private Dictionary<string, object> lastHistoryData;
        private bool loadingFilters, historyStale;

        private static TableLayoutPanel Column(params int[] rows)
        {
            var layout = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = rows.Length,
                BackColor = Color.Transparent, Margin = Padding.Empty };
            layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            foreach (int value in rows)
                layout.RowStyles.Add(value < 0 ? new RowStyle(SizeType.Percent, 100) : new RowStyle(SizeType.Absolute, value));
            return layout;
        }

        private void SelectPage(string name)
        {
            foreach (var item in pages) item.Value.Visible = item.Key == name;
            if (footer != null) footer.Visible = name != "account";
            foreach (var item in navigation)
            {
                bool selected = item.Key == name;
                item.Value.BackColor = selected ? Theme.Blue : Theme.Surface;
                item.Value.ForeColor = selected ? SystemColors.HighlightText : Theme.Ink;
                item.Value.FlatAppearance.MouseOverBackColor = selected ? Theme.Blue : Theme.Surface;
                item.Value.FlatAppearance.BorderColor = selected ? Theme.Blue : Color.FromArgb(215, 226, 241);
                item.Value.AccessibleDescription = selected ? "当前页面" : null;
            }
        }

        private Control Navigation()
        {
            var row = new FlowLayoutPanel { Dock = DockStyle.Fill, BackColor = Color.Transparent, Margin = Padding.Empty,
                WrapContents = false };
            foreach (string key in new[] { "overview", "workbuddy", "history", "account", "diagnostics" })
            {
                string text = key == "overview" ? "节点概览" : key == "workbuddy" ? "WorkBuddy" : key == "history" ? "调用记录"
                    : key == "account" ? "用量与积分" : "连接诊断";
                var button = Theme.Button(text);
                button.Name = "view-" + key;
                button.Size = new Size(112, 33);
                button.Margin = new Padding(0, 1, 8, 6);
                button.Click += async delegate {
                    SelectPage(key);
                    if (key != "account") return;
                    RenderAccount();
                    if (nodeUsage == null) await RefreshNodeUsage(false);
                    else await RefreshRewards();
                };
                navigation.Add(key, button);
                row.Controls.Add(button);
            }
            return row;
        }

        private static Theme.SurfacePanel Section()
        {
            return new Theme.SurfacePanel { Dock = DockStyle.Fill, Padding = new Padding(16, 12, 16, 13), Margin = Padding.Empty };
        }

        private static Control TextSection(string caption, string text, out Label body)
        {
            var surface = Section();
            var column = Column(31, -1);
            column.Controls.Add(Theme.Label(caption, 13, true), 0, 0);
            body = Theme.Label(text, 11, quiet: true);
            body.Padding = new Padding(0, 5, 0, 0);
            column.Controls.Add(body, 0, 1);
            surface.Controls.Add(column);
            return surface;
        }

        private Control Activity()
        {
            var row = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 2, RowCount = 1,
                BackColor = Color.Transparent, Margin = Padding.Empty };
            row.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 50));
            row.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 50));
            var active = TextSection("当前任务", "等待节点状态", out currentTask);
            active.Margin = new Padding(0, 0, 10, 0);
            currentTask.Name = "active-task";
            row.Controls.Add(active, 0, 0);
            var recent = TextSection("最近调用", "等待读取调用记录", out recentCalls);
            recentCalls.Name = "recent-calls";
            row.Controls.Add(recent, 1, 0);
            return row;
        }

        private Control HistoryPage()
        {
            var surface = Section();
            var column = Column(37, 49, 29, -1);
            column.Controls.Add(Theme.Label("调用记录", 15, true), 0, 0);

            var filters = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 4, RowCount = 1,
                Margin = Padding.Empty, BackColor = Color.Transparent };
            foreach (float size in new[] { 29f, 20f, 34f, 17f }) filters.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, size));
            modelFilter = new ComboBox { Name = "model-filter", AccessibleName = "按模型筛选", DropDownStyle = ComboBoxStyle.DropDownList,
                Dock = DockStyle.Top, Margin = new Padding(1, 7, 9, 0) };
            modelFilter.Items.Add("全部模型");
            modelFilter.SelectedIndex = 0;
            outcomeFilter = new ComboBox { Name = "outcome-filter", AccessibleName = "按结果筛选", DropDownStyle = ComboBoxStyle.DropDownList,
                Dock = DockStyle.Top, Margin = new Padding(1, 7, 9, 0) };
            outcomeFilter.Items.AddRange(new object[] { "全部结果", "成功", "失败", "已取消", "待确认" });
            outcomeFilter.SelectedIndex = 0;
            var searchLine = new TableLayoutPanel { ColumnCount = 2, Dock = DockStyle.Top, Margin = new Padding(0, 7, 8, 0),
                Height = 30, BackColor = Color.Transparent };
            searchLine.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 57));
            var searchLabel = Theme.Label("任务号", 10, quiet: true);
            searchLabel.TextAlign = ContentAlignment.MiddleLeft;
            searchLine.Controls.Add(searchLabel, 0, 0);
            search = new TextBox { Name = "task-search", AccessibleName = "搜索任务编号", Dock = DockStyle.Fill, Margin = Padding.Empty };
            searchLine.Controls.Add(search, 1, 0);
            copyTask = Theme.Button("复制编号");
            copyTask.Name = "copy-task";
            copyTask.Height = 34;
            copyTask.Dock = DockStyle.Top;
            copyTask.Enabled = false;
            copyTask.Click += delegate {
                string id = SelectedTaskId();
                if (String.IsNullOrEmpty(id)) return;
                try { copyText(id); updated.Text = "已复制任务编号。"; }
                catch (Exception) { updated.Text = "剪贴板暂不可用。"; }
            };
            filters.Controls.Add(modelFilter, 0, 0);
            filters.Controls.Add(outcomeFilter, 1, 0);
            filters.Controls.Add(searchLine, 2, 0);
            filters.Controls.Add(copyTask, 3, 0);
            column.Controls.Add(filters, 0, 1);
            historySummary = Theme.Label("等待账本记录", 10, quiet: true);
            historySummary.Name = "history-summary";
            column.Controls.Add(historySummary, 0, 2);
            var body = new Panel { Dock = DockStyle.Fill, Margin = Padding.Empty, BackColor = Theme.Surface };
            records = new ListView {
                Dock = DockStyle.Fill, View = View.Details, FullRowSelect = true, MultiSelect = false,
                UseCompatibleStateImageBehavior = false, HideSelection = false, BorderStyle = BorderStyle.None,
                HeaderStyle = ColumnHeaderStyle.Nonclickable, AccessibleName = "调用记录", ShowItemToolTips = true
            };
            foreach (string name in new[] { "时间", "模型", "结果", "耗时", "任务编号" }) records.Columns.Add(name);
            Theme.History(records);
            records.SizeChanged += delegate { FitHistory(); };
            records.SelectedIndexChanged += delegate { copyTask.Enabled = !String.IsNullOrEmpty(SelectedTaskId()); };
            emptyHistory = Theme.Label("等待读取调用记录", 11, quiet: true);
            emptyHistory.Name = "empty-history";
            emptyHistory.TextAlign = ContentAlignment.MiddleCenter;
            emptyHistory.BackColor = Theme.Surface;
            body.Controls.Add(records);
            body.Controls.Add(emptyHistory);
            records.Visible = false;
            modelFilter.SelectedIndexChanged += delegate { ApplyHistory(); };
            outcomeFilter.SelectedIndexChanged += delegate { ApplyHistory(); };
            search.TextChanged += delegate { ApplyHistory(); };
            column.Controls.Add(body, 0, 3);
            surface.Controls.Add(column);
            return surface;
        }

        private string SelectedTaskId()
        {
            return records.SelectedItems.Count == 0 ? null : records.SelectedItems[0].Tag as string;
        }

        private void FitHistory()
        {
            int width = Math.Max(40, records.ClientSize.Width - 2 * SystemInformation.VerticalScrollBarWidth);
            records.BeginUpdate();
            try
            {
                int rest = width;
                int[] proportions = { 23, 28, 12, 12 };
                for (int index = 0; index < proportions.Length; index++)
                {
                    records.Columns[index].Width = width * proportions[index] / 100;
                    rest -= records.Columns[index].Width;
                }
                records.Columns[4].Width = rest;
            }
            finally { records.EndUpdate(); }
        }

        private static string ModelLabel(string model)
        {
            if (model == "workbuddy-deepseek-v4.1-flash" || model == "deepseek-v4.1-flash") return "DeepSeek-V4.1-Flash";
            if (model == "workbuddy-glm-5.3-flash" || model == "glm-5.3-flash") return "GLM-5.3-Flash";
            return model ?? "—";
        }

        private static string Outcome(string value)
        {
            return value == "succeeded" ? "成功" : value == "failed" ? "失败" : value == "cancelled" ? "已取消" : "待确认";
        }

        private static string LocalTime(double? epoch)
        {
            return epoch.HasValue ? new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)
                .AddSeconds(epoch.Value).ToLocalTime().ToString("MM-dd HH:mm:ss") : "—";
        }

        private void RenderHistory(Dictionary<string, object> history)
        {
            lastHistoryData = history;
            historyStale = false;
            var options = Json.Rows(history, "history").Select(item => Json.Text(Json.Object(item), "model"))
                .Concat(node == null ? new string[0] : node.Models)
                .Where(alias => !String.IsNullOrEmpty(alias)).Select(ModelLabel).Distinct().OrderBy(value => value).ToArray();
            string keep = modelFilter.SelectedItem as string;
            loadingFilters = true;
            try
            {
                modelFilter.Items.Clear();
                modelFilter.Items.Add("全部模型");
                modelFilter.Items.AddRange(options);
                modelFilter.SelectedIndex = options.Contains(keep) ? modelFilter.Items.IndexOf(keep) : 0;
            }
            finally { loadingFilters = false; }
            recentCalls.Text = Json.Rows(history, "history").Length == 0 ? "暂无调用记录" :
                String.Join(Environment.NewLine, Json.Rows(history, "history").Take(3).Select(item => {
                    var row = Json.Object(item);
                    return ModelLabel(Json.Text(row, "model")) + "  ·  " + Outcome(Json.Text(row, "outcome"));
                }));
            ApplyHistory();
        }

        private void ApplyHistory()
        {
            if (lastHistoryData == null || loadingFilters) return;
            string previous = SelectedTaskId();
            int total = Json.Rows(lastHistoryData, "history").Length;
            bool local = Json.Text(lastHistoryData, "source") == "local_journal";
            records.BeginUpdate();
            try
            {
                records.Items.Clear();
                foreach (object item in Json.Rows(lastHistoryData, "history"))
                {
                    var row = Json.Object(item);
                    string model = ModelLabel(Json.Text(row, "model"));
                    string outcome = Outcome(Json.Text(row, "outcome"));
                    string id = Json.Text(row, "task_id");
                    if ((modelFilter.SelectedIndex > 0 && !String.Equals(model, modelFilter.SelectedItem as string))
                         || (outcomeFilter.SelectedIndex > 0 && !String.Equals(outcome, outcomeFilter.SelectedItem as string))
                         || (!String.IsNullOrWhiteSpace(search.Text) && (id == null || id.IndexOf(search.Text.Trim(), StringComparison.OrdinalIgnoreCase) < 0)))
                        continue;
                    var duration = Json.Epoch(row, "completed_at") - Json.Epoch(row, "started");
                    var record = new ListViewItem(new[] { LocalTime(Json.Epoch(row, "completed_at") ?? Json.Epoch(row, "created")),
                        model, outcome, duration.HasValue && duration.Value >= 0 ? duration.Value.ToString("0.0") + " 秒" : "—", id ?? "—" }) {
                        Tag = id, ToolTipText = id ?? "", UseItemStyleForSubItems = false
                    };
                    record.SubItems[2].ForeColor = outcome == "成功" ? Theme.Green : outcome == "失败" ? Theme.Red : Theme.Muted;
                    records.Items.Add(record);
                    if (previous != null && id == previous) record.Selected = true;
                }
            }
            finally { records.EndUpdate(); }
            if (records.Items.Count == 0) ShowEmptyHistory(total == 0 ? "暂无调用记录" : "没有符合筛选条件的记录");
            else { emptyHistory.Visible = false; records.Visible = true; }
            recordSource.Text = (historyStale ? "上次读取 · " : "") + records.Items.Count + " 条 · " +
                (local ? "本机记录" : "任务账本") + " · Token 用量未知";
            long completed = Json.Rows(lastHistoryData, "counts").Sum(value => Json.Number(Json.Object(value), "count").GetValueOrDefault());
            historySummary.Text = "当前显示 " + records.Items.Count + " / " + total + " 条" +
                (local ? "  ·  本机 journal" : "  ·  最近记录最多 100 条  ·  近 30 天完成 " + completed + " 次");
            copyTask.Enabled = !String.IsNullOrEmpty(SelectedTaskId());
            FitHistory();
        }

        private void ShowEmptyHistory(string message)
        {
            records.Visible = false;
            emptyHistory.Text = message;
            emptyHistory.Visible = true;
        }

        private Control DiagnosticsPage()
        {
            var surface = Section();
            var column = Column(44, -1, 55);
            column.Controls.Add(Theme.Label("连接诊断", 15, true), 0, 0);
            diagnosticBody = Theme.Label("等待本机控制台响应", 11);
            diagnosticBody.Name = "diagnostic-body";
            diagnosticBody.Padding = new Padding(0, 6, 0, 0);
            column.Controls.Add(diagnosticBody, 0, 1);
            var actions = new FlowLayoutPanel { Dock = DockStyle.Fill, BackColor = Color.Transparent };
            var web = Theme.Button("打开网页控制台");
            web.Size = new Size(145, 38);
            web.Click += delegate { OpenWeb(); };
            actions.Controls.Add(web);
            stopService = Theme.Button("停止管理服务");
            stopService.Name = "stop-service";
            stopService.Size = new Size(143, 38);
            stopService.Visible = !String.IsNullOrEmpty(settings.StopScript);
            stopService.Enabled = false;
            stopService.Click += async delegate { await StopService(); };
            actions.Controls.Add(stopService);
            column.Controls.Add(actions, 0, 2);
            surface.Controls.Add(column);
            return surface;
        }

        private void UpdateDiagnostics(bool loginRequired = false)
        {
            string local = node != null ? "已连接" : loginRequired ? "等待本机口令" : "未连接";
            string cloud = node == null ? "待检查" : node.Fresh ? "已同步" : "同步中断";
            diagnosticBody.Text =
                "本机管理     " + local + "   ·   " + settings.Address.AbsoluteUri + Environment.NewLine + Environment.NewLine +
                "云端状态     " + cloud + (node == null ? "" : "   ·   最近同步 " + LocalTime(node.AgentAt)) + Environment.NewLine + Environment.NewLine +
                "节点心跳     " + (node == null ? "—" : LocalTime(node.HeartbeatAt)) + Environment.NewLine + Environment.NewLine +
                "管理版本     " + (node == null ? "—" : node.AgentVersion ?? "—") + Environment.NewLine + Environment.NewLine +
                (String.IsNullOrEmpty(launchNote) ? "" : "最近启动     " + launchNote + Environment.NewLine + Environment.NewLine) +
                (node != null && !String.IsNullOrEmpty(node.DetailCode) ? "状态代码     " + node.DetailCode + Environment.NewLine + Environment.NewLine : "") +
                "停止管理服务前，请暂停接单并等待已有任务完成。";
            stopService.Enabled = node != null && node.CanControl && node.SafeToStop && !changing && !starting && !refreshing;
        }

        private void UpdateCurrentTask(NodeStatus value)
        {
            if (!value.Fresh) currentTask.Text = "连接恢复后可查看当前任务。";
            else if (value.Current.Length == 0)
                currentTask.Text = value.Active == 0 ? "当前没有任务。" : "等待任务详情。";
            else
            {
                var task = Json.Object(value.Current[0]);
                currentTask.Text = (Json.Text(task, "liveness") == "unknown" ? "等待确认结束" : "当前执行") +
                    "  ·  " + ModelLabel(Json.Text(task, "model")) + Environment.NewLine + (Json.Text(task, "task_id") ?? "—");
            }
        }
    }
}
