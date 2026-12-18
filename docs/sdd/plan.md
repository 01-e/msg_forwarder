# Technical Implementation Plan（技术实施方案｜最终定稿版）：情报与消息自动转发系统（V1）

> **文档状态**：最终定稿（Step 4 已锁定，`TD-01 = 选项 C`、`TD-02 = 选项 A` 均已拍板）
>
> **合规声明**：本方案严格遵循 `constitution.md` 全部条款，100% 覆盖定稿版 `spec.md` 中 `BR-01` 至 `BR-07` 与 `AC-01` 至 `AC-13`，不增删任何业务功能范围。

## 1. 技术栈与外部依赖选型（对齐 `CONST-TECH-*`）

| 能力域 | 选型组件 | 选型理由与宪法条款依据 |
| :--- | :--- | :--- |
| **运行时与包管理** | Python 3.11+、`asyncio`、`uv` | 遵循 `CONST-TECH-02`；单进程异步协程满足百级至千级 IO 转发，避免多语言跨进程开销。 |
| **持久化与并发控制** | SQLite 3 + `aiosqlite` | 遵循 `CONST-TECH-01`、`CONST-TECH-03`；不引入 Redis/MQ，直接以 WAL 模式 + 唯一索引 + `busy_timeout=5000ms` 实现落盘、幂等与队列调度。 |
| **网络与协议采集** | `httpx`、`websockets` | 遵循 `CONST-TECH-04`、`CONST-ARCH-01`；用于小众网页直连抓包、飞书机器人/OpenAPI 请求与轻量图片下载。 |
| **浏览器自动化** | `playwright`（Chromium 无头） | 遵循 `CONST-TECH-04`；用于飞书网页版持久化上下文监听/真人小号发送，及小众网页无接口时的兜底监听与上下文防盗链抓图。 |
| **媒体处理** | `Pillow` | 用于单张源图片体积超过 10MB 时本地等比压缩至 9MB 以内。 |
| **配置与模型校验** | `pydantic` v2、`pydantic-settings`、`PyYAML` | 遵循 `CONST-DEV-01`、`CONST-SEC-01`；强类型校验 `rules.yaml` 规则文件与 `.env` 凭据注入。 |
| **运维命令行（CLI）** | `typer` | 提供无 Web 前端下的 YAML 规则校验同步、热加载触发、队列清空、停用客户强行重放与紧急暂停能力。 |
| **告警与资源监控** | `aiosmtplib`、`psutil` | 遵循 `CONST-ARCH-04`、`CONST-ARCH-05`；异步邮箱兜底告警与 4 核 4G 内存/磁盘探针。 |
| **日志与质量门禁** | `structlog`、`pytest`、`pytest-asyncio`、`ruff`、`mypy` | 遵循 `CONST-QUAL-03`、`CONST-SEC-01`、`CONST-DEV-01/02`；内置凭据脱敏处理器。 |

## 2. 系统分层架构与代码目录规划（对齐 `CONST-ARCH-02`、`CONST-ARCH-04`）

采用**端口与适配器（六边形）分层架构**，核心业务领域层严禁导入 `aiosqlite`、`httpx`、`playwright` 等外部驱动：

```text
src/fwd/
├── domain/                       # 纯领域层（零外部 I/O 依赖，可独立单测）
│   ├── models.py                 # 领域实体、状态枚举（DeliveryStatus/SessionStatus/SourceState）
│   ├── filter_engine.py          # BR-03 发言人白黑名单 + 严格大小写关键词 + 图片开关判定引擎
│   ├── cycle_detector.py         # BR-03 全局规则有向图 DFS 环路检测（拦截 A->A 及 A->B->A）
│   ├── formatter.py              # BR-02 普通文本、引用回复、飞书卡片纯文本降级格式化器
│   └── masking.py                # CONST-SEC-01 统一凭据脱敏函数（>8位前4后4，<=8位全掩码）
├── ports/                        # 抽象接口层（Protocol 定义）
│   ├── repositories.py           # 存储仓储接口
│   ├── source_adapter.py         # 源采集驱动接口（含离线补抓、撤回/编辑事件回调）
│   ├── sender_adapter.py         # 下游投递驱动接口（声明能力矩阵：单气泡/原地编辑/撤回）
│   └── alert_adapter.py          # 独立管理员告警接口（物理隔离于 sender_adapter）
├── application/                  # 应用编排层
│   ├── config_service.py         # rules.yaml 解析校验（冲突词/环路/发言人冲突）、入库与热加载版本号推进
│   ├── ingestion_service.py      # BR-01 水位线截断、源消息落盘、自身账号过滤、1对N拆单
│   ├── mutation_service.py       # BR-04 源消息撤回/编辑状态同步编排（在途重判/已发同步/拦截转命中）
│   ├── dispatcher.py             # BR-06 租户隔离队列、并行/串行1.5s节流、在途二次校验、3次重试与死信
│   ├── recovery_scanner.py       # 每10秒扫描到期任务；超时30s按发送阶段处理僵尸 SENDING
│   ├── alert_service.py          # BR-07 5分钟死信聚合防轰炸、飞书主+邮箱备切换、断网本地缓存补推
│   └── maintenance_service.py    # 每日09:00日报、上游静默断流巡检、内存/磁盘探针、24h图片与30d日志清理
├── adapters/                     # 基础设施与外部驱动层
│   ├── feishu_dom.py              # 共享飞书 DOM 与消息模型取证、会话及行定位
│   ├── maintenance_io.py          # 宿主机资源探针、图片缓存与历史清理
│   ├── db/
│   │   ├── connection.py         # SQLite WAL 初始化、外键开启、迁移脚本执行器
│   │   └── sqlite_repos.py       # 参数化 SQL 仓储实现（CONST-SEC-02）
│   ├── media/
│   │   └── media_manager.py      # 防盗链抓取（浏览器上下文fetch/截图 + Referer注入）、2次重试、Pillow压缩
│   ├── sources/
│   │   ├── niche_web_api.py      # 小众网页 HTTP/WS 直连采集（递增序号指纹）
│   │   ├── niche_web_browser.py  # 小众网页 Playwright 兜底监听（屏蔽初始历史 DOM）
│   │   ├── feishu_web_source.py  # 飞书网页持久化上下文监听、心跳保活、<=1h离线历史补抓、撤回/编辑捕获
│   │   └── feishu_web_protocol.py # 生产页面的采集协议、虚拟列表历史与媒体解析
│   ├── senders/
│   │   ├── feishu_app_bot.py     # 飞书自建应用机器人 OpenAPI 投递、原地编辑与撤回实现（全能力首选）
│   │   ├── feishu_webhook.py     # 飞书自定义群机器人 Webhook 投递实现（极简纯文本群推送）
│   │   ├── feishu_real_acct.py   # 飞书专用小号 Playwright 投递、原地编辑与撤回实现（外部群/私聊/真人身份）
│   │   └── feishu_real_ui.py     # 生产页面的草稿、上传、提交回执、编辑与撤回交互
│   └── alerts/                   # 独立告警适配器包，严禁引用 forward_rules 表
│       ├── admin_feishu.py       # 管理员专属飞书告警机器人
│       └── admin_smtp.py         # 管理员兜底邮箱告警
└── cli/
    └── main.py                   # Typer CLI 入口（fwd-cli：run/apply/purge/replay/pause-all/resume-all/session-recover/status/dlq）
```

