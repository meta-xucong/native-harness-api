using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Web.Script.Serialization;

namespace NativeDesktop
{
    internal sealed class NodeUsageRow
    {
        public readonly string Model, Alias;
        public readonly long Tasks, Succeeded;
        public readonly VerifiedUsageTotals Usage;
        public readonly bool IsIsolated;

        public NodeUsageRow(string model, string alias, long tasks, long succeeded,
            VerifiedUsageTotals usage = null, bool isolated = false)
        {
            Model = model;
            Alias = alias;
            Tasks = tasks;
            Succeeded = succeeded;
            Usage = usage;
            IsIsolated = isolated;
        }
    }

    internal sealed class VerifiedUsageTotals
    {
        public readonly long Input, Output, CacheRead, CacheWrite;
        public readonly decimal? Points;

        public VerifiedUsageTotals(long input, long output, long read, long write, decimal? points)
        {
            Input = input;
            Output = output;
            CacheRead = read;
            CacheWrite = write;
            Points = points;
        }
    }

    internal static class NodeUsage
    {
        internal const decimal CnyPerUsd = 6.9m;
        private const int Ok = 0, ReadOnly = 1, Row = 100, Done = 101;

        private static readonly string[] Buckets = { "input_uncached", "output", "cache_read", "cache_write" };
        private static readonly string[] ReceiptCounters = { "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens" };
        private const long MaxReceiptTokens = 9007199254740991L;

        // Read the selected/reported model and original grant, never prompt or result text.
        private const string Query = @"
SELECT task_id, json_extract(record, '$.grant.start_grant_id'),
       nullif(json_extract(record, '$.result.model_evidence.reported'), ''),
       json_extract(record, '$.result.model_evidence.selected'),
       nullif(json_extract(record, '$.task.request.binding.model_alias'), ''),
       json_extract(record, '$.outcome'),
       json_type(record, '$.result.usage.requests'),
       CASE WHEN json_type(record, '$.acknowledged') = 'true'
              AND json_type(record, '$.result.native_completion.confirmed') = 'true'
              AND json_extract(record, '$.result.liveness') = 'stopped_confirmed'
            THEN json_extract(record, '$.result.usage') END
FROM records WHERE json_extract(record, '$.launch_intent') = 1
AND (?1 = 0 OR (json_extract(record, '$.task.created') >= ?1 AND json_extract(record, '$.task.created') < ?2))";

        private const string MeteringQuery = @"
SELECT e.task_id, e.grant_id, m.evidence
FROM task_metering AS m JOIN evidence AS e USING(grant_id)";

        private static void DateRange(int days, out long first, out long last)
        {
            var zone = TimeSpan.FromHours(8);
            var today = DateTimeOffset.UtcNow.ToOffset(zone).Date;
            first = days == 0 ? 0 : new DateTimeOffset(today.AddDays(1 - days), zone).ToUnixTimeSeconds();
            last = new DateTimeOffset(today.AddDays(1), zone).ToUnixTimeSeconds();
        }

        public static NodeUsageRow[] Read(string file, int days, string priceFile = null)
        {
            long first, last;
            DateRange(days, out first, out last);
            string evidenceFile = Path.GetFullPath(Path.Combine(Path.GetDirectoryName(Path.GetFullPath(file)),
                "..", "native-evidence", "sfe-evidence.sqlite"));
            var prices = ReadPrices(priceFile);
            var samples = prices.Count == 0 ? new Dictionary<Tuple<string, string>, string>() : ReadMetering(evidenceFile);
            var rows = new List<NodeUsageRow>();
            ReadRows(file, Query, query =>
            {
                string id = Text(query, 0), grant = Text(query, 1), model = Text(query, 2);
                string selected = Text(query, 3), alias = model == null ? Text(query, 4) : null;
                string outcome = Text(query, 5);
                VerifiedUsageTotals usage = null;
                if (model != null && model == selected && !String.IsNullOrEmpty(grant))
                {
                    decimal[] rates;
                    prices.TryGetValue(model, out rates);
                    string evidence;
                    if (Text(query, 6) != null)
                        usage = ReadMeasuredUsage(Text(query, 7), model, rates);
                    else if (rates != null && samples.TryGetValue(Tuple.Create(id, grant), out evidence))
                        usage = Estimate(evidence, model, rates);
                }
                rows.Add(new NodeUsageRow(model, alias, 1, outcome == "succeeded" ? 1 : 0, usage));
            }, first, last);
            return rows.GroupBy(row => new { row.Model, row.Alias, HasEstimate = row.Usage != null })
                .Select(group => new NodeUsageRow(group.Key.Model, group.Key.Alias, group.Sum(row => row.Tasks),
                    group.Sum(row => row.Succeeded), group.Key.HasEstimate ? Sum(group.Select(row => row.Usage)) : null))
                .OrderByDescending(row => row.Tasks).ThenBy(row => row.Model, StringComparer.Ordinal)
                .ThenBy(row => row.Alias, StringComparer.Ordinal).ToArray();
        }

