# 部署配置与本地控制总台契约

本契约补充 [项目宪法](constitution.md)、[技术方案 §4](plan.md) 和 [验收规约](validate-checklist.md)。阶段 1 落地部署配置和日志，阶段 2 增加管理员本地只读总台。现有规则热同步继续遵循 [BR-05](spec.md) 与 `fwd-cli apply` 的 SQLite 事务契约。

## 1. 部署配置

`FWD_DEPLOYMENT` 由工作目录的 `.env` 或同名环境变量指定，进程环境变量优先。未设置或为空时使用空部署与原有环境变量后备行为。配置路径相对当前工作目录解析。

| 配置值 | 加载方式 |
| --- | --- |
| `.yaml` / `.yml` 文件路径 | 读取 UTF-8 YAML，严格校验后构造与 CLI 共用的 `Deployment`。 |
| `.py` 文件路径 | 执行受信任的本地 Python 文件，读取其导出的 `deployment: Deployment`。 |
| 旧写法的 Python 模块名，如 `local_deployment` | 按原有 Python 导入路径加载同一导出。 |

Python 两种写法继续可用，启动时给出弃用提示，提醒纯数据部署可迁移。Python 文件和模块可以在加载时执行代码，只使用管理员信任的部署定义。YAML 仅承载纯数据配置，无导入、函数、环境变量插值、自定义标签或 YAML 锚点。顶层须为单个映射。禁止重复键、未知字段、类型隐式转换、重复绑定和缺少必填字段。未指定的集合默认为空。实体的下列必填字符串必须非空，标识不得含空白或控制字符。纯数字 ID 须加引号。

| YAML 顶层字段 | 结构和字段 |
| --- | --- |
| `webhooks` | 列表。每项含必填 `target_id`、`webhook_url`，可选 `sender_account_id`（默认空字符串）、`secret`（默认 `null`，非空时为字符串）。由 `(target_id, sender_account_id)` 唯一标识。沿用 Webhook 适配器地址校验。 |
| `app_bot_destinations` | 映射，键为目标别名。每项含必填 `receive_id`、可选 `receive_id_type`（唯一允许值 `chat_id`，也是默认值）。 |
| `real_accounts` | 映射，键为发送账号别名。每项含必填 `user_data_dir` 与 `expected_account_id`。相对 Profile 路径以部署 YAML 所在目录为基准。使用内置飞书适配器时，账号 ID 为 19 位原生 ID。 |
| `conversations` | 列表。每项含必填 `target_id`、`sender_account_id`、`url`、`conversation_id`。由 `(target_id, sender_account_id)` 唯一标识。账号须在 `real_accounts` 中声明，URL 须为飞书 `/next/messenger/` 页面，目标会话须为 19 位原生 ID。同一实际会话的 URL 及同一目标别名的实际会话身份必须一致。 |
| `feishu_home_url` | 飞书网页源首页字符串，须为飞书 `/next/messenger/` 页面。省略或 `null` 时沿用 `FEISHU_WEB_HOME_URL`。 |
| `source_conversations` | 源 ID 到实际会话身份的字符串映射。 |
| `target_conversations` | 列表。每项含必填 `sender_type`、`target_id`、`conversation_id`。由 `(sender_type, target_id)` 唯一标识。通道为 `FEISHU_WEBHOOK`、`FEISHU_APP_BOT` 或 `FEISHU_REAL_ACCOUNT`。真人显式声明须与同别名的会话配置一致。 |

`run` 和 `apply` 加载同一部署。Webhook 仍支持 `.env` 中的单目标后备绑定。App Bot 凭据、真人回执签名密钥及管理员告警凭据继续由 `.env` 或进程环境注入。App Bot 的 OpenAPI 收件地址与防环用实际会话身份独立配置。`apply` 继续负责校验规则引用、实际会话身份和全局环路。

以下 7 个字段属于高级 Python 扩展，仅在受信任的 Python 部署入口配置。YAML 仅承载上表纯数据字段。

| Python 字段 | 用途 |
| --- | --- |
| `sources` | 自定义采集工厂 |
| `senders` | 自定义投递工厂 |
| `history` | 自定义历史补抓工厂 |
| `web_ui` | 真人投递的自定义网页驱动工厂 |
| `api_sites` | 小众 HTTP / WebSocket 站点协议与凭据提供器 |
| `browser_sites` | 小众网页 DOM 适配器 |
| `feishu_pages` | 自定义飞书网页协议 |

