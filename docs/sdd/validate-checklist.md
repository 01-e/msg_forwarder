# SDD 执行规约与验收报告模板（Step 6 Implement & Step 7 Validate）

> **文档用途**：本文件衔接 `constitution.md`、`spec.md`、`plan.md` 与 `tasks.md`，分别约束 Step 6（AI 编码代理执行）与 Step 7（人类程序员/架构师对照原始规格逐条验收并归档）。

---

## 第一部分：Step 6 `Implement` — AI 编码代理执行规约

请将以下执行指令置于编码代理会话上下文中，严格按条款监督执行：

1. **强制前置读取**：每次开工前必须先完整读取 `AGENTS.md`、`constitution.md`、`spec.md`、`plan.md` 与 `tasks.md`。
2. **原子顺序推进**：严格按 `tasks.md` 依赖顺序（`Task 1` 至 `Task 28`）逐条执行，每次只完成 1 个 Task。
3. **单任务闭环标准**：每个 Task 必须严格执行以下循环，缺一不可：
   - 编写对应生产代码（完整 Type Hints，严禁裸 `print()` 与明文密钥）；
   - 编写对应单元测试或集成测试；
   - 运行静态检查与测试门禁：`uv run ruff check .`、`uv run mypy src` 以及该 Task 指定的 `pytest` 命令；
   - 全部零报错通过后，按 Conventional Commits 规范提交 1 个独立 Git Commit（示例：`feat(domain): implement speaker and keyword filter engine [Task 6]`）。
4. **绝对红线（触犯即立即停手向人类报告）**：
   - 严禁偏离 `plan.md` 既定技术方案（如私自引入 Redis、Celery、第三方 ORM 或未声明的依赖库）。
   - 严禁修改 `spec.md` 定义的任何业务规则或验收标准（如擅自改为大小写不敏感匹配、或向下游客户群发送任何报错文案）。
   - 严禁单次 Task 修改超过 3 个文件，严禁跳过测试、删除或注释失败用例强行提交。
5. **异常处理与回退**：人类仅在发现违反 `constitution.md` 或 `plan.md` 时介入纠偏；若编码途中发现业务规格存在遗漏或矛盾，AI 必须立即暂停编码，向人类报告并回退至 **Step 3（Clarify）** 修订 `spec.md`，严禁自行猜测补全。

统一总台增量另核对零配置启动、待机和运行时的 Profile 租约、文件与 SQLite 热应用、隔离目录重置。容器权限和管理器自动恢复以实际 Compose 运行记录验证。

---

## 第二部分：Step 7 `Validate` — 规格验收报告模板（归档至 `validated/`）

> **验收铁律**：严禁仅验证“代码能跑”而不对照 `spec.md`；严禁仅由 AI 自验证（关键业务逻辑与 PR Diff 必须经过人工审查）；未通过全量回归测试严禁合并 PR。

### 1. 基本信息

| 项目 | 填写内容 |
| :--- | :--- |
| **验证版本 / PR 编号** | `v1.0` / `PR #[待填]` |
| **验证日期** | `YYYY-MM-DD` |
| **人工审查人（程序员 / 架构师）** | `[待填]` |
| **全量回归命令与结果** | `uv run pytest && uv run ruff check . && uv run mypy src` -> `[PASS / FAIL]` |

### 2. 逐条规格验收核对表（对照 `spec.md`）