        private static VerifiedUsageTotals ReadMeasuredUsage(string receipt, string model, decimal[] rates)
        {
            if (receipt == null) return null;
            try
            {
                var usage = Json.Object(new JavaScriptSerializer().DeserializeObject(receipt));
                var requests = Json.Rows(usage, "requests");
                if (Json.Text(usage, "state") != "measured" || requests.Length == 0 || requests.Length > 512)
                    return null;
                var expected = ReceiptTokens(usage);
                if (expected[0] + expected[1] == 0) return null;
                var actual = new long[ReceiptCounters.Length];
                var ids = new HashSet<string>(StringComparer.Ordinal);
                foreach (var item in requests)
                {
                    var request = Json.Object(item);
                    var id = Json.Text(request, "request_evidence_id");
                    if (id == null || id.Length != 64 || id.Any(ch => !"0123456789abcdef".Contains(ch))
                        || !ids.Add(id) || Json.Text(request, "response_model") != model)
                        return null;
                    var tokens = ReceiptTokens(request);
                    for (int i = 0; i < actual.Length; i++) actual[i] += tokens[i];
                }
                if (!actual.SequenceEqual(expected)) return null;
                var input = expected[0] - expected[2] - expected[3];
                decimal? points = rates == null ? (decimal?)null :
                    PricePoints(new[] { input, expected[1], expected[2], expected[3] }, rates);
                return new VerifiedUsageTotals(input, expected[1], expected[2], expected[3], points);
            }
            catch (InvalidDataException) { return null; }
            catch (ArgumentException) { return null; }
            catch (InvalidOperationException) { return null; }
            catch (OverflowException) { return null; }
        }

        private static long[] ReceiptTokens(Dictionary<string, object> usage)
        {
            var tokens = ReceiptCounters.Select(key => TokenCount(usage, key)).ToArray();
            if (tokens.Any(token => token > MaxReceiptTokens) || tokens[0] + tokens[1] > MaxReceiptTokens
                || tokens[2] + tokens[3] > tokens[0])
                throw new InvalidDataException("Invalid measured usage counters.");
            return tokens;
        }

        private static decimal PricePoints(long[] tokens, decimal[] rates)
        {
            return tokens.Select((count, index) => count * rates[index]).Sum() / 1000000m * CnyPerUsd;
        }

        private static Dictionary<string, decimal[]> ReadPrices(string file)
        {
            var prices = new Dictionary<string, decimal[]>(StringComparer.Ordinal);
            if (String.IsNullOrWhiteSpace(file) || !File.Exists(file)) return prices;
            try
            {
                var card = Json.Object(new JavaScriptSerializer().DeserializeObject(File.ReadAllText(file)));
                if (Json.Number(card, "schema_version") != 1 ||
                    Json.Text(card, "unit") != "USD/1000000_tokens" || Json.Text(card, "source") != "404token_catalog")
                    return prices;
                foreach (var model in Json.Object(Json.Get(card, "models")))
                {
                    try { prices[model.Key] = Buckets.Select(key => ReadDecimal(Json.Object(model.Value), key)).ToArray(); }
                    catch (InvalidDataException) { /* A model without a full price stays pending. */ }
                }
            }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
            catch (ArgumentException) { }
            catch (InvalidOperationException) { }
            return prices;
        }

