# Native Harness WorkBuddy Node 版

这是本地派生客户端。运行固定官方 Agent Harness beta16 的 Node 应用，并对官方 Product 配置中的空白 `enterpriseId` 应用一处兼容补丁。完整包包括 Python、Node、Harness、锁定依赖及原生资源，资产身份与原 SFE 版分开。

新版 `workbuddy.public-node.v2` 使用腾讯签名 WorkBuddy 5.11.3 Windows 包中的 SaaS CLI Product，和同一发行物的 WorkBuddy Host 版本及 CLI 2.176.0 身份参数。模型选项由官方 Harness 的会话回读提供。原 `workbuddy.public-node.v1` 配方及其资产校验继续支持原配置与任务恢复。

构建时将 TypeScript 声明及其映射集中到 `assets/harness.declarations.zip` 和 `assets/node.declarations.zip`。有标准相邻映射注释的 JS 可将其 source map 内联到末尾注释，仍支持 Node 源码堆栈和 Inspector。每次执行从内联形式还原原始 JS 和 map 字节，逐项核对全部资产哈希及原固定树摘要。执行逻辑、许可证、模型绑定和旧账本格式保持原样。新版客户端继续支持完全展开及保留独立 map 的资产目录。

在 Windows 上完整解压到新目录，先运行 `Client.cmd verify-assets`。双击 `Client.cmd`，输入本工具原 WorkBuddy profile 的完整路径，或执行：

```powershell
.\Client.cmd recover --profile 'D:\原部署\profiles\workbuddy-managed-...'
```

恢复沿用该目录内由 WorkBuddy 保存的登录，官方组件可能续期并写回状态。此前登录未确认的 profile 会在本机终端显示恢复到的账号，再由你确认。成功后可用 `Client.cmd models --profile "<原绝对路径>"` 查看目录。这一步只创建和关闭一个空会话。

若 profile 因执行中断处于 `execution_unknown`，仅当本地已有目标配置含有该 profile 的冻结 binding 时，才能用该 binding 指纹无扫码核对当前账号：

```powershell
.\Client.cmd recover --profile "<原绝对路径>" --known-target-config "<已有 windows-node.json 绝对路径>"
```

此操作只读取官方账号和 Product 状态，不建立 session、不选择模型、不发 prompt，也不查询或释放旧任务；匹配失败时 profile 继续保持未知。失败时只输出固定 setup 阶段、错误类别、清理布尔值与首个失败帧的脱敏结构。原账本和 journal 必须原样保留。普通 `unknown_retained` 登录恢复仍由你在终端确认账号。

恢复会持有原 profile 锁。进程清理未知或上次恢复中断的 profile 需保留现场。若结果提示清理未确认，保留窗口。

已有部署可执行 `Client.cmd start --config "<原 windows-node.json>"`，对原 journal 做一轮恢复。该命令可向原 Bridge 回传已有结果，不取新任务。请保留原 source、ledger、owner、data_dir 和部署身份，避免同时启动第二个 Native Node。

发送前失败的 `PRE_PROMPT_ABORTED` 回执需要配套 Bridge 支持。它沿原任务授权提交，须有会话未申请或已关闭以及受管进程清理证明。缺少这些证明的历史任务仍处于未知状态。

本机失败诊断保存在 `data_dir/native-evidence/sfe-evidence.sqlite` 的 `protocol_diagnostics` 表中。它按执行授权保存首个失败帧的类别、已知方法、数字错误码或缺失的回执字段名。诊断不包含原始帧、提示词或凭据。任务终态仍以原生回执和清理证据为准。

WorkBuddy 启动前的固定资产校验失败也会在该表记录 `asset_verification_failed` 和固定原因码。校验拒绝且 profile 锁正常释放后，Node 沿原授权提交 `PRE_PROMPT_ABORTED`，收到 ACK 后可继续接单。

外层帧诊断分为 `invalid_utf8`、`invalid_json`、`invalid_frame_structure` 和 `invalid_jsonrpc_version`，仅保存类别。历史 `invalid_frame` 记录继续保留。

新任务需要由 `Client.cmd models --profile "<原路径>" --target-model "<实际 ID>" --public-alias "workbuddy-..."` 导出的 v2 target。它会产生新的 binding。使用原部署身份及 data_dir 生成匹配的隔离部署配置，并保持准入关闭。获得账号、模型、prompt 和费用许可后，才可显式启动 `Client.cmd node --config "<隔离环境的 windows-node.json>"` 并提交实际模型请求。Ctrl+C 可停止本地 Node 观察。

目录读取若未获得模型目录，但官方账号/Product 回读与本机进程清理已确认，只报告目录不可用并保留已确认的账号状态；不会把空目录当成成功或重复请求。账号/Product 或进程清理无法确认时仍隔离 profile。

Windows Named Pipe 可由 `Client.cmd models --named-pipe --profile "<原路径>"` 显式选择。与 `--target-model` 和 `--public-alias` 搭配时，导出使用 `workbuddy.public-node.pipe.v1` 的 target。该 target 用固定版腾讯 `createClient()` 通过本机命名管道连接受管官方 Harness，按官方示例使用一次性的管道 bearer。它沿用原 profile 认证和现有状态机。连接丢失保留未确认状态，无自动重连重发。旧 target 继续按原配方执行，已受理任务继续从原 journal 只读恢复。

既有 task 的恢复继续使用原冻结 binding 与 journal；未知任务仍占原槽。配置说明见同目录的 MULTI-HARNESS-CONFIG.md 和 OPENAI_PROVIDER.md。来源与锁文件见 assets/harness。

该 ZIP 供本机验收。包内保留各组件的许可和原始元数据，Windows sandbox 上游包标记为 `UNLICENSED`。
## AgentServer 用量客户端

发布清单的 `kind` 为 `native-harness-windows-workbuddy-agentserver-client` 时，使用固定的官方 `0.2.0-snapshot-de2aaa6c1aa9e269fdfa7f6c33b8ca1a7c4bf140` Node 运行时。`Client.cmd verify-assets` 可先核验本地资产。`models` 输出的目标使用 `workbuddy.public-node.agentserver.v1`，作为显式的新适配器绑定。旧配置继续指向原适配器和资产目录，其 journal 按原路径恢复。

新适配器通过本机 Named Pipe 的同一 WorkBuddy 执行进程订阅 `AgentServer` 原始模型事件。响应模型和四类 Token 绑定到当前已接受的 ACP 轮次，缺报、冲突或订阅缺失时用量留待核对。新适配器目前为每个任务启动独立执行进程。真实 WorkBuddy 账号与计费需要单独验证。
