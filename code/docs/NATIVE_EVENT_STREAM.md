# 增量实时流与原生事件合同

标准路径不再使用 buffered-final SSE。当前 OpenAI Provider 只提供 openai-append-v1，
将 WorkBuddy 的 v2 追加事件映射为受限 OpenAI choices.delta；发生更正时仍通过完整快照检测改写。
`native-events-v1/v2` 是 Bridge/Native Ledger 的内部持久事件合同，不是可选的外部 SSE 模式。
OpenAI Provider 不支持 `X-Native-Stream-Protocol`；显式发送该头会返回
`NATIVE_STREAM_PROTOCOL_UNSUPPORTED`。这不是原始模型 token 流，也不代表
完整 OpenAI API 兼容。
只支持既有单可信用户、未知用量不收费、固定模型绑定和唯一 Bridge 账本边界。
未验证真实账号，不以离线事件测试宣称实际 WorkBuddy 行为已验收。

## 来源与时序

Node 只发布经官方 prompt ACK 归属核验后的 root 消息投影：

- `text_delta {text}`（内部事件上传 v2）：仅表示新增的 root 文本，按序直接追加。
- `text_snapshot {text}`：**替换**全部已显示的 root 文本，可缩短、覆盖或清空。
  并非 append，不可把每次快照再次拼接。消息更正是事实，不是失败重生成。
- v2 文本事件可携带 `client_visible: true`。带客户端工具的 Node 只标记并发布首次 MCP 回复前的文本预览。旧工具任务的无标记文本继续等待权威终态。v1 快照读取保持原字段。
- `native_status {state, stop_reason?}`：running / requires_action / idle / unknown。
  stop_reason 为 end_turn / refusal / cancelled / `_codebuddy.ai/error`。
  idle、end_turn 或本地连接断开都不单独证明任务已完成/进程已退出。
- Bridge 另按真实账本事务写 `task_status {outcome,liveness,code?}` 和唯一
  `task_terminal`。只有终态事件经 Facade 重新读取、验证同任务的原生完成证据，
  才投影为 `completion`（完整受限 Chat Completion）或 `task_error {code,status}`。

Node 上传显式携带 `event_schema_version: 2`。Bridge/Native Ledger v2 源读取使用
`?format=v2` 并返回 `native-events-v2`；它可同时读取旧任务中的快照行。默认 v1 读取
保持历史合同；若任务包含 v2 delta，v1 请求明确返回 `event_schema_upgrade_required`，
不会把长 delta 历史展开成重复的大快照。旧 v1 任务仍可按原 ID 和游标回读。

尾部文本追加立即作为 delta 入队；连续 delta 保留为分段，只在发布时合并一次，避免
慢 Bridge 下对每个小片段反复复制累计前缀。非尾部 messageId 更正以最多每 0.5 秒一次的
速率发布最新完整文本，期间暂存增量，并在终态前强制刷新。Bridge、Native Ledger 和
Provider 同时限制增量累积后的 UTF-8 正文不超过 262144 字节；单条合法 delta 不会绕过
整条回复上限。

所有事件的 seq 来自 Bridge 持久日志，按任务连续递增。原始工具/凭据/路径字段、任意
vendor对象及非本任务消息不直接透传；模型输出正文不保证自动脱敏，仍可能包含用户
输入或模型生成的敏感内容。工具执行不会伪造成客户端待执行 tool_calls。

当 Adapter 已核验原生终态和进程清理时，Node 保持同一任务和执行槽，等待已排队事件按序收到 ACK，再写入并上传最终结果。每次 HTTP 请求沿用原传输超时。仅当事件发布返回 `504 BRIDGE_TRANSPORT_UNCERTAIN` 时，Node 将同一任务、领取、授权、序号及正文补交一次。Ledger 已存事件时回读原 ACK，尚未存储时按原序号入账，正文摘要冲突仍拒绝。补交失败、ACK 不匹配或缺少终态与清理证据时，保留 `pending / unknown`。该路径只处理事件交付，原生推理仍执行一次。开启 `--trace-timing` 可查看 `node.event_ack`、`node.event_ack_retry` 和排空耗时，其中仅含任务 ID、序号、类型与计时状态。

## 内部分页与身份

Facade `POST /v1/native-harness/events` 使用与非流式请求完全相同的规范 JSON
正文、冻结模型摘要和 X-Native 身份头，新增单个 `X-Native-Event-Cursor: N`。
stream 在摘要前规范为 false；模式切换不会产生第二个任务。