        private static Dictionary<Tuple<string, string>, string> ReadMetering(string file)
        {
            var samples = new Dictionary<Tuple<string, string>, string>();
            if (!File.Exists(file)) return samples;
            try
            {
                // Old evidence databases do not have task_metering.
                bool exists = false;
                ReadRows(file, "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_metering'",
                    query => exists = true);
                if (exists)
                    ReadRows(file, MeteringQuery,
                        query => samples.Add(Tuple.Create(Text(query, 0), Text(query, 1)), Text(query, 2)));
            }
            catch (IOException) { samples.Clear(); }
            return samples;
        }

        private static VerifiedUsageTotals Estimate(string evidence, string model, decimal[] rates)
        {
            try
            {
                var summary = Json.Object(new JavaScriptSerializer().DeserializeObject(evidence));
                if (Json.Text(summary, "schema_version") != "native-metering-evidence-v1"
                    || !Json.True(summary, "terminal_observed")
                    || Json.Rows(summary, "issues").Any(issue => !Object.Equals(issue, "coverage_not_proven")))
                    return null;
                var counts = new List<VerifiedUsageTotals>();
                var requestIds = new HashSet<string>(StringComparer.Ordinal);
                foreach (var item in Json.Rows(summary, "records"))
                {
                    var request = Json.Object(item);
                    var id = Json.Text(request, "request_evidence_id");
                    var models = Json.Object(Json.Get(request, "model_evidence"));
                    var actual = Json.Text(request, "actual_model");
                    if (String.IsNullOrWhiteSpace(id) || !requestIds.Add(id) || Json.Text(request, "scope") != "root"
                        || Json.Text(models, "requested_model") != model || (actual != null && actual != model)
                        || Json.Rows(request, "issues").Any(issue =>
                            Object.Equals(issue, "invalid_model_identity") || Object.Equals(issue, "conflicting_model_identity")))
                        return null;
                    var usage = Json.Object(Json.Get(request, "normalized_usage"));
                    var tokens = Buckets.Select(key => TokenCount(usage, key)).ToArray();
                    counts.Add(new VerifiedUsageTotals(tokens[0], tokens[1], tokens[2], tokens[3], PricePoints(tokens, rates)));
                }
                return counts.Count == 0 ? null : Sum(counts);
            }
            catch (InvalidDataException) { return null; }
            catch (ArgumentException) { return null; }
            catch (InvalidOperationException) { return null; }
            catch (OverflowException) { return null; }
        }

        private static VerifiedUsageTotals Sum(IEnumerable<VerifiedUsageTotals> rows)
        {
            var totals = rows.ToArray();
            return new VerifiedUsageTotals(totals.Sum(row => row.Input), totals.Sum(row => row.Output),
                totals.Sum(row => row.CacheRead), totals.Sum(row => row.CacheWrite),
                totals.Any(row => !row.Points.HasValue) ? null : totals.Sum(row => row.Points));
        }

        private static void ReadRows(string file, string sql, Action<IntPtr> consume, params long[] arguments)
        {
            IntPtr db = IntPtr.Zero, query = IntPtr.Zero;
            try
            {
                Check(sqlite3_open_v2(Utf8(file), out db, ReadOnly, IntPtr.Zero));
                Check(sqlite3_busy_timeout(db, 2000));
                Check(sqlite3_prepare_v2(db, Utf8(sql), -1, out query, IntPtr.Zero));
                for (int i = 0; i < arguments.Length; i++) Check(sqlite3_bind_int64(query, i + 1, arguments[i]));
                int state;
                while ((state = sqlite3_step(query)) == Row) consume(query);
                if (state != Done) Check(state);
            }
            finally
            {
                if (query != IntPtr.Zero) sqlite3_finalize(query);
                if (db != IntPtr.Zero) sqlite3_close(db);
            }
        }

