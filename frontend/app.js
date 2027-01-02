/* Antigravity Studio — Client Application */

const state = {
  token: localStorage.getItem("ag_studio_token") || "",
  theme: localStorage.getItem("ag_studio_theme") || "dark",
  health: null,
  settings: null,
  projects: [],
  sessions: [],
  activeProjectId: null,
  activeSessionId: null,
  messages: [],
  pendingApprovals: [],
  pendingAttachments: [],
  ws: null,
  wsLastMessageAt: 0,
  wsPingTimer: null,
  wsPongTimer: null,
  wsReconnectTimer: null,
  resyncInFlight: false,
  isStreaming: false,
  streamDraft: null,
  streamDom: null,
  streamRenderRaf: null,
  autoScroll: true,
  scrollingToBottom: false,
  openThoughtKeys: new Set(),
  lastFailedPrompt: "",
  swRegistration: null,
  openFilePath: null,
  openFileOriginal: "",
  hostEnvCustom: {},
  hostEnvDeletedKeys: [],
  termWs: null,
  termCwd: "",
  termRunning: false,
  termHistory: [],
  termHistoryIdx: -1,
  termEscCarry: "",
  termPendingCR: false,
  rebootInProgress: false,
  reviewFilter: "all",
  reviewData: null,
  reviewOpenPath: null,
  memoryTab: "project",
  setupPollTimer: null,
  commonLibrariesDraft: {
    auto_install_on_new_project: true,
    python_create_venv: true,
    python_packages: [],
    node_init_package_json: true,
    node_packages: [],
    custom_setup_commands: [],
  },
  selectedRoleId: localStorage.getItem("ag_selected_role") || "coder",
  selectedPipelineId: localStorage.getItem("ag_selected_pipeline") || "",
  agentRolesDraft: [],
  deliveryMode: localStorage.getItem("ag_delivery_mode") || "queue",
  queuedMessages: [],
  blueprintData: null,
  blueprintPollTimer: null,
  blueprintLastJob: null,
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

/* ---------- Utilities ---------- */

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function showToast(message) {
  const el = $("#toast");
  el.textContent = message;
  el.classList.remove("hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.classList.add("hidden"), 2600);
}

async function apiFetch(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (state.token) {
    headers["X-Studio-Token"] = state.token;
  }
  if (options.body && !(options.body instanceof FormData) && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  const res = await fetch(path, { ...options, headers });
  if (res.status === 401) {
    $("#pin-overlay").classList.remove("hidden");
    throw new Error("PIN authentication required");
  }
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const data = await res.json();
      if (data.detail) detail = data.detail;
    } catch {}
    throw new Error(detail);
  }
  return res.json();
}

function renderMarkdown(raw) {
  const text = String(raw || "");
  const codeBlocks = [];
  const withPlaceholders = text.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, (_m, lang, code) => {
    const idx = codeBlocks.length;
    codeBlocks.push({ lang: lang || "text", code });
    return `@@CODEBLOCK_${idx}@@`;
  });

  const lines = withPlaceholders.split("\n");
  const html = [];
  let inList = false;

  for (const line of lines) {
    const cbMatch = line.trim().match(/^@@CODEBLOCK_(\d+)@@$/);
    if (cbMatch) {
      if (inList) { html.push("</ul>"); inList = false; }
      const blk = codeBlocks[Number(cbMatch[1])];
      html.push(
        `<div class="code-block">` +
          `<div class="code-block-header"><span>${escapeHtml(blk.lang)}</span>` +
          `<button type="button" class="code-copy-btn" data-copy-idx="${cbMatch[1]}">Copy</button></div>` +
          `<pre><code>${escapeHtml(blk.code)}</code></pre>` +
        `</div>`
      );
      continue;
    }

    if (/^###\s+/.test(line)) {
      if (inList) { html.push("</ul>"); inList = false; }
      html.push(`<h3>${formatInline(line.replace(/^###\s+/, ""))}</h3>`);
    } else if (/^##\s+/.test(line)) {
      if (inList) { html.push("</ul>"); inList = false; }
      html.push(`<h2>${formatInline(line.replace(/^##\s+/, ""))}</h2>`);
    } else if (/^#\s+/.test(line)) {
      if (inList) { html.push("</ul>"); inList = false; }
      html.push(`<h1>${formatInline(line.replace(/^#\s+/, ""))}</h1>`);
    } else if (/^>\s?/.test(line)) {
      if (inList) { html.push("</ul>"); inList = false; }
      html.push(`<blockquote>${formatInline(line.replace(/^>\s?/, ""))}</blockquote>`);
    } else if (/^[-*]\s+/.test(line)) {
      if (!inList) { html.push("<ul>"); inList = true; }
      html.push(`<li>${formatInline(line.replace(/^[-*]\s+/, ""))}</li>`);
    } else if (line.trim() === "") {
      if (inList) { html.push("</ul>"); inList = false; }
    } else {
      if (inList) { html.push("</ul>"); inList = false; }
      html.push(`<p>${formatInline(line)}</p>`);
    }
  }
  if (inList) html.push("</ul>");

  const container = document.createElement("div");
  container.className = "md-body";
  container.innerHTML = html.join("");
  container.querySelectorAll(".code-copy-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const blk = codeBlocks[Number(btn.dataset.copyIdx)];
      navigator.clipboard.writeText(blk.code).then(() => {
        btn.textContent = "Copied";
        setTimeout(() => (btn.textContent = "Copy"), 1500);
      });
    });
  });
  return container;
}

function formatInline(str) {
  let out = escapeHtml(str);
  out = out.replace(/`([^`]+)`/g, "<code>$1</code>");
  out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/\*([^*]+)\*/g, "<em>$1</em>");
  out = out.replace(
    /\[([^\]]+)\]\((https?:\/\/[^)]+)\)/g,
    '<a href="$2" target="_blank" rel="noopener">$1</a>'
  );
  return out;
}

/* ---------- Theme & Mobile Navigation ---------- */

function applyTheme(theme) {
  state.theme = theme;
  document.documentElement.setAttribute("data-theme", theme);
  localStorage.setItem("ag_studio_theme", theme);
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", theme === "dark" ? "#111214" : "#f8f7f4");
}

function setMobileView(view) {
  if (view === "settings") {
    openSettingsModal();
    return;
  }
  $$(".mobile-nav-btn").forEach((b) =>
    b.classList.toggle("active", b.dataset.mobileView === view)
  );
  $("#chat-pane").classList.toggle("active-mobile", view === "chat");
  $("#inspector-pane").classList.toggle("active-mobile", view === "files");
  $("#sidebar-pane").classList.toggle("active-mobile", view === "projects");
}

/* ---------- Bootstrap & Auth ---------- */

async function bootstrap() {
  applyTheme(state.theme);

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker
      .register("/sw.js")
      .then((reg) => {
        state.swRegistration = reg;
      })
      .catch(() => {});
  }
  updateNotificationBell();
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      document.title = "Antigravity Studio — Local Gemma 4 Workspace";
      resyncActiveSession({ forceReconnectWs: false });
    }
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      resyncActiveSession({ forceReconnectWs: true });
    }
  });
  window.addEventListener("online", () => {
    resyncActiveSession({ forceReconnectWs: true });
  });
  window.addEventListener("focus", () => {
    if (
      !document.hidden &&
      state.activeSessionId &&
      (!state.ws ||
        state.ws.readyState !== WebSocket.OPEN ||
        Date.now() - state.wsLastMessageAt > 15000)
    ) {
      resyncActiveSession({ forceReconnectWs: false });
    }
  });

  try {
    state.health = await fetch("/api/health").then((r) => r.json());
  } catch (err) {
    showToast("Cannot reach Antigravity Studio backend.");
    return;
  }

  updateHeaderBadges();

  if (state.health.pin_required && !state.token) {
    $("#pin-overlay").classList.remove("hidden");
    $("#pin-input").focus();
    return;
  }

  try {
    await loadAllData();
  } catch (err) {
    if (String(err.message).includes("PIN")) {
      $("#pin-overlay").classList.remove("hidden");
    } else {
      showToast(err.message);
    }
  }
}

function updateHeaderBadges() {
  if (!state.health) return;
  const prof = state.health.active_profile || {};
  const label = prof.provider === "litert"
    ? `LiteRT · ${prof.litert_backend || "gpu"}`
    : prof.model || prof.name || "gemma4:12b";
  $("#active-model-label").textContent = label;
  $("#host-badge").textContent = `${state.health.platform} · ${state.health.machine}`;

  const isDemo = Boolean(state.health.demo_mode);
  $("#demo-badge").classList.toggle("hidden", !isDemo);
  $("#status-dot").classList.toggle("demo", isDemo);
}

function updateNotificationBell() {
  const btn = $("#btn-notifications");
  if (!btn) return;
  const granted = "Notification" in window && Notification.permission === "granted";
  btn.classList.toggle("notify-on", granted);
  btn.title = granted
    ? "Notifications enabled (click to send a test alert)"
    : "Enable desktop & Pixel notifications";
}

function playChime(kind = "done") {
  if (state.settings && state.settings.notify_sound === false) return;
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const now = ctx.currentTime;
    const notes = kind === "urgent" ? [660, 880] : [523.25, 659.25];
    notes.forEach((freq, i) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, now + i * 0.11);
      gain.gain.setValueAtTime(0.001, now + i * 0.11);
      gain.gain.exponentialRampToValueAtTime(0.08, now + i * 0.11 + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + i * 0.11 + 0.22);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + i * 0.11);
      osc.stop(now + i * 0.11 + 0.24);
    });
  } catch {}
}

async function notifyUser(title, body, { urgent = false, always = false } = {}) {
  if (!always && !document.hidden && !urgent) {
    playChime("done");
    return;
  }
  playChime(urgent ? "urgent" : "done");

  if (document.hidden) {
    document.title = `${urgent ? "● " : "✓ "}${title} — Antigravity Studio`;
  }

  if (!("Notification" in window) || Notification.permission !== "granted") return;
  const opts = {
    body: String(body || "").slice(0, 140),
    icon: "/static/icon.svg",
    badge: "/static/icon.svg",
    tag: urgent ? "ag-studio-approval" : "ag-studio-status",
    renotify: true,
  };
  try {
    if (state.swRegistration && state.swRegistration.showNotification) {
      await state.swRegistration.showNotification(title, opts);
    } else {
      new Notification(title, opts);
    }
  } catch {}
}

async function requestOrTestNotifications() {
  if (!("Notification" in window)) {
    showToast("This browser does not support notifications. (On Pixel, use HTTPS via Tailscale Serve.)");
    return;
  }
  if (Notification.permission === "denied") {
    showToast("Notifications are blocked in your browser site settings.");
    return;
  }
  if (Notification.permission !== "granted") {
    const perm = await Notification.requestPermission();
    updateNotificationBell();
    if (perm !== "granted") {
      showToast("Notification permission not granted.");
      return;
    }
  }
  updateNotificationBell();
  await notifyUser("Antigravity Studio", "Notifications are active on this device!", {
    always: true,
  });
  showToast("Test notification sent");
}

function showActivityBar(
  text,
  mode = "active",
  { showRetry = false, showHandoff = false, showContinue = false } = {}
) {
  const bar = $("#activity-bar");
  const dot = $("#activity-dot");
  const label = $("#activity-text");
  const retryBtn = $("#btn-retry-turn");
  const handoffBtn = $("#btn-handoff-turn");
  const continueBtn = $("#btn-continue-turn");
  if (!bar) return;

  bar.classList.remove("hidden", "slow", "stalled");
  dot.classList.remove("active", "slow", "waiting", "stalled");

  if (mode === "slow") bar.classList.add("slow");
  if (mode === "stalled") bar.classList.add("stalled");
  dot.classList.add(mode);
  label.textContent = text;
  if (retryBtn) retryBtn.classList.toggle("hidden", !showRetry);
  if (handoffBtn) handoffBtn.classList.toggle("hidden", !showHandoff);
  if (continueBtn) continueBtn.classList.toggle("hidden", !showContinue);
}

function hideActivityBar() {
  const bar = $("#activity-bar");
  if (bar) bar.classList.add("hidden");
}

function formatHeartbeatText(ev) {
  const phaseMap = {
    connecting: "Starting agent session",
    prefilling: "Prefilling prompt",
    thinking: "Thinking",
    tool_running: ev.detail ? `Running ${ev.detail}` : "Running tool",
    writing: "Writing response",
    waiting_approval: "Waiting for your approval",
  };
  const label = phaseMap[ev.phase] || "Working";
  const elapsed = `${ev.elapsed_sec || 0}s`;
  if (ev.phase === "waiting_approval") {
    return `${label} · ${elapsed}`;
  }
  const effectiveTimeout =
    typeof ev.effective_timeout === "number"
      ? ev.effective_timeout
      : state.settings?.stall_timeout_seconds ?? 120;
  if (ev.state === "slow") {
    const timeoutNote = effectiveTimeout > 0 ? ` · auto-timeout at ${effectiveTimeout}s` : "";
    const reason =
      ev.phase === "prefilling" || ev.phase === "connecting"
        ? `Prefilling large prompt (${ev.idle_sec}s elapsed)`
        : ev.phase === "tool_running"
        ? `Waiting on ${ev.detail || "tool"} / prefill (${ev.idle_sec}s)`
        : `Slow / waiting on model — ${ev.idle_sec}s since last token`;
    return `${reason}${timeoutNote}`;
  }
  const parts = [`${label}…`, elapsed];
  if (ev.tool_count > 0) {
    parts.push(
      ev.max_tool_calls > 0
        ? `${ev.tool_count}/${ev.max_tool_calls} tools`
        : `${ev.tool_count} tools`
    );
  }
  if (ev.est_tokens > 0) {
    const rate = ev.tok_per_sec > 0 ? ` (${ev.tok_per_sec} tok/s)` : "";
    parts.push(`~${ev.est_tokens} tok${rate}`);
  } else if (ev.chunks) {
    parts.push(`${ev.chunks} chunks`);
  }
  return parts.join(" · ");
}

function updateSendShortcutHint() {
  const mode = state.settings?.send_shortcut || "shift_enter";
  const hintEl = $("#composer-shortcut-hint");
  const sendBtn = $("#btn-send");
  if (mode === "enter") {
    if (hintEl) hintEl.textContent = "Enter to send · Shift+Enter for newline";
    if (sendBtn) sendBtn.title = "Send (Enter)";
  } else if (mode === "ctrl_enter") {
    if (hintEl) hintEl.textContent = "Ctrl/⌘+Enter to send · Enter for newline";
    if (sendBtn) sendBtn.title = "Send (Ctrl/⌘+Enter)";
  } else {
    if (hintEl) hintEl.textContent = "Shift+Enter to send · Enter for newline";
    if (sendBtn) sendBtn.title = "Send (Shift+Enter)";
  }
}

function renderComposerAgentBar() {
  const pillsEl = $("#composer-role-pills");
  const pipeSel = $("#composer-pipeline-select");
  const cloudWrap = $("#composer-cloud-rev-wrap");
  if (!pillsEl) return;

  const roles = (state.settings?.agent_roles || []).filter((r) => r.enabled !== false);
  if (roles.length && !roles.some((r) => r.id === state.selectedRoleId)) {
    state.selectedRoleId = state.settings?.default_agent_role_id || roles[0].id;
  }

  pillsEl.innerHTML = "";
  for (const role of roles) {
    const isAgyCli = role.model_profile_id === "__agy_cli__";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `role-pill-btn${role.id === state.selectedRoleId ? " active" : ""}`;
    btn.title = isAgyCli
      ? `${role.name} · Google AI Pro (agy CLI — 1-shot plan & delegate to local LLM)`
      : (role.description || role.name);
    btn.innerHTML = `<span>${escapeHtml(role.icon || "⚡")}</span><span>${escapeHtml(role.name)}</span>${isAgyCli ? `<span title="Google AI Pro (agy CLI)">☁️</span>` : ""}`;
    btn.addEventListener("click", () => {
      state.selectedRoleId = role.id;
      localStorage.setItem("ag_selected_role", role.id);
      renderComposerAgentBar();
    });
    pillsEl.appendChild(btn);
  }

  if (pipeSel) {
    pipeSel.value = state.selectedPipelineId || "";
  }
  const inTeamMode = Boolean(state.selectedPipelineId);
  pillsEl.classList.toggle("dimmed", inTeamMode);
  if (cloudWrap) {
    const crBackend = state.settings?.cloud_reviewer?.primary_backend || "off";
    const crEnabled = crBackend !== "off";
    cloudWrap.classList.toggle("hidden", !inTeamMode || !crEnabled);
  }
}

async function loadAllData() {
  const [settings, projects] = await Promise.all([
    apiFetch("/api/settings"),
    apiFetch("/api/projects"),
  ]);
  state.settings = settings;
  state.projects = projects;
  updateSendShortcutHint();
  renderComposerAgentBar();
  renderProjects();

  if (projects.length > 0) {
    const savedProj = localStorage.getItem("ag_active_project");
    const target = projects.find((p) => p.id === savedProj) || projects[0];
    await selectProject(target.id);
  }
}

/* ---------- Projects & Sessions ---------- */

function renderProjects() {
  const list = $("#project-list");
  list.innerHTML = "";
  for (const proj of state.projects) {
    const btn = document.createElement("div");
    btn.className = `nav-item${proj.id === state.activeProjectId ? " active" : ""}`;
    btn.innerHTML = `
      <span class="nav-item-text" title="${escapeHtml(proj.path)}">${escapeHtml(proj.name)}</span>
      <button class="nav-item-del" title="Remove project from list" aria-label="Remove">✕</button>
    `;
    btn.addEventListener("click", (e) => {
      if (e.target.closest(".nav-item-del")) return;
      selectProject(proj.id);
      if (window.innerWidth <= 960) setMobileView("chat");
    });
    btn.querySelector(".nav-item-del").addEventListener("click", async (e) => {
      e.stopPropagation();
      if (!confirm(`Remove "${proj.name}" from Antigravity Studio? (Your local files will not be deleted.)`)) return;
      await apiFetch(`/api/projects/${proj.id}`, { method: "DELETE" });
      state.projects = state.projects.filter((p) => p.id !== proj.id);
      renderProjects();
      if (state.activeProjectId === proj.id && state.projects.length > 0) {
        await selectProject(state.projects[0].id);
      }
    });
    list.appendChild(btn);
  }
}

async function selectProject(projectId) {
  state.activeProjectId = projectId;
  state.reviewOpenPath = null;
  localStorage.setItem("ag_active_project", projectId);
  const proj = state.projects.find((p) => p.id === projectId);
  $("#active-project-name").textContent = proj ? proj.name : "Workspace";
  updateMemoryButtonIndicator();
  renderProjects();

  state.sessions = await apiFetch(`/api/projects/${projectId}/sessions`);
  if (state.sessions.length === 0) {
    const created = await apiFetch(`/api/projects/${projectId}/sessions`, {
      method: "POST",
      body: JSON.stringify({ title: "Main Session" }),
    });
    state.sessions = [created];
  }
  renderSessions();
  await selectSession(state.sessions[0].id);
  if (state.blueprintPollTimer) {
    clearInterval(state.blueprintPollTimer);
    state.blueprintPollTimer = null;
  }
  await Promise.all([
    refreshFileTree(),
    refreshGitView(),
    refreshReviewView(),
    refreshBlueprintView(),
  ]);
  checkProjectSetupStatus(projectId);
}

function updateMemoryButtonIndicator() {
  const btn = $("#btn-project-memory");
  if (!btn) return;
  const proj = state.projects.find((p) => p.id === state.activeProjectId);
  const hasProjMemory = Boolean(proj && proj.memory && proj.memory.trim());
  const hasGlobalMemory = Boolean(state.settings?.global_memory && state.settings.global_memory.trim());
  btn.classList.toggle("notify-on", hasProjMemory || hasGlobalMemory);
  btn.title =
    hasProjMemory || hasGlobalMemory
      ? "Memory Hub (active memories — click to view or edit)"
      : "Memory Hub (Project, Global & Cross-Project memories)";
}

function updateMemoryCharCount() {
  const ta = $("#memory-textarea");
  const counter = $("#memory-char-count");
  if (ta && counter) {
    const len = ta.value.length;
    const estTok = Math.round(len / 4);
    counter.textContent = `${len.toLocaleString()} / 4,000 chars (~${estTok.toLocaleString()} tok)`;
  }
  const gta = $("#global-memory-textarea");
  const gcounter = $("#global-memory-char-count");
  if (gta && gcounter) {
    const glen = gta.value.length;
    const gestTok = Math.round(glen / 4);
    gcounter.textContent = `${glen.toLocaleString()} / 4,000 chars (~${gestTok.toLocaleString()} tok)`;
  }
}

function switchMemoryTab(tab) {
  state.memoryTab = tab;
  $$("[data-memory-tab]").forEach((btn) =>
    btn.classList.toggle("active", btn.dataset.memoryTab === tab)
  );
  $("#memory-tab-project")?.classList.toggle("hidden", tab !== "project");
  $("#memory-tab-global")?.classList.toggle("hidden", tab !== "global");
  $("#memory-tab-cross")?.classList.toggle("hidden", tab !== "cross");
  const clearBtn = $("#btn-memory-clear");
  if (clearBtn) clearBtn.classList.toggle("hidden", tab === "cross");
  const handoffBtn = $("#btn-memory-handoff");
  if (handoffBtn) handoffBtn.classList.toggle("hidden", tab !== "project");
}

function renderCrossProjectList() {
  const list = $("#cross-project-list");
  if (!list) return;
  list.innerHTML = "";
  const others = (state.projects || []).filter((p) => p.id !== state.activeProjectId);
  if (!others.length) {
    list.innerHTML = `<p class="muted small-text" style="margin:0">No other projects registered yet. Open another folder to share context across projects.</p>`;
    return;
  }
  for (const p of others) {
    const card = document.createElement("div");
    card.className = "cross-project-card";
    const memPreview = (p.memory || "").trim() || "(No saved memory yet)";
    card.innerHTML = `
      <div class="cross-project-head">
        <div>
          <strong style="font-size:13px">${escapeHtml(p.name)}</strong>
          <div class="muted small-text mono">${escapeHtml(p.path)}</div>
        </div>
        <button type="button" class="btn btn-ghost btn-xs">Open</button>
      </div>
      <div class="cross-project-mem">${escapeHtml(memPreview)}</div>
    `;
    card.querySelector("button").addEventListener("click", () => {
      $("#memory-modal").classList.add("hidden");
      selectProject(p.id);
    });
    list.appendChild(card);
  }
}

async function openMemoryModal(initialTab = "project") {
  if (!state.activeProjectId) return;
  const proj = state.projects.find((p) => p.id === state.activeProjectId);
  $("#memory-modal-project").textContent = proj ? proj.name : "this project";
  switchMemoryTab(initialTab);

  try {
    const [projMem, globalMem, freshProjects] = await Promise.all([
      apiFetch(`/api/projects/${state.activeProjectId}/memory`),
      apiFetch("/api/memory/global"),
      apiFetch("/api/projects"),
    ]);
    state.projects = freshProjects;
    if (proj) proj.memory = projMem.memory || "";
    $("#memory-textarea").value = projMem.memory || "";
    $("#global-memory-textarea").value = globalMem.global_memory || "";
    $("#memory-cross-project-toggle").checked = globalMem.enable_cross_project_context !== false;
    if (state.settings) {
      state.settings.global_memory = globalMem.global_memory || "";
      state.settings.enable_cross_project_context = globalMem.enable_cross_project_context !== false;
    }
  } catch (err) {
    $("#memory-textarea").value = proj?.memory || "";
    $("#global-memory-textarea").value = state.settings?.global_memory || "";
    $("#memory-cross-project-toggle").checked = state.settings?.enable_cross_project_context !== false;
    showToast(`Could not load memory: ${err.message}`);
  }
  renderCrossProjectList();
  updateMemoryCharCount();
  updateMemoryButtonIndicator();
  $("#memory-modal").classList.remove("hidden");
}

async function saveProjectMemory(newText) {
  if (!state.activeProjectId) return;
  const data = await apiFetch(`/api/projects/${state.activeProjectId}/memory`, {
    method: "PUT",
    body: JSON.stringify({ memory: newText }),
  });
  const proj = state.projects.find((p) => p.id === state.activeProjectId);
  if (proj) proj.memory = data.memory || "";
  updateMemoryButtonIndicator();
  return data;
}

async function saveGlobalMemory(newText, enableCrossProject) {
  const payload = {};
  if (newText !== undefined) payload.global_memory = newText;
  if (enableCrossProject !== undefined) payload.enable_cross_project_context = enableCrossProject;
  const data = await apiFetch("/api/memory/global", {
    method: "PUT",
    body: JSON.stringify(payload),
  });
  if (state.settings) {
    state.settings.global_memory = data.global_memory || "";
    state.settings.enable_cross_project_context = data.enable_cross_project_context !== false;
  }
  updateMemoryButtonIndicator();
  return data;
}

async function handoffToNewSession() {
  if (!state.activeSessionId || !state.activeProjectId) return;
  if (state.handoffInFlight) return;
  state.handoffInFlight = true;
  $("#memory-modal").classList.add("hidden");
  showActivityBar("Summarizing session into Project Memory…", "active");
  try {
    const data = await apiFetch(`/api/sessions/${state.activeSessionId}/handoff`, {
      method: "POST",
    });
    const proj = state.projects.find((p) => p.id === state.activeProjectId);
    if (proj) proj.memory = data.memory || "";
    updateMemoryButtonIndicator();

    if (data.session) {
      state.sessions.unshift(data.session);
      renderSessions();
      await selectSession(data.session.id);
    }
    hideActivityBar();
    const note =
      data.summary_source === "llm"
        ? "Project Memory updated — continuing in fresh session!"
        : "Saved session digest to Project Memory — continuing in fresh session!";
    showToast(note);
  } catch (err) {
    hideActivityBar();
    showToast(`Handoff failed: ${err.message}`);
  } finally {
    state.handoffInFlight = false;
  }
}

function renderSessions() {
  const list = $("#session-list");
  list.innerHTML = "";
  for (const sess of state.sessions) {
    const btn = document.createElement("div");
    btn.className = `nav-item${sess.id === state.activeSessionId ? " active" : ""}`;
    btn.innerHTML = `
      <span class="nav-item-text">${escapeHtml(sess.title)}</span>
      <button class="nav-item-del" title="Delete session" aria-label="Delete">✕</button>
    `;
    btn.addEventListener("click", (e) => {
      if (e.target.closest(".nav-item-del")) return;
      selectSession(sess.id);
      if (window.innerWidth <= 960) setMobileView("chat");
    });
    btn.querySelector(".nav-item-del").addEventListener("click", async (e) => {
      e.stopPropagation();
      await apiFetch(`/api/sessions/${sess.id}`, { method: "DELETE" });
      state.sessions = state.sessions.filter((s) => s.id !== sess.id);
      if (state.sessions.length === 0 && state.activeProjectId) {
        const created = await apiFetch(`/api/projects/${state.activeProjectId}/sessions`, {
          method: "POST",
          body: JSON.stringify({ title: "New Session" }),
        });
        state.sessions = [created];
      }
      renderSessions();
      if (state.activeSessionId === sess.id) {
        await selectSession(state.sessions[0].id);
      }
    });
    list.appendChild(btn);
  }
}

function applySessionSnapshot(data, { isResync = false } = {}) {
  const prevCount = state.messages.length;
  $("#active-session-title").textContent = data.session.title;
  updateTokenCounter(data.session);
  state.messages = data.messages || [];
  state.pendingApprovals = data.pending_approvals || [];
  state.queuedMessages = Array.isArray(data.queued_messages) ? data.queued_messages : [];

  const activeTurn = data.active_turn;
  const lastErr = data.last_error;

  if (activeTurn && activeTurn.running) {
    state.isStreaming = true;
    state.lastFailedPrompt = "";
    state.streamDraft = {
      role: "assistant",
      content: activeTurn.content || "",
      thoughts: activeTurn.thoughts || "",
      tool_calls: Array.isArray(activeTurn.tool_calls) ? [...activeTurn.tool_calls] : [],
      orchestration_steps: Array.isArray(activeTurn.orchestration_steps)
        ? activeTurn.orchestration_steps.map((s) => ({ ...s }))
        : [],
      role_meta: activeTurn.role_meta || null,
      streaming: true,
    };
    if (activeTurn.last_heartbeat) {
      const hb = activeTurn.last_heartbeat;
      const mode =
        hb.phase === "waiting_approval"
          ? "waiting"
          : hb.state === "slow"
          ? "slow"
          : "active";
      showActivityBar(formatHeartbeatText(hb), mode);
    } else {
      showActivityBar("Agent working…", "active");
    }
  } else {
    state.isStreaming = false;
    state.streamDraft = null;
    if (lastErr && lastErr.error) {
      const errId = lastErr.id || `err-${Date.now()}`;
      state.lastFailedPrompt = lastErr.last_prompt || "";
      if (!state.messages.some((m) => m.id === errId)) {
        const prefix =
          lastErr.type === "turn_stalled"
            ? `**Watchdog stopped this turn (${lastErr.reason === "repetition_loop" ? "repetition loop" : "idle timeout"}):** `
            : "**Error:** ";
        state.messages.push({
          id: errId,
          role: "assistant",
          content: `${prefix}${lastErr.error}`,
          thoughts: "",
          tool_calls: [],
        });
      }
      showActivityBar(
        lastErr.type === "turn_stalled"
          ? lastErr.reason === "repetition_loop"
            ? "Stopped repetition loop & reset agent"
            : "Turn timed out & agent was reset"
          : lastErr.suggest_handoff
          ? "Context / compaction limit reached"
          : "Agent error occurred",
        "stalled",
        {
          showRetry: Boolean(state.lastFailedPrompt) && !lastErr.suggest_handoff,
          showHandoff: Boolean(lastErr.suggest_handoff),
        }
      );
    } else {
      hideActivityBar();
    }
  }

  cancelStreamRender();
  updateStreamingButtons();
  renderMessages({ forceScrollBottom: !isResync });
  renderApprovals();
  renderQueueTray();

  if (isResync && state.messages.length > prevCount) {
    refreshFileTree();
    refreshGitView();
    refreshReviewView();
  }
}

async function selectSession(sessionId) {
  cancelStreamRender();
  state.activeSessionId = sessionId;
  state.streamDraft = null;
  state.streamDom = null;
  state.isStreaming = false;
  state.queuedMessages = [];
  state.autoScroll = true;
  state.scrollingToBottom = false;
  state.openThoughtKeys.clear();
  updateStreamingButtons();
  renderQueueTray();
  renderSessions();

  const data = await apiFetch(`/api/sessions/${sessionId}/messages`);
  if (state.activeSessionId !== sessionId) return;
  applySessionSnapshot(data, { isResync: false });
  connectWebSocket(sessionId, { resyncOnOpen: false });
}

function updateTokenCounter(session) {
  const counterEl = $("#token-counter");
  const handoffBtn = $("#btn-handoff-session");
  if (!counterEl) return;

  const total = (session.total_input_tokens || 0) + (session.total_output_tokens || 0);
  // Prefer the latest turn's prompt+output usage for actual context window fill,
  // falling back to cumulative session total when per-turn usage isn't present.
  let latestCtx = 0;
  for (let i = (state.messages || []).length - 1; i >= 0; i -= 1) {
    const u = state.messages[i]?.usage;
    if (u && (u.input_tokens || u.total_tokens)) {
      latestCtx = u.total_tokens || (u.input_tokens || 0) + (u.output_tokens || 0);
      break;
    }
  }
  const activeCtx = latestCtx > 0 ? latestCtx : total;
  const threshold = Math.max(4096, Number(state.settings?.compaction_threshold) || 28000);
  const ratio = activeCtx / threshold;

  counterEl.classList.remove("ctx-warn", "ctx-high");
  if (handoffBtn) handoffBtn.classList.remove("handoff-nudge");

  if (ratio >= 0.95) {
    counterEl.classList.add("ctx-high");
    if (handoffBtn) handoffBtn.classList.add("handoff-nudge");
    counterEl.textContent = `${total.toLocaleString()} tok · high ctx`;
    counterEl.title = `Context (~${activeCtx.toLocaleString()} tok) is near your compaction threshold (${threshold.toLocaleString()}). Local tok/s slows down at large contexts — click Continue in New Session to hand off.`;
  } else if (ratio >= 0.72) {
    counterEl.classList.add("ctx-warn");
    counterEl.textContent = `${total.toLocaleString()} tok · large ctx`;
    counterEl.title = `Context (~${activeCtx.toLocaleString()} tok) is growing large (threshold: ${threshold.toLocaleString()}). Use Continue in New Session if generation slows down.`;
  } else {
    counterEl.textContent = `${total.toLocaleString()} tok`;
    counterEl.title = `Session token usage (auto-compaction threshold: ${threshold.toLocaleString()} tok)`;
  }
}

/* ---------- WebSocket Streaming & Mobile Resume ---------- */

function _clearWsTimers() {
  if (state.wsPingTimer) {
    clearInterval(state.wsPingTimer);
    state.wsPingTimer = null;
  }
  if (state.wsPongTimer) {
    clearTimeout(state.wsPongTimer);
    state.wsPongTimer = null;
  }
  if (state.wsReconnectTimer) {
    clearTimeout(state.wsReconnectTimer);
    state.wsReconnectTimer = null;
  }
}

function _probeWsLiveness(sessionId, timeoutMs = 3500) {
  const ws = state.ws;
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    connectWebSocket(sessionId, { resyncOnOpen: true });
    return;
  }
  if (state.wsPongTimer) {
    clearTimeout(state.wsPongTimer);
    state.wsPongTimer = null;
  }
  try {
    ws.send(JSON.stringify({ type: "ping" }));
  } catch {
    connectWebSocket(sessionId, { resyncOnOpen: true });
    return;
  }
  state.wsPongTimer = setTimeout(() => {
    state.wsPongTimer = null;
    if (state.ws === ws && state.activeSessionId === sessionId) {
      // Half-open / zombie TCP socket after mobile sleep — force fresh reconnect
      connectWebSocket(sessionId, { resyncOnOpen: true });
    }
  }, timeoutMs);
}

async function resyncActiveSession({ forceReconnectWs = false } = {}) {
  const sid = state.activeSessionId;
  if (!sid || state.resyncInFlight || state.rebootInProgress) return;
  state.resyncInFlight = true;
  try {
    const data = await apiFetch(`/api/sessions/${sid}/messages`);
    if (state.activeSessionId !== sid) return;
    applySessionSnapshot(data, { isResync: true });

    if (forceReconnectWs || !state.ws || state.ws.readyState !== WebSocket.OPEN) {
      connectWebSocket(sid, { resyncOnOpen: false });
    } else {
      _probeWsLiveness(sid, 3000);
    }

    // Reconnect host terminal WS if the Terminal tab is currently visible
    const termView = $("#inspector-terminal-view");
    if (termView && !termView.classList.contains("hidden")) {
      ensureTerminalConnected();
    }
  } catch {
    // Backend temporarily unreachable (e.g. phone just woke Wi-Fi) — retry WS reconnect
    if (state.activeSessionId === sid && (!state.ws || state.ws.readyState !== WebSocket.OPEN)) {
      connectWebSocket(sid, { resyncOnOpen: true });
    }
  } finally {
    state.resyncInFlight = false;
  }
}

function connectWebSocket(sessionId, { resyncOnOpen = false } = {}) {
  _clearWsTimers();
  if (state.ws) {
    state.ws.onopen = null;
    state.ws.onmessage = null;
    state.ws.onclose = null;
    state.ws.onerror = null;
    try {
      state.ws.close();
    } catch {}
  }
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const qs = state.token ? `?token=${encodeURIComponent(state.token)}` : "";
  const ws = new WebSocket(`${proto}://${location.host}/ws/sessions/${sessionId}${qs}`);
  state.ws = ws;

  ws.onopen = () => {
    if (state.ws !== ws) return;
    state.wsLastMessageAt = Date.now();
    if (resyncOnOpen) {
      resyncActiveSession({ forceReconnectWs: false });
    }
    state.wsPingTimer = setInterval(() => {
      if (state.ws !== ws || document.hidden) return;
      if (ws.readyState === WebSocket.OPEN) {
        _probeWsLiveness(sessionId, 5000);
      }
    }, 20000);
  };

  ws.onmessage = (event) => {
    if (state.ws !== ws) return;
    state.wsLastMessageAt = Date.now();
    const msg = JSON.parse(event.data);
    if (msg.type === "pong") {
      if (state.wsPongTimer) {
        clearTimeout(state.wsPongTimer);
        state.wsPongTimer = null;
      }
      return;
    }
    handleWsEvent(msg);
  };

  ws.onclose = () => {
    if (state.ws !== ws) return;
    _clearWsTimers();
    if (state.activeSessionId === sessionId) {
      state.wsReconnectTimer = setTimeout(() => {
        if (state.activeSessionId === sessionId) {
          connectWebSocket(sessionId, { resyncOnOpen: true });
        }
      }, 2000);
    }
  };
}

