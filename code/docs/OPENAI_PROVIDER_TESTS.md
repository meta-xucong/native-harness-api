# 普通 Provider 回归

## WorkBuddy 历史请求的账本大小边界

使用包含系统说明、多轮中文历史、工具定义和 `max_completion_tokens` 的合成请求复现实际 Provider 归一化。接近 768 KiB 的请求经回环 HTTP 建单，Node 和原幂等键都能回读。直接提交恰好 768 KiB 的规范化请求通过，超出 1 字节返回 HTTP 413 `BODY_TOO_LARGE`，零建单。Windows 子进程通过一条 UTF-8 ACP 帧收到原始中文、emoji 和引号，原生确认和清理继续生效。固定版官方 SDK 的命名管道另与合成处理器做字节及摘要对照。

## 2026-12-09 WorkBuddy MCP 工具回合

字段级实机证据确认，WorkBuddy 先通过 `ToolSearch` 发现工具，再以 `DeferExecuteTool` 发布 `{toolName, params}` 快照。同一原生调用 ID 的权限请求只带 `params` 内容。离线正向夹具回放该封装，负向用例覆盖参数变化、未登记的 MCP 服务、本机内置工具、额外封装字段和同形异名工具。

封装修复后的实机闭环通过。固定 `deepseek-v4.1-flash`，经本机原版 DSH Agent Loop 和原版 Sub2API 转发器完成两次原生请求。`allow_once` 一次，DSH 算术工具执行一次，同一调用 ID 回传 `42`，最终正文 `42`，两条成功流都有 `[DONE]`。两条任务均入账成功并确认清理。178 项权限及账本专项通过，合成串联通过。Windows 最终全量回归 1173 项，1166 项通过，7 项跳过。

顺序修复回放按固定 `0.2.0-beta.16` 的 `tool_call_update` 投影字段合成完整待审批工具事件，覆盖事件先到、权限先到、提示词插入回执晚到、事件缺失与超过 1 秒后到达。隔离串联中的正向夹具先发送权限请求，随后发送同轮完整工具事件。原版 DSH 实际执行一次算术工具，沿用同一 ID 回传 `42` 并得到最终正文 `42`。原版 Sub2API 转发器的工具请求和同 ID 续接都记录了 SSE `[DONE]`。缺失事件的夹具触发有界拒绝，完成取消和清理，错误流没有 `[DONE]`，账本恢复空槽。

顺序修复专项通过 177 项，Windows 全量回归 1172 项中通过 1165 项，跳过 7 项。全量使用标准 Python，测试子进程显式继承环境以保留 Windows 空 Git 配置值。合成 HTTP 幂等示例通过。随后进行的真实回合发现了上述转发器封装差异。

以下为上一轮权限修复的记录，供比对测试场景。

使用下文 WorkBuddy 适配回放的命令并加 `--client-tools`。原版 DSH Agent Loop 看到标准 `tool_calls` 后执行一个本机纯算术测试工具。模拟 WorkBuddy 子进程通过 Native 的 ACP 会话启动代码，使用锁定的 MCP TypeScript SDK `1.31.0` 发现并调用临时 MCP 服务。两个相同 `tools/call` 只形成一个提案。Native Ledger 记录同一个调用 ID，DSH 的真实工具注册执行体返回 `42`，后续模型输入收到该值并返回 `Native received client result 42`。

工具提案和续接分别对照输入、输出、缓存读和非零缓存写。模拟 WorkBuddy 为每次模型请求重复发送用量更新，Native 应各入账一次。原版 Sub2API 的固定 Go 转发器与原版 DSH 各自断言两份用量；同键非流式回读只返回原本的续接用量。

工具夹具还在首个 SSE 响应打开后经原版 Sub2API 发出一个重叠请求。新请求收到 `409 PROVIDER_BUSY`，原版 DSH 通过等待状态跨过缩短的空闲时限，收到原工具提案和 `[DONE]`。同一工具调用 ID 回传后得到 `42`。普通 HTTP 客户端携带原工具历史回读同一次续接，历史里的 Native 等待状态不改变账本身份。