迁移使用 `fwd-cli convert-deployment --source local_deployment.py --output deployment.yaml`，也接受原有 Python 模块名作为源。命令加载受信任的旧部署并导出其纯数据，保留已解析的 Profile 路径和显式配置值。`.env` 后备值保持由运行环境提供。发现任一已启用的高级字段时，命令列出所有启用字段并拒绝导出。源文件保留，输出文件默认要求尚不存在，替换已有文件须显式传 `--overwrite`。检查导出文件后，在 `.env` 把 `FWD_DEPLOYMENT` 切换到 YAML 路径，按原流程 `apply` 并重启。

## 2. 配置写入与保密

写入顺序为校验完整候选配置、将旧文件的原始字节原子保存为同目录的 `<原文件名>.bak`、写同目录临时文件并刷盘、用 `os.replace` 原子替换正式文件。新配置校验失败时不得改动正式文件或旧备份。备份或正式文件写入失败时原正式文件继续可读。配置和备份须存放在私有运行目录，POSIX 下新建文件使用仅属主读写权限。保存工具使用同目录的文件锁拦截并发写入。

App Secret、SMTP 密码、Webhook 敏感段和签名密钥等按 `CONST-SEC-01` 经 `domain/masking.py` 脱敏。错误输出只包含字段、类别或静态提示。迁移输出和备份是私有配置文件，可能保留已有凭据。终端、运行日志和将来的总台视图仅显示非敏感数据或脱敏结果。

## 3. 滚动日志

守护进程使用同一结构化 JSON 与脱敏处理器向终端及日志文件输出。开发默认写入当前目录的 `runtime/logs/fwd.log`，可通过 `FWD_LOG_PATH` 指定运行目录下的文件。systemd 模板写入 `/srv/fwd_runtime/logs/fwd.log` 并保留 journal 输出。目录在守护进程启动时创建。UTF-8 文件按 20 MiB 轮转，最多保留 7 个文件，含活动文件 `fwd.log` 与 6 份历史副本。文件写入由单个守护进程持有。

## 4. 本地总台

本次增量授权管理员在本机查看转发状态。V1 定义只读监控，V2 的编辑与重启契约见 §5。现有 `fwd-cli apply` 继续按 `BR-05` 同步 SQLite 规则。未来的表单编辑采用校验、原子保存和优雅重启。

### 阶段 2 只读监控 HTTP 契约

- 监听地址固定为 IPv4 字面量 `127.0.0.1`，其余地址在构造监听器前拒绝。端口默认 `8765`，允许 `1–65535`。请求须带有回环 `Host`，附带 `Origin` 时须与本地 HTTP 地址一致。响应禁用跨域授权、页面嵌入及缓存。
- `GET /` 返回内置静态单页。样式和脚本分别由本地 `GET /console.css` 与 `GET /console.js` 提供，仅从本地 API 获取数据。外部源由内容安全策略禁用。所有动态值以纯文本渲染。
- `GET /api/snapshot` 返回 `overview`、`doctor`、`rules`、`sessions`、`deliveries`、`alerts`、`logs`。空库、缺文件、损坏数据等以固定状态或空数组表达，其他可用面板照常返回。监控路由外的未知 GET 路径返回 404，监控路由的非 GET 方法返回 405 与 `Allow: GET`。不提供表单提交、数据库写入、重启和执行命令接口。

| 响应字段 | 读取范围与口径 |
| --- | --- |
| `overview` | 启动模式、数据库状态、部署配置文件或模块路径、格式、已应用配置版本、线路数、今日成功和失败。线路数按规则目标项计，含停用项。成功含 `SUCCESS` 与 `DEGRADED`，按送达时间计。失败为 `DEAD_LETTER`，按最后状态更新时间计。今日使用服务端本地自然日。 |
| `doctor` | 固定环境项是否已配置，工作目录、数据库目录和日志目录的存在与权限信息。SQLite 写权限仅用文件及父目录权限估算。通道仅返回绑定数量、脱敏别名，YAML 或伴随模式可用部署绑定，独立查看的旧 Python 模块用已应用规则推算。 |
| `rules`、`sessions` | SQLite 已应用规则快照、目标通道、客户与采集源启停合成的线路状态、关键词和发言人列表数量、图片开关。会话使用 SQLite 状态和最新事件时间，时间未知返回 `null`，已知的真人账号无事件时显示未知。分别最多展示 200 条线路及 100 个采集源和 100 个账号。 |
| `deliveries` | 最近创建的 30 项任务。返回源与目标别名、最后更新时间、通道、状态、脱敏失败原因、同步事件与待处理标记。端到端耗时为 `delivered_at_ms - source_created_ms`。未送达或时间不一致返回 `null`。同步标记仅用于 `target_syncs.delivery_task_id` 对应回执的线路。 |
| `alerts` | `pending_alerts` 中仍待处理的通知计数与最近 30 条。内部聚合窗口与重试索引控件不计作通知。摘要仅显示已脱敏文案、类别和时间。 |
| `logs` | 当前日志文件最多读取尾部 256 KiB，返回最近 100 条可解析的时间、级别、记录器与消息。缺文件与非法行各自提示，非法行原文不进入响应。级别和关键词过滤在本地页面完成。 |

