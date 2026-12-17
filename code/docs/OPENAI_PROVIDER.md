# 原生 Sub2API 普通 OpenAI 上游接入

Sub2API 使用标准 OpenAI / API Key 账号。Native 自己运行 Provider、Ledger 和 Windows Node。生产部署入口见 [Native Harness 独立部署](DEPLOYMENT_CHAIN.zh-CN.md)。

**范围：单可信资源域、单 Node 总槽 1、非收费试验。** 只支持一个 user 纯文本 message，非流式或标准 SSE，不是完整模型 API。真实账号、模型、用户部署与商业许可未验收。代码及测试状态见 [本次测试记录](OPENAI_PROVIDER_TESTS.md)；设计见 [蓝图](../../blueprint/NATIVE-OPENAI-PROVIDER-BLUEPRINT.md)。

## 首次设置

已有 `windows-node.json` 的用户继续选择原配置恢复，不重新登录/生成部署身份/删除 journal。新连接向导默认生成普通 provider，不再询问 Sub2API 用户或 Key 数字 ID。生成结果：

- 本机保留 `windows-node.json` 与 `deployment-identities.json`，使用原 Node 单槽及任务目录。
- 服务端配置 `native-ledger.json`、`facade.json`。`openai-provider.json` 是无秘密的操作说明。
- 新 Facade 是 `ingress:"openai"`、默认 `wait_seconds:2700`（45 分钟，上限 7200 秒）；owner 是固定 provider 资源域，不是终端用户。新生成的 WorkBuddy target 执行上限默认为2400秒（40分钟，最大3600）；Codex和旧非Provider配置仍为120秒。缺省 ingress 的旧 Facade 仍走原私有合同及 10 秒默认等待。
- 所有准入默认关闭。账号/官方资产/模型绑定由已有本机流程核验；生成文件不会部署、创建密钥或调用模型。

已有服务器可由操作者为同一 source/ledger/owner/binding 配置另一个普通 Facade 入口，不把 source/owner/ledger 换掉当作恢复。旧专用操作的 key 映射不同，仍通过原入口恢复。不要运行第二个 Node 操作同一资源域。

## 服务端配置

使用本仓库 [Native Ledger](NATIVE_TASK_LEDGER.md) 和 Facade。首次部署从生成的 `native-ledger.json` 初始化空账本；已有部署用原账本启动。旧 Bridge 快照使用显式迁移命令读取。

在服务的受控环境中配置原有 `NATIVE_BRIDGE_SOURCE_TOKEN` 和 `NATIVE_FACADE_TOKEN`，两者必须不同；Node 使用独立的 `NATIVE_BRIDGE_NODE_TOKEN`。工具不生成、保存、打印或复制密钥。

```sh
cd native-harness-api/code
PYTHONPATH=src python -m native_harness_api.runtime facade --config /operator/path/facade.json
```

配置示例为 `code/examples/openai-provider-facade.example.json`。Provider、Ledger 和 Node 应使用同一份部署生成的模型绑定。准备就绪后显式开启 Ledger 的 `harness.accepting_new` 和 Facade 的 `accepting_new`，Node 沿用原配置及本机授权。

Facade 只监听 `127.0.0.1:8790`。用 [Native 反代片段](../deploy/native-harness.nginx.example.conf) 提供容器可达的 HTTPS，流式时关闭代理缓冲。完整响应预算默认 45 分钟，可配置至 2 小时。调用端和中间层应覆盖该预算，代理空闲超时须超过 15 秒的保活间隔。观察超时或断线后先查原任务；已受理任务仍按原授权收尾。普通 Sub2API 不透传 `Idempotency-Key`。

## 原生 Sub2API 管理界面

已按 `Wei-Shaw/sub2api@6b4b37db43443b5e88e424fe3c69602cc3810dfb` 核查：

1. 新增普通 **OpenAI / API Key** 账号，而不是 OAuth 或 Native 自定义渠道。
2. Base URL 填操作者配置的 `https://<provider-host>/v1`；API Key 填该服务的 `NATIVE_FACADE_TOKEN` 值，不是 Bridge token 或下游用户 Key。
3. 使用已有 **Force Chat Completions** 模式，对应 `extra.openai_responses_mode="force_chat_completions"`。否则默认可能走尚不支持的 Responses。不要误填国产渠道的 `credentials.api_protocol`。
4. 模型映射目标设为这个 Provider `GET /v1/models` 实际列出的别名。`codex-local` / `workbuddy-local` 只在自己确实配置该别名时可用。
5. 使用独立可信试验账号组、避免 failover，调用端关闭自动重试。不要把未知 token 显示为零理解成真实免费用量或开启收费。

