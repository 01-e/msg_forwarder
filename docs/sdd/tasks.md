# Atomic Implementation Tasks（原子化任务清单）：情报与消息自动转发系统（V1）

> **文档状态**：最终定稿（Step 5 已锁定）
>
> **红线约束**：
> 1. 全部任务严格源自已锁定的 `plan.md` 与 `constitution.md`，严禁引入未声明的外部组件或技术方案。
> 2. **每个任务严格修改 2 个文件（严禁超过 3 个文件）**；利用 Python 3.11+ 原生命名空间包特性，无需创建多余空 `__init__.py`。
> 3. 全部依赖关系构成严格有向无环图（DAG），每个任务完成后必须独立通过 `ruff`、`mypy` 与对应 `pytest` 验收命令方可提交 Commit。

## Phase 1：工程骨架与纯领域层（零外部 I/O 依赖）

| 任务编号 | 前置依赖 | 关联 Plan / AC | 修改文件清单（严格不超过 2 个） | 精确实现内容 | 独立完成标准与验收命令 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Task 1** | 无 | `plan.md §1` / `CONST-TECH-02` | 1. `pyproject.toml`<br>2. `.env.example` | 初始化 `uv` 工程、锁定 Python 3.11+ 与 `plan.md §1` 声明依赖，配置 `ruff`、`mypy`、`pytest` 规则与脱敏环境变量模板。 | `uv sync && uv run ruff check .` 零报错通过。 |
| **Task 2** | Task 1 | `plan.md §2` / `AC-01~13` | 1. `src/fwd/domain/models.py`<br>2. `tests/unit/test_models.py` | 定义核心 Pydantic/Dataclass 实体与状态枚举（`DeliveryStatus`、`SessionStatus`、`SourceState`、`DispatchMode`、`SenderCapabilities`）。 | `uv run pytest tests/unit/test_models.py && uv run mypy src/fwd/domain/models.py` 通过。 |
| **Task 3** | Task 1 | `plan.md §2` / `CONST-SEC-01` | 1. `src/fwd/domain/masking.py`<br>2. `tests/unit/test_masking.py` | 实现统一凭据脱敏函数（长度大于 8 位前 4 后 4 中间 `****`，小于等于 8 位全 `****`）及文本中 Webhook/Token 自动脱敏过滤。 | 单测覆盖短串、长串与混合日志文本脱敏；`pytest` + `mypy` 通过。 |
| **Task 4** | Task 2 | `plan.md §2` / `AC-04` | 1. `src/fwd/domain/formatter.py`<br>2. `tests/unit/test_formatter.py` | 实现普通文本原样保留、引用回复纯文本降级（含非文本/已撤回占位）、飞书卡片降级（空字段省行、全空判定）格式化器。 | 单测覆盖全部模板与空字段边角；`pytest` + `mypy` 通过。 |
| **Task 5** | Task 2 | `plan.md §2` / `AC-07` | 1. `src/fwd/domain/cycle_detector.py`<br>2. `tests/unit/test_cycle_detector.py` | 实现全局转发规则有向图 DFS 环路检测，拦截 `A -> A` 自环及 `A -> B -> A` / `A -> B -> C -> A` 多规则闭环并返回具体环路路径。 | 单测覆盖无环、自环、2 节点环、多节点环；`pytest` + `mypy` 通过。 |
| **Task 6** | Task 2 | `plan.md §2` / `AC-06, AC-07, AC-08` | 1. `src/fwd/domain/filter_engine.py`<br>2. `tests/unit/test_filter_engine.py` | 实现发言人白/黑名单（空白名单允许除黑名单外全员）+ 严格大小写字面子串匹配 + 包含优先于排除 + 图片开关完整判定表及词条/名单冲突校验。 | 单测覆盖 `BR-03` 判定表全部 9 行及大小写/冲突边界；`pytest` + `mypy` 通过。 |

## Phase 2：抽象端口与 SQLite WAL 持久化层

