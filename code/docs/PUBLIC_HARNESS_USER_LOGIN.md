# 用户自己登录：公开 Harness 的本地 Windows 入口

本入口的目标是：用户下载完整客户端，在自己的 Windows 电脑上启动，亲自在官方
页面认证。开发者或远程代理不代登录，不需要用户交出密码、MFA、cookie 或 token。
与 `tools/workbuddy_login.py` 的无凭据模拟向导不同，新入口是
`tools/public_harness_login.py`。**真实账号登录及真实模型端到端仍为 NOT_RUN**；
测试里的账号与浏览器交互都是自写的模拟数据。

## 范围

当前只支持固定官方 public Harness `0.2.0-beta.16` Windows x64 SFE、完整 Node
`22.16.0` 与 CN WorkBuddy `5.9.3` Product。包内必须保留完整运行树和许可证，
不是单独复制一个 EXE。资产校验不通过即停止。已有的
[匿名原生入口实测](PUBLIC_HARNESS_CATALOG_DIAGNOSTIC.md)证明初始化与空账号读取
可工作，不证明新登录、用户电脑兼容或账号权限。国际版 WorkBuddy AI 的账号、
Product 与登录方法不同，不能在此入口静默替换。

不读取或复用现有 WorkBuddy 账号目录，不恢复 GUI 受保护状态，不注入私有
bootstrap，不提取或转发厂商凭据。原生程序本身仍可写入新目录、访问官方服务或
初始化后台资源，不能称为无副作用或无网络。

## 本地使用

以下是用户完成部署后自行运行的命令，不是开发阶段已执行的登录记录。打包客户端
可封装相同入口，`assets` 目录由打包器提供：

```text
python tools/public_harness_login.py --explain
python tools/public_harness_login.py --assets-root C:\WorkBuddyClient\assets --profile-parent C:\WorkBuddyProfiles
```

`--profile-parent` 必须是已存在、受信的本地绝对目录。不要选择网络盘、映射盘、
junction、符号链接、设备路径或他人可以改动的目录。程序只创建随机命名的
`workbuddy-managed-<id>` 新子目录，不接受旧账号目录作为登录输入，也不自动恢复
一次未结算的登录。终端会显示这个新目录的位置，供以后显式 `--profile` 选择。

入口只接受 Windows 的真实本地交互终端。没有无人值守 `--yes`、脚本确认或环境变量
绕过。每次提示输入 `yes` 或 `no` 后按回车；允许的字符会显示在终端中并可用退格修改，
其他字符只显示为 `?`，不会原样回显。不要在终端输入密码、验证码、token 或登录链接。

1. 阅读并确认服务、浏览器、存储与保留说明，然后创建新目录并启动已校验的原生程序。
2. 核验 Product/catalog 与空账号后，再明确确认发起一次官方 CN 登录。
3. 在原生打开的官方页面亲自认证。原生可能在外层交互提示之前打开默认浏览器。
   本入口不另开浏览器，不打印或保存登录 URL，不把任意表单转成终端凭据输入。
4. 原生请求结算后，分别回读账号与 `auth/status`，再在本地终端确认必要的公开账号
   身份。诊断中的 `login_ack` 只表示登录 RPC 返回了有效结果，不证明登录成功；
   `protocol_state=not_authenticated` 表示 RPC 成功返回但账号与状态回读仍未认证。
   RPC 返回错误后，官方 beta16 仍可能在同一进程后台提交账号/Product；入口保留该进程，
   在最多 30 秒内每 2 秒回读，最多 15 对账号/状态读取（仍受原总期限和 IO 预算限制）。
   两次读之间出现提交时重新取得一致快照，绝不重发 `auth/login`。恢复成功仍需用户确认身份；
   期限耗尽为 `unknown` / `login_reconciliation_unknown`，保留 `unknown_retained`，
   不能将暂时的未认证解释为永久失败或安全重试依据。`login_error_code` 只给 JSON-RPC 整数错误码，
   不保存错误文本或 data。`profile_failure_code` 只给固定 profile 错误类别；未知异常统一归为
   `PROFILE_OPERATION_FAILED`。`auth/status` 也不是远端套餐或模型权限证明。
