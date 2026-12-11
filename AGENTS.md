# AGENTS.md — 情报与消息自动转发系统（V1）

> **最高铁律：每次在你做任何修改之前，有问题先问我，严禁猜测。**

## 1. 规格文档单一真相（Source of Truth）

在编写、修改或审查任何代码前，必须先查阅 `docs/sdd/` 目录下的锁定文档，并严格遵守以下优先级（上位文档约束下位实现）：

1. `docs/sdd/constitution.md` — **项目宪法**：跨版本全局技术栈、架构约束、质量、安全与编码规范（最高技术红线）。
2. `docs/sdd/spec.md` — **业务规格**：系统“要做什么”、确定性业务规则（`BR-01` 至 `BR-07`）与验收标准（`AC-01` 至 `AC-13`）（最高业务真相）。
3. `docs/sdd/plan.md` — **技术方案**：系统分层架构、SQLite 表结构与索引、CLI 契约、时序图与追溯矩阵。
4. `docs/sdd/tasks.md` — **原子任务清单**：`Task 1` 至 `Task 28` 的依赖顺序、文件边界与验收命令。
5. `docs/sdd/validate-checklist.md` — **执行规约与验收清单**：Step 6 执行纪律与 Step 7 人工逐条对照验收表。

> **历史文档隔离红线**：
> - `docs/product/` 目录下的 Discovery 与历史 PRD 文档**仅作人类产品背景归档**，其中可能包含已被后续澄清修订或淘汰的旧设定。编码、重构与编写测试时**严禁**将其作为实现依据，一切业务规则与技术细节均以 `docs/sdd/` 为唯一真相。
> - `docs/samples/` 目录仅用于存放真实抓包与脱敏网页结构样本，供 `Task 24` 至 `Task 26` 解析实现参考。

## 2. SDD 工程流程与绝对红线

本项目严格采用 SDD 七步工程法开发，当前处于 **Step 6（Implement）** 阶段，严禁越界：

| 阶段 | 你的职责 | 绝对红线（触犯即停手报告） |
| :--- | :--- | :--- |
| **Step 1-3** (`constitution`/`spec`) | 只读遵循；发现业务漏洞时不得私自修改，须立即暂停并提请人类回退至 Clarify 修订 `spec.md` | 严禁在代码中擅自更改 `spec.md` 的功能范围、业务规则或验收标准 |
| **Step 4** (`plan.md`) | 严格按既定架构、表结构、索引和组件选型实现 | 严禁偏离 `plan.md`（如偷偷引入 Redis、SQLAlchemy、Celery 或未声明的第三方库） |
| **Step 5** (`tasks.md`) | 按 DAG 依赖逐条执行，一次仅执行当前指定的 1 个 Task | 严禁单次任务修改超过 3 个文件（按 `tasks.md` 严格控制在 1 至 2 个文件）；严禁引入循环依赖 |
| **Step 6** (`Implement`) | 写代码 -> 写测试 -> 跑通静态检查与测试 -> 自纠错 -> 提交独立 Commit | 严禁跳过测试、删改断言或放宽 Lint/类型规则强行提交 |
| **Step 7** (`Validate`) | 提供全量回归测试证据与 PR Diff 供人类对照 `spec.md` 审查 | 严禁仅以“代码能跑”代替逐条对照 `spec.md`；严禁跳过人工审查直接合并；验收通过后归档报告至 `validated/` |

## 3. 本项目技术基线与目录边界

- **运行环境与技术栈**：Linux（4 核 4G 6M 基准）、Python 3.11+（`asyncio`）、`uv`、SQLite 3（WAL 模式、`foreign_keys=ON`、`busy_timeout=5000`）、`aiosqlite`、`httpx`、`websockets`、`playwright`（Chromium 无头）、`Pillow`、`pydantic` v2、`typer`、`aiosmtplib`、`psutil`、`structlog`。
- **六边形分层目录**（严禁跨层污染）：
  - `src/fwd/domain/`：纯业务逻辑，**严禁导入任何外部 I/O 库**（`aiosqlite` / `httpx` / `playwright` 等）。
  - `src/fwd/ports/`：抽象 `Protocol` 接口定义。
  - `src/fwd/application/`：业务编排、状态机、热加载、重试、告警聚合与定时维护。
  - `src/fwd/adapters/`：SQLite、媒体抓取、源采集器、下游投递器（`feishu_app_bot` / `feishu_webhook` / `feishu_real_acct`）与告警发送器。
  - `src/fwd/cli/`：`fwd-cli` 运维命令入口（采用 `rules.yaml` 声明式配置同步）。