| 任务编号 | 前置依赖 | 关联 Plan / AC | 修改文件清单（严格不超过 2 个） | 精确实现内容 | 独立完成标准与验收命令 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Task 7** | Task 2 | `plan.md §2` / `CONST-ARCH-02` | 1. `src/fwd/ports/repositories.py`<br>2. `src/fwd/ports/source_adapter.py` | 定义存储仓储 `Protocol` 接口与源采集适配器 `Protocol` 接口（含启动、停止、离线补抓及撤回/编辑回调契约）。 | `uv run mypy src/fwd/ports/repositories.py src/fwd/ports/source_adapter.py` 零报错。 |
| **Task 8** | Task 2 | `plan.md §2` / `CONST-ARCH-04` | 1. `src/fwd/ports/sender_adapter.py`<br>2. `src/fwd/ports/alert_adapter.py` | 定义投递适配器 `Protocol`（暴露只读能力矩阵及发送/编辑/撤回方法）与物理隔离的管理员告警适配器 `Protocol`。 | `uv run mypy src/fwd/ports/sender_adapter.py src/fwd/ports/alert_adapter.py` 零报错。 |
| **Task 9** | Task 1 | `plan.md §3` / `CONST-TECH-03` | 1. `src/fwd/adapters/db/connection.py`<br>2. `tests/integration/test_db_connection.py` | 实现 SQLite 异步连接工厂：强制开启 `WAL`、`foreign_keys=ON`、`busy_timeout=5000`，按当前 `plan.md §3` 建 9 张应用表与 8 个显式索引。 | 集成测试验证 WAL 开启、唯一索引 `uq_delivery_idem` 生效及外键拦截；`pytest` 通过。 |
| **Task 10** | Task 7, 9 | `plan.md §3` / `AC-01~12` | 1. `src/fwd/adapters/db/sqlite_repos.py`<br>2. `tests/integration/test_sqlite_repos.py` | 实现全量参数化 SQL 仓储（客户、源通道、规则、源消息 `INSERT OR IGNORE`、投递任务原子加锁领取与状态流转、会话事件、`system_meta`、`pending_alerts`）。 | 集成测试验证幂等防重、僵尸锁查询、批量取消与版本递增；`pytest` + `mypy` 通过。 |

## Phase 3：核心应用编排层（状态机、同步与告警）

