# Native Harness 独立部署

```text
客户端 → Sub2API 普通 OpenAI 上游 → Native 文本 Provider → Native Ledger
Windows Node ──────── HTTPS 出站 ───────────────────────→ Native Ledger
Windows Node → 本机已授权的官方文本 Harness
```

服务器运行本仓库的 Provider 和 Native Ledger，执行状态存放在独立 SQLite 文件。Windows Node 沿用本机 profile 和 journal。单台电脑可以只安装 Native 客户端，服务端可以只发布 Native 源码包。已有 Sub2API 通过 HTTPS 访问文本 Provider，仍由 Sub2API 管理用户 Key 和分组。

## 1. 准备源码与连接

从同一个固定 Git 提交准备服务端源码和 Windows 客户端。独立源码包只需要 Native 仓库路径和完整提交：

```sh
python code/packaging/build_server.py --native-harness-api . \
  --native-harness-api-revision FULL_NATIVE_COMMIT --output native-server-source.zip
```

已有部署保留原 `windows-node.json`、profile、journal、账本和 `deployment-identities.json`。全新部署在 Windows 启动 `Client.cmd`，选择已授权账号和官方目录中的实际模型。向导写入 `connection/`，也可用 [v2 普通 Provider 规格](MULTI-HARNESS-CONFIG.md) 直接生成：

```sh
python code/tools/prepare_native_deployment.py --spec spec.json --output new-plan
```

- `native-ledger.json`、`facade.json` 放服务端。`openai-provider.json` 是 Sub2API 配置说明。
- `windows-node.json` 和 `deployment-identities.json` 留在 Windows。两模型可以共享一个节点和一个执行槽。
- 规格保留 `bridge_origin`、`bridge_data_dir` 字段名。前者是 Windows 可达的 Native 节点 HTTPS origin，后者是 Native 账本目录。生成的 Facade 直接连接同机 `https://localhost:18887`。

## 2. 初始化并启动服务

以下命令以源码目录 `/opt/native-harness-api/code`、Python 虚拟环境 `/opt/native-harness-venv` 为例。使用 Python 3.12 或更新版本，安装本项目的 `server` 依赖：

```sh
cd /opt/native-harness-api/code
/opt/native-harness-venv/bin/python -m pip install '.[server]'
```

把服务端配置放到 `/etc/native-harness/`。在 `native-ledger.json` 的 `tls_certfile` / `tls_keyfile` 路径配置本机 TLS，证书须匹配 `localhost`，由 Facade 和反代信任它的签发 CA。让 `native-harness` 服务用户能访问证书、读取配置和写入 Native 账本目录。首次部署从已关闭准入的配置初始化空账本：

```sh
sudo -u native-harness /opt/native-harness-venv/bin/python \
  -m native_harness_api.ledger_runtime --config /etc/native-harness/native-ledger.json --initialize
```

`--initialize` 只用于新文件，已有 SQLite 文件应按原配置直接启动。从旧账本迁移时使用 [快照导入和回退](NATIVE_TASK_LEDGER.md)，保留任务身份。

用 [Ledger 单元](../deploy/native-ledger.service) 和 [Facade 单元](../deploy/native-facade.service) 启动两个服务。模板默认账本目录为 `/var/lib/native-harness`，自定义路径时同步调整 Ledger 单元的 `ReadWritePaths`。

| 位置 | 环境变量 |
| --- | --- |
| 服务端 `ledger.env` | `NATIVE_BRIDGE_SOURCE_TOKEN`、`NATIVE_BRIDGE_NODE_TOKEN` |
| 服务端 `facade.env` | 同一个 `NATIVE_BRIDGE_SOURCE_TOKEN`、独立的 `NATIVE_FACADE_TOKEN`、`SSL_CERT_FILE` 指向可信 CA bundle |
| Windows Node | `NATIVE_BRIDGE_NODE_TOKEN` |
| Sub2API 上游账号 | `NATIVE_FACADE_TOKEN` 的值 |

三段随机服务凭据分别保存。模板服务均绑定 IPv4 回环。使用 [Native 自带的 HTTPS 反代片段](../deploy/native-harness.nginx.example.conf) 发布节点 `/bridge/node/v1/` 和文本 Provider `/native-provider/v1/`。选择未占用的域名、端口和路径，已有部署继续沿用自己的反代和 Node 地址。Windows 只需出站。Sub2API 容器的 `localhost` 指向其自身，应配置容器可达的 Provider HTTPS 地址。

## 3. 接入与验证

在 Sub2API 后台启用普通 **OpenAI / API Key** 账号，Base URL 填上述 Provider HTTPS 地址（如 `https://native.example.com/native-provider/v1`），设置 **强制 Chat Completions**。模型映射目标使用实际配置的别名，最大并发为 1，走专用分组。详见 [普通 Provider 接入和流式语义](OPENAI_PROVIDER.md)。

先核对服务凭据、Native Ledger 身份和配置的模型。确认 Node 可用后，在 Ledger 配置设置 `harness.accepting_new: true`，在 Facade 配置设置 `accepting_new: true` 并重启对应服务。使用 Provider 的 `GET /v1/models` 和 Sub2API 用户 Key 核对模型映射。真实账号和模型请求由用户确认后单独验收。