在 `--client-tools` 命令末尾加 `--large-dsh-round fixed` 验证超过 64 KiB 的静默工具回合。比例缩短后的首条等待状态经过原版网关到达 DSH，两段均须收到 `[DONE]`，并核对一次工具执行和同 ID 回传。旧 `ed70ac0` 源码用同一夹具的 `--large-dsh-round baseline` 分支复现收到有效状态前超时，临时账本仍按原任务完成。

模拟首轮先发固定 beta.16 形状的 `tool_call` 和 `session/request_permission`，收到 `allow_once` 后才发出 MCP 提案。权限专项回放覆盖未列目录、跨轮次、跨工具、子智能体、参数不符、沙箱元数据、永久权限选项、已经结束的工具调用及插入回执延迟。拒绝分支等待同一轮终态，清理证据缺失时保持未决。固定包 `lib/session/server-interactions.js` 的内存调用另外核对了请求形状和临时许可语义。这个测试没有启动账号会话或模型。

本轮权限、会话、Provider 和账本专项共 172 项通过。原版 DSH 与 Sub2API 转发串联同时覆盖正常提案与无关 MCP 请求。无关请求收到 `CLIENT_TOOL_PERMISSION_DENIED`，原工具执行次数仍为一次，隔离账本恢复空槽。

本机全量发现 1167 项，其中 7 项跳过。单进程运行时 8 个打包用例在临时 `git init` 处报错。已复现 Windows 测试清空并恢复环境时，空的 `GIT_CONFIG_VALUE_*` 会从隐式子进程环境丢失。打包和 Windows Job 分组在独立进程中复跑 59 项，58 项通过，1 项跳过。离线 HTTP 示例通过。

重送同一工具结果时可用非流式读取原有回答，改动结果返回 409。模拟 WorkBuddy 在续接时再次提出同名同参数的已回答工具，MCP 拒绝该提案，DSH 实际执行体总计一次。工具账本结果依赖原生关闭、终态和清理，不把 MCP HTTP 回执当作任务结束。串联回归通过，另有 219 项 Native 专项通过。两份上游源码工作树复核干净。本项使用模拟 WorkBuddy，实际 WorkBuddy 账号、真实推理和 404token 部署留待单独验收。

## 2026-12-08 WorkBuddy 适配隔离回放

Native 基线 `2f68ff0e38b988e552bc9f337e8ba9b56ebd6c59`。原版 DSH `da0d9842537f4ce472691d53ad9467eaa5a0b0a8` 经固定原生 Sub2API 的 `ForwardAsChatCompletions`，通过真实回环 HTTP 接 Native Provider、临时 SQLite 账本和 WorkBuddy 协议夹具。仓库源码均保持原生，测试使用临时 Go overlay 和独立 DSH checkout 的临时测试文件，结束后清除该测试文件。

```sh
PYTHONPATH=src:.:tools:tests:integration python integration/run_native_provider_chain.py \
  --upstream /path/to/sub2api --go /path/to/go --dsh /path/to/dsh --node /path/to/node
```

DSH 发出两个模型的真实格式请求，检查默认 `max_completion_tokens:128000`、显式 `max_tokens:4`、系统消息和历史、SSE 及 `length`。非空 `tools` 有明确错误回执且零建单。WorkBuddy 账号、实际模型用量和 404token 部署未运行。

本机结果为专项 173 项通过、集成 26 项通过、两条原生 Sub2API 转发场景通过。离线示例确认一次执行和一致回放。另从固定 WorkBuddy CLI 包隔离运行其原生限额计算，验证 `128000 → 100000`、`4 → 4`、`8` 在模型上限 `4` 时得到 `4`。全量合跑出现既有临时仓库 `git init` 环境问题，对应打包模块与配置测试拆开运行 24 项通过。

