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
const dateFormat = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
});
const countFormat = new Intl.NumberFormat("zh-CN");
let logItems = [];
let logState = "missing";
let loading = false;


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
    entry(element("code", name), pill(present ? "已配置" : "未设置", present ? "good" : "neutral"))));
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

  const sources = snapshot.sessions.sources.filter(item => item.enabled);
  byId("source-total").textContent = hasData ? sources.filter(item => item.state === "ONLINE").length + " / " + sources.length : "—";
  const last = snapshot.logs.items.at(-1);
  byId("latest-log").textContent = last ? dateText(last.timestamp) + "  " + last.event
    : snapshot.logs.state === "unavailable" ? "日志暂不可读" : "暂无日志记录";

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

byId("refresh").addEventListener("click", refresh);
byId("log-level").addEventListener("change", renderLogs);
byId("log-search").addEventListener("input", renderLogs);

const configState = {
  tab: "rules", model: null, drafts: {}, dirty: new Set(), busy: false, toast: null,
  pending: null, invalid: null, filter: "", openRows: new WeakSet(), entitiesOpen: false,
};
const chatPicker = {profile: "", selected: new Set(), chats: [], accounts: [], bindings: [], loading: false};
const inColdMode = () => configState.model?.mode === "cold";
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
    ["source_id", "采集源 ID"], ["source_type", "来源类型", ["FEISHU_CHAT", "NICHE_WEB_API", "NICHE_WEB_BROWSER"], "FEISHU_CHAT"],
    ["target_endpoint", "会话 ID 或来源地址", "endpoint"], ["auth_profile_path", "浏览器配置目录"],
    ["own_account_ids", "自有账号 ID", "list", []], ["heartbeat_interval_sec", "心跳间隔（秒）", "number", 30],
    ["silent_alert_hours", "断流告警间隔（小时）", "number", 4],
    ["active_window", "活跃时间", "text", "MON-FRI 08:00-23:00"],
    ["status", "状态", enabledStates, "ENABLED"],
  ]],
  ["rules", "转发线路", false, [
    ["rule_id", "规则 ID"], ["customer_id", "客户 ID"], ["source_id", "源群 / 采集源"],
    ["dispatch_mode", "调度模式", ["PARALLEL", "SERIAL_SAFE"], "PARALLEL"],
    ["include_keywords", "包含关键词", "list", []], ["exclude_keywords", "排除关键词", "list", []],
    ["speaker_whitelist", "发言人白名单", "list", []], ["speaker_blacklist", "发言人黑名单", "list", []],
    ["serial_interval_ms", "串行间隔（毫秒）", "number", 1500],
    ["allow_image", "转发图片", "check", true], ["status", "状态", enabledStates, "ENABLED"],
  ]],
];
const targetFields = [
  ["target_id", "目标群 / 目标别名"], ["sender_type", "投递通道", channels, "FEISHU_APP_BOT"],
  ["sender_account_id", "发送账号别名"],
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
  const rules = configState.tab === "rules";
  const otherDirty = [...configState.dirty].some(name => name !== "rules");
  const save = byId("config-save");
  const cold = inColdMode();
  save.textContent = cold ? "保存并生效" : rules ? "保存规则" : configState.tab === "env" ? "保存环境配置" : "保存部署配置";
  save.disabled = configState.busy || !section?.editable || (cold && chatPicker.loading) ||
    (!rules && !configState.dirty.has(configState.tab));
  byId("config-apply").hidden = !rules || cold;
  const combined = byId("save-restart");
  combined.hidden = !rules || !model?.restart_available;
  combined.disabled = configState.busy || otherDirty || !section?.editable;
  markBusy(combined, configState.pending === "save-restart");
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
  hint.textContent = restartBusy ? "重启中…" : reason ? reason[1] : "";
  hint.hidden = !reason && !restartBusy;
  const status = byId("config-status");
  const sectionNames = {rules: "规则", deployment: "部署", env: "环境"};
  status.textContent = dirty ? "尚未保存：" + [...configState.dirty].map(name => sectionNames[name]).join("、")
    : rules ? "保存写入文件，应用后规则生效。" : "配置保存后，通过重启服务生效。";
  const banner = byId("restart-status");
  const restarting = configState.pending === "restart" || configState.pending === "save-restart";
  banner.hidden = !model?.restart_error && !restarting;
  banner.textContent = restarting ? "正在提交重启请求并等待服务恢复…" : model?.restart_error ? "重启应用失败，已恢复先前的引擎。" : "";
  if (cold) updateChatControls();
}