| 任务编号 | 前置依赖 | 关联 Plan / AC | 修改文件清单（严格不超过 2 个） | 精确实现内容 | 独立完成标准与验收命令 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Task 11** | Task 5, 6, 7 | `plan.md §4` / `AC-07, AC-10, AC-11` | 1. `src/fwd/application/config_service.py`<br>2. `tests/integration/test_config_service.py` | 实现 `rules.yaml` 解析与前置全量校验（冲突词/发言人/按实际会话身份检查全局环路，包含停用边）；单事务入库并刷新 `rule_updated_at_ms`；检测 `DISABLED -> ENABLED` 自动清队并重置水位线；提供手动 `purge` 与 2 秒热加载版本号读取。 | 集成测试覆盖合法/冲突 YAML、自动清队归零、手动清队与热重载；`pytest` 通过。 |
| **Task 12** | Task 4, 6, 7 | `plan.md §5.1` / `AC-01, AC-03, AC-04, AC-06` | 1. `src/fwd/application/ingestion_service.py`<br>2. `tests/integration/test_ingestion_service.py` | 实现自身发送账号忽略、文件类型静默丢弃、启动水位线截断、文本降级、源消息落盘及 1 对 N 规则过滤拆单落库。 | 集成测试覆盖水位线截断、自身账号过滤、无原生 ID 连发与 1 对 N 拆单；`pytest` 通过。 |
| **Task 13** | Task 6, 7, 8 | `plan.md §5.2` / `AC-09` | 1. `src/fwd/application/mutation_service.py`<br>2. `tests/integration/test_mutation_service.py` | 实现源消息撤回同步（取消在途、已发同步撤回、失败静默告警）与编辑同步（在途重判、原拦截转命中补发、已发仍命中原地改或撤回 + 递增 `dispatch_gen` 补发、已发不再命中同步撤回且不补发）。 | 集成测试覆盖 `BR-04` 与 `Q-06` 全部 6 种分支路径；`pytest` 通过。 |
| **Task 14** | Task 6, 7, 8 | `plan.md §5.1` / `AC-05, AC-08, AC-10, AC-12` | 1. `src/fwd/application/dispatcher.py`<br>2. `tests/integration/test_dispatcher.py` | 实现租户/账号独立消费队列、`global_paused` 响应、发送前热加载二次校验（含 `force_replay_flag` 例外放行）、并行/串行 1.5s 节流（`PARALLEL` 仅对已绑定真人账号按账号串行，机器人与 Webhook 的不同目标可并发）、图文单气泡/按序降级、固定 2s 间隔 3 次重试、不可恢复错误直转死信及多图部分失败 `DEGRADED` 处理。 | 集成测试覆盖租户隔离、串行 1.5s 间隔、3 次重试转死信、图文剥离与停用拦截；`pytest` 通过。 |
| **Task 15** | Task 7 | `plan.md §2, §3.5` / `AC-12` | 1. `src/fwd/application/recovery_scanner.py`<br>2. `tests/integration/test_recovery_scanner.py` | 实现每 10 秒后台守护：唤醒到期 `RETRY_WAIT` 与 `PENDING` 任务、按发送阶段处理 `locked_at` 超时 30 秒的僵尸 `SENDING` 任务，已领取且未开始外发的任务续传，已进入外发阶段但回执未知的任务转死信并仅告警管理员。 | 集成测试模拟进程崩溃遗留 `SENDING` 任务并验证 30s 恢复、领取后续传、外发结果不明转死信且零重发；`pytest` 通过。 |
| **Task 16** | Task 3, 7, 8 | `plan.md §2` / `AC-13` | 1. `src/fwd/application/alert_service.py`<br>2. `tests/unit/test_alert_service.py` | 实现死信/降级/撤回失败按 `{customer_id}:{category}` 分组（首条即发 + 5 分钟聚合汇总）、掉线与超 1 小时未补发即时强告警、飞书主失败 1 秒切邮箱备、双通道断网落盘 `pending_alerts` 与恢复补推及全量凭据脱敏。 | 单测模拟 1 分钟 30 条死信聚合、主备切换、断网落盘补推与脱敏检查；`pytest` 通过。 |
| **Task 17** | Task 7, 16 | `plan.md §2, §6` / `AC-13, CONST-ARCH-05` | 1. `src/fwd/application/maintenance_service.py`<br>2. `tests/unit/test_maintenance_service.py` | 实现每日 09:00 运行健康日报、活跃时段上游静默断流巡检（每日每源不超过 2 次）、`psutil` 内存 80%/磁盘 85% 探针、终态满 24h 临时图片物理删除及 30 天历史记录清理。 | 单测覆盖日报指标公式、静默活跃窗判定、资源阈值触发与 24h/30d 清理；`pytest` 通过。 |

## Phase 4：外部基础设施适配器（媒体、告警、投递、采集）

