# msg-forwarder

一个面向 Linux 的单机消息转发服务。它监听飞书会话，按客户规则把内容转发到指定飞书目标。可通过站点适配器接入 HTTP、WebSocket 或浏览器网页源。规则、任务和投递状态保存在 SQLite WAL 中，管理员通过 CLI 应用配置、查看积压和处理死信。

**第一次部署？** 从 [《从零拉取源码并部署到服务器》](deploy/docker/from-source.md) 开始。按六个阶段连接 Ubuntu、安装 Docker、拉取源码、构建镜像，再通过 SSH 在自己电脑上打开管理后台。含国内服务器加速和后续更新步骤。

```mermaid
flowchart LR
    S["采集源<br/>飞书会话 · 站点适配器"] --> E["转发引擎<br/>标准化 · 过滤 · SQLite 队列"]
    E --> D["投递通道<br/>Webhook · 应用机器人 · 真人托管"]
    E -. 独立运维告警 .-> A["管理员<br/>飞书 · SMTP"]
```

## 核心特性

- **1 秒级并发调度**。机器人和 Webhook 的不同目标可并行投递，默认每 250 ms 检查调度队列。实际送达耗时受采集方式、网络和平台限流影响。真人小号同账号按序节流，默认安全间隔为 1.5 秒。
- **图文与消息状态同步**。支持时优先发送单气泡图文。真人网页按正文在前、图片按序在后呈现，发送与原地编辑会去掉前导换行。编辑与撤回优先同步原消息，按通道能力执行撤回、补发或管理员告警。
- **精准过滤与防重复**。支持发言人白名单、黑名单、区分大小写的字面关键词和图片开关。规则按真实会话身份校验全局环路，同一会话的多条命中路由只建一条初始投递。启动水位线截断旧消息，发送前先落盘，回执不明的任务进入死信待复核。
- **管理员告警**。默认将告警写入本地日志。飞书 Webhook 与 SMTP 可分别启用，两者均启用时优先飞书，失败后切换至 SMTP。

## 飞书投递通道

| 通道 | 适用场景 | 图文 | 原地编辑 / 撤回 | 配置 |
| --- | --- | --- | --- | --- |
| Webhook（`FEISHU_WEBHOOK`） | 群内轻量文本通知 | 纯文本 | 不支持 | 群机器人地址与实际会话映射 |
| 应用机器人（`FEISHU_APP_BOT`） | 允许应用机器人入群的常规转发 | `post` 单气泡与图片上传 | 支持，受权限和平台限制 | App ID、App Secret、OpenAPI 接收 ID 与实际会话映射 |
| 真人托管（`FEISHU_REAL_ACCOUNT`） | 外部群、私聊或需要真人身份 | 优先单气泡，必要时先文后图分开发送 | 支持，受网页会话、权限和时限限制 | 专用小号、已登录 Chromium Profile、会话绑定与稳定的回执签名密钥 |

## Docker 三步启动

以下步骤适用于已有交付镜像的用户。只有源码时请看 [从源码部署指南](deploy/docker/from-source.md)。远程访问请先建立 SSH 隧道，**不要向公网开放 8765 端口**。

1. 拉取交付镜像，或用 `docker load -i msg-forwarder.tar` 导入。
2. 复制 `deploy/docker/.env.example` 为 `deploy/docker/.env`，填写镜像名、Compose 项目名、私有运行目录和宿主机回环端口。
3. 执行以下命令，打开 `http://127.0.0.1:8765/` 或配置的回环端口。

```bash
docker compose --env-file deploy/docker/.env -f deploy/docker/docker-compose.yml up -d
```

首次启动会创建私有运行目录和空白模板。总台显示「待机就绪」后，可扫码并同时新建归属客户，也可先新增并保存客户。在账号卡片或线路向导点击「刷新群列表」，按群名或会话 ID 选群。保存线路时点击「保存并热重载」。日常查看日志、SSH 运维和独立 `.env.test` 环境的重置命令见 [Docker 运维手册](deploy/docker/README.md)。

## Ubuntu systemd 与 CLI

