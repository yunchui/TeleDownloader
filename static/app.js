/* TeleDownloader Web 管理前端(无构建、原生 JS) */
"use strict";

/* ---------------- 工具 ---------------- */
const $ = (sel) => document.querySelector(sel);

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return `${n} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let i = -1;
  do { n /= 1024; i++; } while (n >= 1024 && i < units.length - 1);
  return `${n.toFixed(1)} ${units[i]}`;
}

function relTime(ts) {
  if (!ts) return "–";
  const diff = Date.now() / 1000 - Number(ts);
  if (diff < 60) return "刚刚";
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
  const d = new Date(Number(ts) * 1000);
  return `${d.getMonth() + 1}-${String(d.getDate()).padStart(2, "0")} ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

const STATUS_LABEL = {
  done: "已完成", downloading: "下载中", queued: "排队中", paused: "已暂停",
  failed: "失败", skipped: "已跳过", cancelled: "已取消",
};

let toastTimer = null;
function toast(message, isError = false) {
  const el = $("#toast");
  el.textContent = message;
  el.classList.toggle("toast--err", isError);
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 2600);
}

/* ---------------- API ---------------- */
async function api(path, options = {}) {
  const resp = await fetch(path, {
    credentials: "same-origin",
    headers: options.body ? { "Content-Type": "application/json" } : {},
    ...options,
  });
  if (resp.status === 401) {
    window.location.replace("/login");
    throw new Error("unauthorized");
  }
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try { detail = (await resp.json()).detail || detail; } catch { /* ignore */ }
    throw new Error(detail);
  }
  return resp.json();
}

/* ---------------- 登录 ---------------- */
function showLogin() {
  window.location.replace("/login");
}

const logoutBtn = $("#logoutBtn");
if (logoutBtn) {
  logoutBtn.addEventListener("click", async () => {
    logoutBtn.disabled = true;
    try {
      await fetch("/api/logout", { method: "POST", credentials: "same-origin" });
    } catch { /* ignore */ }
    window.location.replace("/login");
  });
}

$("#loginForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const btn = $("#loginForm button[type=submit]");
  btn.disabled = true;
  try {
    await api("/api/login", {
      method: "POST",
      body: JSON.stringify({ password: $("#loginPassword").value }),
    });
    $("#loginOverlay").hidden = true;
    $("#loginError").textContent = "";
    $("#loginPassword").value = "";
    boot();
  } catch (err) {
    if (err.message !== "unauthorized") $("#loginError").textContent = err.message;
  } finally {
    btn.disabled = false;
  }
});

/* ---------------- 视图路由 ---------------- */
let currentView = "dashboard";
let overviewTimer = null;
let filesTimer = null;

const VIEW_META = {
  dashboard: ["仪表盘", "下载队列实时状态"],
  files: ["文件", "全部下载记录与分类"],
  channels: ["频道浏览", "浏览主号频道/群组媒体或按链接下载(支持受限频道)"],
  settings: ["设置", "连接、分类规则与 AI 接口"],
};

function showView(name) {
  currentView = name;
  document.querySelectorAll(".view").forEach((v) =>
    v.classList.toggle("is-active", v.id === `view-${name}`));
  document.querySelectorAll(".nav-item").forEach((item) => {
    const on = item.dataset.view === name;
    item.classList.toggle("is-active", on);
    if (on) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  });
  const [title, sub] = VIEW_META[name];
  $("#viewTitle").textContent = title;
  $("#viewSub").textContent = sub;
  closeSidebar();

  clearInterval(overviewTimer);
  clearInterval(filesTimer);
  stopQrPoll();
  if (name === "dashboard") {
    refreshOverview();
    overviewTimer = setInterval(refreshOverview, 2000);
  } else if (name === "files") {
    refreshOverview(); // 刷新分类 chips(可能刚在设置里改过)
    loadFiles();
    filesTimer = setInterval(loadFiles, 4000);
  } else if (name === "channels") {
    loadChannels();
  } else if (name === "settings") {
    loadSettings();
  }
}

document.querySelectorAll(".nav-item").forEach((item) =>
  item.addEventListener("click", () => showView(item.dataset.view)));

document.addEventListener("click", (event) => {
  const goto = event.target.closest("[data-goto]");
  if (goto) showView(goto.dataset.goto);
});

/* ---------------- 移动端侧栏 ---------------- */
function closeSidebar() {
  $("#sidebar").classList.remove("is-open");
  $("#menuBtn").setAttribute("aria-expanded", "false");
}

$("#menuBtn").addEventListener("click", () => {
  const open = $("#sidebar").classList.toggle("is-open");
  $("#menuBtn").setAttribute("aria-expanded", String(open));
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeSidebar();
});

document.addEventListener("click", (event) => {
  if (window.innerWidth <= 880 &&
      !event.target.closest("#sidebar") &&
      !event.target.closest("#menuBtn")) {
    closeSidebar();
  }
});

/* ---------------- 仪表盘 ---------------- */
const state = {
  filters: { q: "", status: "", category: "" },
  page: 1,
  categories: [],
};

function setConn(data) {
  const dot = $("#connDot");
  const status = data.bot_status || (data.bot_connected ? "running" : "unconfigured");
  dot.classList.toggle("conn-dot--ok", status === "running");
  dot.classList.toggle("conn-dot--err", status === "error");
  dot.classList.toggle("conn-dot--warn", status === "unconfigured");
  $("#connText").textContent =
    status === "running" ? "Bot 已连接"
    : status === "error" ? "连接失败"
    : "未配置凭证";
  $("#brandVer").textContent =
    `v${data.version || "?"} · ${status === "running" ? "管理中心" : "仅 Web 模式"}`;
}

const MISSING_LABELS = {
  api_id: "API_ID",
  api_hash: "API_HASH",
  bot_token: "BOT_TOKEN",
  allowed_user_ids: "用户 ID 白名单",
};

function renderBanner(data) {
  const el = $("#webOnlyBanner");
  const status = data.bot_status || (data.bot_connected ? "running" : "unconfigured");
  if (status === "running") { el.hidden = true; return; }
  el.hidden = false;
  if (status === "error") {
    el.innerHTML = `<b>Bot 连接失败</b>:${esc(data.bot_error || "未知错误")}。请到「设置 → Telegram 连接」检查凭证/代理后重新保存。`;
  } else {
    const missing = (data.telegram_missing || []).map((k) => MISSING_LABELS[k] || k);
    const what = missing.length ? `缺少:${esc(missing.join("、"))}` : "尚未配置 Telegram 凭证";
    el.innerHTML = `<b>${what}</b>,当前仅 Web 管理可用。前往「设置 → Telegram 连接」填写并保存,bot 会自动连接,无需重启。`;
  }
}