function handleWsEvent(ev) {
  switch (ev.type) {
    case "session_renamed": {
      $("#active-session-title").textContent = ev.title;
      const s = state.sessions.find((x) => x.id === state.activeSessionId);
      if (s) s.title = ev.title;
      renderSessions();
      break;
    }
    case "user_message": {
      if (!state.messages.some((m) => m.id === ev.message.id)) {
        state.messages.push(ev.message);
        renderMessages();
      }
      break;
    }
    case "turn_start": {
      cancelStreamRender();
      state.isStreaming = true;
      state.lastFailedPrompt = "";
      state.streamDraft = {
        role: "assistant",
        content: "",
        thoughts: "",
        tool_calls: [],
        orchestration_steps: [],
        role_meta: ev.role_meta || null,
        streaming: true,
      };
      updateStreamingButtons();
      showActivityBar("Starting agent session…", "active");
      ensureStreamingRow();
      syncStreamingRow();
      break;
    }
    case "orchestration_step": {
      if (!state.streamDraft || !ev.step) break;
      const step = ev.step;
      const idx = Number(step.step_index || 0);
      if (!Array.isArray(state.streamDraft.orchestration_steps)) {
        state.streamDraft.orchestration_steps = [];
      }
      state.streamDraft.orchestration_steps[idx] = { ...step };
      showActivityBar(
        `${step.role_icon || "🤖"} ${step.role_name || "Agent"} (${idx + 1}/${step.total_steps || "?"})…`,
        "active"
      );
      scheduleStreamRender();
      break;
    }
    case "orchestration_step_delta": {
      if (!state.streamDraft) break;
      const idx = Number(ev.step_index || 0);
      const steps = state.streamDraft.orchestration_steps || [];
      if (steps[idx]) {
        steps[idx].content = (steps[idx].content || "") + (ev.delta || "");
        scheduleStreamRender();
      }
      break;
    }
    case "heartbeat": {
      if (!state.isStreaming) break;
      const mode =
        ev.phase === "waiting_approval"
          ? "waiting"
          : ev.state === "slow"
          ? "slow"
          : "active";
      showActivityBar(formatHeartbeatText(ev), mode);
      break;
    }
    case "thought_delta": {
      if (!state.streamDraft) return;
      state.streamDraft.thoughts += ev.delta || "";
      scheduleStreamRender();
      break;
    }
    case "tool_call": {
      if (!state.streamDraft) return;
      state.streamDraft.tool_calls.push(ev.tool_call);
      const tname = (ev.tool_call?.name || "tool").toLowerCase();
      showActivityBar(`Running ${ev.tool_call?.name || "tool"}…`, "active");
      scheduleStreamRender();
      const readOnlyTools = new Set([
        "view_file",
        "read_file",
        "list_dir",
        "find_by_name",
        "grep_search",
        "git_status",
        "git_diff",
        "list_studio_projects",
        "read_other_project_memory",
        "peek_other_project_files",
      ]);
      if (!readOnlyTools.has(tname)) {
        scheduleWorkspaceRefresh();
      }
      break;
    }
    case "text_delta": {
      if (!state.streamDraft) return;
      state.streamDraft.content += ev.delta || "";
      scheduleStreamRender();
      break;
    }
    case "approval_request": {
      state.pendingApprovals.push(ev);
      renderApprovals();
      showActivityBar(`Approval needed: ${ev.tool_name}`, "waiting");
      if (state.settings?.notify_on_approval !== false) {
        const preview =
          ev.args?.command || ev.args?.message || ev.tool_name || "Action requires approval";
        notifyUser(`Approve ${ev.tool_name}?`, preview, { urgent: true });
      }
      break;
    }
    case "approval_resolved": {
      state.pendingApprovals = state.pendingApprovals.filter(
        (a) => a.approval_id !== ev.approval_id
      );
      renderApprovals();
      if (state.isStreaming) {
        showActivityBar(
          ev.approved ? "Approved — continuing…" : "Denied — continuing…",
          "active"
        );
      }
      break;
    }
    case "turn_complete": {
      cancelStreamRender();
      const keepThoughtsOpen =
        !state.autoScroll && Boolean(state.streamDom?.thoughtDetails?.open);
      state.isStreaming = false;
      state.streamDraft = null;
      state.streamDom = null;
      const pauseUsage = ev.message?.usage;
      if (pauseUsage && pauseUsage.checkin_paused) {
        showActivityBar(
          pauseUsage.pause_summary || "Paused for check-in — review changes or click Continue",
          "slow",
          { showContinue: true }
        );
      } else {
        hideActivityBar();
      }
      if (ev.message && !state.messages.some((m) => m.id === ev.message.id)) {
        state.messages.push(ev.message);
      }
      if (keepThoughtsOpen && ev.message) {
        const msgKey = ev.message.id
          ? String(ev.message.id)
          : `idx-${state.messages.length - 1}`;
        state.openThoughtKeys.add(msgKey);
      }
      if (ev.session) updateTokenCounter(ev.session);
      updateStreamingButtons();
      renderMessages();
      refreshFileTree();
      refreshGitView();
      refreshReviewView();
      if (state.settings?.notify_on_complete !== false) {
        if (pauseUsage && pauseUsage.checkin_paused) {
          notifyUser(
            "Agent Paused for Check-In",
            pauseUsage.pause_summary || "Reached safety limit — review changes before continuing.",
            { urgent: true }
          );
        } else {
          const snippet = (ev.message?.content || "Response ready").replace(/[#*`]/g, "").trim();
          notifyUser("Response Ready", snippet);
        }
      }
      const crCfg = state.settings?.cloud_reviewer;
      if (
        crCfg &&
        crCfg.primary_backend &&
        crCfg.primary_backend !== "off" &&
        crCfg.auto_review_after_edits &&
        ev.message?.tool_calls?.length
      ) {
        const editTools = new Set([
          "edit_file",
          "write_to_file",
          "write_file",
          "replace_file_content",
          "multi_replace_file_content",
          "apply_patch",
          "run_command",
        ]);
        const didEdit = ev.message.tool_calls.some((tc) =>
          editTools.has((tc?.name || "").toLowerCase())
        );
        if (didEdit) {
          runCloudReview({ silentStart: true });
        }
      }
      break;
    }
    case "queue_updated": {
      state.queuedMessages = Array.isArray(ev.queue) ? ev.queue : [];
      renderQueueTray();
      break;
    }
    case "turn_steered": {
      cancelStreamRender();
      state.streamDraft = null;
      state.streamDom = null;
      renderMessages();
      showActivityBar("Steering agent with your hint…", "active");
      showToast("Steering agent mid-turn…");
      break;
    }
    case "turn_cancelled": {
      cancelStreamRender();
      state.isStreaming = false;
      hideActivityBar();
      if (state.streamDraft && state.streamDraft.content) {
        state.messages.push({ ...state.streamDraft, streaming: false });
      }
      state.streamDraft = null;
      state.streamDom = null;
      updateStreamingButtons();
      renderMessages();
      showToast("Generation stopped");
      break;
    }
    case "runtime_reset": {
      cancelStreamRender();
      state.isStreaming = false;
      state.streamDraft = null;
      state.streamDom = null;
      state.queuedMessages = [];
      renderQueueTray();
      hideActivityBar();
      updateStreamingButtons();
      showToast("Agent runtime reset — ready for your next prompt");
      break;
    }
    case "compaction": {
      const thresh = ev.threshold ? Number(ev.threshold).toLocaleString() : "";
      showToast(
        thresh
          ? `Context auto-compacted (${thresh} tok ceiling)`
          : "Context auto-compacted"
      );
      break;
    }
    case "turn_stalled": {
      cancelStreamRender();
      state.isStreaming = false;
      state.streamDraft = null;
      state.streamDom = null;
      state.lastFailedPrompt = ev.last_prompt || "";
      const stallId = ev.id || `stall-${Date.now()}`;
      if (!state.messages.some((m) => m.id === stallId)) {
        state.messages.push({
          id: stallId,
          role: "assistant",
          content: `**Watchdog stopped this turn (${ev.reason === "repetition_loop" ? "repetition loop" : "idle timeout"}):** ${ev.error}`,
          thoughts: "",
          tool_calls: [],
        });
      }
      updateStreamingButtons();
      renderMessages();
      showActivityBar(
        ev.reason === "repetition_loop"
          ? "Stopped repetition loop & reset agent"
          : "Turn timed out & agent was reset",
        "stalled",
        { showRetry: Boolean(state.lastFailedPrompt) }
      );
      if (state.settings?.notify_on_complete !== false) {
        notifyUser("Agent Stalled & Reset", ev.error, { urgent: true });
      }
      break;
    }
    case "turn_error": {
      cancelStreamRender();
      state.isStreaming = false;
      state.streamDraft = null;
      state.streamDom = null;
      state.lastFailedPrompt = ev.last_prompt || "";
      const errId = ev.id || `err-${Date.now()}`;
      if (!state.messages.some((m) => m.id === errId)) {
        state.messages.push({
          id: errId,
          role: "assistant",
          content: `**Error:** ${ev.error}`,
          thoughts: "",
          tool_calls: [],
        });
      }
      updateStreamingButtons();
      renderMessages();
      showActivityBar(
        ev.suggest_handoff ? "Context / compaction limit reached" : "Agent error occurred",
        "stalled",
        {
          showRetry: Boolean(state.lastFailedPrompt) && !ev.suggest_handoff,
          showHandoff: Boolean(ev.suggest_handoff),
        }
      );
      if (state.settings?.notify_on_complete !== false) {
        notifyUser("Agent Error", ev.error, { urgent: true });
      }
      break;
    }
  }
}

function setDeliveryMode(mode) {
  const normalized = mode === "steer" ? "steer" : "queue";
  state.deliveryMode = normalized;
  localStorage.setItem("ag_delivery_mode", normalized);
  $$("[data-delivery-mode]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.deliveryMode === normalized);
  });
  updateStreamingButtons();
}

function updateStreamingButtons() {
  const stopBtn = $("#btn-stop");
  const sendBtn = $("#btn-send");
  const form = $("#composer-form");
  const input = $("#prompt-input");

  if (stopBtn) stopBtn.classList.toggle("hidden", !state.isStreaming);
  if (sendBtn) sendBtn.disabled = false;

  if (state.isStreaming) {
    const isSteer = state.deliveryMode === "steer";
    if (form) {
      form.classList.toggle("busy-steer", isSteer);
      form.classList.toggle("busy-queue", !isSteer);
    }
    if (sendBtn) {
      sendBtn.classList.toggle("is-steer", isSteer);
      sendBtn.classList.toggle("is-queue", !isSteer);
      sendBtn.title = isSteer
        ? "Steer agent mid-turn (immediately pivots current turn)"
        : "Queue message (runs automatically when current turn finishes)";
    }
    if (input) {
      input.placeholder = isSteer
        ? "Steer agent mid-turn (pass a quick hint or redirect)…"
        : "Queue next message (runs automatically when done)…";
    }
  } else {
    if (form) form.classList.remove("busy-steer", "busy-queue");
    if (sendBtn) sendBtn.classList.remove("is-steer", "is-queue");
    if (input) input.placeholder = "Ask Gemma 4 about this project…";
    updateSendShortcutHint();
  }
}

function renderQueueTray() {
  const tray = $("#composer-queue-tray");
  if (!tray) return;
  const items = state.queuedMessages || [];
  if (!items.length) {
    tray.classList.add("hidden");
    tray.innerHTML = "";
    return;
  }
  tray.classList.remove("hidden");
  tray.innerHTML = "";

  const header = document.createElement("div");
  header.className = "queue-tray-header";
  header.innerHTML = `
    <span>Queued (${items.length}) · runs automatically next</span>
    <button type="button" class="btn btn-ghost btn-xs" data-queue-clear="true">Clear</button>
  `;
  header.querySelector("[data-queue-clear]").addEventListener("click", () => {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify({ type: "queue_clear" }));
    }
  });
  tray.appendChild(header);

  const roles = state.settings?.agent_roles || [];
  items.forEach((item, idx) => {
    const row = document.createElement("div");
    row.className = "queue-item";

    let tagLabel = "";
    if (item.orchestration_pipeline) {
      tagLabel = "🤖 Team";
    } else if (item.agent_role_id) {
      const role = roles.find((r) => r.id === item.agent_role_id);
      if (role) tagLabel = `${role.icon || "⚡"} ${role.name}`;
    }

    row.innerHTML = `
      <div class="queue-item-left">
        <span class="queue-item-num">${idx + 1}</span>
        <span class="queue-item-text" title="${escapeHtml(item.prompt || "")}">${escapeHtml(item.prompt || "")}</span>
        ${tagLabel ? `<span class="queue-item-tag">${escapeHtml(tagLabel)}</span>` : ""}
      </div>
      <div class="queue-item-actions">
        <button type="button" class="btn btn-ghost btn-xs" data-act="steer" title="Promote this message to steer the running agent right now">⚡ Steer</button>
        <button type="button" class="icon-btn" data-act="remove" title="Remove from queue" aria-label="Remove">✕</button>
      </div>
    `;
    row.querySelector('[data-act="steer"]').addEventListener("click", () => {
      if (state.ws && state.ws.readyState === WebSocket.OPEN) {
        state.ws.send(JSON.stringify({ type: "queue_steer_now", item_id: item.id }));
      }
    });
    row.querySelector('[data-act="remove"]').addEventListener("click", () => {
      if (state.ws && state.ws.readyState === WebSocket.OPEN) {
        state.ws.send(JSON.stringify({ type: "queue_remove", item_id: item.id }));
      }
    });
    tray.appendChild(row);
  });
}