### 通道能力声明矩阵与梯次分工（支撑 `BR-02` 单气泡降级与 `BR-04` 撤回/编辑兜底）

每个 `SenderAdapter` 显式暴露只读能力属性，应用编排层据此确定性路由，无硬编码猜测；运维选型按 `FEISHU_APP_BOT -> FEISHU_WEBHOOK -> FEISHU_REAL_ACCOUNT` 梯次优先：

| 投递驱动 | `supports_single_bubble_mixed` | `supports_image_upload` | `supports_recall` | `supports_inline_edit` | 适用场景 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `FeishuAppBotSender` | `True`（`post` 富文本） | `True` | `True` | `True` | **全能力首选**：目标群允许拉入自建应用机器人且客户不介意机器人标识；零浏览器内存开销、无封号风险。 |
| `FeishuWebhookSender` | `False` | `False` | `False` | `False` | **极简纯文本群推送**：接入成本最低；撤回/编辑不支持时触发静默告警管理员 + 补发新消息。 |
| `FeishuRealAccountSender` | `True` | `True` | `True`（受飞书时限约束） | `True`（失败则走撤回 + 补发） | **专攻外部群/私聊与真人身份**：Playwright 托管客户提供的独立专用小号。 |

- 应用机器人使用 OAuth `client_credentials` 换取 Bearer `access_token`，按 `expires_in` 缓存与刷新，消息接收地址使用 OpenAPI `chat_id`。
- `PARALLEL` 下仅绑定真人小号的任务按该账号 FIFO 串行节流。应用机器人与 Webhook 的不同目标可并发，即使填写了机器人账号 ID。`SERIAL_SAFE` 仍按配置串行，并使用至少 1.5 秒的间隔。
- `FEISHU_MEMORY_LIMIT_BYTES` 接受正整数字节数。飞书采集与真人代发共享的 Chromium 实例默认使用 `1610612736`（1536 MiB），小众浏览器适配器默认使用 `800000000`。显式配置值覆盖这两项默认。真人网页发送与原地编辑共用 BR-02 的换行及图文呈现规则，整次发送回执使用稳定的 `FEISHU_RECEIPT_HMAC_KEY` 关联原会话和消息。

## 3. SQLite 数据库表结构与索引设计（对齐 `CONST-TECH-03`、`CONST-ARCH-03`）

实际建库包含 9 张应用表和 8 个显式索引。SQLite 自动生成的内部表与索引单独计数。

初始化连接强制执行：

```sql
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
```

### 3.1 `customers`（租户客户表）

| 字段名 | 类型 | 约束 | 说明 |
| :--- | :--- | :--- | :--- |
| `customer_id` | TEXT | PRIMARY KEY | 租户唯一标识 |
| `customer_name` | TEXT | NOT NULL | 客户备注名称 |
| `status` | TEXT | NOT NULL CHECK (`status` IN ('ENABLED','DISABLED')) | 客户总开关 |
| `created_at_ms` | INTEGER | NOT NULL | 创建时间（毫秒） |
| `updated_at_ms` | INTEGER | NOT NULL | 更新时间（毫秒） |

### 3.2 `source_channels`（源通道与会话状态表）