function renderStats(stats) {
  $("#statDone").textContent = stats.done;
  $("#statDownloading").textContent = stats.downloading;
  $("#statQueued").textContent = stats.queued;
  $("#statFailed").textContent = stats.failed;
  $("#statPaused").textContent = stats.paused;
  $("#statSkipped").textContent = stats.skipped;
  $("#statBytes").textContent = `共 ${fmtBytes(stats.total_bytes)}`;
}

function renderActive(active) {
  const body = $("#activeBody");
  const badge = $("#activeBadge");
  if (!active) {
    badge.hidden = true;
    body.innerHTML = `<div class="empty">队列空闲 · 把视频/文件转发给 bot 即可开始</div>`;
    return;
  }
  badge.hidden = false;
  badge.textContent = active.use_user ? "下载中 · 主号" : "下载中";
  badge.className = "badge badge--downloading";
  const name = active.file_name || "(媒体消息,无文件名)";
  const speed = active.speed ? `${fmtBytes(active.speed)}/s` : "…";
  body.innerHTML = `
    <div class="active-name" title="${esc(name)}">${esc(name)}</div>
    <div class="active-meta">
      <span>分类:${esc(active.category || "…")}</span>
      <span>${fmtBytes(active.current)} / ${fmtBytes(active.size)}</span>
      <span>${speed}</span>
    </div>
    <div class="progress"><div class="progress-fill" style="width:${Number(active.pct) || 0}%"></div></div>
    <div class="active-foot">
      <span class="active-pct">${(Number(active.pct) || 0).toFixed(1)}%</span>
      <span class="active-actions">
        <button type="button" class="btn btn--ghost" data-pause-job="${active.file_id}">暂停</button>
        <button type="button" class="btn btn--ghost btn--danger" data-cancel-job="${active.file_id}">取消</button>
      </span>
    </div>`;
}

function renderQueue(queue) {
  const body = $("#queueBody");
  const badge = $("#queueBadge");
  if (!queue.length) {
    badge.hidden = true;
    body.innerHTML = `<div class="empty">暂无排队任务</div>`;
    return;
  }
  badge.hidden = false;
  badge.textContent = `${queue.length} 个等待`;
  badge.className = "badge badge--queued";
  body.innerHTML = queue.map((job) => `
    <div class="queue-row">
      <span class="queue-name" title="${esc(job.file_name || "(无文件名)")}">${esc(job.file_name || "(无文件名)")}</span>
      ${job.use_user ? `<span class="badge badge--accent">主号</span>` : ""}
      <span class="queue-size">${fmtBytes(job.size)}</span>
      <button type="button" class="link-btn" data-pause-job="${job.file_id}">暂停</button>
      <button type="button" class="link-btn" data-cancel-job="${job.file_id}">取消</button>
    </div>`).join("");
}

function renderPaused(paused) {
  const body = $("#pausedBody");
  const badge = $("#pausedBadge");
  const panel = $("#pausedPanel");
  if (!paused || !paused.length) {
    panel.style.display = "none";
    return;
  }
  panel.style.display = "";
  badge.hidden = false;
  badge.textContent = `${paused.length} 个暂停`;
  badge.className = "badge badge--paused";
  body.innerHTML = paused.map((row) => {
    const pct = row.size ? Math.round((row.received_bytes || 0) / row.size * 100) : 0;
    return `
    <div class="queue-row">
      <span class="queue-name" title="${esc(row.file_name || "(无文件名)")}">${esc(row.file_name || "(无文件名)")}</span>
      <span class="queue-size">${fmtBytes(row.received_bytes || 0)} / ${fmtBytes(row.size)} · ${pct}%</span>
      <button type="button" class="link-btn resume-btn" data-resume-job="${row.id}">恢复</button>
      <button type="button" class="link-btn" data-cancel-job="${row.id}">取消</button>
    </div>`;
  }).join("");
}

function renderRecent(recent) {
  const tbody = $("#recentList");
  if (!recent.length) {
    tbody.innerHTML = `<tr><td colspan="4"><div class="empty">还没有下载完成的文件</div></td></tr>`;
    return;
  }
  tbody.innerHTML = recent.map((f) => `
    <tr>
      <td class="file-name-cell" title="${esc(f.file_name || "")}">${esc(f.file_name || "(无文件名)")}</td>
      <td><span class="badge badge--accent">${esc(f.category || "未分类")}</span></td>
      <td class="num">${fmtBytes(f.size)}</td>
      <td class="cell-time">${relTime(f.finished_at)}</td>
    </tr>`).join("");
}

async function refreshOverview() {
  let data;
  try {
    data = await api("/api/overview");
  } catch (err) {
    if (err.message !== "unauthorized") console.warn(err);
    return;
  }
  setConn(data);
  renderBanner(data);
  renderStats(data.stats);
  renderActive(data.active);
  renderQueue(data.queue);
  renderPaused(data.paused);
  renderRecent(data.recent);
  state.categories = data.categories.map((c) => c.name);
  renderCategoryChips();
}

/* ---------------- 文件视图 ---------------- */
function renderCategoryChips() {
  const wrap = $("#categoryChips");
  const names = state.categories;
  const chips = [`<button type="button" class="chip ${!state.filters.category ? "is-on" : ""}" data-cat="">全部</button>`]
    .concat(names.map((name) =>
      `<button type="button" class="chip ${state.filters.category === name ? "is-on" : ""}" data-cat="${esc(name)}">${esc(name)}</button>`));
  wrap.innerHTML = chips.join("");
}

$("#categoryChips").addEventListener("click", (event) => {
  const chip = event.target.closest("[data-cat]");
  if (!chip) return;
  state.filters.category = chip.dataset.cat;
  state.page = 1;
  renderCategoryChips();
  loadFiles();
});

let searchTimer = null;
$("#searchInput").addEventListener("input", (event) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    state.filters.q = event.target.value.trim();
    state.page = 1;
    loadFiles();
  }, 300);
});

