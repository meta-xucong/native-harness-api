using System;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Net.Http;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace NativeDesktop
{
    internal sealed class Account404Dialog : Form
    {
        private readonly Account404Api account;
        private readonly bool closeOnSignIn;
        private readonly TextBox email, password, code;
        private readonly Control loginInputs, verificationInputs, profileDetails;
        private readonly Label description, member, balance, status;
        private readonly Button submit, back, close;
        private string challenge;
        private bool busy, showingProfile;

        public Account404Dialog(Account404Api account, bool closeOnSignIn = false)
        {
            this.account = account;
            this.closeOnSignIn = closeOnSignIn;
            Text = "404token 账号";
            Font = new Font("Microsoft YaHei UI", 10);
            BackColor = Theme.Surface;
            StartPosition = FormStartPosition.CenterParent;
            AutoScaleDimensions = new SizeF(96, 96);
            AutoScaleMode = AutoScaleMode.Dpi;
            ClientSize = new Size(456, 310);
            FormBorderStyle = FormBorderStyle.FixedDialog;
            ShowInTaskbar = false;
            MaximizeBox = MinimizeBox = false;

            var panel = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = 5, Padding = new Padding(22, 14, 22, 14) };
            foreach (int height in new[] { 38, 29, 127, 45 })
                panel.RowStyles.Add(new RowStyle(SizeType.Absolute, height));
            panel.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            panel.Controls.Add(Theme.Label(Text, 20, true), 0, 0);
            description = Theme.Label("", 10, quiet: true);
            panel.Controls.Add(description, 0, 1);

            var content = new Panel { Dock = DockStyle.Fill, Margin = Padding.Empty };
            email = Input("404-email", "邮箱");
            password = Input("404-password", "密码");
            password.UseSystemPasswordChar = true;
            code = Input("404-code", "六位验证码");
            code.MaxLength = 6;
            code.UseSystemPasswordChar = true;
            loginInputs = Fields("邮箱", email, "密码", password);
            verificationInputs = Fields("六位验证码", code);
            member = Theme.Label("", 13, true);
            member.Name = "404-member";
            balance = Theme.Label("", 16, true);
            balance.Name = "404-balance";
            var details = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = 3 };
            details.RowStyles.Add(new RowStyle(SizeType.Absolute, 35));
            details.RowStyles.Add(new RowStyle(SizeType.Absolute, 27));
            details.Controls.Add(member, 0, 0);
            details.Controls.Add(Theme.Label("404token 账户余额", 10, quiet: true), 0, 1);
            details.Controls.Add(balance, 0, 2);
            profileDetails = details;
            content.Controls.AddRange(new[] { loginInputs, verificationInputs, profileDetails });
            panel.Controls.Add(content, 0, 2);

            status = Theme.Label("", 10);
            status.Name = "404-status";
            panel.Controls.Add(status, 0, 3);
            var actions = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.RightToLeft, WrapContents = false };
            submit = ActionButton("404-submit", "登录", true);
            back = ActionButton("404-back", "返回登录");
            close = ActionButton("404-close", "关闭");
            actions.Controls.AddRange(new Control[] { submit, close, back });
            panel.Controls.Add(actions, 0, 4);
            Controls.Add(panel);
            AcceptButton = submit;
            CancelButton = close;
            close.Click += delegate { Close(); };
            back.Click += delegate {
                if (showingProfile) account.SignOut();
                challenge = null;
                code.Clear();
                ShowState();
                SetStatus("");
                email.Focus();
            };
            submit.Click += async delegate { await RunAction(); };
            foreach (var field in new[] { email, password, code })
                field.TextChanged += delegate { UpdateSubmit(); };
            FormClosing += delegate(object sender, FormClosingEventArgs args) {
                if (busy && args.CloseReason == CloseReason.UserClosing) args.Cancel = true;
            };
            Shown += delegate { if (!showingProfile) email.Focus(); };
            ShowState();
        }

        private static TextBox Input(string name, string label)
        {
            return new TextBox { Name = name, AccessibleName = label, Dock = DockStyle.Fill, MaxLength = 512 };
        }

        private static Control Fields(string firstLabel, TextBox first, string secondLabel = null, TextBox second = null)
        {
            var fields = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = 4 };
            foreach (int height in new[] { 24, 32, 24, 32 }) fields.RowStyles.Add(new RowStyle(SizeType.Absolute, height));
            fields.Controls.Add(Theme.Label(firstLabel, 10), 0, 0);
            fields.Controls.Add(first, 0, 1);
            if (second != null)
            {
                fields.Controls.Add(Theme.Label(secondLabel, 10), 0, 2);
                fields.Controls.Add(second, 0, 3);
            }
            return fields;
        }

        private static Button ActionButton(string name, string text, bool primary = false)
        {
            var button = Theme.Button(text, primary);
            button.Name = name;
            button.Size = new Size(107, 33);
            return button;
        }

        private void ShowState()
        {
            var signedIn = account.Profile;
            showingProfile = signedIn != null;
            bool verifying = challenge != null;
            loginInputs.Visible = !showingProfile && !verifying;
            verificationInputs.Visible = verifying;
            profileDetails.Visible = showingProfile;
            back.Visible = showingProfile || verifying;
            back.Text = showingProfile ? "退出登录" : "返回登录";
            submit.Text = showingProfile ? "刷新余额" : (verifying ? "验证并登录" : "登录");
            description.Text = showingProfile ? "账户已登录" : (verifying ? "输入验证器中的动态验证码。" : "使用你的 404token 邮箱和密码登录。");
            member.Text = showingProfile ? signedIn.Email : "";
            balance.Text = !showingProfile ? "" : signedIn.Balance.HasValue
                ? "$" + signedIn.Balance.Value.ToString("0.00######", CultureInfo.InvariantCulture) : "暂不可用";
            UpdateSubmit();
        }

        private void UpdateSubmit()
        {
            submit.Enabled = !busy && (showingProfile || (challenge == null
                ? !String.IsNullOrWhiteSpace(email.Text) && password.Text.Length != 0
                : IsCode(code.Text)));
        }

        private static bool IsCode(string value)
        {
            if (value.Length != 6) return false;
            foreach (char digit in value) if (digit < '0' || digit > '9') return false;
            return true;
        }

        private void SetStatus(string text, bool error = false)
        {
            status.Text = text;
            status.ForeColor = error ? Theme.Red : Theme.Muted;
        }

        private async Task RunAction()
        {
            if (busy) return;
            busy = true;
            bool refreshing = showingProfile;
            bool verifying = challenge != null;
            email.Enabled = password.Enabled = code.Enabled = back.Enabled = close.Enabled = false;
            UpdateSubmit();
            SetStatus(refreshing ? "正在刷新余额…" : "正在连接 404token…");
            try
            {
                if (refreshing) await account.Refresh();
                else if (verifying)
                {
                    var entered = code.Text;
                    code.Clear();
                    await account.Verify(challenge, entered);
                    challenge = null;
                }
                else
                {
                    var entered = password.Text;
                    password.Clear();
                    challenge = await account.SignIn(email.Text.Trim(), entered);
                }
                if (!IsDisposed) SetStatus(refreshing ? "余额已更新。" : "");
            }
            catch (Account404Error error)
            {
                if (!IsDisposed) SetStatus(Explain(error, refreshing, verifying), true);
            }
            catch (InvalidDataException) { if (!IsDisposed) SetStatus("404token 返回的账号信息不完整。", true); }
            catch (HttpRequestException) { if (!IsDisposed) SetStatus("暂时连不上 404token，请重试。", true); }
            catch (TaskCanceledException) { if (!IsDisposed) SetStatus("连接 404token 超时，请重试。", true); }
            finally
            {
                busy = false;
                if (!IsDisposed)
                {
                    email.Enabled = password.Enabled = code.Enabled = back.Enabled = close.Enabled = true;
                    ShowState();
                    if (closeOnSignIn && !refreshing && showingProfile) BeginInvoke(new Action(Close));
                    else if (challenge != null) code.Focus();
                }
            }
        }

        private string Explain(Account404Error error, bool refreshing, bool verifying)
        {
            if (error.Status == 429) return "操作过于频繁，请稍后重试。";
            if (error.Reason == "TOTP_INVALID_CODE") return "验证码有误，请输入最新的六位验证码。";
            if (error.Reason.StartsWith("TURNSTILE_", StringComparison.Ordinal)
                || error.Reason.IndexOf("CAPTCHA", StringComparison.Ordinal) >= 0)
                return "404token 要求网页登录验证，当前无法在 EXE 内完成。";
            if (verifying && (error.Status == 400 || error.Status == 401))
            {
                challenge = null;
                return "验证已过期，请重新登录。";
            }
            if (refreshing && (error.Status == 401 || error.Status == 403)) return "会话已过期，请重新登录。";
            if (error.Reason == "INVALID_CREDENTIALS" || error.Status == 401) return "邮箱或密码有误。";
            if (error.Status == 403) return "404token 拒绝登录，请检查账号状态。";
            return "404token 暂时无法完成操作，请稍后重试。";
        }
    }
}