| 字段名 | 类型 | 约束 | 说明 |
| :--- | :--- | :--- | :--- |
| `source_id` | TEXT | PRIMARY KEY | 源通道唯一标识 |
| `source_type` | TEXT | NOT NULL CHECK IN ('NICHE_WEB_API','NICHE_WEB_BROWSER','FEISHU_CHAT') | 采集驱动类型 |
| `target_endpoint` | TEXT | NOT NULL | 源网页 URL 或飞书源群/个人会话 ID |
| `auth_profile_path` | TEXT | DEFAULT '' | 持久化浏览器上下文/会话目录路径 |
| `own_account_ids_json` | TEXT | NOT NULL DEFAULT '[]' | 本系统自身发送账号 ID 列表（`BR-03` 忽略自我消息） |
| `heartbeat_interval_sec` | INTEGER | NOT NULL DEFAULT 30 | 保活心跳间隔（秒） |
| `silent_alert_hours` | INTEGER | NOT NULL DEFAULT 4 | 静默断流阈值（小时） |
| `active_window` | TEXT | NOT NULL DEFAULT 'MON-FRI 08:00-23:00' | 静默检测活跃时段 |
| `session_status` | TEXT | NOT NULL DEFAULT 'ONLINE' CHECK IN ('ONLINE','RECONNECTING','OFFLINE_ALERTED') | 当前会话状态 |
| `offline_since_ms` | INTEGER | DEFAULT NULL | 进入掉线时刻（用于计算是否超过 1 小时离线补发上限） |
| `last_watermark_ms` | INTEGER | NOT NULL DEFAULT 0 | 已落盘的最后一条源消息时间戳 |
| `last_msg_at_ms` | INTEGER | NOT NULL DEFAULT 0 | 最近一次新消息入库时刻（用于静默断流巡检） |
| `status` | TEXT | NOT NULL DEFAULT 'ENABLED' CHECK IN ('ENABLED','DISABLED') | 源通道启用状态 |

### 3.3 `forward_rules`（转发规则表）

| 字段名 | 类型 | 约束 | 说明 |
| :--- | :--- | :--- | :--- |
| `rule_id` | TEXT | PRIMARY KEY | 规则唯一标识 |
| `customer_id` | TEXT | NOT NULL REFERENCES `customers`(`customer_id`) | 所属租户客户 |
| `source_id` | TEXT | NOT NULL REFERENCES `source_channels`(`source_id`) | 监听源通道 |
| `target_list_json` | TEXT | NOT NULL | JSON 数组：`[{"target_id","sender_type","sender_account_id"}]` |
| `speaker_whitelist_json` | TEXT | NOT NULL DEFAULT '[]' | 发言人白名单（空表示转发全部） |
| `speaker_blacklist_json` | TEXT | NOT NULL DEFAULT '[]' | 发言人黑名单 |
| `include_keywords_json` | TEXT | NOT NULL DEFAULT '[]' | 包含词列表（严格大小写 OR） |
| `exclude_keywords_json` | TEXT | NOT NULL DEFAULT '[]' | 排除词列表（严格大小写 OR） |
| `allow_image` | INTEGER | NOT NULL DEFAULT 1 CHECK IN (0,1) | 允许转发图片开关 |
| `dispatch_mode` | TEXT | NOT NULL CHECK IN ('PARALLEL','SERIAL_SAFE') | 并行或串行安全模式 |
| `serial_interval_ms` | INTEGER | NOT NULL DEFAULT 1500 | 串行模式同账号间隔（毫秒） |
| `effective_start_time_ms` | INTEGER | NOT NULL | 启动或重激活/清队后的有效水位线 |
| `rule_updated_at_ms` | INTEGER | NOT NULL | 最近一次热更新保存时间戳 |
| `status` | TEXT | NOT NULL DEFAULT 'ENABLED' CHECK IN ('ENABLED','DISABLED') | 规则启用状态 |

### 3.4 `source_messages`（源消息落盘表）

| 字段名 | 类型 | 约束 | 说明 |
| :--- | :--- | :--- | :--- |
| `msg_uid` | TEXT | PRIMARY KEY | 幂等唯一键（有原生 ID：`{source_id}:{native_id}`；无原生 ID：`{source_id}:seq:{seq}` 或 `{source_id}:dom:{node_key}:{seq}`） |
| `source_id` | TEXT | NOT NULL REFERENCES `source_channels`(`source_id`) | 来源通道 |
| `native_msg_id` | TEXT | DEFAULT NULL | 飞书原生消息 ID（用于撤回/编辑事件反查定位） |
| `sender_id` | TEXT | DEFAULT '' | 发言人唯一标识（用于白/黑名单与自身账号识别） |
| `sender_name` | TEXT | DEFAULT '' | 发言人展示名 |
| `msg_type` | TEXT | NOT NULL CHECK IN ('TEXT','IMAGE','MIXED','LINK','QUOTE_DOWNGRADED','CARD_DOWNGRADED') | 标准化消息类型 |
| `raw_text` | TEXT | NOT NULL DEFAULT '' | 标准化或最新编辑后的正文 |
| `image_assets_json` | TEXT | NOT NULL DEFAULT '[]' | `[{"orig_url","local_path","status"}]` |
| `source_state` | TEXT | NOT NULL DEFAULT 'ACTIVE' CHECK IN ('ACTIVE','EDITED','RECALLED') | 源消息当前生命周期状态 |
| `source_created_ms` | INTEGER | NOT NULL | 源消息产生时间戳 |
| `ingested_at_ms` | INTEGER | NOT NULL | 入库时间戳 |
| `updated_at_ms` | INTEGER | NOT NULL | 最近编辑或撤回更新时间 |