| 验收条目 | 原始规格核心要求（`spec.md`） | 自动化测试证据（用例名与结果） | 人工代码审查重点（必须由人类核对） | 是否通过 |
| :--- | :--- | :--- | :--- | :--- |
| **AC-01** | 启动水位线截断，历史消息 0 条误发 | `test_spec_acceptance.py::test_ac01_*` | 核验 `effective_start_time_ms` 边界使用严格小于（`<`）截断，未误杀边界新消息 | `[ ]` |
| **AC-02** | 飞书离线不超过 1 小时补抓；超过 1 小时全量跳过仅告警 | `test_spec_acceptance.py::test_ac02_*` | 核验 `offline_since_ms` 毫秒差值计算无时区偏差，超 1 小时确未补发 | `[ ]` |
| **AC-03** | 无原生 ID 网页短时连发同文案不误杀 | `test_spec_acceptance.py::test_ac03_*` | 核验 `msg_uid` 使用单调递增序号或 DOM 节点键，未退化为纯文本内容哈希 | `[ ]` |
| **AC-04** | 引用/卡片降级模板精确匹配；文件静默丢弃 | `test_spec_acceptance.py::test_ac04_*` | 核验空字段省行与换行符严格符合 `BR-02`，文件消息下游 0 提示 | `[ ]` |
| **AC-05** | 多图部分失败方案 A 静默；纯图全败死信；单气泡优先 | `test_spec_acceptance.py::test_ac05_*` | 核验下游客户群绝无 `[图片失败]` 等报错污染；不支持单气泡时严格先文后图 | `[ ]` |
| **AC-06** | 发言人白/黑名单 + 严格大小写包含优先 + 忽略自身号 | `test_spec_acceptance.py::test_ac06_*` | 核验空白名单放行非黑名单全员、未误用 `.lower()`、自身发送号被忽略 | `[ ]` |
| **AC-07** | 冲突词/发言人冲突/全局闭环（含多跳）拦截 | `test_spec_acceptance.py::test_ac07_*` | 核验 `fwd-cli apply` 校验失败时原子回滚，零破坏在运行配置 | `[ ]` |
| **AC-08** | 图文混合 `allow_image=False` 仅发纯文本 | `test_spec_acceptance.py::test_ac08_*` | 核验未连带丢弃正文，也未附带图片发送 | `[ ]` |
| **AC-09** | 撤回/编辑同步（含原拦截转命中与 `Q-06` 选项 B） | `test_spec_acceptance.py::test_ac09_*` | 核验不支持撤回时严守客户静默仅告管理员；编辑后不再命中绝不补发新内容 | `[ ]` |
| **AC-10** | 租户隔离、热更新不回溯、停用仅允双重确认重放 | `test_spec_acceptance.py::test_ac10_*` | 核验单客户异常零阻塞其他客户；停用重放未传 `--force-disabled` 必拦截 | `[ ]` |
| **AC-11** | 停用重激活自动清队归零 + 手动 `purge` | `test_spec_acceptance.py::test_ac11_*` | 核验 7 天停用历史 0 条补发，残留任务全转 `CANCELLED` 且水位线归零 | `[ ]` |
| **AC-12** | 并行 15s 内、串行间隔至少 1.5s、2s 重试 3 次、崩溃零重发 | `test_spec_acceptance.py::test_ac12_*` | 核验 1000 条模拟压测重复发送为 0、漏发率低于 0.5% | `[ ]` |
| **AC-13** | 5 分钟死信聚合、飞书切邮箱、凭据零明文 | `test_spec_acceptance.py::test_ac13_*` | 人工抽查运行日志、死信表与告警文案无明文 Cookie/Token/Webhook 密钥 | `[ ]` |

### 3. 最终合并准出签字项

- [ ] **全量回归门禁**：`uv run pytest`、`uv run ruff check .`、`uv run mypy src` 100% 通过且零警告。
- [ ] **PR Diff 一致性审查**：人工逐文件核对全部 PR Diff，确认 100% 符合 `constitution.md` 与 `plan.md`，无偏离方案或私自加戏组件。
- [ ] **架构隔离审查**：人工确认 `src/fwd/domain/` 零外部驱动导入；`src/fwd/adapters/alerts/` 零引用业务规则表或客户目标列表。
- [ ] **72 小时前置探针确认**：小众网页抓包方案已定；4 核 4G 服务器 72 小时登录保活与内存压测未触发 24 小时必掉线止损线。

### 4. 最终处置结论

- [ ] **通过（APPROVED）**：合并 PR，并将填写完毕的本报告归档至仓库 `validated/v1-validation-report.md`。
- [ ] **不通过 — 回退至 Step 3（Clarify）**：原因记录 `[待填]`（业务规格本身存在漏洞或边界变更）。
- [ ] **不通过 — 回退至 Step 4（Plan）**：原因记录 `[待填]`（技术实现缺陷、性能不达标或偏离架构约束）。
