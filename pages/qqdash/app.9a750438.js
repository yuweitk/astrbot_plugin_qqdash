const bridge = window.AstrBotPluginPage;
const $ = (id) => document.getElementById(id);
await bridge.ready();

let usageDays = 7;
let lastUsage = {};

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

function renderRanking(ranking) {
  // 只显示「真实触发过」的指令：total > 0。
  // 指令 / 按钮 / 关键词 / 其它 统一上榜，不因归类不同而被隐藏。
  _rankingAll = (ranking || []).filter(x => (x.total || 0) > 0);
  const box = $("usage");
  if (!box) return;
  const keyword = ($("usage-search")?.value || "").trim().toLowerCase();
  const cat = $("usage-cat")?.value || "";
  let matched = _rankingAll;
  if (cat) matched = matched.filter(x => (x.category || "指令") === cat);
  if (keyword) matched = matched.filter(x => String(x.command).toLowerCase().includes(keyword));

  if (!matched.length) {
    box.innerHTML = `<div class="empty-hint">${keyword || cat ? "没有匹配的指令" : "暂无指令调用记录"}</div>`;
    return;
  }

  const max = _rankingAll[0].total || 1;
  const total = matched.reduce((s, x) => s + (x.total || 0), 0);
  box.innerHTML = matched.map((x, i) => {
    const pct = Math.round((x.total || 0) / max * 100);
    const share = total ? Math.round((x.total || 0) / total * 100) : 0;
    const tag = x.category && x.category !== "指令"
      ? `<span class="usage-tag tag-${x.category}">${esc(x.category)}</span>` : "";
    const peak = x.peak_hour !== "" && x.peak_hour !== undefined && x.peak_hour !== null
      ? `${x.peak_hour}时` : "—";
    return `<div class="usage-row">
      <span class="usage-name"><b class="usage-rank">${i + 1}</b>${tag}${esc(x.command)}</span>
      <div class="usage-bar"><i style="width:${pct}%"></i></div>
      <span class="usage-num">${x.total} 次</span>
      <span class="usage-meta">今日 ${x.today} · ${x.users} 人 · ${x.active_days || 0} 天 · 峰值 ${peak} · ${share}%</span>
    </div>`;
  }).join("");
}

function bindRankingControls() {
  const search = $("usage-search");
  if (search && !search._bound) {
    search._bound = true;
    search.addEventListener("input", () => renderRanking(_rankingAll));
  }
  const cat = $("usage-cat");
  if (cat && !cat._bound) {
    cat._bound = true;
    cat.addEventListener("change", () => renderRanking(_rankingAll));
  }
}

function renderUsers(users) {
  if (!users.length) { $("usage-users").textContent = "-"; return; }
  $("usage-users").innerHTML = users.slice(0, 5).map((u, i) =>
    `<div class="usage-row"><span class="usage-name">${i + 1}. <code class="ld-rank-id" title="${esc(u.user || u.short)}">${esc(u.user || u.short)}</code></span>
      <span class="usage-num">${u.count} 次 <small>${u.distinct_commands} 种功能</small></span></div>`
  ).join("");
  bindLdCopy();
}

function renderGroups(groups) {
  if (!groups.length) { $("usage-groups").textContent = "-"; return; }
  $("usage-groups").innerHTML = groups.slice(0, 5).map((g, i) =>
    `<div class="usage-row"><span class="usage-name">${i + 1}. <code class="ld-rank-id" title="${esc(g.group)}">${esc(g.group)}</code></span>
      <span class="usage-num">${g.count} 次</span></div>`
  ).join("");
  bindLdCopy();
}