$("#statusFilter").addEventListener("change", (event) => {
  state.filters.status = event.target.value;
  state.page = 1;
  loadFiles();
});

function badgeClass(status) {
  return `badge badge--${status}`;
}

function renderFiles(data) {
  const tbody = $("#fileList");
  if (!data.items.length) {
    tbody.innerHTML = `<tr><td colspan="6"><div class="empty">没有符合条件的记录</div></td></tr>`;
  } else {
    tbody.innerHTML = data.items.map((f) => `
      <tr data-id="${f.id}">
        <td class="file-name-cell" title="${esc(f.file_name || "")}">
          <label class="check-label">
            <input type="checkbox" class="row-check" data-check="${f.id}" ${["done", "failed", "skipped", "cancelled"].includes(f.status) ? "" : "disabled"} />
            ${esc(f.file_name || "(无文件名)")}
          </label>
        </td>
        <td>${f.category ? `<span class="badge badge--accent">${esc(f.category)}</span>` : `<span class="cell-muted">–</span>`}</td>
        <td class="num">${fmtBytes(f.size)}</td>
        <td><span class="${badgeClass(f.status)}"${f.status === "failed" && f.error ? ` title="${esc(f.error)}"` : ""}>${STATUS_LABEL[f.status] || f.status}</span></td>
        <td class="cell-time">${relTime(f.finished_at || f.created_at)}</td>
        <td class="ops">${["done", "failed", "skipped", "cancelled"].includes(f.status)
          ? (f.status === "failed"
              ? `<button type="button" class="link-btn" data-retry-job="${f.id}">重试</button> <button type="button" class="link-btn" data-del="${f.id}">删除</button>`
              : `<button type="button" class="link-btn" data-del="${f.id}">删除</button>`)
          : ""}</td>
      </tr>`).join("");
  }
  const pages = Math.max(1, Math.ceil(data.total / data.page_size));
  $("#pageInfo").textContent = `第 ${data.page} / ${pages} 页 · 共 ${data.total} 条`;
  $("#prevPage").disabled = data.page <= 1;
  $("#nextPage").disabled = data.page >= pages;
  updateBatchBar();
}

/* 批量删除 */
function updateBatchBar() {
  const checks = [...document.querySelectorAll("#fileList .row-check:checked")];
  $("#batchCount").textContent = String(checks.length);
  $("#batchDeleteBtn").disabled = !checks.length;
}

$("#checkAll").addEventListener("change", (event) => {
  const on = event.target.checked;
  document.querySelectorAll("#fileList .row-check:not(:disabled)").forEach((box) => {
    box.checked = on;
  });
  updateBatchBar();
});

document.addEventListener("change", (event) => {
  if (event.target.classList && event.target.classList.contains("row-check")) {
    updateBatchBar();
  }
});

$("#batchDeleteBtn").addEventListener("click", async () => {
  const ids = [...document.querySelectorAll("#fileList .row-check:checked")].map((b) => Number(b.dataset.check));
  if (!ids.length) return;
  if (!window.confirm(`确定删除选中的 ${ids.length} 个记录及其文件?`)) return;
  try {
    const resp = await api("/api/files/delete-batch", {
      method: "POST",
      body: JSON.stringify({ ids }),
    });
    toast(`已删除 ${resp.deleted.length} 条${resp.errors.length ? `,${resp.errors.length} 条失败` : ""}`);
    $("#checkAll").checked = false;
    loadFiles();
  } catch (err) {
    if (err.message !== "unauthorized") toast(err.message, true);
  }
});

async function loadFiles() {
  if (currentView !== "files") return;
  const params = new URLSearchParams({
    page: String(state.page), page_size: "30",
  });
  if (state.filters.q) params.set("q", state.filters.q);
  if (state.filters.status) params.set("status", state.filters.status);
  if (state.filters.category) params.set("category", state.filters.category);
  let data;
  try {
    data = await api(`/api/files?${params}`);
  } catch (err) {
    if (err.message !== "unauthorized") console.warn(err);
    return;
  }
  renderFiles(data);
}

$("#prevPage").addEventListener("click", () => { state.page--; loadFiles(); });
$("#nextPage").addEventListener("click", () => { state.page++; loadFiles(); });

/* 单条删除:两段式确认,避免误删 */
$("#fileList").addEventListener("click", async (event) => {
  const btn = event.target.closest("[data-del]");
  if (!btn) return;
  if (!btn.classList.contains("is-confirm")) {
    btn.classList.add("is-confirm");
    btn.textContent = "确认删除";
    setTimeout(() => {
      btn.classList.remove("is-confirm");
      btn.textContent = "删除";
    }, 3000);
    return;
  }
  try {
    await api(`/api/files/${btn.dataset.del}`, { method: "DELETE" });
    toast("已删除");
    loadFiles();
  } catch (err) {
    if (err.message !== "unauthorized") toast(err.message, true);
  }
});

/* 任务操作:暂停/恢复直接执行;取消两段式确认 */
document.addEventListener("click", async (event) => {
  const retryBtn = event.target.closest("[data-retry-job]");
  if (retryBtn) {
    try {
      await api(`/api/jobs/${retryBtn.dataset.retryJob}/retry`, { method: "POST" });
      toast("已重新加入队列");
      loadFiles();
      refreshOverview();
    } catch (err) {
      if (err.message !== "unauthorized") toast(err.message, true);
    }
    return;
  }
  const resumeBtn = event.target.closest("[data-resume-job]");
  if (resumeBtn) {
    try {
      await api(`/api/jobs/${resumeBtn.dataset.resumeJob}/resume`, { method: "POST" });
      toast("已恢复下载");
      refreshOverview();
    } catch (err) {
      if (err.message !== "unauthorized") toast(err.message, true);
    }
    return;
  }
  const pauseBtn = event.target.closest("[data-pause-job]");
  if (pauseBtn) {
    try {
      await api(`/api/jobs/${pauseBtn.dataset.pauseJob}/pause`, { method: "POST" });
      toast("已暂停,断点已保留");
      refreshOverview();
    } catch (err) {
      if (err.message !== "unauthorized") toast(err.message, true);
    }
    return;
  }
  const btn = event.target.closest("[data-cancel-job]");
  if (!btn) return;
  if (!btn.classList.contains("is-confirm")) {
    btn.classList.add("is-confirm");
    btn.textContent = "确认取消";
    setTimeout(() => {
      btn.classList.remove("is-confirm");
      btn.textContent = "取消";
    }, 3000);
    return;
  }
  try {
    await api(`/api/jobs/${btn.dataset.cancelJob}`, { method: "DELETE" });
    toast("已取消任务");
    refreshOverview();
  } catch (err) {
    if (err.message !== "unauthorized") toast(err.message, true);
  }
});