关键索引：

```sql
CREATE INDEX idx_src_msg_native ON source_messages(source_id, native_msg_id);
CREATE INDEX idx_src_msg_ingested ON source_messages(ingested_at_ms);
```

### 3.5 `delivery_tasks`（投递任务与状态机表）

| 字段名 | 类型 | 约束 | 说明 |
| :--- | :--- | :--- | :--- |
| `task_id` | INTEGER | PRIMARY KEY AUTOINCREMENT | 投递任务自增 ID |
| `idempotency_key` | TEXT | NOT NULL UNIQUE | 硬幂等唯一键：`{msg_uid}:{rule_id}:{target_id}:{dispatch_gen}`（首派 `gen=0`，合法编辑补发递增 `gen`） |
| `msg_uid` | TEXT | NOT NULL REFERENCES `source_messages`(`msg_uid`) | 关联源消息 |
| `customer_id` | TEXT | NOT NULL REFERENCES `customers`(`customer_id`) | 所属租户客户 |
| `rule_id` | TEXT | NOT NULL REFERENCES `forward_rules`(`rule_id`) | 所属规则 |
| `target_id` | TEXT | NOT NULL | 下游目标标识 |
| `sender_type` | TEXT | NOT NULL CHECK IN ('FEISHU_WEBHOOK','FEISHU_APP_BOT','FEISHU_REAL_ACCOUNT') | 投递驱动类型 |
| `sender_account_id` | TEXT | NOT NULL DEFAULT '' | 发送方账号 ID（用于串行队列隔离） |
| `dispatch_mode` | TEXT | NOT NULL CHECK IN ('PARALLEL','SERIAL_SAFE') | 投递模式 |
| `status` | TEXT | NOT NULL CHECK IN ('PENDING','SENDING','RETRY_WAIT','SUCCESS','DEGRADED','DEAD_LETTER','CANCELLED') | 状态机 |
| `retry_count` | INTEGER | NOT NULL DEFAULT 0 | 已重试次数（0 至 3） |
| `next_retry_at_ms` | INTEGER | NOT NULL DEFAULT 0 | 下次可调度时间 |
| `locked_at_ms` | INTEGER | DEFAULT NULL | `SENDING` 加锁时间，用于超时筛选 |
| `send_phase` | TEXT | `CLAIMED` / `STARTED` / NULL | 区分已领取和已进入外发。旧库的 NULL 表示结果未知 |
| `claim_token` | TEXT | DEFAULT NULL | 标识领取者，防止旧执行者覆盖新领取结果 |
| `lease_renewed_at_ms` | INTEGER | DEFAULT NULL | 已开始外发任务的续租时间 |
| `downstream_msg_id` | TEXT | DEFAULT NULL | 下游成功发送后返回的消息 ID（支撑 `BR-04` 同步撤回/原地编辑） |
| `force_replay_flag` | INTEGER | NOT NULL DEFAULT 0 | 仅当管理员经多次确认对停用客户强行重放时置 1 |
| `error_reason` | TEXT | NOT NULL DEFAULT '' | 死信、降级或取消原因（凭据已脱敏） |
| `created_at_ms` | INTEGER | NOT NULL | 建单时间 |
| `delivered_at_ms` | INTEGER | DEFAULT NULL | 成功/降级送达时间（用于计算 P95 延迟） |
| `updated_at_ms` | INTEGER | NOT NULL | 状态更新时间 |

关键索引：

```sql
CREATE UNIQUE INDEX uq_delivery_idem ON delivery_tasks(idempotency_key);
CREATE INDEX idx_delivery_sched ON delivery_tasks(status, next_retry_at_ms);
CREATE INDEX idx_delivery_customer_status ON delivery_tasks(customer_id, status);
CREATE INDEX idx_delivery_msg_uid ON delivery_tasks(msg_uid, status);
CREATE UNIQUE INDEX uq_delivery_destination_task ON delivery_tasks(msg_uid, sender_type, target_id, task_id);
```

恢复扫描结合发送阶段、领取者和租约判断。超时且可确认尚未开始外发的任务重新排队。已进入外发或旧记录缺少阶段证据时，确认领取者失效后转死信并告警管理员。

### 3.6 运维辅助表

- **`channel_session_events`**：记录每次会话状态切换（`event_id`, `source_id`, `account_id`, `from_status`, `to_status`, `reason`, `created_at_ms`），支撑每日健康报告统计“近 7 日账号掉线次数”。
- **`system_meta`**：单行键值表（`key PRIMARY KEY`, `value`, `updated_at_ms`），存储 `config_version`（热加载版本号）与 `global_paused`（紧急熔断开关）。
- **`pending_alerts`**：当飞书主告警与邮箱兜底双通道因宿主机断网均失败时，将告警事件持久化落盘，外网恢复后由 `alert_service` 合并补发 1 条断网汇总并清空。
- **`target_syncs`**：以 `(msg_uid, sender_type, target_id)` 为主键，记录编辑或撤回事件、同步修订号、是否待处理及当前归属任务。关联任务外键由 `uq_delivery_destination_task` 支撑，`idx_target_sync_pending` 按 `event_at_ms` 对 `pending=1` 的记录建部分索引。

