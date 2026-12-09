using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Threading.Tasks;
using System.Web.Script.Serialization;

namespace NativeDesktop
{
    internal sealed class Account404Profile
    {
        public readonly long Id;
        public readonly string Email;
        public readonly decimal? Balance;

        public Account404Profile(long id, string email, decimal? balance)
        {
            Id = id;
            Email = email;
            Balance = balance;
        }
    }

    internal sealed class Account404Error : Exception
    {
        public readonly int Status;
        public readonly string Reason;

        public Account404Error(int status, string reason)
        {
            Status = status;
            Reason = reason ?? "";
        }
    }

    internal sealed class RewardSummary
    {
        public readonly long AccountId;
        public readonly decimal Total, Withdrawn, Available, Pending;
        public readonly string Status;
        public readonly bool CanWithdraw;
        public readonly RewardOrder[] Orders;
        public readonly string OrderId;

        public RewardSummary(Dictionary<string, object> data, long accountId)
        {
            if (Json.Number(data, "account_id") != accountId || !(Json.Get(data, "can_withdraw") is bool))
                throw new InvalidDataException();
            AccountId = accountId;
            Total = ReadPoints(data, "total_points");
            Withdrawn = ReadPoints(data, "withdrawn_points");
            Available = ReadPoints(data, "available_points");
            Pending = ReadPoints(data, "pending_points");
            if (Total - Withdrawn - Available != Pending) throw new InvalidDataException();
            CanWithdraw = Json.True(data, "can_withdraw");
            Status = Json.Text(data, "status");
            Orders = Json.Rows(data, "withdrawals").Select(row => new RewardOrder(Json.Object(row))).ToArray();
            OrderId = Json.Text(data, "order_id");
        }

        internal static decimal ReadPoints(Dictionary<string, object> data, string key)
        {
            decimal value;
            if (!Decimal.TryParse(Json.Text(data, key), NumberStyles.AllowDecimalPoint,
                CultureInfo.InvariantCulture, out value) || value < 0)
                throw new InvalidDataException();
            return value;
        }
    }

    internal sealed class RewardOrder
    {
        public readonly string Id, Status;
        public readonly decimal Points, BalanceUsd;
        public readonly long? CreatedAt;

        public RewardOrder(Dictionary<string, object> data)
        {
            Guid id;
            Id = Json.Text(data, "order_id");
            Status = Json.Text(data, "status");
            if (!Guid.TryParseExact(Id, "D", out id) || (Status != "paid" && Status != "pending"))
                throw new InvalidDataException();
            Points = RewardSummary.ReadPoints(data, "points");
            BalanceUsd = RewardSummary.ReadPoints(data, "balance_usd");
            CreatedAt = Json.Number(data, "created_at");
        }
    }

    internal sealed class Account404Api : IDisposable
    {
        private readonly HttpClient client;
        private readonly JavaScriptSerializer serializer = new JavaScriptSerializer();
        private string token;
        private DateTimeOffset? expires;
        private Account404Profile profile;

        public Account404Api() : this(new Uri("https://404token.xyz/")) { }

        // The alternate origin is supplied only by the local acceptance fixture.
        internal Account404Api(Uri origin)
        {
            client = new HttpClient(new HttpClientHandler { AllowAutoRedirect = false, UseCookies = false }) {
                BaseAddress = origin, Timeout = TimeSpan.FromSeconds(12)
            };
        }

        public Account404Profile Profile
        {
            get
            {
                if (expires.HasValue && DateTimeOffset.UtcNow >= expires.Value) SignOut();
                return profile;
            }
        }

        public async Task<string> SignIn(string email, string password)
        {
            var data = await Send(HttpMethod.Post, "api/v1/auth/login", new { email, password });
            if (!Json.True(data, "requires_2fa"))
            {
                await CompleteSignIn(data);
                return null;
            }
            var challenge = Json.Text(data, "temp_token");
            if (String.IsNullOrWhiteSpace(challenge)) throw new InvalidDataException();
            return challenge;
        }

        public async Task Verify(string challenge, string code)
        {
            var data = await Send(HttpMethod.Post, "api/v1/auth/login/2fa",
                new { temp_token = challenge, totp_code = code });
            await CompleteSignIn(data);
        }

