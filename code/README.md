# Native Harness 开发与运行

本仓提供文本 Provider、任务账本和 Windows Node。服务端使用 Python 3.12+。Windows x64 客户端使用构建时锁定的官方运行资产和私有 Python。入口、生成配置及 TLS 样例见 [独立部署说明](docs/DEPLOYMENT_CHAIN.zh-CN.md)。

## 本仓回归

在 `code/` 目录执行：

```sh
python -m pip install '.[server]'
PYTHONPATH=src python -m unittest discover -s tests -v
PYTHONPATH=src:.:tests:tools python -m unittest discover -s integration -v
PYTHONPATH=src:. python examples/offline_demo.py
python -m compileall -q src tests examples integration tools packaging
```

Windows PowerShell 用分号分隔 `PYTHONPATH`。HTTP 回归启动本仓 Native Ledger、Provider 和 Node，使用临时 SQLite 和 FakeHarness，覆盖鉴权、单槽调度、JSON/SSE、断线和同任务恢复。离线演示使用更简化的 P1a 夹具。

## 原生 Sub2API 转发接缝

原生 Sub2API 的 Go 测试另需固定上游源码和 Go 工具链。测试通过 Go overlay 添加夹具，覆盖原生转发至文本 Provider 的映射和协议。参见 [回归说明](docs/OPENAI_PROVIDER_TESTS.md)。

旧版专用 Sub2API 入口的兼容测试单独保留在 `integration/run_sub2api_chain.py`。相关 P1b 文档仅用于追溯历史部署。
