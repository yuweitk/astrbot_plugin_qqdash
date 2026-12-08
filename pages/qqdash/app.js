const bridge = window.AstrBotPluginPage;
const $ = (id) => document.getElementById(id);
await bridge.ready();

let currentSrc = "backend";
let currentAppid = "";
let currentBotName = "";
let loginPollTimer = null;

function esc(s) { return String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }

// 兼容 bridge 直接返回插件 JSON 与外层 {status:"ok", data:...} 两种包装
function unwrap(r) {
  let cur = r;
  for (let i = 0; i < 5 && cur && typeof cur === "object"; i++) {
    if (cur.status === "ok" || cur.status === "success") { cur = cur.data; continue; }
    if (Object.prototype.hasOwnProperty.call(cur, "success") || Object.prototype.hasOwnProperty.call(cur, "logged_in")) return cur;
    if (Object.prototype.hasOwnProperty.call(cur, "data")) { cur = cur.data; continue; }
    break;
  }
  return cur || {};
}

function statusOf(r) {
  let cur = r;
  for (let i = 0; i < 5 && cur && typeof cur === "object"; i++) {
    if (Object.prototype.hasOwnProperty.call(cur, "logged_in")) return cur;
    cur = cur.data;
  }
  return {};
}

async function postPlugin(endpoint, body) {
  try {
    const raw = await bridge.apiPost(endpoint, body);
    const r = unwrap(raw);
    if (Array.isArray(r)) return { success: true, data: r };
    if (r && typeof r === "object") {
      if (Object.prototype.hasOwnProperty.call(r, "success")) return r;
      return { success: true, data: r };
    }
    return { success: false, message: "接口返回格式异常" };
  } catch (e) {
    return { success: false, message: e.message || String(e) };
  }
}

async function getPlugin(endpoint, params) {
  let last = null;
  for (let i = 0; i < 3; i++) {
    try {
      const raw = await bridge.apiGet(endpoint, params);
      const r = unwrap(raw);
      if (Array.isArray(r)) return { success: true, data: r };
      if (r && typeof r === "object") {
        if (Object.prototype.hasOwnProperty.call(r, "success")) {
          if (r.success !== false) return r;
          last = r;
        } else if (Object.prototype.hasOwnProperty.call(r, "logged_in")) {
          return r;
        } else {
          // bridge 可能已经把插件响应的 data 层拆掉了
          return { success: true, data: r };
        }
      } else {
        last = { success: false, message: "接口返回格式异常" };
      }
    } catch (e) {
      last = { success: false, message: e.message || String(e) };
    }
    if (i < 2) await new Promise(resolve => setTimeout(resolve, 400 * (i + 1)));
  }
  return last || { success: false, message: "接口无响应" };
}

async function loadStatus() {
  try {
    const r = await getPlugin("status");
    const s = statusOf(r);
    const badge = $("badge");
    const loggedIn = !!s.logged_in;
    const ready = s.ready !== false;
    badge.textContent = !loggedIn ? "未登录" : (ready ? "已登录" : "凭证不完整");
    badge.className = "badge " + (loggedIn && ready ? "on" : "off");
    $("status").innerHTML = loggedIn
      ? `<div class="kv"><span>UIN</span><b>${esc(s.uin)}</b></div>
         <div class="kv"><span>开发者</span><b>${esc(s.developer_id)}</b></div>
         <div class="kv"><span>AppID</span><b>${esc(s.appid || '未绑定')}</b></div>
         <div class="kv"><span>登录时间</span><b>${esc(s.saved_at)}</b></div>
         ${ready ? "" : '<div class="kv"><span>提示</span><b>新版凭证不完整，请重新扫码登录</b></div>'}`
      : "尚未登录。请在机器人私聊中发送 <code>q登录</code> 扫码，或在下方点击扫码登录查看提示。";
    if (loggedIn) { loadBots(); loadDevelopers(); }
  } catch (e) {
    $("status").textContent = "加载失败：" + e.message;
  }
}