## 4. 运维 CLI 与热加载契约（声明式 YAML 单一真相）

主守护进程（`fwd-cli run`）与运维命令共享同一 SQLite WAL 库。管理员在本地维护 `rules.yaml`，通过 `fwd-cli apply -f rules.yaml` 一次性校验并热同步入库；每次配置变更提交事务时原子递增 `system_meta.config_version`，守护进程每 **2 秒** 轻查一次版本号并在内存重建规则快照，满足 **5 秒内热生效**且无需重启进程。

`apply` 与 `run` 使用同一部署定义（`FWD_DEPLOYMENT`）。默认飞书网页源用其原生会话 ID，自定义源可由 `source_conversations` 为源标识提供会话映射。真人目标使用 `conversations` 的 `conversation_id`。App Bot 与 Webhook 用 `target_conversations[(sender_type, target_id)]` 声明同一口径的实际会话身份，App Bot 的 OpenAPI 地址与规则别名不同时，通过 `app_bot_destinations` 绑定真实投递地址。配置提交前解析源和目标绑定，按实际会话身份检查包含停用边的全图。入站拆单与编辑同步用同一会话身份合并重叠路由，并保留发送渠道、别名与回执用于后续操作。

| CLI 命令 | 参数与校验逻辑 | 事务与副作用 |
| :--- | :--- | :--- |
| `fwd-cli apply -f <rules.yaml>` | 解析客户、源通道及规则，校验词条和名单互斥、部署绑定完整性及实际会话的全局 DFS 环路。启用和停用边均进入图。任一失败退出非零码并保留原配置和队列。 | 校验通过后在单事务内更新表、写入 `rule_updated_at_ms`；若检测到任意客户或规则状态由 `DISABLED -> ENABLED`，**自动将该范围所有 `PENDING`/`RETRY_WAIT` 任务置为 `CANCELLED` 并重置 `effective_start_time_ms = NOW()`**；递增 `config_version`。 |
| `fwd-cli purge` | `--customer <id>` 或 `--rule <id>`（二选一必填） | 批量将目标名下 `PENDING`/`RETRY_WAIT` 置为 `CANCELLED`（`MANUAL_PURGE`），重置对应 `effective_start_time_ms = NOW()`，递增 `config_version`。 |
| `fwd-cli replay` | `--task-id <id>`（仅限 `DEAD_LETTER` 状态） | 若所属客户为 `ENABLED`：重置 `status='PENDING'`, `retry_count=0`。若所属客户为 `DISABLED`：**禁止直接重放**；必须传入 `--force-disabled` 并强制触发两轮交互式手动确认（第一轮输入客户 ID，第二轮输入 `CONFIRM FORCE REPLAY`），全部通过后置 `force_replay_flag=1` 与 `status='PENDING'` 单次发出。 |
| `fwd-cli pause-all` / `resume-all` | 无 | 写入 `system_meta.global_paused = 1/0`，3 秒内冻结或恢复所有投递协程。 |
| `fwd-cli session-recover` | `--source <id>` 或 `--account <id>` | 管理员完成重新扫码后执行，将会话状态重置为 `ONLINE`，解除暂停并触发离线检查（飞书源计算 `NOW() - offline_since_ms`：不超过 1 小时自动补抓，超过 1 小时全量跳过并发超限告警）。 |
| `fwd-cli status` / `dlq list` | 可选 `--customer <id>`、`--limit 20` | 输出各源会话状态、队列积压数、内存占用及脱敏后的死信记录。 |

### 4.1 Fleet Admin 宿主机运维（spec.md §9）

**服务边界（FA-01、FA-07）**。从源码仓库启动独立的 Python 3.11+ 进程。CLI 装配服务，应用层通过端口调用文件和 Docker 适配器。复用 `adapters/local_console.py` 的 HTTP 校验、JSON 解析、CSP 和无缓存响应，分别注册两套静态资源与路由。Fleet 固定绑定 `127.0.0.1:8700`，忽略容器内的通配监听设置。仅允许单个匹配端口的回环 Host，核对 Origin、Referer 和跨站标记。写入要求 JSON、单个启动级 `X-Console-Token` 和当前配置版本。资产全部本地提供，不引入新依赖。按部署契约 §4、§5 信任能访问该回环端口的本机进程。该进程具有 Docker 操作权限，仅在受信任的管理主机运行。

**接口和看板（FA-02、FA-04）**。只读 `GET /api/fleet` 返回令牌、默认镜像、配置版本和卡片白名单字段。写接口限 `POST /api/fleet/default-image`、`/api/fleet/clients` 和 `/api/fleet/action`。动作限定为启动、停止、重启、更新和删除。浏览器按项目标识请求，不能传入文件路径、命令或任意 Docker 参数。拒绝过期版本和重复执行中的操作。耗时命令在有界后台任务中执行，返回 202 后由看板轮询实际进度。进程重启后从磁盘和 Docker 重建视图。

- 枚举环境文件，批量读取 Docker 容器状态，按 Compose 项目和服务标签匹配 `fwd`，排除一次性任务和 `init-runtime`。用 `docker stats --no-stream` 获取运行容器内存。分别处理状态查询失败、统计不可用和单份文件损坏。
- 对照项目来源、实际挂载和端口映射。仅在确认目标为对应实例的回环映射、固定总台入口响应正常时，构造 `http://127.0.0.1:<端口>/` 新标签页链接。状态未知或绑定冲突时禁止危险操作。对外仅返回固定诊断，禁止回显命令输出或容器环境。