/* ---------------- 设置视图 ---------------- */
let editorCategories = [];

function renderCategoryEditor() {
  const wrap = $("#categoryEditor");
  if (!editorCategories.length) {
    wrap.innerHTML = `<span class="hint">暂无分类,请添加。</span>`;
    return;
  }
  wrap.innerHTML = editorCategories.map((name, i) => `
    <span class="chip is-on" style="cursor:default">
      ${esc(name)}
      <button type="button" class="chip-x" data-remove="${i}" aria-label="移除 ${esc(name)}">✕</button>
    </span>`).join("");
}

$("#categoryEditor").addEventListener("click", (event) => {
  const btn = event.target.closest("[data-remove]");
  if (!btn) return;
  editorCategories.splice(Number(btn.dataset.remove), 1);
  renderCategoryEditor();
});

function addCategory() {
  const input = $("#newCategoryInput");
  const name = input.value.trim();
  if (!name) return;
  if (editorCategories.includes(name)) { toast("分类已存在", true); return; }
  editorCategories.push(name);
  input.value = "";
  renderCategoryEditor();
}

$("#addCategoryBtn").addEventListener("click", addCategory);
$("#newCategoryInput").addEventListener("keydown", (event) => {
  if (event.key === "Enter") { event.preventDefault(); addCategory(); }
});

async function loadSettings() {
  let data;
  try {
    data = await api("/api/settings");
  } catch (err) {
    if (err.message !== "unauthorized") console.warn(err);
    return;
  }
  editorCategories = data.categories.slice();
  renderCategoryEditor();
  $("#uncategorizedInput").value = data.uncategorized_name;
  $("#uncNameHint").textContent = data.uncategorized_name;
  $("#llmBaseUrl").value = data.llm_base_url || "";
  $("#llmModel").value = data.llm_model || "";
  $("#llmApiKey").value = "";
  $("#llmApiKey").placeholder = data.llm_api_key_set ? "已配置(留空表示不修改)" : "未配置";
  const llmBadge = $("#llmBadge");
  llmBadge.hidden = false;
  llmBadge.textContent = data.llm_ready ? "AI 分类已就绪" : "AI 未配置(全部进未分类)";
  llmBadge.className = `badge ${data.llm_ready ? "badge--done" : "badge--skipped"}`;

  // Telegram 连接
  $("#tgApiId").value = data.api_id || "";
  $("#tgApiHash").value = "";
  $("#tgBotToken").value = "";
  $("#tgApiHash").placeholder = data.api_hash_set ? "已配置(留空表示不修改)" : "未配置";
  $("#tgBotToken").placeholder = data.bot_token_set ? "已配置(留空表示不修改)" : "未配置";
  // 明示四项凭证的已配置状态:输入框本身是空的(不回显密钥),
  // 不写清楚会让人误以为"重启后凭证丢了"。
  const credState = $("#tgCredState");
  if (credState) {
    const flags = [
      ["API_ID", data.api_id_set],
      ["API_HASH", data.api_hash_set],
      ["BOT_TOKEN", data.bot_token_set],
      ["白名单", (data.allowed_user_ids || "").trim().length > 0],
    ];
    const ok = flags.filter(([, set]) => set).map(([name]) => name);
    const no = flags.filter(([, set]) => !set).map(([name]) => name);
    credState.innerHTML = ok.length
      ? `已保存在 data/settings.json:${esc(ok.join("、"))} ✓` +
        (no.length ? ` ;未填:${esc(no.join("、"))}` : " —— 四项齐全,重启不会丢失")
      : "尚未保存任何 Telegram 凭证";
  }
  $("#tgAllowedIds").value = data.allowed_user_ids || "";
  const ignoredEl = $("#allowedIgnored");
  const ignored = data.allowed_user_ids_ignored || [];
  if (ignored.length) {
    ignoredEl.hidden = false;
    ignoredEl.textContent = `已忽略无法识别的项:${ignored.join("、")}(仅支持纯数字用户 ID;@用户名 与群/频道 ID 请用 @userinfobot 转成数字)`;
  } else {
    ignoredEl.hidden = true;
    ignoredEl.textContent = "";
  }
  const botBadge = $("#botBadge");
  botBadge.hidden = false;
  $("#botError").textContent = "";
  const status = data.bot_status || (data.telegram_ready ? "running" : "unconfigured");
  if (status === "running") {
    botBadge.textContent = "已连接";
    botBadge.className = "badge badge--done";
  } else if (status === "error") {
    botBadge.textContent = "连接失败";
    botBadge.className = "badge badge--failed";
    $("#botError").textContent = data.bot_error || "";
  } else {
    botBadge.textContent = data.telegram_ready ? "待连接" : "未配置";
    botBadge.className = "badge badge--skipped";
  }

  // 群组 / 频道监听
  const groupChatsEl = $("#groupChats");
  if (groupChatsEl) {
    groupChatsEl.value = data.group_chats || "";
    $("#groupAnySender").value = data.group_any_sender ? "1" : "0";
    const gIgnored = $("#groupIgnored");
    const badGroup = data.group_chats_ignored || [];
    if (badGroup.length) {
      gIgnored.hidden = false;
      gIgnored.textContent = `已忽略无法识别的项:${badGroup.join("、")}(只支持数字 chat_id,形如 -1001234567890;在群里发 /chatid 可获取)`;
    } else {
      gIgnored.hidden = true;
      gIgnored.textContent = "";
    }
    const gBadge = $("#groupBadge");
    gBadge.hidden = false;
    const n = (data.group_chat_ids || []).length;
    if (n) {
      gBadge.textContent = `${n} 个群已开启${data.group_any_sender ? " · 任何人" : " · 仅白名单"}`;
      gBadge.className = "badge badge--done";
    } else {
      gBadge.textContent = "仅私聊";
      gBadge.className = "badge badge--skipped";
    }
  }

  // 主号接管 (>2GB)
  renderUserSettings(data);

  // 媒体库与命名
  $("#libraryMode").checked = !!data.library_mode;
  $("#sidecarText").checked = !!data.sidecar_text;
  $("#nameTemplate").value = data.name_template || "{category}/{title}";

  // 代理
  $("#proxyType").value = data.proxy_type || "";
  $("#proxyHost").value = data.proxy_host || "";
  $("#proxyPort").value = data.proxy_port || "";
  $("#proxyUser").value = data.proxy_user || "";
  $("#proxyPass").value = "";
  $("#proxySecret").value = "";
  $("#proxyPass").placeholder = data.proxy_pass_set ? "已配置(留空表示不修改)" : "未配置";
  $("#proxySecret").placeholder = data.proxy_secret_set ? "已配置(留空表示不修改)" : "未配置";
  $("#proxyRdns").checked = data.proxy_rdns !== false;
  const proxyBadge = $("#proxyBadge");
  proxyBadge.hidden = false;
  proxyBadge.textContent = data.proxy_ready ? "代理已启用" : "直连";
  proxyBadge.className = `badge ${data.proxy_ready ? "badge--done" : "badge--skipped"}`;
}