将仓库放在使用 systemd 的 Ubuntu 主机 `/srv/msg_forwarder`，执行一次初始化。脚本创建隔离用户和私有目录、安装项目与 Chromium 系统依赖、注册并启动服务。首次启动使用空规则。重复执行保留已有配置和定制的服务文件。

```bash
cd /srv/msg_forwarder
sudo bash scripts/deploy.sh
sudo systemctl status fwd.service
```

### 1. 填写私有配置

在 `/srv/fwd_runtime/config` 编辑 `.env`、`rules.yaml` 与 `deployment.yaml`。服务用户为 `fwd`。新规则文件含一份带注释的飞书群转 Webhook 示例。将源会话和接收会话的占位值换成真实的 19 位 ID。

- 单目标 Webhook 需同时填写 `FEISHU_DELIVERY_TARGET_ID` 和 `FEISHU_DELIVERY_WEBHOOK_URL`。目标别名必须出现在规则的 `FEISHU_WEBHOOK` 目标中，并在 `deployment.yaml` 的 `target_conversations` 中映射到实际接收群。完全使用部署文件绑定时，两项环境值均留空。
- 接收外部告警时，可填写管理员 HTTPS Webhook，或填写 SMTP 主机、端口、发件人和收件人。需要 SMTP 认证时同时填写用户名与密码。TLS 模式可填 `implicit` 或 `starttls`，留空时 465 端口使用 `implicit`，其他端口使用 `starttls`。沿用旧模板且只使用本地日志时，也请清空预填的 `ADMIN_SMTP_PORT=587`。
- 按 [规则模板](examples/rules.example.yaml) 替换源会话 ID、发言人和目标。首次只接一种通道时，从快照中移除其他演示规则。飞书网页源和真人发送可共享同一个已验证且归 `fwd` 所有的 Chromium Profile。首次运行或总台保存环境配置时会自动补齐 `FEISHU_RECEIPT_HMAC_KEY`。备份私有 `.env` 并跨重启保留此密钥，供真人账号验证已有回执。
- 在 [YAML 部署绑定模板](examples/deployment.example.yaml) 填入实际会话身份，并在私有 `.env` 中设定 `FWD_DEPLOYMENT=deployment.yaml`。App Bot 的 OpenAPI `oc_…` 收件 ID 和用于防环的实际会话 ID 分开配置。内置飞书网页源的 `source_conversations` 可省略，填写时须与规则中的真实源会话 ID 一致。相同会话的各通道或别名共用同一个实际会话 ID。
- 旧部署可继续使用 `FWD_DEPLOYMENT=local_deployment.py` 或模块名 `local_deployment`。小众网站协议、DOM 适配器和其他高级扩展继续使用受信任的 [Python 部署模块](examples/local_deployment.example.py)。

### 2. 扫码登录、应用规则

下面的命令以服务用户运行，工作目录与 systemd 一致。Linux 默认从 `/srv/fwd_runtime/browsers` 查找 Chromium。其他位置可用 `PLAYWRIGHT_BROWSERS_PATH` 覆盖。

```bash
fwd_cli() {
  sudo -u fwd sh -c 'cd /srv/fwd_runtime/config && exec /srv/msg_forwarder/.venv/bin/fwd "$@"' sh "$@"
}

# 已有采集任务占用该 Profile 时，先在维护窗口停止服务。
sudo systemctl stop fwd.service
fwd_cli auth login --source feishu_source --home-url https://your-tenant.feishu.cn/next/messenger/
fwd_cli apply -f rules.yaml
sudo systemctl start fwd.service
fwd_cli status
```

将 `feishu_source` 换成自己的源 ID。命令优先读取数据库中的源，首次部署也能读取 `rules.yaml`。保持命令运行，通过受信任的 SSH 连接读取终端提示的私有 PNG，在飞书手机端扫码。可用 `--output` 指定尚不存在的文件，`--timeout` 调整等待秒数。工具只截取二维码，登录结束或超时会清理文件。成功后可将实际租户入口写入 `.env`；已有的显式 Python/YAML 入口或进程环境覆盖仍优先。

已有纯数据 Python 部署可在同一私有配置目录导出 YAML。转换命令会加载并执行受信任的源文件。输出保留已有的显式凭据，使用私有运行目录存放。