不需要 X-Native 头。Provider key只能识别固定资源域，不能识别下游用户；客户端 user字段和自填身份header不能提供多租户隔离。不要用静态header override塞一个公共 Idempotency-Key，否则不同请求会相互冲突。

`GET /v1/models` 仅查询配置，不调用模型。普通 Sub2API 的“测试账号/探测能力”可能实际发起模型请求，只有用户明确准备好后自行操作。不要用它冒充无推理预检。

## 请求与流式

```json
{
  "model": "<真实配置的别名>",
  "messages": [{"role": "user", "content": "你的请求"}],
  "stream": true,
  "stream_options": {"include_usage": true}
}
```

支持 n缺省或1；stream缺省/false返回JSON。未知参数、system/developer、多轮、tools、图片/音频、采样参数返回400，不静默忽略。`/v1/responses`为404。

### WorkBuddy 文本兼容

在使用固定 WorkBuddy Node Harness 的部署上，可在 Native `facade.json` 的普通 OpenAI 入口设置 `"workbuddy_chat": true`。升级 Facade、Native Ledger 和本机 Node 后再启用。原来的 404token 用户 Key、Sub2API 普通 Provider、WorkBuddy 登录及模型别名继续使用。

固定 AgentServer 执行路径在 `session/new` 前等待 WorkBuddy 自己的受管 Product 初始化。本地账号快照和凭据存在状态可用于显示登录信息。远端 Product 拒绝该凭据或官方刷新失败时，Native 在 `auth/status` 阶段返回脱敏分类，尚未创建会话或发送提示词。确认拥有的进程全部清理后，使用既有 `PRE_PROMPT_ABORTED` 回执收尾。已有任务仍按各自原授权和回执恢复。