// 统计面板的交互绑定（刷新、区间切换）
function bindUsageControls() {
  const refresh = $("btn-usage-refresh");
  if (refresh && !refresh._bound) {
    refresh._bound = true;
    refresh.addEventListener("click", () => loadUsage());
  }
  const daysSel = $("usage-days");
  if (daysSel && !daysSel._bound) {
    daysSel._bound = true;
    daysSel.addEventListener("change", () => loadUsage());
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

/* ── WebUI 登录 / 登出（对齐 Elaina：顶部登录态 + 扫码弹窗）── */
let _webLoginTimer = null;

async function refreshLoginBar() {
  try {
    const r = await getPlugin("status");
    // 桥接层可能把 logged_in 提到顶层，也可能保留在 data 里，两处都要读
    const d = r?.data || {};
    const logged = !!(d.logged_in ?? r?.logged_in);
    const uin = d.uin ?? r?.uin ?? "";
    const badge = $("badge");
    if (badge) {
      badge.textContent = logged ? `已登录 · ${uin}` : "未登录";
      badge.className = "badge " + (logged ? "on" : "off");
    }
    const lb = $("btn-web-login");
    const lo = $("btn-web-logout");
    if (lb) lb.hidden = logged;
    if (lo) lo.hidden = !logged;
  } catch (e) {
    const badge = $("badge");
    if (badge) { badge.textContent = "未登录"; badge.className = "badge off"; }
  }
}

function stopWebLoginPoll() {
  if (_webLoginTimer) { clearInterval(_webLoginTimer); _webLoginTimer = null; }
}

function closeWebLogin() {
  // 只隐藏弹窗，不停止轮询：
  // 用户可能先关掉弹窗再去扫码，若此时停掉轮询，
  // 登录成功后顶部状态栏不会更新（表现为「扫码了但还是未登录」）。
  const m = $("web-login-qr");
  if (m) m.hidden = true;
}

async function startWebLogin() {
  const modal = $("web-login-qr");
  const img = $("web-login-img");
  const tip = $("web-login-tip");
  if (modal) modal.hidden = false;
  if (img) img.textContent = "正在生成二维码…";
  if (tip) tip.textContent = "";
  try {
    const r = await postPlugin("login/start", {});
    if (!r || !r.success) {
      if (img) img.textContent = "";
      if (tip) tip.textContent = "获取二维码失败：" + (r?.message || "未知错误");
      return;
    }
    const qr = r.data?.qr_image || r.qr_image || "";
    if (qr && img) {
      img.innerHTML = `<img src="${qr}" alt="登录二维码" />`;
    } else if (img) {
      img.textContent = "二维码获取失败";
    }
    stopWebLoginPoll();
    _webLoginTimer = setInterval(async () => {
      try {
        const p = await getPlugin("login/poll");
        const st = p?.data?.status || "";
        if (st === "logged_in") {
          stopWebLoginPoll();
          if (tip) tip.textContent = "✅ 登录成功";
          // 先刷新状态栏，再关弹窗；不放进 setTimeout，
          // 避免关闭弹窗时中断后续刷新导致顶部仍显示未登录。
          await refreshLoginBar();
// 页面可见时每 15 秒同步一次登录态：
// 覆盖扫码成功、群内登录、凭证过期等各种时机，避免顶部状态滞后。
setInterval(() => { if (!document.hidden) refreshLoginBar(); }, 15000);
          await loadOverview();
          setTimeout(() => { closeWebLogin(); }, 600);
        } else if (st === "failed") {
          if (tip) tip.textContent = "❌ 登录失败，请重新获取二维码";
          stopWebLoginPoll();
        } else if (tip) {
          tip.textContent = "等待扫码…";
        }
      } catch (e) { /* 轮询失败忽略，下次再试 */ }
    }, 2000);
  } catch (e) {
    if (tip) tip.textContent = "获取二维码失败：" + e.message;
  }
}

// 轻提示：登出等操作需要给用户明确反馈
function toast(text) {
  if (!text) return;
  let el = document.getElementById("qd-toast");
  if (!el) {
    el = document.createElement("div");
    el.id = "qd-toast";
    el.style.cssText =
      "position:fixed;left:50%;bottom:36px;transform:translateX(-50%);" +
      "z-index:9999;max-width:88%;padding:10px 18px;border-radius:10px;" +
      "background:rgba(24,28,36,.92);color:#fff;font-size:14px;line-height:1.5;" +
      "text-align:center;box-shadow:0 8px 24px rgba(0,0,0,.28);" +
      "transition:opacity .2s ease;opacity:0;pointer-events:none";
    document.body.appendChild(el);
  }
  el.textContent = text;
  el.style.opacity = "1";
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.style.opacity = "0"; }, 2600);
}