$("#saveSettingsBtn").addEventListener("click", async () => {
  const btn = $("#saveSettingsBtn");
  btn.disabled = true;
  try {
    const body = {
      categories: editorCategories,
      uncategorized_name: $("#uncategorizedInput").value.trim() || "未分类",
      llm_base_url: $("#llmBaseUrl").value.trim(),
      llm_model: $("#llmModel").value.trim(),
    };
    const key = $("#llmApiKey").value.trim();
    if (key) body.llm_api_key = key;
    // Telegram 凭证:留空的字段不提交(表示保持不变)
    const apiId = $("#tgApiId").value.trim();
    const apiHash = $("#tgApiHash").value.trim();
    const botToken = $("#tgBotToken").value.trim();
    const allowedIds = $("#tgAllowedIds").value.trim();
    if (apiId) body.api_id = apiId;
    if (apiHash) body.api_hash = apiHash;
    if (botToken) body.bot_token = botToken;
    if (allowedIds) body.allowed_user_ids = allowedIds;
    // 群组监听:始终提交(允许显式清空以关闭监听)
    const groupChats = $("#groupChats").value.trim();
    body.group_chats = groupChats;
    body.group_any_sender = $("#groupAnySender").value === "1";
    // 媒体库与命名(始终提交)
    body.library_mode = $("#libraryMode").checked;
    body.sidecar_text = $("#sidecarText").checked;
    const tpl = $("#nameTemplate").value.trim();
    if (tpl) body.name_template = tpl;
    // 代理:类型/host/port 始终提交(允许显式清空关闭代理),密码留空 = 不修改
    body.proxy_type = $("#proxyType").value;
    body.proxy_host = $("#proxyHost").value.trim();
    body.proxy_port = $("#proxyPort").value.trim();
    const proxyUser = $("#proxyUser").value.trim();
    if (proxyUser || !body.proxy_type) body.proxy_user = proxyUser;
    const proxyPass = $("#proxyPass").value.trim();
    if (proxyPass) body.proxy_pass = proxyPass;
    const proxySecret = $("#proxySecret").value.trim();
    if (proxySecret) body.proxy_secret = proxySecret;
    body.proxy_rdns = $("#proxyRdns").checked;
    await api("/api/settings", { method: "PUT", body: JSON.stringify(body) });
    toast("设置已保存,正在应用…");
    await loadSettings();
    refreshOverview();
  } catch (err) {
    if (err.message !== "unauthorized") toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
});

/* ---------------- 主号登录 (>2GB 接管) ---------------- */
function renderUserSettings(data) {
  const badge = $("#userBadge");
  const errEl = $("#userError");
  const connectedBox = $("#userConnectedBox");
  const loginBox = $("#userLoginBox");
  const status = data.user_status || "unconfigured";
  badge.hidden = false;
  errEl.textContent = "";

  if (status === "running" && data.user_connected) {
    const u = data.user_info || {};
    const uname = u.username ? `@${u.username} · ` : "";
    badge.textContent = "已登录";
    badge.className = "badge badge--done";
    connectedBox.hidden = false;
    loginBox.hidden = true;
    $("#userSummary").innerHTML = `已登录主号:<b>${esc(u.name || "User")}</b> (${esc(uname)}ID ${esc(u.user_id)})`;
    resetUserLoginForm();
    return;
  }

  connectedBox.hidden = true;
  loginBox.hidden = false;
  if (status === "error") {
    badge.textContent = "连接失败";
    badge.className = "badge badge--failed";
    errEl.textContent = data.user_error || "主号连接失败";
  } else {
    badge.textContent = "未登录";
    badge.className = "badge badge--skipped";
  }
}

let qrPollTimer = null;
let lastQrUrl = "";

function resetUserLoginForm() {
  stopQrPoll();
  $("#userVerifyBox").hidden = true;
  $("#userPwdField").hidden = true;
  $("#userCode").disabled = false;
  $("#userCode").value = "";
  $("#user2faPwd").value = "";
  $("#userQrBox").hidden = true;
  $("#userQrImg").innerHTML = "";
  $("#userQr2faBox").hidden = true;
  $("#userQr2faPwd").value = "";
  $("#cancelQrBtn").hidden = true;
  $("#startQrBtn").textContent = "生成登录二维码";
}

function stopQrPoll() {
  clearInterval(qrPollTimer);
  qrPollTimer = null;
  lastQrUrl = "";
}

function switchUserLoginMode(mode) {
  document.querySelectorAll("#userLoginTabs [data-login-mode]").forEach((btn) => {
    btn.classList.toggle("is-on", btn.dataset.loginMode === mode);
  });
  $("#userQrPane").hidden = mode !== "qr";
  $("#userPhonePane").hidden = mode !== "phone";
  $("#userError").textContent = "";
}

$("#userLoginTabs").addEventListener("click", (event) => {
  const btn = event.target.closest("[data-login-mode]");
  if (!btn) return;
  switchUserLoginMode(btn.dataset.loginMode);
});

async function startQrLogin() {
  const errEl = $("#userError");
  errEl.textContent = "";
  const btn = $("#startQrBtn");
  const prevText = btn.textContent;
  btn.disabled = true;
  btn.textContent = "生成中…";
  try {
    const res = await api("/api/user/login/qr", { method: "POST" });
    if (res.status === "authorized") {
      toast("主号已登录");
      await loadSettings();
      return;
    }
    resetUserLoginForm();
    lastQrUrl = res.url || "";
    $("#userQrImg").innerHTML = res.svg || "";
    $("#userQrBox").hidden = false;
    $("#cancelQrBtn").hidden = false;
    btn.textContent = "刷新二维码";
    qrPollTimer = setInterval(pollQrStatus, 1500);
  } catch (err) {
    btn.textContent = prevText || "生成登录二维码";
    if (err.message !== "unauthorized") {
      errEl.textContent = err.message;
      toast(err.message, true);
    }
  } finally {
    btn.disabled = false;
  }
}

async function pollQrStatus() {
  if (currentView !== "settings") { stopQrPoll(); return; }
  let res;
  try {
    res = await api("/api/user/login/qr/status");
  } catch {
    return;
  }
  if (res.status === "waiting") {
    if (res.url && res.url !== lastQrUrl && res.svg) {
      lastQrUrl = res.url;
      $("#userQrImg").innerHTML = res.svg;
    }
    return;
  }
  stopQrPoll();
  if (res.status === "authorized") {
    toast("主号扫码登录成功,已开启 2~4 GB 大文件接管");
    resetUserLoginForm();
    await loadSettings();
    refreshOverview();
  } else if (res.status === "need_password") {
    $("#userQrBox").hidden = true;
    $("#userQr2faBox").hidden = false;
    $("#userQr2faPwd").focus();
    toast("已扫码,请输入两步验证密码 (2FA)");
  } else if (res.status === "expired" || res.status === "error") {
    $("#userQrBox").hidden = true;
    $("#cancelQrBtn").hidden = true;
    $("#startQrBtn").textContent = "生成登录二维码";
    $("#userError").textContent = res.error || "二维码已过期,请重新生成";
  }
}

async function verifyQr2fa() {
  const errEl = $("#userError");
  errEl.textContent = "";
  const password = $("#userQr2faPwd").value;
  if (!password) {
    errEl.textContent = "请输入两步验证密码 (2FA)";
    return;
  }
  const btn = $("#verifyQr2faBtn");
  btn.disabled = true;
  try {
    await api("/api/user/login/verify", {
      method: "POST",
      body: JSON.stringify({ code: "", password }),
    });
    toast("主号扫码登录成功,已开启 2~4 GB 大文件接管");
    resetUserLoginForm();
    await loadSettings();
    refreshOverview();
  } catch (err) {
    if (err.message !== "unauthorized") {
      errEl.textContent = err.message;
      toast(err.message, true);
    }
  } finally {
    btn.disabled = false;
  }
}

async function cancelUserLogin() {
  $("#userError").textContent = "";
  resetUserLoginForm();
  try { await api("/api/user/login/cancel", { method: "POST" }); } catch { /* ignore */ }
}

$("#startQrBtn").addEventListener("click", startQrLogin);
$("#cancelQrBtn").addEventListener("click", cancelUserLogin);
$("#cancelQr2faBtn").addEventListener("click", cancelUserLogin);
$("#verifyQr2faBtn").addEventListener("click", verifyQr2fa);
$("#userQr2faPwd").addEventListener("keydown", (event) => {
  if (event.key === "Enter") { event.preventDefault(); verifyQr2fa(); }
});

async function sendUserCode() {
  const phone = $("#userPhone").value.trim();
  const errEl = $("#userError");
  errEl.textContent = "";
  if (!phone) {
    errEl.textContent = "请输入带国际区号的手机号,例如 +8613800138000";
    return;
  }
  const btn = $("#sendCodeBtn");
  btn.disabled = true;
  btn.textContent = "发送中…";
  try {
    const res = await api("/api/user/login/send-code", {
      method: "POST",
      body: JSON.stringify({ phone }),
    });
    if (res.status === "authorized") {
      toast("主号已登录");
      await loadSettings();
      return;
    }
    resetUserLoginForm();
    $("#userVerifyBox").hidden = false;
    $("#userCode").focus();
    toast("验证码已发送至你的 Telegram");
  } catch (err) {
    if (err.message !== "unauthorized") {
      errEl.textContent = err.message;
      toast(err.message, true);
    }
  } finally {
    btn.disabled = false;
    btn.textContent = "发送验证码";
  }
}

async function verifyUserLogin() {
  const errEl = $("#userError");
  errEl.textContent = "";
  const needPwd = !$("#userPwdField").hidden;
  const code = $("#userCode").value.trim();
  const password = $("#user2faPwd").value;
  if (!needPwd && !code) {
    errEl.textContent = "请输入收到的登录验证码";
    return;
  }
  if (needPwd && !password) {
    errEl.textContent = "请输入两步验证密码 (2FA)";
    return;
  }
  const btn = $("#verifyUserBtn");
  btn.disabled = true;
  try {
    const res = await api("/api/user/login/verify", {
      method: "POST",
      body: JSON.stringify({ code, password }),
    });
    if (res.status === "need_password") {
      $("#userCode").disabled = true;
      $("#userPwdField").hidden = false;
      $("#user2faPwd").focus();
      toast("该账号开启了两步验证,请输入 2FA 密码");
      return;
    }
    toast("主号登录成功,已开启 2~4 GB 大文件接管");
    resetUserLoginForm();
    await loadSettings();
    refreshOverview();
  } catch (err) {
    if (err.message !== "unauthorized") {
      errEl.textContent = err.message;
      toast(err.message, true);
    }
  } finally {
    btn.disabled = false;
  }
}

$("#sendCodeBtn").addEventListener("click", sendUserCode);
$("#verifyUserBtn").addEventListener("click", verifyUserLogin);
$("#cancelUserLoginBtn").addEventListener("click", async () => {
  $("#userError").textContent = "";
  resetUserLoginForm();
  try { await api("/api/user/login/cancel", { method: "POST" }); } catch { /* ignore */ }
});
$("#userPhone").addEventListener("keydown", (event) => {
  if (event.key === "Enter") { event.preventDefault(); sendUserCode(); }
});
$("#userCode").addEventListener("keydown", (event) => {
  if (event.key === "Enter") { event.preventDefault(); verifyUserLogin(); }
});
$("#user2faPwd").addEventListener("keydown", (event) => {
  if (event.key === "Enter") { event.preventDefault(); verifyUserLogin(); }
});

$("#userLogoutBtn").addEventListener("click", async (event) => {
  const btn = event.currentTarget;
  if (!btn.classList.contains("is-confirm")) {
    btn.classList.add("is-confirm");
    btn.textContent = "确认退出";
    setTimeout(() => {
      btn.classList.remove("is-confirm");
      btn.textContent = "退出主号登录";
    }, 3000);
    return;
  }
  btn.disabled = true;
  try {
    await api("/api/user/logout", { method: "POST" });
    toast("已退出主号登录");
    await loadSettings();
    refreshOverview();
  } catch (err) {
    if (err.message !== "unauthorized") toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.classList.remove("is-confirm");
    btn.textContent = "退出主号登录";
  }
});

/* ---------------- 频道浏览 ---------------- */
const chanState = {
  channels: [],
  selectedId: 0,
  selectedTitle: "",
  selectedNoforwards: false,
  messages: [],
  nextOffsetId: 0,
  hasMore: false,
  msgQuery: "",
  beforeDate: "",
  mediaType: "",
  fuzzy: false,
};

function fmtClock(sec) {
  sec = Math.floor(Number(sec) || 0);
  if (sec <= 0) return "";
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  return h
    ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`
    : `${m}:${String(s).padStart(2, "0")}`;
}

async function loadChannels(refresh = false) {
  const listEl = $("#channelList");
  listEl.innerHTML = `<div class="empty">加载频道列表中…</div>`;
  const q = ($("#chanSearchInput").value || "").trim();
  const params = new URLSearchParams();
  if (q) params.set("q", q);
  if (refresh) params.set("refresh", "1");
  let data;
  try {
    data = await api(`/api/channels?${params}`);
  } catch (err) {
    if (err.message !== "unauthorized") toast(err.message, true);
    return;
  }
  if (!data.connected) {
    $("#channelsNeedUser").hidden = false;
    $("#channelsMain").hidden = true;
    return;
  }
  $("#channelsNeedUser").hidden = true;
  $("#channelsMain").hidden = false;
  chanState.channels = data.items || [];
  renderChannelList();
}

function renderChannelList() {
  const listEl = $("#channelList");
  const q = ($("#chanSearchInput").value || "").trim().toLowerCase();
  const items = chanState.channels.filter((c) => {
    if (!q) return true;
    return c.title.toLowerCase().includes(q)
      || (c.username && c.username.toLowerCase().includes(q))
      || String(c.id).includes(q);
  });
  if (!items.length) {
    listEl.innerHTML = `<div class="empty">没有匹配的频道或群组</div>`;
    return;
  }
  listEl.innerHTML = items.map((c) => {
    const sub = c.username ? `@${c.username}` : (c.kind === "channel" ? "私有频道" : "群组");
    const on = c.id === chanState.selectedId ? "is-on" : "";
    return `
      <button type="button" class="chan-item ${on}" data-chan-id="${c.id}">
        <div class="chan-item-meta">
          <div class="chan-item-title" title="${esc(c.title)}">${esc(c.title)}</div>
          <div class="chan-item-sub">${esc(sub)}</div>
        </div>
        ${c.noforwards ? `<span class="badge badge--skipped">受限</span>` : ""}
      </button>`;
  }).join("");
}

function updateChanBatchBar() {
  const checks = [...document.querySelectorAll("#chanMsgList .chan-check:checked")];
  $("#chanBatchCount").textContent = String(checks.length);
  $("#chanBatchDlBtn").disabled = !checks.length;
}

async function loadChannelMessages(append = false) {
  if (!chanState.selectedId) return;
  const listEl = $("#chanMsgList");
  const pager = $("#chanPager");
  if (!append) {
    chanState.messages = [];
    chanState.nextOffsetId = 0;
    listEl.innerHTML = `<div class="empty">加载媒体消息中…</div>`;
    pager.hidden = true;
  } else {
    $("#chanLoadMoreBtn").disabled = true;
    $("#chanLoadMoreBtn").textContent = "加载中…";
  }

  const params = new URLSearchParams({ limit: "24" });
  if (append && chanState.nextOffsetId) params.set("offset_id", String(chanState.nextOffsetId));
  if (chanState.msgQuery) params.set("q", chanState.msgQuery);
  if (chanState.beforeDate) params.set("before_date", chanState.beforeDate);
  if (chanState.mediaType) params.set("media_type", chanState.mediaType);
  if (chanState.fuzzy) params.set("fuzzy", "1");

  let data;
  try {
    data = await api(`/api/channels/${chanState.selectedId}/messages?${params}`);
  } catch (err) {
    if (err.message !== "unauthorized") {
      toast(err.message, true);
      if (!append) listEl.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
    }
    $("#chanLoadMoreBtn").disabled = false;
    $("#chanLoadMoreBtn").textContent = "加载更多";
    return;
  }

  chanState.messages = append ? chanState.messages.concat(data.items || []) : (data.items || []);
  chanState.nextOffsetId = data.next_offset_id || 0;
  chanState.hasMore = !!data.has_more;
  renderChannelMessages();
  pager.hidden = !chanState.hasMore;
  $("#chanLoadMoreBtn").disabled = false;
  $("#chanLoadMoreBtn").textContent = "加载更多";
}

function renderChannelMessages() {
  const listEl = $("#chanMsgList");
  $("#chanCheckAll").checked = false;
  if (!chanState.messages.length) {
    listEl.innerHTML = `<div class="empty">该频道暂无可下载的媒体文件</div>`;
    updateChanBatchBar();
    return;
  }
  listEl.innerHTML = chanState.messages.map((m) => {
    const title = m.caption || m.file_name || `(媒体 #${m.message_id})`;
    const thumb = m.has_thumb
      ? `<img class="chan-thumb" loading="lazy" src="/api/channels/${m.chat_id}/messages/${m.message_id}/thumb" alt="" />`
      : `<div class="chan-thumb">${m.is_video ? "视频" : "文件"}</div>`;
    const meta = [fmtBytes(m.size)];
    if (m.duration) meta.push(fmtClock(m.duration));
    if (m.width && m.height) meta.push(`${m.width}×${m.height}`);
    if (m.date) meta.push(relTime(m.date));
    const disabled = m.downloaded || m.too_large;
    let actionHtml = `<button type="button" class="btn" data-chan-dl="${m.message_id}" style="min-height:34px;padding:6px 12px">下载</button>`;
    if (m.downloaded) {
      actionHtml = `<span class="badge badge--done">已入队/完成</span>`;
    } else if (m.too_large) {
      actionHtml = `<span class="badge badge--failed">超 4GB</span>`;
    }
    return `
      <div class="chan-msg" data-msg-id="${m.message_id}">
        <input type="checkbox" class="row-check chan-check" data-chan-check="${m.message_id}" ${disabled ? "disabled" : ""} />
        ${thumb}
        <div class="chan-msg-body">
          <div class="chan-msg-title" title="${esc(title)}">${esc(title)}</div>
          <div class="chan-msg-sub">${meta.map((x) => `<span>${esc(x)}</span>`).join("")}</div>
        </div>
        ${actionHtml}
      </div>`;
  }).join("");
  updateChanBatchBar();
}