async function loadBots() {
  try {
    const r = await getPlugin("bots");
    if (!r.success) { $("bots").textContent = r.message || "读取失败"; return; }
    const bots = r.data || [];
    $("bots").innerHTML = bots.length
      ? bots.map(b => `<div class="bot"><span class="bot-name">${esc(b.name)}</span><code>${esc(b.appid)}</code><span class="bot-status">${esc(b.status)}</span></div>`).join("")
      : "暂无机器人";
    const picker = $("bot-picker");
    picker.innerHTML = bots.length
      ? bots.map(b => `<option value="${esc(b.appid)}">${esc(b.name)} · ${esc(b.appid)}</option>`).join("")
      : '<option value="">暂无机器人</option>';
    currentAppid = r.current_appid || (bots.find(b => b.appid) || {}).appid || "";
    currentBotName = (bots.find(b => b.appid === currentAppid) || {}).name || "";
    if (currentAppid) picker.value = currentAppid;
  } catch (e) { $("bots").textContent = "加载失败：" + e.message; }
}

async function loadDevelopers() {
  try {
    const r = await getPlugin("developers");
    const picker = $("dev-picker");
    if (!r.success) { picker.innerHTML = `<option value="">${esc(r.message || "读取失败")}</option>`; return; }
    const devs = r.data || [];
    picker.innerHTML = devs.length
      ? devs.map(d => `<option value="${d.index}">主体${d.index}${d.current ? "（当前）" : ""}</option>`).join("")
      : '<option value="">无主体</option>';
    const cur = devs.find(d => d.current);
    if (cur) picker.value = String(cur.index);
  } catch (e) { $("dev-picker").innerHTML = '<option value="">加载失败</option>'; }
}

function renderChart(rows) {
  const chart = $("chart");
  const table = $("dau-table");
  if (!rows || !rows.length) { chart.textContent = "暂无数据"; table.innerHTML = ""; return; }
  const key = currentSrc === "backend" ? "dau" : "dau";
  const vals = rows.map(r => Number(r[key]) || 0);
  const max = Math.max(...vals, 1);
  chart.innerHTML = rows.map((r, i) => {
    const h = Math.max(4, Math.round(vals[i] / max * 100));
    return `<div class="bar-wrap" title="${esc(r.date)}: ${vals[i]}"><div class="bar" style="height:${h}%"></div><span>${esc(String(r.date).slice(5))}</span></div>`;
  }).join("");
  const cols = currentSrc === "backend"
    ? ["date", "dau", "messages", "groups", "friends"]
    : ["date", "dau", "groups", "messages"];
  const labels = { date: "日期", dau: currentSrc === "backend" ? "上行人数(DAU)" : "活跃用户(DAU)", messages: "消息量", groups: "群数", friends: "好友数" };
  table.innerHTML = `<thead><tr>${cols.map(c => `<th>${labels[c]}</th>`).join("")}</tr></thead><tbody>${rows.map(r => `<tr>${cols.map(c => `<td>${esc(r[c])}</td>`).join("")}</tr>`).join("")}</tbody>`;
}

async function loadDau() {
  const days = $("days").value;
  const src = currentSrc === "backend" ? "backend-dau" : "local-dau";
  const params = { days };
  if (currentSrc === "backend" && currentAppid) params.appid = currentAppid;
  $("src-note").textContent = currentSrc === "backend"
    ? `来源：QQ 开放平台运营数据（上行消息人数） · ${esc(currentBotName || "当前机器人")}`
    : "来源：本插件本地消息事件统计（去重用户数）";
  try {
    const r = await getPlugin(src, params);
    if (!r.success) { $("chart").textContent = r.message; return; }
    if (r.appid) currentAppid = r.appid;
    if (r.bot_name) currentBotName = r.bot_name;
    renderChart(r.data);
  } catch (e) { $("chart").textContent = "加载失败：" + e.message; }
}

let usageDays = 7;
let lastUsage = null;