- `max_tokens` 和 `max_completion_tokens` 接受正整数。两个字段同时给出不同值会拒绝。原值冻结在 Native 任务摘要内，本机按官方 `CODEBUDDY_CODE_MAX_OUTPUT_TOKENS` 设置进程级上限。固定包把该值钳在 100000 内，并与模型上限取较小值。它约束 WorkBuddy 的底层模型请求，不能当作包含多次内部调用或推理在内的整轮精确 Token 和扣费上限。 [WorkBuddy 官方环境变量](https://www.workbuddy.cn/docs/cli/env-vars)
- 有效上限相同时，常驻模式继续复用同一个宿主。改变有效上限时，确认原宿主清理后再启动新宿主，然后领单。无上限请求沿用之前的默认行为。
- WorkBuddy 确认原轮次因上限停止、有文本且进程清理成功时，JSON 和 SSE 返回 `finish_reason: "length"`。SSE 完成后发 `[DONE]`。上限终止但无文本时返回明确问题，缺失终态或清理证据仍按原规则处理。
- 支持纯文本 `system`、`developer` 和多轮历史，将原消息内容和角色写入一次原生 prompt 的会话记录。WorkBuddy 自带规则仍生效，角色记录属于输入上下文。`store: false` 表示不用存储式 completion，Native 自身的任务记录仍照常保留。
- 启用 WorkBuddy 文本兼容时，OpenAI 请求体最大 1 MiB，WorkBuddy 规范化请求最大 768 KiB，最多接受 256 条历史消息。上下文、系统说明和工具定义均参与 UTF-8 JSON 字节计算。任一字节限制超出时在建单前返回 HTTP 413 `BODY_TOO_LARGE`。模型的 Token 窗口与 WorkBuddy 自带上下文另由原生 Harness 决定。
- 扩容时先更新 Windows Node，再更新 Native Ledger，最后更新 Facade。三者可沿用原配置、账本、任务 ID、幂等键和 journal。维持原单槽，原生 Sub2API 和 DSH 继续使用现有配置。已有旧任务可照常回读。
- 默认的文本兼容模式对客户端函数返回 `CLIENT_TOOLS_UNSUPPORTED`。需要 DSH 工具回合时，在同一 Native Facade 上另设 `"workbuddy_client_tools": true`。两项开关均为 Native 配置，使用原 WorkBuddy 登录、404token 用户 Key、Sub2API Provider 和模型映射。

### WorkBuddy 客户端工具回合

在 SDK 声明支持 `codebuddy.ai/disallowedTools` 时，Native 对接收客户端工具的 WorkBuddy 会话禁用内置 `Bash` 和 `PowerShell`。DSH 通过原会话的 MCP 目录提供和执行工具。普通 WorkBuddy 会话沿用原生设置，工具授权仍核对同一会话、轮次、调用 ID 和参数。

固定 AgentServer relay 可以让首轮的单个小型 MCP 工具直接进入首个模型请求，省去为该工具执行的 `ToolSearch`。多工具目录、超过 8 KiB 的单工具定义以及工具结果续接继续使用延迟加载。直接声明工具沿用同一 `allow_once`、结果回传和收尾合同。WorkBuddy 无公开正文时，标准 SSE 等待真实工具提案，内部推理、目录搜索和 MCP 收据继续留在本机。 [腾讯 WorkBuddy MCP 延迟加载](https://cloud.tencent.cn/document/product/1831/137039)

Native 通过 WorkBuddy 官方 ACP 的 `session/new.mcpServers` 挂接本机临时 MCP 服务。它公布本轮 DSH 的函数和参数 schema。WorkBuddy 的 `tools/call` 只登记提案并返回交接回执。原生轮次结束、会话关闭、进程清理和账本写入得到确认后，Provider 才返回带稳定 ID 的 `tool_calls`，由 DSH 执行工具。流式请求可以提前收到首次 MCP 回复前已产生的正文。首次 MCP 回复开始后，Node 停止发布本轮文本预览，避免回显内部交接信息。工具终态只发送一次 `tool_calls` 和 `[DONE]`。旧任务中没有可见性标记的工具正文仍等待权威结果。 [ACP 会话与 MCP](https://agentclientprotocol.com/protocol/v1/session-setup) · [MCP 工具协议](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)

流式和非流式观察一旦读到 `liveness=unknown`，即返回已受理的 `EXECUTION_UNCERTAIN`。流式错误不带 `[DONE]`。原任务及槽位继续按原账本执行恢复规则。正常运行的任务仍使用配置的长等待时间。工具预览的 v2 事件字段需要 Native Ledger 和 Facade 先支持，再更新 Node。

如果 WorkBuddy 发起 `session/request_permission`，Native 核对同一会话和官方轮次的完整 `tool_call_update` 通知。固定 beta.16 在该通知保留 `toolCallId`、`rawInput` 和工具全名，Native 也接受同样完整的 `tool_call`。调用 ID、临时 MCP 服务的完整工具名、已通过鉴权读取的目录和完整参数一致后，Native 才选择一次 `allow_once`。权限请求先到时最多等待 1 秒，等待期间 MCP 拒绝提案。已结束或证据冲突的工具调用无法再次授权。授权只允许 WorkBuddy 把提案送到本轮 Native 临时服务，DSH 仍负责实际执行。证据缺失、沙箱审批或只有永久选项时，Native 取消当前轮次。收到官方终态、关闭和进程清理证据后返回 `CLIENT_TOOL_PERMISSION_DENIED`，否则保留未知状态。 [WorkBuddy MCP 权限规则](https://www.workbuddy.cn/docs/cli/permissions#mcp-工具)

WorkBuddy 可在工具事件或权限请求中使用 `DeferExecuteTool`，其 `rawInput` 为 `{toolName, params}`。Native 解析两侧已明确标记的调度封装，按该轮临时 MCP 服务的完整工具名和内层参数核对。授权仅适用于内层工具。权限请求可带 `traceId` 和 `timestamp` 等已识别的显示元数据。沙箱相关元数据和未知权限字段仍拒绝。完整输入后的部分替换会暂停授权，直到收到新的完整证据。相同调用 ID 的两份完整输入冲突时拒绝授权。本机诊断保存具体拒绝分支，不保存原始参数。

DSH 回传 `role: "tool"` 后，Native 以原模型、资源域、原调用 ID、函数名和参数核对已提交的工具提案。同轮独立授权的提案随原生终态入账，每轮最多八条。Provider 逐条交付，每条使用稳定 ID，单条和首条继续使用旧 ID 形状。前一条结果回传后，后续已入账的提案通过只读响应交付，无新任务和用量。最后一条结果回传时，整组结果及调用顺序经过核对后才开始模型续接。同一调用 ID 的相同完整续接复读同一个任务，改动内容返回冲突。重复 MCP 提案共享一个结果。Native 只交付提案，DSH 执行函数。首次请求仍遵循普通 Sub2API 的观察和幂等边界，跨独立请求或客户端自行重跑无法保证去重。

DSH 紧随工具结果附加的标准时间提示作为续接上下文保留。首次执行使用已冻结的完整请求。同一调用 ID 的回放允许更新这一条时间提示，正文、工具结果或参数发生改变时仍返回冲突。普通用户消息开启新请求。

支持 `auto`、`none`、`required` 和指定函数。已确认的工具失败沿用原代码，并在权限拒绝时附带约定原因。已发出 SSE 的请求先发送错误帧，再发送传输结束标记 `[DONE]`，避免网关把已知错误改写为断流，错误流没有成功结束原因或用量。复读已确认的工具失败返回 HTTP `422`。`strict: true`、非函数工具和非文本工具结果未纳入这一合同。工具定义和历史也受原请求大小上限约束。WorkBuddy 原有本机工具和审批沿用既有规则。

固定 WorkBuddy Node 的 DeepSeek-V4.1-Flash、GLM-5.3-Flash 路由每个 Native 请求创建一个新会话。`usage_update._meta.usage` 的 `codebuddy.ai/messageId` 按会话和轮次关联完整 `agent_message` 上的 `codebuddy.ai/modelRequestId` 或其同值别名 `codebuddy.ai/llmMessageId`，从同一个模型请求取得 `responseModelId`。`agent_message.messageId` 是显示消息身份。按模型请求去重后，逐笔分项与同轮会话终态快照核对。

原生选模、逐笔实际模型、原生终态、会话关闭与进程清理均确认，且各项 Token 对账一致时，Native Ledger 在终态 `usage.requests` 保存每笔的脱敏请求标识、实际响应模型和四项 Token。缺少响应模型、模型与计价路由不同、子代理或计数冲突时保留 `unknown`。固定 SDK 在上游模型与请求 ID 相同以及上游未报告模型两种情况下都可能省略 `responseModelId`，此时按选模值计价会失去可核验性。缓存命中使用原始命中和明细。通用缓存读字段的零值可能与真实命中不同。

已核对用量随每个请求的终态入账。非流式响应含标准 `usage`，流式请求设置 `stream_options.include_usage=true` 时，在结束原因之后、`[DONE]` 之前发一条 `choices: []` 的用量帧。`prompt_tokens` 包含缓存读写，`prompt_tokens_details.cached_tokens` 与 `cache_write_tokens` 各自表示缓存读和写；计价的未命中输入为 `prompt_tokens - cached_tokens - cache_write_tokens`。工具提案与工具结果续接属于两个 Native 请求，各发各自的用量。同键回读复用已入账结果。历史 `unknown` 结果仍省略 `usage`，也不填零；若下游显示零，需以有无原生回执为准。

下游请求必须带`stream:true`才会获得SSE；请求`stream:false`仍返回JSON，Provider不会强制改变OpenAI响应形状。WorkBuddy 对尾部追加内容发 v2 `text_delta`，经 Bridge 增量事件页投影成标准`choices.delta`；发生更正时使用完整`text_snapshot`，仍执行前缀检查。事件到达后，Provider每250ms观察一次并输出；无新正文时最多每15秒发注释保活。它不是厂商原始token流。Native 每任务最多保存4096条、16 MiB事件，事件存储总量64 MiB；ACP读取最多65536帧/64 MiB，单帧262144字节；最终文本仍有262144 UTF-8字节上限。Native reducer避免每个小chunk反复拼接整段文本，事件泵会合并尚未发送的相邻增量。执行配置默认40分钟，上限60分钟；Provider默认观察45分钟，最大2小时。客户端断线或观察等待结束不会取消/重发任务，同一幂等键可只读恢复。上述都是明确的有限预算，不代表任意高频输出都保证持续30分钟。快照缩短/改写或最终不一致时返回`NATIVE_STREAM_REWRITE_REQUIRED`错误然后关闭，无finish_reason、usage或[DONE]。终态验证成功才输出stop与[DONE]。普通 SDK 可能隐藏注释心跳。工具审批仍在本机，不会自动放行。原生Sub2API可能追加截断错误，不应把EOF或临时文字当完整成功。

原版 DSH 的空闲计时只认解析后的流事件。WorkBuddy 兼容入口识别到 `deepseek-harness/` 客户端时，流打开后若连续 5 秒没有正文和终态，就在 `delta.reasoning_content` 发首条 Native Harness 等待状态。此后每连续等候 20 秒再次发送。这样大请求在中间层缓存角色帧和注释时也能较早收到首个可解析帧。状态独立于正文、工具、账本事件和用量。若会话历史带回这些状态，入口只移除自己固定格式的等待状态，再照常核对会话历史和工具调用。换用普通 HTTP 客户端读取同一次续接时也适用。

当已流出的 `choices.delta.content` 在权威终态被归类为 refusal（最终 `content:null`、另有 `refusal`）时，append-only 流无法改回 refusal 字段；此情况明确以 `NATIVE_STREAM_REWRITE_REQUIRED` 且无 `[DONE]` 结束，同一幂等键改用 `stream:false` 读取权威拒答。尚未流出文本的拒答可正常输出 refusal 字段。

## 重试与恢复限制必须保留

**原生 Sub2API普通raw CC不透传 Idempotency-Key。** 因而每次上游HTTP尝试都是新operation，包括网关/SDK重试。Bridge只保证同operation恢复，不保证整条普通网关路径exactly-once。相同prompt不能被偷偷合并。

- Provider自身不重试提交、不切渠道，不新增执行队列。
- `HTTP 409` 可表示受理前拒忙，也可表示已受理任务的观察冲突。直接调用 Provider 时查看 `X-Native-Accepted`。常见 OpenAI SDK 会自动重试 409，应显式设 `max_retries=0`。
- 观察超时/断线不会取消已接收任务。经原生Sub2API失败后，**不要认为重发就会恢复同一任务**；未决时先检查本机/Bridge状态，不能换key或删journal“解锁”。
- 直接访问Provider且保留同一Idempotency-Key时，stream/user/include_usage不影响执行摘要，可改stream=false读取原任务最终结果；换正文/model会409。节点离线、当前binding下线或准入关闭不阻断已完成任务回放。结果过期410，不重新生成。
- 直接流只读重放可携带`Last-Event-ID:0`及同key；缺任务不创建。正游标不支持。普通Sub2API不提供这个端到端恢复保证。

## 单槽忙时响应

新请求遇到 Native 的单个执行槽已被占用，或在进入账本前遇到 Provider 的源端访问冲突时，返回 HTTP `409`、`PROVIDER_BUSY` 和 `X-Native-Accepted: false`。该请求没有生成新任务。正在运行的任务可继续输出和提交结果。节点实际不可用时继续返回 `503`。

已受理请求遇到同进程的源端读写锁竞争时，继续在原观察时限内按同一任务和事件游标读取；SSE 等待期间继续发注释心跳。实际账本错误或超时仍按观察错误处理。这条路径只读，不重新提交任务。

Facade 为每次已鉴权的 Chat Completions HTTP 调用生成 `X-Request-ID`。该 ID 用于关联日志，与幂等键和任务 ID 独立。`native_provider_http` 的 `busy` 事件用 `facade_source_io` 标识 Facade 读写锁冲突，用 `ledger_execution_slot` 标识账本执行槽已满。`dsh_progress_written` 记录首条等待状态写出的时间。`stream_closed` 记录同一次调用关联的任务、关闭原因和 `[DONE]` 是否写入 Facade 的响应连接。写入成功表示 Facade 已向下一跳写出，DSH 的最终收包要以客户端证据为准。

## 许可与未验证项

Codex官方 App Server认证说明限制商业/托管用途；本机复用登录、开源许可或技术调用成功都不是404token商业转供授权。WorkBuddy条款和第三方许可证需分别核定。本轮不提取认证凭据、不调用厂商内部接口、不运行真实模型、不部署生产、不开放收费。

观察循环与HTTP写出共用同一截止时刻，末尾错误flush预留在预算内，不加额外1秒。Bridge单次IO仍使用既有有界超时，正在进行的IO可能晚于观察截止才返回；这不是端到端硬实时deadline。预算用尽或客户端已断开时可能只收到不完整EOF，没有成功finish/[DONE]，不代表任务取消。