| 任务编号 | 前置依赖 | 关联 Plan / AC | 修改文件清单（严格不超过 2 个） | 精确实现内容 | 独立完成标准与验收命令 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Task 18** | Task 2 | `plan.md §2` / `AC-05` | 1. `src/fwd/adapters/media/media_manager.py`<br>2. `tests/unit/test_media_manager.py` | 实现防盗链图片抓取（支持浏览器上下文二进制传入及 HTTP 注入 `Referer`/`Cookie`/`UA`）、单图失败重试 2 次（间隔 2s）及 `Pillow` 超 10MB 等比压至 9MB 内。 | 单测 Mock 403 重试 2 次失败与超 10MB 压缩验证；`pytest` + `mypy` 通过。 |
| **Task 19** | Task 3, 8 | `plan.md §2` / `AC-13` | 1. `src/fwd/adapters/alerts/admin_feishu.py`<br>2. `tests/unit/test_admin_feishu.py` | 实现管理员专属飞书 Webhook 告警发送器（5 秒超时、内置脱敏、架构层严禁读取业务规则表）。 | 单测 Mock 飞书成功与超时报错路径；`pytest` + `mypy` 通过。 |
| **Task 20** | Task 3, 8 | `plan.md §2` / `AC-13` | 1. `src/fwd/adapters/alerts/admin_smtp.py`<br>2. `tests/unit/test_admin_smtp.py` | 实现管理员 `aiosmtplib` 异步邮件兜底告警发送器（内置脱敏与连接异常封装）。 | 单测 Mock SMTP 正常发送与断网异常；`pytest` + `mypy` 通过。 |
| **Task 21** | Task 8 | `plan.md §2` / `AC-05, AC-12` | 1. `src/fwd/adapters/senders/feishu_webhook.py`<br>2. `tests/unit/test_feishu_webhook.py` | 实现飞书自定义群机器人 Webhook 投递适配器，声明能力矩阵（`supports_recall=False`、`supports_inline_edit=False`），识别不可恢复错误码与 HTTP 429。 | 单测覆盖文本发送、429 可重试异常与机器人被踢不可恢复异常；`pytest` 通过。 |
| **Task 22** | Task 8 | `plan.md §2` / `AC-05, AC-09, AC-12` | 1. `src/fwd/adapters/senders/feishu_app_bot.py`<br>2. `tests/unit/test_feishu_app_bot.py` | 实现飞书自建应用机器人 OpenAPI 适配器：通过 OAuth `client_credentials` 获取并缓存刷新 Bearer `access_token`，以 OpenAPI `chat_id` 投递、图片上传换 `image_key`、`post` 单气泡图文混排发送、原地编辑与撤回接口（全能力矩阵为 `True`）。 | 单测 Mock OpenAPI 换 token、传图、单气泡发送、编辑与撤回；`pytest` 通过。 |
| **Task 23** | Task 8 | `plan.md §2` / `AC-05, AC-09, AC-12` | 1. `src/fwd/adapters/senders/feishu_real_acct.py`<br>2. `tests/unit/test_feishu_real_acct.py` | 实现飞书专用小号 Playwright 投递适配器：持久化上下文加载、单气泡/按序图文发送、原地编辑与撤回动作、会话掉线检测及单上下文内存自重启保护（共用飞书 Chromium 默认 1536 MiB，可配置 `FEISHU_MEMORY_LIMIT_BYTES`）。 | 单测 Mock Playwright 页面行为验证发送、编辑、撤回及掉线异常抛出；`pytest` 通过。 |
| **Task 24** | Task 7, 18 | `plan.md §2` / `AC-03` | 1. `src/fwd/adapters/sources/niche_web_api.py`<br>2. `tests/unit/test_niche_web_api.py` | 实现小众网页 HTTP/WS 直连采集器：单调递增序号 `msg_uid`（防连发误去重）、指数退避重连（2s/4s/8s 满 3 次转 `OFFLINE_ALERTED`）与防盗链图片下载衔接。 | 单测验证连发同文案生成不同 `msg_uid` 及 3 次重连失败切离线态；`pytest` 通过。 |
| **Task 25** | Task 7, 18 | `plan.md §2` / `AC-01, AC-03` | 1. `src/fwd/adapters/sources/niche_web_browser.py`<br>2. `tests/unit/test_niche_web_browser.py` | 实现小众网页 Playwright 兜底监听器：跳过页面初始历史 DOM 节点、浏览器上下文内 `fetch`/截图防盗链取图、60 秒容器失效告警与 800MB 内存保护。 | 单测验证忽略初始 DOM、新增节点唯一键生成及选择器失效告警；`pytest` 通过。 |
| **Task 26** | Task 7, 18 | `plan.md §2` / `AC-02, AC-09` | 1. `src/fwd/adapters/sources/feishu_web_source.py`<br>2. `tests/unit/test_feishu_web_source.py` | 实现飞书网页持久化上下文监听：30s 保活心跳、重连 3 次（间隔 10s）转 `OFFLINE_ALERTED`、恢复时判定 `offline_since_ms`（不超过 1 小时拉历史补抓、超过 1 小时跳过并发超限告警）及撤回/编辑事件捕获。 | 单测覆盖不超过 1 小时补抓、超 1 小时跳过告警、心跳掉线及撤回/编辑事件触发；`pytest` 通过。 |

