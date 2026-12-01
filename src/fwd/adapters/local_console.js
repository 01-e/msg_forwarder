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
  DEAD_LETTER: ["失败", "bad"],
  RETRY_WAIT: ["待重试", "caution"],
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
const viewMap = {
  "#overview": "overview",
  "#deliveries": "deliveries",
  "#rules": "rules",
  "#doctor": "doctor",
  "#journal": "journal",
  "#config": "config",
};
const dateFormat = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
});
const countFormat = new Intl.NumberFormat("zh-CN");
let logItems = [];
let logState = "missing";
let loading = false;
let isCompact = false;
let compactLockUntil = 0;

function element(tag, text, className) {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = text;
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

function tableRows(id, emptyId, list, build, emptyText) {
  const body = byId(id);
  body.replaceChildren(...list.map(build));
  body.closest(".table-wrap").hidden = list.length === 0;
  const empty = byId(emptyId);
  empty.textContent = emptyText;
  empty.hidden = list.length !== 0;
}

function deliveryRow(item) {
  const row = element("tr");
  const route = element("td", item.source + " → " + item.target, "route");
  const outcome = element("td");
  outcome.append(statePill(item.status));
  if (item.error_reason) outcome.append(element("small", item.error_reason, "failure"));
  const elapsedCell = element("td", undefined, "numeric");
  if (item.elapsed_ms === null) {
    elapsedCell.textContent = "—";
  } else {
    elapsedCell.append(element("span", (item.elapsed_ms / 1000).toFixed(2) + " s", "latency-chip"));
  }
  const sync = {EDITED: "编辑", RECALLED: "撤回"}[item.sync] || "—";
  row.append(
    element("td", dateText(item.at_ms), "numeric"),
    route,
    element("td", channelNames[item.channel] || "未知"),
    outcome,
    elapsedCell,
    element("td", item.sync_pending ? sync + " · 待同步" : sync),
  );
  return row;
}

function ruleRow(item) {
  const row = element("tr");
  const route = element("td", item.source + " → " + item.target, "route");
  route.append(element("small", item.rule));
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

function sessionList(id, items) {
  byId(id).replaceChildren(...(items.length ? items.map((item) => {
    const health = item.enabled === false ? pill("停用", "neutral") : statePill(item.state);
    const row = entry(element("strong", item.name), health);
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
    if (channel.bindings.length) row.append(element("small", channel.bindings.join(" · "), "subline"));
    return row;
  }));
  byId("env-rows").replaceChildren(...Object.entries(doctor.env).map(([name, present]) =>
    entry(element("code", name), pill(present ? "已配置" : "缺失", present ? "good" : "neutral"))));
}

function renderLogs() {
  const level = byId("log-level").value.toLowerCase();
  const query = byId("log-search").value.trim().toLocaleLowerCase();
  const shown = logItems.filter((item) => {
    const matchesLevel = !level || item.level === level || (level === "error" && item.level === "critical");
    return matchesLevel && (!query || (item.event + " " + (item.logger || "")).toLocaleLowerCase().includes(query));
  });
  byId("log-rows").replaceChildren(...shown.map((item) => {
    const row = element("li");
    const message = element("span", item.event);
    if (item.logger) message.append(element("small", item.logger, "subline"));
    row.append(element("time", dateText(item.timestamp)), element("strong", item.level.toUpperCase(), item.level), message);
    return row;
  }));
  const empty = byId("log-empty");
  empty.hidden = shown.length > 0;
  empty.textContent = logState === "missing" ? "守护进程创建日志文件后，记录会显示在这里。"
    : logState === "unavailable" ? "请检查日志路径和读取权限。"
    : logItems.length ? "没有符合当前条件的日志。" : "日志文件尚无有效记录。";
}

function setBadge(id, value) {
  const node = byId(id);
  if (node) node.textContent = countFormat.format(value);
}

function render(snapshot) {
  const overview = snapshot.overview;
  const hasData = overview.database === "ready";
  setPill(byId("mode"), overview.mode === "companion" ? "伴随运行" : "独立查看", "neutral");
  setPill(byId("database"), ...(dbNames[overview.database] || ["SQLite 状态未知", "neutral"]));
  byId("paused").hidden = !overview.paused;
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
  byId("config-path").textContent = overview.config_path || "—";
  byId("config-version").textContent = "版本 " + (overview.version ?? "—");

  setBadge("tab-deliveries-count", snapshot.deliveries.length);
  setBadge("tab-rules-count", snapshot.rules.length);
  setBadge("tab-alerts-count", snapshot.alerts.total);

  tableRows("delivery-rows", "delivery-empty", snapshot.deliveries, deliveryRow,
    hasData ? "收到第一条投递任务后，记录会显示在这里。" : "等待可读的投递数据库。");
  tableRows("rule-rows", "rule-empty", snapshot.rules, ruleRow,
    hasData ? "尚无已应用的规则。" : "等待可读的规则数据库。");
  byId("rule-count").textContent = hasData ? "显示 " + snapshot.rules.length + " / " + overview.routes_total + " 条线路" : "";
  sessionList("source-rows", snapshot.sessions.sources);
  sessionList("account-rows", snapshot.sessions.accounts);

  const alerts = snapshot.alerts;
  const alertEmpty = byId("alert-empty");
  alertEmpty.hidden = alerts.total > 0;
  alertEmpty.textContent = hasData ? "告警队列为空，运行平稳。" : "待读取告警队列。";
  setPill(byId("alert-state"), ...(hasData
    ? (alerts.total ? [countFormat.format(alerts.total) + " 条待处理", "caution"] : ["正常", "good"])
    : ["待检查", "neutral"]));
  byId("alert-rows").replaceChildren(...alerts.items.map((item) => {
    const row = entry(element("strong", alertNames[item.category] || "管理员告警"), element("time", dateText(item.at_ms)));
    row.append(element("p", item.message, "alert-message"));
    return row;
  }));

  renderDoctor(snapshot.doctor);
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

function setCompact(next) {
  if (next === isCompact) return;
  const now = Date.now();
  if (now < compactLockUntil) return;
  compactLockUntil = now + 360;
  isCompact = next;
  const app = byId("app");
  if (app) app.classList.toggle("is-compact", isCompact);
}

const configBtn = byId("toggle-config");
const configDrawer = byId("configDrawer");
if (configBtn && configDrawer) {
  configBtn.addEventListener("click", () => {
    const open = configDrawer.classList.toggle("open");
    configBtn.classList.toggle("active", open);
    configBtn.setAttribute("aria-expanded", String(open));
  });
}

for (const pane of document.querySelectorAll(".pane-scroll")) {
  let lastTop = 0;
  pane.addEventListener("scroll", () => {
    const top = pane.scrollTop;
    if (top > lastTop && top > 24) setCompact(true);
    else if (top < lastTop && top <= 2) setCompact(false);
    lastTop = top;
  }, {passive: true});
}

byId("refresh").addEventListener("click", refresh);
byId("log-level").addEventListener("change", renderLogs);
byId("log-search").addEventListener("input", renderLogs);

const configState = {
  tab: "deployment", model: null, drafts: {}, dirty: new Set(), busy: false, toast: null,
  pending: null, invalid: null,
};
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
    ["source_id", "源别名"], ["source_type", "来源类型", ["FEISHU_CHAT", "NICHE_WEB_API", "NICHE_WEB_BROWSER"], "FEISHU_CHAT"],
    ["target_endpoint", "会话 ID 或来源地址", "endpoint"], ["auth_profile_path", "浏览器配置目录"],
    ["own_account_ids", "自有账号 ID", "list", []], ["heartbeat_interval_sec", "心跳间隔（秒）", "number", 30],
    ["silent_alert_hours", "断流告警间隔（小时）", "number", 4],
    ["active_window", "活跃时间", "text", "MON-FRI 08:00-23:00"],
    ["status", "状态", enabledStates, "ENABLED"],
  ]],
  ["rules", "转发线路", false, [
    ["rule_id", "规则 ID"], ["customer_id", "客户 ID"], ["source_id", "采集源别名"],
    ["dispatch_mode", "调度模式", ["PARALLEL", "SERIAL_SAFE"], "PARALLEL"],
    ["include_keywords", "包含关键词", "list", []], ["exclude_keywords", "排除关键词", "list", []],
    ["speaker_whitelist", "发言人白名单", "list", []], ["speaker_blacklist", "发言人黑名单", "list", []],
    ["serial_interval_ms", "串行间隔（毫秒）", "number", 1500],
    ["allow_image", "转发图片", "check", true], ["status", "状态", enabledStates, "ENABLED"],
  ]],
];
const targetFields = [
  ["target_id", "目标别名"], ["sender_type", "投递通道", channels, "FEISHU_APP_BOT"],
  ["sender_account_id", "发送账号别名"],
];
const errorTitles = {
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
  alert.append(element("strong", title), element("span", message));
  alert.scrollIntoView({block: "nearest"});
}

function configToast(message, tone = "good") {
  const toast = byId("config-toast");
  clearTimeout(configState.toast);
  toast.textContent = message;
  toast.classList.toggle("is-error", tone === "error");
  toast.setAttribute("role", tone === "error" ? "alert" : "status");
  toast.hidden = false;
  configState.toast = setTimeout(() => { toast.hidden = true; }, tone === "error" ? 6500 : 3600);
}

function failConfig(error) {
  const title = errorTitles[error.code] || "操作失败";
  configError(error.message, title);
  configToast(title + "：" + error.message, "error");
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
}

function draftChanged() {
  configState.dirty.add(configState.tab);
  configButtons();
}

function configButtons() {
  const model = configState.model;
  const section = model?.[configState.tab];
  const dirty = configState.dirty.size > 0;
  byId("config-save").disabled = configState.busy || !section?.editable || !configState.dirty.has(configState.tab);
  byId("config-apply").disabled = configState.busy || dirty || !model?.rules.editable;
  byId("config-restart").disabled = configState.busy || dirty || !model?.restart_available;
  byId("config-reload").disabled = configState.busy;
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
  hint.textContent = reason ? reason[1] : "";
  hint.hidden = !reason;
  const status = byId("config-status");
  status.textContent = dirty ? "有未保存的更改。"
    : !model ? "" : model.mode === "standalone" ? "独立查看模式未托管引擎。"
    : !model.restart_available ? "旧版 Python 部署请通过命令行重启。" : "";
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
  const control = element(Array.isArray(type) ? "select" : type === "list" ? "textarea" : "input", undefined, "clay-input");
  control.dataset.path = path;
  if (Array.isArray(type)) {
    for (const option of type) {
      const entry = element("option", channelNames[option] || option);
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
    const value = row[name] ?? fallback;
    control.value = type === "list" ? (value || []).join("\n") : value;
  }
  if (hidden) control.placeholder = "已配置，留空保持不变";
  if (configState.invalid === path) control.setAttribute("aria-invalid", "true");
  control.addEventListener("input", () => {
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
    draftChanged();
  });
  container.append(element("span", caption), control);
  return container;
}

function configLayout(fields, row, hidden = {}, edit = true, base = "") {
  const grid = element("div", undefined, "config-grid");
  for (const field of fields) grid.append(configField(field, row, hidden[field[0]], edit, undefined, base + "." + field[0]));
  return grid;
}

function newConfigRecord(fields) {
  return Object.fromEntries(fields.map(([key, , , fallback = ""]) => [key, structuredClone(fallback)]));
}

function configRows(title, rows, fields, protectedFields, nested = false, base = "") {
  const section = element("section", undefined, "config-group");
  const head = element("div", undefined, "config-group-title");
  head.append(element("h3", title), configButton("添加", "config-add", () => {
    const row = newConfigRecord(fields);
    if (nested) row.targets = [newConfigRecord(targetFields)];
    rows.push(row);
    draftChanged();
    renderConfig();
  }));
  section.append(head);
  if (!rows.length) section.append(element("p", "暂无记录", "pane-sub"));
  rows.forEach((row, index) => {
    const item = element("div", undefined, "config-record");
    const heading = element("div", undefined, "config-record-head");
    heading.append(element("strong", row.$id || row.rule_id || row.target_id || row.source_id || row.customer_id || "新记录"),
      configButton("删除", "config-delete", () => {
        rows.splice(index, 1);
        draftChanged();
        renderConfig();
      }));
    item.append(heading, configLayout(fields, row, protectedFields(row), true, base + "." + index));
    if (nested) {
      const targets = configRows("投递目标", row.targets ||= [], targetFields, () => ({}), false, base + "." + index + ".targets");
      targets.className = "config-targets";
      item.append(targets);
    }
    section.append(item);
  });
  return section;
}

function protectionMap(tab, section) {
  const protection = new Map();
  const sourceRows = tab === "deployment" ? section.data.webhooks : section.data.sources;
  for (const [index, row] of (sourceRows || []).entries()) {
    const key = tab === "deployment" ? JSON.stringify([row.target_id, row.sender_account_id || ""]) : row.source_id;
    const info = section.protected[index];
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

function renderConfig() {
  configButtons();
  const parent = byId("config-fields");
  const scroller = parent.closest(".pane-scroll");
  const scrollTop = scroller ? scroller.scrollTop : 0;
  const tab = configState.tab;
  const section = configState.model?.[tab];
  for (const button of document.querySelectorAll("[data-config-tab]")) {
    button.setAttribute("aria-pressed", String(button.dataset.configTab === tab));
  }
  if (!section) return;
  parent.replaceChildren();
  if (!section.editable) {
    parent.append(element("p", section.error || "该配置由命令行管理。", "empty"));
    return;
  }
  const draft = configState.drafts[tab];
  if (tab === "env") {
    const fields = element("div", undefined, "config-grid config-group");
    for (const [name, field] of Object.entries(section.fields)) {
      const row = {[name]: draft[name] ?? (field.secret ? "" : field.value)};
      fields.append(configField([name, name, field.secret ? "secret" : "text"], row,
        field.secret && field.is_set, field.editable, value => { draft[name] = value; }, "env." + name));
    }
    parent.append(fields);
    if (scroller) scroller.scrollTop = scrollTop;
    return;
  }

  const protection = protectionMap(tab, section);
  if (tab === "deployment") {
    const home = element("div", undefined, "config-group");
    home.append(configField(["feishu_home_url", "飞书消息页入口（可选）"], draft, false, true, undefined, "feishu_home_url"));
    parent.append(home);
  }
  const groups = tab === "deployment" ? deploymentGroups : ruleGroups;
  for (const [key, label, , fields] of groups) {
    const hidden = row => protectedFor(tab, key, row, protection);
    parent.append(configRows(label, draft[key] ||= [], fields, hidden, key === "rules", key));
  }
  if (scroller) scroller.scrollTop = scrollTop;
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
        if (!(row.targets || []).length) return {path: "", message: place + "：至少需要一个投递目标"};
        const found = visit("targets", "投递目标", targetFields, row.targets, base + "." + index + ".targets", place + " · ");
        if (found) return found;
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

function highlightInvalid(path) {
  configState.invalid = path || null;
  if (!path) return;
  const control = [...document.querySelectorAll("#config-fields [data-path]")].find(item => item.dataset.path === path);
  if (!control) return;
  control.setAttribute("aria-invalid", "true");
  control.focus({preventScroll: true});
  control.scrollIntoView({block: "center"});
}

function configData(name) {
  const draft = structuredClone(configState.drafts[name]);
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
  if (configState.busy) return;
  if (reset && configState.dirty.size && !window.confirm("重新读取会丢弃未保存的编辑。继续吗？")) return;
  configState.busy = true;
  configState.pending = "reload";
  configButtons();
  configError();
  try {
    const snapshot = await configRequest("/api/config");
    if (reset) {
      configState.dirty.clear();
      configState.invalid = null;
    }
    keepConfig(snapshot, reset);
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

async function changeConfig(action) {
  if (configState.busy || !configState.model) return;
  const {model, tab} = configState;
  if (action === "restart" && !window.confirm("将先停止旧引擎，再应用配置并重启。继续吗？")) return;
  configError();
  let payload;
  if (action === "save") {
    const problem = precheck(tab);
    if (problem) {
      configError(problem.message, "表单预检未通过，尚未提交");
      configToast("请先修正：" + problem.message, "error");
      highlightInvalid(problem.path);
      return;
    }
    try {
      payload = configData(tab);
    } catch (error) {
      configError(error.message, "表单预检未通过，尚未提交");
      configToast("请先修正：" + error.message, "error");
      return;
    }
  }
  configState.invalid = null;
  configState.busy = true;
  configState.pending = action;
  renderConfig();
  try {
    if (action === "save") {
      await configRequest("/api/config/" + tab, {revision: model[tab].revision, data: payload}, model.token);
      configState.dirty.delete(tab);
      keepConfig(await configRequest("/api/config"));
      configToast("配置已校验并保存");
    } else {
      const revisions = Object.fromEntries(["deployment", "rules", "env"].map(name => [name, model[name].revision]));
      if (action === "apply") {
        const data = await configRequest("/api/config/apply", {revisions}, model.token);
        configToast("已应用数据库版本 " + data.version);
      } else {
        await configRequest("/api/control/restart", {revisions}, model.token);
        configToast("引擎正在优雅重启");
        keepConfig(await waitForRestart(model.token), true);
        configToast("服务已恢复");
      }
      refresh();
    }
  } catch (error) {
    failConfig(error);
  } finally {
    configState.busy = false;
    configState.pending = null;
    renderConfig();
  }
}

for (const button of document.querySelectorAll("[data-config-tab]")) {
  button.addEventListener("click", () => {
    if (configState.busy) return;
    configState.tab = button.dataset.configTab;
    configError();
    renderConfig();
  });
}
byId("config-reload").addEventListener("click", () => readConfig(true));
byId("config-save").addEventListener("click", () => changeConfig("save"));
byId("config-apply").addEventListener("click", () => changeConfig("apply"));
byId("config-restart").addEventListener("click", () => changeConfig("restart"));

const navLinks = [...document.querySelectorAll("nav a[href^='#']")];
function currentSection() {
  const hash = viewMap[location.hash] ? location.hash : "#overview";
  const main = byId("content");
  if (main) main.setAttribute("data-view", viewMap[hash]);
  for (const link of navLinks) {
    if (link.hash === hash) link.setAttribute("aria-current", "location");
    else link.removeAttribute("aria-current");
  }
  setCompact(false);
  if (hash === "#config" && !configState.model) readConfig();
}
window.addEventListener("hashchange", currentSection);
currentSection();

setInterval(() => {
  if (byId("auto").checked && document.visibilityState === "visible") refresh();
}, 5000);
refresh();
