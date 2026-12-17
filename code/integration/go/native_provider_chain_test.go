//go:build unit

// This original test is overlaid into the pinned upstream service package.
// It exercises the real forwarder and optionally bills into in-memory stubs.
package service

import (
    "bytes"
    "context"
    "encoding/json"
    "fmt"
    "io"
    "net/http"
    "net/http/httptest"
    "os"
    "os/exec"
    "strings"
    "sync"
    "testing"
    "time"

    "github.com/Wei-Shaw/sub2api/internal/config"
    "github.com/Wei-Shaw/sub2api/internal/pkg/tlsfingerprint"
    "github.com/gin-gonic/gin"
    "github.com/stretchr/testify/require"
    "github.com/tidwall/gjson"
    "github.com/tidwall/sjson"
)

type nativeProviderHTTP struct {
    t *testing.T
    origin string
    calls int
    workbuddy bool
    seen []json.RawMessage
}

func (u *nativeProviderHTTP) Do(req *http.Request, proxy string, id int64, concurrency int) (*http.Response, error) {
    u.t.Helper()
    require.Equal(u.t, "", proxy)
    require.Equal(u.t, u.origin+"/v1/chat/completions", req.URL.String())
    require.Empty(u.t, req.Header.Get("Idempotency-Key"))
    for name := range req.Header {
        require.False(u.t, strings.HasPrefix(strings.ToLower(name), "x-native-"), name)
    }
    require.Equal(u.t, "Bearer fixture-native-provider-token", req.Header.Get("Authorization"))
    body, err := io.ReadAll(req.Body)
    require.NoError(u.t, err)
    require.NoError(u.t, req.Body.Close())
    if u.workbuddy {
        require.Contains(u.t, []string{"workbuddy-deepseek-v4.1-flash", "workbuddy-glm-5.3-flash"}, gjson.GetBytes(body, "model").String())
        u.seen = append(u.seen, body)
    } else {
        require.Equal(u.t, "synthetic-basic", gjson.GetBytes(body, "model").String())
    }
    if gjson.GetBytes(body, "stream").Bool() {
        require.True(u.t, gjson.GetBytes(body, "stream_options.include_usage").Bool())
    }
    req.Body = io.NopCloser(bytes.NewReader(body))
    u.calls++
    client := &http.Client{Timeout: 30*time.Second, Transport: &http.Transport{Proxy:nil},
        CheckRedirect: func(_ *http.Request, _ []*http.Request) error { return http.ErrUseLastResponse }}
    defer client.CloseIdleConnections()
    return client.Do(req)
}

func (u *nativeProviderHTTP) DoWithTLS(req *http.Request, proxy string, id int64, concurrency int, _ *tlsfingerprint.Profile) (*http.Response,error) {
    return u.Do(req, proxy, id, concurrency)
}

type fixtureStream struct {
    http.ResponseWriter
    wire bytes.Buffer
    result *OpenAIForwardResult
    afterFirstWrite func()
}

func (w *fixtureStream) Write(frame []byte) (int, error) {
    n, err := w.ResponseWriter.Write(frame)
    w.wire.Write(frame[:n])
    if n > 0 && w.afterFirstWrite != nil {
        hook := w.afterFirstWrite
        w.afterFirstWrite = nil
        hook()
    }
    return n, err
}

func (w *fixtureStream) Flush() { w.ResponseWriter.(http.Flusher).Flush() }

func (w *fixtureStream) done() bool {
    for _, line := range strings.Split(w.wire.String(), "\n") {
        if strings.TrimSuffix(line, "\r") == "data: [DONE]" {
            return true
        }
    }
    return false
}

func nativeFixtureConfig() *config.Config {
    cfg := &config.Config{}
    cfg.Security.URLAllowlist.AllowInsecureHTTP = true
    cfg.Default.RateMultiplier = 1
    return cfg
}

func nativeFixtureAccount() *Account {
    return &Account{ID: 101, Name: "native-fixture", Platform: PlatformOpenAI,
        Type: AccountTypeAPIKey, Concurrency: 1, Credentials: map[string]any{}}
}

