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
    bindRankingControls();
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

let _rankingAll = [];
let _rankingShown = 1e9;   // 默认全部显示，低频指令（如抽老婆）也能直接看到

function renderRanking(ranking) {
  // 只显示「真实触发过」的指令：total > 0。
  // 没触发过的不占榜单位置，触发了就自动出现，不会被高频指令挤掉。
  _rankingAll = (ranking || []).filter(x => (x.total || 0) > 0);
  const box = $("usage");
  if (!box) return;
  const keyword = ($("usage-search")?.value || "").trim().toLowerCase();
  const matched = keyword
    ? _rankingAll.filter(x => String(x.command).toLowerCase().includes(keyword))
    : _rankingAll;

  if (!matched.length) {
    box.innerHTML = `<div class="empty-hint">${keyword ? "没有匹配的指令" : "暂无指令调用记录"}</div>`;
    updateRankingMore(0, 0, !!keyword);
    return;
  }

  const max = _rankingAll[0].total || 1;
  const total = matched.reduce((s, x) => s + (x.total || 0), 0);
  box.innerHTML = matched.map((x, i) => {
    const pct = Math.round((x.total || 0) / max * 100);
    const share = total ? Math.round((x.total || 0) / total * 100) : 0;
    return `<div class="usage-row">
      <span class="usage-name"><b class="usage-rank">${i + 1}</b>${esc(x.command)}</span>
      <div class="usage-bar"><i style="width:${pct}%"></i></div>
      <span class="usage-num">${x.total} <small>今日 ${x.today} · ${x.users} 人 · ${share}%</small></span>
    </div>`;
  }).join("");
  updateRankingMore(matched.length, matched.length, !!keyword);
}

function updateRankingMore(total, shown, searching) {
  const btn = $("usage-more");
  if (!btn) return;
  if (searching || shown >= total) { btn.style.display = "none"; return; }
  btn.style.display = "";
  btn.textContent = `显示全部（共 ${total} 项，当前 ${shown}）`;
}

function bindRankingControls() {
  const more = $("usage-more");
  if (more && !more._bound) {
    more._bound = true;
    more.addEventListener("click", () => {
      _rankingShown = _rankingAll.length;
      renderRanking(_rankingAll);
    });
  }
  const search = $("usage-search");
  if (search && !search._bound) {
    search._bound = true;
    search.addEventListener("input", () => renderRanking(_rankingAll));
  }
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

/* ── 数据总览 ── */
async function loadOverview() {
  const box = $("ov-table");
  if (box) { box.querySelector("thead").innerHTML = ""; box.querySelector("tbody").innerHTML = ""; }
  const days = $("ov-days")?.value || 7;
  const r = await getPlugin("overview", { days });
  if (!r || !r.success) {
    $("ov-dau").textContent = "—"; $("ov-up").textContent = "—";
    $("ov-groups").textContent = "—"; $("ov-friends").textContent = "—";
    if (box) box.querySelector("tbody").innerHTML =
      `<tr><td class="empty-hint">${esc(r?.error || "获取失败")}</td></tr>`;
    return;
  }
  const d = r.data || {};
  $("ov-dau").textContent = d.avg_dau ?? "—";
  $("ov-up").textContent = d.total_up ?? "—";
  $("ov-groups").textContent = d.current_groups ?? "—";
  $("ov-friends").textContent = d.current_friends ?? "—";
  const rows = d.rows || [];
  if (box) {
    box.querySelector("thead").innerHTML =
      "<tr><th>日期</th><th>上行消息</th><th>上行人数</th><th>下行消息</th><th>新增群组</th><th>新增好友</th></tr>";
    box.querySelector("tbody").innerHTML = rows.length
      ? rows.map(x => `<tr><td>${esc(x.date)}</td><td>${x.up_messages}</td><td>${x.up_users}</td>
          <td>${x.down_messages}</td><td>${x.new_groups}</td><td>${x.new_friends}</td></tr>`).join("")
      : `<tr><td colspan="6" class="empty-hint">暂无数据</td></tr>`;
  }
}

/* ── 平台通知 ── */
async function loadNotifications() {
  const box = $("noti-list");
  if (!box) return;
  box.textContent = "加载中…";
  const r = await getPlugin("notifications", {});
  if (!r || !r.success) { box.textContent = r?.error || "获取失败"; return; }
  const list = r.data || [];
  box.innerHTML = list.length
    ? list.map(n => `<div class="noti-item"><div class="noti-title">${esc(n.title || n.type || "通知")}</div>
        <div class="noti-content">${esc(n.content || "")}</div>
        <div class="noti-time">${esc(n.send_time || "")}</div></div>`).join("")
    : `<div class="empty-hint">暂无通知</div>`;
}

/* ── IP 白名单 ── */
async function loadWhitelist() {
  const box = $("white-list");
  if (!box) return;
  box.textContent = "加载中…";
  const r = await getPlugin("whitelist", {});
  if (!r || !r.success) { box.textContent = r?.error || "获取失败"; return; }
  const list = r.data || [];
  box.innerHTML = list.length
    ? list.map(x => `<div class="usage-row"><span class="usage-name"><code>${esc(x.ip)}</code></span>
        <span class="usage-num"><small>${esc(x.description || "")}</small></span></div>`).join("")
    : `<div class="empty-hint">暂无白名单 IP</div>`;
}

/* ── 事件订阅 ── */
async function loadEvents() {
  const box = $("events-list");
  if (!box) return;
  box.textContent = "加载中…";
  const r = await getPlugin("events", {});
  if (!r || !r.success) { box.textContent = r?.error || "获取失败"; return; }
  const list = r.data || [];
  box.innerHTML = list.length
    ? list.map(x => {
        const name = typeof x === "string" ? x : (x.name || x.event_name || JSON.stringify(x));
        const sub = typeof x === "object" && x.subscribed !== undefined ? (x.subscribed ? "已订阅" : "未订阅") : "";
        return `<div class="usage-row"><span class="usage-name">${esc(name)}</span>
          <span class="usage-num"><small>${esc(sub)}</small></span></div>`;
      }).join("")
    : `<div class="empty-hint">暂无事件</div>`;
}

function bindOverviewTabs() {
  const pairs = [
    ["btn-ov-refresh", loadOverview],
    ["btn-noti-refresh", loadNotifications],
    ["btn-white-refresh", loadWhitelist],
    ["btn-events-refresh", loadEvents],
  ];
  pairs.forEach(([id, fn]) => {
    const el = $(id);
    if (el && !el._bound) { el._bound = true; el.addEventListener("click", fn); }
  });
  // 切到对应 Tab 时按需加载，避免一次性请求太多
  document.querySelectorAll(".ptab").forEach(btn => {
    if (btn._ovBound) return;
    btn._ovBound = true;
    btn.addEventListener("click", () => {
      const p = btn.dataset.panel;
      if (p === "p-overview") loadOverview();
      else if (p === "p-noti") loadNotifications();
      else if (p === "p-white") loadWhitelist();
      else if (p === "p-events") loadEvents();
    });
  });
}
bindOverviewTabs();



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