/* ---------- Rendering Messages & Approvals ---------- */

function renderApprovals() {
  const box = $("#approvals-container");
  if (!state.pendingApprovals.length) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  box.classList.remove("hidden");
  box.innerHTML = "";

  for (const req of state.pendingApprovals) {
    const card = document.createElement("div");
    card.className = "approval-card";
    const cmdText = req.args?.command || req.args?.CommandLine || JSON.stringify(req.args, null, 2);
    card.innerHTML = `
      <div class="approval-title">
        <span>Permission Required · <code>${escapeHtml(req.tool_name)}</code></span>
      </div>
      <div class="approval-cmd">${escapeHtml(cmdText)}</div>
      <div class="approval-actions">
        <button class="btn btn-danger btn-sm" data-act="deny">Deny</button>
        <button class="btn btn-success btn-sm" data-act="approve">Approve</button>
      </div>
    `;
    card.querySelector('[data-act="deny"]').addEventListener("click", () =>
      sendApproval(req.approval_id, false)
    );
    card.querySelector('[data-act="approve"]').addEventListener("click", () =>
      sendApproval(req.approval_id, true)
    );
    box.appendChild(card);
  }
}

function sendApproval(approvalId, approved) {
  if (!state.ws || state.ws.readyState !== WebSocket.OPEN) return;
  state.ws.send(
    JSON.stringify({
      type: "approval_decision",
      approval_id: approvalId,
      approved,
    })
  );
}

const SCROLL_BOTTOM_THRESHOLD = 48;

function isScrollerNearBottom(el = $("#messages-scroll")) {
  if (!el) return true;
  return el.scrollHeight - el.scrollTop - el.clientHeight <= SCROLL_BOTTOM_THRESHOLD;
}

function updateScrollBottomButton() {
  const btn = $("#btn-scroll-bottom");
  const scroller = $("#messages-scroll");
  if (!btn || !scroller) return;
  const canScroll = scroller.scrollHeight - scroller.clientHeight > SCROLL_BOTTOM_THRESHOLD;
  btn.classList.toggle("hidden", state.autoScroll || !canScroll);
}

function scrollMessagesToBottom({ smooth = false } = {}) {
  const scroller = $("#messages-scroll");
  if (!scroller) return;
  if (smooth) {
    state.scrollingToBottom = true;
    scroller.scrollTo({ top: scroller.scrollHeight, behavior: "smooth" });
  } else {
    state.scrollingToBottom = false;
    scroller.scrollTop = scroller.scrollHeight;
  }
  updateScrollBottomButton();
}

function cancelStreamRender() {
  if (state.streamRenderRaf !== null) {
    cancelAnimationFrame(state.streamRenderRaf);
    state.streamRenderRaf = null;
  }
}

function scheduleStreamRender() {
  if (state.streamRenderRaf !== null) return;
  state.streamRenderRaf = requestAnimationFrame(() => {
    state.streamRenderRaf = null;
    if (!state.streamDraft) return;
    ensureStreamingRow();
    syncStreamingRow();
  });
}

function createToolChip(tc) {
  const chip = document.createElement("span");
  chip.className = "tool-chip";
  const argPreview = tc.args?.path || tc.args?.command || "";
  chip.innerHTML = `<span class="tool-dot"></span><span>${escapeHtml(tc.name)}${argPreview ? `: ${escapeHtml(String(argPreview).slice(0, 36))}` : ""}</span>`;
  return chip;
}

function createOrchestrationStepsElement(steps, { openRunning = true } = {}) {
  const wrap = document.createElement("div");
  wrap.className = "orch-steps-container";
  for (const st of steps) {
    if (!st || !st.role_name) continue;
    const details = document.createElement("details");
    details.className = "orch-step-card";
    details.dataset.status = st.status || "done";
    if (openRunning && st.status === "running") {
      details.open = true;
    }
    const statusLabel =
      st.status === "running"
        ? "Running…"
        : st.status === "error"
        ? "Error"
        : st.source && st.source !== "local"
        ? `Done · ${st.source}`
        : "Done ✓";
    const summary = document.createElement("summary");
    summary.innerHTML =
      `<span>${escapeHtml(st.role_icon || "⚡")} ${escapeHtml(st.role_name)} ` +
      `<span class="muted" style="font-weight:400">(${Number(st.step_index || 0) + 1}/${st.total_steps || steps.length})</span></span>` +
      `<span class="orch-step-status ${escapeHtml(st.status || "done")}">${escapeHtml(statusLabel)}</span>`;
    const body = document.createElement("div");
    body.className = "orch-step-body";
    body.appendChild(renderMarkdown(st.content || (st.status === "running" ? "_Working…_" : "")));
    details.appendChild(summary);
    details.appendChild(body);
    wrap.appendChild(details);
  }
  return wrap;
}

function createMessageRow(msg, msgKey) {
  const row = document.createElement("div");
  row.className = `message-row ${msg.role}`;

  const bubble = document.createElement("div");
  bubble.className = "message-bubble";

  if (msg.role === "user") {
    if (msg.usage && msg.usage.steered) {
      const badge = document.createElement("div");
      badge.className = "msg-steer-badge";
      badge.textContent = "⚡ Steered mid-turn";
      bubble.appendChild(badge);
    }
    const textEl = document.createElement("div");
    textEl.className = "msg-user-text";
    textEl.textContent = msg.content;
    bubble.appendChild(textEl);
    if (msg.attachments && msg.attachments.length) {
      const attRow = document.createElement("div");
      attRow.className = "message-attachments";
      for (const att of msg.attachments) {
        const pill = document.createElement("span");
        pill.className = "attach-pill";
        pill.textContent = `📎 ${att.name}`;
        attRow.appendChild(pill);
      }
      bubble.appendChild(attRow);
    }
  } else {
    const usage = msg.usage || {};
    if (usage.agent_role_name) {
      const badge = document.createElement("div");
      badge.className = "msg-role-badge";
      badge.textContent = `${usage.agent_role_icon || "⚡"} ${usage.agent_role_name}`;
      bubble.appendChild(badge);
    }

    if (Array.isArray(usage.orchestration_steps) && usage.orchestration_steps.length) {
      bubble.appendChild(
        createOrchestrationStepsElement(usage.orchestration_steps, { openRunning: false })
      );
    }

    if (msg.thoughts) {
      const details = document.createElement("details");
      details.className = "thought-box";
      if (state.openThoughtKeys.has(msgKey)) details.open = true;
      const summary = document.createElement("summary");
      summary.textContent = "Thought process";
      const content = document.createElement("div");
      content.className = "thought-content";
      content.textContent = msg.thoughts;
      details.appendChild(summary);
      details.appendChild(content);
      details.addEventListener("toggle", () => {
        if (details.open) state.openThoughtKeys.add(msgKey);
        else state.openThoughtKeys.delete(msgKey);
      });
      bubble.appendChild(details);
    }

    if (msg.tool_calls && msg.tool_calls.length) {
      const toolsRow = document.createElement("div");
      toolsRow.className = "tool-calls-row";
      for (const tc of msg.tool_calls) {
        toolsRow.appendChild(createToolChip(tc));
      }
      bubble.appendChild(toolsRow);
    }

    bubble.appendChild(renderMarkdown(msg.content || ""));
  }

  row.appendChild(bubble);

  if (msg.usage && msg.usage.total_tokens) {
    const meta = document.createElement("span");
    meta.className = "msg-meta";
    meta.textContent = `${msg.usage.total_tokens.toLocaleString()} tokens`;
    row.appendChild(meta);
  }

  return row;
}

function createStreamingRow({ thoughtOpen = true } = {}) {
  const row = document.createElement("div");
  row.className = "message-row assistant";
  row.dataset.streamingRow = "true";

  const bubble = document.createElement("div");
  bubble.className = "message-bubble";

  const mdHost = document.createElement("div");
  bubble.appendChild(mdHost);
  row.appendChild(bubble);

  return {
    row,
    bubble,
    roleBadge: null,
    orchHost: null,
    renderedOrchKey: "",
    thoughtDetails: null,
    thoughtContent: null,
    thoughtDefaultOpen: thoughtOpen,
    renderedThoughts: "",
    toolsRow: null,
    renderedToolCount: 0,
    mdHost,
    renderedContent: null,
  };
}

function ensureStreamingRow() {
  const list = $("#messages-list");
  if (!list || !state.streamDraft) return;
  if (state.streamDom && state.streamDom.row.parentNode === list) return;
  const empty = list.querySelector(".empty-state");
  if (empty) empty.remove();
  state.streamDom = createStreamingRow({ thoughtOpen: true });
  list.appendChild(state.streamDom.row);
}

function syncStreamingRow() {
  const draft = state.streamDraft;
  const dom = state.streamDom;
  if (!draft || !dom) return;

  if (draft.role_meta && draft.role_meta.agent_role_name && !dom.roleBadge) {
    const badge = document.createElement("div");
    badge.className = "msg-role-badge";
    badge.textContent = `${draft.role_meta.agent_role_icon || "⚡"} ${draft.role_meta.agent_role_name}`;
    dom.bubble.insertBefore(badge, dom.bubble.firstChild);
    dom.roleBadge = badge;
  }

  if (Array.isArray(draft.orchestration_steps) && draft.orchestration_steps.length) {
    const orchKey = JSON.stringify(
      draft.orchestration_steps.map((s) => [s?.status, s?.content?.length || 0])
    );
    if (orchKey !== dom.renderedOrchKey) {
      dom.renderedOrchKey = orchKey;
      const newHost = createOrchestrationStepsElement(draft.orchestration_steps, {
        openRunning: true,
      });
      if (dom.orchHost) {
        dom.orchHost.replaceWith(newHost);
      } else {
        dom.bubble.insertBefore(newHost, dom.thoughtDetails || dom.toolsRow || dom.mdHost);
      }
      dom.orchHost = newHost;
    }
  }

  if (draft.thoughts) {
    if (!dom.thoughtDetails) {
      const details = document.createElement("details");
      details.className = "thought-box";
      details.open = dom.thoughtDefaultOpen;
      const summary = document.createElement("summary");
      summary.textContent = "Thinking…";
      const content = document.createElement("div");
      content.className = "thought-content";
      details.appendChild(summary);
      details.appendChild(content);
      dom.bubble.insertBefore(details, dom.toolsRow || dom.mdHost);
      dom.thoughtDetails = details;
      dom.thoughtContent = content;
    }
    if (draft.thoughts !== dom.renderedThoughts) {
      dom.renderedThoughts = draft.thoughts;
      dom.thoughtContent.textContent = draft.thoughts;
    }
  }

  if (draft.tool_calls && draft.tool_calls.length > dom.renderedToolCount) {
    if (!dom.toolsRow) {
      const toolsRow = document.createElement("div");
      toolsRow.className = "tool-calls-row";
      dom.bubble.insertBefore(toolsRow, dom.mdHost);
      dom.toolsRow = toolsRow;
    }
    for (let i = dom.renderedToolCount; i < draft.tool_calls.length; i++) {
      dom.toolsRow.appendChild(createToolChip(draft.tool_calls[i]));
    }
    dom.renderedToolCount = draft.tool_calls.length;
  }

  const hasOrchSteps = Array.isArray(draft.orchestration_steps) && draft.orchestration_steps.length > 0;
  const nextContent = draft.content || (hasOrchSteps ? "" : "…");
  if (nextContent !== dom.renderedContent) {
    dom.renderedContent = nextContent;
    if (nextContent) {
      dom.mdHost.replaceChildren(renderMarkdown(nextContent));
    } else {
      dom.mdHost.innerHTML = "";
    }
  }

  if (state.autoScroll && !state.scrollingToBottom) {
    scrollMessagesToBottom({ smooth: false });
  } else {
    updateScrollBottomButton();
  }
}

function renderMessages({ forceScrollBottom = false } = {}) {
  const list = $("#messages-list");
  const scroller = $("#messages-scroll");
  const prevScrollTop = scroller ? scroller.scrollTop : 0;
  const prevStreamThoughtOpen =
    state.streamDom && state.streamDom.thoughtDetails
      ? state.streamDom.thoughtDetails.open
      : true;

  list.innerHTML = "";
  state.streamDom = null;

  const hasAny = state.messages.length > 0 || Boolean(state.streamDraft);

  if (!hasAny) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.innerHTML = `
      <h2>Ready in your local workspace</h2>
      <p>Work on projects with Gemma 4 12B via Google Antigravity SDK — with live file access, safe command approval, and sync across Windows, Mac, and Pixel.</p>
      <div class="starter-grid">
        <button class="starter-btn" data-prompt="Explore this project structure and summarize the architecture and key files.">
          <strong>Explore Codebase</strong>
          <span>Map out folders, entrypoints, and dependencies</span>
        </button>
        <button class="starter-btn" data-prompt="Review the current Git changes and suggest any bug fixes or improvements.">
          <strong>Review Changes</strong>
          <span>Inspect uncommitted diffs and spot issues</span>
        </button>
        <button class="starter-btn" data-prompt="Write unit tests for the core logic in this project and run them.">
          <strong>Write &amp; Run Tests</strong>
          <span>Generate tests with interactive command approval</span>
        </button>
        <button class="starter-btn" data-prompt="Help me plan a new feature step by step before writing any code.">
          <strong>Plan a Feature</strong>
          <span>Design architecture and implementation steps</span>
        </button>
      </div>
    `;
    empty.querySelectorAll(".starter-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("#prompt-input").value = btn.dataset.prompt;
        sendPrompt();
      });
    });
    list.appendChild(empty);
    updateScrollBottomButton();
    return;
  }

  state.messages.forEach((msg, idx) => {
    const msgKey = msg.id ? String(msg.id) : `idx-${idx}`;
    list.appendChild(createMessageRow(msg, msgKey));
  });

  if (state.streamDraft) {
    state.streamDom = createStreamingRow({ thoughtOpen: prevStreamThoughtOpen });
    list.appendChild(state.streamDom.row);
    syncStreamingRow();
  }

  if (forceScrollBottom || state.autoScroll) {
    state.autoScroll = true;
    scrollMessagesToBottom({ smooth: false });
  } else if (scroller) {
    scroller.scrollTop = prevScrollTop;
    updateScrollBottomButton();
  }
}

/* ---------- Composer & Uploads ---------- */

function renderComposerChips() {
  const container = $("#composer-chips");
  if (!state.pendingAttachments.length) {
    container.classList.add("hidden");
    container.innerHTML = "";
    return;
  }
  container.classList.remove("hidden");
  container.innerHTML = "";
  state.pendingAttachments.forEach((att, idx) => {
    const pill = document.createElement("span");
    pill.className = "attach-pill";
    pill.innerHTML = `<span>📎 ${escapeHtml(att.name)}</span><button type="button" aria-label="Remove">✕</button>`;
    pill.querySelector("button").addEventListener("click", () => {
      state.pendingAttachments.splice(idx, 1);
      renderComposerChips();
    });
    container.appendChild(pill);
  });
}

function sendPrompt(overrides = {}) {
  const input = $("#prompt-input");
  const prompt = input.value.trim();
  if (!prompt && !state.pendingAttachments.length) return;
  if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
    showToast("Reconnecting to session…");
    resyncActiveSession({ forceReconnectWs: true });
    return;
  }

  state.autoScroll = true;
  state.scrollingToBottom = false;

  const pipelineId =
    overrides.pipelineId !== undefined ? overrides.pipelineId : (state.selectedPipelineId || "");
  const roleId =
    overrides.roleId !== undefined ? overrides.roleId : (state.selectedRoleId || "coder");
  const crBackend = state.settings?.cloud_reviewer?.primary_backend || "off";
  const useCloudRev =
    overrides.useCloudReviewer !== undefined
      ? Boolean(overrides.useCloudReviewer)
      : Boolean(
          pipelineId &&
            crBackend !== "off" &&
            $("#composer-use-cloud-rev")?.checked
        );
  const deliveryMode =
    overrides.deliveryMode !== undefined
      ? overrides.deliveryMode
      : (state.deliveryMode || "queue");

  state.ws.send(
    JSON.stringify({
      type: "chat",
      prompt: prompt || "Please inspect the attached file(s).",
      attachments: state.pendingAttachments,
      agent_role_id: roleId,
      orchestration_pipeline: pipelineId,
      use_cloud_reviewer: useCloudRev,
      delivery_mode: deliveryMode,
    })
  );

  if (state.isStreaming) {
    if (deliveryMode === "steer") {
      showActivityBar("Steering agent with your hint…", "active");
    } else {
      showToast("Message queued — runs automatically next");
    }
  }

  input.value = "";
  input.style.height = "auto";
  state.pendingAttachments = [];
  renderComposerChips();
}