- **物理隔离红线**：`src/fwd/adapters/alerts/` 必须与业务投递通道彻底解耦，**严禁读取 `forward_rules` 表**。

## 4. 高频易错业务红线（编码时重点自检）

1. **关键词严格字面匹配**：严格区分大小写，严禁调用 `.lower()` 或 `.casefold()`，严禁做同义词联想；包含词优先级严格高于排除词；不做图片 OCR。
2. **客户绝对静默原则**：采集掉线、图片下载失败、投递死信、同步撤回失败等任何异常，**严禁向任何下游客户群发送报错或占位文字**（如 `[原图下载失败]`），仅通知管理员。
3. **停用客户重放保护**：客户处于 `DISABLED` 时禁止一切自动操作；`fwd-cli replay` 强行重放已停用客户死信必须校验 `--force-disabled` 并完成两轮交互确认。
4. **凭据零明文与 SQL 安全**：所有 Cookie、Token、Webhook 敏感段、SMTP 密码必须走 `domain/masking.py` 脱敏（长度大于 8 位保留前 4 后 4、小于等于 8 位全替换为 `****`），严禁明文入日志或告警；所有 SQL 必须使用参数化查询，严禁字符串拼接；生产代码严禁遗留裸 `print()`。
5. **外部网页结构严禁臆造**：编写 `Task 24` 至 `Task 26`（小众网页接口/DOM 监听、飞书网页版选择器）前，若 `docs/samples/` 中缺少真实抓包或 HTML 样本，必须先停下来向我索要，严禁凭空猜测选择器或字段名。

## 5. 标准执行与验证命令

每次完成单个 Task 提交前，必须全部零报错通过以下命令：

```bash
uv run ruff check .
uv run mypy src
uv run pytest -v
```

- **提交规范**：严格遵循 Conventional Commits（如 `feat(domain): implement keyword filter engine [Task 6]`），每个 Task 对应 1 个独立 Commit。
- **单步汇报格式**：每个 Task 完成后必须停下来等待确认，并简明汇报：1）修改的文件清单；2）`ruff` / `mypy` / `pytest` 运行结果；3）Commit Hash；4）若遇需决策的边界问题，清晰列出选项。

## 6. 部署配置、日志与本地总台