## Phase 5：运维 CLI 装配与全量规格回归测试

| 任务编号 | 前置依赖 | 关联 Plan / AC | 修改文件清单（严格不超过 2 个） | 精确实现内容 | 独立完成标准与验收命令 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Task 27** | Task 10~26 | `plan.md §4` / `AC-10, AC-11, CONST-DEV-02` | 1. `src/fwd/cli/main.py`<br>2. `tests/integration/test_cli.py` | 装配 `structlog`（接入脱敏器）与 Typer CLI 全部命令。`apply` 前置解析部署绑定，再按真实会话身份判环并与运行时投递去重口径一致。命令包括 `run`、`apply -f`、`purge`、`replay`（停用客户强制 `--force-disabled` + 两轮交互确认）、`pause-all`/`resume-all`、`session-recover`、`status`、`dlq list`。 | 集成测试覆盖全部 CLI 命令及停用客户无确认拦截/双重确认放行；`pytest` 通过。 |
| **Task 28** | Task 27 | `plan.md §6` / `AC-01~AC-13` | 1. `tests/e2e/test_spec_acceptance.py`<br>2. `rules.example.yaml` | 编写端到端全量验收回归套件（以真实 SQLite WAL + Mock 外部网络覆盖 `AC-01` 至 `AC-13` 全部场景）及完整注释的 `rules.example.yaml` 模板。 | `uv run pytest && uv run ruff check . && uv run mypy src` 全绿零警告通过。 |

## 实现增量追溯

| 归属 | 实现增量与回归证据 |
| :--- | :--- |
| Task 9、10、13、15 | SQLite 增加目标同步表、关联索引和发送阶段、领取令牌及续租字段。数据库迁移、原子领取、编辑撤回与故障恢复分别由对应集成测试覆盖。 |
| Task 17 | `adapters/maintenance_io.py` 负责宿主机探针、缓存物理删除及历史留存清理。`test_maintenance_adapters.py` 覆盖实际 SQLite 和测试文件。 |
| Task 23、26、27 | `adapters/feishu_dom.py` 共享真实页面取证，`sources/feishu_web_protocol.py` 实现源观察和回溯，`senders/feishu_real_ui.py` 实现真人发送、编辑与撤回。CLI 默认装配，并传递内存阈值。`test_feishu_web_protocol.py` 使用阻断外网的本地浏览器夹具。 |
| 统一总台真机验收修复 | 飞书历史扫描接受已核验的触顶稀疏窗口。覆盖证据不足时告警并重建实时基线。共享 Chromium 提高默认内存阈值并回收刷新及扫码使用的浏览器资源。 |
| Task 11、12、13、27、28 | 启用与停用边使用同一会话映射判环。`apply` 缺失部署绑定时保留原库与队列。同一消息向多个别名或通道映射的同一实际会话只建一个初始任务，编辑同步沿用其回执。CLI 集成测试覆盖拒绝与回滚，以及编辑切换通道后的同会话去重。 |

## 执行顺序检查（无环校验）