async function enqueueChannelMessageIds(ids) {
  if (!ids.length || !chanState.selectedId) return;
  try {
    const res = await api(`/api/channels/${chanState.selectedId}/download`, {
      method: "POST",
      body: JSON.stringify({ message_ids: ids }),
    });
    const qn = (res.queued || []).length;
    const sn = (res.skipped || []).length;
    const en = (res.errors || []).length;
    toast(`已入队 ${qn} 个${sn ? ` · 跳过 ${sn} 个` : ""}${en ? ` · 失败 ${en} 个` : ""}`, en > 0 && qn === 0);
    const doneIds = new Set([...(res.queued || []), ...(res.skipped || [])].map((x) => x.message_id));
    chanState.messages.forEach((m) => { if (doneIds.has(m.message_id)) m.downloaded = true; });
    renderChannelMessages();
  } catch (err) {
    if (err.message !== "unauthorized") toast(err.message, true);
  }
}

$("#channelList").addEventListener("click", (event) => {
  const btn = event.target.closest("[data-chan-id]");
  if (!btn) return;
  const id = Number(btn.dataset.chanId);
  const ch = chanState.channels.find((x) => x.id === id);
  chanState.selectedId = id;
  chanState.selectedTitle = ch ? ch.title : String(id);
  chanState.selectedNoforwards = !!(ch && ch.noforwards);
  chanState.msgQuery = "";
  chanState.beforeDate = "";
  chanState.mediaType = "";
  chanState.fuzzy = false;
  $("#chanMsgSearch").value = "";
  $("#chanDateInput").value = "";
  $("#chanMediaType").value = "";
  $("#chanFuzzy").checked = false;
  $("#chanCurrentTitle").textContent = chanState.selectedTitle;
  const badge = $("#chanCurrentBadge");
  if (chanState.selectedNoforwards) {
    badge.hidden = false;
    badge.textContent = "禁止转发频道 · 主号直下";
    badge.className = "badge badge--skipped";
  } else {
    badge.hidden = true;
  }
  $("#chanBatchBar").hidden = false;
  renderChannelList();
  loadChannelMessages(false);
});

