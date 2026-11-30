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
}
window.addEventListener("hashchange", currentSection);
currentSection();

setInterval(() => {
  if (byId("auto").checked && document.visibilityState === "visible") refresh();
}, 5000);
refresh();