## 当前运行命令

在 `code/` 运行 Native 自有账本、HTTP Provider 与 FakeHarness 的隔离回归：

```sh
python -m pip install '.[server]'
PYTHONPATH=src python -m unittest discover -s tests
PYTHONPATH=src:.:tests:tools python -m unittest discover -s integration -v
PYTHONPATH=src:. python examples/offline_demo.py
python -m compileall -q src tests integration tools packaging
git diff --check
```

在 Windows PowerShell 中用分号分隔 `PYTHONPATH`。另有原生 Sub2API Go 转发测试。从仓库根目录运行，使用干净的固定版 `Wei-Shaw/sub2api@6b4b37db43443b5e88e424fe3c69602cc3810dfb` 和 Go 1.27.3：

```sh
PYTHONPATH=code/src:code/integration \
python code/integration/run_native_provider_chain.py \
  --upstream ../sub2api-upstream --go /path/to/go
```

转发测试覆盖模型映射、Bearer、私有头和幂等键处理、JSON 与 SSE。测试使用 Go overlay，执行端是 FakeHarness。真实账号、用户订阅与网关计费需独立验收。

DSH 兼容回归覆盖两个 Token 字段、冲突和非法值、`null` 与缺省的同键回放、系统消息、多轮和客户端工具。测试使用合成内容，核对流式请求仍返回结构化 400，且不查账本、不建任务。DSH 实际请求正文回放单独记录，不能由合成测试结果替代。

单个纯文本块和 `tools: []` 的增量检查原文、幂等键、JSON 与 SSE。包含额外属性、多个内容块和工具控制的请求仍在建单前拒绝。增量后的 Provider、请求合同与临时账本专项 54 项通过。

2026-12-08 本机验收使用 Python 3.13.17 和合成执行器。普通 Provider、旧请求合同与临时账本专项 52 项通过，集成套件 26 项通过，离线示例确认同键回放只执行一次。全量单元测试的 8 个打包夹具在组合运行时遇到临时仓库 `git init` 失败，对应模块连同 Windows Job 模块单独运行 59 项，1 项跳过，其余通过。旧错误记录只能确认被拒字段，按这些字段组合做了占位回放，完整 DSH 请求回放未运行。

## 历史验收记录

本轮基线 Native `3402cc1`，先蓝图/设计审计/开发文档/开发审计，独立文档提交 `9098cd9`，之后才实现。Bridge `52dc0832` 与原生 Sub2API `6b4b37db` 仅作固定依赖/只读核查，未修改。

## 本机实际运行

| 检查 | 实际结果 |
| --- | --- |
| 改动前完整 Python 基线 | 997 total：937 pass / 60 skip |
| 新普通 Provider 单位/真实 HTTP 协议测试 | 22/22 pass，0 skip |
| 配置/向导/打包相关 focused 组 | 85 total：83 pass / 2 Windows skip；与全量重叠，不累加 |
| 改动后完整 Python suite | 1025 total：965 pass / 60 skip |
| 真 Bridge HTTP 新 Provider 场景 | 6/6 pass：Bearer、同key回放、binding下线、无key两次执行、SSE、断线/unknown槽 |
| 真 Bridge + 旧路径回归合计 | 22/22 pass，0 skip（新增6 + 旧14 + 多Harness2） |
| `compileall`、`git diff --check` | PASS |
| 原有 `offline_demo.py` | PASS；仍仅合成P1a demo，1次start与一致回放，不当原生网关证明 |

一次新增fixture把task_terminal漏写liveness而被既有事件校验拒绝；修正fixture完整status后22项全部通过，没有放宽产品校验。独审指出初稿stream额外1秒与文档总预算不符，已改为在原预算内预留短错误flush，再跑相关回归。Bridge在途IO保持既有有界timeout，不虚称硬实时deadline。

### 原生 Sub2API 层