/* ---------- Workspace Files & Git Inspector ---------- */

let _workspaceRefreshTimer = null;
function scheduleWorkspaceRefresh(delayMs = 800) {
  if (_workspaceRefreshTimer) clearTimeout(_workspaceRefreshTimer);
  _workspaceRefreshTimer = setTimeout(() => {
    _workspaceRefreshTimer = null;
    refreshFileTree();
    refreshGitView();
    refreshReviewView();
  }, delayMs);
}

async function refreshFileTree() {
  if (!state.activeProjectId) return;
  try {
    const data = await apiFetch(`/api/projects/${state.activeProjectId}/tree`);
    const treeEl = $("#file-tree");
    treeEl.innerHTML = "";
    if (!data.entries.length) {
      treeEl.innerHTML = `<p class="muted small-text" style="padding:10px">Empty workspace folder.</p>`;
      return;
    }
    treeEl.appendChild(buildTreeDom(data.entries));
  } catch (err) {
    $("#file-tree").innerHTML = `<p class="error-text" style="padding:10px">${escapeHtml(err.message)}</p>`;
  }
}

function buildTreeDom(entries) {
  const frag = document.createDocumentFragment();
  for (const entry of entries) {
    if (entry.type === "dir") {
      const wrap = document.createElement("div");
      const btn = document.createElement("button");
      btn.className = "tree-row tree-dir";
      btn.textContent = `▾ ${entry.name}/`;
      const childrenWrap = document.createElement("div");
      childrenWrap.className = "tree-children";
      childrenWrap.appendChild(buildTreeDom(entry.children || []));
      btn.addEventListener("click", () => {
        const hidden = childrenWrap.classList.toggle("hidden");
        btn.textContent = `${hidden ? "▸" : "▾"} ${entry.name}/`;
      });
      wrap.appendChild(btn);
      wrap.appendChild(childrenWrap);
      frag.appendChild(wrap);
    } else {
      const btn = document.createElement("button");
      btn.className = "tree-row";
      btn.textContent = `  ${entry.name}`;
      btn.title = entry.path;
      btn.addEventListener("click", () => openFileInViewer(entry.path));
      frag.appendChild(btn);
    }
  }
  return frag;
}

async function openFileInViewer(relPath) {
  try {
    const data = await apiFetch(
      `/api/projects/${state.activeProjectId}/file?path=${encodeURIComponent(relPath)}`
    );
    state.openFilePath = data.path;
    state.openFileOriginal = data.content;
    $("#viewer-filename").textContent = data.path;
    const editor = $("#file-editor");
    editor.value = data.is_binary ? "[Binary file — cannot display inline]" : data.content;
    editor.readOnly = data.is_binary;
    $("#btn-save-file").classList.add("hidden");
    $("#file-tree").classList.add("hidden");
    $("#file-viewer").classList.remove("hidden");
  } catch (err) {
    showToast(err.message);
  }
}

async function refreshGitView() {
  if (!state.activeProjectId) return;
  try {
    const data = await apiFetch(`/api/projects/${state.activeProjectId}/git`);
    const container = $("#git-content");
    if (!data.is_git) {
      container.innerHTML = `<p class="muted small-text">Not a Git repository.</p>`;
      return;
    }
    const changesHtml = data.changes.length
      ? data.changes
          .map(
            (c) =>
              `<div class="git-change-item"><span class="git-code">${escapeHtml(c.code)}</span><span>${escapeHtml(c.path)}</span></div>`
          )
          .join("")
      : `<p class="muted small-text">Working tree clean.</p>`;

    container.innerHTML = `
      <div><span class="section-label">Branch</span><div class="mono" style="margin-top:4px">${escapeHtml(data.branch)}</div></div>
      <div><span class="section-label">Changed Files (${data.changes.length})</span><div style="margin-top:4px">${changesHtml}</div></div>
      ${data.diff ? `<div><span class="section-label">Diff</span><div class="diff-view" style="margin-top:6px">${escapeHtml(data.diff)}</div></div>` : ""}
    `;
  } catch {}
}

/* ---------- Review Tab (Agent File Changes & Colorized Diff) ---------- */

function formatColorizedDiffHtml(diffText) {
  const text = String(diffText || "");
  if (!text.trim()) {
    return `<div class="muted small-text" style="padding:12px">No diff content available for this file.</div>`;
  }
  return text
    .split("\n")
    .map((line) => {
      let cls = "diff-line";
      if (line.startsWith("+++") || line.startsWith("---") || line.startsWith("diff ") || line.startsWith("index ")) {
        cls += " diff-meta";
      } else if (line.startsWith("@@")) {
        cls += " diff-hunk";
      } else if (line.startsWith("+")) {
        cls += " diff-add";
      } else if (line.startsWith("-")) {
        cls += " diff-del";
      }
      return `<span class="${cls}">${escapeHtml(line || " ")}</span>`;
    })
    .join("");
}

function renderReviewList() {
  const data = state.reviewData;
  const listEl = $("#review-file-list");
  const statsEl = $("#review-summary-stats");
  const badgeEl = $("#review-tab-badge");
  if (!listEl || !statsEl) return;

  const allFiles = (data && Array.isArray(data.files)) ? data.files : [];
  if (badgeEl) {
    badgeEl.textContent = String(allFiles.length);
    badgeEl.classList.toggle("hidden", allFiles.length === 0);
  }

  const filtered =
    state.reviewFilter === "agent"
      ? allFiles.filter((f) => f.agent_touched)
      : allFiles;

  if (!allFiles.length) {
    statsEl.textContent = data && !data.is_git ? "No agent edits yet" : "Working tree clean";
  } else {
    statsEl.innerHTML =
      `<span>${allFiles.length} file${allFiles.length === 1 ? "" : "s"}</span>` +
      `<span class="stat-add">+${data.total_additions || 0}</span>` +
      `<span class="stat-del">-${data.total_deletions || 0}</span>`;
  }

  listEl.innerHTML = "";
  if (!filtered.length) {
    const emptyMsg =
      state.reviewFilter === "agent"
        ? "No files modified by the agent in this session yet."
        : "No file changes detected in this workspace.";
    listEl.innerHTML = `<p class="muted small-text" style="padding:12px">${emptyMsg}</p>`;
    return;
  }

  for (const file of filtered) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "review-file-item";
    const statusCls = `status-${escapeHtml(file.status || "M")}`;
    const agentBadge = file.agent_touched
      ? `<span class="review-agent-tag" title="Modified by agent (${escapeHtml(file.agent_action || "edit")})">Agent</span>`
      : "";
    btn.innerHTML = `
      <div class="review-file-left">
        <span class="review-status-pill ${statusCls}" title="${escapeHtml(file.status_label || "")}">${escapeHtml(file.status || "M")}</span>
        <span class="review-file-path" title="${escapeHtml(file.path)}">${escapeHtml(file.path)}</span>
        ${agentBadge}
      </div>
      <div class="review-file-stats">
        ${file.additions ? `<span class="stat-add">+${file.additions}</span>` : ""}
        ${file.deletions ? `<span class="stat-del">-${file.deletions}</span>` : ""}
      </div>
    `;
    btn.addEventListener("click", () => openReviewDiff(file.path));
    listEl.appendChild(btn);
  }
}

async function refreshReviewView() {
  if (!state.activeProjectId) return;
  try {
    const qs = state.activeSessionId
      ? `?session_id=${encodeURIComponent(state.activeSessionId)}`
      : "";
    state.reviewData = await apiFetch(`/api/projects/${state.activeProjectId}/review${qs}`);
    renderReviewList();
    if (state.reviewOpenPath) {
      const stillPresent = (state.reviewData.files || []).some(
        (f) => f.path === state.reviewOpenPath
      );
      if (stillPresent) {
        await openReviewDiff(state.reviewOpenPath, { silent: true });
      } else {
        closeReviewDiff();
      }
    }
  } catch {}
}

async function openReviewDiff(relPath, { silent = false } = {}) {
  if (!state.activeProjectId || !relPath) return;
  try {
    const data = await apiFetch(
      `/api/projects/${state.activeProjectId}/review/diff?path=${encodeURIComponent(relPath)}`
    );
    state.reviewOpenPath = data.path;
    $("#review-diff-filename").textContent = data.path;
    $("#review-diff-body").innerHTML = formatColorizedDiffHtml(data.diff);
    $("#btn-review-revert").classList.toggle("hidden", !data.is_git);
    $("#review-list-pane").classList.add("hidden");
    $("#review-diff-pane").classList.remove("hidden");
  } catch (err) {
    if (!silent) showToast(err.message);
  }
}

function closeReviewDiff() {
  state.reviewOpenPath = null;
  $("#review-diff-pane")?.classList.add("hidden");
  $("#review-list-pane")?.classList.remove("hidden");
}

/* ---------- Project Common Library Setup Poller ---------- */

function stopSetupJobPolling() {
  if (state.setupPollTimer) {
    clearTimeout(state.setupPollTimer);
    state.setupPollTimer = null;
  }
}

function renderSetupJobBanner(job) {
  const banner = $("#setup-job-banner");
  const titleEl = $("#setup-job-title");
  const logsEl = $("#setup-job-logs");
  if (!banner || !titleEl || !logsEl) return;

  if (!job || job.status === "idle") {
    banner.classList.add("hidden");
    return;
  }
  banner.classList.remove("hidden");
  if (job.status === "running") {
    const activeStep = (job.steps || []).slice(-1)[0];
    titleEl.textContent = activeStep
      ? `Installing libraries: ${activeStep.label}…`
      : "Installing common libraries…";
  } else if (job.status === "completed") {
    titleEl.textContent = "Common libraries installed ✓";
  } else {
    titleEl.textContent = `Library setup finished with error`;
  }
  logsEl.textContent = job.logs || "";
  logsEl.scrollTop = logsEl.scrollHeight;
}

async function checkProjectSetupStatus(projectId) {
  stopSetupJobPolling();
  if (!projectId) return;
  try {
    const job = await apiFetch(`/api/projects/${projectId}/setup-status`);
    if (state.activeProjectId !== projectId) return;
    if (job.status === "running") {
      renderSetupJobBanner(job);
      state.setupPollTimer = setTimeout(() => checkProjectSetupStatus(projectId), 1500);
    } else if (job.status === "completed" || job.status === "error") {
      renderSetupJobBanner(job);
      refreshFileTree();
    } else {
      $("#setup-job-banner")?.classList.add("hidden");
    }
  } catch {}
}

/* ---------- Settings, Model Tuning, Modelfile & Common Libraries ---------- */

const SYSTEM_PROMPT_PRESETS = {
  default:
    "You are a focused, pragmatic software engineering assistant working inside the user's local project workspace. Keep explanations clear and concise, inspect relevant files incrementally (start with top-level structure, skip node_modules, .venv, build outputs, and lockfiles, and read targeted ranges instead of dumping entire directories), and verify your changes when appropriate.",
  concise:
    "You are a fast, concise pair programmer. Prefer direct code edits and exact shell commands over lengthy prose. Keep answers brief, verify edits with tests or linters when available, and flag any assumptions clearly.",
  reviewer:
    "You are a meticulous senior software engineer focused on code quality, security, and edge cases. Inspect diffs and files carefully, catch bugs, race conditions, and maintainability issues before proposing minimal, clean fixes.",
  architect:
    "You are a principal software architect. Before making large changes, outline a clear step-by-step plan, call out trade-offs and data flow, and ensure changes stay modular, well-typed, and easy to test.",
  teacher:
    "You are a patient engineering mentor. Explain the 'why' behind your architectural choices and code edits clearly, keep jargon accessible, and verify working examples in the workspace.",
};

const MODEL_PARAM_PRESETS = {
  default: {
    temperature: null,
    top_p: null,
    top_k: null,
    repeat_penalty: null,
    min_p: null,
    max_tokens: null,
    num_ctx: null,
    seed: null,
    presence_penalty: null,
    frequency_penalty: null,
  },
  coding: {
    temperature: 0.2,
    top_p: 0.9,
    top_k: 40,
    repeat_penalty: 1.05,
    min_p: 0.05,
    max_tokens: null,
    num_ctx: null,
    seed: null,
    presence_penalty: null,
    frequency_penalty: null,
  },
  balanced: {
    temperature: 0.6,
    top_p: 0.95,
    top_k: 64,
    repeat_penalty: 1.05,
    min_p: null,
    max_tokens: null,
    num_ctx: null,
    seed: null,
    presence_penalty: null,
    frequency_penalty: null,
  },
  creative: {
    temperature: 1.0,
    top_p: 0.95,
    top_k: 80,
    repeat_penalty: 1.0,
    min_p: null,
    max_tokens: null,
    num_ctx: null,
    seed: null,
    presence_penalty: 0.2,
    frequency_penalty: 0.1,
  },
};

function _parseOptFloat(sel) {
  const raw = ($(sel)?.value || "").trim();
  if (raw === "") return null;
  const n = Number(raw);
  return Number.isFinite(n) ? n : null;
}

function _parseOptInt(sel) {
  const raw = ($(sel)?.value || "").trim();
  if (raw === "") return null;
  const n = parseInt(raw, 10);
  return Number.isFinite(n) ? n : null;
}

function populateModelParamFields(params = {}) {
  const p = params || {};
  const setVal = (sel, val) => {
    const el = $(sel);
    if (el) el.value = val !== null && val !== undefined ? String(val) : "";
  };
  setVal("#param-temperature", p.temperature);
  setVal("#param-top-p", p.top_p);
  setVal("#param-top-k", p.top_k);
  setVal("#param-repeat-penalty", p.repeat_penalty);
  setVal("#param-min-p", p.min_p);
  setVal("#param-max-tokens", p.max_tokens);
  setVal("#param-num-ctx", p.num_ctx);
  setVal("#param-seed", p.seed);
  setVal("#param-presence-penalty", p.presence_penalty);
  setVal("#param-frequency-penalty", p.frequency_penalty);

  if ($("#param-temperature-range")) {
    $("#param-temperature-range").value = p.temperature ?? 0.6;
  }
  if ($("#param-temperature-val")) {
    $("#param-temperature-val").textContent =
      p.temperature !== null && p.temperature !== undefined ? String(p.temperature) : "default";
  }
  if ($("#param-top-p-range")) {
    $("#param-top-p-range").value = p.top_p ?? 0.95;
  }
}

function collectModelParamFields() {
  return {
    temperature: _parseOptFloat("#param-temperature"),
    top_p: _parseOptFloat("#param-top-p"),
    top_k: _parseOptInt("#param-top-k"),
    repeat_penalty: _parseOptFloat("#param-repeat-penalty"),
    min_p: _parseOptFloat("#param-min-p"),
    max_tokens: _parseOptInt("#param-max-tokens"),
    num_ctx: _parseOptInt("#param-num-ctx"),
    seed: _parseOptInt("#param-seed"),
    presence_penalty: _parseOptFloat("#param-presence-penalty"),
    frequency_penalty: _parseOptFloat("#param-frequency-penalty"),
  };
}

function populateCloudReviewerFields(cr = {}) {
  const c = cr || {};
  const setVal = (sel, val) => {
    const el = $(sel);
    if (el) el.value = val !== null && val !== undefined ? String(val) : "";
  };
  setVal("#cr-primary-backend", c.primary_backend || "agy_cli");
  setVal("#cr-backup-backend", c.backup_backend || "gemini_api");
  if ($("#cr-auto-review")) $("#cr-auto-review").checked = Boolean(c.auto_review_after_edits);
  setVal("#cr-agy-path", c.agy_cli_path || "agy");
  setVal("#cr-agy-model", c.agy_cli_model || "");
  setVal("#cr-gemini-key", c.gemini_api_key || "");
  setVal("#cr-gemini-model", c.gemini_model || "gemini-2.5-flash");
  setVal("#cr-openai-base-url", c.openai_base_url || "https://openrouter.ai/api/v1");
  setVal("#cr-openai-key", c.openai_api_key || "");
  setVal("#cr-openai-model", c.openai_model || "meta-llama/llama-3.3-70b-instruct:free");
  setVal("#cr-max-diff-chars", c.max_diff_chars ?? 12000);
  setVal("#cr-max-output-tokens", c.max_output_tokens ?? 1024);
  setVal("#cr-daily-limit", c.daily_review_limit ?? 25);
}

function collectCloudReviewerFields() {
  return {
    primary_backend: $("#cr-primary-backend")?.value || "agy_cli",
    backup_backend: $("#cr-backup-backend")?.value || "gemini_api",
    auto_review_after_edits: Boolean($("#cr-auto-review")?.checked),
    agy_cli_path: ($("#cr-agy-path")?.value || "agy").trim() || "agy",
    agy_cli_model: ($("#cr-agy-model")?.value || "").trim(),
    agy_cli_extra_args: "",
    gemini_api_key: ($("#cr-gemini-key")?.value || "").trim(),
    gemini_model: ($("#cr-gemini-model")?.value || "gemini-2.5-flash").trim() || "gemini-2.5-flash",
    openai_base_url: ($("#cr-openai-base-url")?.value || "https://openrouter.ai/api/v1").trim(),
    openai_api_key: ($("#cr-openai-key")?.value || "").trim(),
    openai_model: ($("#cr-openai-model")?.value || "").trim(),
    max_diff_chars: Math.max(2000, parseInt($("#cr-max-diff-chars")?.value, 10) || 12000),
    max_output_tokens: Math.max(256, parseInt($("#cr-max-output-tokens")?.value, 10) || 1024),
    daily_review_limit: Math.max(0, parseInt($("#cr-daily-limit")?.value, 10) || 0),
  };
}

let _lastCloudReview = null;
let _cloudReviewInFlight = false;

function renderCloudReviewCard(res) {
  const card = $("#cloud-review-card");
  const verdictEl = $("#cloud-review-verdict");
  const metaEl = $("#cloud-review-meta");
  const bodyEl = $("#cloud-review-body");
  const sendBtn = $("#btn-cloud-send-fixes");
  const saveLessonBtn = $("#btn-cloud-save-lesson");
  if (!card || !verdictEl || !metaEl || !bodyEl) return;

  _lastCloudReview = res;
  card.classList.remove("hidden");

  const verdict = String(res?.verdict || (res?.ok ? "REVIEWED" : "ERROR")).toUpperCase();
  verdictEl.textContent = verdict;
  verdictEl.className = "cloud-verdict-pill";
  if (verdict === "LGTM") verdictEl.classList.add("verdict-lgtm");
  else if (verdict === "MINOR ISSUES") verdictEl.classList.add("verdict-minor");
  else if (verdict === "NEEDS FIXES") verdictEl.classList.add("verdict-fixes");
  else if (verdict === "QUOTA CUTOFF" || res?.quota_exhausted) verdictEl.classList.add("verdict-cutoff");

  const metaParts = [];
  if (res?.backend_label) {
    metaParts.push(res.fallback_used ? `${res.backend_label} (backup)` : res.backend_label);
  }
  if (res?.model_used) metaParts.push(res.model_used);
  if (res?.est_input_tokens) metaParts.push(`~${res.est_input_tokens.toLocaleString()} in tok`);
  if (typeof res?.daily_count === "number") {
    metaParts.push(
      res.daily_limit > 0
        ? `${res.daily_count}/${res.daily_limit} today`
        : `${res.daily_count} today`
    );
  }
  metaEl.textContent = metaParts.join(" · ");

  if (res?.ok && res?.review_markdown) {
    const fallbackNote = res.fallback_used && res.primary_error
      ? `> _Primary reviewer unavailable (${res.primary_error}) — automatically used backup._\n\n`
      : "";
    bodyEl.replaceChildren(renderMarkdown(`${fallbackNote}${res.review_markdown}`));
    if (sendBtn) {
      sendBtn.classList.toggle("hidden", verdict === "LGTM");
    }
    if (saveLessonBtn) {
      saveLessonBtn.classList.toggle("hidden", verdict === "LGTM");
    }
  } else {
    bodyEl.replaceChildren(
      renderMarkdown(res?.message || "Cloud review did not return a result.")
    );
    if (sendBtn) sendBtn.classList.add("hidden");
    if (saveLessonBtn) saveLessonBtn.classList.add("hidden");
  }
}

async function runCloudReview({ filePath = "", silentStart = false } = {}) {
  if (!state.activeProjectId) {
    showToast("Select a project first.");
    return;
  }
  if (_cloudReviewInFlight) {
    showToast("Cloud review is already running…");
    return;
  }
  _cloudReviewInFlight = true;
  const btnAll = $("#btn-cloud-review");
  const btnFile = $("#btn-review-cloud-file");
  if (btnAll) {
    btnAll.disabled = true;
    btnAll.textContent = "☁️ Reviewing…";
  }
  if (btnFile) {
    btnFile.disabled = true;
    btnFile.textContent = "☁️ …";
  }
  if (!silentStart) {
    showToast(filePath ? `Cloud reviewing ${filePath}…` : "Running Cloud Review on workspace diff…");
  }

  try {
    const res = await apiFetch(`/api/projects/${state.activeProjectId}/cloud-review`, {
      method: "POST",
      body: JSON.stringify({
        session_id: state.activeSessionId || undefined,
        file_path: filePath || "",
      }),
    });
    // Ensure Review list pane is visible so user immediately sees the review card
    closeReviewDiff();
    renderCloudReviewCard(res);
    if (res.ok) {
      const tag = res.fallback_used ? " (via backup)" : "";
      showToast(`Cloud Review: ${res.verdict}${tag}`);
    } else if (res.quota_exhausted) {
      showToast("Cloud Reviewer quota reached — local agent unaffected");
    } else {
      showToast(res.message || "Cloud Review finished");
    }
  } catch (err) {
    showToast(`Cloud Review failed: ${err.message}`);
  } finally {
    _cloudReviewInFlight = false;
    if (btnAll) {
      btnAll.disabled = false;
      btnAll.textContent = "☁️ Cloud Review";
    }
    if (btnFile) {
      btnFile.disabled = false;
      btnFile.textContent = "☁️ Cloud";
    }
  }
}