$("#chanRefreshBtn").addEventListener("click", () => loadChannels(true));
$("#chanSearchInput").addEventListener("input", () => renderChannelList());
$("#chanLoadMoreBtn").addEventListener("click", () => loadChannelMessages(true));

let chanSearchTimer = null;
$("#chanMsgSearch").addEventListener("input", (event) => {
  clearTimeout(chanSearchTimer);
  chanSearchTimer = setTimeout(() => {
    chanState.msgQuery = event.target.value.trim();
    loadChannelMessages(false);
  }, 350);
});

$("#chanMediaType").addEventListener("change", (event) => {
  chanState.mediaType = event.target.value;
  loadChannelMessages(false);
});

$("#chanDateInput").addEventListener("change", (event) => {
  chanState.beforeDate = event.target.value;
  loadChannelMessages(false);
});

$("#chanFuzzy").addEventListener("change", (event) => {
  chanState.fuzzy = event.target.checked;
  if (chanState.msgQuery) loadChannelMessages(false);
});

$("#chanCheckAll").addEventListener("change", (event) => {
  const on = event.target.checked;
  document.querySelectorAll("#chanMsgList .chan-check:not(:disabled)").forEach((box) => {
    box.checked = on;
  });
  updateChanBatchBar();
});

$("#chanMsgList").addEventListener("change", (event) => {
  if (event.target.classList && event.target.classList.contains("chan-check")) {
    updateChanBatchBar();
  }
});