- **Phase 1（Task 1 -> Task 2~6）**：纯领域模型、脱敏、降级格式化、环路检测与过滤引擎，全部零外部依赖，可并行或顺序完成。
- **Phase 2（Task 7~10）**：抽象端口与 SQLite WAL 持久化层就绪。
- **Phase 3（Task 11~17）**：应用编排层全部面向 `ports` 编程，可用内存 Mock 或临时 SQLite 独立验证。
- **Phase 4（Task 18~26）**：基础设施适配器各自独立实现，无相互依赖。
- **Phase 5（Task 27~28）**：CLI 装配与全量 `AC-01` 至 `AC-13` 端到端规格回归验收。

## Docker 统一总台增量

依次提交以下单元。每个提交最多三个文件，完成后按授权统一验收。

1. Clarify 与运维契约。修订排除范围、技术方案、当前任务清单及总台契约。
2. 容器初始化。入口和 Compose 随镜像自动生成私有运行目录与模板。
3. Profile 协调。共用运行浏览器、专用刷新页与扫码维护租约。
4. 总台运行接口。校验并保存客户、账号与线路，热更新运行绑定。
5. 总台页面。统一导航、线路向导、客户管理、刷新按钮与刷新结果。
6. 容器重置。运行用户请求当前实例释放资源后清空并恢复待机。
7. 验证与交付。分批加入启动、浏览器协调及重置覆盖，并更新部署运维文档。

## Fleet Admin 增量（spec.md §9、plan.md §4.1）

FA-T0 提交后等待人工确认，再进入契约和实现任务。以下任务按编号顺序依赖前一项。每项最多三个文件、独立提交，提交前运行 `uv run ruff check .`、`uv run mypy src`、`uv run pytest -v`，另执行表中专项验证。新增自动化测试使用临时目录、模拟 Docker 和独立回环端口，禁止操作生产客户。

| 任务 | 文件边界 | 验收与专项验证 |
| --- | --- | --- |
| FA-T0 规格确认 | `docs/sdd/{spec,plan,tasks}.md` | 逐项核对 FA-01 至 FA-07 与实现任务，运行 `git diff --check`。仅提交设计。 |
| FA-T1 部署契约 | `docs/sdd/config_and_local_console_contract.md`、`AGENTS.md`、`docs/sdd/validate-checklist.md` | FA-01、FA-06、FA-07。写明回环信任范围、配置格式、命令权限、失败恢复和人工验收步骤。 |
| FA-T2 私有目录 | `.gitignore`、`deploy/docker/clients/.gitkeep` | FA-07。用 `git check-ignore` 核验客户环境文件、备份、默认镜像设置、运行目录被忽略，且可追踪占位文件。 |
| FA-T3 配置与端口 | `src/fwd/adapters/fleet_files.py`、`tests/unit/test_fleet_files.py` | FA-03、FA-05、FA-06、FA-07。覆盖中文和英文名称、非法输入、环境文件生成、默认值持久化、配置预留与占用端口递增、并发互斥、备份及越界路径。 |
| FA-T4 Docker 适配 | `src/fwd/ports/fleet.py`、`src/fwd/adapters/fleet_docker.py`、`tests/unit/test_fleet_docker.py` | FA-02、FA-03、FA-04、FA-05、FA-06。断言命令参数、进程环境隔离、仅本机引擎、项目归属、状态与内存解析、超时和错误脱敏。用临时文件验证 Compose 解析。 |
| FA-T5 实例管理 | `src/fwd/application/fleet.py`、`tests/unit/test_fleet.py` | FA-02 至 FA-07。通过端口模拟开户失败重试、并发操作、单客户升级、就绪检查、保留数据和二次确认清除。证明失败及重名不会影响其他客户。 |
| FA-T6 回环服务 | `src/fwd/adapters/local_console.py`、`src/fwd/cli/fleet_admin.py`、`tests/integration/test_fleet_admin.py` | FA-01、FA-02、FA-07。复用回环校验，验证 Host、端口、Origin、Referer、跨站标记、令牌、配置版本、路由隔离及原总台兼容性。 |
| FA-T7 网页 | `src/fwd/adapters/fleet_admin.{html,css,js}` | FA-02 至 FA-06。用模拟数据检查空列表、异常和多客户卡片，逐项走通开户、镜像设置、跳转、启停、更新与删除确认。 |
| FA-T8 双平台入口 | `start_fleet_admin.bat`、`scripts/start_fleet_admin.sh`、`tests/integration/test_fleet_launch.py` | FA-01、FA-07。检查工作目录、带空格路径、依赖缺失、端口冲突、重复启动、后台日志和失败退出。 |
| FA-T9 验证与交付 | `tests/e2e/test_fleet_admin_e2e.py`、`deploy/docker/README.md` | FA-01 至 FA-07。自动化验证两个隔离客户的完整流程，交付《咸鱼客户 3 步开户操作说明》。分别记录 Windows Docker Desktop 和 Ubuntu 的临时实例实测，核对挂载权限、重启后配置留存、升级与下线。未实测项明确标记，提交差异供人工验收。 |

