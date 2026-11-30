# 部署配置与本地控制总台契约

本契约补充 [项目宪法](constitution.md)、[技术方案 §4](plan.md) 和 [验收规约](validate-checklist.md)。阶段 1 落地部署配置和日志。本地总台的接口与权限留待阶段 2、3 通过相应 SDD 范围评审后实施。现有规则热同步继续遵循 [BR-05](spec.md) 与 `fwd-cli apply` 的 SQLite 事务契约。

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

仅允许绑定 `127.0.0.1`，拒绝 `0.0.0.0` 及其他监听地址。静态资源随项目提供，零外部 CDN 与 Node.js 构建依赖。阶段 2 只读。阶段 3 采用表单校验、配置原子保存和优雅重启，部署绑定与凭据通过重启生效。已有 `fwd-cli apply` 的 SQLite 规则热同步契约继续适用。总台返回的配置与日志沿用服务端脱敏边界。

## 5. 阶段 1 验证

对 `run`、`apply`、旧模块名和 Python 路径、YAML 双后缀、迁移失败及写入回滚进行离线验证。验证日志 UTF-8、脱敏、终端同时输出及轮转留存。静态检查与所有可离线执行的 pytest 用例须通过。记录因禁止启动真实浏览器而排除的用例数量，供阶段验收核对。