function updateChatControls() {
  const model = configState.model;
  const blocked = configState.busy || !model.rules.editable || chatPicker.loading;
  const selected = chatPicker.selected.size > 0;
  byId("cold-ops").classList.toggle("cold-locked", model.cold_locked);
  byId("cold-state").textContent = model.cold_locked ? "运行中（只读锁定）" : "后台已停止 · 冷更改";
  byId("chat-add-source").disabled = blocked || !selected;
  byId("chat-add-target").disabled = blocked || !selected || !byId("chat-rule").value ||
    !byId("chat-account").value || !chatPicker.chats.some(chat => chat.home_url);
  byId("chat-rule").disabled = blocked;
  byId("chat-account").disabled = blocked;
  byId("chat-refresh").disabled = configState.busy || chatPicker.loading || !byId("chat-profile").value.trim();
  for (const box of byId("chat-rows").querySelectorAll("input")) box.disabled = blocked;
}

function renderColdPicker() {
  document.body.classList.toggle("cold-console", inColdMode());
  byId("cold-ops").hidden = byId("cold-chats").hidden = !inColdMode();
  if (!inColdMode()) return;
  byId("activity").hidden = byId("advanced-tabs").hidden = true;
  byId("editor").hidden = false;
  byId("editor-title").textContent = "客户、采集源与转发规则";
  const rules = configState.drafts.rules;
  const accounts = Object.values(configState.model.deployment.data?.real_accounts || {});
  const paths = new Set([...(rules.sources || []).map(row => row.auth_profile_path), ...accounts.map(row => row.user_data_dir)].filter(Boolean));
  byId("chat-profiles").replaceChildren(...[...paths].map(path => new Option(path, path)));
  const select = byId("chat-rule");
  const previous = select.value;
  select.replaceChildren(new Option("请选择规则", ""), ...(rules.rules || [])
    .map((rule, index) => new Option(rule.rule_id || "新规则", String(index))));
  if ([...select.options].some(option => option.value === previous)) select.value = previous;
  updateChatControls();
}

function renderChatRows() {
  byId("chat-table").hidden = !chatPicker.chats.length;
  byId("chat-rows").replaceChildren(...chatPicker.chats.map(chat => {
    const line = element("tr");
    const pick = element("td");
    const box = element("input");
    box.type = "checkbox";
    box.setAttribute("aria-label", "选择 " + chat.name + " " + chat.chat_id);
    box.checked = chatPicker.selected.has(chat.chat_id);
    box.addEventListener("change", () => {
      if (box.checked) chatPicker.selected.add(chat.chat_id);
      else chatPicker.selected.delete(chat.chat_id);
      updateChatControls();
    });
    pick.append(box);
    line.append(pick, element("td", chat.name), element("td", chat.chat_id));
    return line;
  }));
  byId("chat-account").replaceChildren(new Option("请选择账号", ""),
    ...chatPicker.accounts.map(account => new Option(account, account)));
  if (chatPicker.accounts.length === 1) byId("chat-account").value = chatPicker.accounts[0];
  updateChatControls();
}

async function fetchChats() {
  if (!inColdMode() || chatPicker.loading) return;
  const profile = byId("chat-profile").value.trim();
  if (!profile) return;
  chatPicker.loading = true;
  byId("chat-profile").disabled = true;
  configButtons();
  byId("chat-status").textContent = "正在读取会话…";
  try {
    const result = await configRequest("/api/config/chats", {profile}, configState.model.token, 95000);
    chatPicker.profile = profile;
    chatPicker.chats = result.chats;
    chatPicker.accounts = result.accounts;
    chatPicker.selected.clear();
    byId("chat-status").textContent = result.scope === "configured"
      ? "后台运行中 · 仅显示已配置的会话与别名，共 " + result.chats.length + " 条。"
      : "已验证的可见会话 " + result.chats.length + " 条，类型未确认。";
  } catch (error) {
    chatPicker.chats = [];
    chatPicker.accounts = [];
    chatPicker.selected.clear();
    byId("chat-status").textContent = error.message;
  } finally {
    chatPicker.loading = false;
    byId("chat-profile").disabled = false;
    renderChatRows();
    configButtons();
  }
}