func TestNativeWorkBuddyDSH(t *testing.T) {
    origin, node, checkout := os.Getenv("NATIVE_PROVIDER_FIXTURE_ORIGIN"), os.Getenv("NATIVE_DSH_NODE"), os.Getenv("NATIVE_DSH_CHECKOUT")
    require.True(t, strings.HasPrefix(origin, "http://127.0.0.1:"))
    require.NotEmpty(t, node)
    require.NotEmpty(t, checkout)
    gin.SetMode(gin.TestMode)
    upstream := &nativeProviderHTTP{t: t, origin: origin, workbuddy: true}
    service := &OpenAIGatewayService{cfg: nativeFixtureConfig(), httpUpstream: upstream}
    account := nativeFixtureAccount()
    account.Credentials["base_url"] = origin + "/v1"
    account.Credentials["api_key"] = "fixture-native-provider-token"
    account.Credentials["model_mapping"] = map[string]any{
        "workbuddy-deepseek-v4.1-flash": "workbuddy-deepseek-v4.1-flash",
        "workbuddy-glm-5.3-flash": "workbuddy-glm-5.3-flash",
    }
    account.Extra = map[string]any{"openai_responses_mode": "force_chat_completions"}

    var streams []*fixtureStream
    var streamsMu sync.Mutex
    var rejected *httptest.ResponseRecorder
    overlap := os.Getenv("NATIVE_DSH_OVERLAP_FIXTURE") == "1"
    competing := &OpenAIGatewayService{cfg: nativeFixtureConfig(),
        httpUpstream: &nativeProviderHTTP{t: t, origin: origin, workbuddy: true}}
    gateway := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
        if req.Method != http.MethodPost || req.URL.Path != "/v1/chat/completions" {
            http.NotFound(w, req)
            return
        }
        body, err := io.ReadAll(req.Body)
        if err != nil {
            http.Error(w, "fixture body read failed", http.StatusBadRequest)
            return
        }
        stream := &fixtureStream{ResponseWriter: w}
        streamsMu.Lock()
        if overlap && len(streams) == 2 {
            stream.afterFirstWrite = func() {
                const body = `{"model":"workbuddy-deepseek-v4.1-flash","messages":[{"role":"user","content":"competing request fixture"}]}`
                recorder := httptest.NewRecorder()
                c, _ := gin.CreateTestContext(recorder)
                c.Request = httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
                _, _ = competing.ForwardAsChatCompletions(c.Request.Context(), c, account, []byte(body), "", "")
                rejected = recorder
            }
        }
        streams = append(streams, stream)
        streamsMu.Unlock()
        c, _ := gin.CreateTestContext(stream)
        c.Request = req
        stream.result, _ = service.ForwardAsChatCompletions(req.Context(), c, account, body, "", "")
    }))
    defer gateway.Close()
    ctx, cancel := context.WithTimeout(context.Background(), 75*time.Second)
    defer cancel()
    fixture := "packages/llm/llm-pi-ai/tests/native_workbuddy.fixture.spec.ts"
    invocation := exec.CommandContext(ctx, node, "node_modules/vitest/vitest.mjs", "run", fixture, "--maxWorkers", "1")
    invocation.Dir = checkout
    invocation.Env = append(os.Environ(), "NATIVE_DSH_FORWARDER_ORIGIN="+gateway.URL)
    output, err := invocation.CombinedOutput()
    t.Log(string(output))
    require.NoError(t, err)
    gateway.Close()
    if overlap {
        require.NotNil(t, rejected)
        require.Equal(t, http.StatusConflict, rejected.Code)
        require.Contains(t, rejected.Body.String(), "PROVIDER_BUSY")
        t.Log("overlapping request rejected with 409 while the original DSH tool stream continued")
    }
    clientTools := os.Getenv("NATIVE_DSH_CLIENT_TOOLS") == "1"
    serial := os.Getenv("NATIVE_DSH_SERIAL_TOOL_FIXTURE") == "1"
    largeRound := os.Getenv("NATIVE_DSH_LARGE_ROUND")
    if largeRound != "" {
        require.GreaterOrEqual(t, len(upstream.seen[2]), openAISilentRefusalMinRequestBodyBytes)
        t.Logf("large DSH request exercised the stock %d-byte response gate", openAISilentRefusalMinRequestBodyBytes)
    }
    if largeRound == "baseline" {
        require.Len(t, upstream.seen, 3, "timed out before a tool continuation or retry")
        require.Len(t, streams, 3)
        return
    }
    final := 3
    if serial { final++ }
    if clientTools {
        require.Len(t, upstream.seen, final+2)
        require.Len(t, streams, final+2)
        require.True(t, streams[2].done(), "first tool call SSE must end with [DONE]")
        if overlap || largeRound == "fixed" {
            require.GreaterOrEqual(t, strings.Count(streams[2].wire.String(), `"reasoning_content"`), 2)
            require.Regexp(t, `^[0-9a-f]{32}$`, streams[2].result.RequestID)
        }
        require.True(t, streams[final].done(), "same-ID continuation SSE must end with [DONE]")
        require.True(t, streams[final+1].done(), "tool error must end the transport without a truncation")
        require.Contains(t, streams[final+1].wire.String(), "CLIENT_TOOL_PERMISSION_DENIED")
        require.NotContains(t, streams[final+1].wire.String(), `"finish_reason":"stop"`)
        metered := []*fixtureStream{streams[2], streams[final]}
        if serial {
            require.True(t, streams[3].done())
            require.NotContains(t, streams[3].wire.String(), `"usage":{`)
        }
        for i, want := range nativeFixtureToolUsage() {
            require.NotNil(t, metered[i].result)
            usage := metered[i].result.Usage
            require.Equal(t, want, [4]int{usage.InputTokens, usage.OutputTokens, usage.CacheReadInputTokens, usage.CacheCreationInputTokens})
            require.Equal(t, 1, strings.Count(metered[i].wire.String(), `"usage":`)-strings.Count(metered[i].wire.String(), `"usage":null`))
        }
        if os.Getenv("NATIVE_SDK_RECEIPT_BILLING") == "1" {
            assertSDKReceiptCharges(t, account, metered)
        }
    } else {
        require.Len(t, upstream.seen, 3)
    }
    require.Equal(t, int64(128000), gjson.GetBytes(upstream.seen[0], "max_completion_tokens").Int())
    require.Equal(t, int64(4), gjson.GetBytes(upstream.seen[1], "max_tokens").Int())
    require.Equal(t, "system", gjson.GetBytes(upstream.seen[1], "messages.0.role").String())
    require.Equal(t, "fixture_tool", gjson.GetBytes(upstream.seen[2], "tools.0.function.name").String())
    if clientTools {
        continuation := upstream.seen[final]
        history := gjson.GetBytes(continuation, "messages").Array()
        require.Equal(t, "tool", history[len(history)-1].Get("role").String())
        toolID := history[len(history)-1].Get("tool_call_id").String()
        require.True(t, strings.HasPrefix(toolID, "call_native_task_"))
        require.Equal(t, toolID, history[len(history)-2].Get("tool_calls.0.id").String())
        replay, err := sjson.SetBytes(continuation, "stream", false)
        require.NoError(t, err)
        req, err := http.NewRequestWithContext(ctx, http.MethodPost, origin + "/v1/chat/completions", bytes.NewReader(replay))
        require.NoError(t, err)
        req.Header.Set("Content-Type", "application/json")
        req.Header.Set("Authorization", "Bearer fixture-native-provider-token")
        res, err := http.DefaultClient.Do(req)
        require.NoError(t, err)
        defer res.Body.Close()
        result, err := io.ReadAll(res.Body)
        require.NoError(t, err)
        require.Equal(t, http.StatusOK, res.StatusCode, string(result))
        require.Equal(t, "42", gjson.GetBytes(result, "choices.0.message.content").String())
        require.Equal(t, int64(17), gjson.GetBytes(result, "usage.total_tokens").Int())
        require.Equal(t, int64(4), gjson.GetBytes(result, "usage.prompt_tokens_details.cached_tokens").Int())
        require.Equal(t, int64(1), gjson.GetBytes(result, "usage.prompt_tokens_details.cache_write_tokens").Int())
        changed, err := sjson.SetBytes(replay, fmt.Sprintf("messages.%d.content", len(history)-1), "altered tool result")
        require.NoError(t, err)
        req, err = http.NewRequestWithContext(ctx, http.MethodPost, origin + "/v1/chat/completions", bytes.NewReader(changed))
        require.NoError(t, err)
        req.Header.Set("Content-Type", "application/json")
        req.Header.Set("Authorization", "Bearer fixture-native-provider-token")
        conflict, err := http.DefaultClient.Do(req)
        require.NoError(t, err)
        defer conflict.Body.Close()
        require.Equal(t, http.StatusConflict, conflict.StatusCode)
    }
}