5. 只有身份确认、自然退出 0、owned Job 为空、IO/句柄清理完成及目录权限复核都通过，
   才保存无凭据的账号身份摘要供后续匹配。不会自动创建模型会话或发送 prompt。

登录 URL 交接按 JSON-RPC 的原请求 ID 回应。仅接受有界的数值或可打印字符串 ID，
且字符串 ID 的响应帧不得超过 2048 字节；字符串 ID 只在当前进程内暂存用于相关响应，
不写入诊断、终端提示或日志。官方浏览器登录独立于终端提示：即使用户尚未输入 yes，
原生也可取消对应 URL 请求并发送 `elicitation/complete`。入口按两个关联 ID 关闭该提示，
结算其待处理回复；不将服务端关闭提示当作用户取消或认证成功。其他 ACP v2 `$/` 控制通知
仍忽略，未知业务通知仍失败关闭；入口不宣告自己未实现的 `config.warning` 能力。
`handoff_reply_sent`、`peer_handoff_cancelled`、`handoff_completed` 和 `reconciliation_reads`
只记录布尔时序/有限计数，不含 URL 或身份。诊断只给 `auth/`、`account/`、`product/`、`session/`、`elicitation/`
的固定类别，其他通知归为通用类别；不会记录厂商的方法名或参数。

## 浏览器与存储边界