async function loadUsage() {
  const daysEl = $("usage-days");
  usageDays = parseInt((daysEl && daysEl.value) || "7", 10) || 7;
  try {
    const r = await getPlugin("usage", { days: usageDays });
    if (!r.success) { $("usage").textContent = "加载失败"; return; }
    const d = r.data || {};
    lastUsage = d;
    if (!d.ranking || !d.ranking.length) {
      $("usage").textContent = "暂无使用记录";
      ["usage-trend", "usage-hourly", "usage-weekday", "usage-users", "usage-groups"].forEach(k => { $(k).textContent = "-"; });
      return;
    }
    renderKpi(d);
    renderTrend(d.trend || []);
    renderHourly(d.hourly || {}, d.peak_hour);
    renderWeekday(d.weekday || {});
    renderRanking(d.ranking);
    renderUsers(d.active_users || []);
    renderGroups(d.top_groups || []);
  } catch (e) {
    $("usage").textContent = "加载失败：" + e.message;
  }
}

function renderKpi(d) {
  $("kpi-total").textContent = d.total || 0;
  $("kpi-users").textContent = d.total_users || 0;
  $("kpi-repeat").textContent = d.repeat_users || 0;
  $("kpi-peak").textContent = d.peak_hour !== undefined && d.peak_hour !== ""
    ? String(d.peak_hour).padStart(2, "0") + ":00" : "-";
}

function renderTrend(trend) {
  if (!trend.length) { $("usage-trend").textContent = "-"; return; }
  const max = Math.max(...trend.map(t => t.count), 1);
  const bars = trend.map(t => {
    const h = Math.round((t.count / max) * 100);
    return `<div class="bar-col" title="${t.date}: ${t.count} 次">
      <div class="bar-fill" style="height:${Math.max(h, 2)}%"></div>
      <span class="bar-lbl">${t.date.slice(5)}</span></div>`;
  }).join("");
  $("usage-trend").innerHTML = `<div class="bar-wrap">${bars}</div>`;
}

function renderHourly(hourly, peak) {
  const max = Math.max(...Object.values(hourly), 1);
  let html = "";
  for (let h = 0; h < 24; h++) {
    const v = hourly[String(h)] || 0;
    const pct = Math.round((v / max) * 100);
    const hot = String(h) === String(peak) && v > 0;
    html += `<div class="hour-cell${hot ? " hot" : ""}" title="${String(h).padStart(2, "0")}:00 · ${v} 次">
      <div class="hour-bar" style="height:${Math.max(pct, 2)}%"></div>
      <span class="hour-lbl">${h}</span></div>`;
  }
  $("usage-hourly").innerHTML = html;
}

function renderWeekday(weekday) {
  const names = ["一", "二", "三", "四", "五", "六", "日"];
  const max = Math.max(...Object.values(weekday), 1);
  $("usage-weekday").innerHTML = names.map((n, i) => {
    const v = weekday[String(i)] || 0;
    const pct = Math.round((v / max) * 100);
    return `<div class="hour-cell" title="周${n} · ${v} 次">
      <div class="hour-bar" style="height:${Math.max(pct, 2)}%"></div>
      <span class="hour-lbl">${n}</span></div>`;
  }).join("");
}

function renderRanking(ranking) {
  const max = ranking[0].total || 1;
  $("usage").innerHTML = ranking.slice(0, 12).map(x =>
    `<div class="usage-row"><span class="usage-name">${esc(x.command)}</span>
      <div class="usage-bar"><i style="width:${Math.round(x.total / max * 100)}%"></i></div>
      <span class="usage-num">${x.total} <small>今日${x.today} · ${x.users}人</small></span></div>`
  ).join("");
}

function renderUsers(users) {
  if (!users.length) { $("usage-users").textContent = "-"; return; }
  $("usage-users").innerHTML = users.slice(0, 5).map((u, i) =>
    `<div class="usage-row"><span class="usage-name">${i + 1}. <code>${esc(u.short)}…</code></span>
      <span class="usage-num">${u.count} 次 <small>${u.distinct_commands} 种功能</small></span></div>`
  ).join("");
}

function renderGroups(groups) {
  if (!groups.length) { $("usage-groups").textContent = "-"; return; }
  $("usage-groups").innerHTML = groups.slice(0, 5).map((g, i) =>
    `<div class="usage-row"><span class="usage-name">${i + 1}. <code>${esc(g.group)}…</code></span>
      <span class="usage-num">${g.count} 次</span></div>`
  ).join("");
}

