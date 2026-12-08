# msg-forwarder

一个面向 Linux 的单机消息转发服务。它监听飞书会话，按客户规则把内容转发到指定飞书目标。可通过站点适配器接入 HTTP、WebSocket 或浏览器网页源。规则、任务和投递状态保存在 SQLite WAL 中，管理员通过 CLI 应用配置、查看积压和处理死信。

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

## 5 分钟配置与启动

以下步骤使用 Python 3.11+、`uv` 和带 `systemd` 的 Linux。开始转发前，请准备有权限的飞书会话和所选投递通道的凭据。安装下载、开通权限和首次网页登录所需时间单独计算。

### 1. 准备源码与运行目录

`/srv/msg_forwarder` 存放源码和 `.venv`。`/srv/fwd_runtime` 存放私有配置、SQLite 与媒体缓存、浏览器和登录资料。服务用户 `fwd` 需要能读取源码与虚拟环境，并能写入运行目录。

```bash
cd /srv/msg_forwarder
uv sync --locked --no-managed-python

id -u fwd >/dev/null 2>&1 || sudo useradd --system --user-group \
  --home-dir /srv/fwd_runtime --shell /usr/sbin/nologin fwd
sudo install -d -m 0700 -o fwd -g fwd /srv/fwd_runtime \
  /srv/fwd_runtime/config /srv/fwd_runtime/data \
  /srv/fwd_runtime/profiles /srv/fwd_runtime/browsers
```

### 2. 安装 Chromium

飞书网页采集、真人投递及小众网页浏览器适配器使用 Chromium。新服务器可先用 Playwright 安装系统依赖，再以服务用户安装浏览器。

```bash
sudo /srv/msg_forwarder/.venv/bin/python -m playwright install-deps chromium
sudo -u fwd env PLAYWRIGHT_BROWSERS_PATH=/srv/fwd_runtime/browsers \
  /srv/msg_forwarder/.venv/bin/python -m playwright install chromium
```

### 3. 复制并填写私有配置

以下复制命令用于首次部署。配置文件保存在运行目录，权限设为 `0600`。

```bash
cd /srv/msg_forwarder
sudo install -m 0600 -o fwd -g fwd .env.example /srv/fwd_runtime/config/.env
sudo install -m 0600 -o fwd -g fwd examples/rules.example.yaml /srv/fwd_runtime/config/rules.yaml
sudo install -m 0600 -o fwd -g fwd examples/deployment.example.yaml \
  /srv/fwd_runtime/config/deployment.yaml
```

- 按需在 [.env.example](.env.example) 的本地副本填写 `FEISHU_WEB_HOME_URL` 和所选发送通道的凭据。Webhook 示例使用单目标环境变量绑定。
- 接收外部告警时，可填写管理员 HTTPS Webhook，或填写 SMTP 主机、端口、发件人和收件人。需要 SMTP 认证时同时填写用户名与密码。TLS 模式可填 `implicit` 或 `starttls`，留空时 465 端口使用 `implicit`，其他端口使用 `starttls`。沿用旧模板且只使用本地日志时，也请清空预填的 `ADMIN_SMTP_PORT=587`。
- 按 [规则模板](examples/rules.example.yaml) 替换源会话 ID、发言人和目标。首次只接一种通道时，从快照中移除其他演示规则。飞书网页源和真人发送各自使用独立、已登录且归 `fwd` 所有的 Chromium Profile。首次运行或总台保存环境配置时会自动补齐 `FEISHU_RECEIPT_HMAC_KEY`。备份私有 `.env` 并跨重启保留此密钥，供真人账号验证已有回执。
- 在 [YAML 部署绑定模板](examples/deployment.example.yaml) 填入实际会话身份，并在私有 `.env` 中设定 `FWD_DEPLOYMENT=deployment.yaml`。App Bot 的 OpenAPI `oc_…` 收件 ID 和用于防环的实际会话 ID 分开配置。内置飞书网页源的 `source_conversations` 可省略，填写时须与规则中的真实源会话 ID 一致。相同会话的各通道或别名共用同一个实际会话 ID。
- 旧部署可继续使用 `FWD_DEPLOYMENT=local_deployment.py` 或模块名 `local_deployment`。小众网站协议、DOM 适配器和其他高级扩展继续使用受信任的 [Python 部署模块](examples/local_deployment.example.py)。