**文件与开户（FA-03、FA-05、FA-07）**。全部路径以仓库内 `deploy/docker/` 为基准，沿用 `docker-compose.yml` 和 `.env.example`。忽略 `clients/` 内除 `.gitkeep` 外的所有内容。用 `clients/fleet.json` 保存默认镜像，每客户使用 `clients/<CLIENT_NAME>.env`。复用 `config_files.py` 的进程锁、私有备份及原子替换。运行目录和文件在 POSIX 下分别以 0700、0600 创建。沿用现有初始化服务的容器用户权限。

| 字段 | 生成与校验 |
| --- | --- |
| `CLIENT_NAME`、`FLEET_DISPLAY_NAME` | 备注名去边缘空格后限 1 至 48 个汉字、英文字母、数字、空格、短横线或下划线，至少有一个汉字、字母或数字。保留显示名，英文转小写并合并分隔符。含汉字时使用规范化名称的 SHA-256 前 16 位十六进制字符作为后缀。统一加 `fwd-client-` 前缀，拒绝重名和冲突。 |
| `FWD_HOST_PORT` | 在跨进程锁内重扫全部配置、Docker 已发布端口及宿主机监听端口。从 8765 递增探测回环绑定，跳过已预留或绑定失败的端口。无空闲时不写入。 |
| `FWD_RUNTIME_DIR` | 固定为 `./clients/runtime/<CLIENT_NAME>`，按 Compose 文件目录解析。新建须独占，禁止覆盖已保留目录。 |
| `FWD_IMAGE`、`FWD_MEM_LIMIT` | 继承当时的默认镜像和模板内存限额 `2560m`。校验镜像仓库、名称和版本格式，拒绝内嵌凭据、控制字符和变量插值。私有仓库使用宿主机 Docker 已有认证。 |

仅接受白名单纯数据字段，拒绝重复键、插值、命令和额外的 Compose 控制变量。没有备注名时显示项目名。无法核实唯一性或隔离性的配置列出原因，禁止自动改写或接管。确认本机 Docker 可用、项目未被占用后，先落盘再启动。若释放探测端口后被抢占或启动失败，保留已登记的配置和数据，显示可重试状态，禁止重复开户覆盖。对未写入配置的失败仅回收本次独占创建的空目录。

**生命周期（FA-04 至 FA-06）**。以参数数组执行 `docker compose --env-file <客户文件> -f <模板> -p <项目名>`，指定超时并禁用 shell。隔离能覆盖客户字段或项目选择的进程环境。写操作持有项目锁，先核对磁盘版本和容器归属。每次结束重新查询实际状态。

| 操作 | 行为与失败处理 |
| --- | --- |
| 开户、启动、停止、重启 | 开户和启动运行 `up -d`，停止和重启分别用 `stop fwd`、`restart fwd`，避免对初始化服务执行重启。 |
| 更新 | 展示当前和候选镜像，确认后校验本地镜像或拉取仓库镜像。准备失败不影响旧实例。备份并仅更新该客户镜像字段，执行 `up -d` 并检查就绪。失败时保留旧配置和镜像标识供恢复，明确标记实际版本与配置不一致的状态，禁止声称数据已回滚。 |
| 下线 | 容器存在时执行 `down`，不使用 `-v`。独立复查目标项目确实不存在后移除登记和备份，默认保留运行目录。两种删除均以版本核验后的登记显示名称校验确认字段，仍按项目标识定位。清除数据时再次核验项目名、托管目录、唯一归属和无其他挂载，拒绝越界路径、符号链接及 Windows 目录联接。仅清除该项目私有运行目录，成功后移除对应环境文件及备份。遇到权限或清理错误保留登记并提示处理，禁止扩大删除范围。 |

**权限验证**。Ubuntu 初始化会将运行目录交给容器服务用户。清除前须验证操作权限，必要时通过本机已验证的交付镜像，以服务用户在无网络的一次性容器内清空唯一挂载的目标目录，再由宿主机删除空目录。禁止挂载父目录或 Docker 套接字。Windows Docker Desktop 须实测绑定挂载是否满足现有 `scripts/deploy.sh` 的属主和权限检查。如不满足，报告失败并单独评审兼容方案，保留现有私有目录保护。

**启动与交付（FA-01、FA-07）**。两个入口均从脚本位置定位仓库，检查 uv、Compose 和引擎状态。Windows 前台启动并在就绪后打开网页。Ubuntu 后台启动，返回进程标识、日志位置和访问地址。端口占用时明确提示，不能结束其他进程或改绑公网。部署说明覆盖 SSH 双端口转发、镜像准备、数据留存和故障恢复。

## 5. 核心链路时序图

Docker 统一总台沿用 §4 的 SQLite 热同步。部署绑定需要更新时，守护进程在原进程内排空运行资源，应用通过验证的配置，并装配运行资源。浏览器运维从守护进程事件循环协调每个 Profile，刷新使用独立标签页，重新登录等到已有租约释放后独占 Profile。容器运行时重置由同一实例的本地 Unix 套接字交接给守护进程，释放运行资源后重建私有目录中的空白配置。

### 5.1 正常采集、过滤、双模式投递与管理员告警时序