        public static NodeUsageRow[] ReadIsolatedEvidence(string file, int days)
        {
            long first, last;
            DateRange(days, out first, out last);
            var value = Json.Object(new JavaScriptSerializer().DeserializeObject(File.ReadAllText(file)));
            long? schema = Json.Number(value, "schema_version");
            if ((schema != 1 && schema != 2) || Json.Text(value, "source") != "isolated_replay"
                || !(Json.Get(value, "records") is object[]))
                throw new InvalidDataException("Invalid isolated usage report.");
            bool legacy = schema == 1;
            if (!legacy && ReadDecimal(value, "cny_per_usd") != CnyPerUsd)
                throw new InvalidDataException("Invalid reward exchange rate.");
            var ids = new HashSet<string>(StringComparer.Ordinal);
            var models = new Dictionary<string, List<VerifiedUsageTotals>>(StringComparer.Ordinal);
            foreach (var item in Json.Rows(value, "records"))
            {
                var record = Json.Object(item);
                var id = Json.Text(record, "task_id");
                var model = Json.Text(record, "model");
                var time = Json.Epoch(record, "created_at");
                if (String.IsNullOrWhiteSpace(id) || !ids.Add(id) || String.IsNullOrWhiteSpace(model) || !time.HasValue)
                    throw new InvalidDataException("Invalid isolated usage sample.");
                if (first != 0 && (time.Value < first || time.Value >= last)) continue;
                // Desktop v3.6 exported 1,000 points per USD in schema 1.
                decimal usd = legacy ? ReadDecimal(record, "points") / 1000m : ReadDecimal(record, "cost_usd");
                decimal points = usd * CnyPerUsd;
                var tokens = Json.Object(Json.Get(record, "tokens"));
                List<VerifiedUsageTotals> entries;
                if (!models.TryGetValue(model, out entries))
                {
                    entries = new List<VerifiedUsageTotals>();
                    models.Add(model, entries);
                }
                entries.Add(new VerifiedUsageTotals(TokenCount(tokens, "input_uncached"), TokenCount(tokens, "output"),
                    TokenCount(tokens, "cache_read"), TokenCount(tokens, "cache_write"), points));
            }
            return models.OrderBy(item => item.Key, StringComparer.Ordinal)
                .Select(item => new NodeUsageRow(item.Key, null, item.Value.Count, item.Value.Count,
                    Sum(item.Value), isolated: true))
                .ToArray();
        }

        private static decimal ReadDecimal(Dictionary<string, object> record, string field)
        {
            decimal value;
            if (!Decimal.TryParse(Json.Text(record, field), NumberStyles.AllowDecimalPoint,
                                 CultureInfo.InvariantCulture, out value) || value < 0)
                throw new InvalidDataException("Invalid isolated usage amount.");
            return value;
        }

        private static long TokenCount(Dictionary<string, object> tokens, string name)
        {
            var count = Json.Number(tokens, name);
            if (!count.HasValue || count < 0) throw new InvalidDataException("Invalid isolated token count.");
            return count.Value;
        }

        private static void Check(int code)
        {
            if (code != Ok) throw new IOException("Node journal query failed (" + code + ").");
        }

        private static byte[] Utf8(string value) { return Encoding.UTF8.GetBytes(value + "\0"); }

        private static string Text(IntPtr query, int column)
        {
            var address = sqlite3_column_text(query, column);
            if (address == IntPtr.Zero) return null;
            var bytes = new byte[sqlite3_column_bytes(query, column)];
            Marshal.Copy(address, bytes, 0, bytes.Length);
            return Encoding.UTF8.GetString(bytes);
        }

        [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
        private static extern int sqlite3_open_v2(byte[] file, out IntPtr db, int flags, IntPtr vfs);
        [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
        private static extern int sqlite3_busy_timeout(IntPtr db, int milliseconds);
        [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
        private static extern int sqlite3_prepare_v2(IntPtr db, byte[] sql, int length, out IntPtr statement, IntPtr tail);
        [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
        private static extern int sqlite3_bind_int64(IntPtr statement, int index, long value);
        [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
        private static extern int sqlite3_step(IntPtr statement);
        [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
        private static extern IntPtr sqlite3_column_text(IntPtr statement, int index);
        [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
        private static extern int sqlite3_column_bytes(IntPtr statement, int index);
        [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
        private static extern int sqlite3_finalize(IntPtr statement);
        [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
        private static extern int sqlite3_close(IntPtr db);
    }
}