$("#chanMsgList").addEventListener("click", async (event) => {
  const btn = event.target.closest("[data-chan-dl]");
  if (!btn) return;
  btn.disabled = true;
  await enqueueChannelMessageIds([Number(btn.dataset.chanDl)]);
});

$("#chanBatchDlBtn").addEventListener("click", async () => {
  const ids = [...document.querySelectorAll("#chanMsgList .chan-check:checked")].map((b) => Number(b.dataset.chanCheck));
  if (!ids.length) return;
  $("#chanBatchDlBtn").disabled = true;
  await enqueueChannelMessageIds(ids);
});

async function submitChannelLink() {
  const input = $("#linkInput");
  const link = input.value.trim();
  if (!link) { toast("请先粘贴 t.me 消息链接", true); return; }
  const btn = $("#linkDownloadBtn");
  btn.disabled = true;
  btn.textContent = "解析中…";
  try {
    const res = await api("/api/channels/download-link", {
      method: "POST",
      body: JSON.stringify({ link }),
    });
    const qn = (res.queued || []).length;
    const sn = (res.skipped || []).length;
    const en = (res.errors || []).length;
    if (qn > 0) input.value = "";
    const firstErr = en ? (res.errors[0].detail || "解析失败") : "";
    toast(
      qn > 0
        ? `已入队 ${qn} 个${sn ? ` · 跳过 ${sn} 个` : ""}${en ? ` · 失败 ${en} 个` : ""}`
        : (firstErr || (sn ? "该文件已下载过(已跳过)" : "未找到可下载媒体")),
      en > 0 && qn === 0
    );
  } catch (err) {
    if (err.message !== "unauthorized") toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "解析链接下载";
  }
}

$("#linkDownloadBtn").addEventListener("click", submitChannelLink);
$("#linkInput").addEventListener("keydown", (event) => {
  if (event.key === "Enter") { event.preventDefault(); submitChannelLink(); }
});

/* ---------------- 启动 ---------------- */
async function boot() {
  try {
    await api("/api/overview");
  } catch {
    return; // 401 已弹出登录框;其他错误静默重试
  }
  showView("dashboard");
}

boot();
