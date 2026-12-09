# 通用本机配置（v2）

这是 `harness_local_trial` 配置生成接口。WorkBuddy 和 Codex 可以共用一个 Node、一个 journal、一份证据库。原 `workbuddy_local_trial` 运行配置继续兼容。

## 生成输入

`prepare_native_deployment.py --spec specification.json --output new-configs` 接受以下精确字段：

- `schema_version`: 整数 `2`。
- `bridge_origin`: Windows 可达的 Native 节点 HTTPS origin，沿用原规格字段名。
- `user_id`、`api_key_id`: Sub2API 实际用户/专用 Key 数字 ID。
- `bridge_data_dir`: Linux Native Ledger 状态目录，沿用原规格字段名。
- `windows_data_dir`: 本执行资源原来的 Node control 目录。迁移时必须原样沿用，不能换目录解除未知任务。
- `targets`: 1 至 32 个 `{recipe, binding, assets_root}` 对象。不同 Harness 不是不同 Node。

普通 OpenAI Provider 规格把 `user_id`、`api_key_id` 替换为 `"ingress": "openai"`。向导和 [Provider 说明](OPENAI_PROVIDER.md) 使用这个形式，由 Sub2API 自己管理下游用户和 Key。

普通 OpenAI Provider 新配置的 `windows-node.json` 会仅为 WorkBuddy target 生成 `target_execution_timeouts`，默认 2400 秒；Codex 及旧非 Provider 配置继续使用全局 `execution_timeout:120`。每个 WorkBuddy target 可在配置中单独调至最多3600秒。Facade 的普通 OpenAI 观察等待默认2700秒、最多7200秒；这是HTTP观察时间，不取消超时前已接受的任务。实时反馈沿用现有有界路径，快速快照会合并；当前 Native/Bridge 帧和事件上限不保证高频逐帧输出覆盖整个执行时限。

每个 target 的 `recipe` 使用 `native_harness_api.harness_registry.make_recipe` 构造，`binding` 使用 `binding_for(recipe).wire()` 得到。生成器验证完整配方与四字段 Binding 的精确对应，不按 alias 或 model 显示名猜测执行目标。

`profile_path`、`profile_id`、`account_fingerprint` 必须来自本工具创建且用户确认身份后的本机 profile 元数据，不能猜测或使用示例指纹。新 `codex.user-cli.v1` 的 profile 是本工具自己的 sidecar，不是已有 `CODEX_HOME`。WorkBuddy 由受控 profile 的目录身份及 `expected_account_digest` 提供；Codex 由自己的受控 profile 和公开 account/read 身份确认提供。不要读取、复制或粘贴原生 `auth.json`、token 或账户密码。正常 token 刷新不改配方；重新认证或切账号创建新的 profile ID，再生成新的 Binding。

`native_model` 来自相应 Harness 的模型发现结果，`public_alias` 分别以 `workbuddy-` 或 `codex-` 开头。资产、协议、产品和策略常量由静态 registry 提供，不能自行填写另一个版本冒充兼容。新已有 CLI 配方额外冻结 `cli_path`、`cli_sha256`、`codex_home`；`assets_root` 仅为所选 CLI 父目录，不能按旧 managed 包的归档资产解释。

## 从旧部署迁移

先停止旧 Node，保留现有账本、Sub2API 状态和原 Node control 目录，再执行：

```text
python tools/prepare_native_deployment.py --spec specification-v2.json --identities old-configs/deployment-identities.json --output new-configs
```

`--identities` 复用原 source、ledger、workspace、node、executor 等身份。新输出目录必须不存在；工具不会覆盖旧配置，不启动程序、不登录、不推理、不部署。所有准入开关仍关闭。仅更换模型或 Harness 时也不要重造这些部署身份。

输出中的 `windows-node.json` 和 `deployment-identities.json` 留在本机。服务端使用 `native-ledger.json` 和 `facade.json`。普通 Provider 的 `openai-provider.json` 提供配置说明，旧专用入口的规格仍生成 `sub2api.native-harness.yaml`。这些服务端文件只接收模型 Binding，原 profile 与账号继续留在 Windows。已受理操作按原 journal 和证据恢复。旧账本的快照迁移另见 [Native Ledger](NATIVE_TASK_LEDGER.md)。

## 不手算 WorkBuddy target

在用户已登录并确认身份的 WorkBuddy 包中，先运行 `models --profile C:\Profiles\实际profile` 查看官方目录。选定模型后运行：

```text
Client.cmd models --profile C:\Profiles\实际profile --target-model 实际模型ID --public-alias workbuddy-自定义别名
```

它再次创建并关闭一个空目录会话，不发送 prompt。只有本次官方目录包含该模型、身份核验和清理均通过后，才输出单个 target JSON。将其完整放入 spec 的 `targets` 数组，不修改其中 recipe、Binding 或指纹。此操作只输出本机配置，不保存部署、不启动 Node，也不证明该模型已完成真实推理。

