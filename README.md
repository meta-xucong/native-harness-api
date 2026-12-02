# Native Harness API

Native Harness 把 Windows 上的官方文本 Harness 接入 Sub2API。服务端运行本仓库的文本 Provider 和 Native Ledger，Windows Node 使用本机授权账号执行。这个仓库独立构建和部署，节点可单独安装 Windows 客户端。

Sub2API 将它设为普通 **OpenAI / API Key** 上游，填写 Provider 的 Base URL、服务密钥和模型映射，选择 **强制 Chat Completions**。同一个 Provider 可以配置多个文本模型。Native Ledger 负责排程与任务终态，Node 的 journal 负责原任务恢复。图像生成服务由其独立仓库维护。

| 文本适配器 | 当前状态 |
| --- | --- |
| WorkBuddy | 已支持官方运行时、模型发现、原生选模和流式文本。 |
| Codex | 已有官方 CLI 和旧 managed profile 两种适配器，按各自固定版本使用。真实模型验收以对应部署的实测记录为准。 |
| Gemini | 可通过文本适配接口接入，当前无适配器。 |

- [独立部署和 Sub2API 配置](code/docs/DEPLOYMENT_CHAIN.zh-CN.md)
- [普通 Provider 的 JSON、SSE 和恢复规则](code/docs/OPENAI_PROVIDER.md)
- [模型配置与适配器扩展](code/docs/MULTI-HARNESS-CONFIG.md)
- [Native 账本初始化、旧任务迁移和回退](code/docs/NATIVE_TASK_LEDGER.md)
- [开发与回归](code/README.md)

标准文本接口支持单条 user 消息。未知用量留空。Sub2API 管理用户、分组和网关用量记录。原生 Sub2API 转发不保留幂等键，经网关重发可能创建新任务。既有部署继续沿用原 Node、profile、账本和 journal。

`blueprint/`、`docs/` 和 `audit/` 收录设计与历史验收。历史专用通道文档对应当时的跨仓方案。新部署以 `code/docs/` 的独立部署说明为准。