type nativeFixtureUsageLogs struct {
    UsageLogRepository
    rows []*UsageLog
}

func (r *nativeFixtureUsageLogs) Create(_ context.Context, row *UsageLog) (bool, error) {
    r.rows = append(r.rows, row)
    return true, nil
}

type nativeFixtureDebits struct {
    UserRepository
    amounts []float64
}

func (r *nativeFixtureDebits) DeductBalance(_ context.Context, _ int64, amount float64) error {
    r.amounts = append(r.amounts, amount)
    return nil
}

func nativeFixtureToolUsage() [][4]int {
    proposal := [4]int{12, 3, 4, 2}
    if os.Getenv("NATIVE_SDK_EAGER_TOOL_FIXTURE") == "1" {
        proposal = [4]int{10, 2, 3, 1}
    }
    if os.Getenv("NATIVE_DSH_SERIAL_TOOL_FIXTURE") == "1" {
        proposal = [4]int{14, 3, 5, 2}
    }
    return [][4]int{proposal, {15, 2, 4, 1}}
}

func assertSDKReceiptCharges(t *testing.T, account *Account, streams []*fixtureStream) {
    t.Helper()
    const model = "workbuddy-deepseek-v4.1-flash"
    groupID := int64(221)
    inputPrice, outputPrice, readPrice, writePrice := 1e-6, 2e-6, 3e-6, 4e-6
    logs := &nativeFixtureUsageLogs{}
    userRepo := &nativeFixtureDebits{}
    cfg := nativeFixtureConfig()
    billingService := NewBillingService(cfg, nil)
    channel := &ChannelService{}
    cached := newEmptyChannelCache()
    cached.pricingByGroupModel[channelModelKey{groupID: groupID, model: model}] = &ChannelModelPricing{
        BillingMode: BillingModeToken, InputPrice: &inputPrice, OutputPrice: &outputPrice,
        CacheReadPrice: &readPrice, CacheWritePrice: &writePrice,
    }
    cached.channelByGroupID[groupID] = &Channel{ID: groupID, Status: StatusActive}
    cached.groupPlatform[groupID] = ""
    cached.loadedAt = time.Now()
    channel.cache.Store(cached)
    billing := &OpenAIGatewayService{cfg: cfg, billingService: billingService,
        resolver: NewModelPricingResolver(channel, billingService), usageLogRepo: logs,
        userRepo: userRepo, billingCacheService: &BillingCacheService{}, deferredService: &DeferredService{}}
    user := &User{ID: 1000}
    key := &APIKey{ID: 1001, User: user, GroupID: &groupID, Group: &Group{ID: groupID, RateMultiplier: 1}}
    for i, want := range nativeFixtureToolUsage() {
        want[0] -= want[2] + want[3]
        result := streams[i].result
        require.NoError(t, billing.RecordUsage(context.Background(), &OpenAIRecordUsageInput{
            Result: result, APIKey: key, User: user, Account: account,
            OriginalModel: model, BillingModelSource: BillingModelSourceRequested,
        }))
        require.Len(t, logs.rows, i+1)
        require.Len(t, userRepo.amounts, i+1)
        record := logs.rows[i]
        require.Equal(t, want, [4]int{record.InputTokens, record.OutputTokens, record.CacheReadTokens, record.CacheCreationTokens})
        amount := float64(want[0])*inputPrice + float64(want[1])*outputPrice + float64(want[2])*readPrice + float64(want[3])*writePrice
        require.InDelta(t, amount, record.ActualCost, 1e-12)
        require.InDelta(t, amount, userRepo.amounts[i], 1e-12)
        t.Logf("synthetic charge leg %d: uncached=%d output=%d cache_read=%d cache_write=%d deducted=$%.6f",
            i+1, want[0], want[1], want[2], want[3], userRepo.amounts[i])
    }
    require.NotEqual(t, logs.rows[0].RequestID, logs.rows[1].RequestID)
}