独立原生进程保留启动终端的 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY`
（含小写形式），由固定官方 HTTP 实现处理优先级与绕过规则。仅启用 Windows 系统代理
不等于这些变量已存在；本入口不读取系统代理、不修改代理设置，也不继承禁用 TLS 校验
或任意 Node 启动选项。代理值不加入登录诊断。该环境兼容行为不证明官方登录已成功。

默认浏览器可能复用当前 Windows 账号已有的浏览器登录状态。`HOME`、新目录和
Windows Job 均不能隔离 cookies，也不能控制已存在的浏览器窗口。需要隔离时，用户
应先自行准备专用 OS/浏览器上下文。本工具没有已核验的公开原生浏览器 profile
参数，不使用内部 opener 或 `BROWSER` 技巧冒充隔离。

新 profile 在创建时使用仅当前 Windows 用户和 SYSTEM 的受保护 ACL，并核验所有
子目录/文件的 ACL 与普通文件属性。Windows 会在 `home\AppData\Local\Microsoft\Windows\INetCache`
下创建指向同级 `IE` 目录的 `Content.IE5` 兼容 junction；校验只允许这个精确的同 profile
目标及已知 ACL，并验证目标目录本身，不沿 junction 重复遍历。其他 reparse point 仍拒绝。
WorkBuddy 还会在 `localappdata\Quark\User Data\Default` 下的 `Cache`、`Network`、
`Safe Browsing Network`、`Shared Dictionary` 四个目录及其子树加入固定 Windows capability
SID ACE，并在 `Local Storage\leveldb` 文件上加入 Everyone 的只读属性拒绝 ACE；校验只在
这些精确子树接受已知 ACL 形状。`Default\Session Storage` 下的直接文件也会使用相同的
严格 DENY/ALLOW ACE 形状。Windows 还会在 `localappdata\Microsoft\Windows\Caches` 的直接文件
上授予一个 package SID 和一个 capability SID 只读 ACE；只接受当前用户 owner、原顺序的
五个 ACE 和固定只读权限。子目录、嵌套文件及其他路径仍要求当前用户和 SYSTEM 的严格 ACL。
独立目录包括 `home/config/appdata/localappdata/`
`temp/workspace/logs/control`。`control` 不加入原生环境变量，也不是原生 cwd，用于
客户端自己的控制记录。整个目录仍属于同一 OS 用户，这不是多租户或恶意同用户的
安全边界，也不能抵抗有权修改父目录、管理员或正在并发篡改文件的进程。
受保护根目录 owner 必须为当前 TokenUser；新文件可能采用当前进程的实际 TokenOwner
（例如提升权限时的 Administrators）。只接受这个 OS 查询所得的 owner 备选，不增加
DACL 读取主体；owner 本身仍有修改 DACL 的能力，不能据此声称隔离管理员。

ACL **不是原生凭据加密**。公开 beta16 的保护源码存在默认关闭路径，当前没有已
核验的公开独立密钥初始化合同，未测量编译 SFE 的真实登录存储。新目录中的原生
凭据、备份、临时文件与日志可能敏感，应保留在用户认可的 OS/磁盘保护条件下。
不要同步、上传或分享整个 profile。工具只读取自己的有限 metadata，不读取原生
凭据或日志内容。原生登出也不等于安全擦除；本入口不会自动登出或删除目录。

## 取消、崩溃和后续执行

取消仅发送协议通知，不代表请求已结算或账号没有保存。取消/超时后等待有限的
结算与账号回读；不明状态保留目录且禁止自动重试。如果 owned 进程或 IO 仍无法
确认清理，保留 owner 和 profile 锁，不把强制终止当作成功。

若 owned cleanup 已证实，而完整 profile 校验失败，先持久撤销身份摘要并将控制记录
置为 unknown；只有该控制记录复核成功后才释放锁并失败退出，不永久卡住终端。
完整目录 ACL 仍为未通过，该 profile 仍不得用于模型或恢复登录。控制记录隔离失败仍保留 owner。

每次模型执行前，客户端必须先持久写入 `execution_started`，并在实际初始化时重新
核验 Product、账号摘要和 `auth/status`。metadata 里写着已确认不能代替真实回读。
只有同一 profile handle 本轮持有者，且确认 owned cleanup 后，才能恢复可用标记；
崩溃留下的 `execution_started` 或 `execution_unknown` 不能由重启自动恢复。
这层目录门禁不替代 Bridge 的执行账本，不授权重跑可能已执行的同一请求。

若显式 `recover` 指定本地已冻结的 target 配置，且配置中的 profile 路径/ID 与当前目录完全匹配，
`execution_unknown` 可以执行一次官方账号、Product 与认证状态对账；当前账号指纹必须与既有 binding 完全一致，
并确认本轮进程与 IO 清理后，才将 profile 恢复为可供后续显式操作的状态。该对账不打开 session、不发送 prompt，
不查询、不改变 Bridge/Native 账本或 journal，也不证明原任务终态；未知旧任务仍按原账本规则占槽。
失败诊断只显示固定 setup 阶段、错误类别、清理布尔值及首个失败帧的脱敏结构，不显示账号 ID、令牌或日志正文。
指纹不匹配、配置缺失或清理不明时，继续保留未知状态。

模型目录发现、模型选择、工具授权与实际 prompt 是后续由用户单独触发的操作。
登录成功不自动批准任何工具，也不证明模型调用可用。开发测试不产生真实模型费用，
未部署到用户电脑或 VPS。

## 用户单独读取模型目录

登录确认后，使用终端显示的新 profile 路径：

```text
python tools/public_harness_models.py --assets-root C:\WorkBuddyClient\assets --profile C:\WorkBuddyProfiles\workbuddy-managed-<id>
```

此命令实时核验账号后创建并关闭一个空原生 session，读取真实 `configOptions`，
不选择模型、不发送 prompt，也不自动写绑定。空 session 仍可能初始化服务、缓存或
网络，不是无副作用操作。只有自然退出及完整清理验证后才显示原生模型 ID；用户
再选择一个精确 ID 填入本地配置的 `native_model`。目录存在不保证套餐、额度或模型
调用成功。失败不自动重试，清理/状态不明时保留并隔离该 profile。

开发期间只测试自写对端；**真实已登录模型目录及模型调用均为 NOT_RUN**。