```bash
fwd_cli convert-deployment --source local_deployment.py --output deployment.yaml
```

命令会列出已启用的高级 Python 字段并退出。成功导出后核对绑定，再切换 `.env` 中的 `FWD_DEPLOYMENT`、重新 `apply` 并重启守护进程。如果需要替换已有 YAML，显式传入 `--overwrite`。旧 YAML 会保存为同目录的 `deployment.yaml.bak`。

### 3. 查看运行故障

```bash
sudo journalctl -u fwd.service -f
sudo tail -f /srv/fwd_runtime/logs/fwd.log
```

`login_required` 表示需要扫码，`profile_in_use` 表示另一个 Chromium 占用登录目录，`browser_timeout` 表示页面操作或等待超时。收到 `feishu_page_not_found` 时，先核对租户入口。日志中的 `error` 和 `frames` 给出脱敏错误、函数名和行号。重连完成历史恢复并成功消费首批观察结果后，`fwd status` 会显示 `ONLINE`。

## 本地总台

在运行目录的配置目录中使用同一套 `.env`、数据库和日志路径。沿用上面的 `fwd_cli` 函数，或者在已有 CLI 入口的环境中使用 `fwd-cli`。

```bash
fwd_cli console
fwd_cli console --host 127.0.0.1 --port 8865 --open-browser
fwd_cli run --console --console-port 8765
```

独立查看直接读取现有 SQLite 和日志，适用于已经有守护进程或守护进程已停止的情况。伴随模式适用于启动新的守护进程。两个命令都在终端显示访问地址。显式传入 `--open-browser` 时会尝试打开本机浏览器。缺少图形会话时仍可使用终端给出的地址。

在服务器使用独立或伴随模式后，从客户端建立 SSH 隧道。在客户端浏览器打开隧道本地的 `http://127.0.0.1:8765/`。

```bash
ssh -N -L 127.0.0.1:8765:127.0.0.1:8765 ops@your-server
```

首页「运行与规则」展示服务模式、采集与投递概况、最近一条日志和转发规则。进入「运行记录」可查看投递明细、告警与日志，日志支持按级别和关键词筛选。运行数据默认每 5 秒刷新，可改为手动刷新。总台信任能访问回环端口的本机进程。SSH 隧道的两端均使用回环地址。


### 编辑规则与高级设置

随守护进程启动的 YAML 配置总台在首页提供线路向导、客户和账号管理。「保存并热重载」校验文件与会话绑定后提交变更。切换标签会保留草稿。遇到版本冲突时，先记下要保留的修改，再点「重新读取配置」载入磁盘版本。

1. 「高级设置」中的完整规则表单保留文件保存和手动应用入口。配置文件会在同目录备份为 `.bak`。
2. 直接编辑部署文件或环境变量后，高级设置可请求优雅重启。浏览器会等待新进程恢复。
3. 进入「高级设置」维护部署与通道、环境与告警。部署路径取自启动时的 `FWD_DEPLOYMENT`，环境变量存放在工作目录的 `.env`。回执签名密钥留空时保留已有值，缺失时自动生成。管理员 Webhook 和 SMTP 均可选，两者全空时仅记本地日志。旧版 Python 部署可使用上文的 `convert-deployment` 迁移。

总台以启动级 Token 和精确同源校验保护配置请求。SSH 查看配置中心时，客户端与服务端的转发端口需要相同。旧别名引用的会话应保持原身份，换到另一真实会话时新增别名，再修改规则。

用 systemd 托管且需要 Web 配置中心时，在服务的 `ExecStart` 尾部加上 `--console`。模板将重启模式设为 `systemd`，清理完成后由退出码 `75` 请求 systemd 拉起服务。普通前台运行在清理后重新执行同一个 Python 入口。


## CLI 核对飞书会话 ID

在 Profile 空闲时，可用 CLI 核对侧栏中可验证的会话名称和 ID。省略 `--json` 可输出对照表。

```bash
fwd_cli feishu-chats --profile ../profiles/feishu_source --json
```

## 许可证

本项目采用 [MIT License](LICENSE)。