        private async Task CompleteSignIn(Dictionary<string, object> data)
        {
            var access = Json.Text(data, "access_token");
            if (String.IsNullOrWhiteSpace(access)) throw new InvalidDataException();
            var seconds = Json.Number(data, "expires_in");
            var deadline = seconds > 0 && seconds <= Int32.MaxValue
                ? (DateTimeOffset?)DateTimeOffset.UtcNow.AddSeconds(seconds.Value) : null;
            var verified = await ReadProfile(access);
            profile = verified;
            token = access;
            expires = deadline;
        }

        public async Task Refresh()
        {
            var previous = Profile;
            if (previous == null) throw new Account404Error(401, "SESSION_EXPIRED");
            string access = token;
            try
            {
                var verified = await ReadProfile(access);
                if (token != access || Profile == null) throw new Account404Error(401, "SESSION_EXPIRED");
                if (previous.Id != verified.Id)
                {
                    SignOut();
                    throw new InvalidDataException();
                }
                profile = verified;
            }
            catch (Account404Error error)
            {
                if (token == access && (error.Status == 401 || error.Status == 403)) SignOut();
                throw;
            }
        }

        public void SignOut()
        {
            profile = null;
            token = null;
            expires = null;
        }

        public async Task<RewardSummary> ReadRewards(string operation = null, bool checkOnly = false)
        {
            var user = Profile;
            if (user == null) throw new Account404Error(401, "SESSION_EXPIRED");
            string access = token;
            try
            {
                Dictionary<string, object> data;
                if (operation == null)
                    data = await Send(HttpMethod.Get, "native-rewards/v1/summary", access: access);
                else if (checkOnly)
                    data = await Send(HttpMethod.Get, "native-rewards/v1/withdrawals/" + operation, access: access);
                else
                    data = await Send(HttpMethod.Post, "native-rewards/v1/withdraw", new { operation_id = operation }, access);
                if (token != access || Profile == null) throw new Account404Error(401, "SESSION_EXPIRED");
                var result = new RewardSummary(data, user.Id);
                if (operation == null ? result.Status != "summary"
                    : result.Status != "paid" && result.Status != "pending"
                        && result.Status != (checkOnly ? "missing" : "empty"))
                    throw new InvalidDataException();
                return result;
            }
            catch (Account404Error error)
            {
                if (token == access && error.Status == 401) SignOut();
                throw;
            }
        }

        private async Task<Account404Profile> ReadProfile(string access)
        {
            var user = await Send(HttpMethod.Get, "api/v1/auth/me", access: access);
            var id = Json.Number(user, "id");
            var email = Json.Text(user, "email");
            if (!id.HasValue || id <= 0 || String.IsNullOrWhiteSpace(email)) throw new InvalidDataException();
            decimal balance;
            decimal? amount = Decimal.TryParse(Convert.ToString(Json.Get(user, "balance"), CultureInfo.InvariantCulture),
                NumberStyles.Float, CultureInfo.InvariantCulture, out balance) ? (decimal?)balance : null;
            return new Account404Profile(id.Value, email, amount);
        }

        private async Task<Dictionary<string, object>> Send(HttpMethod method, string path, object payload = null, string access = null)
        {
            using (var request = new HttpRequestMessage(method, path))
            {
                if (payload != null)
                    request.Content = new StringContent(serializer.Serialize(payload), Encoding.UTF8, "application/json");
                if (access != null) request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", access);
                using (var response = await client.SendAsync(request))
                {
                    var body = await response.Content.ReadAsStringAsync();
                    Dictionary<string, object> envelope;
                    try { envelope = Json.Object(serializer.DeserializeObject(body)); }
                    catch (ArgumentException)
                    {
                        if (!response.IsSuccessStatusCode) throw new Account404Error((int)response.StatusCode, null);
                        throw new InvalidDataException();
                    }
                    if (!response.IsSuccessStatusCode || Json.Number(envelope, "code") != 0)
                        throw new Account404Error((int)response.StatusCode, Json.Text(envelope, "reason"));
                    return Json.Object(Json.Get(envelope, "data"));
                }
            }
        }

        public void Dispose()
        {
            SignOut();
            client.Dispose();
        }
    }
}
