# WorkBuddy 常驻宿主开发方案

## 目标和范围

Windows Node 在准入前启动并验证一个官方 Named Pipe listener。独立任务通过官方 SDK 接入同一个 listener，各自创建会话、回读模型、发送一次 prompt、流式返回并关闭会话。仅限同一 managed profile、账号绑定和固定资产目录。工作槽、账本、journal、幂等键及 Sub2API 普通 Provider 保持现行合同。

在仅包含 WorkBuddy Named Pipe targets 的 v2 Node 配置显式开启 `workbuddy_resident`。默认使用现有逐单启动入口。Codex 和混合配置沿用现行模式。常驻不自动登录、推理预热或切换模型目录。新旧 Node 配置共用原 `data_dir`，同一 journal 仍要求单 Node。常驻使用可信的本机安装目录，每次启动宿主时完整校验资产。

## 生命周期

1. 先在原 journal 锁下恢复未决结果，未恢复前保持原有准入门禁。无待恢复任务才打开并锁住已确认的 managed profile，按冻结绑定校验资产与账号，写入原持久执行标记后启动受管 Windows Job。持锁贯穿整个 listener 生命周期。通过同一条官方 SDK 连接完成账号和 Product 回读及空会话的创建、模型回读和关闭。经账号校验后，Node 在建会话前确认宿主进程身份，并在启用时核对 Sandbox Center。整个启动阶段不发送 prompt。
2. 空会话关闭后，最多观察 35 秒。只有完整进程普查连续 2 秒保持同一个宿主和稳定的累计进程数，才上报可接单。追踪器出现不可恢复错误立即停止准入。35 秒仅是启动准备的观察期限，运行中的任务继续使用各自配置的执行时限。
3. 长轮询返回后，在 claim 和 start grant 前核对当前 profile 的根目录、锁、执行标记及工作目录，验证进程基线，并创建独立工作目录。有授权后复核当前的 Job 基线，再启动短期 SDK relay。若 Job 在这个间隙变化，且原 relay 尚未构造和整个宿主自然收尾都能证实，使用现有 `PRE_PROMPT_ABORTED` 终态。证据不明沿用未决状态。每个任务各自回读模型、独立会话、确认终态、短期 relay 正常关闭和进程基线，再提交结果与 ACK。SDK 断链只代表 detach，仍按原 journal 恢复同一任务证据。
4. 新增进程仍活跃、协议出错、宿主断线或普查不完整时，停止该宿主并核对整个 Job 清理。只有已获取原生轮次、会话关闭与所需清理证据时才结算原任务。证据不足则保留原不确定状态。关闭操作完成后才能为**下一**任务启动新的宿主，既有授权不重发。
5. 退出时关闭 listener、确认整个 Job 已停止，释放 profile 锁。任务在途时的崩溃仍由旧 journal 和持久标记拦截。常驻会累积 Job 进程账目，在健康空闲周期预留足够普查容量，必要时先停后起。关闭超时保留现场。

## 官方 Sandbox Center 复用候选

固定 beta.16 的进程内接入文档说明，Harness 默认在首次含账号的 query 之前启动 Sandbox Center，到 Harness 关闭才回收。空会话无法提前触发它。将路径保持为官方 Named Pipe，通过官方的 `SANDBOX_CENTER_IPC_ADDRESS` 接入宿主管理的 center，宿主在准入前等官方规则查询成功，并负责 center 退出。回环原型使用合成账号，下一阶段的 Node 接入需要用官方账号回读核对冻结绑定，并在宿主内部把对应身份交给 center。核对 managed 模式与 Product、center 启动失败及退出的处置后才可启用。

保留 Windows Job 的进程对象级核验。只接受准入前由宿主明确启动并验证就绪的服务和其已证实归属的进程，禁止把任务后新出现的进程按文件名纳入基线。通过空目录查询 MCP 状态不会启动 Executor capsule。带工具任务首次启动 capsule 后，当前候选继续按整 Job 收尾，直到能独立证明 Executor 的运行归属和逐会话的工具停止。

Node 候选用额外的显式 `workbuddy_resident_center` 开关。sandbox 服务和 Named Pipe listener 各有受管 Job。服务管理进程先建立固定官方格式的地址；监听器用该地址，以官方 SDK 验证冻结账号与 Product 后，管理进程才接收经核对的账号 ID。ID 仅在本机内存和匿名 stdin 中传送，与编目结果、命令行、环境和 journal 分离。Center 取得规则后，Node 核对管理进程和官方 Center 的具体进程对象，并完成监听器空会话验证。

每个任务结束时仍检查 listener Job 回到原基线，接单前及授权后复核 Center 进程归属。Center 意外退出触发当前任务的取消信号，原授权保持可恢复。停机先关 listener，再关 center，两边均要求完整清理证据。回退保持原绑定和 journal。

`--trace-timing` 的 `workbuddy.resident_start`、`workbuddy.verify_assets`、`workbuddy.resident_warmup`、`harness.bootstrap_rpc` 和 `workbuddy.output_limit_rotate` 区分宿主启动、校验、空会话、协议往返和输出上限切换。领单前启动记录的 `task_id` 为 `null`，可按时间与后续任务对齐。`harness.session_close`、`workbuddy.resident_job_census` 和 `workbuddy.resident_retire` 区分会话关闭、进程集合验证与整宿主回收。进程验证记录固定原因和数量。

## 常驻期间的校验边界

完整资产校验每个宿主执行一次。更新安装文件应先停止宿主，下一次启动会重新校验。常驻期间复用启动时的检查结果，运行期间对安装文件的改动可能等到下次启动才被校验发现。显式 `Client.cmd verify-assets` 仍可单独核验完整安装。profile 写入执行标记前继续完整扫目录及 ACL，任务之间仅检查 Node 实际用到的控制文件和工作根目录。

## 验收

- 原入口和已有配置回归、旧结果只读恢复优先、只恢复模式零启动。
- 同一 listener 的连续独立会话、跨模型选模回读、长轮询与 SSE `[DONE]`，每个模型任务只发一次。
- 工具正常结束、额外进程仍活跃、关闭回执先到、SDK 断线、进程归属不完整，均以可复核的进程对象证据结算或保留原状态。
- 现用 Native 交互协议、身份、配额与生产部署保持原样，先用无推理 fixture 和 Windows Job 测试。官方 SDK 使用固定包附带的 `docs/acp-v2.md` 第 10 节。其说明 Named Pipe 断连时会 detach，`session/close` 对整个会话生效。
