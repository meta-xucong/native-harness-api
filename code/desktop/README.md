# Native Harness Windows 状态窗口

双击 `NativeHarness.exe` 打开本机节点状态。`NativeHarness.exe.config` 放在 EXE 同一目录，启用 Windows 按显示器 DPI 绘制。

- **节点概览**显示空闲执行槽、待确认任务、模型、当前任务和最近调用。主按钮根据状态显示启动服务、登录、开始接单或暂停接单。
- **WorkBuddy**并排显示本机账号登录和节点接单。左卡来自官方账号回读，右卡来自调度端接单权限、执行槽和心跳。新回读或新心跳会短暂点亮对应的灯，时间同时显示时刻和距今多久。回读过期显示「暂无法确认」，心跳超时独立显示。404token 收款账号在「用量与积分」查看。
- **WorkBuddy 账号操作**在左卡提供「登录」「退出」「切换账号」。先暂停接单，等节点离线。登录在窗口内确认并在 WorkBuddy 官方页面完成，登录成功后保存到独立的本机 profile。退出会让所选 profile 的 WorkBuddy 登录失效，目录保留。切换可选择节点原绑定或已添加的账号。新账号需要完成节点绑定才可接单，切回原绑定可继续使用其现有登录。
- **调用记录**支持按模型和结果筛选、搜索及复制任务编号。近 30 天完成次数来自账本。
- **连接诊断**显示本机管理、云端同步和心跳。暂停接单并确认任务收尾后，可停止已配置的管理服务。网页入口和重新输入口令也可在「更多」打开。
- **用量与积分**按模型显示任务数和成功数、未命中输入、输出、缓存读写及预估积分。默认近 30 天，按北京时间计算，登录前也可查看。用量缺少核对依据时显示「待核对」，已有用量但缺少价格时显示「待定价」。预估积分不可提取。结算服务开通后，登录 404token 可查看累计、已提取、可提取和最近的提取记录。点击「提取到 404token」把可提积分兑换为站内余额，到账后自动刷新。待核对的原单可查询到账状态。

点窗口右上角的 × 或选择「更多 → 收起到托盘」，窗口静默收进系统托盘并继续刷新。双击托盘标志或右键选择「打开 Native Harness」恢复窗口。右键的「退出 Native Harness」结束桌面程序，本机控制服务继续运行。

## 接入本机 Native 控制台

程序使用现有 Native 本机控制台接口，默认地址为 `http://127.0.0.1:8793/`。首次连接时可以在窗口中输入该控制台口令，口令只在当前窗口进程内保留。

若端口不同，将 `native-desktop.example.json` 复制为同目录的 `native-desktop.json`，填写本机控制台地址。可选字段 `ui_token_file` 指向同一 Windows 用户已有的 PowerShell DPAPI 口令文件。可选字段 `start_script` 和 `stop_script` 指向兼容 Windows PowerShell 5.1 的 Native 管理脚本，分别接受 `start` 和 `stop` 参数。启动后窗口等待管理接口响应，并在连接诊断中保留本次结果。

`node_journal_file` 可指向所管理 Node 的 `data_dir\journal\node.sqlite` 绝对路径。桌面程序以只读方式汇总带执行意图的任务，日期按任务创建时间筛选。汇总不上传 prompt、结果或凭据。

本机管理服务使用 `management` 中的扩展读取并管理 WorkBuddy。桌面仍使用 `console_url`。启用操作按钮需要同步加载同一发布包的管理扩展。加载时将 `management` 加入 Python 模块路径，并将其中的 `native_harness_api` 目录加入现有包的模块搜索路径，再由本机服务构造 `WorkBuddyAuthConsole`。节点仍使用自己的配置和既有运行时。状态和账号操作合同见随包附带的 `WORKBUDDY-LOGIN-STATUS.md`。

桌面读取已确认收尾且收到结果 ACK 的 journal 记录。它按逐笔收据的实际响应模型、请求标识和四类 Token 核对合计，以输入总量扣除缓存读写量得到未命中输入。旧任务的预估仍可按原任务和执行授权关联本机 `native-evidence/sfe-evidence.sqlite`。

可选的 `usage_price_file` 指向相对配置文件或绝对路径的价格快照，要求 `schema_version: 1`、`source: "404token_catalog"`、`unit: "USD/1000000_tokens"`。在 `models` 下按 WorkBuddy 回读模型 ID 设置 `input_uncached`、`output`、`cache_read`、`cache_write` 四档十进制字符串单价。每笔金额乘 6.9 折为积分。页面汇总显示当前节点的预估积分。本机隔离验证记录另列。

可选的 `isolated_usage_file` 指向本机离线核对导出的 JSON，可用相对配置文件的路径。格式版本为 `schema_version: 2`，`source` 为 `isolated_replay`，`cny_per_usd` 为字符串 `"6.9"`。每条记录包含任务 ID、原生模型、创建时间（Unix 秒）、四类 Token 和十进制美元成本字符串 `cost_usd`。每积分等于 1 元人民币，界面将美元成本乘 6.9。读取 v3.6 的版本 1 报告时，先按原先的比例从 `points` 还原美元成本。

报告来自已与隔离 Node journal 关联的用量回放，每条任务对应一条记录。刷新重新读取配置指定的报告文件。

结算服务可用后，在 `native-desktop.json` 中加入 `"rewards_enabled": true`。EXE 通过现有 404token HTTPS 域名读取和提取积分，桌面配置只控制显示和连接。测算积分和结算积分各有独立来源。日期筛选只影响本机模型统计。

桌面程序通过 IPv4 回环的本机控制台查看状态和发送控制指令。只有运行独立 Node 的安装，需要先配置本机控制服务，才能在窗口里看到实时接单状态和调用记录。任务执行、设备认证、账本和日志仍由现有 Native 服务负责。

## 本地构建

在 Windows x64 的 Native Harness 源码目录运行：

```powershell
.\code\desktop\Build-NativeHarness.ps1 -OutputDirectory 'D:\NativeHarnessDesktop'
```

构建使用 Windows 自带的 .NET Framework 编译器。运行要求 Windows 10 或更新版本和 .NET Framework 4.8。应用标志已嵌入 EXE，图标源文件由 `New-NativeHarnessIcon.ps1` 使用 Windows PowerShell 生成。

在 `code` 目录运行 WorkBuddy 登录状态的离线回归：

```powershell
$env:PYTHONPATH = 'src'
python -m unittest discover -s tests -p 'test_*auth*status.py'
python -m unittest discover -s tests -p 'test_workbuddy_auth_console.py'
```
