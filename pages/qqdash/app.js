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

async function loadUsage() {
  try {
    const r = await getPlugin("usage", { days: 7 });
    if (!r.success || !r.data.ranking.length) { $("usage").textContent = "暂无使用记录"; return; }
    const max = r.data.ranking[0].total || 1;
    $("usage").innerHTML = `<div class="usage-total">累计调用 <b>${r.data.total}</b> 次</div>` +
      r.data.ranking.slice(0, 10).map(x =>
        `<div class="usage-row"><span class="usage-name">${esc(x.command)}</span><div class="usage-bar"><i style="width:${Math.round(x.total/max*100)}%"></i></div><span class="usage-num">${x.total} <small>今日${x.today}</small></span></div>`
      ).join("");
  } catch (e) { $("usage").textContent = "加载失败：" + e.message; }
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
  const content = $("bc-content").value;
  $("bc-count").textContent = `${content.length} 字`;
  $("bc-preview").innerHTML = content.trim()
    ? `<div class="md-preview">${renderMarkdownPreview(content)}</div>`
    : "暂无内容";
}

async function sendBroadcast() {
  const content = $("bc-content").value;
  if (!content.trim()) { $("bc-result").textContent = "请先输入广播内容"; return; }
  const sel = broadcastSelection();
  if (!sel.total) { $("bc-result").textContent = "当前没有可发送的已知会话"; return; }
  if (!confirm(`确认广播给 ${sel.users} 个私聊用户、${sel.groups} 个群？`)) return;
  $("bc-result").textContent = "发送中…";
  const r = await postPlugin("broadcast/send", {
    content,
    users: $("bc-users").checked,
    groups: $("bc-groups").checked,
    confirm: true,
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
$("btn-bc-preview").addEventListener("click", previewBroadcast);
$("bc-content").addEventListener("input", previewBroadcast);
$("btn-bc-send").addEventListener("click", sendBroadcast);
$("bc-users").addEventListener("change", previewBroadcast);
$("bc-groups").addEventListener("change", previewBroadcast);
$("btn-refresh").addEventListener("click", () => { loadDau(); loadUsage(); });
$("days").addEventListener("change", loadDau);
$("bot-picker").addEventListener("change", (e) => {
  currentAppid = e.target.value || "";
  const opt = e.target.selectedOptions[0];
  currentBotName = opt ? String(opt.textContent).split(" · ")[0] : "";
  loadDau();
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