func TestNativeProviderChain(t *testing.T) {
    origin := os.Getenv("NATIVE_PROVIDER_FIXTURE_ORIGIN")
    require.True(t, strings.HasPrefix(origin, "http://127.0.0.1:"), "run through run_native_provider_chain.py")
    gin.SetMode(gin.TestMode)
    upstream := &nativeProviderHTTP{t:t, origin:origin}
    svc := &OpenAIGatewayService{cfg:nativeFixtureConfig(), httpUpstream:upstream}
    account := nativeFixtureAccount()
    account.Credentials["base_url"] = origin+"/v1"
    account.Credentials["api_key"] = "fixture-native-provider-token"
    account.Credentials["model_mapping"] = map[string]any{"fixture-public":"synthetic-basic"}
    account.Extra = map[string]any{"openai_responses_mode":"force_chat_completions"}
    for _, stream := range []bool{false,true} {
        body, err := json.Marshal(map[string]any{"model":"fixture-public", "messages":[]map[string]string{{"role":"user","content":"same synthetic request"}}, "stream":stream})
        require.NoError(t,err)
        rec := httptest.NewRecorder()
        c,_ := gin.CreateTestContext(rec)
        c.Request = httptest.NewRequest(http.MethodPost,"/v1/chat/completions",bytes.NewReader(body))
        c.Request.Header.Set("Content-Type","application/json")
        // Same client key in both calls is deliberately stripped by real Sub2API.
        c.Request.Header.Set("Idempotency-Key","same-client-key-not-forwarded")
        c.Request.Header.Set("X-Native-Tenant","untrusted")
        c.Request.Header.Set("X-Native-Operation","must-not-authorize")
        result,err := svc.ForwardAsChatCompletions(context.Background(),c,account,body,"","")
        require.NoError(t,err)
        require.NotNil(t,result)
        require.Equal(t,http.StatusOK,rec.Code)
        require.NotContains(t,rec.Body.String(),`"usage"`)
        // This is the gateway's zero-value representation, not measured zero usage.
        require.Zero(t,result.Usage.InputTokens)
        require.Zero(t,result.Usage.OutputTokens)
        if stream {
            require.Contains(t,rec.Header().Get("Content-Type"),"text/event-stream")
            require.Contains(t,rec.Body.String(),"data: [DONE]")
            var answer string
            for _,line := range strings.Split(rec.Body.String(),"\n") {
                if !strings.HasPrefix(line,"data: ") || line=="data: [DONE]" { continue }
                data:=strings.TrimPrefix(line,"data: ")
                require.False(t,gjson.Get(data,"error").Exists(),data)
                require.Equal(t,"fixture-public",gjson.Get(data,"model").String())
                answer+=gjson.Get(data,"choices.0.delta.content").String()
            }
            require.Equal(t,"Synthetic FakeHarness result",answer)
        } else {
            require.Equal(t,"fixture-public",gjson.Get(rec.Body.String(),"model").String())
            require.Equal(t,"Synthetic FakeHarness result",gjson.Get(rec.Body.String(),"choices.0.message.content").String())
        }
    }
    require.Equal(t,2,upstream.calls)
}