function distinctAlias(base, used) {
  let alias = base;
  for (let suffix = 2; used.has(alias); suffix++) alias = base + "-" + suffix;
  used.add(alias);
  return alias;
}

function addPickedChats(targets) {
  if (!inColdMode() || !configState.model.rules.editable || configState.busy) return;
  const draft = configState.drafts.rules;
  const picked = chatPicker.chats.filter(chat => chatPicker.selected.has(chat.chat_id));
  if (targets) {
    const rule = draft.rules[byId("chat-rule").value];
    const account = byId("chat-account").value;
    if (!rule || !chatPicker.accounts.includes(account)) return;
    const bindings = [...(configState.model.deployment.data?.conversations || []), ...chatPicker.bindings];
    const used = new Set([...bindings, ...draft.rules.flatMap(item => item.targets)].map(item => item.target_id));
    for (const chat of picked) {
      if (!chat.home_url) continue;
      let binding = bindings.find(item => item.conversation_id === chat.chat_id && item.sender_account_id === account);
      if (!binding) {
        binding = {target_id: distinctAlias("feishu-" + chat.chat_id, used), sender_account_id: account,
          conversation_id: chat.chat_id, url: chat.home_url};
        bindings.push(binding);
        chatPicker.bindings.push(binding);
      }
      if (!rule.targets.some(item => item.target_id === binding.target_id)) {
        const target = {target_id: binding.target_id, sender_type: "FEISHU_REAL_ACCOUNT", sender_account_id: account};
        const empty = rule.targets.findIndex(item => !item.target_id && !item.sender_account_id);
        if (empty === -1) rule.targets.push(target);
        else rule.targets[empty] = target;
      }
    }
    configState.openRows.add(rule);
    configState.filter = "";
  } else {
    const sourceFields = ruleGroups.find(([name]) => name === "sources")[3];
    const used = new Set(draft.sources.map(row => row.source_id));
    for (const chat of picked) {
      if (draft.sources.some(row => row.target_endpoint === chat.chat_id && row.auth_profile_path === chatPicker.profile)) continue;
      draft.sources.push({...newConfigRecord(sourceFields), source_id: distinctAlias("feishu-" + chat.chat_id, used),
        target_endpoint: chat.chat_id, auth_profile_path: chatPicker.profile});
    }
    configState.entitiesOpen = true;
  }
  chatPicker.selected.clear();
  draftChanged();
  renderChatRows();
  renderConfig();
  configToast("会话已加入草稿。请核对后保存并生效。");
}