当前云环境 `/usr/bin/go` 不是Go编译器，所以本机 **Go编译/原生forwarder：NOT_RUN**。新增隔离CI `native-provider.yml`，固定原生Sub2源码、Bridge和上游要求的Go1.27.3；测试只通过Go overlay加入自写fixture，不修改原生实现。远端CI状态应另按精确提交核查，不把本节计划写成通过。

该测试覆盖真实原生 **service forwarder** → Native HTTP → Bridge HTTP → FakeHarness Node；验证模型映射、仅Bearer、私头/Idempotency-Key被剥离、自动include_usage、JSON/SSE及两次独立执行。它不运行Sub2API用户鉴权middleware、数据库scheduler或计费流水，不是完整生产闭环。

### 未验证与未执行

Windows本机执行：本云不可运行，相应60项skip，须看精确提交CI。真实官方账号/模型/积分、工具副作用、商业授权、TLS/容器网络/用户生产配置、真实计费：NOT_RUN或NOT_VERIFIED。未知usage不输出0；原生网关内部零值不是测量证据。无真实模型费用，无账号登录/凭据读取，无生产部署或合并。

### 并发观察修复复审

后续独立复审发现并修正源端并发占满 Bridge store 容量导致 Node 心跳退出的问题。当前测试为 1028 total（968 pass / 60 skip），Provider 25/25、真实 Bridge 23/23。确定性并发和六轮独立 JSON/SSE socket 压测已通过；完整范围、修正过程与未验证项见 [LOCAL_ACCEPTANCE](../../evidence/LOCAL_ACCEPTANCE.md)。新版精确提交 CI 需单独核验，历史运行不覆盖此改动。
## 官方 AgentServer 模型回执隔离验证

`integration/run_workbuddy_agentserver.py` 在空测试目录运行官方 Harness `0.2.0-snapshot-de2aaa6c1aa9e269fdfa7f6c33b8ca1a7c4bf140` 的公开 `AgentServer.subscribe`。使用按该包声明准备的 Node 依赖，模拟模型端点绑定 `127.0.0.1`。`--sdk-root` 包含解压后的 `package/` 及隔离 `node_modules/`，`--node` 指向本机 Node，`--product` 指向固定客户端包的 Product。夹具以虚构账号和模型工作，测试事件来自该次回环执行。

设置 `PYTHONPATH=src` 后，运行 `integration/reconcile_workbuddy_agentserver.py <observations.json> <输出目录>`。按会话、轮次和模型请求 ID 交叉核对 SDK 原始事件和回环 HTTP 请求头，显式同名和晚报通过，缺报和冲突保持待核对。脚本也核对两段工具请求各自的四类 Token、同一工具调用 ID 与 SDK 原生终态。

把生成的 `sdk-tool-receipts.json` 传给 `integration/run_native_provider_chain.py --client-tools --sdk-tool-receipts <回执文件>`，其余参数沿用原版 Sub2API、原版 DSH 的隔离串联。SDK 回执经测试夹具回放给 Native，分别检查任务账本、DSH 显示和两段 SSE 终止。使用原版 Sub2API 的 `RecordUsage` 及内存账户存储，按固定的虚构四档单价核对每笔扣费。

改用 `--client-tools --agentserver-sdk <SDK 根目录> --agentserver-product <Product 文件>` 可以运行直接采集验收。合成账号通过官方外部 provision 创建，测试入口按 Native 的托管读回形状提供该合成身份。官方 Harness 负责两段工具会话，Native relay 和 AgentServer 观察器在执行时把回执送进 Node。首段确认单个小型 MCP 工具直接出现在首个模型请求中，然后按一次性授权提案，省掉一笔 `ToolSearch` 模型请求。续接读取 DSH 回传的 `42`。标题调用属于独立会话，三笔前台模型请求 ID 和回环 HTTP ID 分段逐笔相等。逻辑账本和 journal 保存在测试目录。
