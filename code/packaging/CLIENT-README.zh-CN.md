# Native Harness Windows 本地客户端

这是用户自行连接 WorkBuddy 账号的原生客户端，不读取现有 WorkBuddy 桌面登录文件、不提取 token，也不直接访问厂商内部模型接口。模型由官方公开 Harness 程序运行；不要求安装系统 Python/Node。

## 最简单用法

解压到固定目录后，双击 **Client.cmd**。不用安装系统 Python/Node，也不用手工拼登录、模型和配置命令。

- **已有部署**：第一次选择原 `windows-node.json`，之后双击直接启动同一 Node。不要新建配置替代旧 journal，也不要同时开两个 Node。
- **全新部署**：按向导由你在官方页面登录并核对账号；程序保留本工具的 profile，读取一次官方模型目录，再让你选模型。需要你提供服务端 Bridge 地址和 Sub2API 数字 user/key ID 等实际接入信息，不能凭空生成这些信息。
- 新配置在 `connection/`，准入默认关闭。按部署说明把其中三份服务器配置交给对应服务；其余文件留本机。服务端接好后再次双击。Node token 若没有环境变量，每次只在终端隐藏输入，不保存。

这是与 WorkBuddy **同账号独立登录**，不是复用 GUI 登录态。不能保证登录一直有效，也没有验明真实积分/配额归属。启动器不会发测试 prompt；请你确认账号后自行发送一个最小请求验收。

网页登录完成后，终端交接提示可能由官方自动结束；随后按终端要求核对账号即可。
若官方登录暂时报错，程序会保留同一次登录，最多再观察 30 秒，不重新登录。
到期仍不明确会保留 unknown profile 并退出，不应当作登录成功或安全重试依据。
进程已清理且失败 profile 的隔离记录已保存时，程序会明确失败退出，不再永久卡住终端。

升级包不要覆盖/删除原 profile、connection 或执行数据。可用 `Client.cmd start --config "原 windows-node.json 的绝对路径"` 继续原部署；配置中的资产路径应指向对应版本的实际目录。取消、登录过期或 unknown 时不会自动换账号、另建 profile 或重跑任务。

## 高级 CLI（原有入口保留）

1. 将整个 ZIP 解压至本地固定磁盘的普通目录。保留 `runtime`、`assets`、`src`、`tools` 的全部文件，不只复制 EXE。不要覆盖已有 profile 或数据库。
2. 命令行运行 `Client.cmd verify-assets`，检查全部固定官方资产。

   含 `assets/node.tools.zip` 的 WorkBuddy Node 包在执行 npm、npx、Corepack 或手动安装脚本之前，会完整核验该归档。工具入口仍在包内 Node 目录，普通任务启动只校验运行所需的资产。`verify-assets` 同时校验工具归档。Windows 的 npm 和 npx 入口固定使用包内版本。
3. 阅读 `Client.cmd login --explain`，再运行 `Client.cmd login --profile-parent "C:\你的专用账户父目录"`。父目录须已存在；程序会新建受限 profile。由你在官方页面认证，浏览器可能使用默认浏览器已有网站会话，请核对正确账号。程序不会从旧 WorkBuddy 目录迁移凭据。
4. 单独运行 `Client.cmd models --profile "刚创建的profile绝对路径"`。该动作验证当前账号并新建空会话读取模型目录，不发送prompt；完成关闭后才显示可用模型ID。选择一个或多个明确模型ID，不使用auto/default。节点配置的 `bindings` 支持最多32个别名映射，同一个登录profile、Node进程和journal共享一个执行槽，按请求模型选择并逐次实时回读验证。不要每个模型启动一个Node或复制profile。旧单个 `binding` 配置仍可使用，但不能和 `bindings` 同时填写。
5. 服务端先按本包 `DEPLOYMENT_CHAIN.zh-CN.md` 配置 VPS Bridge + Facade + Sub2API，并生成匹配的 `windows-node.json`。Windows 不运行对公网服务的 Facade、不开放入站端口；Node 仅出站 HTTPS。复制服务端生成的节点配置，确认本包 assets 路径和本地 profile 路径准确。Windows 只设置 `NATIVE_BRIDGE_NODE_TOKEN`，不复制服务端 Source/Facade secret，更不能填 WorkBuddy token。先运行 `Client.cmd preflight --config "节点配置绝对路径"`，再 `Client.cmd node --config "节点配置绝对路径"`。真实模型身份/账号仍由每次原生执行实时校验。

`client-config.example.json` 是字段说明，不是已经匹配服务端的可用配置；owner 必须形如 `user-7` / `key-9`，不能填裸数字或 API-key 字符串。

真实渠道还需要相匹配的 Bridge 与 Sub2API 实现和配置，不能仅把 ZIP 当作已部署的 404token 服务。当前只提供单可信用户、单槽、单 user 文本、专用路径非流式、标准路径 OpenAI append-only SSE、非收费试验；原生事件增量保存在内部账本，不作为命名事件 SSE 对外提供。不支持多租户安全隔离，也不保证厂商商业转供许可。需要人工审批的原生工具请求会被拒绝，不自动全权批准。

取消、超时、登录不明、进程清理不明或已有未决 journal 时，不要删目录、重建操作或自动重试。保留现场，只恢复同一任务的已有证据。模型用量未知时不伪造 token 数。

开发测试与用户真实账号/模型验收分开记录。下载包和模拟测试通过本身不证明真实登录、模型输出或 Sub2API 生产端到端已经验收。不要把上游返回的模型自述当作模型绑定证据。

## 第三方许可

完整保留官方 SFE 包的 `assets/sfe/package/LICENSE`（Tencent CodeBuddy MIT）、Node 发行包中的 `LICENSE` 及全部随包文件、Python 的 `runtime/LICENSE.txt`。软件分发许可不等于账号配额可向第三方商业转供；服务条款和账号授权需单独遵守。

标准 `/v1` 接入需服务端显式开启 `standard_api`，每次调用仍需稳定 Idempotency-Key；不是完整通用 provider。`stream:true` 缺省为 `openai-append-v1`，可被普通 OpenAI SDK 消费：内部 v2 追加事件直接映射为 choices.delta，完整快照只在通过已发文本前缀检查后发送新增后缀。若原生改写/缩短或最终不一致，报 NATIVE_STREAM_REWRITE_REQUIRED 后关闭而不发 [DONE]，须原 Key/正文/幂等键改 stream:false 获取权威答案，不能换键重生。Provider 不支持外部 `X-Native-Stream-Protocol` 命名事件流；显式发送该头会返回 `NATIVE_STREAM_PROTOCOL_UNSUPPORTED`。任务状态只以普通 SSE 注释提示，SDK 通常不显示。标准流只支持 Last-Event-ID:0 从头只读恢复；正游标拒绝。idle、EOF、断线均不代表完成。内部事件合同和代理禁缓冲要求见 NATIVE_EVENT_STREAM.md 及部署说明。


混合 WorkBuddy/Codex：本包也包含 Codex 适配器轻量工具，但不携带 Codex 官方资产。分别解压两个选择包，从各自入口登录、导出 target，合并到同一 v2 配置，各 target 指向其实际资产目录。只启动一个共享 Node，沿用同一持久数据目录和执行资源身份；不要启动第二个槽位。详见 `MULTI-HARNESS-CONFIG.md`。