- 相关变更在独立开发分支提交，`main` 保持可部署。先对照 [部署配置与本地总台契约](docs/sdd/config_and_local_console_contract.md)，再修改实现。变更配置 Schema、迁移、日志或总台安全边界时，同步更新该契约和本指南。
- `deployment.yaml` 仅承载纯数据并执行严格校验。`FWD_DEPLOYMENT` 兼容受信任的旧 Python 模块或文件。高级 Python 扩展留在 Python 部署入口。迁移检测到已启用的扩展时必须列出字段并拒绝导出。
- 私有配置写入按校验、同目录 `.bak` 备份、写入并刷盘临时文件、`os.replace` 的顺序执行。凭据仅可在私有配置中保留，终端、日志及总台必须脱敏。
- 阶段 4 首次启动或总台保存环境时自动补齐空的 `FEISHU_RECEIPT_HMAC_KEY`，复用已有密钥。管理员 Webhook 与 SMTP 各自可选，均为空时仅记录脱敏本地告警。启用的通道须完整有效，两者均启用时沿用飞书优先、SMTP 兜底。
- 守护进程日志默认写入 `runtime/logs/fwd.log`，使用 UTF-8、20 MiB 轮转、共留存 7 个文件，并同时保留终端结构化输出。
- 生产安装使用 `scripts/deploy.sh` 与已安装的 `fwd` / `fwd-cli`。扫码须使用源绑定的私有 Profile 和实采二维码选择器；仅接受可信飞书消息页作为登录成功及租户切换证据。采集错误日志保留脱敏诊断，SQLite 使用固定原因码。环境 Webhook 绑定须与本次提交的完整规则快照双向匹配。
- 本地总台默认绑定 `127.0.0.1`。Docker 模板用进程环境 `FWD_CONSOLE_HOST=0.0.0.0` 在容器内监听，宿主机端口仅发布到 `127.0.0.1`。HTTP 只接受 `127.0.0.1` 或 `localhost` 的 Host，容器监听允许其映射端口。所有资源随项目提供，零外部 CDN 与 Node.js 构建依赖。配置表单按校验、保存、优雅重启处理，已有规则热同步继续遵循 `BR-05` 与 `plan.md §4`。
- 内置飞书群采集和真人发送按标准化 Profile 路径共享上下文，各端使用独立标签页。代发按 Profile 串行，浏览器轮换须等待当前操作释放。采集排除共用 Profile 的真人账号发出的消息。纯 Webhook 规则须关闭图片或省略开关，投递层按目标能力过滤纯图并从图文中剥离图片。
- 同一 Profile 中，新建代发标签页须避开采集端的重定向发现阶段。飞书图片草稿按步骤设限并记录脱敏诊断。编辑和撤回区分操作明确拒绝与结果待确认。
- 向导新建真人号线路时默认开启转发图片，编辑已有真人号线路沿用原值。拆分投递的图文须凭签名回执验证图片一致性后原地编辑正文。线路可选 `mark_edit_fallback`，升级旧库时默认关闭，仅为 BR-04 的替代投递加标注。撤回菜单明确不可用时，以任务 ID 记录脱敏日志并仅告警管理员。
- 总台 V1 仅提供 GET，SQLite 使用只读连接并跳过初始化与迁移。独立查看禁止执行旧 Python 部署文件。伴随启动失败仅告警，守护进程退出时关闭总台。响应字段使用白名单并在服务端脱敏。
- 总台 V2 写接口须同时验证当前回环同源和启动级 CSRF Token。密钥只写且空值保留原值，Python 部署禁止 Web 修改。磁盘绑定发生变化时先排空旧引擎再提交 SQLite 规则，同库独立 Web 应用须通过进程互斥保护。
- 冷配置台遵守同一监听和回环 Host 约束。后台运行时只读，冷保存持有同库进程锁，经全量校验后备份并替换文件、应用规则。Docker 模式以共享运行目录内的引擎锁判断运行状态。飞书会话提取只读取空闲 Profile 中按样本可验证的可见会话。
- Docker 按客户分别使用 Compose 项目、回环端口和私有运行目录。总台以 `FWD_CONSOLE_RESTART_MODE=docker` 或 `systemd` 运行时，排空和应用完成后以退出码 75 交由相应管理器重启。
- 冷配置台扫码入口由操作员在高级设置中选填，默认使用 `https://www.feishu.cn/next/messenger/`。仅从 `feishu.cn`、`larksuite.com` 及其子域的 HTTPS 页面读取二维码并确认登录。`https://accounts.doubao.com/flow-account/oauth/…` 只允许作为限时 SSO 中转。登录成功后将规范化的落地消息页写入该账号的部署配置和私有 Profile 元数据。失败或取消时清理本次独占新建的 Profile，保留已有目录。
- 采集使用明确的 Profile 租户入口。通用入口首次落地企业租户须在核实登录和目标会话后才可更新 Profile 元数据，明确绑定的企业租户与另一企业租户不匹配时中止采集。规则与源、目标群可在规则文件中保存展示名称。防同群优先用实际会话 ID，任一侧缺少可确认 ID 时用规范化后的群名兜底。
- Playwright 浏览器目录依次使用非空进程环境、`.env` 中的 `PLAYWRIGHT_BROWSERS_PATH`、运行配置目录上级的非空 `browsers/`，最后使用 Playwright 默认缓存。
- 冷配置向导每条线路仅选择一个源和一个目标。Webhook 地址只写，与规则共用冷保存事务。已有目标映射可复用，新目标在入库前必须提供实际会话 ID。
- 冷配置台只扫描已登记及运行配置上级的 Profile。网页扫码只在持有同库与 Profile 锁时运行，二维码经回环同源和启动级 Token 保护。扫码成功立即持久化客户归属，真人发送仅登记可信会话实测的账号 ID。旧 Profile 只按唯一线路客户推断归属，其余等待认领。新建或修改的线路仅使用归属匹配的已验证账号。保存时每个会话只保留一条有效真人投递绑定，同群异账号冲突时拒绝保存。历史回执继续使用原发送账号和留存的会话入口。
- 统一总台增量按部署契约 §11 执行。Docker 使用 `docker compose up -d` 初始化并启动待机或转发服务，独立 `config-ui` 保留兼容。伴随总台的线路与飞书账号使用进程内热重载。刷新由 Profile 池分配专用标签页，扫码重登等该 Profile 的现有租约释放后独占浏览器。运行时重置仅接受同一实例容器内服务用户通过私有套接字提交的 `reset-runtime --yes` 请求。