独立 `fwd-cli console [--host 127.0.0.1] [--port 8765] [--open-browser]` 只读环境、日志、YAML 与现有 SQLite。旧部署路径仅展示格式，独立模式不导入 Python 部署模块。数据库使用 `mode=ro`、`query_only` 和有时限的只读事务，跳过建库、迁移和写权限探测。存在配对 WAL 与 SHM 时使用 SQLite 的 WAL 读取协调。已完成检查点且无边车文件的数据库使用只读不可变连接，前后校验文件标识。出现新写入或缺失成对文件时返回暂不可读，由下次刷新重试。同一个 SQLite 快照支撑页面的数据库面板。

`fwd-cli run --console [--console-port 8765] [--open-browser]` 使用已经加载的部署配置为页面提供只读摘要。未开启总台时保持原守护进程入口。监听失败或总台工作异常只记录安全诊断，主转发继续运行。关闭时释放监听器并回收服务线程。仅显式请求 `--open-browser` 时尝试打开本机浏览器，无图形会话、启动失败或超时仅提示。访问地址由终端输出。

返回字段采用白名单。环境值只展示已配置或缺失，Webhook 的 URL 整体掩码。部署别名、诊断文案与日志还会以已知凭据和 `domain/masking.py` 规则二次脱敏。接口省略原消息、用户身份与会话原生 ID、浏览器目录、规则字面量、原始日志对象、任意扩展字段及异常堆栈。HTTP 错误使用固定文案。回环接口信任能访问该端口的本机进程，SSH 隧道须绑定客户端回环。

## 5. 阶段 3 配置中心与重启契约

V2 扩展阶段 2 的 GET 路由，保留只读监控。写端点只接受 JSON，限 1 MiB。监听继续固定为 `127.0.0.1`。每次总台启动生成随机 Token，由无缓存的同源 `GET /api/config` 下发，前端仅保存在内存。写请求须携带单个匹配的 `X-Console-Token`，Host 必须是当前监听地址和端口，出现的 Origin 与 Referer 必须分别具有相同的 HTTP 源。拒绝跨站请求。读取配置也要求当前监听源，SSH 隧道的客户端、服务端端口须一致。

| 路由 | 请求与成功响应 |
| --- | --- |
| `GET /api/config` | 返回 `token`、`mode`、`restart_available`，以及 `deployment`、`rules`、`env`。YAML 文档包含 `editable`、`revision`、`data`，无法读取或编辑时带安全提示。环境项返回白名单内字段与 `revision`，密钥项只含 `is_set`、固定掩码与字段元数据。 |
| `POST /api/config/deployment` | `{revision, data}`，其中 data 为阶段 1 的完整部署映射。Webhook 的地址和签名密钥输入留空时按同一目标、账号绑定保留旧值。返回 `{saved: true, revision}`。 |
| `POST /api/config/rules` | `{revision, data}`，其中 data 为包含 customers、sources、rules 的完整规则快照。源端点中的 URL 用空输入加保留提示表示。按同一 source_id 留空保留旧地址。返回 `{saved: true, revision}`。 |
| `POST /api/config/env` | `{revision, data}`，data 为待更新白名单键值的映射。保留未纳管项和原有行结构。密钥空值或省略保留原值。返回 `{saved: true, revision}`。 |
| `POST /api/config/apply` | `{revisions: {deployment, rules, env}}`。复用 CLI 的完整快照校验与入库事务，返回 `{applied: true, version}`。伴随进程的部署或环境与磁盘版本不一致时返回 `409 restart_required`，由重启端点完成停机后应用。 |
| `POST /api/control/restart` | 同一版本请求。伴随模式预检通过时先返回 `202 {accepted: true}`，再停止旧引擎，完整回收资源，应用磁盘规则并重启。独立模式返回 `409 restart_unavailable`。 |