### 4. 应用规则并启动

使用源码虚拟环境中的 Python 从配置目录启动 CLI。`apply` 对完整规则快照做绑定和环路校验，成功后原子写入 SQLite。

```bash
fwd_cli() {
  sudo -u fwd env PYTHONPATH=/srv/msg_forwarder/src:/srv/fwd_runtime/config \
    PLAYWRIGHT_BROWSERS_PATH=/srv/fwd_runtime/browsers \
    sh -c 'cd /srv/fwd_runtime/config && exec /srv/msg_forwarder/.venv/bin/python -m fwd.cli.main "$@"' sh "$@"
}

fwd_cli apply -f rules.yaml
fwd_cli status
fwd_cli run
```

已有纯数据 Python 部署可在同一私有配置目录导出 YAML。转换命令会加载并执行受信任的源文件。输出保留已有的显式凭据，使用私有运行目录存放。

```bash
fwd_cli convert-deployment --source local_deployment.py --output deployment.yaml
```

命令会列出已启用的高级 Python 字段并退出。成功导出后核对绑定，再切换 `.env` 中的 `FWD_DEPLOYMENT`、重新 `apply` 并重启守护进程。如果需要替换已有 YAML，显式传入 `--overwrite`。旧 YAML 会保存为同目录的 `deployment.yaml.bak`。

### 5. 交给 systemd

前台检查完成后用 `Ctrl+C` 正常结束进程，再安装 [服务模板](deploy/fwd.service.example)。服务使用相同的配置、数据库及浏览器路径，异常退出后自动重启。日志同时写入 journal 和 `/srv/fwd_runtime/logs/fwd.log`。文件为脱敏 UTF-8 JSON，每个文件最多 20 MiB，共保留当前文件及 6 份轮转副本。前台运行采用 `.env` 的 `FWD_LOG_PATH`。未配置时写入工作目录的 `runtime/logs/fwd.log`。

```bash
sudo install -m 0644 /srv/msg_forwarder/deploy/fwd.service.example /etc/systemd/system/fwd.service
sudo systemctl daemon-reload
sudo systemctl enable --now fwd.service
sudo systemctl status fwd.service
sudo journalctl -u fwd.service -f
```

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

在首页搜索并展开一条规则，或选择「新增规则」。在表单中选择客户和采集源，填写目标群及过滤条件。「客户与采集源」可维护下拉框引用的记录。切换标签会保留草稿。遇到版本冲突时，先记下要保留的修改，再点「重新读取配置」载入磁盘版本。

1. 「保存规则」校验并写入工作目录的 `rules.yaml`，已有文件会在同目录备份为 `.bak`。「应用规则」将已保存的规则发布到运行库。独立模式下，另一守护进程占用同一数据库时仍可保存文件。
2. 伴随模式可选择「保存并重启」一次完成规则保存和服务重启。已保存全部修改时，也可直接使用顶部「重启服务」。服务先排空旧引擎，再应用已校验的磁盘版本；浏览器会等待新进程恢复。
3. 进入「高级设置」维护部署与通道、环境与告警。部署路径取自启动时的 `FWD_DEPLOYMENT`，环境变量存放在工作目录的 `.env`。回执签名密钥留空时保留已有值，缺失时自动生成。管理员 Webhook 和 SMTP 均可选，两者全空时仅记本地日志。旧版 Python 部署可使用上文的 `convert-deployment` 迁移。

总台以启动级 Token 和精确同源校验保护配置请求。SSH 查看配置中心时，客户端与服务端的转发端口需要相同。旧别名引用的会话应保持原身份，换到另一真实会话时新增别名，再修改规则。

用 systemd 托管且需要 Web 配置中心时，在服务的 `ExecStart` 尾部加上 `--console`。模板将重启模式设为 `systemd`，清理完成后由退出码 `75` 请求 systemd 拉起服务。普通前台运行在清理后重新执行同一个 Python 入口。


## 许可证

本项目采用 [MIT License](LICENSE)。
