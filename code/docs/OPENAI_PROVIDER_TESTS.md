# 普通 Provider 回归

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