错误返回 `{error, code}`，字段和值仅包含安全诊断。403 表示来源或 Token 校验失败，400 表示请求格式错误，409 表示旧版部署、过时版本、运行中的另一引擎或重启条件不满足，413 表示体积超限，415 表示内容类型不支持，422 表示配置不合法，503 表示读写或 SQLite 暂不可用。使用独立的启动级私钥对版本做 HMAC 签名，避免泄露低熵密钥并检测过期表单。读操作和校验失败不得修改配置、备份或规则库。

配置目录取 CLI 启动工作目录。规则文件取该目录下的 `rules.yaml`，环境文件取 `.env`，部署路径取启动时的 `FWD_DEPLOYMENT`。未指定时显示选择 YAML 的说明。独立或伴随模式启用 YAML 时，应由管理员在 CLI 环境选择该部署路径。数据库、部署路径、配置目录和重启控制选项由进程启动参数固定。进程环境覆盖的字段在 Web 上锁定。备份与替换沿用阶段 1 原子工具，按目录协调 Web 操作。服务端从已知密钥和 Webhook 地址中识别可能混入的凭据，URL、密钥及私有文件均不得写入响应错误或日志。

旧版 Python 路径或模块名的部署在浏览器中始终只读，提供 `fwd-cli convert-deployment` 迁移提示。独立模式不会执行旧 Python 模块，因此需要绑定验证的规则保存和应用须走 CLI。伴随模式可用启动时已加载的可信绑定校验规则。旧版 Python 的环境变更与重启应用由 CLI 管理。

使用同库进程互斥保护守护进程和独立 Web 应用。已有守护进程持锁时，独立总台仍可保存文件。依赖升级前的守护进程须正常停止再切换版本。伴随模式下使用现有规则热同步机制发布兼容的规则变更。已经入库的真实会话身份需要保留原别名，切换会话时增加新别名，避免旧任务被转投。需要重启时，在旧引擎完全退出后应用获准的配置版本。应用失败保留原 SQLite 快照，恢复原引擎并在总台显示安全错误。进程已收到重启请求后，同一总台拒绝并发写操作。配置文件与规则库分别使用文件原子替换和 SQLite 事务，避免半写文件及部分入库。

受 systemd 管理时由服务模板设置显式模式，守护进程完成退出清理后返回退出码 75，由 systemd 拉起。前台伴随模式清理资源后用当前 Python 入口重启同一服务。前端在收到 202 后轮询本地 API，等待新进程的启动 Token 再恢复操作。现有 Linux 服务升级后须采用同库互斥的新版守护进程。

## 6. 阶段 1 验证

对 `run`、`apply`、旧模块名和 Python 路径、YAML 双后缀、迁移失败及写入回滚进行离线验证。验证日志 UTF-8、脱敏、终端同时输出及轮转留存。静态检查与所有可离线执行的 pytest 用例须通过。记录因禁止启动真实浏览器而排除的用例数量，供阶段验收核对。

## 7. 阶段 4 · Step 1 首次启动与可选管理员告警

`fwd-cli run` 和总台保存环境配置时，若工作目录的 `.env` 缺少回执签名密钥或该值为空，使用 `secrets.token_hex(32)` 生成并落盘。后续启动复用文件中的密钥。总台留空保留已有值。新文件、备份及原子替换沿用 §2 的私有写入契约，保留原文件的注释和其他配置。非空进程密钥优先，空的同名进程变量使用文件值。独立总台读取配置及规则预检均不生成密钥。首次应用真人账号规则时仍校验账号、会话和显式填写的密钥。

管理员飞书 Webhook 与 SMTP 可独立启用。两者均留空时，告警按原聚合策略写入本地脱敏日志；此前断网留下的待补发记录保留至重新启用外部通道。单通道只向所配通道投递。双通道按 BR-07 优先飞书、失败切换 SMTP。

启用 Webhook 需要有效的 HTTPS 地址。启用 SMTP 须填写主机、端口、发件人和收件人，用户名与密码须成对填写或均留空。TLS 模式支持 `implicit` 和 `starttls`，未指定时 465 使用前者、其他端口使用后者。旧模板中单独的 `ADMIN_SMTP_PORT=587` 属于部分配置，停用 SMTP 时应一并清空。守护进程启动、总台保存环境及规则应用均校验有效配置，返回诊断只列字段及原因。