async function doWebLogout() {
  try {
    const r = await postPlugin("logout", {});
    if (!r || r.success === false) {
      toast(r?.message || "登出失败");
      return;
    }
    // 回退状态下登出的是「借用来的」凭证，本地并没有自己的账号，
    // 需要明确告知，否则用户会以为没反应。
    if (r.borrowed) {
      toast("当前是借用群内登录状态，WebUI 没有自己的凭证；请在群里发 q登出");
    } else {
      toast(r.message || "已登出");
    }
    closeWebLogin();
    await refreshLoginBar();
  } catch (e) {
    toast("登出失败：" + (e.message || e));
  }
}

function bindLoginBar() {
  const lb = $("btn-web-login");
  if (lb && !lb._bound) { lb._bound = true; lb.addEventListener("click", startWebLogin); }
  const lo = $("btn-web-logout");
  if (lo && !lo._bound) { lo._bound = true; lo.addEventListener("click", doWebLogout); }
  const cl = $("btn-web-login-close");
  if (cl && !cl._bound) { cl._bound = true; cl.addEventListener("click", closeWebLogin); }
}
bindLoginBar();
refreshLoginBar();

/* ── 主体 / 机器人切换 ── */
async function loadDevList() {
  const box = $("dev-list");
  if (!box) return;
  box.textContent = "加载中…";
  const r = await getPlugin("developers");
  if (!r || !r.success) { box.textContent = r?.message || "读取失败"; return; }
  const list = r.data || [];
  if (!list.length) { box.textContent = "没有可用主体"; return; }
  box.innerHTML = list.map(d =>
    `<div class="usage-row">
      <span class="usage-name">主体${d.index}${d.current ? " ✅当前" : ""}</span>
      <span class="usage-num">
        ${d.current ? "" : `<button class="ghost btn-switch-dev" data-idx="${d.index}">切换</button>`}
      </span>
    </div>`).join("");
  box.querySelectorAll(".btn-switch-dev").forEach(b => {
    b.addEventListener("click", async () => {
      const idx = Number(b.dataset.idx || 0);
      b.disabled = true; b.textContent = "切换中…";
      const res = await postPlugin("switch-developer", { index: idx });
      if (res && res.success) {
        await loadDevList();
        await loadBotList();
        await refreshLoginBar();
        // 主体切换后 appid 已清空，数据总览需要重新取数
        await loadOverview();
      } else {
        b.disabled = false; b.textContent = "切换";
        alert(res?.message || "切换失败");
      }
    });
  });
}