```mermaid
sequenceDiagram
    participant Src as SourceAdapter(网页/飞书)
    participant Ing as IngestionService
    participant DB as SQLite(WAL)
    participant Disp as Dispatcher(租户隔离队列)
    participant Snd as SenderAdapter(AppBot/Webhook/小号)
    participant Alt as AlertService(飞书主+邮箱备)

    Src->>Ing: 推送新消息(含时间戳/发言人/内容/图片)
    Ing->>Ing: 忽略自身发送账号 & 截断早于水位线消息
    Ing->>Ing: MediaManager防盗链抓图(失败重试2次) & 文本降级
    Ing->>DB: INSERT OR IGNORE source_messages (先落盘)
    Ing->>Ing: FilterEngine(白黑名单 + 严格大小写词 + 图片开关)
    Ing->>DB: 1对N拆单 INSERT OR IGNORE delivery_tasks(PENDING)
    Disp->>DB: 原子加锁领取 PENDING -> SENDING
    Disp->>Disp: 二次校验(客户ENABLED + 热加载最新规则)
    alt 校验不通过(停用/清队/新规则拦截)
        Disp->>DB: 更新状态为 CANCELLED
    else 校验通过(并行直接发 / 串行按同账号1.5s节流)
        Disp->>Snd: 执行投递(优先单气泡图文, 不支持则先文后图)
        alt 投递成功(或图文部分图失败静默降级)
            Snd-->>Disp: 返回 downstream_msg_id
            Disp->>DB: 更新为 SUCCESS 或 DEGRADED
            opt DEGRADED 降级
                Disp->>Alt: 触发管理员降级告警(客户静默)
            end
        else 失败
            alt retry_count < 3 且非不可恢复错误
                Disp->>DB: 更新 RETRY_WAIT (next_retry_at = NOW + 2s)
            else 满3次或不可恢复(如纯图全失败/机器人被踢)
                Disp->>DB: 更新 DEAD_LETTER + 写详细脱敏原因
                Disp->>Alt: 首条即发 / 5分钟同类汇总(飞书失败转邮箱)
            end
        end
    end
```

### 5.2 源消息撤回与编辑同步时序（覆盖 `BR-04` 与 `Q-06`）

```mermaid
sequenceDiagram
    participant Src as FeishuWebSource
    participant Mut as MutationService
    participant DB as SQLite(WAL)
    participant Snd as SenderAdapter
    participant Alt as AlertService

    Src->>Mut: 捕获源消息事件(RECALLED 或 EDITED + 新内容)
    Mut->>DB: 按 (source_id, native_msg_id) 反查 source_messages 及关联任务
    alt 事件 = RECALLED (撤回)
        Mut->>DB: 源消息置 RECALLED; 在途 PENDING/RETRY_WAIT 批量置 CANCELLED
        loop 遍历已发任务(SUCCESS/DEGRADED)
            Mut->>Snd: 尝试同步撤回(downstream_msg_id)
            opt 不支持撤回或超过时限失败
                Mut->>Alt: 严守客户静默, 仅向管理员发同步撤回失败告警
            end
        end
    else 事件 = EDITED (编辑修改)
        Mut->>DB: 更新 source_messages.raw_text 与 source_state='EDITED'
        Mut->>Mut: 用最新内容对活跃规则重新执行 FilterEngine 判定
        alt 情况1: 仍在途(PENDING/RETRY_WAIT)
            Mut->>DB: 命中则保持待发(将发新内容), 不命中则置 CANCELLED
        else 情况2: 原先被拦截(无任务) 且 编辑后命中
            Mut->>DB: 补建新 delivery_tasks(PENDING) 正常分发
        else 情况3: 已发送(SUCCESS/DEGRADED) 且 编辑后仍命中
            Mut->>Snd: 优先原地更新(downstream_msg_id)
            opt 不支持原地更新
                Mut->>Snd: 先尝试撤回原消息(失败则静默告警管理员)
                Mut->>DB: 递增 dispatch_gen 建新任务补发修改后内容
            end
        else 情况4: 已发送(SUCCESS/DEGRADED) 且 编辑后不再命中(Q-06选项B)
            Mut->>Snd: 执行同步撤回(失败则静默告警管理员, 绝不补发新内容)
        end
    end
```

## 6. 全量双向追溯矩阵（`spec.md` <-> `plan.md` <-> `constitution.md`）