WorkBuddy Node 包可在 `models` 命令中加 `--named-pipe`，用固定版腾讯 Client 通过 Windows Named Pipe 查询并导出 `workbuddy.public-node.pipe.v1`。它生成独立的 binding，沿用同一个已确认 profile。已有 stdio target 和已受理任务继续使用原配方；迁移新准入时沿用原部署身份、data_dir 与 journal。`start --config` 继续只做既有恢复，显式 `node --config` 才能按原准入规则领取新任务。

本机 WorkBuddy 常驻候选在 `windows-node.json` 显式设置 `"workbuddy_resident": true`。该开关仅用于 targets 全部为 Named Pipe 且共享完整 profile、账号及资产绑定的配置。Node 回读未决 journal 后校验完整资产、打开 profile 并准备官方空会话，确认 Windows Job 进程基线稳定再通告可接单。空会话没有提示词。每单领取授权前只核对 profile 锁、执行标记、工作根目录和 Job，模型回读及终态继续按原协议验证。安装文件更新请在宿主停止后进行，启动时重新校验。正常停止候选并确认原 profile 锁释放后，移除该字段即可用原 `data_dir` 切回逐单启动。[开发方案](../../blueprint/WORKBUDDY-RESIDENT-DEVELOPMENT.md) · [审计](../../blueprint/WORKBUDDY-RESIDENT-AUDIT.md)

本机常驻可额外设置 `"workbuddy_resident_center": true`，让 Node 在接单前启动固定官方 Sandbox Center。监听器和 Center 分属两个 Windows Job。官方回读的账号必须匹配现有绑定，Center 取得规则和空会话验证成功后才通告可接单。中心中途退出时，Node 请求取消原轮次并保留未确认的任务。工具进程范围变化时仍可回收整个宿主。正常停止并完成两个 Job 的清理后，移除额外开关即可回到此前的常驻方式，同一 `data_dir` 继续恢复。

如果调用端通常发固定的输出上限，可在 Node 配置设置 `"workbuddy_resident_warm_output_tokens": 128000`，用该值预启宿主。这个字段只决定首次预热使用的环境变量。每条请求仍使用自己的输出上限，未传限额时也按原规则处理。请求有效上限与现有宿主不同时，Node 会先确认关闭，再用正确的上限启动。省略该字段时保持现有的默认预热行为。


## 一台电脑混合接入两个 Harness

WorkBuddy 与 Codex 下载包都包含两种适配器所需的轻量 Python 工具，区别只在随包提供的官方运行资产及默认登录入口。混合使用时，将两个包分别解压，例如 `C:\Harness\WorkBuddy` 和 `C:\Harness\Codex`，不要相互覆盖。

分别在对应包运行登录和模型目录导出命令，将两份 target 放入同一个 spec 的 `targets` 数组。每个 target 的 `assets_root` 保留其对应包的资产目录。随后选择任一包运行**唯一一个 Node**，加载合并后的 v2 配置，并沿用同一个 `windows_data_dir`、journal 和执行资源身份。不要同时从两个包启动 Node，不要为另一个 Harness 新建槽位或状态目录。

两个包各自的 `Client login/models/verify-assets` 仍按本包清单选择默认 Harness；它们不会冒称本包还携带另一种官方资产。运行中的统一 Node 则根据冻结的 target 配方选择工具与资产，不依赖启动它的包的默认登录类型。

## Codex 已有 CLI 默认向导

Codex 包默认 `Client.cmd` / `Client.cmd start` 使用电脑已有官方 CLI、同用户同 CODEX_HOME，只让官方程序读取原认证。初始化回读 home、账号与模型目录后由用户确认，直接生成 target 和默认不准入的匹配配置，不需手算 JSON。旧 `codex.app-server.v1` managed profile 不自动迁移；旧四字段 Binding 与 recipe 摘要保持原样。

已有部署仍先选原 Node 配置，不先检查新登录/目录。新 CLI/home/账号改动形成新 binding，旧任务只读恢复，不换身份补跑。完整说明见 [Codex 客户端](../packaging/CODEX-CLIENT-README.zh-CN.md)。官方 App Server 认证不允许商业或托管服务，本地技术接入不构成404token商业转供许可。

## 增加文本适配器

新增厂商时，在 [文本适配器注册表](../src/native_harness_api/text_adapters.py) 注册稳定的 adapter ID、模型别名前缀、版本与资产标识，以及创建执行函数和结果转换函数的工厂。执行函数仅在 Node 侧接触官方 CLI 或 SDK，沿用本地执行证据和终态处理。为新适配器提供账号和模型发现入口，用官方模型 ID 生成现有配方与 Binding。

Provider、Ledger 和 Sub2API 仍使用同一文本合同。回归应覆盖选模回读、流式正文和真实终态投影、断线后的同任务恢复，以及新配方下的旧任务兼容性。Codex 已接入注册表。Gemini 预留这个接入点，注册和验收完成后才发布其模型别名。
