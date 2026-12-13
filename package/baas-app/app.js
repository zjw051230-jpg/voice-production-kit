(function () {
  "use strict";

  const state = { app: null, baasRows: [], localRows: [], demo: false, unsubscribe: null, connected: false };
  const $ = (id) => document.getElementById(id);
  const configKeys = { appKey: "voice_baas_app_key", baseUrl: "voice_baas_base_url", agentUrl: "voice_local_agent_url" };
  const CLOUD_ALLOWED_FIELDS = Object.freeze([
    "external_key", "project", "task_id", "stage", "status", "done", "total",
    "downloaded", "complete", "qc_verdict", "updated_at", "synced_from", "synced_at"
  ]);
  const demoRows = [
    { key: "demo::task_demo_01", project: "演示项目", task_id: "task_demo_01", script: "示例剧本", role: "月儿", line: "这是一个协作任务示例。", status: "已完成", stage: "已交付", done: 4, total: 4, downloaded: 4, complete: true, updated_at: "演示数据" },
    { key: "demo::task_demo_02", project: "演示项目", task_id: "task_demo_02", script: "示例剧本", role: "阿瓜", line: "本机代理连接后会显示真实状态。", status: "生成中", stage: "生产中", done: 1, total: 4, downloaded: 0, complete: false, updated_at: "演示数据" }
  ];

  function getConfig() {
    return {
      appKey: $("appKey").value.trim() || localStorage.getItem(configKeys.appKey) || "",
      baseUrl: $("baseUrl").value.trim() || localStorage.getItem(configKeys.baseUrl) || "",
      agentUrl: $("agentUrl").value.trim() || localStorage.getItem(configKeys.agentUrl) || defaultAgentUrl()
    };
  }

  function defaultAgentUrl() {
    const origin = window.location.origin;
    return /^http:\/\/(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}$/.test(origin)
      ? origin
      : "http://127.0.0.1:8765";
  }

  function saveConfig(c) {
    Object.entries(configKeys).forEach(([field, key]) => localStorage.setItem(key, c[field]));
  }

  function say(text, kind) {
    const el = $("notice"); el.textContent = text; el.className = "notice" + (kind ? " " + kind : "");
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value).replace(/[&<>\"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" }[ch]));
  }

  function normalizeDoc(doc) {
    const data = doc && doc.data && typeof doc.data === "object" ? doc.data : (doc || {});
    return { ...data, id: doc && doc.id || data.id || "", key: data.key || data.external_key || data.task_key || data.task_id || "" };
  }

  function sanitizeTaskForCloud(row) {
    const source = row && typeof row === "object" ? row : {};
    const result = {};
    CLOUD_ALLOWED_FIELDS.forEach((field) => {
      if (field === "external_key") {
        const value = source.external_key || source.key;
        if (value !== undefined && value !== null && value !== "") result.external_key = value;
      } else if (Object.prototype.hasOwnProperty.call(source, field)) {
        result[field] = source[field];
      }
    });
    return result;
  }

  function stateClass(row) {
    const s = String(row.status || "");
    if (["已完成", "已交付", "已结束（含失败）"].includes(s)) return "done";
    if (["生成中", "已提交", "生产中"].includes(s)) return "running";
    if (["素材缺失", "拉回失败", "成品缺失", "需处理"].includes(s)) return "attention";
    return "";
  }

  function rowKey(row) {
    return row && (row.key || row.external_key || row.task_id) || "";
  }

  function mergeRows(localRows, baasRows) {
    const locals = Array.isArray(localRows) ? localRows : [];
    const remotes = Array.isArray(baasRows) ? baasRows : [];
    const localByKey = new Map();
    locals.forEach((row) => { const key = rowKey(row); if (key) localByKey.set(key, row); });
    const byKey = new Map();
    [...remotes, ...locals].forEach((row) => {
      const key = rowKey(row);
      if (!key) return;
      const safeRow = {};
      CLOUD_ALLOWED_FIELDS.forEach((field) => {
        if (Object.prototype.hasOwnProperty.call(row, field)) safeRow[field] = row[field];
      });
      safeRow.key = key;
      byKey.set(key, { ...byKey.get(key), ...safeRow, key });
    });
    return [...byKey.values()].map((row) => {
      const local = localByKey.get(row.key);
      const merged = { ...row, complete: Boolean(local && local.complete === true) };
      delete merged.can_open;
      delete merged.output_dir;
      return merged;
    }).sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
  }

  function render() {
    const rows = state.demo ? demoRows : mergeRows(state.localRows, state.baasRows);
    const running = rows.filter((r) => ["生成中", "已提交", "生产中"].includes(r.status)).length;
    const attention = rows.filter((r) => ["素材缺失", "拉回失败", "成品缺失", "需处理"].includes(r.status)).length;
    const complete = rows.filter((r) => r.complete === true).length;
    $("localCount").textContent = state.demo ? "演示" : state.localRows.length;
    $("runningCount").textContent = running;
    $("attentionCount").textContent = attention;
    $("completeCount").textContent = complete;
    $("taskRows").innerHTML = rows.length ? rows.map((row) => {
      const total = Number(row.total || 0), done = Number(row.done || row.downloaded || 0);
      const percent = total ? Math.min(100, Math.round(done * 100 / total)) : 0;
      const localComplete = state.localRows.some((local) => rowKey(local) === row.key && local.complete === true);
      const canOpen = localComplete && row.complete === true;
      return `<tr><td>${escapeHtml(row.project || "未命名项目")}<br><span class="task-id">${escapeHtml(row.task_id || "")}</span></td>` +
        `<td>${escapeHtml(row.stage || "未填写")}</td><td class="line">${escapeHtml(row.qc_verdict || "未质检")}</td>` +
        `<td><span class="state ${stateClass(row)}">${escapeHtml(row.status || "未知")}</span></td>` +
        `<td class="progress"><div>${done}/${total || "?"}</div><div class="progress-bar"><i style="width:${percent}%"></i></div></td>` +
        `<td>${escapeHtml(row.updated_at || "")}</td><td>${canOpen ? `<button data-open="${escapeHtml(row.key)}">打开成品</button>` : ""}</td></tr>`;
    }).join("") : `<tr><td colspan="7" class="empty">暂无任务。先启动本地代理，或连接 BaaS。</td></tr>`;
    document.querySelectorAll("[data-open]").forEach((button) => button.addEventListener("click", () => openOutput(button.dataset.open)));
  }

  async function loadLocal() {
    const c = getConfig();
    try {
      const health = await fetch(c.agentUrl.replace(/\/$/, "") + "/api/health");
      if (!health.ok) throw new Error("本地代理返回错误");
      const payload = await (await fetch(c.agentUrl.replace(/\/$/, "") + "/api/scan")).json();
      state.localRows = Array.isArray(payload.tasks) ? payload.tasks : [];
      $("agentState").textContent = "在线"; $("agentState").className = "ok";
      say(`本地代理在线，已读取 ${state.localRows.length} 条任务。`, "ok");
    } catch (error) {
      state.localRows = []; $("agentState").textContent = "离线"; $("agentState").className = "warn";
      say("本地代理未连接：" + (error.message || error), "");
    }
    render();
  }

  async function connectBaas() {
    state.connected = false; $("sync").disabled = true;
    const c = getConfig(); saveConfig(c); $("appKey").value = c.appKey; $("baseUrl").value = c.baseUrl; $("agentUrl").value = c.agentUrl;
    const sdk = window.CollabBaaS || window.VoiceBaaS;
    if (!sdk) { say("未加载外部 BaaS SDK；当前仍可使用本地代理和示例模式。", "error"); return; }
    if (!c.appKey || !c.baseUrl) { say("请填写公开 appKey 和 BaaS 地址（勿填写 API Key）。", "error"); return; }
    try {
      state.app = sdk.init({ appKey: c.appKey, baseUrl: c.baseUrl });
      await state.app.auth.sso({ redirectOnGuest: true });
      const me = state.app.auth.currentUser(); $("connectionState").textContent = me && (me.display_name || me.email) || "已登录"; $("connectionState").className = "badge ok";
      await loadBaas();
      if (state.unsubscribe) state.unsubscribe();
      state.unsubscribe = state.app.collection("tasks").subscribe(loadBaas);
      state.connected = true; $("sync").disabled = false; say("BaaS 已连接，任务会实时刷新。", "ok");
    } catch (error) { $("connectionState").textContent = "连接失败"; $("connectionState").className = "badge warn"; say("BaaS 连接失败：" + (error.message || error), "error"); }
  }

  async function loadBaas() {
    if (!state.app) return;
    try { const result = await state.app.collection("tasks").list({ limit: 500, orderBy: "updated_at", desc: true }); state.baasRows = (result.docs || []).map(normalizeDoc); render(); }
    catch (error) { say("读取 BaaS 任务失败：" + (error.message || error), "error"); }
  }

  async function syncToBaas() {
    if (!state.connected || !state.app) return;
    const tasks = state.localRows;
    try {
      for (const row of tasks) {
        const data = sanitizeTaskForCloud({ ...row, external_key: row.key, synced_from: "local-agent", synced_at: new Date().toISOString() });
        if (!data.external_key) continue;
        const found = await state.app.collection("tasks").list({ where: { external_key: row.key }, limit: 1 });
        if (found.docs && found.docs[0]) await state.app.collection("tasks").update(found.docs[0].id, data);
        else await state.app.collection("tasks").create(data);
      }
      await loadBaas(); say(`已同步 ${tasks.length} 条本机任务到 BaaS。`, "ok");
    } catch (error) { say("同步失败：" + (error.message || error), "error"); }
  }

  async function openOutput(key) {
    if (!state.localRows.some((row) => rowKey(row) === key && row.complete === true)) {
      say("只有本机确认完成的任务可以打开成品。", "error"); return;
    }
    const c = getConfig();
    const tokenMeta = document.querySelector('meta[name="voice-agent-token"]');
    const token = tokenMeta ? tokenMeta.content : "";
    try { const response = await fetch(c.agentUrl.replace(/\/$/, "") + "/api/open-output", { method: "POST", headers: { "Content-Type": "application/json", "X-Voice-Agent-Token": token }, body: JSON.stringify({ key }) }); if (!response.ok) throw new Error(await response.text()); say("已请求本机打开成品目录。", "ok"); }
    catch (error) { say("打开成品失败：" + (error.message || error), "error"); }
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { sanitizeTaskForCloud, mergeRows, CLOUD_ALLOWED_FIELDS };
  }
  if (typeof document === "undefined") return;

  $("connectBaas").addEventListener("click", connectBaas);
  $("refresh").addEventListener("click", () => { loadLocal(); loadBaas(); });
  $("sync").addEventListener("click", syncToBaas);
  $("demo").addEventListener("click", () => { state.demo = !state.demo; $("demo").textContent = state.demo ? "隐藏示例" : "显示示例"; render(); });
  ["appKey", "baseUrl"].forEach((id) => $(id).value = localStorage.getItem(configKeys[id]) || $(id).value);
  const tokenMeta = document.querySelector('meta[name="voice-agent-token"]');
  const agentPageOrigin = tokenMeta && tokenMeta.content ? window.location.origin : "";
  $("agentUrl").value = agentPageOrigin || localStorage.getItem(configKeys.agentUrl) || defaultAgentUrl();
  loadLocal(); render();
})();