async function runUsageAI() {
  const box = $("usage-ai-out");
  const btn = $("btn-usage-ai");
  box.hidden = false;
  box.textContent = "正在分析，请稍候…";
  btn.disabled = true;
  try {
    const r = await postPlugin("usage/ai", { days: usageDays });
    box.textContent = r.success ? (r.text || "模型没有返回内容") : ("分析失败：" + (r.error || "未知错误"));
  } catch (e) {
    box.textContent = "分析失败：" + e.message;
  } finally {
    btn.disabled = false;
  }
}

let bcTargets = { users: 0, groups: 0 };

function inlineMd(text) {
  return esc(text)
    .replace(/\*\*(.+?)\*\*/g, "<b>$1</b>")
    .replace(/`([^`]+)`/g, "<code>$1</code>");
}

function renderMarkdownPreview(src) {
  const lines = String(src || "").split("\n");
  const out = [];
  let inList = false;
  for (const raw of lines) {
    const line = raw.trimEnd();
    const list = line.match(/^\s*[-*]\s+(.*)$/);
    if (list) {
      if (!inList) { out.push("<ul>"); inList = true; }
      out.push(`<li>${inlineMd(list[1])}</li>`);
      continue;
    }
    if (inList) { out.push("</ul>"); inList = false; }
    if (/^###\s+/.test(line)) { out.push(`<h3>${inlineMd(line.replace(/^###\s+/, ""))}</h3>`); continue; }
    if (/^##\s+/.test(line)) { out.push(`<h2>${inlineMd(line.replace(/^##\s+/, ""))}</h2>`); continue; }
    if (/^#\s+/.test(line)) { out.push(`<h1>${inlineMd(line.replace(/^#\s+/, ""))}</h1>`); continue; }
    if (/^>\s?/.test(line)) { out.push(`<blockquote>${inlineMd(line.replace(/^>\s?/, ""))}</blockquote>`); continue; }
    if (!line) { out.push("<br>"); continue; }
    out.push(`<p>${inlineMd(line)}</p>`);
  }
  if (inList) out.push("</ul>");
  return out.join("");
}

async function loadBroadcastTargets() {
  const r = await getPlugin("broadcast/targets");
  if (!r.success) {
    $("bc-targets").textContent = "读取广播目标失败：" + (r.message || "未知错误");
    return;
  }
  bcTargets = r.data || {};
  $("bc-targets").textContent = `可发送：${bcTargets.users || 0} 个私聊用户 / ${bcTargets.groups || 0} 个群（仅已记录会话）`;
}

function broadcastSelection() {
  const users = $("bc-users").checked ? (bcTargets.users || 0) : 0;
  const groups = $("bc-groups").checked ? (bcTargets.groups || 0) : 0;
  return { users, groups, total: users + groups };
}

function previewBroadcast() {
  const ta = $("bc-content");
  const content = ta.value;
  $("bc-count").textContent = `${content.length} 字`;

  const box = $("bc-live-preview");
  if (!box) return;

  if (!content.trim() && !bcButtonRows.length) {
    box.innerHTML = '<span class="hint">左边输入内容后，这里会实时显示效果</span>';
    return;
  }
  let html = content.trim()
    ? `<div class="md-preview">${renderMarkdownPreview(content)}</div>`
    : "";
  if (bcButtonRows.length) {
    html += `<div class="mb-preview-btns">${bcButtonRows.flat().map(b =>
      `<span class="mb-preview-btn st${esc(b.style)}">${esc(b.label || "（未命名）")}</span>`
    ).join("")}</div>`;
  }
  box.innerHTML = html;
}

async function sendBroadcast() {
  const content = $("bc-content").value;
  if (!content.trim() && !bcButtonRows.length) {
    $("bc-result").textContent = "请先输入广播内容或添加按钮";
    return;
  }
  const sel = broadcastSelection();
  if (!sel.total) { $("bc-result").textContent = "当前没有可发送的已知会话"; return; }
  if (!confirm(`确认广播给 ${sel.users} 个私聊用户、${sel.groups} 个群？`)) return;
  $("bc-result").textContent = "发送中…";
  const r = await postPlugin("broadcast/send", {
    content,
    users: $("bc-users").checked,
    groups: $("bc-groups").checked,
    confirm: true,
    buttons: bcButtonRows.flat(),
  });
  if (!r.success) { $("bc-result").textContent = "广播失败：" + (r.message || "未知错误"); return; }
  const d = r.data || {};
  const errors = (d.errors || []).length ? `<br><small>${esc(d.errors.join("；"))}</small>` : "";
  $("bc-result").innerHTML = `✅ 已发送 <b>${d.sent || 0}</b> / ${d.total || 0}，失败 ${d.failed || 0}${errors}`;
}

$("btn-refresh-status").addEventListener("click", async () => {
  $("status").textContent = "同步中…";
  await loadStatus();
});
$("bc-content").addEventListener("input", previewBroadcast);
$("btn-bc-send").addEventListener("click", sendBroadcast);
$("bc-users").addEventListener("change", previewBroadcast);
$("bc-groups").addEventListener("change", previewBroadcast);
$("btn-refresh").addEventListener("click", () => { loadDau(); loadUsage(); });
$("btn-usage-refresh").addEventListener("click", loadUsage);
$("btn-usage-ai").addEventListener("click", runUsageAI);
$("usage-days").addEventListener("change", loadUsage);
$("days").addEventListener("change", loadDau);
$("bot-picker").addEventListener("change", (e) => {
  currentAppid = e.target.value || "";
  const opt = e.target.selectedOptions[0];
  currentBotName = opt ? String(opt.textContent).split(" · ")[0] : "";
  loadDau();
});

/* ── 广播按钮编辑器 ──
 * 数据结构复用 astrbot_plugin_qqofficial_buttons 的 preset["rows"]：
 *   {id, label, visited_label, style, action:{type,value}, permission}
 */
const BC_ACTION_TYPES = [
  ["callback_command", "回调指令（点了执行指令）"],
  ["link", "打开链接"],
  ["command", "发送指令"],
  ["send_text", "自动回复文本"],
];

const BC_STYLES = [[0, "白底"], [1, "蓝色"], [3, "红色"], [4, "灰色"]];

// 二维数组：[[btn, btn], [btn]]
let bcButtonRows = [];

function bcNewId(i) {
  return "bc" + Date.now().toString(36).slice(-4) + i;
}

function bcAddButton() {
  if (!bcButtonRows.length || bcButtonRows[bcButtonRows.length - 1].length >= 3) {
    bcButtonRows.push([]);
  }
  const row = bcButtonRows[bcButtonRows.length - 1];
  row.push({
    id: bcNewId(bcButtonRows.flat().length),
    label: "",
    visited_label: "",
    style: 1,
    action: { type: "callback_command", value: "" },
    permission: { type: 2, user_ids: [], role_ids: [] },
  });
  bcRenderButtons();
  previewBroadcast();
}

function bcRenderButtons() {
  const box = $("bc-btn-list");
  if (!box) return;
  if (!bcButtonRows.length) {
    box.innerHTML = '<span class="hint">还没有按钮。点「＋ 添加按钮」可以给这条广播加可点击的按钮。</span>';
    return;
  }
  let html = "";
  bcButtonRows.forEach((row, ri) => {
    html += `<div class="bc-row"><span class="bc-row-tag">第${ri + 1}行</span>`;
    row.forEach((b, bi) => {
      const typeOpts = BC_ACTION_TYPES.map(
        ([v, t]) => `<option value="${v}"${b.action.type === v ? " selected" : ""}>${t}</option>`
      ).join("");
      const styleOpts = BC_STYLES.map(
        ([v, t]) => `<option value="${v}"${Number(b.style) === v ? " selected" : ""}>${t}</option>`
      ).join("");
      html += `<div class="bc-card">
        <input class="bc-in" data-ri="${ri}" data-bi="${bi}" data-f="label"
               placeholder="按钮文字" maxlength="20" value="${esc(b.label)}">
        <input class="bc-in" data-ri="${ri}" data-bi="${bi}" data-f="visited"
               placeholder="点后文字（可空）" maxlength="20" value="${esc(b.visited_label)}">
        <select class="bc-in" data-ri="${ri}" data-bi="${bi}" data-f="type">${typeOpts}</select>
        <input class="bc-in" data-ri="${ri}" data-bi="${bi}" data-f="value"
               placeholder="${b.action.type === "link" ? "https:// 开头" : "动作内容"}"
               value="${esc(b.action.value)}">
        <select class="bc-in" data-ri="${ri}" data-bi="${bi}" data-f="style">${styleOpts}</select>
        <button class="bc-del" data-ri="${ri}" data-bi="${bi}">删除</button>
      </div>`;
    });
    html += "</div>";
  });
  box.innerHTML = html;
  bcBindButtonInputs();
}

function bcBindButtonInputs() {
  document.querySelectorAll("#bc-btn-list .bc-in").forEach(el => {
    el.addEventListener("input", bcOnFieldChange);
    el.addEventListener("change", bcOnFieldChange);
  });
  document.querySelectorAll("#bc-btn-list .bc-del").forEach(el => {
    el.addEventListener("click", () => {
      const ri = +el.dataset.ri, bi = +el.dataset.bi;
      bcButtonRows[ri].splice(bi, 1);
      if (!bcButtonRows[ri].length) bcButtonRows.splice(ri, 1);
      bcRenderButtons();
      previewBroadcast();
    });
  });
}

function bcOnFieldChange(e) {
  const el = e.target;
  const ri = +el.dataset.ri, bi = +el.dataset.bi, f = el.dataset.f;
  const b = bcButtonRows[ri] && bcButtonRows[ri][bi];
  if (!b) return;
  if (f === "label") b.label = el.value;
  else if (f === "visited") b.visited_label = el.value;
  else if (f === "type") { b.action.type = el.value; bcRenderButtons(); }
  else if (f === "value") b.action.value = el.value;
  else if (f === "style") b.style = Number(el.value);
  previewBroadcast();
}

/* ── 页面标签切换 ── */
function switchPanel(name) {
  document.querySelectorAll(".panel").forEach(el => {
    el.classList.toggle("active", el.id === name);
  });
  document.querySelectorAll(".ptab").forEach(el => {
    el.classList.toggle("active", el.dataset.panel === name);
  });
  try { localStorage.setItem("qqdash_panel", name); } catch (e) {}
}

document.querySelectorAll(".ptab").forEach(btn => {
  btn.addEventListener("click", () => switchPanel(btn.dataset.panel));
});

// 恢复上次停留的页面
try {
  const savedPanel = localStorage.getItem("qqdash_panel");
  if (savedPanel && document.getElementById(savedPanel)) switchPanel(savedPanel);
} catch (e) {}

/* ── Markdown 快捷插入 ── */
function mbInsertAtCursor(text) {
  const ta = $("bc-content");
  if (!ta) return;
  const start = ta.selectionStart ?? ta.value.length;
  const end = ta.selectionEnd ?? ta.value.length;
  ta.value = ta.value.slice(0, start) + text + ta.value.slice(end);
  const caret = start + text.length;
  ta.selectionStart = ta.selectionEnd = caret;
  ta.focus();
  previewBroadcast();
}

function mbInsert(kind) {
  const ta = $("bc-content");
  if (!ta) return;
  const sel = ta.value.slice(ta.selectionStart ?? 0, ta.selectionEnd ?? 0);
  const map = {
    h2: () => "## " + (sel || "标题") + "\n",
    bold: () => "**" + (sel || "加粗") + "**",
    italic: () => "*" + (sel || "斜体") + "*",
    code: () => "`" + (sel || "代码") + "`",
    quote: () => "> " + (sel || "引用") + "\n",
    divider: () => "\n---\n",
    list: () => "- " + (sel || "列表项") + "\n",
    at: () => {
      const uid = prompt("要 @ 的用户 openid（可留空占位）", "");
      return uid === null ? null : "<@" + (uid || "openid") + ">";
    },
    link: () => {
      const url = prompt("链接地址（https:// 开头）", "https://");
      return url ? "[" + (sel || "链接") + "](" + url + ")" : null;
    },
    image: () => {
      const url = prompt("图片地址（https:// 开头）", "https://");
      if (!url) return null;
      const w = prompt("宽度 px（可留空）", "300");
      return `![图片${w ? " #" + w + "px" : ""}](${url})`;
    },
  };
  const fn = map[kind];
  if (!fn) return;
  const out = fn();
  if (out !== null && out !== undefined) mbInsertAtCursor(out);
}

document.querySelectorAll(".mb-btn").forEach(btn => {
  btn.addEventListener("click", () => mbInsert(btn.dataset.ins));
});

$("btn-bc-add") && $("btn-bc-add").addEventListener("click", bcAddButton);
$("btn-bc-clear") && $("btn-bc-clear").addEventListener("click", () => {
  if (!confirm("清空广播内容和按钮？")) return;
  $("bc-content").value = "";
  bcButtonRows = [];
  bcRenderButtons();
  previewBroadcast();
});

document.querySelectorAll(".tab").forEach(tab => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach(t => t.classList.remove("active"));
    tab.classList.add("active");
    currentSrc = tab.dataset.src;
    loadDau();
  });
});

