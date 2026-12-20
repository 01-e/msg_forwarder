"use strict";

const byId = (name) => document.getElementById(name);
const channelNames = {
  FEISHU_WEBHOOK: "Webhook",
  FEISHU_APP_BOT: "应用机器人",
  FEISHU_REAL_ACCOUNT: "真人账号",
};
const stateNames = {
  SUCCESS: ["成功", "good"],
  DEGRADED: ["降级成功", "caution"],
  DEAD_LETTER: ["死信", "caution"],
  RETRY_WAIT: ["失败 · 待重试", "bad"],
  PENDING: ["待发送", "neutral"],
  SENDING: ["发送中", "neutral"],
  CANCELLED: ["已取消", "neutral"],
  ONLINE: ["在线", "good"],
  RECONNECTING: ["重连中", "caution"],
  OFFLINE_ALERTED: ["离线", "bad"],
};
const dbNames = {
  ready: ["SQLite 可读", "good"],
  empty: ["数据库待初始化", "neutral"],
  missing: ["数据库缺失", "caution"],
  unavailable: ["数据库暂不可读", "bad"],
};
const alertNames = {
  DEAD_LETTER: "投递失败",
  DEGRADED: "降级投递",
  RECALL_FAILED: "撤回失败",
  OFFLINE: "会话离线",
  BACKFILL_SKIPPED: "补发已跳过",
  SOURCE_SILENT: "采集源静默",
  DAILY_REPORT: "运行日报",
  MEMORY_PRESSURE: "内存压力",
  DISK_PRESSURE: "磁盘压力",
};
const dateFormat = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
});
const countFormat = new Intl.NumberFormat("zh-CN");
let logItems = [];
let logState = "missing";
let loading = false;


// Generated keys stay in the draft and option values, never in display labels.
const internalKey = /(?:[\w-]{1,80}[_-])?[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}|customer_[a-f\d]{32}/i;
function displayText(text) {
  return typeof text === "string" && internalKey.test(text)
    ? text.replace(new RegExp(internalKey, "gi"), id => referenceLabel(id)) : text;
}

function referenceLabel(id) {
  if (!internalKey.test(id)) return id;
  const draft = coldDraft() || {};
  const source = draft.sources?.find(row => row.source_id === id);
  const customer = draft.customers?.find(row => row.customer_id === id);
  const rule = draft.rules?.find(row => row.rule_id === id);
  const targets = draft.rules?.flatMap(row => row.targets || []) || [];
  const target = targets.find(row => row.target_id === id);
  const name = source?.source_name || customer?.customer_name || rule?.rule_name || target?.target_name;
  if (name && !internalKey.test(name)) return name;
  if (source) return "源群 " + (draft.sources.indexOf(source) + 1);
  if (rule) return "线路 " + (draft.rules.indexOf(rule) + 1);
  if (target) return "目标群 " + (targets.indexOf(target) + 1);
  if (id.startsWith("profile-")) return senderName(id);
  return "系统自动分配";
}

function element(tag, text, className) {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = displayText(text);
  if (className) item.className = className;
  return item;
}

function dateText(value) {
  if (value === null || value === undefined) return "—";
  const dt = new Date(value);
  return Number.isNaN(dt.getTime()) ? "—" : dateFormat.format(dt);
}

function setPill(item, text, tone) {
  item.textContent = text;
  item.className = "pill " + tone;
}

function pill(text, tone) {
  const item = element("span");
  setPill(item, text, tone);
  return item;
}

function statePill(state) {
  return pill(...(stateNames[state] || ["未知", "neutral"]));
}

function tableRows(id, emptyId, list, emptyText) {
  const body = byId(id);
  body.replaceChildren(...list);
  body.closest(".table-wrap").hidden = list.length === 0;
  const empty = byId(emptyId);
  empty.textContent = emptyText;
  empty.hidden = list.length !== 0;
}

let latestSnapshot;

function routeText(item) {
  const data = configState.model?.rules.data;
  const source = data?.sources?.find(row => row.source_id === item.source);
  const rule = data?.rules?.find(row => row.rule_id === item.rule);
  const target = (rule ? [rule] : data?.rules || []).filter(row => row.source_id === item.source)
    .flatMap(row => row.targets || []).find(row => row.target_id === item.target && row.sender_type === item.channel);
  return displayText((source?.source_name || item.source) + " → " + (target?.target_name || item.target));
}

function reasonText(reason) {
  return displayText((reason || "未提供详细原因，请查看运行日志。")
    .replaceAll("send_outcome_unknown:", "发送结果待确认：")
    .replaceAll("account offline:", "发送账号离线：")
    .replaceAll("retryable:", "发送未成功：")
    .replaceAll("rejected:", "投递被拒绝：")
    .replaceAll("send interrupted", "发送中断")
    .replaceAll("original send outcome unconfirmed", "原消息发送结果未知")
    .replaceAll("unclassified adapter failure", "通道出现未知错误"));
}

function deliveryRow(item) {
  const row = element("tr");
  const outcome = element("td");
  outcome.append(statePill(item.status));
  const summary = [channelNames[item.channel] || "未知通道"];
  if (item.elapsed_ms !== null) summary.push((item.elapsed_ms / 1000).toFixed(2) + " 秒");
  const sync = {EDITED: "编辑", RECALLED: "撤回"}[item.sync];
  if (sync) summary.push(sync + (item.sync_pending ? "待同步" : "同步已结束"));
  const detail = element("td", summary.join(" · "));
  if (failedDelivery(item) || item.error_reason) {
    detail.append(element("small", reasonText(item.error_reason), failedDelivery(item) ? "failure" : "muted"));
  }
  row.append(element("td", dateText(item.at_ms), "numeric"), outcome,
    element("td", routeText(item), "route"), detail);
  return row;
}

function failedDelivery(item) {
  return ["RETRY_WAIT", "DEAD_LETTER"].includes(item.status);
}

function renderDeliveries() {
  if (!latestSnapshot) return;
  const {deliveries, overview} = latestSnapshot;
  const query = byId("delivery-search").value.trim().toLocaleLowerCase();
  const failed = byId("delivery-filter").value;
  const rows = deliveries.filter(item => !failed || failedDelivery(item)).map(deliveryRow)
    .filter(row => !query || row.textContent.toLocaleLowerCase().includes(query));
  byId("delivery-count").textContent = "显示 " + rows.length + " / " + deliveries.length + " 条";
  tableRows("delivery-rows", "delivery-empty", rows,
    overview.database !== "ready" ? "等待可读的投递数据库。" :
    deliveries.length ? "没有符合当前条件的投递记录。" : "收到第一条投递任务后，记录会显示在这里。");
}

function ruleRow(item) {
  const row = element("tr");
  const route = element("td", routeText(item), "route");
  const rule = configState.model?.rules.data?.rules?.find(row => row.rule_id === item.rule);
  route.append(element("small", rule?.rule_name || item.rule));
  const filters = element("td", "含 " + item.include + " · 排 " + item.exclude);
  const images = item.images ? "允许图片" : "仅文本";
  filters.append(element("small", "发言人白 " + item.allow_speakers + " / 黑 " + item.block_speakers + " · " + images));
  const enabled = element("td");
  enabled.append(pill(item.enabled ? "启用" : "停用", item.enabled ? "good" : "neutral"));
  row.append(route, element("td", channelNames[item.channel] || "未知"), filters, enabled);
  return row;
}

function entry(label, trailing) {
  const row = element("li");
  const header = element("div", undefined, "entry-head");
  header.append(label);
  if (trailing) header.append(trailing);
  row.append(header);
  return row;
}

function visibleAccount(id) {
  return internalKey.test(id) ? senderName(id) : accountLabel(id);
}

function sessionList(id, items) {
  byId(id).replaceChildren(...(items.length ? items.map((item) => {
    const health = item.enabled === false ? pill("停用", "neutral") : statePill(item.state);
    const name = id === "source-rows"
      ? configState.model?.rules.data?.sources?.find(row => row.source_id === item.name)?.source_name
      : visibleAccount(item.name);
    const row = entry(element("strong", name || item.name), health);
    row.append(element("time", item.at_ms === null ? "暂无变更事件" : dateText(item.at_ms)));
    return row;
  }) : [element("li", "暂无会话", "muted")]));
}

function renderDoctor(doctor) {
  const configStates = {
    ready: ["已加载", "good"],
    unavailable: ["配置暂不可读", "bad"],
    legacy: ["旧版部署 · 规则推算", "neutral"],
    environment: ["使用环境变量", "neutral"],
  };
  setPill(byId("config-state"), ...(configStates[doctor.config_state] || ["未知", "neutral"]));
  const paths = {runtime: "运行工作目录", database: "SQLite 文件", logs: "滚动日志目录"};
  byId("path-rows").replaceChildren(...Object.entries(doctor.paths).map(([name, rights]) => {
    const access = !rights.exists ? ["缺失", "caution"] : rights.readable
      ? (rights.writable ? ["可读写", "good"] : ["可读", "neutral"])
      : ["不可读", "bad"];
    return entry(element("span", paths[name]), pill(...access));
  }));
  byId("channel-rows").replaceChildren(...doctor.channels.map((channel) => {
    const row = entry(element("span", channelNames[channel.channel]), element("strong", countFormat.format(channel.count), "numeric"));
    const bindings = channel.channel === REAL_ACCOUNT ? channel.bindings.map(visibleAccount) : channel.bindings;
    if (bindings.length) row.append(element("small", bindings.join(" · "), "subline"));
    return row;
  }));
  byId("env-rows").replaceChildren(...Object.entries(doctor.env).map(([name, present]) =>
    entry(element("code", name), pill(present ? "已配置" : "未设置", present ? "good" : "neutral"))));
}

function renderLogs() {
  const level = byId("log-level").value;
  const query = byId("log-search").value.trim().toLocaleLowerCase();
  const shown = logItems.filter(item => !level || ["warning", "warn", "error", "critical"].includes(item.level))
    .map(item => {
      const row = element("li");
      const message = element("span", item.event);
      if (item.logger) message.append(element("small", item.logger, "subline"));
      const label = item.level === "warning" ? "WARN" : item.level.toUpperCase();
      row.append(element("time", dateText(item.timestamp)), element("strong", label, item.level), message);
      return row;
    }).filter(row => !query || row.textContent.toLocaleLowerCase().includes(query));
  byId("log-rows").replaceChildren(...shown);
  byId("copy-logs").disabled = !shown.length;
  const empty = byId("log-empty");
  empty.hidden = shown.length > 0;
  empty.textContent = logState === "missing" ? "守护进程创建日志文件后，记录会显示在这里。"
    : logState === "unavailable" ? "请检查日志路径和读取权限。"
    : logItems.length ? "没有符合当前条件的日志。" : "日志文件尚无有效记录。";
}

function render(snapshot) {
  const overview = snapshot.overview;
  const hasData = overview.database === "ready";
  setPill(byId("mode"), overview.mode === "companion" ? "伴随运行" : "独立查看", "neutral");
  setPill(byId("database"), ...(dbNames[overview.database] || ["SQLite 状态未知", "neutral"]));
  // A capped snapshot cannot prove that all remaining routes are disabled.
  const standby = snapshot.rules.length === overview.routes_total && !snapshot.rules.some(rule => rule.enabled);
  byId("cold-state").dataset.standby = String(hasData && standby);
  if (inColdMode()) updateColdControls();
  const state = byId("service-state");
  const [caption, tone] = overview.database === "unavailable" || (overview.mode === "companion" && !hasData)
    ? ["异常", "bad"] : overview.paused ? ["投递已暂停", "caution"]
    : overview.mode !== "companion" ? ["独立查看", "neutral"]
    : standby ? ["待机", "neutral"] : ["运行中", "good"];
  state.textContent = caption;
  state.dataset.tone = tone;
  const metrics = {
    "route-total": overview.routes_total,
    "success-total": overview.succeeded_today,
    "failed-total": overview.failed_today,
    "alert-total": snapshot.alerts.total,
  };
  for (const [id, value] of Object.entries(metrics)) {
    byId(id).textContent = hasData ? countFormat.format(value) : "—";
  }
  byId("failed-total").classList.toggle("bad-ink", hasData && overview.failed_today > 0);
  byId("alert-total").classList.toggle("bad-ink", hasData && snapshot.alerts.total > 0);
  byId("config-format").textContent = overview.config_format === "PY" ? "旧版 PY" : overview.config_format;
  byId("config-path").textContent = displayText(overview.config_path) || "—";
  byId("cold-version").textContent = "配置版本 " + (overview.version ?? "—");

  const sources = snapshot.sessions.sources.filter(item => item.enabled);
  byId("source-total").textContent = hasData ? sources.filter(item => item.state === "ONLINE").length + " / " + sources.length : "—";
  const last = snapshot.logs.items.at(-1);
  byId("latest-log").textContent = last ? dateText(last.timestamp) + "  " + displayText(last.event)
    : snapshot.logs.state === "unavailable" ? "日志暂不可读" : "暂无日志记录";

  latestSnapshot = snapshot;
  renderDeliveries();
  tableRows("rule-rows", "rule-empty", snapshot.rules.map(ruleRow),
    hasData ? "尚无已应用的规则。" : "等待可读的规则数据库。");
  byId("rule-count").textContent = hasData ? "显示 " + snapshot.rules.length + " / " + overview.routes_total + " 条线路" : "";
  sessionList("source-rows", snapshot.sessions.sources);
  sessionList("account-rows", snapshot.sessions.accounts);

  const alerts = snapshot.alerts;
  const alertEmpty = byId("alert-empty");
  alertEmpty.hidden = alerts.total > 0;
  alertEmpty.textContent = hasData ? "当前没有待处理告警。" : "待读取告警队列。";
  setPill(byId("alert-state"), ...(hasData
    ? (alerts.total ? [countFormat.format(alerts.total) + " 条待处理", "caution"] : ["正常", "good"])
    : ["待检查", "neutral"]));
  byId("alert-rows").replaceChildren(...alerts.items.map((item) => {
    const row = entry(element("strong", alertNames[item.category] || "管理员告警"), element("time", dateText(item.at_ms)));
    row.append(element("p", item.message, "alert-message"));
    return row;
  }));

  const doctor = snapshot.doctor;
  renderDoctor(doctor);
  const unhealthy = !hasData || doctor.config_state === "unavailable" || snapshot.logs.state === "unavailable" ||
    Object.values(doctor.paths).some(path => !path.exists || !path.readable || !path.writable);
  setPill(byId("health"), ...(unhealthy ? ["需检查", "caution"] : ["环境正常", "good"]));
  const issues = byId("issues");
  issues.hidden = !alerts.total && !unhealthy;
  issues.textContent = alerts.total ? countFormat.format(alerts.total) : "!";
  issues.title = unhealthy ? "环境自检需关注" : "待处理告警";
  logItems = snapshot.logs.items;
  logState = snapshot.logs.state;
  byId("log-state").textContent = logState === "missing" ? "日志文件未创建"
    : logState === "unavailable" ? "日志暂不可读"
    : "最近 " + logItems.length + " 条" + (snapshot.logs.invalid ? " · 略过 " + snapshot.logs.invalid + " 行无效记录" : "");
  renderLogs();
  byId("updated").textContent = "最近刷新 " + dateText(overview.updated_at_ms);
}

async function refresh() {
  if (loading) return;
  loading = true;
  const button = byId("refresh");
  const error = byId("load-error");
  const request = new AbortController();
  const timer = setTimeout(() => request.abort(), 3500);
  button.disabled = true;
  markBusy(button, true);
  try {
    const response = await fetch("/api/snapshot", {cache: "no-store", signal: request.signal});
    if (!response.ok) throw new Error("Snapshot unavailable");
    render(await response.json());
    error.hidden = true;
  } catch {
    byId("service-state").textContent = "异常";
    byId("service-state").dataset.tone = "bad";
    error.textContent = "刷新失败。请确认本地总台仍在运行后重试。";
    error.hidden = false;
    byId("updated").textContent = "刷新失败 · 保留已有快照";
  } finally {
    clearTimeout(timer);
    button.disabled = false;
    markBusy(button, false);
    loading = false;
  }
}