async function loadBotList() {
  const box = $("bot-list");
  if (!box) return;
  box.textContent = "加载中…";
  const r = await getPlugin("bots");
  if (!r || !r.success) { box.textContent = r?.message || "读取失败"; return; }
  const list = r.data || [];
  if (!list.length) { box.textContent = "当前主体下没有机器人"; return; }
  const cur = r.current_appid || "";
  const tip = $("cur-appid");
  if (tip) tip.textContent = cur ? `当前绑定 ${cur}` : "当前未绑定";
  box.innerHTML = list.map(a => {
    const appid = a.appid || a.app_id || "";
    const name = a.name || a.app_name || "未命名";
    const isCur = appid && appid === cur;
    return `<div class="usage-row">
      <span class="usage-name">${esc(name)} <code>${esc(appid)}</code></span>
      <span class="usage-num">${isCur ? "✅当前" : `<button class="ghost btn-bind-bot" data-appid="${esc(appid)}">选用</button>`}</span>
    </div>`;
  }).join("");
  box.querySelectorAll(".btn-bind-bot").forEach(b => {
    b.addEventListener("click", async () => {
      const appid = b.dataset.appid;
      b.disabled = true; b.textContent = "绑定中…";
      const res = await postPlugin("bind-bot", { appid });
      if (res && res.success) {
        await loadBotList();
        // 换了机器人，数据总览要跟着换
        await loadOverview();
      } else {
        b.disabled = false; b.textContent = "选用";
        alert(res?.message || "绑定失败");
      }
    });
  });
}

function bindCtrlPanel() {
  const d = $("btn-load-devs");
  if (d && !d._bound) { d._bound = true; d.addEventListener("click", loadDevList); }
  const b = $("btn-load-bots");
  if (b && !b._bound) { b._bound = true; b.addEventListener("click", loadBotList); }
  document.querySelectorAll(".ptab").forEach(btn => {
    if (btn._ctrlBound) return;
    btn._ctrlBound = true;
    btn.addEventListener("click", () => {
      if (btn.dataset.panel === "p-ctrl") { loadDevList(); loadBotList(); }
    });
  });
}
bindCtrlPanel();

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

/* ── 本地 DAU 面板 ── */
let _ldLoaded = false;

function ldDeltaText(delta, pct) {
  if (delta === null || delta === undefined) return "—";
  const sign = delta >= 0 ? "+" : "";
  const cls = delta >= 0 ? "up" : "down";
  const arrow = delta >= 0 ? "↑" : "↓";
  const pctTxt = (pct === null || pct === undefined) ? "" : `（${pct >= 0 ? "+" : ""}${pct}%）`;
  return `<span class="${cls}">${arrow} ${sign}${delta}${pctTxt}</span>`;
}

function renderLdTrend(rows) {
  const box = $("ld-trend");
  if (!box) return;
  if (!rows || !rows.length) { box.innerHTML = `<div class="empty-hint">暂无数据</div>`; return; }

  // 拆成两张图，而不是把三个量纲硬塞进一张：
  // 消息数动辄上百、活跃群只有个位数，同一刻度下群柱永远是一条线，
  // 看起来像"没数据"，实际是量纲差。分成两张各自归一化才读得出来。
  const mkChart = (cols, cls) => `<div class="ld-chart">${cols}</div>`;
  const col = (label, bars, title) => `<div class="ld-col" title="${title}">
      ${bars}<span class="ld-col-lbl">${esc(label)}</span>
    </div>`;

  const maxU = Math.max(...rows.map(r => Math.max(r.dau, r.groups)), 1);
  const maxM = Math.max(...rows.map(r => r.messages), 1);

  const userCols = rows.map(r => col(
    r.date.slice(5),
    `<div class="ld-bar" style="height:${Math.max(Math.round(r.dau / maxU * 100), 2)}%"></div>
     <div class="ld-bar ld-groups" style="height:${Math.max(Math.round(r.groups / maxU * 100), 2)}%"></div>`,
    `${r.date}｜用户 ${r.dau} · 群 ${r.groups}`
  )).join("");

  const msgCols = rows.map(r => col(
    r.date.slice(5),
    `<div class="ld-bar ld-msgs" style="height:${Math.max(Math.round(r.messages / maxM * 100), 2)}%"></div>`,
    `${r.date}｜消息 ${r.messages}`
  )).join("");

  box.innerHTML = `
    <div class="ld-legend">
      <span><i class="c-user"></i>活跃用户</span>
      <span><i class="c-group"></i>活跃群</span>
    </div>
    ${mkChart(userCols, "u")}
    <div class="ld-legend" style="margin-top:10px">
      <span><i class="c-msg"></i>消息数</span>
    </div>
    ${mkChart(msgCols, "m")}`;
}