$("btn-logout").addEventListener("click", async () => {
  stopLoginPoll();
  $("login-qr").hidden = true;
  await postPlugin("logout", {});
  await loadStatus();
});

$("btn-switch-dev").addEventListener("click", async () => {
  const index = Number($("dev-picker").value || 0);
  if (!index) { $("status").textContent = "请先选择主体序号"; return; }
  try {
    const r = await postPlugin("switch-developer", { index });
    if (!r.success) { $("status").textContent = r.message || "切换失败"; return; }
    await loadStatus();
    await loadBots();
    await loadDau();
  } catch (e) { $("status").textContent = "切换失败：" + e.message; }
});

function stopLoginPoll() {
  if (loginPollTimer) {
    clearInterval(loginPollTimer);
    loginPollTimer = null;
  }
}

async function pollWebLogin() {
  const r = await getPlugin("login/poll");
  if (!r.success) {
    stopLoginPoll();
    $("login-qr").hidden = true;
    $("login-tip").textContent = "登录失败：" + (r.message || "二维码已失效，请重新获取");
    return;
  }
  const status = (r.data && r.data.status) || r.status || "waiting";
  if (status === "logged_in") {
    stopLoginPoll();
    $("login-qr").hidden = true;
    $("login-tip").textContent = "登录成功，正在刷新状态…";
    await loadStatus();
    await loadBots();
    await loadDevelopers();
  } else if (status === "selecting") {
    $("login-tip").textContent = "已扫码，正在选择开发者主体…";
  } else if (status === "failed") {
    stopLoginPoll();
    $("login-qr").hidden = true;
    $("login-tip").textContent = "登录失败，请重新获取二维码";
  } else {
    $("login-tip").textContent = "等待扫码…二维码 5 分钟内有效";
  }
}