byId("refresh").addEventListener("click", refresh);
byId("delivery-filter").addEventListener("change", renderDeliveries);
byId("delivery-search").addEventListener("input", renderDeliveries);
byId("copy-logs").addEventListener("click", async () => {
  const rows = [...byId("log-rows").children];
  const text = rows.map(row => [...row.children].map(cell => cell.innerText.replaceAll("\n", " ")).join(" ")).join("\n");
  try {
    await navigator.clipboard.writeText(text);
    configToast("已复制 " + rows.length + " 条日志");
  } catch {
    const selection = window.getSelection();
    selection.selectAllChildren(byId("log-rows"));
    if (document.execCommand?.("copy")) {
      selection.removeAllRanges();
      configToast("已复制 " + rows.length + " 条日志");
    } else {
      configToast("浏览器未允许复制，已选中日志，请手动复制。", "error");
    }
  }
});
byId("log-level").addEventListener("change", renderLogs);
byId("log-search").addEventListener("input", renderLogs);

const configState = {
  model: null, drafts: {}, dirty: new Set(), busy: false, toast: null,
  pending: null, appliedAt: "", invalid: null, filter: "", openRows: new WeakSet(), entitiesOpen: false,
};
const chatPicker = {wizard: null, bindings: [], webhooks: new Map(), discovered: new Map(), loading: "", checking: false};
const profilePicker = {profiles: [], senderPaths: {}, login: null};
const newProfileCustomer = ":new";
const inColdMode = () => Boolean(configState.model?.managed);
const editingLines = () => inColdMode() && byId("activity").hidden && byId("engineering").hidden;
const webhookOnly = rule => rule.targets?.length && rule.targets.every(target => target.sender_type === "FEISHU_WEBHOOK");
const channels = Object.keys(channelNames);
const enabledStates = ["ENABLED", "DISABLED"];
const deploymentGroups = [
  ["webhooks", "Webhook 绑定", false, [
    ["target_id", "目标别名"], ["sender_account_id", "发送账号别名"],
    ["webhook_url", "Webhook 地址", "secret"], ["secret", "签名密钥", "secret"],
  ]],
  ["app_bot_destinations", "应用机器人目标", true, [
    ["$id", "目标别名"], ["receive_id", "OpenAPI chat_id"], ["receive_id_type", "接收 ID 类型", ["chat_id"], "chat_id"],
  ]],
  ["real_accounts", "真人发送账号", true, [
    ["$id", "账号别名"], ["user_data_dir", "浏览器配置目录"], ["expected_account_id", "原生账号 ID"],
  ]],
  ["conversations", "真人目标会话", false, [
    ["target_id", "目标别名"], ["sender_account_id", "发送账号别名"], ["url", "消息页地址"],
    ["conversation_id", "原生会话 ID"],
  ]],
  ["source_conversations", "源会话映射", true, [["$id", "源会话别名"], ["value", "实际会话 ID"]]],
  ["target_conversations", "目标会话映射", false, [
    ["sender_type", "通道", channels, "FEISHU_APP_BOT"], ["target_id", "目标别名"],
    ["conversation_id", "实际会话 ID"],
  ]],
];
const ruleGroups = [
  ["customers", "客户", false, [
    ["customer_id", "客户 ID"], ["customer_name", "客户名称"], ["status", "状态", enabledStates, "ENABLED"],
  ]],
  ["sources", "采集源", false, [
    ["source_id", "采集源 ID"], ["source_name", "源群名称（可选）"],
    ["source_type", "来源类型", ["FEISHU_CHAT", "NICHE_WEB_API", "NICHE_WEB_BROWSER"], "FEISHU_CHAT"],
    ["target_endpoint", "会话 ID 或来源地址", "endpoint"], ["auth_profile_path", "浏览器配置目录"],
    ["own_account_ids", "自有账号 ID", "list", []], ["heartbeat_interval_sec", "心跳间隔（秒）", "number", 30],
    ["silent_alert_hours", "断流告警间隔（小时）", "number", 4],
    ["active_window", "活跃时间", "text", "MON-FRI 08:00-23:00"],
    ["status", "状态", enabledStates, "ENABLED"],
  ]],
  ["rules", "转发线路", false, [
    ["rule_id", "规则 ID"], ["rule_name", "规则名称（可选）"],
    ["customer_id", "客户 ID"], ["source_id", "源群 / 采集源"],
    ["dispatch_mode", "调度模式", ["PARALLEL", "SERIAL_SAFE"], "PARALLEL"],
    ["include_keywords", "包含关键词", "list", []], ["exclude_keywords", "排除关键词", "list", []],
    ["speaker_whitelist", "发言人白名单", "list", []], ["speaker_blacklist", "发言人黑名单", "list", []],
    ["serial_interval_ms", "串行间隔（毫秒）", "number", 1500],
    ["allow_image", "转发图片", "check", true], ["mark_edit_fallback", "编辑补发时加 [已编辑]", "check", false],
    ["status", "状态", enabledStates, "ENABLED"],
  ]],
];
const targetFields = [
  ["target_id", "目标群 / 目标别名"], ["sender_type", "投递通道", channels, "FEISHU_APP_BOT"],
  ["target_name", "目标群名称（可选）"], ["sender_account_id", "发送账号别名"],
];
const errorTitles = {
  engine_running: "运行中（只读锁定）",
  invalid_config: "配置校验未通过，未写入文件",
  stale_config: "配置已在别处修改，请重新读取后再编辑",
  configuration_in_use: "配置或数据库正被占用，请稍后重试",
  restart_required: "部署或环境已变更，需要优雅重启生效",
  restart_unavailable: "当前模式无法触发优雅重启",
  restart_pending: "重启正在进行，请稍候",
  legacy_deployment: "旧版 Python 部署需通过命令行管理",
  deployment_changed: "FWD_DEPLOYMENT 已变更，请重启总台",
  forbidden: "来源或令牌校验失败，请刷新页面",
  bad_request: "请求格式错误",
  body_too_large: "配置超过 1 MiB 上限",
  content_type: "请求内容类型不受支持",
  unavailable: "配置或 SQLite 暂不可用",
};
const restartReasons = {
  standalone: ["当前为独立查看模式，未托管转发引擎，无法触发重启", "独立模式 · 不可重启"],
  legacy: ["旧版 Python 部署请通过命令行重启", "需命令行重启"],
  dirty: ["请先保存或放弃未保存的更改，再触发重启", "请先保存更改"],
};
const weekdays = "(MON|TUE|WED|THU|FRI|SAT|SUN)";
const clock = "([01]\\d|2[0-3]):[0-5]\\d";
const windowPattern = new RegExp("^" + weekdays + "(?:-" + weekdays + ")? (" + clock + ")-(" + clock + ")$");
const identityFields = new Set(["$id", "target_id", "receive_id", "expected_account_id", "conversation_id", "value"]);
const optionNames = {
  ...channelNames, ENABLED: "启用", DISABLED: "停用", FEISHU_CHAT: "飞书会话",
  NICHE_WEB_API: "网页接口", NICHE_WEB_BROWSER: "网页浏览器", PARALLEL: "并行投递", SERIAL_SAFE: "串行投递",
};
const requiredRuleFields = new Set(["customer_id", "customer_name", "source_id", "rule_id", "target_id"]);
const numberLimits = {heartbeat_interval_sec: 1, silent_alert_hours: 1, serial_interval_ms: 0};
const envIntegers = {
  ADMIN_SMTP_PORT: [1, 65535, "端口必须是 1–65535 之间的整数，或留空清除"],
  FEISHU_MEMORY_LIMIT_BYTES: [67108864, 68719476736, "必须是 67108864–68719476736（64 MiB–64 GiB）之间的整数字节数，或留空清除"],
};
const hostLabel = "(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)";
const hostPattern = new RegExp("^(?:" + hostLabel + "\\.)*" + hostLabel + "\\.?$");

function configError(message = "", title = "保存失败") {
  const alert = byId("config-error");
  alert.replaceChildren();
  alert.hidden = !message;
  if (!message) return;
  clearTimeout(configState.toast);
  byId("config-toast").hidden = true;
  alert.append(element("strong", title), element("span", message));
  alert.scrollIntoView({block: "nearest"});
}

function configToast(message, tone = "good") {
  const toast = byId("config-toast");
  const isError = tone === "error";
  clearTimeout(configState.toast);
  toast.textContent = displayText(message);
  toast.classList.toggle("is-error", isError);
  toast.setAttribute("role", isError ? "alert" : "status");
  toast.hidden = false;
  configState.toast = setTimeout(() => { toast.hidden = true; }, isError ? 6500 : 3600);
}

function failConfig(error) {
  const title = errorTitles[error.code] || "操作失败";
  if (inColdMode() || error.code) {
    configError(error.message, title);
  } else {
    configToast(title + "：" + error.message, "error");
  }
}

async function configRequest(path, body, token, timeout = 12000) {
  const options = {cache: "no-store", signal: AbortSignal.timeout(timeout)};
  if (body !== undefined) {
    options.method = "POST";
    options.headers = {"Content-Type": "application/json", "X-Console-Token": token};
    options.body = JSON.stringify(body);
  }
  const res = await fetch(path, options);
  let data = {};
  try { data = await res.json(); } catch { data = {}; }
  if (!res.ok) {
    const failure = new Error(data.error || "配置请求失败（HTTP " + res.status + "）");
    failure.code = data.code || "";
    throw failure;
  }
  return data;
}

function loadDraft(name, section) {
  if (name === "env") return {};
  if (!section.data) return {};
  const data = structuredClone(section.data);
  if (name === "deployment") {
    for (const [key, , keyed] of deploymentGroups) {
      if (!keyed) continue;
      data[key] = Object.entries(data[key] || {}).map(([$id, item]) =>
        key === "source_conversations" ? {$id, value: item} : {$id, ...item});
    }
  }
  return data;
}

function keepConfig(snapshot, reset = false) {
  const previous = configState.model;
  configState.model = snapshot;
  for (const name of ["deployment", "rules", "env"]) {
    if (!reset && previous && configState.dirty.has(name)) {
      snapshot[name] = previous[name];
    } else {
      configState.drafts[name] = loadDraft(name, snapshot[name]);
    }
  }
  renderConfig();
  if (latestSnapshot) render(latestSnapshot);
}

function draftChanged(path = "rules") {
  const group = path.split(".")[0];
  const deploymentField = group === "feishu_home_url" || deploymentGroups.some(([key]) => key === group);
  configState.dirty.add(group === "env" ? "env" : deploymentField ? "deployment" : "rules");
  configButtons();
}

function configButtons() {
  const model = configState.model;
  const section = model?.rules;
  const dirty = configState.dirty.size > 0;
  const otherDirty = [...configState.dirty].some(name => name !== "rules");
  const save = byId("config-save");
  const cold = editingLines();
  save.textContent = cold ? "保存并生效" : "保存规则";
  save.disabled = configState.busy || !section?.editable || (cold && chatPicker.loading);
  for (const button of document.querySelectorAll("[data-save]")) {
    const name = button.dataset.save;
    button.disabled = configState.busy || !model?.[name].editable || !configState.dirty.has(name);
    markBusy(button, configState.pending === "save-" + name);
  }
  byId("config-apply").hidden = cold;
  const combined = byId("save-restart");
  combined.hidden = !model?.restart_available;
  combined.disabled = configState.busy || otherDirty || !section?.editable;
  markBusy(combined, configState.pending === "save-restart");
  byId("config-apply").disabled = configState.busy || dirty || !model?.rules.editable;
  byId("config-restart").disabled = configState.busy || dirty || !model?.restart_available;
  byId("config-reload").disabled = configState.busy || Boolean(chatPicker.loading);
  for (const [id, action] of [["config-save", "save"], ["config-apply", "apply"], ["config-restart", "restart"], ["config-reload", "reload"]]) {
    markBusy(byId(id), configState.busy && configState.pending === action);
  }
  const reason = !model ? null : model.mode === "standalone" ? restartReasons.standalone
    : !model.restart_available ? restartReasons.legacy : dirty ? restartReasons.dirty : null;
  const restart = byId("config-restart");
  const wrap = byId("config-restart-wrap");
  const hint = byId("config-restart-hint");
  const restartBusy = configState.busy && configState.pending === "restart";
  const tip = restartBusy ? "正在优雅重启转发引擎，请稍候…" : reason ? reason[0] : "";
  restart.title = tip;
  if (wrap) {
    wrap.title = tip;
    wrap.classList.toggle("is-disabled", restart.disabled && !restartBusy);
  }
  hint.title = tip;
  hint.textContent = restartBusy ? "重启中…" : reason ? reason[1] : "";
  hint.hidden = !reason && !restartBusy;
  const status = byId("config-status");
  const sectionNames = {rules: "规则", deployment: "部署", env: "环境"};
  status.textContent = dirty ? "尚未保存：" + [...configState.dirty].map(name => sectionNames[name]).join("、")
    : "保存写入文件，应用后规则生效。";
  byId("settings-status").textContent = (dirty ? status.textContent + "。 " : "") +
    "保存环境配置会同时保存管理员告警和运行环境。保存部署配置会同时保存账号、通道和部署参数。重启服务后生效。";
  const banner = byId("restart-status");
  const restarting = configState.pending === "restart" || configState.pending === "save-restart";
  banner.hidden = !model?.restart_error && !restarting;
  banner.textContent = restarting ? "正在提交重启请求并等待服务恢复…" : model?.restart_error ? "重启应用失败，已恢复先前的引擎。" : "";
  if (inColdMode()) updateColdControls();
}

const WEBHOOK = "FEISHU_WEBHOOK";
const REAL_ACCOUNT = "FEISHU_REAL_ACCOUNT";
const nativeChat = /^\d{19}$/;
const sameChatMessage = "源群与目标群不能是同一个群聊，请更换其中一方。";
const normalizedChatName = name => chatLabel(name?.normalize("NFKC")).toLowerCase();
const labelCacheKey = "fwd.cold.chat-names";
const chatNames = new Map();
const chatLabel = name => typeof name === "string" ? name.replace(/[\u0000-\u001f\u007f\s]+/g, " ").trim() : "";
try {
  for (const [id, name] of Object.entries(JSON.parse(localStorage.getItem(labelCacheKey) || "{}"))) {
    const label = chatLabel(name);
    if (nativeChat.test(id) && label && label !== id) chatNames.set(id, label);
  }
} catch { /* The console also works without browser storage. */ }

const coldDraft = () => configState.drafts.rules;
const deployment = () => configState.model?.deployment?.data || {};
const coldEditable = () => Boolean(inColdMode() && configState.model.rules.editable &&
  !configState.model.cold_locked && !configState.busy && !chatPicker.loading);
const singleInstance = () => typeof configState.model?.single_customer === "string";
const canSaveCold = () => coldEditable() &&
  (configState.dirty.has("rules") || (!singleInstance() && coldDraft().rules?.length === 0));
const isEnabled = row => Boolean(row && row.status !== "DISABLED");

function rememberChatNames(chats) {
  for (const chat of chats) {
    const label = chatLabel(chat.name);
    if (nativeChat.test(chat.chat_id) && label && label !== chat.chat_id) {
      chatNames.set(chat.chat_id, label);
    }
  }
  try {
    localStorage.setItem(labelCacheKey, JSON.stringify(Object.fromEntries(chatNames)));
  } catch { /* Retain the names in memory for this page. */ }
}

function profileKey(path = "") {
  const parts = path.replace(/\\/g, "/").split("/");
  const result = [];
  for (const part of parts) {
    if (part === ".") continue;
    if (part === ".." && result.at(-1) && result.at(-1) !== ".." && !result.at(-1).endsWith(":")) {
      result.pop();
    } else if (part || !result.length) {
      result.push(part);
    }
  }
  return result.join("/");
}

async function refreshProfiles(token) {
  try {
    const result = await configRequest("/api/config/profiles", {}, token);
    if (token !== configState.model?.token) return;
    profilePicker.profiles = result.profiles;
    profilePicker.senderPaths = result.sender_paths;
  } catch { /* Keep the latest available profile list. */ }
}