Bridge `GET /bridge/v1/tasks/{task_id}/harness-events?after=N&limit=8` 为不授予新执行、不创建任务的观察接口；
可按账本规则记录过期或 unknown 活性检查点。
响应字段严格为：

```
{schema_version: "native-events-v1", remote_task_id,
 events: [{seq, type, data}], next_cursor, has_more, terminal_seq: null | integer}
```

页数及字节均有限；task_terminal 独占一页，避免其完成结果投影挤出字节预算。
终态后日志不再增长。缺少旧历史、日志过期、cursor超前、日志配额耗尽都明确报错，
不补写虚构历史、不新执行、不默默丢帧。既有无事件日志的历史任务仍可非流式回放。

## 下游 Sub2 SSE 与恢复

专用 Key 的标准 `/v1/chat/completions` 配置开启后，`stream:true` 缺省选择
`openai-append-v1`，返回普通 `data:` SSE、`chat.completion.chunk` / `choices.delta`。
仅当前快照以已发文本为前缀时发送新增后缀；只有最终结果验证且与已发内容一致，
才发送结束帧及 `[DONE]`。缩短、改写或最终不一致时发送
`NATIVE_STREAM_REWRITE_REQUIRED` 标准 error 后关闭，不发送成功终止帧。
已显示文本只是临时内容，错误后需原 Key/正文/Idempotency-Key 改 `stream:false`
恢复权威结果，不自动重生任务。若请求携带 `Last-Event-ID` 或
`X-Native-Stream-Protocol`，恢复时移除这两个观察头；受支持的
`stream_options.include_usage` 可以保留，非流式恢复会忽略该选项。普通 SDK 需显式提供稳定幂等头，建议关闭自动重试。
若原生文本已作为 content delta 发出，而终态才将同一轮归类为 refusal（权威 completion
为 `content:null` + `refusal`），append-only OpenAI 流无法回头重分类；Provider 会发
`NATIVE_STREAM_REWRITE_REQUIRED` 且不发 `[DONE]`。用同一幂等键改成 `stream:false` 可读到
权威 refusal。未提前发出内容的拒答仍按标准 refusal 字段结束。
标准流的任务状态仅为 SSE 注释，普通 SDK 通常忽略，不能宣称它显示审批/unknown。
标准流只允许 `Last-Event-ID:0` 从头只读恢复；正游标在准入前拒绝。
未知 usage 不造假；只接受 `stream_options.include_usage` 开关，但不会输出伪造或未知的 usage 数值。仍仅支持单 user 纯文本。

当前 Provider 的普通 SSE 只支持 OpenAI `choices.delta`。它不输出命名原生事件、正游标回放
或原生审批状态；这些事实目前保存在内部事件账本中。`Last-Event-ID:0` 只允许标准 OpenAI
流从头只读观察既有同键任务；正游标拒绝。普通 EOF 仍不等于成功。

普通 OpenAI Provider 的观察等待默认 2700 秒（45 分钟），可配置到 7200 秒；
WorkBuddy 执行预算默认 2400 秒（40 分钟），上限 3600 秒。等待超时或断开只停止观察，
不取消或重发原生任务；同一幂等键用于只读恢复。ACP 接收仍有界为最多 65536 帧、
64 MiB 原始 stdout 和每帧 262144 字节；Native 任务事件上限为 4096 条、16 MiB，
全局事件存储 64 MiB，文本输出仍受 262144 UTF-8 字节限制。这些有限预算不保证任意
高频流必能持续到 30 分钟，超限必须明确失败并保留未知/失败语义。相邻文本 delta 会合并，
上游 SFE 与 Facade 事件游标都有限速率；正常流式内容会分批及时到达，但不是逐个 ACP 帧
原样转发，也不能保证任意速率的持续流。
单次 HTTP 写最多5秒且不超过总/请求deadline。断开只停止观察，不取消原生任务。
标准 Provider 读到持久状态为 `unknown` 时立即返回 `EXECUTION_UNCERTAIN`，保留原任务的恢复身份和槽位。关联到原轮次的 ACP v2 `idle / error` 可确认前台失败；Native 仍独立核对会话关闭回执和进程清理。
审批等待、unknown活性可通过状态事件及时看到；本流不替用户审批或宣称已停止。
反向代理必须禁用缓冲并支持SSE；不支持有界流写的transport拒绝准入。