async function refreshColdGate() {
  if (!inColdMode() || configState.busy || chatPicker.loading) return;
  const model = configState.model;
  let current;
  try {
    current = await configRequest("/api/config", undefined, undefined, 5000);
  } catch {
    current = {cold_locked: true, rules: {editable: false}, token: model.token};
  }
  if (model !== configState.model || configState.busy || current.token !== model.token) return;
  if (model.cold_locked !== current.cold_locked || model.rules.editable !== current.rules.editable) {
    model.cold_locked = current.cold_locked;
    model.rules.editable = current.rules.editable;
    renderConfig();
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
    const value = row[name] ?? fallback;
    control.value = type === "list" ? (value || []).join("\n") : value;
  }
  if (type === "list") control.placeholder = "每行一项";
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

function configRows(title, rows, fields, protectedFields, base) {
  const section = element("section", undefined, "config-group");
  const head = element("div", undefined, "config-group-title");
  head.append(element("h3", title), configButton("添加" + title, "config-add", () => {
    rows.push(newConfigRecord(fields));
    draftChanged();
    renderConfig();
    focusField(base + "." + (rows.length - 1) + "." + fields[0][0]);
  }));
  section.append(head);
  if (!rows.length) section.append(element("p", "暂无" + title, "pane-sub"));
  rows.forEach((row, index) => {
    const item = element("div", undefined, "config-record");
    const heading = element("div", undefined, "config-record-head");
    const label = row.$id || row.target_id || row.source_id || row.customer_id || ("新" + title);
    heading.append(element("strong", label), configButton("删除" + title, "config-delete", () => {
      if (!window.confirm("从草稿删除" + title + "「" + label + "」？保存后写入文件。")) return;
      rows.splice(index, 1);
      draftChanged();
      renderConfig();
    }));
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
  const fields = ruleGroups.find(([key]) => key === "rules")[3];
  const rows = draft.rules ||= [];
  tools.append(search, configButton("新增规则", "action-btn primary-btn", () => {
    const row = newConfigRecord(fields);
    row.customer_id = draft.customers?.[0]?.customer_id || "";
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
      const targetIds = (row.targets || []).map(target => target.target_id).filter(Boolean);
      const identity = element("span");
      identity.append(element("strong", row.rule_id || "新规则"), element("small", customer?.customer_name || row.customer_id || "未选客户", "rule-meta"));
      const route = (row.source_id || "未选源群") + " → " + (targetIds.join("、") || "未填目标群");
      const filters = [row.include_keywords?.length && "包含 " + row.include_keywords.join("、"),
        row.exclude_keywords?.length && "排除 " + row.exclude_keywords.join("、")].filter(Boolean).join(" · ");
      summary.replaceChildren(identity, element("span", route), element("span", filters || "不限关键词", "rule-meta"),
        row.status === "DISABLED" ? pill("停用", "neutral") : pill("启用", "good"));
    };
    update();
    const body = element("div", undefined, "detail-body");
    const showFields = () => {
      if (body.childElementCount) return;
      const basic = ["rule_id", "customer_id", "source_id", "status"];
      const keywords = ["include_keywords", "exclude_keywords"];
      const layout = names => configLayout(fields.filter(([name]) => names.includes(name)), row, {}, true, base);
      const extra = disclosure("发言人、图片与投递节奏", "filter-fields");
      extra.append(configLayout(fields.filter(([name]) => !basic.includes(name) && !keywords.includes(name)), row, {}, true, base));
      if (inColdMode()) {
        const checkbox = extra.querySelector("[data-path='" + base + ".allow_image']");
        const hint = element("p", "Webhook 仅支持纯文本", "field-help");
        hint.id = "image-hint-" + index;
        checkbox.setAttribute("aria-describedby", hint.id);
        extra.append(hint);
        const syncImage = () => {
          const only = Boolean(webhookOnly(row));
          hint.hidden = !only;
          checkbox.disabled = configState.busy || only;
          if (only) {
            checkbox.checked = false;
            if (configState.model.rules.editable) row.allow_image = false;
          }
        };
        item.addEventListener("input", syncImage);
        syncImage();
      }
      const targets = configRows("投递目标", row.targets ||= [], targetFields, () => ({}), base + ".targets");
      targets.className = "config-targets";
      targets.querySelector(".config-add").dataset.path = base + ".targets";
      const remove = configButton("删除规则", "config-delete", () => {
        if (!window.confirm("从草稿删除规则「" + (row.rule_id || "新规则") + "」？保存后写入文件。")) return;
        rows.splice(index, 1);
        draftChanged();
        renderConfig();
      });
      body.append(layout(basic), targets, layout(keywords), extra, remove);
    };
    item.open = configState.openRows.has(row);
    if (item.open) showFields();
    item.append(body);
    item.addEventListener("input", update);
    item.addEventListener("toggle", () => {
      if (!item.isConnected) return;
      if (item.open) {
        configState.openRows.add(row);
        showFields();
      } else {
        configState.openRows.delete(row);
      }
    });
    list.append(item);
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
    empty.textContent = rows.length ? "没有匹配的规则，可更换搜索条件。" : "暂无转发规则。先配置客户和采集源，再新增规则。";
    byId("editor-count").textContent = query ? count + " / " + rows.length + " 条" : rows.length + " 条";
  };
  search.addEventListener("input", filter);
  filter();

  const entities = disclosure("客户与采集源", "entity-group");
  entities.open = configState.entitiesOpen;
  entities.addEventListener("change", () => {
    // Refresh derived labels and choices without replacing the field being edited.
    for (const [index, {item, update}] of records.entries()) {
      for (const name of ["customer_id", "source_id"]) {
        const select = item.querySelector('[data-path="rules.' + index + '.' + name + '"]');
        if (!select) continue;
        const value = rows[index][name] || "";
        const choices = (name === "source_id" ? draft.sources : draft.customers).map(row => row[name]);
        select.replaceChildren(...[...new Set(["", ...choices, value])].map(id => new Option(id || "请选择", id)));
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
  for (const [key, title, , groupFields] of ruleGroups.filter(([key]) => key !== "rules")) {
    entities.append(configRows(title, draft[key] ||= [], groupFields, row => protectedFor("rules", key, row, protection), key));
  }
  list.append(entities);
  return list;
}

function renderConfig() {
  if (inColdMode()) configState.tab = "rules";
  renderColdPicker();
  configButtons();
  const parent = byId("config-fields");
  const tab = configState.tab;
  const section = configState.model?.[tab];
  byId("editor-count").textContent = "";
  for (const button of document.querySelectorAll("[data-config-tab]")) {
    button.setAttribute("aria-pressed", String(button.dataset.configTab === tab));
    button.disabled = configState.busy;
  }
  parent.replaceChildren();
  if (!section) {
    parent.append(element("p", configState.busy ? "读取配置中…" : "可重新读取配置。", "empty"));
    return;
  }
  if (!section.editable && !(inColdMode() && section.data)) {
    parent.append(element("p", section.error || "该配置由命令行管理。", "empty"));
    return;
  }
  const draft = configState.drafts[tab];
  if (tab === "rules") {
    const content = ruleList(draft, section);
    if (inColdMode()) {
      const fields = element("fieldset", undefined, "cold-fields");
      fields.disabled = !section.editable;
      fields.append(content);
      parent.append(fields);
    } else {
      parent.append(content);
    }
    return;
  }
  if (tab === "env") {
    const groups = new Map();
    for (const [name, field] of Object.entries(section.fields)) {
      const title = name.startsWith("ADMIN_") ? "管理员告警（可选）" : "运行环境与投递凭据";
      if (!groups.has(title)) {
        const group = element("section", undefined, "config-group");
        const grid = element("div", undefined, "config-grid");
        group.append(element("h3", title), element("p", name.startsWith("ADMIN_")
          ? "告警全空时仅记本地日志。Webhook 和 SMTP 可分别启用，两者均启用时飞书优先。"
          : "回执签名密钥留空时保留原值，尚无密钥时自动生成。其他已配置密钥留空保留原值。", "field-help"), grid);
        parent.append(group);
        groups.set(title, grid);
      }
      const row = {[name]: draft[name] ?? (field.secret ? "" : field.value)};
      groups.get(title).append(configField([name, name, field.secret ? "secret" : "text"], row,
        field.secret && field.is_set, field.editable, value => { draft[name] = value; }, "env." + name));
    }
    return;
  }
  const protection = protectionMap(tab, section);
  const home = element("div", undefined, "config-group");
  home.append(configField(["feishu_home_url", "飞书消息页入口（可选）"], draft, false, true, undefined, "feishu_home_url"));
  parent.append(home);
  for (const [key, label, , fields] of deploymentGroups) {
    parent.append(configRows(label, draft[key] ||= [], fields, row => protectedFor(tab, key, row, protection), key));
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
  if (match && configState.tab === "rules") {
    const row = configState.drafts.rules.rules[Number(match[1])];
    if (row && (!configState.openRows.has(row) || configState.filter)) {
      configState.openRows.add(row);
      configState.filter = "";
      renderConfig();
    }
  }
  const control = [...document.querySelectorAll("#config-fields [data-path]")].find(item => item.dataset.path === path);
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
  if (name === "rules" && inColdMode()) {
    for (const rule of draft.rules) {
      if (webhookOnly(rule)) rule.allow_image = false;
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
  if (configState.busy) return;
  if (reset && configState.dirty.size && !window.confirm("重新读取会丢弃未保存的编辑。继续吗？")) return;
  configState.busy = true;
  configState.pending = "reload";
  renderConfig();
  configError();
  try {
    const snapshot = await configRequest("/api/config");
    if (reset) {
      configState.dirty.clear();
      configState.invalid = null;
      chatPicker.bindings = [];
    }
    keepConfig(snapshot, reset);
    if (reset) configToast("已重新读取磁盘配置。");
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
  const cold = inColdMode();
  if (cold && (action !== "save" || !model.rules.editable)) return;
  const restarting = action === "restart" || action === "save-restart";
  const saving = action === "save" || action === "save-restart";
  if (restarting && !window.confirm(action === "save-restart"
    ? "保存当前规则并重启服务，使配置生效？" : "使用已保存的配置重启服务？")) return;
  configError();
  let payload;
  if (saving) {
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
  const revisions = Object.fromEntries(["deployment", "rules", "env"].map(name => [name, model[name].revision]));
  let saved = false;
  try {
    if (cold) {
      const targets = payload.rules.flatMap(rule => rule.targets);
      const bindings = chatPicker.bindings.filter(binding => targets.some(target =>
        target.sender_type === "FEISHU_REAL_ACCOUNT" && target.target_id === binding.target_id &&
        target.sender_account_id === binding.sender_account_id));
      const result = await configRequest("/api/config/save-apply", {data: payload, revisions, bindings}, model.token);
      saved = true;
      configState.dirty.clear();
      chatPicker.bindings = [];
      keepConfig(await configRequest("/api/config"), true);
      configToast("已保存并生效 · 规则库版本 " + result.version);
      return;
    }
    if (saving) {
      const result = await configRequest("/api/config/" + tab, {revision: revisions[tab], data: payload}, model.token);
      saved = true;
      revisions[tab] = result.revision;
      model[tab].revision = result.revision;
      configState.dirty.delete(tab);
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
      configError(error.message, restarting ? "规则已保存，重启未完成" : "文件已保存，请重新读取配置");
    } else {
      failConfig(error);
      if (cold && error.code === "engine_running") {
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

for (const button of document.querySelectorAll("[data-config-tab]")) {
  button.addEventListener("click", () => {
    if (configState.busy) return;
    advancedTab = button.dataset.configTab;
    configState.tab = advancedTab;
    configError();
    renderConfig();
  });
}
byId("config-reload").addEventListener("click", () => readConfig(true));
byId("config-save").addEventListener("click", () => changeConfig("save"));
byId("config-apply").addEventListener("click", () => changeConfig("apply"));
byId("config-restart").addEventListener("click", () => changeConfig("restart"));

byId("save-restart").addEventListener("click", () => changeConfig("save-restart"));
byId("chat-refresh").addEventListener("click", fetchChats);
byId("chat-profile").addEventListener("input", () => {
  chatPicker.chats = [];
  chatPicker.accounts = [];
  chatPicker.selected.clear();
  byId("chat-status").textContent = "请刷新群列表。";
  if (inColdMode()) renderChatRows();
});
byId("chat-rule").addEventListener("change", updateChatControls);
byId("chat-account").addEventListener("change", updateChatControls);
byId("chat-add-source").addEventListener("click", () => addPickedChats(false));
byId("chat-add-target").addEventListener("click", () => addPickedChats(true));

let advancedTab = "deployment";
function currentSection() {
  const hash = location.hash.slice(1);
  const record = ["deliveries", "applied", "sessions", "alerts", "doctor", "journal"].includes(hash);
  const activity = record || hash === "activity";
  const advanced = hash === "advanced" || hash === "config";
  byId("overview").hidden = activity || advanced;
  byId("editor").hidden = activity;
  byId("activity").hidden = !activity;
  byId("advanced-tabs").hidden = !advanced;
  byId("editor-title").textContent = advanced ? "高级设置" : "转发规则";
  configState.tab = advanced ? advancedTab : "rules";
  const activeHash = advanced ? "#advanced" : activity ? "#activity" : "#rules";
  for (const link of document.querySelectorAll("nav a")) {
    if (link.hash === activeHash) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (record) {
    byId(hash).open = true;
    byId(hash).scrollIntoView({block: "start"});
  }
  renderConfig();
}
window.addEventListener("hashchange", currentSection);
currentSection();
readConfig();

setInterval(() => {
  if (document.visibilityState !== "visible") return;
  if (inColdMode()) refreshColdGate();
  else if (byId("auto").checked) refresh();
}, 5000);
refresh();
