using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Text;
using System.Threading.Tasks;
using System.Web.Script.Serialization;

namespace NativeDesktop
{
    internal sealed class Settings
    {
        public Uri Address;
        public string TokenFile;
        public string StartScript;
        public string StopScript;
        public string NodeJournalFile;
        public string IsolatedUsageFile;
        public string UsagePriceFile;
        public bool RewardsEnabled;

        public static Settings Load(string file)
        {
            var values = File.Exists(file)
                ? Json.Object(new JavaScriptSerializer().DeserializeObject(File.ReadAllText(file)))
                : new Dictionary<string, object>();
            var address = new Uri(Json.Text(values, "console_url") ?? "http://127.0.0.1:8793/");
            if (address.Scheme != "http" || address.Host != "127.0.0.1"
                || address.AbsolutePath != "/" || address.UserInfo.Length != 0
                || address.Query.Length != 0 || address.Fragment.Length != 0)
                throw new ArgumentException("本机控制台地址应为 http://127.0.0.1:端口/。");
            return new Settings {
                Address = address,
                TokenFile = Json.Text(values, "ui_token_file"),
                StartScript = Json.Text(values, "start_script"),
                StopScript = Json.Text(values, "stop_script"),
                NodeJournalFile = Json.Text(values, "node_journal_file"),
                IsolatedUsageFile = ResolvePath(file, Json.Text(values, "isolated_usage_file")),
                UsagePriceFile = ResolvePath(file, Json.Text(values, "usage_price_file")),
                RewardsEnabled = Json.True(values, "rewards_enabled"),
            };
        }

        private static string ResolvePath(string config, string value)
        {
            return String.IsNullOrWhiteSpace(value) || Path.IsPathRooted(value) ? value
                : Path.Combine(Path.GetDirectoryName(Path.GetFullPath(config)), value);
        }

        public string ReadSavedLogin()
        {
            if (String.IsNullOrEmpty(TokenFile) || !File.Exists(TokenFile))
                return null;
            string hex = File.ReadAllText(TokenFile).Trim();
            if (hex.Length == 0 || hex.Length % 2 != 0)
                throw new FormatException();
            var protectedBytes = new byte[hex.Length / 2];
            for (int index = 0; index < protectedBytes.Length; index++)
                protectedBytes[index] = Byte.Parse(hex.Substring(index * 2, 2), NumberStyles.HexNumber);
            byte[] clear = ProtectedData.Unprotect(protectedBytes, null, DataProtectionScope.CurrentUser);
            try { return Encoding.Unicode.GetString(clear); }
            finally { Array.Clear(clear, 0, clear.Length); }
        }
    }

    internal static class Json
    {
        public static Dictionary<string, object> Object(object value)
        {
            return value as Dictionary<string, object> ?? new Dictionary<string, object>();
        }

        public static object Get(Dictionary<string, object> value, string name)
        {
            object item;
            return value.TryGetValue(name, out item) ? item : null;
        }

        public static string Text(Dictionary<string, object> value, string name) { return Get(value, name) as string; }
        public static object[] Rows(Dictionary<string, object> value, string name) { return Get(value, name) as object[] ?? new object[0]; }
        public static bool True(Dictionary<string, object> value, string name) { return System.Object.Equals(Get(value, name), true); }
        public static long? Number(Dictionary<string, object> value, string name)
        {
            object n = Get(value, name);
            if (n is int || n is long) return Convert.ToInt64(n, CultureInfo.InvariantCulture);
            return null;
        }

        public static double? Epoch(Dictionary<string, object> value, string name)
        {
            object item = Get(value, name);
            if (!(item is int || item is long || item is double || item is decimal)) return null;
            double number = Convert.ToDouble(item, CultureInfo.InvariantCulture);
            return number >= 0 && number <= 253402300799L ? (double?)number : null;
        }
    }

    internal sealed class NodeStatus
    {
        public readonly string Id, Label, Description, AgentVersion, AgentState, DetailCode;
        public readonly long? Revision, Pending, Active, Slots;
        public readonly double? AgentAt, HeartbeatAt;
        public readonly bool? HeartbeatFresh;
        public readonly bool Paused, Fresh, CanControl, SafeToStop;
        public readonly string[] Models;
        public readonly object[] Current;