async function startWebLogin() {
  stopLoginPoll();
  $("login-tip").hidden = false;
  $("login-tip").textContent = "正在获取二维码…";
  $("login-qr").hidden = true;
  $("login-qr").innerHTML = "";
  const r = await postPlugin("login/start", {});
  if (!r.success) {
    $("login-tip").textContent = "获取二维码失败：" + (r.message || "未知错误");
    return;
  }
  const img = (r.data && r.data.qr_image) || r.qr_image;
  if (!img) {
    $("login-tip").textContent = "获取二维码失败：接口没有返回图片";
    return;
  }
  $("login-qr").hidden = false;
  $("login-qr").innerHTML = `<img src="${esc(img)}" alt="QQ 开放平台登录二维码"><p>用手机 QQ 扫码，登录会自动完成</p>`;
  $("login-tip").textContent = "等待扫码…二维码 5 分钟内有效";
  loginPollTimer = setInterval(pollWebLogin, 2000);
}

$("btn-login").addEventListener("click", startWebLogin);

$("btn-send-md").addEventListener("click", async () => {
  const content = $("md-content").value.trim();
  if (!content) { $("md-result").textContent = "请先输入内容"; return; }
  // WebUI 只做内容预览与提示，实际发送走指令（避免凭证与发送权限暴露给浏览器）
  $("md-result").innerHTML = `<b>指令预览</b>（复制到机器人私聊/群聊发送）：<pre>${esc("qmd " + content)}</pre>`;
});

await loadStatus();
await loadDau();
await loadUsage();
await loadBroadcastTargets();
previewBroadcast();

// 凭证可能在私聊扫码后更新，页面保持可见时自动同步登录态
setInterval(() => { if (!document.hidden) loadStatus(); }, 5000);