| `spec.md` 验收标准 | 负责代码模块 | 关键表/索引与机制 | 遵循的宪法条款 |
| :--- | :--- | :--- | :--- |
| **`AC-01` 启动水位线截断** | `ingestion_service.py` | `forward_rules.effective_start_time_ms` 截断过滤 | `CONST-ARCH-03` |
| **`AC-02` 飞书 1 小时内离线补抓 vs 超 1 小时跳过告警** | `feishu_web_source.py`、`alert_service.py` | `source_channels.offline_since_ms`、`last_watermark_ms` | `CONST-QUAL-02` |
| **`AC-03` 无原生编号源连发相同内容** | `niche_web_api.py`、`niche_web_browser.py` | `source_messages.msg_uid`（单调递增序号/DOM 节点键，非纯文本哈希） | `CONST-QUAL-01` |
| **`AC-04` 引用/卡片降级与文件丢弃** | `formatter.py`、`ingestion_service.py` | 纯文本降级模板；文件类型直接记日志跳过 | `CONST-ARCH-02` |
| **`AC-05` 单图/多图静默兜底与图文呈现** | `media_manager.py`、`dispatcher.py`、`senders/*` | 重试 2 次（2s）；能力矩阵判断单气泡或先文后图；多图部分成功置 `DEGRADED`，纯图全失败置 `DEAD_LETTER` | `CONST-ARCH-04` |
| **`AC-06` 发言人白黑名单 + 严格大小写词 + 忽略自身账号** | `filter_engine.py`、`ingestion_service.py` | `own_account_ids_json`、`speaker_whitelist/blacklist_json`（空白名单允许除黑名单外全员）、区分大小写子串包含且包含优先 | `CONST-ARCH-02` |
| **`AC-07` 冲突词/发言人冲突/全局环路拦截** | `config_service.py`、`cycle_detector.py` | `fwd-cli apply` 事务前集合交集校验 + 有向图 DFS 判环 | `CONST-QUAL-01` |
| **`AC-08` 图文混合关闭图片开关** | `filter_engine.py`、`dispatcher.py` | `forward_rules.allow_image=0` 剥离图片仅发 `raw_text` | `CONST-ARCH-02` |
| **`AC-09` 源消息撤回与编辑同步（含 `Q-06`）** | `mutation_service.py`、`senders/*` | `idx_src_msg_native`、`delivery_tasks.downstream_msg_id`、`dispatch_gen`；不支持撤回/编辑严格静默告警；编辑不再命中仅撤回不补发 | `CONST-ARCH-04` |
| **`AC-10` 租户隔离、热更新边界与停用强行重放** | `config_service.py`、`dispatcher.py`、`cli/main.py` | `system_meta.config_version`（2s 轮询热加载）、在途二次校验、`force_replay_flag` 双重交互确认 | `CONST-ARCH-04` |
| **`AC-11` 长期停用重激活自动清队与手动清队** | `config_service.py`、`cli/main.py` | 状态 `DISABLED->ENABLED` 及 `fwd-cli purge` 批量置 `CANCELLED` + 重置水位线 | `CONST-ARCH-03` |
| **`AC-12` 并行延迟、串行 1.5s 节流、重试与重启防重** | `dispatcher.py`、`recovery_scanner.py` | `uq_delivery_idem`、真人账号串行队列、2s 退避 3 次重试、每 10s 检查超时 30s 的僵尸任务。按发送阶段重排或转死信 | `CONST-QUAL-01/02` |
| **`AC-13` 死信 5 分钟聚合与飞书/邮箱主备告警** | `alert_service.py`、`alerts/*`、`maintenance_service.py` | 5 分钟窗口聚合器、`admin_feishu` -> `admin_smtp` 自动降级、`pending_alerts` 断网落盘、凭据脱敏、24h 图片/30d 日志清理 | `CONST-ARCH-04/05`、`CONST-SEC-01` |

## 7. 已锁定技术决策记录（Technical Decisions Log）

| 编号 | 技术决策项 | 最终锁定方案 | 工程落地说明 |
| :--- | :--- | :--- | :--- |
| **TD-01** | 下游“飞书机器人”接入方式 | **选项 C（三适配器并存，按目标群选用）** | 同时实现 `feishu_app_bot.py`、`feishu_webhook.py` 与 `feishu_real_acct.py`。凡目标群允许拉入自建应用机器人且不介意机器人标识，优先使用 `FEISHU_APP_BOT` 替代真人小号以省内存、免掉线；外部群/私聊或强要求真人身份时走 `FEISHU_REAL_ACCOUNT`。 |
| **TD-02** | 日常规则配置数据源模式 | **选项 A（声明式 `rules.yaml` + CLI 热同步）** | 本地维护 `rules.yaml`（便于备份与版本追溯），修改后执行 `fwd-cli apply -f rules.yaml` 完成冲突与环路校验并原子热同步进 SQLite WAL。 |

## 8. 飞书单实例增量

伴随模式根据规则和 Profile 的归属集合选择唯一客户。登录成功沿用原子登记和版本校验。前端只在可安全推断归属时省略客户步骤，冷配置和多归属兼容原流程。侧栏在刷新专用页按实采卡片直接取身份和标题、按 ID 去重，滚动到稳定底部或明确报告边界，打开会话继续核验 ID。共享浏览器遇到单页导航时局部重建观察，保留可靠水位。代发在提交前处理可恢复的页面失效，既有草稿和发布后回执边界不放宽。

## 9. 控制台交互

沿用原生 dialog 和本地资源，限制到视口高度的 85%。共用会话渲染和搜索筛选逻辑，保持选中状态及同群拦截。类型只辅助展示和查找。以 Chromium 计算样式和滚动前后位置验证。

## 总台等待与账号复用（CW）

登录阶段来自提交、任务轮询及二维码状态，前端按单调时钟显示耗时。会话读取按 Profile 显示进度。身份核验在可信消息页使用现有编辑器证据，限时等待异步挂载，刷新可使用已发现会话定位。前端实时读取当前归属的验证结果，后端保存仍核验原生账号与归属。

## 连续转发及运维恢复

采集页执行上下文失效时优先在原标签重新核验租户、账号和源会话，安装观察后按原水位补采。恢复期间与代发导航互斥，健康实时轮询独立。下线清理可在已核验的宿主机普通目录执行，Windows 只读文件仅重试本文件，短暂占用退避五次。不可核验时拒绝清除。伴随总台以保存应用接口成功回执为准，区分生效和界面回读。