function customerProfiles(customer) {
  return profilePicker.profiles.filter(row => row.logged_in && row.customer_id === customer);
}

function customerOptions(customers) {
  return customers.map(row => [row.customer_id, row.customer_name + (isEnabled(row) ? "" : " · 已停用")]);
}

const accountLabel = name => /^feishu_[a-f0-9]{24}$/.test(name)
  ? "飞书账号 " + name.slice(-5) : internalKey.test(name) ? "飞书账号" : name;
const chatKinds = new Map([
  ["group", "群聊"], ["topic", "讨论组 / 话题群"], ["bot", "机器人 / 助手"], ["direct", "单聊"],
]);

function chatInfo(chat) {
  const info = element("span", undefined, "chat-info");
  const heading = element("span", undefined, "chat-heading");
  const badge = element("span", chatKinds.get(chat.chat_type) || "未判型", "chat-kind");
  badge.dataset.kind = chatKinds.has(chat.chat_type) ? chat.chat_type : "unknown";
  heading.append(element("strong", chat.name), badge);
  info.append(heading, element("small", chat.note || chat.chat_id, "chat-id"));
  return info;
}

function openProfileLogin(profile, customer) {
  if (!coldEditable()) return;
  profilePicker.login = {token: configState.model.token, job: "", busy: false};
  byId("profile-login-name").value = profile?.name || "";
  byId("profile-login-home").value = profile?.home_url || "";
  byId("profile-login-customer-name").value = "";
  byId("profile-login-customer").replaceChildren(new Option("请选择", ""),
    ...customerOptions(configState.model.rules.data?.customers || []).map(([id, label]) => new Option(displayText(label), id)),
    new Option("+ 新建客户", newProfileCustomer));
  if (customer) byId("profile-login-customer").value = customer;
  byId("profile-login-advanced").open = false;
  showProfileLogin("", "");
  for (const id of ["profile-login-name", "profile-login-customer"]) {
    byId(id).closest("label").hidden = singleInstance();
  }
  byId("profile-login-advanced").hidden = singleInstance();
  byId("profile-login").showModal();
  if (singleInstance()) void startProfileLogin();
}

function profileLoginControls() {
  const customer = byId("profile-login-customer").value;
  const start = byId("profile-login-start");
  start.hidden = Boolean(singleInstance() && profilePicker.login?.busy);
  if (singleInstance()) {
    byId("profile-login-customer-name-row").hidden = true;
    start.textContent = "重新生成二维码";
    start.disabled = Boolean(profilePicker.login?.busy);
    return;
  }
  start.textContent = "生成二维码";
  const newCustomer = customer === newProfileCustomer;
  byId("profile-login-customer-name-row").hidden = !newCustomer;
  byId("profile-login-start").disabled = Boolean(profilePicker.login?.busy) || !customer ||
    (newCustomer && !byId("profile-login-customer-name").value.trim());
}

function showProfileLogin(message, qr) {
  const panel = byId("login-progress");
  const busy = Boolean(profilePicker.login?.busy);
  panel.hidden = !message;
  panel.classList.toggle("waiting", busy);
  panel.querySelector(".spinner").hidden = !busy || Boolean(qr);
  byId("login-elapsed").hidden = !busy;
  const image = byId("profile-login-qr");
  if (qr) {
    const url = "data:image/png;base64," + qr;
    if (image.getAttribute("src") !== url) image.src = url;
  } else image.removeAttribute("src");
  image.hidden = !qr;
  byId("profile-login-status").textContent = displayText(message);
  for (const id of ["profile-login-customer", "profile-login-customer-name", "profile-login-name", "profile-login-home"]) {
    byId(id).disabled = Boolean(profilePicker.login?.busy);
  }
  profileLoginControls();
}

function cancelProfileJob(login) {
  if (login?.job) {
    void configRequest("/api/config/profile-login/cancel", {job: login.job}, login.token).catch(() => {});
  }
}

async function startProfileLogin() {
  const login = profilePicker.login;
  if (!login || login.busy || !coldEditable()) return;
  const name = byId("profile-login-name").value.trim();
  const home = byId("profile-login-home").value.trim();
  const customer = byId("profile-login-customer").value;
  const newCustomer = byId("profile-login-customer-name").value.trim();
  if (!singleInstance() && (!customer || (customer === newProfileCustomer && !newCustomer))) return;
  if (!singleInstance() && !/^[a-z0-9][a-z0-9_-]{0,63}$/i.test(name)) {
    showProfileLogin("请输入账号标识，可使用字母、数字、下划线和连字符。", "");
    return;
  }
  if (home && !messengerUrl(home)) {
    byId("profile-login-advanced").open = true;
    showProfileLogin("请输入有效的飞书消息页入口。", "");
    return;
  }
  login.busy = true;
  const started = performance.now();
  const tick = () => {
    byId("login-elapsed").textContent = "已等待 " + Math.floor((performance.now() - started) / 1000) + "s";
  };
  tick();
  login.timer = setInterval(tick, 1000);
  showProfileLogin("正在启动无头浏览器…", "");
  try {
    const owner = customer === newProfileCustomer ? {new_customer: newCustomer} : {customer_id: customer};
    const payload = singleInstance() ? (name ? {relogin: name} : {}) : {...owner, name, ...(home ? {home} : {})};
    const response = await configRequest("/api/config/profile-login", payload, login.token);
    login.job = response.job;
    if (profilePicker.login !== login) {
      cancelProfileJob(login);
      return;
    }
    while (profilePicker.login === login) {
      const state = await configRequest("/api/config/profile-login/status", {job: login.job}, login.token);
      if (profilePicker.login !== login) return;
      if (state.state === "starting" || state.state === "qr_ready") {
        showProfileLogin(state.qr ? "等待手机飞书扫码确认…" : "正在加载飞书登录页…", state.qr);
        await new Promise(resolve => setTimeout(resolve, 900));
        continue;
      }
      login.job = "";
      if (state.state !== "succeeded") throw new Error(state.message || "扫码登录未完成，请重试。");
      showProfileLogin("登录成功，正在同步账号…", "");
      const current = await configRequest("/api/config");
      if (current.token === login.token) {
        if (customer === newProfileCustomer && configState.dirty.has("rules")) {
          const created = current.rules.data.customers.find(row => row.customer_id === response.customer_id);
          if (created) coldDraft().customers.push(created);
          configState.model.rules = current.rules;
        }
        keepConfig(current);
      }
      await refreshProfiles(login.token);
      if (profilePicker.login !== login) return;
      byId("profile-login").close();
      renderCold();
      configToast(singleInstance() ? "登录成功，可刷新会话或新建转发线路。" : "飞书登录成功，已保存 Profile。");
      return;
    }
  } catch (error) {
    cancelProfileJob(login);
    login.job = "";
    login.busy = false;
    if (profilePicker.login === login) showProfileLogin(error.message, "");
  } finally {
    clearInterval(login.timer);
  }
}



function sourceChatId(source) {
  return deployment().source_conversations?.[source.source_id] || source.target_endpoint;
}

function sourceName(source) {
  if (!source) return "采集源缺失";
  return source.source_name?.trim() || chatNames.get(sourceChatId(source)) || referenceLabel(source.source_id);
}

function sourceNote(source) {
  if (!source) return "";
  const chat = sourceChatId(source);
  return nativeChat.test(chat) ? chat : "";
}

function realBindings() {
  return [...(deployment().conversations || []), ...chatPicker.bindings];
}

function targetChatId(target) {
  if (target.sender_type === REAL_ACCOUNT) {
    const current = realBindings().find(binding => binding.target_id === target.target_id &&
      binding.sender_account_id === target.sender_account_id);
    if (current) return current.conversation_id;
  }
  if (target.sender_type === WEBHOOK) return webhookConversation(target.target_id);
  return deployment().target_conversations?.find(binding => binding.target_id === target.target_id &&
    binding.sender_type === target.sender_type)?.conversation_id;
}

function targetName(target, chatId = targetChatId(target)) {
  return target.target_name?.trim() || chatNames.get(chatId) || referenceLabel(target.target_id);
}

function sourceGroup(source) {
  if (source?.source_type !== "FEISHU_CHAT") return null;
  const id = deployment().source_conversations?.[source.source_id] ||
    (nativeChat.test(source.target_endpoint) ? source.target_endpoint : "");
  return {chat_id: id, name: source.source_name || chatNames.get(id)};
}

function targetGroup(target) {
  const id = targetChatId(target) || (nativeChat.test(target.target_id) ? target.target_id : "");
  return {chat_id: id, name: target.target_name || chatNames.get(id)};
}

function sameChat(source, target) {
  if (!source || !target) return false;
  if (source.chat_id && target.chat_id) return source.chat_id === target.chat_id;
  const name = normalizedChatName(source.name);
  return Boolean(name && name === normalizedChatName(target.name));
}

function wizardSourceGroup(wizard) {
  return wizard.selected?.source ? sourceGroup(wizard.selected.source) : wizard.selected;
}

function wizardTargetGroup(target) {
  if (!target) return null;
  if (target.type === REAL_ACCOUNT) {
    const id = target.manual.trim();
    return id ? {chat_id: nativeChat.test(id) ? id : "", name: chatNames.get(id)} : target.selected;
  }
  if (target.type === WEBHOOK) {
    const id = target.webhookMode === "new" && nativeChat.test(target.conversationId.trim())
      ? target.conversationId.trim() : webhookConversation(target.alias.trim());
    return {chat_id: id, name: chatNames.get(id) || (target.alias === target.original?.target_id
      ? target.original.target_name : "")};
  }
  return target.original ? targetGroup(target.original) : null;
}

function wizardConflict(wizard) {
  return sameChat(wizardSourceGroup(wizard), wizardTargetGroup(wizard.target));
}

function ruleLabels(rule, source) {
  const from = source ? sourceName(source) : referenceLabel(rule.source_id);
  const targets = (rule.targets || []).map(target => targetName(target)).filter(Boolean);
  const route = (from || "未选源群") + " → " + (targets.join("、") || "未填目标群");
  return {route, title: rule.rule_name?.trim() || route};
}

function listenerName(source) {
  const path = source?.auth_profile_path;
  return path && accountLabel(profileByPath(path)?.name || profileKey(path).split("/").at(-1));
}

function senderName(id) {
  const path = profilePicker.senderPaths[id] || chatPicker.bindings.find(row => row.sender_account_id === id)?.profile ||
    deployment().real_accounts?.[id]?.user_data_dir;
  return accountLabel(path ? profileByPath(path)?.name || profileKey(path).split("/").at(-1) : id);
}

function routeAccounts(rule, source) {
  const collect = listenerName(source);
  const send = [...new Set((rule.targets || []).map(target => target.sender_account_id).filter(Boolean))];
  return [collect && "收 " + collect, send.length && "发 " + send.map(senderName).join("、")].filter(Boolean).join(" · ");
}

function endpoint(name, account, type) {
  const node = element("div", undefined, "cold-endpoint");
  const group = element("div", undefined, "endpoint-row");
  const identity = element("div", undefined, "endpoint-row");
  group.append(pill(type ? "目标群" : "源群", type ? "target" : "source"), element("strong", name));
  identity.append(pill(type ? "发送账号" : "监听账号", "neutral"), element("span", account || "未指定"));
  if (type) identity.append(type === REAL_ACCOUNT ? pill("真人小号", "personal") : pill(channelNames[type], "bot"));
  node.append(group, identity);
  return node;
}

function coldButton(text, action, style = "") {
  const button = configButton(text, "action-btn " + style, action);
  button.disabled = !coldEditable();
  return button;
}

function coldSwitch(on, caption, accessibleName, change, available = true) {
  const label = element("label", undefined, "cold-switch");
  const input = element("input");
  input.type = "checkbox";
  input.setAttribute("role", "switch");
  input.setAttribute("aria-label", accessibleName);
  input.checked = on;
  input.disabled = !coldEditable() || !available;
  input.addEventListener("change", () => {
    if (coldEditable()) change(input.checked);
  });
  label.append(input, element("span", caption));
  return label;
}

function updateFlow(dirty) {
  const single = singleInstance();
  const login = byId("cold-login");
  const create = byId("cold-new");
  const ready = single && customerProfiles(configState.model.single_customer).length > 0;
  const hasLines = Boolean(coldDraft().rules?.length);
  byId("profile-management-title").textContent = single ? "1 · 飞书账号" : "客户与飞书账号管理";
  byId("cold-title").textContent = single ? "2 · 转发线路" : "转发线路";
  byId("cold-advanced").querySelector("summary").textContent = single ?
    "采集源与账号高级管理" : "客户、采集源与账号高级管理";
  byId("customer-new").hidden = single;
  byId("wizard-steps").firstElementChild.hidden = single;
  byId("login-step").hidden = !single;
  byId("line-progress").hidden = !single || (ready && hasLines);
  const bar = byId("apply-step");
  const showManagement = !byId("cold-advanced").hidden && byId("maintenance").open && byId("cold-advanced").open;
  bar.hidden = !dirty || (!editingLines() && !showManagement);
  const save = byId("cold-save");
  const slot = configState.model.mode === "cold" && !dirty ? byId("line-step") : bar;
  if (save.parentElement !== slot) slot.append(save);
  byId("apply-progress").textContent = dirty ? "" : configState.appliedAt ?
    "已保存 · " + configState.appliedAt + " 已热重载生效" : hasLines ? "已保存" : "";
  login.classList.toggle("primary-btn", single && !ready);
  if (single) {
    setPill(byId("login-step"), ready ? "已登录" : "待扫码", ready ? "good" : "neutral");
    setPill(byId("line-progress"), !ready ? "请先完成第 1 步扫码登录" : hasLines ? "已配置" : "待配置",
      ready && hasLines ? "good" : "neutral");
    create.disabled ||= !ready;
  }
}

function updateColdControls() {
  const model = configState.model;
  const locked = model.cold_locked;
  const state = byId("cold-state");
  const running = state.dataset.standby === "true" ? "待机就绪" : "运行中";
  setPill(state, locked ? "运行中 · 只读锁定" : model.mode === "companion" ? running :
    model.rules.editable ? "已停服 · 可编辑" : "已停服 · 配置只读", locked ? "caution" : "good");
  const lockHint = byId("cold-lock-hint");
  lockHint.textContent = model.cold_lock_hint ?? "停服后可编辑。";
  lockHint.hidden = !locked;
  const save = byId("cold-save");
  const dirty = configState.dirty.has("rules");
  save.classList.toggle("primary-btn", dirty);
  save.disabled = !canSaveCold();
  markBusy(save, configState.pending === "line-save");
  byId("cold-new").disabled = !coldEditable();
  byId("cold-login").disabled = !coldEditable();
  byId("customer-new").disabled = !coldEditable();
  const applying = model.mode === "companion" && configState.pending === "line-save";
  save.classList.toggle("reading", applying);
  if (applying) {
    const spinner = element("span", undefined, "spinner");
    spinner.setAttribute("aria-hidden", "true");
    save.replaceChildren(spinner, "正在保存并热重载…");
  } else {
    save.textContent = model.mode === "companion" ? "保存并热重载" : "保存并生效";
  }
  byId("apply-step").classList.toggle("save-bar", dirty);
  byId("cold-dirty").hidden = !dirty;
  updateFlow(dirty);
}

function coldChanged() {
  configState.dirty.add("rules");
  configError();
  renderConfig();
}

function removeColdRule(rule, source) {
  if (!coldEditable() || !window.confirm("删除这条转发线路？保存后生效。")) return;
  const draft = coldDraft();
  draft.rules = draft.rules.filter(row => row !== rule);
  if (source && !draft.rules.some(row => row.source_id === source.source_id) &&
      window.confirm("是否同时移除闲置采集源「" + sourceName(source) + "」？可释放后台浏览器内存。")) {
    draft.sources = draft.sources.filter(row => row !== source);
  }
  coldChanged();
}