async function runLocalReview({ filePath = "" } = {}) {
  if (!state.activeProjectId) {
    showToast("Select a project first.");
    return;
  }
  if (_cloudReviewInFlight) {
    showToast("A review is already running…");
    return;
  }
  _cloudReviewInFlight = true;
  const btnAll = $("#btn-local-review");
  const btnFile = $("#btn-review-local-file");
  if (btnAll) {
    btnAll.disabled = true;
    btnAll.textContent = "🔍 Reviewing…";
  }
  if (btnFile) {
    btnFile.disabled = true;
    btnFile.textContent = "🔍 …";
  }
  showToast(
    filePath
      ? `Running Local Reviewer on ${filePath}…`
      : "Running Local Reviewer on workspace diff (0 cloud tokens)…"
  );

  try {
    const res = await apiFetch(`/api/projects/${state.activeProjectId}/local-review`, {
      method: "POST",
      body: JSON.stringify({
        session_id: state.activeSessionId || undefined,
        file_path: filePath || "",
      }),
    });
    closeReviewDiff();
    renderCloudReviewCard(res);
    if (res.ok) {
      showToast(`Local Review: ${res.verdict}`);
    } else {
      showToast(res.message || "Local Review finished");
    }
  } catch (err) {
    showToast(`Local Review failed: ${err.message}`);
  } finally {
    _cloudReviewInFlight = false;
    if (btnAll) {
      btnAll.disabled = false;
      btnAll.textContent = "🔍 Local Review";
    }
    if (btnFile) {
      btnFile.disabled = false;
      btnFile.textContent = "🔍 Local";
    }
  }
}

async function saveCloudReviewLessonToMemory() {
  if (!_lastCloudReview || !state.activeProjectId) return;
  let lesson = (_lastCloudReview.lessons || "").trim();
  if (!lesson) {
    const md = (_lastCloudReview.review_markdown || "").trim();
    const match = md.match(/\*\*Findings:\*\*\s*\n([\s\S]+?)(?:\n\*\*|$)/i);
    lesson = (match ? match[1] : md).trim().slice(0, 400);
  }
  if (!lesson) {
    showToast("No lesson found in this review.");
    return;
  }
  const cleanNote = lesson.replace(/^\s*[-*]\s*/gm, "").replace(/\n+/g, "; ").trim();
  try {
    const cur = await apiFetch(`/api/projects/${state.activeProjectId}/memory`);
    const existing = (cur.memory || "").trim();
    const entry = `- [Reviewer Lesson] ${cleanNote}`;
    if (existing.includes(cleanNote)) {
      showToast("Lesson is already saved in Project Memory.");
      return;
    }
    const nextMem = existing ? `${existing}\n${entry}` : `### Reviewer Lessons Learned\n${entry}`;
    await saveProjectMemory(nextMem);
    showToast("Saved reviewer lesson to Project Memory!");
  } catch (err) {
    showToast(`Failed to save lesson: ${err.message}`);
  }
}

function sendCloudReviewFixesToLocalAgent() {
  if (!_lastCloudReview || !_lastCloudReview.review_markdown) return;
  const scope = _lastCloudReview.file_path
    ? ` for \`${_lastCloudReview.file_path}\``
    : "";
  const promptText =
    `A senior reviewer flagged the following findings${scope}. Handle these in this turn only (do NOT call \`save_memory_note\` — reusable lessons are saved separately):\n` +
    `1. Briefly state the **root cause** of each valid finding before editing.\n` +
    `2. Apply minimal, surgical fixes and verify syntax/imports/tests.\n` +
    `3. Summarize the exact files changed, then consider this review complete.\n\n` +
    `${_lastCloudReview.review_markdown}`;
  const input = $("#prompt-input");
  if (!input) return;
  input.value = promptText;
  input.focus();
  if (window.innerWidth <= 960) setMobileView("chat");
  showToast("Sending fixes directly to ⚡ Coder (Single Agent)");
  sendPrompt({ roleId: "coder", pipelineId: "", useCloudReviewer: false });
}

/* ---------- Architect Boss Blueprint & Stateless Micro-Task Runner ---------- */

async function refreshBlueprintView() {
  if (!state.activeProjectId) return;
  try {
    const data = await apiFetch(`/api/projects/${state.activeProjectId}/blueprint`);
    state.blueprintData = data;
    const tasks = data?.todo?.tasks || [];
    const openCount = tasks.filter((t) => !t.done).length;
    const badge = $("#tasks-tab-badge");
    if (badge) {
      badge.textContent = String(openCount);
      badge.classList.toggle("hidden", openCount === 0);
    }

    const metaEl = $("#bp-stack-meta");
    if (metaEl) {
      const agyStatus = data.agy_cli_found ? "agy ✓" : "agy not found";
      const coderLabel = data.coder_model ? `Coder: ${data.coder_model}` : "Local Coder";
      metaEl.textContent = `${agyStatus} · ${coderLabel}`;
    }

    const modelInput = $("#bp-architect-model");
    if (modelInput && !modelInput.value && data.agy_cli_model) {
      modelInput.value = data.agy_cli_model;
    }

    renderBlueprintTasks();

    if (data.job) {
      state.blueprintLastJob = data.job;
      renderBlueprintJobBanner(data.job);
      if (data.job.running) {
        startBlueprintJobPolling();
      }
    }
  } catch (err) {
    const list = $("#bp-task-list");
    if (list) {
      list.innerHTML = `<p class="error-text small-text" style="padding:8px">${escapeHtml(err.message)}</p>`;
    }
  }
}

function renderBlueprintTasks() {
  const list = $("#bp-task-list");
  if (!list) return;
  const todo = state.blueprintData?.todo;
  const tasks = todo?.tasks || [];
  const jobRunning = Boolean(state.blueprintLastJob?.running);
  list.innerHTML = "";

  if (!tasks.length) {
    list.innerHTML = `
      <div class="muted small-text" style="padding:10px;line-height:1.55">
        <strong>No micro-tasks in <code>TODO.md</code> yet.</strong><br/>
        1. Describe a feature above and click <strong>✨ Build Skeleton</strong> — Architect Boss (Google AI Pro) locks contracts, writes typed stubs, and populates atomic 1–2 file tasks.<br/>
        2. Click <strong>▶ Run</strong> on one task at a time to execute it in a <strong>fresh, stateless</strong> local Coder session with Scope Guard + Zero-Token Verification Gate (up to 3 retries).
      </div>
    `;
    return;
  }

  for (const task of tasks) {
    const card = document.createElement("div");
    card.className = `bp-task-card${task.done ? " is-done" : ""}`;

    const allowedHtml = (task.allowed_files || [])
      .map((f) => `<span class="bp-file-pill is-allowed" title="Allowed to edit">✏️ ${escapeHtml(f)}</span>`)
      .join("");
    const roHtml = (task.readonly_files || [])
      .map((f) => `<span class="bp-file-pill is-readonly" title="Read-only context">🔒 ${escapeHtml(f)}</span>`)
      .join("");

    card.innerHTML = `
      <div class="bp-task-head">
        <label class="bp-task-title-row" style="cursor:pointer">
          <input type="checkbox" ${task.done ? "checked" : ""} data-act="toggle" />
          <span class="bp-task-id">${escapeHtml(task.id)}</span>
          <span>${escapeHtml(task.title)}</span>
        </label>
        <button type="button" class="btn btn-primary btn-xs" data-act="run" ${jobRunning ? "disabled" : ""} title="Run this micro-task in a fresh stateless local Coder session with verification gate">
          ${task.done ? "↻ Re-run" : "▶ Run"}
        </button>
      </div>
      ${task.goal ? `<div class="bp-task-goal">${escapeHtml(task.goal)}</div>` : ""}
      ${(allowedHtml || roHtml) ? `<div class="bp-task-meta">${allowedHtml}${roHtml}</div>` : ""}
      ${task.verify_command ? `<div class="bp-verify-cmd" title="Zero-token verification gate">$ ${escapeHtml(task.verify_command)}</div>` : ""}
    `;

    card.querySelector('[data-act="toggle"]').addEventListener("change", async (e) => {
      try {
        await apiFetch(
          `/api/projects/${state.activeProjectId}/blueprint/tasks/${encodeURIComponent(task.id)}/toggle`,
          { method: "POST", body: JSON.stringify({ done: Boolean(e.target.checked) }) }
        );
        await refreshBlueprintView();
      } catch (err) {
        showToast(`Failed to update task: ${err.message}`);
      }
    });

    card.querySelector('[data-act="run"]').addEventListener("click", () => {
      runBlueprintTask(task.id);
    });

    list.appendChild(card);
  }
}

function renderBlueprintJobBanner(job) {
  const banner = $("#bp-job-banner");
  const titleEl = $("#bp-job-title");
  const logsEl = $("#bp-job-logs");
  const warnEl = $("#bp-job-warnings");
  const escalateBtn = $("#btn-bp-escalate");
  if (!banner || !titleEl || !logsEl) return;

  if (!job) {
    banner.classList.add("hidden");
    return;
  }

  banner.classList.remove("hidden", "is-failed", "is-verified");
  if (!job.running && job.verified) banner.classList.add("is-verified");
  if (!job.running && job.needs_escalation) banner.classList.add("is-failed");

  titleEl.textContent = job.detail || `Micro-task [${job.task_id || ""}]`;

  if (warnEl) {
    const warns = job.scope_warnings || [];
    if (warns.length) {
      warnEl.classList.remove("hidden");
      warnEl.textContent = warns.join(" | ");
    } else {
      warnEl.classList.add("hidden");
      warnEl.textContent = "";
    }
  }

  const logLines = [...(job.logs || [])];
  if (job.verify_output) {
    logLines.push("--- Verification Output ---", job.verify_output);
  }
  logsEl.textContent = logLines.join("\n");
  logsEl.scrollTop = logsEl.scrollHeight;

  if (escalateBtn) {
    escalateBtn.classList.toggle("hidden", !(job.needs_escalation && !job.running));
  }
}

function startBlueprintJobPolling() {
  if (state.blueprintPollTimer) clearInterval(state.blueprintPollTimer);
  const projId = state.activeProjectId;
  state.blueprintPollTimer = setInterval(async () => {
    if (!projId || state.activeProjectId !== projId) {
      clearInterval(state.blueprintPollTimer);
      state.blueprintPollTimer = null;
      return;
    }
    try {
      const res = await apiFetch(`/api/projects/${projId}/blueprint/job`);
      const job = res?.job;
      if (!job) {
        clearInterval(state.blueprintPollTimer);
        state.blueprintPollTimer = null;
        return;
      }
      state.blueprintLastJob = job;
      renderBlueprintJobBanner(job);
      if (!job.running) {
        clearInterval(state.blueprintPollTimer);
        state.blueprintPollTimer = null;
        await Promise.all([
          refreshBlueprintView(),
          refreshFileTree(),
          refreshGitView(),
          refreshReviewView(),
        ]);
        if (job.review_result) {
          renderCloudReviewCard(job.review_result);
        }
        if (job.verified) {
          showToast(`Task [${job.task_id}] passed verification ✓`);
        } else if (job.needs_escalation) {
          showToast(`Task [${job.task_id}] failed retries — click Escalate to Boss`);
        }
      }
    } catch {
      // ignore transient poll hiccup
    }
  }, 1500);
}

async function runBlueprintTask(taskId) {
  if (!state.activeProjectId) return;
  const autoRevert = Boolean($("#bp-auto-revert")?.checked);
  const postReview = $("#bp-post-review")?.value || "none";
  try {
    const res = await apiFetch(
      `/api/projects/${state.activeProjectId}/blueprint/tasks/${encodeURIComponent(taskId)}/run`,
      {
        method: "POST",
        body: JSON.stringify({
          max_retries: 3,
          auto_revert_out_of_scope: autoRevert,
          post_review: postReview,
        }),
      }
    );
    state.blueprintLastJob = res.job;
    renderBlueprintJobBanner(res.job);
    renderBlueprintTasks();
    startBlueprintJobPolling();
    showToast(`Running micro-task [${taskId}] in fresh local session…`);
  } catch (err) {
    showToast(`Could not start task: ${err.message}`);
  }
}

async function runArchitectScaffold() {
  if (!state.activeProjectId) {
    showToast("Open a project first.");
    return;
  }
  const feature = ($("#bp-feature-input")?.value || "").trim();
  if (!feature) {
    showToast("Describe the feature or milestone to scaffold first.");
    return;
  }
  const modelOverride = ($("#bp-architect-model")?.value || "").trim();
  const btn = $("#btn-bp-scaffold");
  const statusEl = $("#bp-architect-status");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "👔 Scaffolding…";
  }
  if (statusEl) {
    statusEl.classList.remove("hidden");
    statusEl.textContent = "Architect Boss (Google AI Pro via agy) is auditing the repo, creating stub files, and writing TODO.md…";
  }
  showToast("Architect Boss (Google AI Pro) is building the skeleton…");

  try {
    const res = await apiFetch(`/api/projects/${state.activeProjectId}/blueprint/scaffold`, {
      method: "POST",
      body: JSON.stringify({
        feature_description: feature,
        model_override: modelOverride,
      }),
    });
    if (statusEl) {
      statusEl.classList.remove("hidden");
      statusEl.textContent = res.ok
        ? `✓ Scaffold ready (${res.model_used || "Google AI Pro"}):\n${res.output || ""}`
        : `✕ ${res.message || "Architect scaffold failed."}`;
    }
    if (res.ok) {
      $("#bp-feature-input").value = "";
      showToast("Skeleton & TODO.md created!");
      await Promise.all([
        refreshBlueprintView(),
        refreshFileTree(),
        refreshGitView(),
        refreshReviewView(),
      ]);
    } else {
      showToast(res.message || "Architect scaffold failed");
    }
  } catch (err) {
    if (statusEl) {
      statusEl.classList.remove("hidden");
      statusEl.textContent = `✕ ${err.message}`;
    }
    showToast(`Scaffold failed: ${err.message}`);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "✨ Build Skeleton";
    }
  }
}

async function copyArchitectPrompt() {
  if (!state.activeProjectId) return;
  const feature = ($("#bp-feature-input")?.value || "").trim() || "[DESCRIBE YOUR FEATURE OR MILESTONE HERE]";
  try {
    const res = await apiFetch(`/api/projects/${state.activeProjectId}/blueprint/prompt`, {
      method: "POST",
      body: JSON.stringify({ feature_description: feature }),
    });
    await navigator.clipboard.writeText(res.prompt || "");
    showToast("Copied Architect Skeleton prompt to clipboard!");
  } catch (err) {
    showToast(`Copy failed: ${err.message}`);
  }
}

async function escalateBlueprintTask() {
  const job = state.blueprintLastJob;
  if (!state.activeProjectId || !job || !job.task_id) return;
  const btn = $("#btn-bp-escalate");
  const modelOverride = ($("#bp-architect-model")?.value || "").trim();
  if (btn) {
    btn.disabled = true;
    btn.textContent = "👔 Escalating…";
  }
  showToast(`Escalating [${job.task_id}] to Architect Boss (Google AI Pro)…`);
  try {
    const res = await apiFetch(
      `/api/projects/${state.activeProjectId}/blueprint/tasks/${encodeURIComponent(job.task_id)}/escalate`,
      {
        method: "POST",
        body: JSON.stringify({
          error_output: job.verify_output || "",
          modified_files: job.touched_files || [],
          model_override: modelOverride,
        }),
      }
    );
    const statusEl = $("#bp-architect-status");
    if (statusEl) {
      statusEl.classList.remove("hidden");
      statusEl.textContent = res.ok
        ? `✓ Escalation resolved (${res.model_used || "Google AI Pro"}):\n${res.output || ""}`
        : `✕ ${res.message || "Escalation failed."}`;
    }
    if (res.ok) {
      showToast(
        res.verify_exit_code === 0
          ? `Architect Boss resolved [${job.task_id}] & verification passed ✓`
          : `Architect Boss responded for [${job.task_id}]`
      );
      await Promise.all([
        refreshBlueprintView(),
        refreshFileTree(),
        refreshGitView(),
        refreshReviewView(),
      ]);
    } else {
      showToast(res.message || "Escalation failed");
    }
  } catch (err) {
    showToast(`Escalation failed: ${err.message}`);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "👔 Escalate to Boss";
    }
  }
}

function renderCommonLibraryChips() {
  const renderList = (containerSel, arr) => {
    const el = $(containerSel);
    if (!el) return;
    el.innerHTML = "";
    if (!arr.length) {
      el.innerHTML = `<span class="muted small-text">None added yet</span>`;
      return;
    }
    arr.forEach((pkg, idx) => {
      const chip = document.createElement("span");
      chip.className = "pkg-chip";
      chip.innerHTML = `<span>${escapeHtml(pkg)}</span><button type="button" aria-label="Remove">✕</button>`;
      chip.querySelector("button").addEventListener("click", () => {
        arr.splice(idx, 1);
        renderCommonLibraryChips();
      });
      el.appendChild(chip);
    });
  };
  renderList("#lib-python-chips", state.commonLibrariesDraft.python_packages);
  renderList("#lib-node-chips", state.commonLibrariesDraft.node_packages);
}