function renderLdWeekday(weekday) {
  const box = $("ld-weekday");
  if (!box) return;
  const names = ["一", "二", "三", "四", "五", "六", "日"];
  const vals = names.map((_, i) => Number(weekday?.[String(i)] || 0));
  const max = Math.max(...vals, 1);
  const peak = Math.max(...vals);
  // 用 ld- 前缀的独立类，不复用功能统计的 .hour-grid：
  // 那套是为 24 小时准备的等分格子，7 个格子套上去会被拉成大片色块。
  box.innerHTML = `<div class="ld-weekday">${names.map((n, i) => {
    const v = vals[i];
    const pct = Math.max(Math.round((v / max) * 100), 2);
    const hot = v === peak && v > 0 ? " hot" : "";
    return `<div class="ld-wd-cell${hot}" title="周${n} 日均 DAU ${v}">
        <span class="ld-wd-val">${v || ""}</span>
        <div class="ld-wd-bar" style="height:${pct}%"></div>
        <span class="ld-wd-lbl">${n}</span>
      </div>`;
  }).join("")}</div>`;
}

function renderLdTable(rows) {
  const box = $("ld-table");
  if (!box) return;
  const thead = box.querySelector("thead");
  const tbody = box.querySelector("tbody");
  thead.innerHTML = "<tr><th>日期</th><th>活跃用户</th><th>活跃群</th><th>消息数</th><th>人均消息</th></tr>";
  tbody.innerHTML = (rows && rows.length)
    ? rows.slice().reverse().map(r => `<tr>
        <td>${esc(r.date)}</td>
        <td>${r.dau}</td>
        <td>${r.groups}</td>
        <td>${r.messages}</td>
        <td>${r.avg_per_user}</td>
      </tr>`).join("")
    : `<tr><td colspan="5" class="empty-hint">暂无数据</td></tr>`;
}

function renderLdRank(users, groups) {
  // 用户和群的字段名不一样（用户是 user，群是 group），
  // 之前统一按 short 取，群 ID 取到 undefined 被 esc() 变成空串，
  // 结果只剩名次和次数，看起来像"群 ID 显示不出来"。
  // 现在统一展示完整 openid，点击即可复制。
  const ub = $("ld-topusers");
  if (ub) {
    ub.innerHTML = (users && users.length)
      ? users.map((u, i) => `<div class="ld-rank-row">
          <span class="ld-rank-no${i < 3 ? " top" + (i + 1) : ""}">${i + 1}</span>
          <code class="ld-rank-id" title="${esc(u.user || u.short)}">${esc(u.user || u.short)}</code>
          <span class="ld-rank-num">${u.count}<small> 条</small></span>
          ${u.active_days !== undefined ? `<span class="ld-rank-days">${u.active_days} 天</span>` : ""}
        </div>`).join("")
      : `<div class="empty-hint">暂无数据</div>`;
  }
  const gb = $("ld-topgroups");
  if (gb) {
    gb.innerHTML = (groups && groups.length)
      ? groups.map((g, i) => `<div class="ld-rank-row">
          <span class="ld-rank-no${i < 3 ? " top" + (i + 1) : ""}">${i + 1}</span>
          <code class="ld-rank-id" title="${esc(g.group)}">${esc(g.group)}</code>
          <span class="ld-rank-num">${g.count}<small> 条</small></span>
        </div>`).join("")
      : `<div class="empty-hint">暂无数据</div>`;
  }
  bindLdCopy();
}

// 点 ID 复制到剪贴板：32 位 openid 手抄不现实
function bindLdCopy() {
  document.querySelectorAll(".ld-rank-id").forEach(el => {
    if (el._bound) return;
    el._bound = true;
    el.style.cursor = "pointer";
    el.addEventListener("click", async () => {
      const text = el.textContent.trim();
      try {
        await navigator.clipboard.writeText(text);
        toast("已复制：" + text.slice(0, 12) + "…");
      } catch (e) {
        toast("复制失败，请手动选中");
      }
    });
  });
}