function coldLine(rule, source, customer) {
  const card = element("article", undefined, "panel cold-line");
  card.classList.toggle("is-paused", !isEnabled(rule));
  const {title, route} = ruleLabels(rule, source);
  const origin = endpoint(sourceName(source), listenerName(source));
  const context = [title !== route && title, !singleInstance() && customer?.customer_name].filter(Boolean);
  if (context.length) origin.append(element("small", context.join(" · "), "muted"));
  const flow = element("div", undefined, "cold-flow");
  const arrow = element("span", "", "cold-arrow");
  arrow.setAttribute("aria-hidden", "true");
  const filters = [rule.include_keywords?.length && "包含 " + rule.include_keywords.join("、"),
    rule.exclude_keywords?.length && "排除 " + rule.exclude_keywords.join("、")].filter(Boolean);
  const summary = [filters.join(" · ") || "不限关键词", (!webhookOnly(rule) && (rule.allow_image ?? true)) ? "图文" : "仅纯文本"];
  if (rule.speaker_whitelist?.length || rule.speaker_blacklist?.length) summary.push("限制发言人");
  flow.append(element("span", summary.join(" · ")), arrow);
  const destinations = element("div", undefined, "cold-destinations");
  for (const target of rule.targets) {
    const account = target.sender_account_id ? senderName(target.sender_account_id) :
      target.sender_type === WEBHOOK ? "群机器人" : target.sender_type === REAL_ACCOUNT ? "" : "默认应用";
    destinations.append(endpoint(targetName(target), account, target.sender_type));
  }
  const actions = element("div", undefined, "cold-line-actions");
  const canEnable = isEnabled(source) && isEnabled(customer);
  const toggle = coldSwitch(isEnabled(rule), isEnabled(rule) ? "已启用" : "已停用", title + " 转发线路启用", on => {
    rule.status = on ? "ENABLED" : "DISABLED";
    coldChanged();
  }, canEnable || isEnabled(rule));
  if (!canEnable) toggle.title = "请先启用归属客户和采集源";
  actions.append(toggle, coldButton("编辑", () => openWizard(rule)), coldButton("复制", () => openWizard(rule, true)),
    coldButton("删除", () => removeColdRule(rule, source), "danger"));
  card.append(origin, flow, destinations, actions);
  return card;
}

function coldManagement(draft) {
  const group = (label, rows, empty) => {
    const section = element("section");
    section.append(element("h3", label), ...(rows.length ? rows : [element("p", empty, "muted")]));
    return section;
  };
  const row = (name, note, action) => {
    const node = element("div", undefined, "cold-entity");
    const label = element("div");
    label.append(element("strong", name), element("small", note, "cold-id"));
    node.append(label);
    if (action) node.append(action);
    return node;
  };
  const used = new Set(draft.rules.map(rule => rule.source_id));
  const customers = draft.customers.map(customer => {
    const controls = element("div", undefined, "actions");
    const remove = coldButton("删除", () => {
      if (!coldEditable()) return;
      if (draft.rules.some(rule => rule.customer_id === customer.customer_id)) {
        configError("请先删除该客户的关联线路。", "无法删除客户");
        return;
      }
      draft.customers = draft.customers.filter(item => item !== customer);
      coldChanged();
    }, "danger");
    remove.setAttribute("aria-label", "删除客户 " + customer.customer_name);
    controls.append(coldSwitch(isEnabled(customer), isEnabled(customer) ? "已启用" : "已停用",
      customer.customer_name + " 客户启用", on => {
        if (!on && !window.confirm("停用此客户及其所有线路？重新启用客户后，可按需启用线路。")) {
          renderCold();
          return;
        }
        customer.status = on ? "ENABLED" : "DISABLED";
        if (!on) for (const rule of draft.rules) {
          if (rule.customer_id === customer.customer_id) rule.status = "DISABLED";
        }
        coldChanged();
      }), remove);
    return row(customer.customer_name, customer.customer_id, controls);
  });
  const sources = draft.sources.map(source => {
    const active = used.has(source.source_id);
    const remove = !active && coldButton("移除", () => {
      if (!coldEditable() || !window.confirm("移除闲置采集源「" + sourceName(source) + "」？")) return;
      draft.sources = draft.sources.filter(item => item !== source);
      coldChanged();
    }, "danger");
    const controls = element("div", undefined, "actions");
    controls.append(coldSwitch(isEnabled(source), isEnabled(source) ? "已启用" : "已停用",
      sourceName(source) + " 采集源启用", on => {
        if (!on && active && !window.confirm("停用此采集源及其所有线路？")) {
          renderCold();
          return;
        }
        source.status = on ? "ENABLED" : "DISABLED";
        if (!on) for (const rule of draft.rules) {
          if (rule.source_id === source.source_id) rule.status = "DISABLED";
        }
        coldChanged();
      }));
    if (remove) controls.append(remove);
    return row(sourceName(source), sourceNote(source) + (active ? "" : " · 闲置"), controls);
  });
  const accounts = Object.entries(deployment().real_accounts || {}).map(([alias, account]) =>
    row(accountLabel(alias), account.user_data_dir));
  return [...(singleInstance() ? [] : [group("客户", customers, "暂无客户")]), group("采集源", sources, "暂无采集源"),
    group("真人发送账号", accounts, "暂无已配置账号")];
}

const cachedChats = new Map();
const refreshSummary = profile => profile?.refreshed_at_ms
  ? new Date(profile.refreshed_at_ms).toLocaleString() + " · " + profile.chat_count + " 个可核验会话"
  : "尚未刷新";
const profileByPath = path => profilePicker.profiles.find(profile => profileKey(profile.path) === profileKey(path));