        public NodeStatus(Dictionary<string, object> data)
        {
            var nodes = Json.Rows(data, "nodes");
            if (nodes.Length != 1)
                throw new InvalidDataException();
            var node = Json.Object(nodes[0]);
            var agent = Json.Object(Json.Get(node, "agent"));
            var ledger = Json.Object(Json.Get(node, "ledger"));
            Id = Json.Text(node, "id");
            if (!Json.True(node, "local") || String.IsNullOrEmpty(Id))
                throw new InvalidDataException();
            Revision = Json.Number(node, "local_revision");
            Paused = Json.True(node, "local_paused");
            Pending = Json.Number(agent, "journal_pending");
            AgentVersion = Json.Text(agent, "version");
            AgentState = Json.Text(agent, "state");
            DetailCode = Json.Text(node, "ledger_error") ?? Json.Text(agent, "error");
            AgentAt = Json.Epoch(node, "agent_at");
            HeartbeatAt = Json.Epoch(ledger, "heartbeat_at");
            HeartbeatFresh = Json.Get(ledger, "heartbeat_fresh") as bool?;
            Fresh = Json.True(node, "agent_fresh") && Json.Get(node, "ledger_error") == null && ledger.Count > 0;
            CanControl = Json.True(data, "can_control") && Revision.HasValue && Json.Get(node, "local_paused") is bool;
            Active = Fresh ? Json.Number(ledger, "active_tasks") : null;
            Slots = Fresh ? Json.Number(ledger, "slots") : null;
            Current = Json.Rows(ledger, "current");
            SafeToStop = Fresh && Paused && Active == 0 && Pending == 0 && AgentState == "offline"
                && System.Object.Equals(Json.Get(ledger, "admission_enabled"), false)
                && Json.Get(ledger, "current") is object[] && Current.Length == 0;
            var models = new List<string>();
            foreach (object item in Json.Rows(ledger, "models"))
            {
                string alias = Json.Text(Json.Object(item), "model_alias");
                if (!String.IsNullOrEmpty(alias)) models.Add(alias);
            }
            Models = models.ToArray();
            foreach (object row in Current)
            {
                if (Json.Text(Json.Object(row), "liveness") == "unknown")
                {
                    Label = "任务待确认";
                    Description = "上一项任务的结束状态仍待核实。";
                    return;
                }
            }
            var state = AgentState;
            if (!Fresh) { Label = "连接中断"; Description = "本机管理已连接，暂时无法同步云端状态。"; }
            else if (state == "error") { Label = "需要检查"; Description = "本机节点启动或运行遇到问题。"; }
            else if (Paused || !Json.True(node, "cloud_online"))
            {
                bool draining = Active > 0 || Json.True(ledger, "admission_enabled") || state != "offline";
                Label = draining ? "正在暂停" : "已暂停";
                Description = draining ? "停止接收新任务，已有任务继续完成。" : (Paused ? "本机已暂停接单。" : "云端已暂停接单。");
            }
            else if (Active > 0) { Label = "正在处理"; Description = "节点正在执行文本任务。"; }
            else if (state == "ready" && HeartbeatFresh == false) { Label = "心跳超时"; Description = "调度端暂时无法确认节点能接单。"; }
            else if (Json.True(ledger, "can_accept") && state == "ready") { Label = "可接单"; Description = "节点已就绪，正在等待新任务。"; }
            else { Label = "正在准备"; Description = "节点准备就绪后会开始接单。"; }
        }
    }

    internal sealed class ConsoleApi : IDisposable
    {
        private readonly HttpClient client;
        private readonly JavaScriptSerializer serializer = new JavaScriptSerializer();
        public string Login { private get; set; }

        public ConsoleApi(Uri address)
        {
            client = new HttpClient(new HttpClientHandler { UseProxy = false, AllowAutoRedirect = false });
            client.BaseAddress = address;
            client.Timeout = TimeSpan.FromSeconds(7);
            client.MaxResponseContentBufferSize = 1024 * 1024;
        }

        private async Task<Dictionary<string, object>> Send(string route, object payload = null)
        {
            using (var request = new HttpRequestMessage(payload == null ? HttpMethod.Get : HttpMethod.Post, route))
            {
                if (!String.IsNullOrEmpty(Login))
                    request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", Login);
                if (payload != null)
                    request.Content = new StringContent(serializer.Serialize(payload), Encoding.UTF8, "application/json");
                using (HttpResponseMessage response = await client.SendAsync(request))
                {
                    if (response.StatusCode == HttpStatusCode.Unauthorized)
                        throw new UnauthorizedAccessException();
                    if (response.StatusCode == HttpStatusCode.Conflict)
                        throw new InvalidOperationException();
                    response.EnsureSuccessStatusCode();
                    return Json.Object(serializer.DeserializeObject(await response.Content.ReadAsStringAsync()));
                }
            }
        }

        public async Task<NodeStatus> Status() { return new NodeStatus(await Send("api/nodes")); }
        public async Task<WorkBuddyAccount> WorkBuddyStatus(bool refresh)
        {
            return WorkBuddyAccount.FromResponse(await Send(refresh ? "api/workbuddy-auth/refresh" : "api/workbuddy-auth"));
        }
        public Task<Dictionary<string, object>> WorkBuddyAction(object action)
        {
            return Send("api/workbuddy-auth/actions", action);
        }
        private string NodeRoute(NodeStatus node) { return "api/nodes/" + Uri.EscapeDataString(node.Id); }
        public Task<Dictionary<string, object>> History(NodeStatus node) { return Send(NodeRoute(node) + "/history"); }
        public Task<Dictionary<string, object>> Toggle(NodeStatus node)
        {
            return Send(NodeRoute(node) + "/control", new {
                id = Guid.NewGuid().ToString("N"),
                action = node.Paused ? "online" : "offline",
                expected_revision = node.Revision.Value,
            });
        }
        public void Dispose() { client.Dispose(); }
    }
}