## 飞书单实例增量（spec §10、plan §8）

逐项检查 Ruff、mypy 和全量 pytest，使用独立快照分批提交并统一验收。
1. FC-S 规格与任务。spec.md、plan.md、tasks.md。
2. FC-C 契约与样本。部署契约、AGENTS.md、飞书 selector_report.md。
3. FC-A 账号归属与登录。console_configuration.py 和对应集成测试。
4. FC-U 三步引导。local_console.html、local_console.js、test_console_ui.py。
5. FC-L 虚拟列表和定位。feishu_dom.py、feishu_web_protocol.py、test_feishu_web_protocol.py。
6. FC-R 采集重连与代发隔离。feishu_web_source.py 和 test_feishu_web_source.py。
7. FC-D 草稿与回执。feishu_real_ui.py、feishu_real_acct.py 和 test_feishu_web_protocol.py。
8. FC-V 交付说明与验证。部署 README、验收清单，必要时补充专项测试。

## 控制台实机验收增量（spec §9、§11）

按批提交，最后统一运行全量检查和 Chromium 截图。
1. UI-S 更新 spec、plan 和 tasks。
2. UI-C 同步部署契约、AGENTS 和验收清单。
3. UI-D 修改 application/fleet.py 和 test_fleet.py，按显示名校验删除。
4. UI-F 修改 fleet_admin.html、css、js，分层确认和固定操作栏。
5. UI-L 修改 local_console.html、css、js，统一按钮、弹窗、会话行与筛选，移除源 ID 手填。
6. UI-V 更新 test_fleet_admin_e2e.py、test_console_ui.py 和 Docker README，验收交互、布局及安全边界。

## 总台等待与账号复用（spec §12）

按批提交并统一运行静态检查、全量回归和 Chromium 截图。
1. CW-S 更新 spec、plan、tasks。
2. CW-C 更新部署契约及验收清单。
3. CW-I 在 feishu_login.py、feishu_chats.py、test_feishu_web_protocol.py 验证异步身份。
4. CW-P 在 console_configuration.py 和 test_console_configuration.py 处理同账号复用。
5. CW-U 更新 local_console 的 HTML、CSS 和 JS。
6. CW-V 更新 test_console_ui.py 验证等待、按钮和完整建线。

## 连续转发和运维验收（spec §13）

逐批提交，最后统一运行静态和全量回归。
1. CF-S 规格、方案和任务。CF-C 部署契约、验收清单、Docker README。
2. CF-R 采集与页面协议恢复及 Chromium 连续投递回归。CF-H 历史恢复专项测试。
3. CF-D Fleet 应用编排与单测。CF-F 本机安全清理、Docker 适配与测试。CF-V 登记文件测试及删除提示。
4. CF-U 总台 JS、CSS 和 Chromium 交互测试。