function renderCustomerProfiles() {
  const customers = coldDraft().customers || [];
  const groups = singleInstance() ? customers.filter(row => row.customer_id === configState.model.single_customer) : [...customers, {customer_id: null, customer_name: "待认领账号"}];
  const sections = [];
  for (const customer of groups) {
    const profiles = profilePicker.profiles.filter(row => (row.customer_id || null) === customer.customer_id);
    if (!customer.customer_id && !profiles.length) continue;
    const section = element("section", undefined, "customer-profile-group");
    if (!singleInstance()) section.append(element("h3", customer.customer_name));
    const grid = element("div", undefined, "customer-profile-grid");
    for (const profile of profiles) {
      const card = element("article", undefined, "panel customer-profile");
      const state = element("div", undefined, "customer-profile-status");
      const session = element("span");
      setPill(session, profile.logged_in ? "已验证登录" : "登录待确认", profile.logged_in ? "good" : "caution");
      const role = profile.collecting ? (profile.sending ? "采集+代发" : "采集中") : (profile.sending ? "代发中" : "空闲");
      state.append(session, element("span", role, "muted"));
      card.append(element("strong", accountLabel(profile.name)), state);
      if (customer.customer_id) {
        const actions = element("div", undefined, "actions");
        const status = element("span", [refreshSummary(profile), profile.refreshMessage].filter(Boolean).join(" · "), "muted");
        status.setAttribute("role", "status");
        const refresh = coldButton(singleInstance() ? "刷新会话列表" : "刷新群列表", () =>
          discoverChats({}, profile.path, customer.customer_id));
        refresh.disabled ||= !profile.logged_in;
        actions.append(refresh);
        if (/^\.\.\/profiles\/[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(profile.path.replaceAll("\\", "/"))) {
          actions.append(coldButton("重新扫码", () => openProfileLogin(profile, customer.customer_id)));
        }
        card.append(actions, status);
        const chats = cachedChats.get(profileKey(profile.path));
        if (chatPicker.loading === profileKey(profile.path)) {
          showChatProgress(refresh, status);
        } else if (chats?.length) {
          const detail = element("details");
          detail.open = Boolean(profile.showChats);
          detail.addEventListener("toggle", () => {
            if (detail.isConnected) profile.showChats = detail.open;
          });
          detail.append(element("summary", "查看会话"));
          const search = chatSearch("搜索群名或会话 ID");
          const list = element("ul", undefined, "account-chat-list");
          const filter = () => {
            const query = normalizedChatName(search.querySelector("input").value);
            const matches = chats.filter(chat => normalizedChatName(chat.name + " " + chat.chat_id).includes(query));
            list.replaceChildren(...matches.map(chat => {
              const item = element("li");
              item.append(chatInfo(chat));
              return item;
            }));
          };
          search.addEventListener("input", filter);
          detail.append(search, list);
          card.append(detail);
          filter();
        }
      }
      if (!customer.customer_id && customers.length && coldEditable()) {
        const claim = wizardSelect("认领 " + profile.name, "", customerOptions(customers), async value => {
          if (!value) return;
          try {
            const token = configState.model.token;
            await configRequest("/api/config/profile-claim", {profile: profile.path, customer_id: value}, token);
            keepConfig(await configRequest("/api/config"));
            await refreshProfiles(token);
            renderCold();
          } catch (error) {
            configError(error.message);
          }
        });
        card.append(claim);
      }
      grid.append(card);
    }
    section.append(profiles.length ? grid : element("p", "暂无飞书账号", "muted"));
    sections.push(section);
  }
  byId("customer-profiles").replaceChildren(...(sections.length ? sections : [
    element("p", singleInstance() ? "使用飞书手机端扫码，登录后刷新会话列表。" : "扫码登录时可同时新建客户。", "field-help"),
  ]));
}

function renderCold() {
  document.body.classList.toggle("cold-console", inColdMode());
  const visible = editingLines();
  byId("cold-ops").hidden = !visible;
  byId("cold-advanced").hidden = !inColdMode() || byId("engineering").hidden;
  byId("cold-state").hidden = configState.model?.mode !== "cold";
  byId("apply-step").hidden = !visible;
  byId("editor").hidden = visible || !byId("activity").hidden;
  byId("config-restart-wrap").hidden = configState.model?.mode === "cold";

  if (!inColdMode()) return;
  const draft = coldDraft();
  const section = configState.model.rules;
  const lines = byId("cold-lines");
  const sources = new Map((draft.sources || []).map(source => [source.source_id, source]));
  const customers = new Map((draft.customers || []).map(customer => [customer.customer_id, customer]));
  const cards = (draft.rules || []).map(rule => coldLine(rule, sources.get(rule.source_id), customers.get(rule.customer_id)));
  lines.replaceChildren(...(cards.length ? cards : [element("p", section.error ||
    (configState.model.cold_locked ? "暂无转发线路。" : "还没有线路。新建线路以选择源群和投递目标。"),
    "panel muted cold-line-empty")]));
  byId("cold-count").textContent = cards.length ? cards.length + " 条" : "";
  byId("cold-entities").replaceChildren(...(draft.rules ? coldManagement(draft) : []));
  renderCustomerProfiles();
  updateColdControls();
}

function wizardField(caption, control) {
  const label = element("label", undefined, "config-field");
  label.append(element("span", caption), control);
  return label;
}

function wizardInput(caption, value, update, {placeholder = "", multiline = false, secret = false} = {}) {
  const control = element(multiline ? "textarea" : "input");
  control.value = value ?? "";
  control.placeholder = placeholder;
  if (secret) control.type = "password";
  control.autocomplete = secret ? "new-password" : "off";
  control.addEventListener("input", () => { if (coldEditable()) update(control.value); });
  return wizardField(caption, control);
}

function wizardSelect(caption, value, options, update) {
  const select = element("select");
  select.replaceChildren(new Option("请选择", ""), ...options.map(([id, name, disabled]) => {
    const option = new Option(displayText(name), id);
    option.disabled = Boolean(disabled);
    return option;
  }));
  select.value = value;
  select.addEventListener("change", () => { if (coldEditable()) update(select.value); });
  return wizardField(caption, select);
}

function chatSearch(caption) {
  const search = element("input");
  search.type = "search";
  search.placeholder = "输入会话名称或 ID";
  return wizardField(caption, search);
}

function chatChoices(records, selected, group, change, opposite) {
  const panel = element("div", undefined, "chat-picker");
  const field = chatSearch(group === "wizard-source-choice" ? "搜索源群" : "搜索目标群");
  const search = field.querySelector("input");
  const filters = element("div", undefined, "chat-filters");
  filters.setAttribute("role", "group");
  filters.setAttribute("aria-label", "会话类型");
  let active = "all";
  const list = element("div", undefined, "chat-options");
  const entries = [];
  for (const chat of records) {
    const label = element("label", undefined, "chat-choice");
    const input = element("input");
    input.type = "radio";
    input.name = group;
    input.value = chat.chat_id;
    input.checked = selected?.chat_id === chat.chat_id;
    input.disabled = sameChat(chat, opposite);
    input.setAttribute("aria-label", chat.name + " " + (chat.note || chat.chat_id));
    input.addEventListener("change", () => {
      if (coldEditable() && input.checked) change(chat);
    });
    label.append(input, chatInfo(chat));
    entries.push({label, kind: chat.chat_type, key: normalizedChatName(chat.name + " " + chat.chat_id)});
    list.append(label);
  }
  const empty = element("p", "没有匹配的会话。", "field-help");
  const filter = () => {
    const query = normalizedChatName(search.value);
    let matches = 0;
    for (const {label, kind, key} of entries) {
      label.hidden = (active !== "all" && active !== kind) || !key.includes(query);
      if (!label.hidden) matches++;
    }
    empty.hidden = !entries.length || matches > 0;
    list.scrollTop = 0;
    for (const button of filters.children) {
      button.setAttribute("aria-pressed", String(active === button.dataset.kind));
    }
  };
  for (const [kind, title] of [["all", "全部"], ["group", "群聊"], ["topic", "讨论组"],
    ["bot", "机器人"], ["direct", "单聊"]]) {
    const button = configButton(title, "chat-filter", () => {
      active = kind;
      filter();
    });
    button.dataset.kind = kind;
    filters.append(button);
  }
  search.addEventListener("input", filter);
  filter();
  panel.append(field, filters, list, empty);
  return panel;
}

function newTarget(type = WEBHOOK, original = null) {
  const account = original?.sender_account_id || "";
  const alias = original?.target_id || "";
  const id = original && type === REAL_ACCOUNT && targetChatId(original);
  return {type, alias, account, original, profile: "", senderChoice: account,
    manual: "", url: "", conversationId: "", webhookMode: "existing",
    selected: id ? {chat_id: id, name: targetName(original)} : null, chats: [], message: ""};
}

function openWizard(originalRule = null, copy = false) {
  if (!coldEditable()) return;
  const draft = coldDraft();
  const rule = copy ? null : originalRule;
  const source = draft.sources.find(row => row.source_id === originalRule?.source_id);
  const profile = source?.auth_profile_path || "";
  const original = source && {chat_id: source.source_type === "FEISHU_CHAT" ?
    sourceChatId(source) : source.source_id, name: sourceName(source), source};
  const legacyTargets = rule?.targets.length > 1 ? rule.targets : [];
  const target = rule?.targets[0];
  chatPicker.wizard = {
    step: singleInstance() ? 1 : 0, rule, profile,
    chats: [], selected: original, original, message: "",
    legacyTargets, legacyIndex: "", target: legacyTargets.length ? null : newTarget(target?.sender_type, target),
    customer: originalRule?.customer_id || configState.model.single_customer || "",
    name: rule?.rule_name || "",
    filters: Object.fromEntries(filterFields.map(([name]) => [name, [...(originalRule?.[name] || [])]])),
    images: !originalRule || webhookOnly(originalRule) || (originalRule.allow_image ?? true),
    markEditFallback: originalRule?.mark_edit_fallback ?? false,
  };
  byId("wizard-title").textContent = rule ? "编辑线路" : "新建转发线路";
  renderWizard();
  byId("cold-wizard").showModal();
}

function wizardError(message = "") {
  byId("wizard-error").textContent = displayText(message);
  byId("wizard-error").hidden = !message;
}

function updateWizardControls() {
  const wizard = chatPicker.wizard;
  if (!wizard) return;
  const enabled = coldEditable();
  byId("wizard-form-fields").disabled = !enabled;
  const checkingSender = wizard.step === 2 && wizard.target?.type === REAL_ACCOUNT &&
    wizard.target.profile && !verifiedSender(wizard.target, wizard);
  byId("wizard-next").disabled = !enabled || (wizard.step === 0 && !wizard.customer) || Boolean(checkingSender);
  byId("wizard-back").disabled = !enabled;
  if (configState.model.cold_locked) wizardError("运行中 · 只读锁定。停服后可继续编辑。");
}

function showChatProgress(button, status, checkingSender = false) {
  button.disabled = true;
  markBusy(button, true);
  button.classList.add("reading");
  const spinner = element("span", undefined, "spinner");
  spinner.setAttribute("aria-hidden", "true");
  button.replaceChildren(spinner, "正在读取会话…");
  status.classList.add("chat-progress");
  status.textContent = "正在滚动读取飞书会话列表，通常需要 10–30 秒…";
  if (checkingSender) status.prepend(element("strong", "正在读取会话与校验账号身份，请稍候"));
  const skeleton = element("span", undefined, "chat-skeleton");
  skeleton.setAttribute("aria-hidden", "true");
  skeleton.append(element("span"), element("span"), element("span"));
  status.append(skeleton);
}

async function discoverChats(state, profile, customer) {
  if (!coldEditable() || !profile.trim()) return;
  const wizard = chatPicker.wizard;
  chatPicker.loading = profileKey(profile);
  updateColdControls();
  renderCustomerProfiles();
  if (wizard) renderWizard();
  if (state.type === REAL_ACCOUNT) state.checkedProfile = profile;
  try {
    const result = await configRequest("/api/config/chats", {
      profile: profile.trim(), customer_id: customer || wizard?.customer,
    }, configState.model.token, 95000);
    if (result.scope !== "visible") {
      configState.model.cold_locked = true;
      configState.model.rules.editable = false;
      state.message = "服务正在运行，无法读取侧边栏。";
      return;
    }
    state.chats = result.chats;
    cachedChats.set(profileKey(profile), result.chats);
    const account = profileByPath(profile);
    if (account) Object.assign(account, {
      refreshed_at_ms: result.refreshed_at_ms, chat_count: result.chat_count,
      sender_verified: result.sender_verified ?? account.sender_verified,
    });
    if (account && !wizard) account.showChats = true;
    for (const chat of state.chats) {
      if (nativeChat.test(chat.chat_id)) chatPicker.discovered.set(chat.chat_id, chat);
    }
    rememberChatNames(state.chats);
    state.message = state.chats.length ? "已读取 " + state.chats.length + " 个会话。" : "侧边栏暂无可读取的会话。";
  } catch (error) {
    state.message = error.message;
    const account = profileByPath(profile);
    if (account) account.sender_verified = false;
  } finally {
    const profileRow = profileByPath(profile);
    if (profileRow) profileRow.refreshMessage = state.message;
    chatPicker.loading = "";
    renderCold();
    if (wizard && chatPicker.wizard === wizard) renderWizard();
    if (configState.model.mode === "cold") void refreshColdGate();
  }
}

function sourceStep(wizard) {
  const browser = element("div", undefined, "chat-browser");
  const options = customerProfiles(wizard.customer).map(row => [row.path, accountLabel(row.name)]);
  if (!options.some(([path]) => profileKey(path) === profileKey(wizard.profile))) {
    wizard.profile = options.length === 1 ? options[0][0] : "";
    if (wizard.selected?.source?.source_type === "FEISHU_CHAT") wizard.selected = null;
  }
  const area = element("div");
  const refreshList = () => {
    const records = new Map();
    for (const source of coldDraft().sources) {
      if (source.source_type !== "FEISHU_CHAT") continue;
      const id = sourceChatId(source);
      if (!nativeChat.test(id)) continue;
      const record = {chat_id: id, name: sourceName(source), source};
      if (!records.has(id) && profileKey(source.auth_profile_path) === profileKey(wizard.profile)) records.set(id, record);
    }
    for (const chat of (cachedChats.get(profileKey(wizard.profile)) || wizard.chats)) {
      records.set(chat.chat_id, {...records.get(chat.chat_id), ...chat});
    }
    if (wizard.original && wizard.selected?.source === wizard.original.source) {
      const id = wizard.original.chat_id;
      records.set(id, {...wizard.original, ...records.get(id), source: wizard.original.source});
    }
    if (wizard.selected && records.has(wizard.selected.chat_id)) {
      wizard.selected = records.get(wizard.selected.chat_id);
    }
    area.replaceChildren(chatChoices(records.values(), wizard.selected, "wizard-source-choice", chat => {
      wizard.selected = chat;
      wizardError();
    }, wizardTargetGroup(wizard.target)));
    status.textContent = displayText(wizard.message) || refreshSummary(profileByPath(wizard.profile));
    refresh.disabled = !wizard.profile.trim();
  };
  const setProfile = value => {
    if (value === wizard.profile) return;
    wizard.profile = value;
    wizard.chats = [];
    wizard.selected = null;
    wizard.message = "";
  };
  const selected = options.find(([path]) => profileKey(path) === profileKey(wizard.profile))?.[0] || "";
  const choice = wizardSelect("采集账号 Profile 路径", selected, options, value => {
      setProfile(value);
      renderWizard();
    });
  const refresh = configButton("刷新群列表", "action-btn", () => discoverChats(wizard, wizard.profile));
  const status = element("p", undefined, "field-help");
  status.setAttribute("role", "status");
  browser.append(choice);
  if (!options.length) browser.append(element("p", "请先扫码登录飞书账号。", "field-help"));
  browser.append(refresh, status, area);
  if (chatPicker.loading) showChatProgress(refresh, status);
  else refreshList();
  return browser;
}

function webhookChoices() {
  const choices = new Map();
  for (const row of [...(deployment().webhooks || []), ...chatPicker.webhooks.values()]) {
    const accounts = choices.get(row.target_id) || new Set();
    accounts.add(row.sender_account_id || "");
    choices.set(row.target_id, accounts);
  }
  const envAlias = configState.model.env.fields?.FEISHU_DELIVERY_TARGET_ID?.value;
  if (envAlias && !choices.has(envAlias)) choices.set(envAlias, new Set([""]));
  return choices;
}

function webhookConversation(alias) {
  return chatPicker.webhooks.get(alias)?.conversation_id ||
    deployment().target_conversations?.find(row => row.sender_type === WEBHOOK && row.target_id === alias)?.conversation_id;
}

function webhookFields(target, wizard) {
  const fields = element("div", undefined, "chat-browser");
  const source = wizardSourceGroup(wizard);
  const modes = element("div", undefined, "target-modes");
  for (const [mode, caption] of [["existing", "选择已有目标别名"], ["new", "填写新 Webhook 地址"]]) {
    const button = coldButton(caption, () => {
      if (!coldEditable() || target.webhookMode === mode) return;
      if (mode === "new" && internalKey.test(target.alias)) target.alias = "";
      target.webhookMode = mode;
      renderWizard();
    }, "target-mode");
    button.setAttribute("aria-pressed", String(target.webhookMode === mode));
    modes.append(button);
  }
  fields.append(modes);
  const refreshStatus = element("p", target.message || refreshSummary(profileByPath(wizard.profile)), "field-help");
  refreshStatus.setAttribute("role", "status");
  const refresh = configButton("刷新群列表", "action-btn", () =>
    discoverChats(target, wizard.profile));
  refresh.disabled = !wizard.profile;
  fields.append(refresh, refreshStatus);
  if (chatPicker.loading) {
    showChatProgress(refresh, refreshStatus);
    return fields;
  }
  if (target.webhookMode === "new") {
    const alias = wizardInput("目标别名", target.alias, value => { target.alias = value; wizardError(); },
      {placeholder: "例如 webhook_demo"});
    const url = wizardInput("Webhook 地址", target.url, value => { target.url = value; wizardError(); },
      {placeholder: "从飞书群自定义机器人设置中复制", secret: true});
    const chat = wizardInput("目标群会话 ID", target.conversationId, value => {
      target.conversationId = value;
      for (const input of fields.querySelectorAll('input[name="wizard-webhook-choice"]')) {
        input.checked = input.value === value.trim();
      }
      wizardError(wizardConflict(wizard) ? sameChatMessage : "");
    }, {placeholder: "19 位会话 ID，已有映射时可留空"});
    const chatInput = chat.querySelector("input");
    chatInput.inputMode = "numeric";
    fields.append(alias, url);
    const availableChats = customerProfiles(wizard.customer).flatMap(row => cachedChats.get(profileKey(row.path)) || []);
    const verifiedChats = [...new Map(availableChats.map(row => [row.chat_id, row])).values()];
    if (verifiedChats.length) {
      fields.append(chatChoices(verifiedChats, {chat_id: target.conversationId}, "wizard-webhook-choice", row => {
        target.conversationId = chatInput.value = row.chat_id;
        wizardError();
      }, source));
    }
    fields.append(chat);
  } else {
    const choices = webhookChoices();
    const accounts = element("div");
    const updateAccounts = () => {
      const available = [...(choices.get(target.alias) || [])];
      accounts.replaceChildren();
      if (available.length > 1) {
        accounts.append(wizardSelect("Webhook 发送账号", String(available.indexOf(target.account)),
          available.map((id, index) => [String(index), id || "默认绑定"]),
          value => { target.account = available[Number(value)] ?? ""; }));
      }
    };
    fields.append(wizardSelect("目标别名", target.alias, [...choices.keys()].map(alias => {
      const id = webhookConversation(alias);
      return [alias, alias, sameChat(source, {chat_id: id, name: chatNames.get(id)})];
    }), value => {
      target.alias = value;
      const available = choices.get(value);
      target.account = available?.has("") ? "" : (available?.values().next().value || "");
      updateAccounts();
      wizardError();
    }), accounts);
    updateAccounts();
  }
  fields.append(element("p", "Webhook 仅支持纯文本", "field-help"));
  return fields;
}

function verifiedSender(target, wizard) {
  return customerProfiles(wizard.customer).some(row =>
    profileKey(row.path) === profileKey(target.profile) && row.sender_verified);
}

function realAccountFields(target, wizard) {
  const fields = element("div", undefined, "chat-browser");
  const allowed = customerProfiles(wizard.customer);
  const accounts = Object.entries(profilePicker.senderPaths).filter(([, path]) =>
    allowed.some(row => profileKey(row.path) === profileKey(path)));
  const scanned = allowed.filter(row => !accounts.some(([, path]) => profileKey(path) === profileKey(row.path)));
  const options = [...accounts.map(([id, path]) => [id, singleInstance() ? accountLabel(profileByPath(path)?.name || id) : id + " · " + path]), ...scanned.map(row =>
    ["profile:" + row.path, accountLabel(row.name)])];
  const choose = (value, path) => {
    target.senderChoice = value;
    target.profile = path;
    const alias = accounts.find(([, saved]) => profileKey(saved) === profileKey(path))?.[0];
    const staged = chatPicker.bindings.find(row => row.profile && profileKey(row.profile) === profileKey(path));
    const name = path.replace(/\\/g, "/").split("/").at(-1)?.replace(/[^\w-]/g, "_") || "sender";
    target.account = path ? alias || staged?.sender_account_id || "profile-" + name + "-" + crypto.randomUUID() : "";
    target.checkedProfile = "";
    target.chats = [];
    target.selected = null;
    target.manual = "";
    target.message = "";
  };
  if (target.senderChoice && !options.some(([id]) => id === target.senderChoice)) choose("", "");
  if (!target.senderChoice && options.length === 1) {
    const [id] = options[0];
    choose(id, accounts.find(([alias]) => alias === id)?.[1] || scanned[0].path);
  }
  if (target.senderChoice && !target.profile) {
    target.profile = accounts.find(([alias]) => alias === target.senderChoice)?.[1] || "";
  }
  const refreshList = () => {
    const records = new Map(realBindings().filter(binding => binding.sender_account_id === target.account)
      .map(binding => [binding.conversation_id, {chat_id: binding.conversation_id,
        name: chatNames.get(binding.conversation_id) || targetName({target_id: binding.target_id})}]));
    for (const chat of (cachedChats.get(profileKey(target.profile)) || target.chats)) records.set(chat.chat_id, chat);
    area.replaceChildren(chatChoices(records.values(), target.selected, "wizard-target-choice", chat => {
      target.selected = chat;
      target.manual = manualInput.value = "";
      wizardError();
    }, wizardSourceGroup(wizard)));
    status.textContent = displayText(target.message) || refreshSummary(profileByPath(target.profile));
  };
  fields.append(wizardSelect("真人发送账号 Profile", target.senderChoice, options, value => {
      choose(value, accounts.find(([id]) => id === value)?.[1] ||
        scanned.find(row => "profile:" + row.path === value)?.path || "");
      renderWizard();
    }));
  if (!options.length) fields.append(element("p", "请先扫码登录飞书账号。", "field-help"));
  const refresh = configButton("刷新群列表", "action-btn", () => discoverChats(target, target.profile));
  refresh.disabled = !target.profile.trim();
  const status = element("p", undefined, "field-help");
  status.setAttribute("role", "status");
  const area = element("div");
  const manual = wizardInput("手动输入目标群 ID", target.manual, value => {
    target.manual = value;
    if (value.trim()) {
      target.selected = null;
      for (const input of area.querySelectorAll('input[type="radio"]')) input.checked = false;
    }
    wizardError(wizardConflict(wizard) ? sameChatMessage : "");
  }, {placeholder: "19 位飞书会话 ID"});
  const manualInput = manual.querySelector("input");
  manualInput.inputMode = "numeric";
  manualInput.disabled = !target.profile.trim();
  fields.append(refresh, status);
  if (chatPicker.loading) {
    showChatProgress(refresh, status, true);
    return fields;
  }
  fields.append(area, manual);
  refreshList();
  if (target.profile && !verifiedSender(target, wizard)) {
    if (target.checkedProfile !== target.profile && coldEditable()) {
      target.checkedProfile = target.profile;
      queueMicrotask(() => {
        if (chatPicker.wizard === wizard && wizard.target === target && wizard.step === 2) {
          void discoverChats(target, target.profile);
        }
      });
    } else {
      status.append(element("strong", " 已登录，暂未获取发送身份。请刷新群列表重试。"));
    }
  }
  return fields;
}

function targetsStep(wizard) {
  const fields = element("div", undefined, "chat-browser");
  const target = wizard.target;
  if (wizard.legacyTargets.length) {
    fields.append(element("p", "此线路原有多个目标。编辑完成后只保留所选目标。", "field-help"),
      wizardSelect("保留现有目标", wizard.legacyIndex, wizard.legacyTargets.map((item, index) =>
        [String(index), (channelNames[item.sender_type] || "") + " · " + targetName(item)]), value => {
        wizard.legacyIndex = value;
        const item = value === "" ? null : wizard.legacyTargets[Number(value)];
        wizard.target = item ? newTarget(item.sender_type, item) : null;
        renderWizard();
      }));
  }
  const editor = element("section", undefined, "target-editor");
  editor.setAttribute("aria-label", "投递目标");
  const modes = element("div", undefined, "target-modes");
  for (const [type, title, detail] of [[WEBHOOK, "Webhook 机器人", "按目标别名或 Webhook 地址投递"],
    [REAL_ACCOUNT, "真人小号代发", "按发送账号和会话投递"]]) {
    const button = coldButton(title, () => {
      if (!coldEditable() || target?.type === type) return;
      wizard.legacyIndex = "";
      wizard.target = newTarget(type);
      renderWizard();
    }, "target-mode");
    button.setAttribute("aria-pressed", String(target?.type === type));
    button.append(element("small", detail));
    modes.append(button);
  }
  editor.append(modes);
  if (target?.type === WEBHOOK) editor.append(webhookFields(target, wizard));
  else if (target?.type === REAL_ACCOUNT) editor.append(realAccountFields(target, wizard));
  else if (target) editor.append(element("p", "现有应用机器人 · " + targetName(target.original)));
  fields.append(editor);
  if (target) {
    const images = element("input");
    images.type = "checkbox";
    images.disabled = target.type === WEBHOOK;
    images.checked = !images.disabled && wizard.images;
    images.addEventListener("change", () => { if (coldEditable()) wizard.images = images.checked; });
    const label = element("label", undefined, "cold-switch");
    label.append(images, element("span", "转发图片"));
    fields.append(label);
  }
  return fields;
}

const filterFields = ruleGroups[2][3].filter(([, , type]) => type === "list");

function customerStep(wizard) {
  return wizardSelect("归属客户", wizard.customer, customerOptions(coldDraft().customers), value => {
    if (value !== wizard.customer) {
      wizard.customer = value;
      wizard.profile = wizard.message = "";
      wizard.chats = [];
      wizard.selected = null;
      if (wizard.target?.type === REAL_ACCOUNT) wizard.target = newTarget(REAL_ACCOUNT);
    }
    updateWizardControls();
  });
}

function filtersStep(wizard) {
  const grid = element("div", undefined, "config-grid");
  grid.append(wizardInput("规则名称（可选）", wizard.name, value => { wizard.name = value; }));
  const marker = element("input");
  marker.type = "checkbox";
  marker.checked = wizard.markEditFallback;
  marker.addEventListener("change", () => { wizard.markEditFallback = marker.checked; });
  const label = element("label", undefined, "config-field config-check");
  label.append(marker, element("span", "编辑补发时加 [已编辑]"));
  grid.append(label);
  for (const [key, caption] of filterFields) {
    grid.append(wizardInput(caption, wizard.filters[key].join("\n"), value => {
      wizard.filters[key] = value.split(/\r?\n/).filter(line => line.length);
    }, {multiline: true, placeholder: "每行一项"}));
  }
  return grid;
}

function renderWizard() {
  const wizard = chatPicker.wizard;
  if (!wizard) return;
  const fields = element("fieldset");
  fields.id = "wizard-form-fields";
  fields.append([customerStep, sourceStep, targetsStep, filtersStep][wizard.step](wizard));
  byId("wizard-fields").replaceChildren(fields);
  byId("wizard-fields").scrollTop = 0;
  [...byId("wizard-steps").children].forEach((step, index) => {
    if (index === wizard.step) step.setAttribute("aria-current", "step");
    else step.removeAttribute("aria-current");
  });
  byId("wizard-back").hidden = wizard.step === (singleInstance() ? 1 : 0);
  byId("wizard-next").textContent = wizard.step === 3 ? (wizard.rule ? "完成编辑" : "添加线路") : "下一步";
  wizardError(wizardConflict(wizard) ? sameChatMessage : "");
  updateWizardControls();
}

function resolveWizardTarget(target) {
  if (!target) throw new Error("请选择一个投递目标。");
  if (target.type === WEBHOOK) {
    const alias = target.alias.trim();
    const binding = {target_id: alias, sender_type: WEBHOOK, sender_account_id: target.account};
    if (target.webhookMode === "existing") {
      if (!webhookChoices().get(alias)?.has(target.account)) throw new Error("请选择已配置的 Webhook 目标别名。");
      return {binding};
    }
    if (!configState.model.deployment.editable) throw new Error("新增 Webhook 前，请先配置 deployment.yaml。");
    if (!alias || /\s/.test(alias)) throw new Error("请填写不含空白的 Webhook 目标别名。");
    const url = target.url.trim();
    if (!webUrl(url, true) || new URL(url).hash) throw new Error("Webhook 地址必须是合法的 HTTPS URL。");
    const enteredId = target.conversationId.trim();
    if (enteredId && !nativeChat.test(enteredId)) throw new Error("目标群会话 ID 必须为 19 位数字。");
    const previousId = webhookConversation(alias);
    if (previousId && enteredId && previousId !== enteredId) throw new Error("目标会话变更时请使用新的 Webhook 目标别名。");
    if (!enteredId && !previousId) throw new Error("全新 Webhook 目标别名需要填写目标群会话 ID。");
    const conversationId = enteredId || chatPicker.webhooks.get(alias)?.conversation_id;
    return {binding: {...binding, sender_account_id: ""}, webhook: {target_id: alias, webhook_url: url,
      ...(conversationId ? {conversation_id: conversationId} : {})}};
  }
  if (target.type !== REAL_ACCOUNT) return {binding: target.original};

  const manual = target.manual.trim();
  if (manual && !nativeChat.test(manual)) throw new Error("手动输入的群 ID 必须为 19 位数字。");
  const chat = manual ? {chat_id: manual} : target.selected;
  if (!target.account || !chat) throw new Error("请选择真人发送账号及一个目标群，或填入目标群 ID。");
  const registered = Object.hasOwn(deployment().real_accounts || {}, target.account);
  if (!verifiedSender(target, chatPicker.wizard)) throw new Error("暂未获取发送身份，请刷新群列表重试。");
  const matches = realBindings().filter(item => item.sender_account_id === target.account &&
    item.conversation_id === chat.chat_id);
  let real = matches.find(item => item.target_id === target.original?.target_id) || matches[0];
  let added;
  if (!real) {
    const url = chat.home_url || target.chats.find(row => row.chat_id === chat.chat_id)?.home_url ||
      profilePicker.profiles.find(row => profileKey(row.path) === profileKey(target.profile))?.home_url ||
      deployment().feishu_home_url || configState.model.env.fields?.FEISHU_WEB_HOME_URL?.value;
    if (!messengerUrl(url || "")) throw new Error("请先拉取并选择目标群，或配置可信的飞书消息页入口后再手动输入群 ID。");
    if (!configState.model.deployment.editable) throw new Error("新增真人号目标群前，请先配置 deployment.yaml。");
    const original = target.original && targetChatId(target.original) === chat.chat_id ? target.original.target_id : null;
    real = added = {target_id: original || "target_" + crypto.randomUUID(), sender_account_id: target.account,
      conversation_id: chat.chat_id, url, ...(registered ? {} : {profile: target.profile.trim()})};
  }
  const name = chatNames.get(chat.chat_id) || (real.target_id === target.original?.target_id && target.original.target_name);
  return {binding: {target_id: real.target_id, sender_type: REAL_ACCOUNT, sender_account_id: target.account,
    ...(name ? {target_name: name} : {})}, added};
}

function finishWizard(wizard) {
  const draft = coldDraft();
  const customer = draft.customers.find(row => row.customer_id === wizard.customer);
  if (!customer) throw new Error("请选择归属客户。");
  const {binding, added, webhook} = resolveWizardTarget(wizard.target);
  const chat = wizard.selected;
  const source = chat.source || {source_id: "src_" + crypto.randomUUID(), source_type: "FEISHU_CHAT",
    target_endpoint: chat.chat_id, auth_profile_path: wizard.profile.trim()};
  const rule = {...(wizard.rule || {rule_id: "rule_" + crypto.randomUUID(), status: "ENABLED", dispatch_mode: "PARALLEL"}),
    ...wizard.filters, customer_id: customer.customer_id, source_id: source.source_id, targets: [binding],
    allow_image: binding.sender_type !== WEBHOOK && wizard.images, mark_edit_fallback: wizard.markEditFallback};
  if (wizard.name.trim()) rule.rule_name = wizard.name.trim();
  else delete rule.rule_name;
  if (!isEnabled(source) || !isEnabled(customer)) rule.status = "DISABLED";
  if (!chat.source) draft.sources.push(source);
  if (wizard.rule) draft.rules.splice(draft.rules.indexOf(wizard.rule), 1, rule);
  else draft.rules.push(rule);
  if (added) chatPicker.bindings.push(added);
  if (webhook) chatPicker.webhooks.set(webhook.target_id, webhook);
  byId("cold-wizard").close();
  coldChanged();
}

function advanceWizard() {
  if (!coldEditable() || !chatPicker.wizard) return;
  const wizard = chatPicker.wizard;
  try {
    if (wizard.step === 0 && !wizard.customer) throw new Error("请选择归属客户。");
    if (wizard.step === 1 && !wizard.selected) throw new Error("请从列表中选择一个源会话。");
    if (wizard.step > 0 && wizardConflict(wizard)) throw new Error(sameChatMessage);
    if (wizard.step === 2) resolveWizardTarget(wizard.target);
    if (wizard.step === 3) {
      finishWizard(wizard);
      return;
    }
    wizard.step += 1;
    renderWizard();
    byId("wizard-fields").querySelector("input, select, button")?.focus();
  } catch (error) {
    wizardError(error.message);
  }
}

async function refreshColdGate() {
  if (configState.model?.mode !== "cold" || configState.busy || chatPicker.loading || chatPicker.checking || profilePicker.login) return;
  const model = configState.model;
  let current;
  chatPicker.checking = true;
  try {
    current = await configRequest("/api/config", undefined, undefined, 5000);
  } catch {
    current = {cold_locked: true, rules: {editable: false}, token: model.token};
  } finally {
    chatPicker.checking = false;
  }
  if (model !== configState.model || configState.busy || chatPicker.loading) return;
  if (current.token !== model.token) current = {cold_locked: true, rules: {editable: false}};
  if (!configState.dirty.size && !chatPicker.wizard && current.deployment &&
      ["rules", "deployment", "env"].some(name => model[name].revision !== current[name].revision)) {
    keepConfig(current, true);
    void refresh();
    return;
  }
  if (model.cold_locked !== current.cold_locked || model.rules.editable !== current.rules.editable) {
    model.cold_locked = current.cold_locked;
    model.rules.editable = current.rules.editable;
    model.deployment.editable = current.deployment?.editable ?? false;
    model.env.editable = current.env?.editable ?? false;
    renderConfig();
    if (chatPicker.wizard && !model.cold_locked) wizardError();
    updateWizardControls();
  }
}


function markBusy(button, busy) {
  button.classList.toggle("is-loading", busy);
  if (busy) button.setAttribute("aria-busy", "true");
  else button.removeAttribute("aria-busy");
}

function configButton(label, className, click) {
  const button = element("button", label, className);
  button.type = "button";
  button.disabled = configState.busy;
  button.addEventListener("click", click);
  return button;
}

function configField([name, caption, type = "text", fallback = ""], row, hidden, edit, onChange, path = name) {
  const container = element("label", undefined, type === "check" ? "config-field config-check" : "config-field");
  const value = row[name] ?? fallback;
  const generated = type === "text" && internalKey.test(value) &&
    (name.endsWith("_id") || name.endsWith("_ID") || name === "$id" || name === "value");
  const control = element(Array.isArray(type) ? "select" : type === "list" ? "textarea" : "input");
  control.dataset.path = path;
  if (Array.isArray(type)) {
    for (const option of type) {
      const entry = element("option", optionNames[option] || option || "请选择");
      entry.value = option;
      control.append(entry);
    }
  } else if (type === "check") {
    control.type = "checkbox";
    control.checked = row[name] ?? fallback;
  } else if (type !== "list") {
    control.type = type === "secret" || hidden ? "password" : "text";
    if (control.type === "password") control.autocomplete = "new-password";
    if (type === "number") control.inputMode = "numeric";
  }
  control.disabled = configState.busy || !edit;
  if (type !== "check") {
    if (generated) {
      control.readOnly = true;
      control.title = "系统自动关联";
      control.value = displayText(value);
    } else {
      control.value = type === "list" ? (value || []).join("\n") : value;
    }
  }
  if (type === "list") control.placeholder = "每行一项";
  if (hidden) control.placeholder = "已配置，留空保持不变";
  if (configState.invalid === path) control.setAttribute("aria-invalid", "true");
  control.addEventListener("input", () => {
    if (generated) return;
    if (type === "check") row[name] = control.checked;
    else if (type === "number") {
      const text = control.value.trim();
      // Keep non-numeric text so the precheck can name the field instead of silently using a default.
      row[name] = /^\d+$/.test(text) ? Number(text) : control.value;
    } else if (type === "list") row[name] = control.value.replace(/\r\n?/g, "\n").split("\n").filter(line => line.length);
    else row[name] = control.value;
    if (control.getAttribute("aria-invalid")) {
      control.removeAttribute("aria-invalid");
      configState.invalid = null;
    }
    if (onChange) onChange(row[name]);
    draftChanged(path);
  });
  container.append(element("span", caption), control);
  return container;
}

function configLayout(fields, row, hidden = {}, edit = true, base = "") {
  const grid = element("div", undefined, "config-grid");
  for (let field of fields) {
    const [name, caption] = field;
    if (base.startsWith("rules.") && ["customer_id", "source_id"].includes(name)) {
      const records = configState.drafts.rules[name === "source_id" ? "sources" : "customers"] || [];
      const choices = [...new Set(["", ...records.map(item => item[name]), row[name]].filter(value => typeof value === "string"))];
      field = [name, caption, choices];
    }
    grid.append(configField(field, row, hidden[name], edit, undefined, base + "." + name));
  }
  return grid;
}

function newConfigRecord(fields) {
  return Object.fromEntries(fields.map(([key, , , fallback = ""]) => [key, structuredClone(fallback)]));
}

function removeRecordButton(title, rows, index, base, label) {
  return configButton("删除" + title, "config-delete", () => {
    if (!window.confirm("从草稿删除" + title + "「" + label + "」？保存后写入文件。")) return;
    rows.splice(index, 1);
    draftChanged(base);
    renderConfig();
  });
}

function configRows(title, rows, fields, protectedFields, base) {
  const section = element("section", undefined, "config-group");
  const head = element("div", undefined, "config-group-title");
  head.append(element("h3", title), configButton("添加" + title, "config-add", () => {
    rows.push(newConfigRecord(fields));
    draftChanged(base);
    renderConfig();
    focusField(base + "." + (rows.length - 1) + "." + fields[0][0]);
  }));
  section.append(head);
  if (!rows.length) section.append(element("p", "暂无" + title, "pane-sub"));
  rows.forEach((row, index) => {
    const item = element("div", undefined, "config-record");
    const heading = element("div", undefined, "config-record-head");
    const label = displayText(row.$id || row.target_id || row.source_id || row.customer_id || ("新" + title));
    heading.append(element("strong", label), removeRecordButton(title, rows, index, base, label));
    item.append(heading, configLayout(fields, row, protectedFields(row), true, base + "." + index));
    section.append(item);
  });
  return section;
}

function protectionMap(tab, section) {
  const protection = new Map();
  const sourceRows = tab === "deployment" ? section.data.webhooks : section.data.sources;
  for (const [index, row] of (sourceRows || []).entries()) {
    const key = tab === "deployment" ? JSON.stringify([row.target_id, row.sender_account_id || ""]) : row.source_id;
    const info = section.protected?.[index];
    if (!info) continue;
    protection.set(key, tab === "deployment"
      ? {webhook_url: info.webhook_url.is_set, secret: info.secret.is_set} : {target_endpoint: info.is_set});
  }
  return protection;
}

function protectedFor(tab, key, row, protection) {
  return key === "webhooks" ? protection.get(JSON.stringify([row.target_id, row.sender_account_id || ""])) || {}
    : key === "sources" ? protection.get(row.source_id) || {} : {};
}

function disclosure(title, className) {
  const details = element("details", undefined, className);
  details.append(element("summary", title));
  return details;
}

function ruleList(draft, section) {
  const list = element("div");
  const tools = element("div", undefined, "rule-tools");
  const search = element("input");
  search.type = "search";
  search.placeholder = "搜索规则、源群、目标群或关键词";
  search.setAttribute("aria-label", "搜索转发规则");
  search.value = configState.filter;
  const fields = ruleGroups.find(([key]) => key === "rules")[3].filter(([key]) => !singleInstance() || key !== "customer_id");
  const rows = draft.rules ||= [];
  tools.append(search, configButton("新增规则", "action-btn primary-btn", () => {
    const row = newConfigRecord(fields);
    row.customer_id = configState.model.single_customer ?? draft.customers?.[0]?.customer_id ?? "";
    row.source_id = draft.sources?.[0]?.source_id || "";
    row.targets = [newConfigRecord(targetFields)];
    rows.push(row);
    configState.openRows.add(row);
    configState.filter = "";
    draftChanged();
    renderConfig();
    focusField("rules." + (rows.length - 1) + ".rule_id");
  }));
  list.append(tools);
  const records = rows.map((row, index) => {
    const base = "rules." + index;
    const item = disclosure("", "rule-item");
    const summary = element("span", undefined, "rule-summary");
    item.firstChild.append(summary);
    const update = () => {
      const customer = draft.customers?.find(person => person.customer_id === row.customer_id);
      const source = draft.sources?.find(entry => entry.source_id === row.source_id);
      const {title, route} = ruleLabels(row, source);
      const identity = element("span");
      const accounts = routeAccounts(row, source);
      identity.append(element("strong", title), element("small",
        [singleInstance() ? "" : customer?.customer_name || row.customer_id || "未选客户", accounts, row.rule_id].filter(Boolean).join(" · "), "rule-meta"));
      const filters = [row.include_keywords?.length && "包含 " + row.include_keywords.join("、"),
        row.exclude_keywords?.length && "排除 " + row.exclude_keywords.join("、")].filter(Boolean).join(" · ");
      summary.replaceChildren(identity, element("span", route), element("span", filters || "不限关键词", "rule-meta"),
        row.status === "DISABLED" ? pill("停用", "neutral") : pill("启用", "good"));
    };
    update();
    const body = element("div", undefined, "detail-body");
    const conflict = element("p", sameChatMessage, "field-help");
    conflict.setAttribute("role", "status");
    const updateChoices = () => {
      const groups = row.targets.map(targetGroup);
      const sources = draft.sources || [];
      const source = sourceGroup(sources.find(candidate => candidate.source_id === row.source_id));
      conflict.hidden = !groups.some(group => sameChat(source, group));
      const sourceSelect = body.querySelector('[data-path="' + base + '.source_id"]');
      if (!sourceSelect) return;
      const options = new Map(sources.map(candidate => [candidate.source_id, sourceGroup(candidate)]));
      for (const option of sourceSelect.options) {
        option.disabled = groups.some(group => sameChat(options.get(option.value), group));
      }
      row.targets.forEach((target, targetIndex) => {
        const suggestions = body.querySelector("#route-targets-" + index + "-" + targetIndex);
        if (!suggestions) return;
        const bindings = deployment().target_conversations?.filter(binding => binding.sender_type === target.sender_type) || [];
        const aliases = new Set(bindings.map(binding => binding.target_id));
        if (target.sender_type === REAL_ACCOUNT) {
          for (const binding of realBindings()) {
            if (binding.sender_account_id === target.sender_account_id) aliases.add(binding.target_id);
          }
        }
        suggestions.replaceChildren(...[...aliases].flatMap(alias => {
          const group = targetGroup({...target, target_id: alias, target_name: ""});
          return internalKey.test(alias) || sameChat(source, group) ? [] : [new Option(group.name || alias, alias)];
        }));
      });
    };
    const showFields = () => {
      if (body.childElementCount) return;
      const basic = ["rule_id", "rule_name", "customer_id", "source_id", "status"];
      const keywords = ["include_keywords", "exclude_keywords"];
      const layout = names => configLayout(fields.filter(([name]) => names.includes(name)), row, {}, true, base);
      const extra = disclosure("发言人、图片与投递节奏", "filter-fields");
      extra.append(configLayout(fields.filter(([name]) => !basic.includes(name) && !keywords.includes(name)), row, {}, true, base));
      const targets = configRows("投递目标", row.targets ||= [], targetFields, () => ({}), base + ".targets");
      targets.className = "config-targets";
      targets.querySelector(".config-add").dataset.path = base + ".targets";
      row.targets.forEach((_, targetIndex) => {
        const input = targets.querySelector('[data-path="' + base + '.targets.' + targetIndex + '.target_id"]');
        const suggestions = element("datalist");
        suggestions.id = "route-targets-" + index + "-" + targetIndex;
        input.setAttribute("list", suggestions.id);
        targets.append(suggestions);
      });
      const remove = configButton("删除规则", "config-delete", () => {
        if (!window.confirm("从草稿删除规则「" + (displayText(row.rule_id) || "新规则") + "」？保存后写入文件。")) return;
        rows.splice(index, 1);
        draftChanged();
        renderConfig();
      });
      body.append(conflict, layout(basic), targets, layout(keywords), extra, remove);
    };
    item.open = configState.openRows.has(row);
    if (item.open) showFields();
    item.append(body);
    item.addEventListener("input", () => { update(); updateChoices(); });
    item.addEventListener("toggle", () => {
      if (!item.isConnected) return;
      if (item.open) {
        configState.openRows.add(row);
        showFields();
        updateChoices();
      } else {
        configState.openRows.delete(row);
      }
    });
    list.append(item);
    updateChoices();
    return {item, update};
  });
  const empty = element("p", undefined, "empty");
  list.append(empty);
  const filter = () => {
    configState.filter = search.value;
    const query = search.value.trim().toLocaleLowerCase();
    let count = 0;
    for (const {item} of records) {
      item.hidden = !item.firstChild.textContent.toLocaleLowerCase().includes(query);
      if (!item.hidden) count++;
    }
    empty.hidden = count > 0;
    empty.textContent = rows.length ? "没有匹配的规则，可更换搜索条件。" : "暂无转发规则。请先配置采集源。";
    byId("editor-count").textContent = query ? count + " / " + rows.length + " 条" : rows.length + " 条";
  };
  search.addEventListener("input", filter);
  filter();

  const entities = disclosure(singleInstance() ? "采集源" : "客户与采集源", "entity-group");
  entities.open = configState.entitiesOpen;
  entities.addEventListener("change", () => {
    // Refresh derived labels and choices without replacing the field being edited.
    for (const [index, {item, update}] of records.entries()) {
      for (const name of ["customer_id", "source_id"]) {
        const select = item.querySelector('[data-path="rules.' + index + '.' + name + '"]');
        if (!select) continue;
        const value = rows[index][name] || "";
        const choices = (name === "source_id" ? draft.sources : draft.customers).map(row => row[name]);
        select.replaceChildren(...[...new Set(["", ...choices, value])].map(id => new Option(displayText(id) || "请选择", id)));
        select.value = value;
      }
      update();
    }
    filter();
  });
  entities.addEventListener("toggle", () => {
    if (entities.isConnected) configState.entitiesOpen = entities.open;
  });
  const protection = protectionMap("rules", section);
  for (const [key, title, , groupFields] of ruleGroups.filter(([key]) => key !== "rules" && (!singleInstance() || key !== "customers"))) {
    entities.append(configRows(title, draft[key] ||= [], groupFields, row => protectedFor("rules", key, row, protection), key));
  }
  list.append(entities);
  return list;
}

const fieldNames = {
  ADMIN_FEISHU_WEBHOOK_URL: "飞书告警机器人 Webhook", ADMIN_SMTP_HOST: "SMTP 服务器",
  ADMIN_SMTP_PORT: "端口", ADMIN_SMTP_TLS_MODE: "加密方式（implicit / starttls）",
  ADMIN_SMTP_USERNAME: "登录账号", ADMIN_SMTP_PASSWORD: "密码或授权码",
  ADMIN_EMAIL_FROM: "发件邮箱", ADMIN_EMAIL_TO: "收件邮箱",
  FEISHU_MEMORY_LIMIT_BYTES: "浏览器内存阈值（字节）", FEISHU_APP_ID: "应用 ID",
  FEISHU_APP_SECRET: "应用密钥", FEISHU_RECEIPT_HMAC_KEY: "回执签名密钥",
  FEISHU_WEB_HOME_URL: "飞书消息页备用入口", FEISHU_SENDER_ACCOUNT_ID: "默认发送账号",
  FEISHU_DELIVERY_TARGET_ID: "默认投递目标", FEISHU_DELIVERY_WEBHOOK_URL: "默认投递 Webhook",
  FWD_LOG_PATH: "日志路径", FWD_MEDIA_ROOT: "媒体目录", FWD_DEPLOYMENT: "部署文件", FWD_DB_PATH: "数据库路径",
};

function renderEnvironment(section) {
  const draft = configState.drafts.env;
  const groups = new Map();
  for (const [name, field] of Object.entries(section.fields)) {
    const admin = name.startsWith("ADMIN_");
    const title = !admin ? "应用凭据与运行参数" : name === "ADMIN_FEISHU_WEBHOOK_URL" ? "飞书机器人" : "SMTP 邮件告警";
    if (!groups.has(title)) {
      const group = element("section", undefined, "config-group");
      const grid = element("div", undefined, "config-grid");
      group.append(element("h4", title), grid);
      byId(admin ? "notifications" : "runtime-fields").append(group);
      groups.set(title, grid);
    }
    const row = {[name]: draft[name] ?? (field.secret ? "" : field.value)};
    const label = configField([name, fieldNames[name] || name, field.secret ? "secret" : "text"], row,
      field.secret && field.is_set, field.editable, value => { draft[name] = value; }, "env." + name);
    label.title = name;
    groups.get(title).append(label);
  }
  byId("runtime-fields").prepend(element("p",
    "已配置的密钥留空保留原值。回执签名密钥尚未设置时自动生成。", "field-help"));
}

function renderDeployment(section) {
  const draft = configState.drafts.deployment;
  const protection = protectionMap("deployment", section);
  const parent = byId("deployment-fields");
  const home = element("div", undefined, "config-group");
  home.append(configField(["feishu_home_url", "飞书消息页入口（可选）"], draft, false, true, undefined, "feishu_home_url"));
  parent.append(home);
  for (const [key, label, , fields] of deploymentGroups) {
    const rows = draft[key] ||= [];
    const group = configRows(label, rows, fields, row => protectedFor("deployment", key, row, protection), key);
    if (key === "real_accounts") {
      const accounts = element("section", undefined, "config-group");
      accounts.append(element("h3", "真人发送账号"));
      if (!rows.length) accounts.append(element("p", "暂无真人发送账号", "pane-sub"));
      rows.forEach((account, index) => {
        const summary = element("div", undefined, "config-record-head");
        const name = account.$id ? visibleAccount(account.$id) : "新账号";
        summary.append(element("strong", name), removeRecordButton(label, rows, index, key, name));
        accounts.append(summary);
      });
      byId("channels").append(accounts);
    }
    (key === "webhooks" ? byId("channels") : parent).append(group);
  }
}

function renderConfig() {
  renderCold();
  configButtons();
  const advanced = !byId("engineering").hidden;
  const model = configState.model;
  byId("settings").hidden = !advanced;
  byId("settings-status").hidden = !advanced;
  byId("editor-count").hidden = advanced;
  byId("editor-count").textContent = "";
  byId("advanced-rules").hidden = !advanced;
  byId("rule-panel").hidden = advanced && model?.mode === "cold";
  (advanced ? byId("management") : byId("main-rules")).append(byId("rule-panel"));
  const parent = byId("config-fields");
  const section = model?.rules;
  const fallback = configState.busy ? "读取配置中…" : "可重新读取配置。";
  parent.replaceChildren(section?.editable ? ruleList(configState.drafts.rules, section)
    : element("p", section ? section.error || "该配置由命令行管理。" : fallback, "empty"));
  for (const [name, common, technical, build] of [
    ["env", "notifications", "runtime-fields", renderEnvironment],
    ["deployment", "channels", "deployment-fields", renderDeployment],
  ]) {
    const data = model?.[name];
    for (const id of [common, technical]) {
      byId(id).replaceChildren();
      if (!data?.editable) byId(id).append(element("p", data ? data.error || "该配置由命令行管理。" : fallback, "empty"));
    }
    if (advanced && data?.editable) build(data);
  }
}

function isBlank(value) {
  return value === undefined || value === null || String(value).trim() === "";
}

function webUrl(value, secure = false) {
  if (/\s/.test(value)) return false;
  try {
    const url = new URL(value);
    const allowed = secure ? ["https:"] : ["http:", "https:"];
    return allowed.includes(url.protocol) && Boolean(url.hostname) && !url.username;
  } catch {
    return false;
  }
}

function messengerUrl(value) {
  return webUrl(value) && new URL(value).pathname === "/next/messenger/";
}

function windowValid(value) {
  const match = windowPattern.exec(value);
  return Boolean(match) && match[3] < match[6];
}

const secretEnvFields = new Set([
  "FEISHU_APP_SECRET",
  "FEISHU_DELIVERY_WEBHOOK_URL",
  "FEISHU_RECEIPT_HMAC_KEY",
  "ADMIN_FEISHU_WEBHOOK_URL",
  "ADMIN_SMTP_USERNAME",
  "ADMIN_SMTP_PASSWORD",
]);

function checkRecordField(tab, group, name, value, row, hidden) {
  if (tab === "deployment") {
    if (name === "webhook_url") {
      if (isBlank(value)) return hidden.webhook_url ? "" : "不能为空";
      return webUrl(value) ? "" : "必须是 HTTP 或 HTTPS 协议、包含主机名的完整地址";
    }
    if (name === "secret") {
      return value !== "" && value !== null && value !== undefined && !String(value).trim()
        ? "签名密钥不能是纯空白（不修改请留空）" : "";
    }
    if (name === "sender_account_id") {
      if (group === "webhooks" && (value ?? "") === "") return "";
      return isBlank(value) || /\s/.test(value) ? "不能为空，且不能包含空白" : "";
    }
    if (name === "expected_account_id" || (group === "conversations" && name === "conversation_id")) {
      return /^\d{19}$/.test(String(value ?? "")) ? "" : "必须是 19 位数字的飞书原生 ID";
    }
    if (identityFields.has(name)) return isBlank(value) || /\s/.test(value) ? "不能为空，且不能包含空白" : "";
    if (name === "user_data_dir") return isBlank(value) ? "不能为空" : "";
    if (name === "url") return isBlank(value) ? "不能为空" : messengerUrl(value) ? "" : "必须是飞书 /next/messenger/ 消息页地址";
    return "";
  }
  if (name === "target_endpoint") {
    if (isBlank(value)) return hidden.target_endpoint ? "" : "不能为空";
    return /\s/.test(String(value)) ? "不能包含空白" : "";
  }
  if (name === "sender_account_id") {
    return value && /\s/.test(String(value)) ? "不能包含空白" : "";
  }
  if (name === "auth_profile_path") {
    return value !== undefined && value !== "" && !String(value).trim() ? "不能是纯空白" : "";
  }
  if (name === "own_account_ids" && Array.isArray(value)) {
    const line = value.findIndex(item => isBlank(item) || /\s/.test(item));
    return line >= 0 ? "第 " + (line + 1) + " 行不能为空或包含空白" : "";
  }
  if (requiredRuleFields.has(name)) {
    if (name === "customer_name") return isBlank(value) ? "不能为空" : "";
    return isBlank(value) || /\s/.test(String(value)) ? "不能为空，且不能包含空白" : "";
  }
  if (name in numberLimits) {
    if (value === undefined) return "";
    if (typeof value !== "number" || !Number.isInteger(value)) return "必须填写整数";
    return value < numberLimits[name] ? "必须是不小于 " + numberLimits[name] + " 的整数" : "";
  }
  if (name === "active_window") return value === undefined || windowValid(String(value)) ? "" : "格式应为「MON-FRI 08:00-23:00」，开始时间须早于结束时间";
  if (Array.isArray(value)) {
    const line = value.findIndex(item => !item.trim());
    return line >= 0 ? "第 " + (line + 1) + " 行不能是纯空白" : "";
  }
  return "";
}

function checkEnvField(name, value) {
  if (value === "") return "";
  if (/[\u0000-\u001f\u007f]/.test(value)) return "必须是单行文本";
  if (secretEnvFields.has(name) && !value.trim()) return "不能是纯空白（不修改请留空）";
  if (envIntegers[name]) {
    const [low, high, reason] = envIntegers[name];
    return /^\d+$/.test(value) && Number(value) >= low && Number(value) <= high ? "" : reason;
  }
  if (name === "ADMIN_SMTP_TLS_MODE") return ["implicit", "starttls"].includes(value) ? "" : "只能是 implicit、starttls 或留空";
  if (name === "FEISHU_RECEIPT_HMAC_KEY") return new TextEncoder().encode(value).length >= 32 ? "" : "至少需要 32 字节";
  if (name === "FEISHU_WEB_HOME_URL") return messengerUrl(value) ? "" : "必须是飞书 /next/messenger/ 消息页地址";
  if (name.endsWith("_WEBHOOK_URL")) return webUrl(value, true) ? "" : "必须是 HTTPS 协议、包含主机名的完整地址";
  if (name === "ADMIN_EMAIL_FROM" || name === "ADMIN_EMAIL_TO") {
    return /^[^@\s<>]+@[^@\s<>.]+(\.[^@\s<>.]+)+$/.test(value) ? "" : "必须是合法邮箱地址（如 ops@example.com）";
  }
  if (name === "ADMIN_SMTP_HOST") {
    const ip = value.includes(":") || /^[\d.]+$/.test(value);
    const valid = ip ? /^[0-9A-Fa-f:.[\]]+$/.test(value) && (value.includes(":") || /^(\d{1,3}\.){3}\d{1,3}$/.test(value))
      : hostPattern.test(value) && value.length <= 253;
    return valid ? "" : "必须是合法主机名、IPv4 或 IPv6 地址";
  }
  if (["FEISHU_APP_ID", "FEISHU_SENDER_ACCOUNT_ID", "FEISHU_DELIVERY_TARGET_ID"].includes(name)) {
    return /^[A-Za-z0-9_-]+$/.test(value) ? "" : "只能包含字母、数字、下划线和连字符";
  }
  if (name === "FWD_MEDIA_ROOT" || name === "FWD_LOG_PATH") {
    return value.trim() && value === value.trim() ? "" : "路径不能是纯空白，也不能有首尾空格";
  }
  return "";
}

function precheck(tab) {
  const draft = configState.drafts[tab];
  if (tab === "env") {
    for (const [name, value] of Object.entries(draft)) {
      const reason = typeof value === "string" ? checkEnvField(name, value) : "";
      if (reason) return {path: "env." + name, message: name + "：" + reason};
    }
    return null;
  }
  const section = configState.model[tab];
  if (tab === "deployment" && !isBlank(draft.feishu_home_url) && !messengerUrl(draft.feishu_home_url)) {
    return {path: "feishu_home_url", message: "飞书消息页入口：必须是飞书 /next/messenger/ 消息页地址"};
  }
  const protection = protectionMap(tab, section);
  const visit = (key, label, fields, rows, base, prefix) => {
    for (const [index, row] of rows.entries()) {
      const place = prefix + label + " 第 " + (index + 1) + " 项";
      const hidden = protectedFor(tab, key, row, protection);
      for (const [name, caption] of fields) {
        const reason = checkRecordField(tab, key, name, row[name], row, hidden);
        if (reason) return {path: base + "." + index + "." + name, message: place + " · " + caption + "：" + reason};
      }
      if (key === "rules") {
        if (!(row.targets || []).length) return {path: base + "." + index + ".targets", message: place + "：至少需要一个投递目标"};
        const found = visit("targets", "投递目标", targetFields, row.targets, base + "." + index + ".targets", place + " · ");
        if (found) return found;
        const source = sourceGroup(draft.sources?.find(candidate => candidate.source_id === row.source_id));
        const conflict = row.targets.findIndex(target => sameChat(source, targetGroup(target)));
        if (conflict !== -1) return {path: base + "." + index + ".targets." + conflict + ".target_id",
          message: place + "：" + sameChatMessage};
      }
    }
    return null;
  };
  for (const [key, label, , fields] of tab === "deployment" ? deploymentGroups : ruleGroups) {
    const found = visit(key, label, fields, draft[key] || [], key, "");
    if (found) return found;
  }
  return null;
}

function focusField(path, invalid = false) {
  const match = /^rules\.(\d+)\./.exec(path);
  if (match) {
    const row = configState.drafts.rules.rules[Number(match[1])];
    if (row && (!configState.openRows.has(row) || configState.filter)) {
      configState.openRows.add(row);
      configState.filter = "";
      renderConfig();
    }
  }
  const control = [...document.querySelectorAll("#editor [data-path]")].find(item => item.dataset.path === path);
  if (!control) return;
  for (let parent = control.parentElement; parent; parent = parent.parentElement) {
    if (parent.tagName === "DETAILS") parent.open = true;
  }
  if (invalid) control.setAttribute("aria-invalid", "true");
  control.focus();
}

function highlightInvalid(path) {
  configState.invalid = path || null;
  if (path) focusField(path, true);
}

function configData(name) {
  const draft = structuredClone(configState.drafts[name]);
  if (name === "rules") {
    for (const source of draft.sources) {
      const label = chatNames.get(sourceChatId(source));
      if (!source.source_name && label) source.source_name = label;
    }
    for (const rule of draft.rules) {
      if (inColdMode() && webhookOnly(rule)) rule.allow_image = false;
      for (const target of rule.targets) {
        const label = chatNames.get(targetChatId(target));
        if (!target.target_name && label) target.target_name = label;
      }
    }
  }
  if (name !== "deployment") return draft;
  if (draft.feishu_home_url === "") draft.feishu_home_url = null;
  for (const [key, , keyed] of deploymentGroups) {
    if (!keyed) continue;
    const entries = draft[key].map(({$id, ...row}) => {
      if (!$id.trim()) throw new Error("映射别名不能为空。");
      return [$id, key === "source_conversations" ? row.value : row];
    });
    if (new Set(entries.map(([key]) => key)).size !== entries.length) throw new Error("映射中有重复别名。");
    draft[key] = Object.fromEntries(entries);
  }
  return draft;
}

async function readConfig(reset = false) {
  if (configState.busy || chatPicker.loading) return;
  if (reset && configState.dirty.size && !window.confirm("重新读取会丢弃未保存的编辑。继续吗？")) return;
  configState.busy = true;
  configState.pending = "reload";
  renderConfig();
  configError();
  try {
    const snapshot = await configRequest("/api/config");
    if (reset) {
      configState.dirty.clear();
      configState.appliedAt = "";
      configState.invalid = null;
      chatPicker.bindings = [];
      chatPicker.webhooks.clear();
    }
    keepConfig(snapshot, reset);
    if (inColdMode()) {
      await refreshProfiles(snapshot.token);
      if (latestSnapshot) render(latestSnapshot);
    }
    if (reset) {
      configToast("已重新读取磁盘配置。");
      if (inColdMode()) void refresh();
    }
  } catch (error) {
    failConfig(error);
  } finally {
    configState.busy = false;
    configState.pending = null;
    renderConfig();
  }
}

async function waitForRestart(token) {
  const deadline = Date.now() + 60000;
  while (Date.now() < deadline) {
    await new Promise(resolve => setTimeout(resolve, 1000));
    let current;
    try { current = await configRequest("/api/config", undefined, undefined, 1500); } catch { continue; }
    if (current.token !== token) return current;
    if (current.restart_error) throw new Error(current.restart_error);
  }
  throw new Error("等待重启超时。请检查守护进程状态。");
}

function activeLineCount(data) {
  const customers = new Set(data.customers.filter(isEnabled).map(row => row.customer_id));
  const sources = new Set(data.sources.filter(isEnabled).map(row => row.source_id));
  return data.rules.filter(rule => isEnabled(rule) && customers.has(rule.customer_id) &&
    sources.has(rule.source_id)).length;
}

async function changeConfig(action, lineSave = false, tab = "rules") {
  if (configState.busy || !configState.model) return;
  const {model} = configState;
  const hot = lineSave && model.mode === "companion";
  if (lineSave && !canSaveCold()) return;
  const restarting = action === "restart" || action === "save-restart";
  const saving = action === "save" || action === "save-restart";
  if (restarting && !window.confirm(action === "save-restart"
    ? "保存当前规则并重启服务，使配置生效？" : "使用已保存的配置重启服务？")) return;
  configError();
  if (hot) byId("config-toast").hidden = true;
  const reportFailure = (message, title) => {
    configError(message, title);
    if (hot) configToast(title + " · " + message, "error");
  };
  let payload;
  if (saving) {
    const problem = precheck(tab);
    if (problem) {
      reportFailure(problem.message, "表单预检未通过，尚未提交");
      highlightInvalid(problem.path);
      return;
    }
    try {
      payload = configData(tab);
    } catch (error) {
      reportFailure(error.message, "表单预检未通过，尚未提交");
      return;
    }
  }
  configState.invalid = null;
  configState.busy = true;
  configState.pending = lineSave ? "line-save" : tab === "rules" ? action : "save-" + tab;
  renderConfig();
  const revisions = Object.fromEntries(["deployment", "rules", "env"].map(name => [name, model[name].revision]));
  let saved = false;
  try {
    if (lineSave) {
      const targets = payload.rules.flatMap(rule => rule.targets);
      const bindings = chatPicker.bindings.filter(binding => targets.some(target =>
        target.sender_type === "FEISHU_REAL_ACCOUNT" && target.target_id === binding.target_id &&
        target.sender_account_id === binding.sender_account_id));
      const webhookAliases = new Set(targets.filter(target =>
        target.sender_type === WEBHOOK && !target.sender_account_id).map(target => target.target_id));
      const webhooks = [...chatPicker.webhooks.values()].filter(hook => webhookAliases.has(hook.target_id))
        .map(hook => ({...hook, conversation_id: hook.conversation_id || webhookConversation(hook.target_id)}));
      const active = hot ? activeLineCount(payload) : 0;
      const result = await configRequest("/api/config/save-apply", {data: payload, revisions, bindings, webhooks}, model.token, 90000);
      if (!result.saved || !result.applied) throw new Error("未收到生效确认，请重新读取配置核对。");
      saved = true;
      if (hot) configState.appliedAt = new Date().toTimeString().slice(0, 8);
      configState.dirty.delete("rules");
      chatPicker.bindings = [];
      chatPicker.webhooks.clear();
      byId("cold-version").textContent = "配置版本 " + result.version;
      keepConfig(await configRequest("/api/config"));
      await refreshProfiles(configState.model.token);
      await refresh();
      const summary = hot ? "保存并热重载成功 · 已生效 " + active + " 条转发线路" : "已保存并生效";
      configToast(summary + " · 规则库版本 " + result.version);
      return;
    }
    if (saving) {
      const result = await configRequest("/api/config/" + tab, {revision: revisions[tab], data: payload}, model.token);
      saved = true;
      revisions[tab] = result.revision;
      model[tab].revision = result.revision;
      configState.dirty.delete(tab);
      if (tab === "rules") configState.appliedAt = "";
      if (!restarting) {
        keepConfig(await configRequest("/api/config"));
        configToast(tab === "rules" ? "规则已保存到文件。点击「应用规则」即可生效。" : "配置已保存到文件，重启服务后生效。");
      }
    }
    if (action === "apply") {
      const data = await configRequest("/api/config/apply", {revisions}, model.token);
      configToast("规则已应用，运行库版本 " + data.version);
      await refresh();
    }
    if (restarting) {
      await configRequest("/api/control/restart", {revisions}, model.token);
      keepConfig(await waitForRestart(model.token), true);
      configToast("服务已恢复，已加载保存的配置。");
      await refresh();
    }
  } catch (error) {
    if (saved) {
      reportFailure(error.message, hot ? "已热重载，页面回读失败，请重新读取配置" :
        restarting ? "规则已保存，重启未完成" : "文件已保存，请重新读取配置");
    } else {
      if (hot) reportFailure(error.message, "保存并热重载失败");
      else failConfig(error);
      if (lineSave && error.code === "engine_running") {
        model.cold_locked = true;
        model.rules.editable = false;
      }
    }
  } finally {
    configState.busy = false;
    configState.pending = null;
    renderConfig();
  }
}

for (const button of document.querySelectorAll("[data-save]")) {
  button.addEventListener("click", () => changeConfig("save", false, button.dataset.save));
}
byId("maintenance").addEventListener("toggle", () => {
  if (inColdMode()) updateColdControls();
});
byId("config-reload").addEventListener("click", () => readConfig(true));
byId("config-save").addEventListener("click", () => changeConfig("save"));
byId("config-apply").addEventListener("click", () => changeConfig("apply"));
byId("config-restart").addEventListener("click", () => changeConfig("restart"));

byId("save-restart").addEventListener("click", () => changeConfig("save-restart"));
byId("cold-new").addEventListener("click", () => openWizard());
byId("cold-save").addEventListener("click", () => changeConfig("save", true));
byId("cold-advanced").addEventListener("toggle", () => {
  if (inColdMode()) updateColdControls();
});
byId("cold-login").addEventListener("click", () => openProfileLogin());
byId("customer-new").addEventListener("click", () => {
  byId("customer-name").value = "";
  byId("customer-dialog").showModal();
});
byId("customer-cancel").addEventListener("click", () => byId("customer-dialog").close());
byId("customer-dialog").querySelector("form").addEventListener("submit", event => {
  event.preventDefault();
  const customer_name = byId("customer-name").value.trim();
  if (!coldEditable() || !customer_name) return;
  coldDraft().customers.push({customer_name, customer_id: "customer_" + crypto.randomUUID().replaceAll("-", ""), status: "ENABLED"});
  byId("customer-dialog").close();
  coldChanged();
  configToast("已添加客户草稿。保存后可为该客户扫码绑定飞书账号。");
});
byId("profile-login-start").addEventListener("click", startProfileLogin);
byId("profile-login-customer").addEventListener("change", profileLoginControls);
byId("profile-login-customer-name").addEventListener("input", profileLoginControls);
byId("profile-login-close").addEventListener("click", () => byId("profile-login").close());
byId("profile-login").addEventListener("close", () => {
  clearInterval(profilePicker.login?.timer);
  cancelProfileJob(profilePicker.login);
  profilePicker.login = null;
  showProfileLogin("", "");
  void refreshColdGate();
});
byId("wizard-close").addEventListener("click", () => byId("cold-wizard").close());
byId("cold-wizard").addEventListener("close", () => {
  if (!byId("cold-wizard").open) chatPicker.wizard = null;
});
byId("wizard-next").addEventListener("click", advanceWizard);
byId("wizard-back").addEventListener("click", () => {
  if (!coldEditable() || !chatPicker.wizard) return;
  chatPicker.wizard.step -= 1;
  renderWizard();
});

const recordTabs = [...document.querySelectorAll(".record-tabs button")];
function selectRecord(id) {
  for (const tab of recordTabs) {
    const active = tab.getAttribute("aria-controls") === id;
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
    byId(tab.getAttribute("aria-controls")).hidden = !active;
  }
}
recordTabs.forEach((tab, index) => {
  tab.addEventListener("click", () => selectRecord(tab.getAttribute("aria-controls")));
  tab.addEventListener("keydown", event => {
    const next = {ArrowRight: index + 1, ArrowLeft: index - 1, Home: 0, End: recordTabs.length - 1}[event.key];
    if (typeof next !== "number") return;
    event.preventDefault();
    const target = recordTabs.at(next % recordTabs.length);
    target.focus();
    target.click();
  });
});
byId("view-logs").addEventListener("click", () => selectRecord("journal"));

function currentSection() {
  const hash = location.hash.slice(1);
  const record = ["deliveries", "applied", "sessions", "alerts", "doctor", "journal"].includes(hash);
  const activity = record || hash === "activity";
  const advanced = hash === "advanced" || hash === "config";
  byId("overview").hidden = !activity;
  byId("engineering").hidden = !advanced;
  byId("editor").hidden = activity;
  byId("activity").hidden = !activity;
  byId("editor-title").textContent = advanced ? "高级设置" : "转发规则";
  const activeHash = advanced ? "#advanced" : activity ? "#activity" : "#rules";
  for (const link of document.querySelectorAll("nav a")) {
    if (link.hash === activeHash) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (activity) {
    selectRecord(hash === "applied" ? "sessions" : hash === "doctor" ? "alerts" : record ? hash : "deliveries");
  }
  renderConfig();
  window.scrollTo(0, 0);
}
window.addEventListener("hashchange", currentSection);
currentSection();
readConfig();

// The server only permits framing by the configured Fleet origin.
if (window.parent !== window && document.referrer) {
  document.documentElement.classList.add("embedded");
  window.parent.postMessage("fwd:ready", new URL(document.referrer).origin);
}

setInterval(() => {
  if (document.visibilityState !== "visible") return;
  if (configState.model?.mode === "cold") refreshColdGate();
  if (byId("auto").checked) refresh();
}, 5000);
refresh();