async function loadLocalDau(force) {
  if (_ldLoaded && !force) return;
  const daysEl = $("ld-days");
  const days = parseInt((daysEl && daysEl.value) || "7", 10) || 7;
  const r = await getPlugin("local-dau/stats", { days });
  if (!r || !r.success) {
    const msg = r?.error || r?.message || "加载失败";
    ["ld-trend", "ld-weekday", "ld-topusers", "ld-topgroups"].forEach(k => {
      const el = $(k); if (el) el.innerHTML = `<div class="empty-hint">${esc(msg)}</div>`;
    });
    return;
  }
  const kpi = r.kpi || {};
  $("ld-today").textContent = kpi.today_dau ?? "—";
  $("ld-avg").textContent = kpi.avg_dau ?? "—";
  $("ld-msg").textContent = kpi.avg_messages ?? "—";
  $("ld-users").textContent = kpi.unique_users ?? "—";
  $("ld-groups").textContent = kpi.unique_groups ?? "—";
  $("ld-delta").innerHTML = ldDeltaText(kpi.delta, kpi.delta_pct);

  const note = $("ld-note");
  if (note) {
    const parts = [];
    if (kpi.peak_date) parts.push(`峰值 <b>${esc(kpi.peak_date)}</b>（${kpi.peak_dau} 人）`);
    parts.push(`区间累计消息 <b>${kpi.total_messages ?? 0}</b> 条`);
    parts.push(`有效统计 <b>${kpi.active_days ?? 0}</b> / ${days} 天`);
    note.innerHTML = parts.join("　·　");
  }

  renderLdTrend(r.rows || []);
  renderLdWeekday(r.weekday || {});
  renderLdTable(r.rows || []);
  renderLdRank(r.top_users || [], r.top_groups || []);

  const foot = $("ld-foot");
  if (foot) {
    const cov = r.coverage || {};
    foot.innerHTML =
      `数据范围：${esc(cov.first_date || "—")} ~ ${esc(cov.last_date || "—")}，` +
      `本地已存 ${cov.stored_days ?? 0} 天，保留上限 ${cov.retention_days ?? 90} 天。` +
      `<br>口径说明：按消息事件去重计数，包含被其它插件 stop_event 拦截的消息，` +
      `因此与「后台报表 DAU」（QQ 开放平台口径）和「功能统计」（仅指令/按钮调用）不同，三者不可直接相加。` +
      `<br>用户与群均显示完整 openid（32 位），点击即可复制。仅在 WebUI 本机查看，不会写入聊天消息或日志。`;
  }
  _ldLoaded = true;
}

function bindLocalDauControls() {
  const refresh = $("btn-ld-refresh");
  if (refresh && !refresh._bound) {
    refresh._bound = true;
    refresh.addEventListener("click", () => loadLocalDau(true));
  }
  const sel = $("ld-days");
  if (sel && !sel._bound) {
    sel._bound = true;
    sel.addEventListener("change", () => loadLocalDau(true));
  }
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
      else if (p === "p-localdau") loadLocalDau();
    });
  });
}
bindOverviewTabs();



$("btn-send-md").addEventListener("click", async () => {
  const content = $("md-content").value.trim();
  if (!content) { $("md-result").textContent = "请先输入内容"; return; }
  // WebUI 只做内容预览与提示，实际发送走指令（避免凭证与发送权限暴露给浏览器）
  $("md-result").innerHTML = `<b>指令预览</b>（复制到机器人私聊/群聊发送）：<pre>${esc("qmd " + content)}</pre>`;
});

await loadUsage();
bindUsageControls();
bindLocalDauControls();