function addPackagesToDraft(kind, rawStr) {
  const items = String(rawStr || "")
    .split(/[\s,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  if (!items.length) return;
  const target =
    kind === "python"
      ? state.commonLibrariesDraft.python_packages
      : state.commonLibrariesDraft.node_packages;
  for (const pkg of items) {
    if (!target.includes(pkg)) target.push(pkg);
  }
  renderCommonLibraryChips();
}

function collectCommonLibrariesDraft() {
  const customLines = ($("#lib-custom-commands")?.value || "")
    .split("\n")
    .map((s) => s.trim())
    .filter(Boolean);
  return {
    auto_install_on_new_project: $("#lib-auto-install")?.checked !== false,
    python_create_venv: $("#lib-python-venv")?.checked !== false,
    python_packages: [...state.commonLibrariesDraft.python_packages],
    node_init_package_json: $("#lib-node-init")?.checked !== false,
    node_packages: [...state.commonLibrariesDraft.node_packages],
    custom_setup_commands: customLines,
  };
}

function renderOllamaRuntimeStatus(loaded) {
  const el = $("#ollama-runtime-status");
  if (!el) return;
  if (!Array.isArray(loaded) || !loaded.length) {
    el.classList.add("hidden");
    el.textContent = "";
    return;
  }
  const compaction = parseInt($("#setting-compaction-threshold")?.value, 10) || state.settings?.compaction_threshold || 28000;
  const summaries = [];
  const warnings = [];
  if (compaction < 20000) {
    warnings.push(
      `Auto-Compaction (${compaction.toLocaleString()}) may be below the SDK's base prompt + tools (~16k tokens) — set to 26,000–28,000 with OLLAMA_CONTEXT_LENGTH=32768.`
    );
  }
  for (const m of loaded) {
    const gpuStr = typeof m.gpu_percent === "number" ? `${m.gpu_percent}% GPU` : "GPU info n/a";
    const ctxStr = m.context_length ? `${m.context_length.toLocaleString()} ctx` : "";
    const sizeStr = m.size_gb ? `${m.size_gb} GB` : "";
    summaries.push([m.name, sizeStr, gpuStr, ctxStr].filter(Boolean).join(" · "));
    if (typeof m.gpu_percent === "number" && m.gpu_percent < 100) {
      warnings.push(`${m.name} is partially offloaded to CPU (${m.gpu_percent}% GPU) — expect slower thinking.`);
    }
    if (m.context_length > 0 && m.context_length < 24576) {
      warnings.push(
        `Loaded context (${m.context_length.toLocaleString()}) is tight for SDK tool schemas — set OLLAMA_CONTEXT_LENGTH=32768 and restart Ollama.`
      );
    } else if (m.context_length > 0 && compaction >= m.context_length) {
      const rec = Math.max(20480, Math.floor((m.context_length * 0.8) / 1024) * 1024);
      warnings.push(
        `Auto-Compaction (${compaction.toLocaleString()}) ≥ loaded context (${m.context_length.toLocaleString()}) — set compaction to ~${rec.toLocaleString()} to avoid context errors.`
      );
    }
  }
  el.classList.remove("hidden");
  el.innerHTML =
    `<strong>Ollama Runtime:</strong> ${escapeHtml(summaries.join(" | "))}` +
    (warnings.length
      ? `<div style="color: var(--warn, #f59e0b); margin-top: 4px;">⚠ ${escapeHtml(warnings.join(" "))}</div>`
      : "");
}

function openSettingsModal() {
  if (!state.settings) return;
  const sel = $("#profile-select");
  sel.innerHTML = "";
  for (const prof of state.settings.profiles) {
    const opt = document.createElement("option");
    opt.value = prof.id;
    opt.textContent = prof.name;
    sel.appendChild(opt);
  }
  sel.value = state.settings.active_profile_id;
  populateProfileFields(sel.value);

  $("#setting-send-shortcut").value = state.settings.send_shortcut || "shift_enter";
  $("#setting-compaction-threshold").value = state.settings.compaction_threshold || 28000;
  $("#setting-stall-timeout").value = state.settings.stall_timeout_seconds ?? 120;
  $("#setting-prefill-timeout").value = state.settings.prefill_timeout_seconds ?? 300;
  if ($("#setting-max-tool-calls")) {
    $("#setting-max-tool-calls").value = state.settings.max_tool_calls_per_turn ?? 18;
  }
  $("#setting-auto-detect-loops").checked = state.settings.auto_detect_loops !== false;
  $("#setting-notify-complete").checked = state.settings.notify_on_complete !== false;
  $("#setting-notify-approval").checked = state.settings.notify_on_approval !== false;
  $("#setting-notify-sound").checked = state.settings.notify_sound !== false;
  $("#setting-lightweight").checked = Boolean(state.settings.lightweight_preset);
  $("#setting-git-tools").checked = state.settings.enable_git_tools !== false;
  $("#setting-auto-approve").checked = Boolean(state.settings.auto_approve_commands);
  $("#setting-demo-mode").checked = Boolean(state.settings.demo_mode);
  $("#setting-system-instructions").value = state.settings.system_instructions || "";
  $("#setting-global-memory").value = state.settings.global_memory || "";
  $("#setting-cross-project-context").checked =
    state.settings.enable_cross_project_context !== false;
  $("#setting-custom-modelfile").value = state.settings.custom_modelfile || "";
  $("#modelfile-status").textContent = "";
  $("#system-prompt-preset").value = "";

  // Model Generation Parameters
  populateModelParamFields(state.settings.model_params || {});

  // Cloud Reviewer (Local Lead + Cloud Verification)
  populateCloudReviewerFields(state.settings.cloud_reviewer || {});
  const crStatusEl = $("#cr-host-status");
  if (crStatusEl) crStatusEl.textContent = "Checking host Antigravity CLI & API keys…";
  apiFetch("/api/cloud-reviewer/status")
    .then((st) => {
      if (!crStatusEl || !st) return;
      const cliTxt = st.agy_cli_found ? "agy CLI detected" : "agy CLI not found on PATH";
      const gemTxt = st.gemini_key_present ? "Gemini key ready" : "no Gemini key";
      const oaiTxt = st.openai_key_present ? "OpenAI-compat key ready" : "no OpenAI-compat key";
      const capTxt =
        st.daily_review_limit > 0
          ? `${st.daily_review_count}/${st.daily_review_limit} reviews today`
          : `${st.daily_review_count} reviews today`;
      crStatusEl.textContent = `Host status: ${cliTxt} · ${gemTxt} · ${oaiTxt} · ${capTxt}`;
    })
    .catch(() => {
      if (crStatusEl) crStatusEl.textContent = "";
    });

  // Common Libraries
  const cl = state.settings.common_libraries || {};
  state.commonLibrariesDraft = {
    auto_install_on_new_project: cl.auto_install_on_new_project !== false,
    python_create_venv: cl.python_create_venv !== false,
    python_packages: Array.isArray(cl.python_packages) ? [...cl.python_packages] : [],
    node_init_package_json: cl.node_init_package_json !== false,
    node_packages: Array.isArray(cl.node_packages) ? [...cl.node_packages] : [],
    custom_setup_commands: Array.isArray(cl.custom_setup_commands) ? [...cl.custom_setup_commands] : [],
  };
  $("#lib-auto-install").checked = state.commonLibrariesDraft.auto_install_on_new_project;
  $("#lib-python-venv").checked = state.commonLibrariesDraft.python_create_venv;
  $("#lib-node-init").checked = state.commonLibrariesDraft.node_init_package_json;
  $("#lib-custom-commands").value = state.commonLibrariesDraft.custom_setup_commands.join("\n");
  $("#lib-setup-status").textContent = "";
  renderCommonLibraryChips();

  $("#setting-pin").value = "";
  $("#pin-status-hint").textContent = state.settings.has_pin
    ? "A private PIN is currently active. Enter a new PIN to change it."
    : "No PIN set (open on your local network).";
  $("#discover-status").textContent = "";
  $("#discovered-models").classList.add("hidden");
  renderOllamaRuntimeStatus([]);

  const activeProf = state.settings.profiles.find((p) => p.id === sel.value);
  if (activeProf && activeProf.provider === "openai" && activeProf.base_url) {
    if (!$("#modelfile-model-name").value.trim()) {
      const baseSlug = (activeProf.model || "gemma4").split(":")[0].replace(/[^a-zA-Z0-9._-]/g, "-");
      $("#modelfile-model-name").value = `${baseSlug}-studio:custom`;
    }
    apiFetch(`/api/models/runtime?base_url=${encodeURIComponent(activeProf.base_url)}`)
      .then((res) => {
        if (res && res.supported) renderOllamaRuntimeStatus(res.loaded);
      })
      .catch(() => {});
  }

  if (!Array.isArray(state.settings.mcp_servers)) {
    state.settings.mcp_servers = [];
  }
  state.agentRolesDraft = Array.isArray(state.settings.agent_roles)
    ? state.settings.agent_roles.map((r) => ({ ...r }))
    : [];
  renderAgentRolesEditor();
  renderMcpServers();
  loadHostPathIntoSettings({ scan: false });
  loadHostEnvIntoSettings();
  updateServerVersionInfo();

  $("#settings-modal").classList.remove("hidden");
}

function renderAgentRolesEditor() {
  const list = $("#agent-roles-list");
  if (!list) return;
  list.innerHTML = "";
  const roles = state.agentRolesDraft || [];
  const profiles = state.settings?.profiles || [];
  if (!roles.length) {
    list.innerHTML = `<p class="muted small-text" style="margin:0">No specialist roles configured.</p>`;
    return;
  }

  roles.forEach((role, idx) => {
    const card = document.createElement("div");
    card.className = "agent-role-editor-card";
    const profileOpts = [
      `<option value="">Use Active Profile</option>`,
      `<option value="__agy_cli__" ${role.model_profile_id === "__agy_cli__" ? "selected" : ""}>☁️ Antigravity CLI (Google AI Pro / Neon)</option>`,
      ...profiles.map(
        (p) =>
          `<option value="${escapeHtml(p.id)}" ${role.model_profile_id === p.id ? "selected" : ""}>${escapeHtml(p.name)}</option>`
      ),
    ].join("");
    const removeBtnHtml = role.builtin
      ? `<span class="muted small-text">built-in</span>`
      : `<button type="button" class="icon-btn role-del-btn" title="Delete custom role" aria-label="Delete">✕</button>`;

    card.innerHTML = `
      <div class="agent-role-editor-head">
        <label class="checkbox-row" style="margin:0; font-weight:600; font-size:13px">
          <input type="checkbox" class="role-enabled-cb" ${role.enabled !== false ? "checked" : ""} />
          <span>${escapeHtml(role.icon || "⚡")} ${escapeHtml(role.name)}</span>
          ${role.read_only ? `<span class="review-agent-tag">read-only</span>` : ""}
        </label>
        ${removeBtnHtml}
      </div>
      <div class="profile-grid">
        <div class="field">
          <label>Pinned Model Profile</label>
          <select class="input input-xs role-profile-sel">${profileOpts}</select>
        </div>
        <div class="field">
          <label>Temperature Override</label>
          <input class="input input-xs mono role-temp-input" type="number" min="0" max="2" step="0.05" value="${role.temperature ?? ""}" placeholder="inherit" />
        </div>
      </div>
      <div class="field">
        <label>Role System Prompt</label>
        <textarea class="input role-prompt-ta" rows="2">${escapeHtml(role.system_prompt || "")}</textarea>
      </div>
    `;

    card.querySelector(".role-enabled-cb").addEventListener("change", (e) => {
      role.enabled = e.target.checked;
    });
    card.querySelector(".role-profile-sel").addEventListener("change", (e) => {
      role.model_profile_id = e.target.value;
    });
    card.querySelector(".role-temp-input").addEventListener("input", (e) => {
      const raw = e.target.value.trim();
      role.temperature = raw === "" ? null : Number(raw);
    });
    card.querySelector(".role-prompt-ta").addEventListener("input", (e) => {
      role.system_prompt = e.target.value;
    });
    const delBtn = card.querySelector(".role-del-btn");
    if (delBtn) {
      delBtn.addEventListener("click", () => {
        state.agentRolesDraft.splice(idx, 1);
        renderAgentRolesEditor();
      });
    }
    list.appendChild(card);
  });
}

function renderMcpServers() {
  const list = $("#mcp-server-list");
  if (!list) return;
  list.innerHTML = "";
  const servers = state.settings.mcp_servers || [];
  if (!servers.length) {
    list.innerHTML = `<p class="muted small-text" style="margin:0">No MCP servers configured. Add a stdio server below if needed.</p>`;
    return;
  }
  servers.forEach((srv, idx) => {
    const row = document.createElement("div");
    row.className = "mcp-item";
    const cmdLine = [srv.command, ...(srv.args || [])].join(" ");
    row.innerHTML = `
      <label class="mcp-item-info">
        <input type="checkbox" ${srv.enabled ? "checked" : ""} />
        <div style="min-width:0">
          <div style="font-weight:500;font-size:13px">${escapeHtml(srv.name)}</div>
          <div class="mcp-item-cmd" title="${escapeHtml(cmdLine)}">${escapeHtml(cmdLine)}</div>
        </div>
      </label>
      <button type="button" class="icon-btn" title="Remove MCP server" aria-label="Remove">✕</button>
    `;
    row.querySelector("input").addEventListener("change", (e) => {
      srv.enabled = e.target.checked;
    });
    row.querySelector("button").addEventListener("click", () => {
      state.settings.mcp_servers.splice(idx, 1);
      renderMcpServers();
    });
    list.appendChild(row);
  });
}

function rebuildProfileSelect(selectedId) {
  const sel = $("#profile-select");
  if (!sel || !state.settings) return;
  sel.innerHTML = "";
  for (const prof of state.settings.profiles) {
    const opt = document.createElement("option");
    opt.value = prof.id;
    opt.textContent = prof.name || prof.model || prof.id;
    sel.appendChild(opt);
  }
  if (selectedId && state.settings.profiles.some((p) => p.id === selectedId)) {
    sel.value = selectedId;
  } else if (state.settings.profiles.length) {
    sel.value = state.settings.profiles[0].id;
  }
}

function populateProfileFields(profileId) {
  const prof = state.settings.profiles.find((p) => p.id === profileId);
  if (!prof) return;
  if ($("#profile-display-name")) $("#profile-display-name").value = prof.name || "";
  $("#profile-provider").value = prof.provider;
  $("#profile-base-url").value = prof.base_url || "";
  $("#profile-model-name").value = prof.model || "";
  $("#profile-litert-path").value = prof.model_path || "";
  $("#profile-litert-backend").value = prof.litert_backend || "gpu";
  toggleProviderFields(prof.provider);
}

function toggleProviderFields(provider) {
  const isLiteRT = provider === "litert";
  $("#field-base-url").classList.toggle("hidden", isLiteRT);
  $("#field-model-name").classList.toggle("hidden", isLiteRT);
  $("#field-litert-path").classList.toggle("hidden", !isLiteRT);
  $("#field-litert-backend").classList.toggle("hidden", !isLiteRT);
}

function syncCurrentProfileEdits() {
  const id = $("#profile-select").value;
  const prof = state.settings.profiles.find((p) => p.id === id);
  if (!prof) return;
  const newName = ($("#profile-display-name")?.value || "").trim();
  if (newName && newName !== prof.name) {
    prof.name = newName;
    const opt = $("#profile-select")?.querySelector(`option[value="${CSS.escape(id)}"]`);
    if (opt) opt.textContent = newName;
  }
  prof.provider = $("#profile-provider").value;
  prof.base_url = $("#profile-base-url").value.trim();
  prof.model = $("#profile-model-name").value.trim();
  prof.model_path = $("#profile-litert-path").value.trim();
  prof.litert_backend = $("#profile-litert-backend").value;
}

async function openConnectModal() {
  $("#connect-modal").classList.remove("hidden");
  const container = $("#network-urls");
  container.innerHTML = `<p class="muted small-text">Detecting local network addresses…</p>`;
  try {
    const info = await apiFetch("/api/network-info");
    const urls = info.lan_urls.length ? info.lan_urls : [info.local_url];
    container.innerHTML = "";
    for (const url of urls) {
      const card = document.createElement("div");
      card.className = "url-card";
      card.innerHTML = `<span>${escapeHtml(url)}</span><button class="btn btn-secondary btn-xs">Copy</button>`;
      card.querySelector("button").addEventListener("click", () => {
        navigator.clipboard.writeText(url).then(() => showToast("URL copied"));
      });
      container.appendChild(card);
    }
  } catch (err) {
    container.innerHTML = `<p class="error-text">${escapeHtml(err.message)}</p>`;
  }
}

/* ---------- Host Environment & Ollama Controls ---------- */

function updateServerVersionInfo() {
  const el = $("#server-version-info");
  if (!el) return;
  const g = state.health?.git;
  if (g && g.is_git && g.commit) {
    const mode = state.health.supervised ? "supervised" : "direct";
    const dirty = g.dirty ? " *" : "";
    el.textContent = `${g.branch || "HEAD"} @ ${g.commit}${dirty} (${mode})`;
    el.title = g.subject || "";
  } else {
    el.textContent = state.health?.supervised ? "Supervised mode" : "Direct mode";
  }
}

function renderHostPathState(data) {
  const statusEl = $("#agy-path-status");
  const candEl = $("#agy-candidates-list");
  const extraEl = $("#host-path-extra-list");
  const userEntriesEl = $("#host-path-user-entries");
  if (!statusEl) return;

  const agy = data?.agy || {};
  if (agy.on_path) {
    statusEl.innerHTML = `<span style="color: var(--success); font-weight: 600;">✓ <code>agy</code> is on PATH</span> <span class="muted mono" style="font-size:11.5px">(${escapeHtml(agy.resolved_path || "")})</span>`;
  } else if (Array.isArray(agy.candidates) && agy.candidates.length) {
    statusEl.innerHTML = `<span style="color: var(--warn); font-weight: 600;">⚠ Found <code>agy</code> on disk, not yet on PATH</span>`;
  } else {
    statusEl.innerHTML = `<span class="muted"><code>agy</code> not found on PATH yet — click <strong>Scan Host for agy</strong> or paste its folder below.</span>`;
  }

  if (candEl) {
    candEl.innerHTML = "";
    const cands = Array.isArray(agy.candidates) ? agy.candidates : [];
    if (!agy.on_path && cands.length) {
      candEl.classList.remove("hidden");
      for (const c of cands) {
        const row = document.createElement("div");
        row.className = "mcp-item";
        row.innerHTML = `
          <div class="mcp-item-info" style="min-width:0">
            <div style="min-width:0">
              <div class="mono" style="font-weight:500;font-size:12px">${escapeHtml(c.dir)}</div>
              <div class="mcp-item-cmd" title="${escapeHtml(c.exe)}">Found: ${escapeHtml(c.exe)}</div>
            </div>
          </div>
          <button type="button" class="btn btn-primary btn-xs">Add to PATH</button>
        `;
        row.querySelector("button").addEventListener("click", () => addHostPathEntry(c.dir));
        candEl.appendChild(row);
      }
    } else {
      candEl.classList.add("hidden");
    }
  }

  if (extraEl) {
    extraEl.innerHTML = "";
    const extras = Array.isArray(data?.extra_path_entries) ? data.extra_path_entries : [];
    if (!extras.length) {
      extraEl.innerHTML = `<p class="muted small-text" style="margin:0">No custom PATH folders added via Studio yet.</p>`;
    } else {
      for (const dirPath of extras) {
        const row = document.createElement("div");
        row.className = "mcp-item";
        row.innerHTML = `
          <div class="mcp-item-info" style="min-width:0">
            <div class="mono" style="font-size:12px; overflow:hidden; text-overflow:ellipsis;" title="${escapeHtml(dirPath)}">${escapeHtml(dirPath)}</div>
          </div>
          <button type="button" class="icon-btn" title="Remove from PATH" aria-label="Remove">✕</button>
        `;
        row.querySelector("button").addEventListener("click", () => removeHostPathEntry(dirPath));
        extraEl.appendChild(row);
      }
    }
  }

  if (userEntriesEl) {
    const entries = Array.isArray(data?.user_path_entries) ? data.user_path_entries : [];
    userEntriesEl.textContent = entries.length ? entries.join("\n") : "(empty)";
  }
}

async function loadHostPathIntoSettings({ scan = false } = {}) {
  const statusEl = $("#agy-path-status");
  if (scan && statusEl) {
    statusEl.textContent = "Scanning host folders for agy…";
  }
  try {
    const data = await apiFetch(`/api/host/path?scan=${scan ? "true" : "false"}`);
    renderHostPathState(data);
    if (scan) {
      const count = data?.agy?.candidates?.length || 0;
      if (data?.agy?.on_path) {
        showToast("agy is already on PATH!");
      } else if (count > 0) {
        showToast(`Found ${count} agy location(s) — click Add to PATH!`);
      } else {
        showToast("agy not found in standard folders — paste its folder path below.");
      }
    }
  } catch (err) {
    if (statusEl) statusEl.textContent = `Could not inspect PATH: ${err.message}`;
  }
}

async function addHostPathEntry(rawPath) {
  const dir = String(rawPath || "").trim();
  if (!dir) {
    showToast("Enter a folder path (or path to agy.exe) first.");
    return;
  }
  const persistOs = $("#host-path-persist-os")?.checked !== false;
  try {
    const data = await apiFetch("/api/host/path/add", {
      method: "POST",
      body: JSON.stringify({ path: dir, persist_os: persistOs }),
    });
    renderHostPathState(data);
    const input = $("#host-path-new-dir");
    if (input) input.value = "";
    const warn = data.warnings && data.warnings.length ? ` (${data.warnings.join("; ")})` : "";
    showToast(`Added ${data.added_dir} to PATH${warn}`);
  } catch (err) {
    showToast(`Failed to add PATH entry: ${err.message}`);
  }
}

async function removeHostPathEntry(rawPath) {
  const persistOs = $("#host-path-persist-os")?.checked !== false;
  try {
    const data = await apiFetch("/api/host/path/remove", {
      method: "POST",
      body: JSON.stringify({ path: rawPath, persist_os: persistOs }),
    });
    renderHostPathState(data);
    showToast("Removed folder from PATH");
  } catch (err) {
    showToast(`Failed to remove PATH entry: ${err.message}`);
  }
}

async function testAgyCli() {
  const outEl = $("#agy-test-output");
  if (outEl) {
    outEl.classList.remove("hidden");
    outEl.textContent = "Running `agy --version`…";
  }
  try {
    const res = await apiFetch("/api/host/agy/test", { method: "POST" });
    if (outEl) {
      outEl.classList.remove("hidden");
      outEl.style.color = res.ok ? "var(--success)" : "var(--danger)";
      outEl.textContent = res.ok
        ? `✓ ${res.output} (${res.executable})`
        : `✕ ${res.output}`;
    }
    showToast(res.ok ? "agy CLI is working!" : "agy test failed");
  } catch (err) {
    if (outEl) {
      outEl.classList.remove("hidden");
      outEl.style.color = "var(--danger)";
      outEl.textContent = `✕ ${err.message}`;
    }
  }
}

async function loadHostEnvIntoSettings() {
  const statusEl = $("#host-env-status");
  if (statusEl) statusEl.textContent = "";
  state.hostEnvDeletedKeys = [];
  try {
    const data = await apiFetch("/api/host/env");
    const ollama = data.ollama || {};
    $("#env-ollama-context").value = ollama.OLLAMA_CONTEXT_LENGTH || "";
    $("#env-ollama-kv-cache").value = ollama.OLLAMA_KV_CACHE_TYPE || "";
    $("#env-ollama-flash").value = ollama.OLLAMA_FLASH_ATTENTION || "";
    $("#env-ollama-keep-alive").value = ollama.OLLAMA_KEEP_ALIVE || "";
    $("#env-ollama-parallel").value = ollama.OLLAMA_NUM_PARALLEL || "";
    $("#env-ollama-host").value = ollama.OLLAMA_HOST || "";
    state.hostEnvCustom = { ...(data.custom || {}) };
    renderHostEnvCustom();
  } catch (err) {
    if (statusEl) statusEl.textContent = `Could not load host env: ${err.message}`;
  }
}

function renderHostEnvCustom() {
  const list = $("#host-env-custom-list");
  if (!list) return;
  list.innerHTML = "";
  const entries = Object.entries(state.hostEnvCustom || {});
  if (!entries.length) {
    list.innerHTML = `<p class="muted small-text" style="margin:0">No custom environment variables saved yet.</p>`;
    return;
  }
  for (const [key, val] of entries) {
    const row = document.createElement("div");
    row.className = "mcp-item";
    row.innerHTML = `
      <div class="mcp-item-info">
        <div style="min-width:0">
          <div class="mono" style="font-weight:500;font-size:12.5px">${escapeHtml(key)}</div>
          <div class="mcp-item-cmd" title="${escapeHtml(val)}">${escapeHtml(val)}</div>
        </div>
      </div>
      <button type="button" class="icon-btn" title="Remove variable" aria-label="Remove">✕</button>
    `;
    row.querySelector("button").addEventListener("click", () => {
      delete state.hostEnvCustom[key];
      if (!state.hostEnvDeletedKeys.includes(key)) {
        state.hostEnvDeletedKeys.push(key);
      }
      renderHostEnvCustom();
    });
    list.appendChild(row);
  }
}

async function applyHostEnv({ restartOllama = false } = {}) {
  const statusEl = $("#host-env-status");
  const envPayload = {
    OLLAMA_CONTEXT_LENGTH: $("#env-ollama-context").value.trim(),
    OLLAMA_KV_CACHE_TYPE: $("#env-ollama-kv-cache").value.trim(),
    OLLAMA_FLASH_ATTENTION: $("#env-ollama-flash").value.trim(),
    OLLAMA_KEEP_ALIVE: $("#env-ollama-keep-alive").value.trim(),
    OLLAMA_NUM_PARALLEL: $("#env-ollama-parallel").value.trim(),
    OLLAMA_HOST: $("#env-ollama-host").value.trim(),
    ...state.hostEnvCustom,
  };
  for (const delKey of state.hostEnvDeletedKeys) {
    if (!(delKey in envPayload)) {
      envPayload[delKey] = "";
    }
  }
  const persistOs = $("#host-env-persist-os").checked;
  if (statusEl) {
    statusEl.textContent = restartOllama ? "Applying env & restarting Ollama…" : "Applying env…";
  }
  try {
    const res = await apiFetch("/api/host/env", {
      method: "PUT",
      body: JSON.stringify({
        env: envPayload,
        persist_os: persistOs,
        restart_ollama: restartOllama,
      }),
    });
    state.hostEnvDeletedKeys = [];
    state.hostEnvCustom = { ...(res.custom || {}) };
    renderHostEnvCustom();

    const parts = ["Environment updated"];
    if (res.ollama_restart) {
      parts.push(res.ollama_restart.message || (res.ollama_restart.ok ? "Ollama restarted" : "Ollama restart failed"));
    }
    if (res.warnings && res.warnings.length) {
      parts.push(`Warnings: ${res.warnings.join("; ")}`);
    }
    const summary = parts.join(" · ");
    if (statusEl) statusEl.textContent = summary;
    showToast(summary);

    if (restartOllama) {
      const baseUrl = $("#profile-base-url").value.trim();
      if (baseUrl) {
        apiFetch(`/api/models/runtime?base_url=${encodeURIComponent(baseUrl)}`)
          .then((rt) => {
            if (rt && rt.supported) renderOllamaRuntimeStatus(rt.loaded);
          })
          .catch(() => {});
      }
    }
  } catch (err) {
    if (statusEl) statusEl.textContent = `Error: ${err.message}`;
    showToast(err.message);
  }
}

/* ---------- Remote Update & Reboot ---------- */

async function triggerUpdateAndReboot() {
  if (state.rebootInProgress) return;
  if (
    !confirm(
      "Pull the latest updates from GitHub and restart Antigravity Studio? Any active agent stream will be interrupted."
    )
  ) {
    return;
  }

  state.rebootInProgress = true;
  $("#settings-modal").classList.add("hidden");
  $("#reboot-overlay").classList.remove("hidden");
  $("#reboot-actions").classList.add("hidden");
  $("#reboot-message").textContent =
    "Pulling latest changes from GitHub and restarting Antigravity Studio…";
  $("#reboot-meta").textContent = "Elapsed: 0s";

  const oldBootId = state.health?.boot_id || "";
  const startedAt = Date.now();
  let sawDown = false;

  const elapsedTimer = setInterval(() => {
    const sec = Math.floor((Date.now() - startedAt) / 1000);
    $("#reboot-meta").textContent = `Elapsed: ${sec}s`;
    if (sec >= 20) {
      $("#reboot-actions").classList.remove("hidden");
    }
  }, 1000);

  try {
    await apiFetch("/api/server/reboot", { method: "POST" });
  } catch (err) {
    clearInterval(elapsedTimer);
    state.rebootInProgress = false;
    $("#reboot-overlay").classList.add("hidden");
    showToast(`Reboot failed: ${err.message}`);
    return;
  }

  const pollHealth = async () => {
    try {
      const resp = await fetch(`/api/health?_=${Date.now()}`, { cache: "no-store" });
      if (!resp.ok) {
        sawDown = true;
        return;
      }
      const data = await resp.json();
      if (data.status === "ok" && ((oldBootId && data.boot_id && data.boot_id !== oldBootId) || sawDown)) {
        clearInterval(elapsedTimer);
        clearInterval(pollTimer);
        $("#reboot-message").textContent = "Server is back online! Reloading workspace…";
        setTimeout(() => location.reload(), 400);
      }
    } catch {
      sawDown = true;
    }
  };

  const pollTimer = setInterval(pollHealth, 1500);
}

/* ---------- Host Terminal ---------- */

function _sanitizeTerminalChunk(raw) {
  let chunk = state.termEscCarry + String(raw || "");
  state.termEscCarry = "";

  // Hold back any incomplete trailing ANSI escape sequence across WebSocket chunks
  const incomplete = chunk.match(/\x1b(?:\[[0-?]*[ -/]*|\][^\x07\x1b]*\x1b?|[PX^_][^\x1b]*\x1b?)?$/);
  if (incomplete) {
    state.termEscCarry = incomplete[0];
    chunk = chunk.slice(0, -incomplete[0].length);
  }

  // Normalize CRLF first, then translate line-rewrite CSI codes and strip all other ANSI escapes
  return chunk
    .replace(/\r\n/g, "\n")
    .replace(/\x1b\][\s\S]*?(?:\x07|\x1b\\)/g, "")
    .replace(/\x1b[PX^_][\s\S]*?\x1b\\/g, "")
    .replace(/\x1b\[(?:1?G|2K)/g, "\r")
    .replace(/\x1b\[0?K/g, "\x01")
    .replace(/\x1b\[[0-?]*[ -/]*[@-~]/g, "")
    .replace(/\x1b[@-Z\\-_]/g, "")
    .replace(/[\x00\x07]/g, "");
}

function appendTerminalOutput(text, { raw = false } = {}) {
  const out = $("#terminal-output");
  if (!out) return;

  const cleaned = raw ? String(text || "") : _sanitizeTerminalChunk(text);
  if (!cleaned) return;

  let buf = out.textContent;
  let pendingCR = state.termPendingCR;

  const clearCurrentLine = () => {
    const lastNl = buf.lastIndexOf("\n");
    buf = lastNl === -1 ? "" : buf.slice(0, lastNl + 1);
  };

  let segmentStart = 0;
  const flushSegment = (end) => {
    if (end <= segmentStart) return;
    if (pendingCR) {
      clearCurrentLine();
      pendingCR = false;
    }
    buf += cleaned.slice(segmentStart, end);
  };

  for (let i = 0; i < cleaned.length; i++) {
    const ch = cleaned[i];
    if (ch === "\r") {
      flushSegment(i);
      pendingCR = true;
      segmentStart = i + 1;
    } else if (ch === "\n") {
      flushSegment(i);
      pendingCR = false;
      buf += "\n";
      segmentStart = i + 1;
    } else if (ch === "\x01") {
      // Clear-to-EOL after CR/cursor-to-col-1 wipes an active spinner line
      flushSegment(i);
      if (pendingCR) {
        clearCurrentLine();
      }
      segmentStart = i + 1;
    } else if (ch === "\b") {
      flushSegment(i);
      if (buf.length > 0 && buf[buf.length - 1] !== "\n") {
        buf = buf.slice(0, -1);
      }
      segmentStart = i + 1;
    }
  }
  flushSegment(cleaned.length);

  state.termPendingCR = pendingCR;
  out.textContent = buf.length > 120000 ? buf.slice(-100000) : buf;
  out.scrollTop = out.scrollHeight;
}

function setTerminalRunning(running) {
  state.termRunning = running;
  $("#btn-term-kill").classList.toggle("hidden", !running);
  $("#btn-term-run").classList.toggle("hidden", running);
}

function ensureTerminalConnected() {
  if (state.termWs && (state.termWs.readyState === WebSocket.OPEN || state.termWs.readyState === WebSocket.CONNECTING)) {
    return;
  }
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const params = new URLSearchParams();
  if (state.token) params.set("token", state.token);
  if (state.activeProjectId) params.set("project_id", state.activeProjectId);
  const qs = params.toString() ? `?${params.toString()}` : "";
  const ws = new WebSocket(`${proto}://${location.host}/ws/terminal${qs}`);
  state.termWs = ws;

  ws.onmessage = (event) => {
    const msg = JSON.parse(event.data);
    if (msg.type === "ready") {
      state.termCwd = msg.cwd || "";
      $("#terminal-cwd").textContent = state.termCwd || "~";
      $("#terminal-cwd").title = state.termCwd || "";
      if (!$("#terminal-output").textContent) {
        appendTerminalOutput(
          `Connected to ${msg.hostname || "host"} (${msg.platform || "OS"}) — ${state.termCwd}\n`,
          { raw: true }
        );
      }
    } else if (msg.type === "cwd") {
      state.termCwd = msg.cwd || "";
      $("#terminal-cwd").textContent = state.termCwd || "~";
      $("#terminal-cwd").title = state.termCwd || "";
    } else if (msg.type === "started") {
      state.termEscCarry = "";
      state.termPendingCR = false;
      setTerminalRunning(true);
    } else if (msg.type === "output") {
      appendTerminalOutput(msg.data || "");
    } else if (msg.type === "done") {
      state.termEscCarry = "";
      state.termPendingCR = false;
      setTerminalRunning(false);
      if (msg.cwd) {
        state.termCwd = msg.cwd;
        $("#terminal-cwd").textContent = state.termCwd;
        $("#terminal-cwd").title = state.termCwd;
      }
      if (typeof msg.exit_code === "number" && msg.exit_code !== 0) {
        appendTerminalOutput(`[exit ${msg.exit_code}]\n`, { raw: true });
      }
    }
  };

  ws.onclose = () => {
    setTerminalRunning(false);
    if (state.termWs === ws) {
      state.termWs = null;
    }
  };
}

function runTerminalCommand(rawCmd) {
  const cmd = String(rawCmd || "").trim();
  if (!cmd) return;
  if (!state.termWs || state.termWs.readyState !== WebSocket.OPEN) {
    ensureTerminalConnected();
    showToast("Connecting terminal… try again in a moment.");
    return;
  }
  if (state.termRunning) {
    showToast("A command is already running — click Stop first.");
    return;
  }
  if (state.termHistory[state.termHistory.length - 1] !== cmd) {
    state.termHistory.push(cmd);
    if (state.termHistory.length > 60) state.termHistory.shift();
  }
  state.termHistoryIdx = state.termHistory.length;
  appendTerminalOutput(`\n$ ${cmd}\n`, { raw: true });
  state.termWs.send(JSON.stringify({ type: "run", command: cmd }));
}

/* ---------- Event Wiring ---------- */

function bindEvents() {
  // PIN login
  $("#pin-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("#pin-error").classList.add("hidden");
    try {
      const res = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pin: $("#pin-input").value }),
      });
      if (!res.ok) throw new Error("Incorrect PIN");
      const data = await res.json();
      state.token = data.token;
      localStorage.setItem("ag_studio_token", state.token);
      $("#pin-overlay").classList.add("hidden");
      await loadAllData();
    } catch (err) {
      $("#pin-error").textContent = err.message;
      $("#pin-error").classList.remove("hidden");
    }
  });

  // Smart chat auto-scroll & Jump to Latest button
  const messagesScroll = $("#messages-scroll");
  if (messagesScroll) {
    const cancelSmoothJump = () => {
      state.scrollingToBottom = false;
    };
    messagesScroll.addEventListener("wheel", cancelSmoothJump, { passive: true });
    messagesScroll.addEventListener("touchstart", cancelSmoothJump, { passive: true });
    messagesScroll.addEventListener("pointerdown", cancelSmoothJump, { passive: true });
    messagesScroll.addEventListener(
      "scroll",
      () => {
        const nearBottom = isScrollerNearBottom(messagesScroll);
        if (state.scrollingToBottom) {
          if (nearBottom) {
            state.scrollingToBottom = false;
            state.autoScroll = true;
          }
        } else {
          state.autoScroll = nearBottom;
        }
        updateScrollBottomButton();
      },
      { passive: true }
    );
  }
  const scrollBottomBtn = $("#btn-scroll-bottom");
  if (scrollBottomBtn) {
    scrollBottomBtn.addEventListener("click", () => {
      state.autoScroll = true;
      scrollMessagesToBottom({ smooth: true });
    });
  }

  // Theme, Notifications & Inspector toggles
  $("#btn-notifications").addEventListener("click", requestOrTestNotifications);
  $("#btn-test-notification").addEventListener("click", requestOrTestNotifications);
  $("#btn-continue-turn")?.addEventListener("click", () => {
    if (state.isStreaming) return;
    $("#prompt-input").value =
      "Continue from where you paused. Verify what is already written on disk first, then proceed with the next focused step.";
    hideActivityBar();
    sendPrompt();
  });
  $("#btn-retry-turn").addEventListener("click", () => {
    if (!state.lastFailedPrompt || state.isStreaming) return;
    $("#prompt-input").value = state.lastFailedPrompt;
    hideActivityBar();
    sendPrompt();
  });
  $("#btn-reset-runtime").addEventListener("click", () => {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify({ type: "reset_runtime" }));
    }
  });
  $("#btn-toggle-theme").addEventListener("click", () =>
    applyTheme(state.theme === "dark" ? "light" : "dark")
  );
  $("#btn-toggle-inspector").addEventListener("click", () =>
    $("#app-shell").classList.toggle("inspector-collapsed")
  );

  // Mobile nav
  $$(".mobile-nav-btn").forEach((btn) =>
    btn.addEventListener("click", () => setMobileView(btn.dataset.mobileView))
  );

  // Inspector tabs
  $$("[data-inspector-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.dataset.inspectorTab;
      $$("[data-inspector-tab]").forEach((b) => {
        const active = b.dataset.inspectorTab === tab;
        b.classList.toggle("active", active);
        b.setAttribute("aria-selected", String(active));
      });
      $("#inspector-files-view").classList.toggle("hidden", tab !== "files");
      $("#inspector-tasks-view")?.classList.toggle("hidden", tab !== "tasks");
      $("#inspector-review-view").classList.toggle("hidden", tab !== "review");
      $("#inspector-git-view").classList.toggle("hidden", tab !== "git");
      $("#inspector-terminal-view").classList.toggle("hidden", tab !== "terminal");
      if (tab === "tasks") refreshBlueprintView();
      if (tab === "review") refreshReviewView();
      if (tab === "git") refreshGitView();
      if (tab === "terminal") {
        ensureTerminalConnected();
        $("#terminal-input").focus();
      }
    });
  });

  $("#btn-refresh-inspector").addEventListener("click", () => {
    refreshFileTree();
    refreshBlueprintView();
    refreshReviewView();
    refreshGitView();
    showToast("Workspace refreshed");
  });

  $("#btn-setup-job-dismiss")?.addEventListener("click", () => {
    $("#setup-job-banner")?.classList.add("hidden");
  });

  // Blueprint / Tasks tab controls
  $("#btn-bp-scaffold")?.addEventListener("click", runArchitectScaffold);
  $("#btn-bp-copy-prompt")?.addEventListener("click", copyArchitectPrompt);
  $("#btn-bp-escalate")?.addEventListener("click", escalateBlueprintTask);
  $("#btn-bp-job-dismiss")?.addEventListener("click", () => {
    $("#bp-job-banner")?.classList.add("hidden");
  });

  // Review tab controls
  $$("[data-review-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.reviewFilter = btn.dataset.reviewFilter || "all";
      $$("[data-review-filter]").forEach((b) =>
        b.classList.toggle("active", b.dataset.reviewFilter === state.reviewFilter)
      );
      renderReviewList();
    });
  });

  $("#btn-review-back")?.addEventListener("click", closeReviewDiff);

  $("#btn-review-open-editor")?.addEventListener("click", async () => {
    if (!state.reviewOpenPath) return;
    const pathToOpen = state.reviewOpenPath;
    // Switch to Files tab and open file
    $('[data-inspector-tab="files"]')?.click();
    await openFileInViewer(pathToOpen);
  });

  $("#btn-review-ask-agent")?.addEventListener("click", () => {
    if (!state.reviewOpenPath) return;
    const input = $("#prompt-input");
    const prefix = input.value && !input.value.endsWith(" ") ? " " : "";
    input.value += `${prefix}@${state.reviewOpenPath} `;
    input.focus();
    if (window.innerWidth <= 960) setMobileView("chat");
  });

  $("#btn-review-revert")?.addEventListener("click", async () => {
    if (!state.reviewOpenPath || !state.activeProjectId) return;
    const targetPath = state.reviewOpenPath;
    if (!confirm(`Revert all uncommitted changes to "${targetPath}"? This cannot be undone.`)) return;
    try {
      await apiFetch(`/api/projects/${state.activeProjectId}/review/revert`, {
        method: "POST",
        body: JSON.stringify({ path: targetPath }),
      });
      closeReviewDiff();
      await Promise.all([refreshReviewView(), refreshGitView(), refreshFileTree()]);
      showToast(`Reverted ${targetPath}`);
    } catch (err) {
      showToast(`Revert failed: ${err.message}`);
    }
  });

  $("#btn-local-review")?.addEventListener("click", () => {
    runLocalReview();
  });

  $("#btn-cloud-review")?.addEventListener("click", () => {
    runCloudReview();
  });

  $("#btn-review-local-file")?.addEventListener("click", () => {
    if (!state.reviewOpenPath) return;
    runLocalReview({ filePath: state.reviewOpenPath });
  });

  $("#btn-review-cloud-file")?.addEventListener("click", () => {
    if (!state.reviewOpenPath) return;
    runCloudReview({ filePath: state.reviewOpenPath });
  });

  $("#btn-cloud-save-lesson")?.addEventListener("click", () => {
    saveCloudReviewLessonToMemory();
  });

  $("#btn-cloud-send-fixes")?.addEventListener("click", () => {
    sendCloudReviewFixesToLocalAgent();
  });

  $("#btn-cloud-review-dismiss")?.addEventListener("click", () => {
    $("#cloud-review-card")?.classList.add("hidden");
  });

  $$(".cr-preset-btn").forEach((btn) =>
    btn.addEventListener("click", () => {
      const url = btn.dataset.url || "";
      const model = btn.dataset.model || "";
      if ($("#cr-openai-base-url")) $("#cr-openai-base-url").value = url;
      if ($("#cr-openai-model")) $("#cr-openai-model").value = model;
      showToast(`Applied ${btn.textContent.trim()} preset`);
    })
  );

  // File viewer actions
  $("#btn-back-to-tree").addEventListener("click", () => {
    $("#file-viewer").classList.add("hidden");
    $("#file-tree").classList.remove("hidden");
  });

  $("#file-editor").addEventListener("input", () => {
    const dirty = $("#file-editor").value !== state.openFileOriginal;
    $("#btn-save-file").classList.toggle("hidden", !dirty);
  });

  $("#btn-save-file").addEventListener("click", async () => {
    if (!state.openFilePath || !state.activeProjectId) return;
    try {
      const content = $("#file-editor").value;
      await apiFetch(`/api/projects/${state.activeProjectId}/file`, {
        method: "PUT",
        body: JSON.stringify({ path: state.openFilePath, content }),
      });
      state.openFileOriginal = content;
      $("#btn-save-file").classList.add("hidden");
      showToast(`Saved ${state.openFilePath}`);
      refreshGitView();
      refreshReviewView();
    } catch (err) {
      showToast(err.message);
    }
  });

  $("#btn-mention-file").addEventListener("click", () => {
    if (!state.openFilePath) return;
    const input = $("#prompt-input");
    const prefix = input.value && !input.value.endsWith(" ") ? " " : "";
    input.value += `${prefix}@${state.openFilePath} `;
    input.focus();
    if (window.innerWidth <= 960) setMobileView("chat");
  });

  // Composer
  const promptInput = $("#prompt-input");
  promptInput.addEventListener("input", () => {
    promptInput.style.height = "auto";
    promptInput.style.height = `${Math.min(promptInput.scrollHeight, 180)}px`;
  });
  promptInput.addEventListener("keydown", (e) => {
    if (e.key !== "Enter") return;
    const mode = state.settings?.send_shortcut || "shift_enter";
    const shouldSend =
      (mode === "enter" && !e.shiftKey) ||
      (mode === "shift_enter" && e.shiftKey) ||
      (mode === "ctrl_enter" && (e.ctrlKey || e.metaKey));
    if (shouldSend) {
      e.preventDefault();
      sendPrompt();
    }
  });
  $("#composer-form").addEventListener("submit", (e) => {
    e.preventDefault();
    sendPrompt();
  });
  $("#btn-stop").addEventListener("click", () => {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify({ type: "cancel" }));
    }
  });
  $$("[data-delivery-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      setDeliveryMode(btn.dataset.deliveryMode);
      const label =
        state.deliveryMode === "steer"
          ? "Steer mode: messages sent while running will immediately pivot the agent"
          : "Queue mode: messages sent while running will queue up and run next";
      showToast(label);
    });
  });
  setDeliveryMode(state.deliveryMode);

  // Multimodal upload
  $("#file-upload-input").addEventListener("change", async (e) => {
    const files = Array.from(e.target.files || []);
    for (const file of files) {
      const fd = new FormData();
      fd.append("file", file);
      try {
        const uploaded = await apiFetch("/api/upload", { method: "POST", body: fd });
        state.pendingAttachments.push(uploaded);
        renderComposerChips();
      } catch (err) {
        showToast(`Upload failed: ${err.message}`);
      }
    }
    e.target.value = "";
  });

  // New Session
  $("#btn-new-session").addEventListener("click", async () => {
    if (!state.activeProjectId) return;
    const created = await apiFetch(`/api/projects/${state.activeProjectId}/sessions`, {
      method: "POST",
      body: JSON.stringify({ title: "New Session" }),
    });
    state.sessions.unshift(created);
    await selectSession(created.id);
    if (window.innerWidth <= 960) setMobileView("chat");
  });

  // Memory Hub (Project, Global, Cross-Project) & One-Tap Handoff
  $("#btn-project-memory").addEventListener("click", () => openMemoryModal("project"));
  $("#btn-handoff-session").addEventListener("click", handoffToNewSession);
  $("#btn-handoff-turn").addEventListener("click", handoffToNewSession);
  $$("[data-memory-tab]").forEach((btn) =>
    btn.addEventListener("click", () => switchMemoryTab(btn.dataset.memoryTab))
  );
  $("#memory-textarea").addEventListener("input", updateMemoryCharCount);
  $("#global-memory-textarea")?.addEventListener("input", updateMemoryCharCount);
  $("#btn-memory-save").addEventListener("click", async () => {
    try {
      await Promise.all([
        saveProjectMemory($("#memory-textarea").value),
        saveGlobalMemory(
          $("#global-memory-textarea").value,
          $("#memory-cross-project-toggle").checked
        ),
      ]);
      $("#memory-modal").classList.add("hidden");
      showToast("Memories saved");
    } catch (err) {
      showToast(`Failed to save memory: ${err.message}`);
    }
  });
  $("#btn-memory-clear").addEventListener("click", async () => {
    if (state.memoryTab === "global") {
      if (!confirm("Clear your Global / General Memory across all projects?")) return;
      try {
        $("#global-memory-textarea").value = "";
        updateMemoryCharCount();
        await saveGlobalMemory("", undefined);
        showToast("Global Memory cleared");
      } catch (err) {
        showToast(`Failed to clear memory: ${err.message}`);
      }
      return;
    }
    if (!confirm("Clear saved Project Memory for this project?")) return;
    try {
      $("#memory-textarea").value = "";
      updateMemoryCharCount();
      await saveProjectMemory("");
      showToast("Project Memory cleared");
    } catch (err) {
      showToast(`Failed to clear memory: ${err.message}`);
    }
  });
  $("#btn-memory-handoff").addEventListener("click", handoffToNewSession);

  // Add Project modal
  $("#btn-add-project").addEventListener("click", () => {
    $("#project-form-error").classList.add("hidden");
    $("#project-path-input").value = "";
    $("#project-name-input").value = "";
    const cl = state.settings?.common_libraries || {};
    const pyCount = (cl.python_packages || []).length;
    const nodeCount = (cl.node_packages || []).length;
    const cmdCount = (cl.custom_setup_commands || []).length;
    const total = pyCount + nodeCount + cmdCount;
    const cb = $("#project-install-libraries");
    const lbl = $("#project-install-libraries-label");
    if (cb && lbl) {
      cb.checked = Boolean(cl.auto_install_on_new_project !== false && total > 0);
      lbl.textContent =
        total > 0
          ? `Auto-install configured common libraries (${[
              pyCount ? `${pyCount} pip` : "",
              nodeCount ? `${nodeCount} npm` : "",
              cmdCount ? `${cmdCount} cmd` : "",
            ]
              .filter(Boolean)
              .join(", ")})`
          : "Auto-install common libraries (configure packages in Settings first)";
    }
    $("#project-modal").classList.remove("hidden");
    $("#project-path-input").focus();
  });

  $("#project-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("#project-form-error").classList.add("hidden");
    try {
      const proj = await apiFetch("/api/projects", {
        method: "POST",
        body: JSON.stringify({
          path: $("#project-path-input").value.trim(),
          name: $("#project-name-input").value.trim() || null,
          create_if_missing: $("#project-create-missing").checked,
          install_common_libraries: $("#project-install-libraries")?.checked ?? false,
        }),
      });
      $("#project-modal").classList.add("hidden");
      state.projects = await apiFetch("/api/projects");
      await selectProject(proj.id);
      if (proj.setup_job && proj.setup_job.status === "running") {
        renderSetupJobBanner(proj.setup_job);
        checkProjectSetupStatus(proj.id);
        showToast(`Opened ${proj.name} — installing common libraries…`);
      } else {
        showToast(`Opened ${proj.name}`);
      }
    } catch (err) {
      $("#project-form-error").textContent = err.message;
      $("#project-form-error").classList.remove("hidden");
    }
  });

  // Settings modal
  $("#btn-open-settings").addEventListener("click", openSettingsModal);
  $("#active-model-btn").addEventListener("click", openSettingsModal);
  $("#btn-open-connect").addEventListener("click", openConnectModal);

  $("#profile-select").addEventListener("change", (e) => {
    populateProfileFields(e.target.value);
  });
  $("#profile-provider").addEventListener("change", (e) => {
    toggleProviderFields(e.target.value);
    syncCurrentProfileEdits();
  });
  [
    "#profile-display-name",
    "#profile-base-url",
    "#profile-model-name",
    "#profile-litert-path",
    "#profile-litert-backend",
  ].forEach((sel) => $(sel)?.addEventListener("input", syncCurrentProfileEdits));

  $("#btn-add-profile")?.addEventListener("click", () => {
    if (!state.settings) return;
    syncCurrentProfileEdits();
    const cur = state.settings.profiles.find((p) => p.id === $("#profile-select").value);
    const newId = `custom-${Date.now().toString(36)}`;
    const newProf = {
      id: newId,
      name: "2nd Local Model (Reviewer)",
      provider: "openai",
      base_url: cur?.base_url || "http://localhost:11434/v1",
      model: "qwen2.5-coder:7b",
      model_path: "",
      litert_backend: "gpu",
      notes: "Dedicated local reviewer profile.",
    };
    state.settings.profiles.push(newProf);
    rebuildProfileSelect(newId);
    populateProfileFields(newId);
    renderAgentRolesEditor();
    $("#profile-display-name")?.focus();
    showToast("Created new profile — pick its model, then pin it to Reviewer below & Save!");
  });

  $("#btn-delete-profile")?.addEventListener("click", () => {
    if (!state.settings || state.settings.profiles.length <= 1) {
      showToast("You need at least one model profile.");
      return;
    }
    const id = $("#profile-select").value;
    const prof = state.settings.profiles.find((p) => p.id === id);
    if (!prof || !confirm(`Delete model profile "${prof.name}"?`)) return;
    state.settings.profiles = state.settings.profiles.filter((p) => p.id !== id);
    const fallbackId = state.settings.profiles[0].id;
    rebuildProfileSelect(fallbackId);
    populateProfileFields(fallbackId);
    renderAgentRolesEditor();
    showToast(`Deleted "${prof.name}" — click Save Settings to apply`);
  });

  $("#btn-discover-models").addEventListener("click", async () => {
    syncCurrentProfileEdits();
    const baseUrl = $("#profile-base-url").value.trim();
    if (!baseUrl) return;
    $("#discover-status").textContent = "Checking endpoint…";
    try {
      const res = await apiFetch(`/api/models/discover?base_url=${encodeURIComponent(baseUrl)}`);
      const chips = $("#discovered-models");
      chips.innerHTML = "";
      if (res.reachable && res.models.length) {
        $("#discover-status").textContent = `Connected — ${res.models.length} model(s) found (click to select):`;
        chips.classList.remove("hidden");
        for (const modelId of res.models) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "model-chip";
          btn.textContent = modelId;
          btn.addEventListener("click", () => {
            $("#profile-model-name").value = modelId;
            syncCurrentProfileEdits();
            showToast(`Selected ${modelId}`);
          });
          chips.appendChild(btn);
        }
      } else if (res.reachable) {
        $("#discover-status").textContent = "Server reachable, but no models reported yet.";
        chips.classList.add("hidden");
      } else {
        $("#discover-status").textContent = `Not reachable: ${res.error || "check server URL"}`;
        chips.classList.add("hidden");
      }
      renderOllamaRuntimeStatus(res.ollama_loaded || []);
    } catch (err) {
      $("#discover-status").textContent = err.message;
      renderOllamaRuntimeStatus([]);
    }
  });

  $("#btn-add-mcp").addEventListener("click", () => {
    const name = $("#mcp-new-name").value.trim();
    const command = $("#mcp-new-command").value.trim();
    const argsRaw = $("#mcp-new-args").value.trim();
    const envRaw = $("#mcp-new-env").value.trim();
    if (!name || !command) {
      showToast("Enter both an MCP server name and command.");
      return;
    }
    const args = argsRaw ? argsRaw.split(/\s+/) : [];
    const env = {};
    if (envRaw) {
      for (const pair of envRaw.split(/\s+/)) {
        const eq = pair.indexOf("=");
        if (eq > 0) {
          env[pair.slice(0, eq)] = pair.slice(eq + 1);
        }
      }
    }
    if (!Array.isArray(state.settings.mcp_servers)) {
      state.settings.mcp_servers = [];
    }
    state.settings.mcp_servers.push({
      id: `mcp-${Date.now()}`,
      name,
      enabled: true,
      command,
      args,
      env,
    });
    $("#mcp-new-name").value = "";
    $("#mcp-new-command").value = "";
    $("#mcp-new-args").value = "";
    $("#mcp-new-env").value = "";
    renderMcpServers();
  });

  // System Prompt Presets
  $("#system-prompt-preset")?.addEventListener("change", (e) => {
    const key = e.target.value;
    if (key && SYSTEM_PROMPT_PRESETS[key]) {
      $("#setting-system-instructions").value = SYSTEM_PROMPT_PRESETS[key];
      showToast(`Loaded "${key}" system prompt preset`);
    }
    e.target.value = "";
  });

  // Model Generation Parameter Presets & Sliders
  $$(".param-preset-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const preset = MODEL_PARAM_PRESETS[btn.dataset.paramPreset];
      if (!preset) return;
      populateModelParamFields(preset);
      showToast(`Applied "${btn.textContent.trim()}" parameters`);
    });
  });

  $("#param-temperature-range")?.addEventListener("input", (e) => {
    $("#param-temperature").value = e.target.value;
    if ($("#param-temperature-val")) $("#param-temperature-val").textContent = e.target.value;
  });
  $("#param-temperature")?.addEventListener("input", (e) => {
    const v = e.target.value.trim();
    if ($("#param-temperature-val")) $("#param-temperature-val").textContent = v || "default";
    if (v !== "" && Number.isFinite(Number(v))) {
      $("#param-temperature-range").value = v;
    }
  });
  $("#param-top-p-range")?.addEventListener("input", (e) => {
    $("#param-top-p").value = e.target.value;
  });
  $("#param-top-p")?.addEventListener("input", (e) => {
    const v = e.target.value.trim();
    if (v !== "" && Number.isFinite(Number(v))) {
      $("#param-top-p-range").value = v;
    }
  });

  // Ollama Modelfile Builder
  $("#btn-generate-modelfile")?.addEventListener("click", async () => {
    syncCurrentProfileEdits();
    const statusEl = $("#modelfile-status");
    if (statusEl) statusEl.textContent = "Generating Modelfile…";
    try {
      const res = await apiFetch("/api/ollama/modelfile/preview", {
        method: "POST",
        body: JSON.stringify({
          base_model: $("#profile-model-name").value.trim() || undefined,
          system_instructions: $("#setting-system-instructions").value,
          global_memory: $("#setting-global-memory").value,
          model_params: collectModelParamFields(),
        }),
      });
      $("#setting-custom-modelfile").value = res.modelfile || "";
      if (statusEl) statusEl.textContent = `Generated from ${res.base_model}`;
    } catch (err) {
      if (statusEl) statusEl.textContent = `Error: ${err.message}`;
    }
  });

  $("#btn-copy-modelfile")?.addEventListener("click", () => {
    const txt = $("#setting-custom-modelfile").value;
    if (!txt.trim()) {
      showToast("Generate or enter a Modelfile first.");
      return;
    }
    navigator.clipboard.writeText(txt).then(() => showToast("Modelfile copied"));
  });

  $("#btn-build-modelfile")?.addEventListener("click", async () => {
    syncCurrentProfileEdits();
    const modelName = $("#modelfile-model-name").value.trim();
    const modelfile = $("#setting-custom-modelfile").value.trim();
    const activate = $("#modelfile-activate-after")?.checked !== false;
    const statusEl = $("#modelfile-status");
    if (!modelName) {
      showToast("Enter a custom model name (e.g. gemma4-studio:custom).");
      return;
    }
    if (!modelfile) {
      showToast("Generate or enter a Modelfile first.");
      return;
    }
    if (statusEl) statusEl.textContent = `Building ${modelName} in Ollama…`;
    try {
      const res = await apiFetch("/api/ollama/modelfile/create", {
        method: "POST",
        body: JSON.stringify({
          model_name: modelName,
          modelfile,
          base_url: $("#profile-base-url").value.trim() || undefined,
          activate_profile: activate,
        }),
      });
      if (activate) {
        $("#profile-model-name").value = modelName;
        syncCurrentProfileEdits();
        if (res.cleared_proxy_params) {
          populateModelParamFields({});
          if (state.settings) {
            state.settings.model_params = {};
          }
        }
        try {
          state.health = await fetch("/api/health").then((r) => r.json());
          updateHeaderBadges();
        } catch (_e) {
          // ignore transient health refresh error
        }
      }
      if (statusEl) statusEl.textContent = res.message || `Built ${modelName}`;
      showToast(res.message || `Built ${modelName}`);
    } catch (err) {
      if (statusEl) statusEl.textContent = `Build failed: ${err.message}`;
      showToast(`Build failed: ${err.message}`);
    }
  });

  // Common Libraries UI
  $("#btn-add-python-lib")?.addEventListener("click", () => {
    const input = $("#lib-python-input");
    addPackagesToDraft("python", input.value);
    input.value = "";
  });
  $("#lib-python-input")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      addPackagesToDraft("python", e.target.value);
      e.target.value = "";
    }
  });
  $$(".quick-py-lib").forEach((btn) =>
    btn.addEventListener("click", () => addPackagesToDraft("python", btn.dataset.pkg))
  );

  $("#btn-add-node-lib")?.addEventListener("click", () => {
    const input = $("#lib-node-input");
    addPackagesToDraft("node", input.value);
    input.value = "";
  });
  $("#lib-node-input")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      addPackagesToDraft("node", e.target.value);
      e.target.value = "";
    }
  });
  $$(".quick-node-lib").forEach((btn) =>
    btn.addEventListener("click", () => addPackagesToDraft("node", btn.dataset.pkg))
  );

  $("#btn-run-setup-now")?.addEventListener("click", async () => {
    if (!state.activeProjectId) {
      showToast("Open a project first.");
      return;
    }
    const statusEl = $("#lib-setup-status");
    const commonLibs = collectCommonLibrariesDraft();
    if (
      !commonLibs.python_packages.length &&
      !commonLibs.node_packages.length &&
      !commonLibs.custom_setup_commands.length
    ) {
      showToast("Add at least one package or setup command first.");
      return;
    }
    if (statusEl) statusEl.textContent = "Saving & starting installation…";
    try {
      const updated = await apiFetch("/api/settings", {
        method: "PUT",
        body: JSON.stringify({ common_libraries: commonLibs }),
      });
      state.settings = updated;
      const job = await apiFetch(`/api/projects/${state.activeProjectId}/setup-libraries`, {
        method: "POST",
      });
      renderSetupJobBanner(job);
      checkProjectSetupStatus(state.activeProjectId);
      if (statusEl) statusEl.textContent = "Installation started (see Inspector banner)";
      showToast("Installing common libraries in active project…");
    } catch (err) {
      if (statusEl) statusEl.textContent = `Error: ${err.message}`;
      showToast(err.message);
    }
  });

  // Multi-Agent Composer Pipeline selector & Custom Role creation
  $("#composer-pipeline-select")?.addEventListener("change", (e) => {
    state.selectedPipelineId = e.target.value || "";
    localStorage.setItem("ag_selected_pipeline", state.selectedPipelineId);
    renderComposerAgentBar();
  });

  $("#btn-add-agent-role")?.addEventListener("click", () => {
    const name = ($("#role-new-name")?.value || "").trim();
    const icon = ($("#role-new-icon")?.value || "🤖").trim() || "🤖";
    const promptText = ($("#role-new-prompt")?.value || "").trim();
    const tempRaw = ($("#role-new-temp")?.value || "").trim();
    const readOnly = Boolean($("#role-new-readonly")?.checked);
    if (!name || !promptText) {
      showToast("Enter both a Role Name and System Prompt.");
      return;
    }
    const slug =
      name
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "-")
        .replace(/^-|-$/g, "") || `role-${Date.now()}`;
    const uniqueId = state.agentRolesDraft.some((r) => r.id === slug)
      ? `${slug}-${Date.now().toString(36).slice(-4)}`
      : slug;
    state.agentRolesDraft.push({
      id: uniqueId,
      name,
      icon,
      description: promptText.slice(0, 90),
      system_prompt: promptText,
      model_profile_id: "",
      temperature: tempRaw === "" ? null : Number(tempRaw),
      read_only: readOnly,
      enabled: true,
      builtin: false,
    });
    $("#role-new-name").value = "";
    $("#role-new-icon").value = "🤖";
    $("#role-new-temp").value = "";
    $("#role-new-prompt").value = "";
    $("#role-new-readonly").checked = false;
    renderAgentRolesEditor();
    showToast(`Added specialist role "${name}" — click Save Settings to apply`);
  });

  $("#btn-save-settings").addEventListener("click", async () => {
    syncCurrentProfileEdits();
    const compactionVal = Math.max(
      2048,
      parseInt($("#setting-compaction-threshold").value, 10) || 28000
    );
    const stallVal = Math.max(
      0,
      parseInt($("#setting-stall-timeout").value, 10) || 0
    );
    const prefillVal = Math.max(
      0,
      parseInt($("#setting-prefill-timeout").value, 10) || 0
    );
    const maxToolsRaw = $("#setting-max-tool-calls")?.value;
    const maxToolsVal =
      maxToolsRaw !== undefined && maxToolsRaw !== ""
        ? Math.max(0, parseInt(maxToolsRaw, 10) || 0)
        : 18;
    const payload = {
      active_profile_id: $("#profile-select").value,
      profiles: state.settings.profiles,
      agent_roles: state.agentRolesDraft || state.settings.agent_roles || [],
      send_shortcut: $("#setting-send-shortcut").value,
      compaction_threshold: compactionVal,
      stall_timeout_seconds: stallVal,
      prefill_timeout_seconds: prefillVal,
      max_tool_calls_per_turn: maxToolsVal,
      auto_detect_loops: $("#setting-auto-detect-loops").checked,
      notify_on_complete: $("#setting-notify-complete").checked,
      notify_on_approval: $("#setting-notify-approval").checked,
      notify_sound: $("#setting-notify-sound").checked,
      lightweight_preset: $("#setting-lightweight").checked,
      enable_git_tools: $("#setting-git-tools").checked,
      auto_approve_commands: $("#setting-auto-approve").checked,
      demo_mode: $("#setting-demo-mode").checked,
      mcp_servers: state.settings.mcp_servers || [],
      system_instructions: $("#setting-system-instructions").value,
      global_memory: $("#setting-global-memory").value,
      enable_cross_project_context: $("#setting-cross-project-context").checked,
      model_params: collectModelParamFields(),
      custom_modelfile: $("#setting-custom-modelfile").value,
      common_libraries: collectCommonLibrariesDraft(),
      cloud_reviewer: collectCloudReviewerFields(),
    };
    const newPin = $("#setting-pin").value.trim();
    if (newPin) payload.access_pin = newPin;

    try {
      const updated = await apiFetch("/api/settings", {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      state.settings = updated;
      if (updated.new_token) {
        state.token = updated.new_token;
        localStorage.setItem("ag_studio_token", state.token);
      }
      state.health = await fetch("/api/health").then((r) => r.json());
      updateHeaderBadges();
      updateSendShortcutHint();
      updateMemoryButtonIndicator();
      renderComposerAgentBar();
      $("#settings-modal").classList.add("hidden");
      showToast("Settings saved");
    } catch (err) {
      showToast(err.message);
    }
  });

  // Update & Reboot
  $("#btn-update-reboot").addEventListener("click", triggerUpdateAndReboot);
  $("#btn-settings-reboot").addEventListener("click", triggerUpdateAndReboot);
  $("#btn-reboot-reload").addEventListener("click", () => location.reload());

  // Host PATH & agy CLI Controls
  $("#btn-scan-agy")?.addEventListener("click", () =>
    loadHostPathIntoSettings({ scan: true })
  );
  $("#btn-test-agy")?.addEventListener("click", testAgyCli);
  $("#btn-add-host-path")?.addEventListener("click", () =>
    addHostPathEntry($("#host-path-new-dir")?.value || "")
  );
  $("#host-path-new-dir")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      addHostPathEntry(e.target.value);
    }
  });

  // Host Environment & Ollama Controls
  $("#btn-add-host-env").addEventListener("click", () => {
    const key = $("#host-env-new-key").value.trim();
    const val = $("#host-env-new-val").value.trim();
    if (!key || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) {
      showToast("Enter a valid environment variable name (letters, digits, underscore).");
      return;
    }
    state.hostEnvCustom[key] = val;
    state.hostEnvDeletedKeys = state.hostEnvDeletedKeys.filter((k) => k !== key);
    $("#host-env-new-key").value = "";
    $("#host-env-new-val").value = "";
    renderHostEnvCustom();
  });
  $("#btn-apply-host-env").addEventListener("click", () =>
    applyHostEnv({ restartOllama: false })
  );
  $("#btn-apply-restart-ollama").addEventListener("click", () =>
    applyHostEnv({ restartOllama: true })
  );

  // Host Terminal
  $("#terminal-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const input = $("#terminal-input");
    const cmd = input.value;
    input.value = "";
    runTerminalCommand(cmd);
  });
  $("#terminal-input").addEventListener("keydown", (e) => {
    if (e.key === "ArrowUp") {
      if (!state.termHistory.length) return;
      e.preventDefault();
      state.termHistoryIdx = Math.max(0, state.termHistoryIdx - 1);
      e.target.value = state.termHistory[state.termHistoryIdx] || "";
    } else if (e.key === "ArrowDown") {
      if (!state.termHistory.length) return;
      e.preventDefault();
      state.termHistoryIdx = Math.min(state.termHistory.length, state.termHistoryIdx + 1);
      e.target.value = state.termHistory[state.termHistoryIdx] || "";
    }
  });
  $("#btn-term-kill").addEventListener("click", () => {
    if (state.termWs && state.termWs.readyState === WebSocket.OPEN) {
      state.termWs.send(JSON.stringify({ type: "kill" }));
    }
  });
  $("#btn-term-clear").addEventListener("click", () => {
    state.termEscCarry = "";
    state.termPendingCR = false;
    $("#terminal-output").textContent = "";
  });
  $("#btn-term-cwd-home").addEventListener("click", () => {
    ensureTerminalConnected();
    if (state.termWs && state.termWs.readyState === WebSocket.OPEN) {
      state.termWs.send(JSON.stringify({ type: "set_cwd", path: "~" }));
    }
  });
  $("#btn-term-cwd-project").addEventListener("click", () => {
    const proj = state.projects.find((p) => p.id === state.activeProjectId);
    if (!proj) return;
    ensureTerminalConnected();
    if (state.termWs && state.termWs.readyState === WebSocket.OPEN) {
      state.termWs.send(JSON.stringify({ type: "set_cwd", path: proj.path }));
    }
  });
  $$("[data-term-cmd]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (btn.dataset.termConfirm) {
        const cwdLabel = state.termCwd || "the current folder";
        if (!confirm(`${btn.dataset.termConfirm}\n\nDirectory: ${cwdLabel}`)) return;
      }
      ensureTerminalConnected();
      runTerminalCommand(btn.dataset.termCmd);
    });
  });

  // Modal close buttons & backdrop click
  $$("[data-close-modal]").forEach((btn) =>
    btn.addEventListener("click", () =>
      $(`#${btn.dataset.closeModal}`).classList.add("hidden")
    )
  );
  $$(".modal-overlay").forEach((overlay) => {
    overlay.addEventListener("click", (e) => {
      if (
        e.target === overlay &&
        overlay.id !== "pin-overlay" &&
        overlay.id !== "reboot-overlay"
      ) {
        overlay.classList.add("hidden");
      }
    });
  });
}

document.addEventListener("DOMContentLoaded", () => {
  bindEvents();
  bootstrap();
});
