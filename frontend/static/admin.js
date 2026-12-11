(function () {
  const STATUS_META = {
    PENDING_REVIEW: { label: "待审核", cls: "badge-pending" },
    DISPATCHED: { label: "已派发", cls: "badge-dispatched" },
    RUNNING: { label: "执行中", cls: "badge-running" },
    READY_FOR_ACCEPTANCE: { label: "待验收", cls: "badge-acceptance" },
    COMPLETED: { label: "已完成", cls: "badge-completed" },
    REJECTED: { label: "已驳回", cls: "badge-rejected" },
    RECORDED: { label: "变更记录", cls: "badge-muted" },
  };

  const state = {
    authenticated: false,
    navMode: "project", // "project" | "global"
    currentProjectId: "",
    projectTab: "review", // "review" | "folders" | "releases" | "config"
    globalTab: "projects", // "projects" | "users" | "tokens" | "settings"
    activeTab: "review",
    filterStatus: "PENDING_REVIEW",
    filterFolderId: "ALL",
    requests: [],
    selectedReqId: null,
    selectedReqDetail: null,
    users: [],
    userFilterStatus: "ALL",
    projects: [],
    projectCounts: {},
    globalCounts: {},
    pendingTokProjectFilter: null,
    folders: [],
    selectedFolderId: null,
    localCandidates: [],
    cliModels: [],
    pollTimer: null,
    refinePollTimer: null,
  };

  const GLOBAL_TAB_TITLES = {
    projects: "📦 多项目管理与 Antigravity 绑定",
    users: "👥 用户与项目权限管理",
    tokens: "📊 全链路 Token 消耗统计与优化分析",
    settings: "⚙️ 系统与连接设置",
  };

  const $ = (id) => document.getElementById(id);

  function toast(msg, type = "") {
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    $("toastContainer").appendChild(el);
    setTimeout(() => el.remove(), 3500);
  }

  async function api(url, opts = {}) {
    const resp = await fetch(url, opts);
    const data = await resp.json().catch(() => ({}));
    if (resp.status === 401 && url !== "/api/admin/login") {
      showLogin();
      throw new Error("登录状态已失效，请重新登录");
    }
    if (!resp.ok) {
      let msg = `请求失败 (${resp.status})`;
      if (typeof data.detail === "string" && data.detail) {
        msg = data.detail;
      } else if (Array.isArray(data.detail) && data.detail.length) {
        msg = data.detail.map((e) => `${(e.loc || []).slice(-1)[0] || "参数"}: ${e.msg || "格式无效"}`).join("；");
      }
      throw new Error(msg);
    }
    return data;
  }

  function formatTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    const pad = (n) => String(n).padStart(2, "0");
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function statusBadge(status) {
    const m = STATUS_META[status] || { label: status, cls: "badge-muted" };
    return `<span class="badge ${m.cls}">${m.label}</span>`;
  }

  function openModal(id) { $(id).classList.add("open"); }
  function closeModal(id) { $(id).classList.remove("open"); }

  // ---------- Auth ----------
  function showLogin() {
    state.authenticated = false;
    $("adminView").classList.add("hidden");
    $("loginView").classList.remove("hidden");
    if (state.pollTimer) clearInterval(state.pollTimer);
    if (state.refinePollTimer) clearInterval(state.refinePollTimer);
    setTimeout(() => $("loginPassword").focus(), 50);
  }

  async function enterAdmin(defaultPwUnchanged) {
    state.authenticated = true;
    $("loginView").classList.add("hidden");
    $("adminView").classList.remove("hidden");
    $("defaultPwBanner").classList.toggle("hidden", !defaultPwUnchanged);

    await Promise.all([loadProjects(), refreshOverview(), loadCliModels(false)]);
    const initialPid = pickInitialProjectId();
    if (initialPid) {
      await selectProject(initialPid, "review");
    } else {
      await selectGlobalTab("projects");
    }
    if (state.pollTimer) clearInterval(state.pollTimer);
    state.pollTimer = setInterval(async () => {
      if (!state.authenticated) return;
      try {
        await refreshOverview();
        if (state.navMode === "project" && state.projectTab === "review" && state.currentProjectId) {
          await loadRequests(true);
        }
      } catch (_) {}
    }, 8000);
  }

  async function checkAuth() {
    try {
      const data = await api("/api/admin/me");
      if (data.authenticated) {
        await enterAdmin(data.default_password_unchanged);
      } else {
        showLogin();
      }
    } catch (_) {
      showLogin();
    }
  }

  async function doLogin() {
    const pw = $("loginPassword").value;
    if (!pw) {
      toast("请输入密码", "error");
      return;
    }
    try {
      const data = await api("/api/admin/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: pw }),
      });
      $("loginPassword").value = "";
      await enterAdmin(data.default_password_unchanged);
    } catch (e) {
      toast(e.message, "error");
    }
  }

  function pickInitialProjectId() {
    const enabled = state.projects.filter((p) => Boolean(p.enabled));
    if (!enabled.length) return "";
    let saved = "";
    try {
      saved = localStorage.getItem("agy_admin_current_project") || "";
    } catch (_) {}
    if (saved && enabled.some((p) => p.id === saved)) {
      return saved;
    }
    const sorted = [...enabled].sort((a, b) => {
      const pa = state.projectCounts?.[a.id]?.PENDING_REVIEW || 0;
      const pb = state.projectCounts?.[b.id]?.PENDING_REVIEW || 0;
      return pb - pa;
    });
    return sorted[0]?.id || "";
  }

  // ---------- Overview & Navigation ----------
  async function refreshOverview() {
    const pidParam =
      state.navMode === "project" && state.currentProjectId
        ? `?project_id=${encodeURIComponent(state.currentProjectId)}`
        : "";
    const data = await api(`/api/admin/overview${pidParam}`);
    const c = data.counts || {};
    state.projectCounts = data.project_counts || {};
    state.globalCounts = data.global_counts || c;

    if ($("navGlobalPendingCount")) {
      $("navGlobalPendingCount").textContent = state.globalCounts.PENDING_REVIEW || 0;
    }
    $("navPendingBadge").textContent = c.PENDING_REVIEW || 0;
    const uc = data.user_counts || {};
    if ($("ucntTotal")) $("ucntTotal").textContent = uc.TOTAL || 0;
    if ($("ucntActive")) $("ucntActive").textContent = uc.ACTIVE || 0;
    if ($("ucntInactive")) $("ucntInactive").textContent = (uc.REJECTED || 0) + (uc.DISABLED || 0) + (uc.PENDING || 0);
    if ($("navUsersCountBadge")) $("navUsersCountBadge").textContent = uc.TOTAL || 0;

    $("cntPending").textContent = c.PENDING_REVIEW || 0;
    $("cntActive").textContent = c.ACTIVE || 0;
    $("cntAcceptance").textContent = c.READY_FOR_ACCEPTANCE || 0;
    $("cntCompleted").textContent = c.COMPLETED || 0;
    $("cntRejected").textContent = c.REJECTED || 0;
    $("cntTotal").textContent = c.TOTAL || 0;

    const q = data.queue || {};
    $("navQueueStatus").textContent = `方案队列：${q.running || 0} 运行 / ${q.queued || 0} 排队`;

    const agy = data.antigravity || {};
    const statusEl = $("navAgyStatus");
    if (agy.connected) {
      statusEl.innerHTML = `<span class="dot dot-green"></span> Antigravity 已连接`;
      statusEl.title = `LS: ${agy.ls_address}`;
    } else {
      statusEl.innerHTML = `<span class="dot dot-red"></span> Antigravity 未连接`;
      statusEl.title = agy.message || "请检查凭证";
    }
    renderSidebarProjects();
  }

  function fmtTok(n) {
    const v = Number(n || 0);
    if (v >= 1000000) return `${(v / 1000000).toFixed(2)}M`;
    if (v >= 1000) return `${(v / 1000).toFixed(1)}k`;
    return String(v);
  }

  function fmtDur(sec) {
    const s = Math.round(Number(sec || 0));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return rem ? `${m}m${rem}s` : `${m}m`;
  }

  async function copyText(text) {
    const val = String(text || "");
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(val);
        return true;
      } catch (_) {}
    }
    const ta = document.createElement("textarea");
    ta.value = val;
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (_) {}
    ta.remove();
    return ok;
  }

  function renderSidebarProjects() {
    const box = $("sidebarProjectsList");
    if (!box) return;
    if ($("navProjectsCountBadge")) {
      $("navProjectsCountBadge").textContent = state.projects.length;
    }
    const enabled = state.projects.filter((p) => Boolean(p.enabled));
    if (!enabled.length) {
      box.innerHTML = `<div style="padding:10px;font-size:12px;color:var(--text-muted);border:1px dashed var(--border);border-radius:8px;text-align:center;">暂无已启用项目，请前往「多项目管理」开启</div>`;
      return;
    }
    const sorted = [...enabled].sort((a, b) => {
      const pa = state.projectCounts?.[a.id]?.PENDING_REVIEW || 0;
      const pb = state.projectCounts?.[b.id]?.PENDING_REVIEW || 0;
      if (pa !== pb) return pb - pa;
      return (a.name || "").localeCompare(b.name || "", "zh-CN");
    });

    box.innerHTML = sorted
      .map((p) => {
        const isActive = state.navMode === "project" && state.currentProjectId === p.id;
        const cnt = state.projectCounts?.[p.id] || {};
        const pend = Number(cnt.PENDING_REVIEW || 0);
        const acc = Number(cnt.READY_FOR_ACCEPTANCE || 0);
        return `
          <button type="button" class="sidebar-proj-item ${isActive ? "active" : ""}" data-pid="${p.id}" title="${PortalMD.escapeHtml(p.local_path)}">
            <span class="sidebar-proj-left">
              <span class="sidebar-proj-dot"></span>
              <span class="sidebar-proj-name">${PortalMD.escapeHtml(p.name)}</span>
            </span>
            <span style="display:flex;align-items:center;gap:4px;flex-shrink:0;">
              ${acc > 0 ? `<span class="badge badge-acceptance" style="font-size:10px;padding:0 5px;" title="待验收">验${acc}</span>` : ""}
              ${pend > 0 ? `<span class="badge badge-pending" style="font-size:10.5px;padding:0 6px;">${pend}</span>` : `<span style="font-size:11px;color:var(--text-muted);padding:0 3px;">0</span>`}
            </span>
          </button>
        `;
      })
      .join("");

    box.querySelectorAll(".sidebar-proj-item").forEach((btn) => {
      btn.addEventListener("click", () => selectProject(btn.dataset.pid));
    });
  }

  function renderContextBanners() {
    const isProj = state.navMode === "project";
    const projCard = $("projectContextCard");
    const globalCard = $("globalContextCard");
    if (projCard) projCard.classList.toggle("hidden", !isProj);
    if (globalCard) globalCard.classList.toggle("hidden", isProj);

    if (isProj) {
      const p = state.projects.find((x) => x.id === state.currentProjectId);
      if (p) {
        $("projCtxName").textContent = p.name;
        $("projCtxPath").textContent = p.local_path || "";
        $("projCtxDisabledTag")?.classList.toggle("hidden", Boolean(p.enabled));
        $("projCtxMeta").innerHTML = `
          <span>AGY 绑定：${p.antigravity_project_id ? `<code>${PortalMD.escapeHtml(p.antigravity_project_id)}</code>` : `<span style="color:var(--text-muted);">未绑定</span>`}</span>
          <span>专属规范：${p.has_custom_prompt ? `<span class="badge badge-dispatched" style="font-size:11px;">已配 Prompt</span>` : `<span style="color:var(--text-muted);">未配 Prompt</span>`} ${p.skill_count > 0 ? `<span class="badge badge-acceptance" style="font-size:11px;">${p.skill_count} 个 Skill</span>` : ""}</span>
          ${p.description ? `<span>说明：${PortalMD.escapeHtml(p.description)}</span>` : ""}
        `;
      }
      document.querySelectorAll(".proj-subtab").forEach((btn) => {
        btn.classList.toggle("active", btn.dataset.projTab === state.projectTab);
      });
    } else {
      if ($("globalCtxTitle")) {
        $("globalCtxTitle").textContent = GLOBAL_TAB_TITLES[state.globalTab] || "平台通用设置";
      }
      $("btnBackToProjectWorkspace")?.classList.toggle("hidden", !state.projects.some((p) => Boolean(p.enabled)));
    }

    document.querySelectorAll(".sidebar-nav-btn").forEach((btn) => {
      btn.classList.toggle("active", !isProj && btn.dataset.globalTab === state.globalTab);
    });
    renderSidebarProjects();
  }

  function applyViewVisibility() {
    const activeSectionId =
      state.navMode === "project"
        ? state.projectTab === "config"
          ? "project-config"
          : state.projectTab
        : state.globalTab;
    state.activeTab = activeSectionId;
    ["review", "folders", "releases", "project-config", "projects", "users", "tokens", "settings"].forEach((t) => {
      const el = $(`tab-${t}`);
      if (el) el.classList.toggle("hidden", t !== activeSectionId);
    });
    renderContextBanners();
  }

  async function selectProject(projectId, subTab = null, configSubTab = "prompts") {
    if (!projectId) {
      await selectGlobalTab("projects");
      return;
    }
    const isChangingProject = state.currentProjectId !== projectId;
    if (isChangingProject) {
      state.selectedReqId = null;
      state.selectedReqDetail = null;
      state.filterFolderId = "ALL";
      state.selectedFolderId = null;
      releaseState.selectedReleaseId = null;
      releaseState.currentDetail = null;
      if ($("reqDetailPane")) {
        $("reqDetailPane").innerHTML = `<div class="card"><div class="card-body" style="padding:48px 24px;text-align:center;color:var(--text-muted);">请从左侧选择一条修改请求进行审核、技术深化并派发至 Antigravity</div></div>`;
      }
      if ($("adminFolderDetail")) {
        $("adminFolderDetail").innerHTML = `<div class="card"><div class="card-body" style="padding:48px 24px;text-align:center;color:var(--text-muted);">请选择左侧需求文件夹，查看其下相关需求与完整更改记录时间线</div></div>`;
      }
      if ($("releaseDetailPane")) {
        $("releaseDetailPane").innerHTML = `<div class="card"><div class="card-body" style="padding:48px 24px;text-align:center;color:var(--text-muted);">请选择左侧版本查看进度、打包规则、发版日志或执行本地 Git Tag 发布</div></div>`;
      }
    }

    state.navMode = "project";
    state.currentProjectId = projectId;
    try {
      localStorage.setItem("agy_admin_current_project", projectId);
    } catch (_) {}
    if (subTab) state.projectTab = subTab;

    applyViewVisibility();
    await refreshOverview();

    if (state.projectTab === "review") {
      await loadFolders(false);
      await loadRequests();
    } else if (state.projectTab === "folders") {
      await loadFolders(true);
    } else if (state.projectTab === "releases") {
      await loadReleases(true);
    } else if (state.projectTab === "config") {
      await loadProjectConfig(projectId, configSubTab);
    }
  }

  async function selectProjectTab(tab) {
    if (!state.currentProjectId) {
      const pid = pickInitialProjectId();
      if (!pid) {
        toast("请先在「多项目管理」中添加并启用项目", "error");
        await selectGlobalTab("projects");
        return;
      }
      await selectProject(pid, tab);
      return;
    }
    await selectProject(state.currentProjectId, tab);
  }

  async function selectGlobalTab(tab) {
    state.navMode = "global";
    state.globalTab = tab;
    applyViewVisibility();
    if (tab === "projects") {
      await loadProjects();
      renderSidebarProjects();
    } else if (tab === "users") {
      await loadProjects();
      await loadUsers();
    } else if (tab === "tokens") {
      await loadProjects();
      await loadTokenAnalytics();
    } else if (tab === "settings") {
      await loadSettings();
    }
  }

  function switchTab(tab) {
    if (["projects", "users", "tokens", "settings"].includes(tab)) {
      return selectGlobalTab(tab);
    }
    if (tab === "project-config" || tab === "config") {
      return selectProjectTab("config");
    }
    return selectProjectTab(tab);
  }

  // ---------- Models ----------
  function normalizeModels(models) {
    return (Array.isArray(models) ? models : []).map((m) =>
      typeof m === "string" ? { id: m, label: m } : { id: m.id, label: m.label || m.id }
    );
  }

  async function loadCliModels(refresh = false) {
    try {
      const res = await api(`/api/admin/models?refresh=${refresh ? "true" : "false"}`);
      state.cliModels = normalizeModels(res.cli_models);
    } catch (_) {}
    return state.cliModels;
  }

  function buildExecModelOptionsHtml(selectedValue) {
    const tiers = [
      { id: "pro", label: "pro（推荐，自动选用高质量档位）" },
      { id: "flash", label: "flash（快速响应档位）" },
      { id: "flash_lite", label: "flash_lite（极速轻量档位）" },
    ];
    const models = state.cliModels || [];
    const tierOpts = tiers
      .map((t) => `<option value="${t.id}" ${selectedValue === t.id ? "selected" : ""}>${t.label}</option>`)
      .join("");
    let html = `<optgroup label="通用模型档位">${tierOpts}</optgroup>`;
    if (models.length) {
      const modelOpts = models
        .map(
          (m) =>
            `<option value="${PortalMD.escapeHtml(m.id)}" ${selectedValue === m.id ? "selected" : ""}>${PortalMD.escapeHtml(m.label)}</option>`
        )
        .join("");
      html += `<optgroup label="指定具体模型">${modelOpts}</optgroup>`;
    }
    const allIds = new Set([...tiers.map((t) => t.id), ...models.map((m) => m.id)]);
    if (selectedValue && !allIds.has(selectedValue)) {
      html = `<option value="${PortalMD.escapeHtml(selectedValue)}" selected>${PortalMD.escapeHtml(selectedValue)}</option>` + html;
    }
    return html;
  }

  function buildFolderOptionsHtml(selectedId, includeAllUnfiled = false) {
    let html = includeAllUnfiled
      ? `<option value="ALL">全部文件夹</option><option value="UNFILED">未分类</option>`
      : `<option value="">（不归入文件夹）</option>`;
    for (const f of state.folders) {
      const sel = selectedId === f.id ? "selected" : "";
      const projTxt = f.project_name ? ` [${PortalMD.escapeHtml(f.project_name)}]` : "";
      html += `<option value="${f.id}" ${sel}>📁 ${PortalMD.escapeHtml(f.name)}${projTxt}</option>`;
    }
    return html;
  }

  // ---------- Tab 1: Requests (P1 + P3, Scoped to currentProjectId) ----------
  async function loadRequests(silent = false) {
    if (!state.currentProjectId) {
      state.requests = [];
      renderRequestList();
      return;
    }
    const params = new URLSearchParams({
      status: state.filterStatus,
      project_id: state.currentProjectId,
    });
    if (state.filterFolderId && state.filterFolderId !== "ALL") {
      params.set("folder_id", state.filterFolderId);
    }
    const data = await api(`/api/admin/requests?${params.toString()}`);
    state.requests = data.requests || [];
    renderRequestList();
    if (!silent && state.selectedReqId) {
      const stillInList = state.requests.some((r) => r.id === state.selectedReqId);
      if (stillInList) {
        await loadRequestDetail(state.selectedReqId);
      }
    }
  }

  function getAdminCollapsedProjects() {
    try {
      const raw = JSON.parse(localStorage.getItem("agy_admin_collapsed_projects") || "[]");
      return new Set(Array.isArray(raw) ? raw : []);
    } catch (_) {
      return new Set();
    }
  }

  function saveAdminCollapsedProjects(setObj) {
    try {
      localStorage.setItem("agy_admin_collapsed_projects", JSON.stringify(Array.from(setObj)));
    } catch (_) {}
  }

  function renderReqCardHtml(r, showProjectBadge = true) {
    const active = r.id === state.selectedReqId ? "active" : "";
    return `
      <div class="req-card ${active}" data-rid="${r.id}">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:6px;">
          <span style="font-weight:700;font-size:13.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1;">#${r.id} ${PortalMD.escapeHtml(r.title)}</span>
          <div class="row-actions">
            <button type="button" class="icon-btn btn-req-rename" data-rid="${r.id}" title="重命名">✎</button>
            <button type="button" class="icon-btn danger btn-req-del" data-rid="${r.id}" title="删除需求单">🗑</button>
          </div>
          ${statusBadge(r.status)}
        </div>
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:6px;">
          ${showProjectBadge ? `<span class="badge badge-project">${PortalMD.escapeHtml(r.project_name)}</span>` : ""}
          ${r.release_version ? `<span class="badge badge-completed">🏷 ${PortalMD.escapeHtml(r.release_version)}</span>` : ""}
          ${r.git_branch ? `<span class="badge badge-dispatched mono" style="font-size:10.5px;">🌿 ${PortalMD.escapeHtml(r.git_branch)}${r.git_merge_status === "MERGED" ? " ✓已合入" : ""}</span>` : ""}
          ${r.jira_key ? `<span class="badge badge-dispatched">Jira: ${PortalMD.escapeHtml(r.jira_key)}</span>` : ""}
          ${r.folder_name ? `<span class="badge badge-folder">📁 ${PortalMD.escapeHtml(r.folder_name)}</span>` : ""}
          <span class="badge badge-muted">${PortalMD.escapeHtml(r.req_type)}</span>
          <span class="badge badge-muted">优先级：${PortalMD.escapeHtml(r.priority)}</span>
        </div>
        <div style="display:flex;justify-content:space-between;font-size:12px;color:var(--text-muted);">
          <span>提报人：${PortalMD.escapeHtml(r.requester_name)}</span>
          <span>${formatTime(r.updated_at)}</span>
        </div>
      </div>
    `;
  }

  function renderRequestList() {
    const box = $("reqList");
    if (!state.requests.length) {
      box.innerHTML = `<div class="card"><div class="card-body" style="color:var(--text-muted);text-align:center;">当前项目该状态下暂无需求单</div></div>`;
      return;
    }

    box.innerHTML = state.requests.map((r) => renderReqCardHtml(r, false)).join("");

    box.querySelectorAll(".req-card").forEach((el) => {
      el.addEventListener("click", (e) => {
        if (e.target.closest(".row-actions")) return;
        loadRequestDetail(Number(el.dataset.rid));
      });
    });

    box.querySelectorAll(".btn-req-rename").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        renameRequest(Number(btn.dataset.rid));
      });
    });

    box.querySelectorAll(".btn-req-del").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        deleteRequest(Number(btn.dataset.rid));
      });
    });
  }

  async function renameRequest(reqId) {
    const r = state.requests.find((x) => x.id === reqId) || state.selectedReqDetail?.request;
    const next = prompt(`重命名需求单 #${reqId}：`, r?.title || "");
    if (next === null) return;
    const trimmed = next.trim();
    if (!trimmed) {
      toast("标题不能为空", "error");
      return;
    }
    try {
      await api(`/api/admin/requests/${reqId}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: trimmed }),
      });
      toast("需求标题已修改", "success");
      await loadRequests(true);
      if (state.selectedReqId === reqId) await loadRequestDetail(reqId);
    } catch (e) {
      toast(e.message, "error");
    }
  }

  async function deleteRequest(reqId) {
    const r = state.requests.find((x) => x.id === reqId);
    if (!confirm(`确定删除需求单 #${reqId}「${r?.title || ""}」吗？`)) return;
    try {
      await api(`/api/admin/requests/${reqId}`, { method: "DELETE" });
      toast("需求单已删除", "success");
      if (state.selectedReqId === reqId) {
        state.selectedReqId = null;
        state.selectedReqDetail = null;
        stopRefinePolling();
        $("reqDetailPane").innerHTML = `<div class="card"><div class="card-body" style="padding:48px 24px;text-align:center;color:var(--text-muted);">请从左侧选择一条修改请求</div></div>`;
      }
      await refreshOverview();
      await loadFolders();
      await loadRequests();
    } catch (e) {
      toast(e.message, "error");
    }
  }

  function stopRefinePolling() {
    if (state.refinePollTimer) {
      clearInterval(state.refinePollTimer);
      state.refinePollTimer = null;
    }
  }

  function startRefinePolling(reqId) {
    stopRefinePolling();
    state.refinePollTimer = setInterval(async () => {
      if (state.selectedReqId !== reqId || state.activeTab !== "review") {
        stopRefinePolling();
        return;
      }
      try {
        const fresh = await api(`/api/admin/requests/${reqId}`);
        const prevLen = state.selectedReqDetail?.refinements?.length || 0;
        const newLen = fresh.refinements?.length || 0;
        const prevTask = state.selectedReqDetail?.active_refine_task?.status || "";
        const newTask = fresh.active_refine_task?.status || "";
        state.selectedReqDetail = fresh;
        if (newLen !== prevLen || prevTask !== newTask) {
          renderRefineThread(fresh);
        }
        if (!fresh.active_refine_task) {
          stopRefinePolling();
        }
      } catch (_) {}
    }, 3000);
  }

  async function loadRequestDetail(reqId) {
    state.selectedReqId = reqId;
    renderRequestList();
    const data = await api(`/api/admin/requests/${reqId}`);
    state.selectedReqDetail = data;
    renderRequestDetail(data);
    if (data.active_refine_task && ["QUEUED", "RUNNING"].includes(data.active_refine_task.status)) {
      startRefinePolling(reqId);
    } else {
      stopRefinePolling();
    }
  }

  function renderRefineThread(data) {
    const threadEl = $("adminRefineThread");
    if (!threadEl) return;
    const list = data.refinements || [];
    const task = data.active_refine_task;
    const isBusy = Boolean(task && ["QUEUED", "RUNNING"].includes(task.status));

    const parts = [];
    if (!list.length && !isBusy) {
      parts.push(`<div style="font-size:12.5px;color:var(--text-muted);padding:4px 0;">暂无技术深化对话。点击下方快捷按钮或输入你的开发要求，让 AI 结合源码继续完善技术方案（仅管理员可见，不改代码）。</div>`);
    }
    for (const item of list) {
      const role = item.role;
      const who = role === "admin" ? "管理员指令" : role === "assistant" ? "Antigravity 开发技术方案" : "系统提示";
      const body =
        role === "admin"
          ? `<div class="msg-text-plain">${PortalMD.escapeHtml(item.content)}</div>`
          : `<div class="md-body">${PortalMD.render(item.content)}</div>`;
      parts.push(`
        <div class="refine-msg ${role}">
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px;">
            <span style="font-size:12px;font-weight:600;color:var(--text-secondary);">${who} · ${formatTime(item.created_at)}</span>
            ${
              role === "assistant"
                ? `<button type="button" class="btn btn-sm btn-apply-this-rf" data-rfid="${item.id}" style="padding:2px 8px;font-size:11.5px;">同步此方案到下方执行指令</button>`
                : ""
            }
          </div>
          ${body}
        </div>
      `);
    }

    if (isBusy) {
      const txt =
        task.status === "QUEUED"
          ? `技术方案深化已进入队列（第 ${task.queue_position} 位），请稍候...`
          : `正在以开发者视角只读检索项目源码并生成/完善技术实施方案...`;
      parts.push(`
        <div class="thinking-card" style="padding:10px 14px;">
          <div class="spinner"></div>
          <div style="font-size:13px;">${txt}</div>
        </div>
      `);
    }

    threadEl.innerHTML = parts.join("");
    threadEl.scrollTop = threadEl.scrollHeight;

    const btnSendRf = $("btnSendRefine");
    if (btnSendRf) btnSendRf.disabled = isBusy;
    const btnSyncLatest = $("btnApplyLatestRefine");
    if (btnSyncLatest) {
      const hasAssistant = list.some((x) => x.role === "assistant");
      btnSyncLatest.disabled = !hasAssistant || isBusy;
    }

    threadEl.querySelectorAll(".btn-apply-this-rf").forEach((btn) => {
      btn.addEventListener("click", () => applyRefinementToPrompt(data.request.id, btn.dataset.rfid));
    });
  }

  async function applyRefinementToPrompt(reqId, refinementId = null) {
    try {
      const res = await api(`/api/admin/requests/${reqId}/apply-refinement`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refinement_id: refinementId }),
      });
      if ($("refinePrompt")) {
        $("refinePrompt").value = res.request.refined_prompt || "";
      }
      toast("已将开发技术方案同步到下方「需求修饰器」执行指令！", "success");
    } catch (e) {
      toast(e.message, "error");
    }
  }

  function renderRequestDetail(data) {
    const r = data.request;
    const msgs = data.messages || [];
    const pane = $("reqDetailPane");

    const agyBoundWarn = !r.agy_project_id
      ? `<div class="alert-bar alert-warning" style="margin-bottom:14px;">
           <span>注意：项目 <strong>${PortalMD.escapeHtml(r.project_name)}</strong> 尚未绑定 Antigravity Project ID，派发时将不指定 projectId（建议先到「多项目管理」绑定，以便精准落入对应项目）。</span>
           <button class="btn btn-sm" id="btnJumpBindProject">去绑定</button>
         </div>`
      : "";

    const dispatchedInfo = r.agy_conversation_id
      ? `<div class="alert-bar alert-info" style="margin-bottom:14px;">
           <div>
             <div><strong>已派发至 Antigravity 桌面端</strong> · 会话 ID：<code class="mono">${PortalMD.escapeHtml(r.agy_conversation_id)}</code></div>
             <div style="font-size:12px;margin-top:3px;">
               运行状态：<strong>${PortalMD.escapeHtml(r.agy_run_state || "未知")}</strong>
               ${r.agy_summary ? ` · 摘要：${PortalMD.escapeHtml(r.agy_summary)}` : ""}
             </div>
           </div>
           <div style="display:flex;gap:6px;">
             <button class="btn btn-sm" id="btnSyncReq">刷新状态</button>
             ${r.status !== "COMPLETED" ? `<button class="btn btn-success btn-sm" id="btnMarkComplete">验收完成</button>` : ""}
           </div>
         </div>`
      : "";

    const rejectInfo = r.reject_reason
      ? `<div class="alert-bar alert-danger" style="margin-bottom:14px;">
           <span>上次退回原因：<strong>${PortalMD.escapeHtml(r.reject_reason)}</strong></span>
         </div>`
      : "";

    const pr = data.parent_request;
    const parentUrgent = pr && ["READY_FOR_ACCEPTANCE", "DISPATCHED", "RUNNING"].includes(pr.status);
    const parentInfo = pr
      ? `<div class="alert-bar ${parentUrgent ? "alert-warning" : "alert-info"}" style="margin-bottom:14px;">
           <span>
             <strong>延续前序请求 #${pr.id}</strong>（${PortalMD.escapeHtml(pr.title)} · 状态：<strong>${(STATUS_META[pr.status] || {}).label || pr.status}</strong>${pr.git_branch ? ` · 分支 <code class="mono">${PortalMD.escapeHtml(pr.git_branch)}</code>` : ""}）
             ${parentUrgent ? " — 前序请求尚未完成验收/合入，建议先处理前序请求后再派发本轮修改。" : ""}
           </span>
           <button type="button" class="btn btn-sm btn-jump-req" data-rid="${pr.id}">查看 #${pr.id}</button>
         </div>`
      : "";

    const childReqs = data.child_requests || [];
    const childInfo = childReqs.length
      ? `<div class="alert-bar alert-info" style="margin-bottom:14px;">
           <span>
             <strong>本请求已有后续改进提交：</strong>
             ${childReqs
               .map(
                 (c) =>
                   `<button type="button" class="btn btn-sm btn-jump-req" data-rid="${c.id}" style="margin-left:6px;">#${c.id}（${(STATUS_META[c.status] || {}).label || c.status}）</button>`
               )
               .join("")}
           </span>
         </div>`
      : "";

    const ts = data.token_summary;
    const tokenStrip =
      ts && ts.total_tokens > 0
        ? `<div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;padding:9px 12px;margin-bottom:14px;border:1px solid #dbeafe;background:#f8fbff;border-radius:8px;font-size:12.5px;">
             <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;">
               <strong style="color:var(--primary);">📊 本需求 Token 消耗：${fmtTok(ts.total_tokens)}</strong>
               <span>阶段1A 方案：<strong>${fmtTok(ts.by_stage?.USER_PLAN?.total_tokens)}</strong></span>
               <span>阶段1B 深化：<strong>${fmtTok(ts.by_stage?.ADMIN_REFINE?.total_tokens)}</strong></span>
               <span>阶段2 实施：<strong>${fmtTok(ts.by_stage?.DESKTOP_EXEC?.total_tokens)}</strong></span>
             </div>
             <div style="color:var(--text-muted);font-size:12px;">
               缓存命中率 <strong>${ts.cache_hit_rate}%</strong> · 输出 ${fmtTok(ts.output_tokens)} · 耗时 ${fmtDur(ts.duration_seconds)}
             </div>
           </div>`
        : "";

    const attsHtml = (r.attachments || []).length
      ? `<div style="margin-top:8px;display:flex;flex-wrap:wrap;gap:8px;">
           ${r.attachments
             .map(
               (a) =>
                 `<img class="msg-att-thumb" src="${a.url}" alt="${PortalMD.escapeHtml(a.filename)}" data-full="${a.url}" style="border-color:var(--border-strong);" />`
             )
             .join("")}
         </div>`
      : `<div style="font-size:12.5px;color:var(--text-muted);">无截图附件</div>`;

    const historyHtml = msgs
      .filter((m) => m.role !== "system")
      .map((m) => {
        const who = m.role === "user" ? `用户（${PortalMD.escapeHtml(r.requester_name)}）` : "需求助手（业务视角）";
        const contentHtml =
          m.role === "user"
            ? `<div class="msg-text-plain">${PortalMD.escapeHtml(m.content)}</div>`
            : `<div class="md-body">${PortalMD.render(m.content)}</div>`;
        return `
          <div style="border:1px solid var(--border);border-radius:8px;padding:10px 12px;margin-bottom:8px;background:${m.role === "user" ? "#f8fafc" : "#fff"};">
            <div style="font-size:12px;font-weight:600;color:var(--text-muted);margin-bottom:6px;">${who} · ${formatTime(m.created_at)}</div>
            ${contentHtml}
          </div>
        `;
      })
      .join("");

    const SCOPE_META = {
      SMALL: { label: "预估：小改", cls: "badge-completed" },
      MEDIUM: { label: "预估：常规", cls: "badge-muted" },
      LARGE: { label: "预估：较大", cls: "badge-pending" },
    };
    const scopeInfo = SCOPE_META[(r.estimated_scope || "MEDIUM").toUpperCase()] || SCOPE_META.MEDIUM;

    const rec = data.model_recommendation || null;
    const stats = data.project_model_stats || [];
    const presets = (rec && rec.presets) || {
      light: { model: "gemini-4-hydrogen-medium", label: "轻量省钱", hint: "文案/样式/单点微调" },
      balanced: { model: "gemini-4-carbon-medium", label: "日常均衡", hint: "常规 Bug / 单模块功能" },
      heavy: { model: "gemini-4-neon-high", label: "复杂攻坚", hint: "跨模块/协议/新功能" },
    };
    const recTier = rec?.recommended_tier || "balanced";
    const presetDefs = [
      { key: "light", icon: "🟢", ...presets.light },
      { key: "balanced", icon: "🔵", ...presets.balanced },
      { key: "heavy", icon: "🟣", ...presets.heavy },
    ];
    const presetButtonsHtml = presetDefs
      .map((pd) => {
        const isRec = pd.key === recTier;
        const isSel = (r.selected_model || "") === pd.model;
        return `
          <button type="button" class="btn btn-sm btn-model-preset ${isSel ? "btn-primary" : ""}" data-model="${PortalMD.escapeHtml(pd.model)}" title="${PortalMD.escapeHtml(pd.hint || "")} → ${PortalMD.escapeHtml(pd.model)}" style="display:inline-flex;align-items:center;gap:4px;">
            <span>${pd.icon} ${PortalMD.escapeHtml(pd.label)}</span>
            ${isRec ? `<span style="font-size:10px;padding:1px 5px;border-radius:999px;background:${isSel ? "rgba(255,255,255,0.25)" : "#dbeafe"};color:${isSel ? "#fff" : "#1d4ed8"};font-weight:700;">推荐</span>` : ""}
          </button>
        `;
      })
      .join("");
    const statsHintHtml = stats.length
      ? ` · 本项目历史均值：` +
        stats
          .slice(0, 3)
          .map((st) => `<code>${PortalMD.escapeHtml(st.model)}</code> 均耗 ${fmtTok(st.avg_tokens)}(${st.avg_turns}轮)`)
          .join(" / ")
      : "";

    const refineModelOptionsHtml =
      `<option value="">跟随方案默认模型</option>` +
      (state.cliModels || [])
        .map((m) => `<option value="${PortalMD.escapeHtml(m.id)}">${PortalMD.escapeHtml(m.label)}</option>`)
        .join("");

    const gp = data.git_preflight || {};
    const gd = data.git_diff || {};

    // Git active experiment status card (when already dispatched on WORKTREE or BRANCH)
    let gitExpStatusHtml = "";
    if (gd.isolated) {
      const mLabel = gd.mode === "WORKTREE" ? "独立工作树 (Worktree)" : "独立分支 (Branch)";
      const mergeBadge =
        gd.merge_status === "MERGED"
          ? `<span class="badge badge-completed">✓ 已合入 ${PortalMD.escapeHtml(gd.base_branch || "主分支")} (${PortalMD.escapeHtml(gd.merge_commit || "")})</span>`
          : gd.merge_status === "DISCARDED"
          ? `<span class="badge badge-muted">已废弃清理</span>`
          : `<span class="badge badge-pending">待验收合并 → ${PortalMD.escapeHtml(gd.base_branch || "")}</span>`;
      const canOperateExp = gd.merge_status !== "MERGED" && gd.merge_status !== "DISCARDED";
      gitExpStatusHtml = `
        <div style="margin-bottom:14px;padding:10px 12px;border:1px solid #c7d2fe;background:#eef2ff;border-radius:8px;font-size:12.5px;">
          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:6px;">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <strong style="color:var(--indigo);">🧪 实验性代码隔离环境：${mLabel}</strong>
              <span class="badge badge-dispatched mono">${PortalMD.escapeHtml(gd.branch)}</span>
              ${mergeBadge}
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              <button type="button" class="btn btn-sm" id="btnRefreshGitDiff">刷新变更</button>
              ${
                canOperateExp
                  ? `<button type="button" class="btn btn-success btn-sm" id="btnQuickMergeGit">合并回主分支</button>
                     <button type="button" class="btn btn-danger btn-sm" id="btnDiscardGitExp">废弃实验环境</button>`
                  : ""
              }
            </div>
          </div>
          ${gd.worktree_path ? `<div style="margin-bottom:4px;">工作树路径：<code class="mono">${PortalMD.escapeHtml(gd.worktree_path)}</code></div>` : ""}
          ${gd.stash_ref ? `<div style="margin-bottom:4px;color:var(--text-secondary);">派发前主目录未提交代码已自动 Stash 保护（<code>${PortalMD.escapeHtml(gd.stash_ref)}</code>）。</div>` : ""}
          ${
            gd.workspace_exists
              ? `<div style="color:var(--text-secondary);">
                   领先基线提交：<strong>${gd.commits_ahead || 0}</strong> 次 · 工作区未提交文件：<strong>${gd.dirty_count || 0}</strong> 个
                 </div>
                 ${gd.diff_stat ? `<pre class="mono" style="margin:6px 0 0;padding:6px 8px;background:#fff;border:1px solid var(--border);border-radius:6px;font-size:11px;max-height:110px;overflow:auto;">${PortalMD.escapeHtml(gd.diff_stat)}</pre>` : ""}`
              : ""
          }
        </div>
      `;
    }

    // Git isolation selector card (before dispatch or when re-dispatching)
    let gitIsolationSelectorHtml = "";
    if (gp.is_git) {
      const branchOpts = (gp.branches || [])
        .map((b) => `<option value="${PortalMD.escapeHtml(b)}" ${b === gp.default_base_branch ? "selected" : ""}>${PortalMD.escapeHtml(b)}</option>`)
        .join("");
      const curMode = r.git_mode && r.git_mode !== "DIRECT" ? r.git_mode : "DIRECT";
      const dirtyWarn = gp.dirty
        ? `<div class="alert-bar alert-warning" style="margin:8px 0 0;padding:7px 10px;font-size:12px;">
             <div>
               <strong>⚠ 检测到主目录当前有 ${gp.dirty_count} 个未提交文件</strong>（当前分支：<code>${PortalMD.escapeHtml(gp.current_branch)}</code>）
               <div class="mono" style="font-size:11px;margin-top:3px;color:var(--text-secondary);max-height:56px;overflow:auto;">
                 ${(gp.dirty_files || []).slice(0, 8).map((f) => `${PortalMD.escapeHtml(f.status)} ${PortalMD.escapeHtml(f.path)}`).join("<br>")}
                 ${gp.dirty_count > 8 ? "<br>..." : ""}
               </div>
             </div>
           </div>`
        : `<div style="font-size:12px;color:#059669;margin-top:6px;">✓ 主仓库当前工作区干净（分支：<code>${PortalMD.escapeHtml(gp.current_branch)}@${PortalMD.escapeHtml(gp.current_commit)}</code>）</div>`;

      const busyWarn = gp.main_repo_busy
        ? `<div class="alert-bar alert-danger hidden" id="gitBranchBusyWarn" style="margin-top:8px;padding:7px 10px;font-size:12px;">
             <span>⚠ 该项目主目录当前有其他正在运行中的 AI 任务，禁止原地切分支，请使用「新建独立工作树 (Worktree)」。</span>
           </div>`
        : "";

      gitIsolationSelectorHtml = `
        <div style="margin-bottom:14px;padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:var(--surface-subtle);">
          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;">
            <strong style="font-size:13px;">🌿 实验性需求代码隔离策略（派发前可选择新建分支或工作树）</strong>
            <select class="select" id="gitIsoMode" style="width:270px;padding:4px 8px;font-size:12.5px;">
              <option value="DIRECT" ${curMode === "DIRECT" ? "selected" : ""}>直接修改当前工作区（常规需求）</option>
              <option value="WORKTREE" ${curMode === "WORKTREE" ? "selected" : ""}>新建独立工作树 Worktree（推荐实验性/并发）</option>
              <option value="BRANCH" ${curMode === "BRANCH" ? "selected" : ""}>原地新建并切换分支 Branch</option>
            </select>
          </div>
          ${dirtyWarn}
          ${busyWarn}
          <div id="gitIsoDetailFields" class="${curMode === "DIRECT" ? "hidden" : ""}" style="margin-top:10px;padding-top:10px;border-top:1px dashed var(--border);">
            <div style="display:grid;grid-template-columns:180px 1fr 1fr;gap:10px;">
              <div class="form-group" style="margin-bottom:0;">
                <label class="form-label">基线/合并目标分支</label>
                <select class="select" id="gitBaseBranch">${branchOpts}</select>
              </div>
              <div class="form-group" style="margin-bottom:0;">
                <label class="form-label">新建实验分支名</label>
                <input type="text" class="input mono" id="gitExpBranch" value="${PortalMD.escapeHtml(r.git_branch || gp.suggested_branch || "")}" />
              </div>
              <div class="form-group ${gp.dirty ? "" : "hidden"}" id="gitDirtyPolicyGroup" style="margin-bottom:0;">
                <label class="form-label">未提交代码处理方式</label>
                <select class="select" id="gitDirtyPolicy"></select>
              </div>
            </div>
            <div class="form-hint" id="gitIsoWorktreeHint" style="margin-top:6px;"></div>
          </div>
        </div>
      `;
    }

    pane.innerHTML = `
      <div class="card">
        <div class="card-header">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <span>请求 #${r.id}</span>
            <span class="badge badge-project">${PortalMD.escapeHtml(r.project_name)}</span>
            <span class="badge ${scopeInfo.cls}">${scopeInfo.label}</span>
            ${r.jira_key ? `<a class="badge badge-dispatched" href="${PortalMD.escapeHtml(r.jira_url || "#")}" target="_blank" rel="noopener" title="打开原 Jira 需求单">Jira: ${PortalMD.escapeHtml(r.jira_key)}${r.jira_type ? ` (${PortalMD.escapeHtml(r.jira_type)})` : ""} ↗</a>` : ""}
            ${statusBadge(r.status)}
          </div>
          <div style="display:flex;align-items:center;gap:8px;">
            <span style="font-size:12px;color:var(--text-muted);font-weight:400;">
              提报人：${PortalMD.escapeHtml(r.requester_name)} · 更新于 ${formatTime(r.updated_at)}
            </span>
            <button class="btn btn-danger btn-sm" id="btnDetailDeleteReq">删除</button>
          </div>
        </div>
        <div class="card-body">
          ${agyBoundWarn}
          ${parentInfo}
          ${childInfo}
          ${dispatchedInfo}
          ${rejectInfo}
          ${tokenStrip}
          ${gitExpStatusHtml}

          <details style="margin-bottom:16px;border:1px solid var(--border);border-radius:8px;padding:10px 14px;background:var(--surface-subtle);">
            <summary style="cursor:pointer;font-weight:600;font-size:13.5px;">
              查看用户原始对话与截图附件（共 ${msgs.filter((m) => m.role !== "system").length} 条对话，${(r.attachments || []).length} 张截图）
            </summary>
            <div style="margin-top:12px;">
              <div style="margin-bottom:10px;">
                <div class="form-label">截图附件（点击放大）</div>
                ${attsHtml}
              </div>
              ${r.requester_note ? `<div style="margin-bottom:10px;font-size:13px;"><strong>提报人补充说明：</strong>${PortalMD.escapeHtml(r.requester_note)}</div>` : ""}
              <div class="form-label">完整对话</div>
              <div style="max-height:320px;overflow-y:auto;">${historyHtml}</div>
            </div>
          </details>

          <!-- P1: Admin Interactive AI Refinement Panel -->
          <div class="refine-panel">
            <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:8px;">
              <div style="font-weight:700;font-size:14px;color:var(--indigo);">
                AI 技术方案深化（管理员继续改进 · 只读开发视角）
              </div>
              <button type="button" class="btn btn-sm" id="btnApplyLatestRefine" disabled>将最新技术方案同步到下方指令</button>
            </div>
            <div class="refine-thread" id="adminRefineThread"></div>
            <div class="quick-chips">
              <button type="button" class="quick-chip" data-preset="请基于用户确认的业务方案，检索项目真实源码并给出面向开发的详细技术实施方案：精确列出涉及的文件路径、类/方法改动、数据结构变化、边界异常处理与自测验证点。">⚡ 一键生成详细开发技术方案</button>
              <button type="button" class="quick-chip" data-preset="请重点检查现有代码的边界条件、空值/异常场景、历史数据兼容性和关联模块影响，给出防御性处理建议。">🛡 排查边界与兼容性风险</button>
              <button type="button" class="quick-chip" data-preset="请在不修改公共基础接口的前提下优化上述设计，尽量减少侵入性改动，并列出需要回归测试的核心场景。">🧩 最小侵入方案 + 回归清单</button>
            </div>
            <div style="display:flex;gap:8px;align-items:flex-end;">
              <textarea class="textarea" id="adminRefineInput" rows="2" style="min-height:56px;" placeholder="输入你的开发改进要求，例如：把导出逻辑拆到独立 Service，补充多语言资源键...（Ctrl+Enter 发送）"></textarea>
              <div style="display:flex;flex-direction:column;gap:4px;min-width:170px;">
                <select class="select" id="adminRefineModel" style="padding:4px 6px;font-size:12px;" title="选择阶段 1B 技术深化使用的模型">
                  ${refineModelOptionsHtml}
                </select>
                <button type="button" class="btn btn-primary btn-sm" id="btnSendRefine" style="height:30px;">AI 继续完善</button>
              </div>
            </div>
          </div>

          <div style="display:grid;grid-template-columns:1fr 200px 230px;gap:12px;">
            <div class="form-group">
              <label class="form-label">需求标题（将作为 Antigravity 会话标题）</label>
              <input type="text" class="input" id="refineTitle" value="${PortalMD.escapeHtml(r.title)}" />
            </div>
            <div class="form-group">
              <label class="form-label">所属需求文件夹</label>
              <select class="select" id="refineFolder">
                ${buildFolderOptionsHtml(r.folder_id || "", false)}
              </select>
            </div>
            <div class="form-group">
              <label class="form-label">阶段 2 实施模型（可任意指定）</label>
              <select class="select" id="refineModel">
                ${buildExecModelOptionsHtml(r.selected_model || "pro")}
              </select>
            </div>
          </div>

          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;padding:8px 10px;margin:-4px 0 12px;border:1px solid var(--border);border-radius:8px;background:var(--surface-subtle);">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <span style="font-size:12px;font-weight:600;color:var(--text-secondary);">快捷切档：</span>
              ${presetButtonsHtml}
            </div>
            <div style="font-size:11.5px;color:var(--text-muted);">
              ${rec?.reason ? `💡 ${PortalMD.escapeHtml(rec.reason)}` : ""}${statsHintHtml}
            </div>
          </div>

          <div class="form-group">
            <label class="form-label">需求修饰器（最终派发给 Antigravity 的完整执行指令，可自由增删修改）</label>
            <textarea class="textarea mono" id="refinePrompt" rows="15" style="line-height:1.55;">${PortalMD.escapeHtml(r.refined_prompt || "")}</textarea>
            <div class="form-hint">提示：上方「AI 技术方案深化」完成后可一键同步到此文本框；你也可以直接手改补充 Git 分支、代码规范或删减细节。</div>
          </div>

          ${gitIsolationSelectorHtml}

          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;padding-top:8px;border-top:1px solid var(--border);">
            <div style="display:flex;gap:8px;">
              <button class="btn" id="btnSaveDraft">保存草稿</button>
              <button class="btn btn-danger" id="btnOpenReject">退回需求</button>
            </div>
            <button class="btn btn-primary" id="btnApproveDispatch">
              ${r.agy_conversation_id ? "重新派发新会话到 Antigravity" : "审核通过并派发到 Antigravity"}
            </button>
          </div>
        </div>
      </div>
    `;

    renderRefineThread(data);

    pane.querySelectorAll(".btn-jump-req").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const rid = Number(btn.dataset.rid);
        if (!rid) return;
        state.filterStatus = "ALL";
        state.filterFolderId = "ALL";
        $("reqFilterPills")?.querySelectorAll(".filter-pill").forEach((p) => p.classList.toggle("active", p.dataset.status === "ALL"));
        if ($("reqFolderFilter")) $("reqFolderFilter").value = "ALL";
        await loadRequests();
        await loadRequestDetail(rid);
      });
    });

    pane.querySelectorAll(".msg-att-thumb").forEach((img) => {
      img.addEventListener("click", () => {
        $("lightboxImg").src = img.dataset.full;
        $("lightbox").classList.add("open");
      });
    });

    pane.querySelectorAll(".quick-chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        $("adminRefineInput").value = chip.dataset.preset;
        $("adminRefineInput").focus();
      });
    });

    function syncPresetButtonHighlights() {
      const cur = $("refineModel").value;
      pane.querySelectorAll(".btn-model-preset").forEach((b) => {
        b.classList.toggle("btn-primary", b.dataset.model === cur);
      });
    }

    pane.querySelectorAll(".btn-model-preset").forEach((btn) => {
      btn.addEventListener("click", () => {
        const targetModel = btn.dataset.model;
        const sel = $("refineModel");
        if (!Array.from(sel.options).some((o) => o.value === targetModel)) {
          const opt = document.createElement("option");
          opt.value = targetModel;
          opt.textContent = targetModel;
          sel.insertBefore(opt, sel.firstChild);
        }
        sel.value = targetModel;
        syncPresetButtonHighlights();
      });
    });
    $("refineModel").addEventListener("change", syncPresetButtonHighlights);

    async function sendAdminRefine() {
      const text = $("adminRefineInput").value.trim();
      if (!text) {
        toast("请输入需要 AI 进一步分析或改进的要求", "error");
        return;
      }
      $("btnSendRefine").disabled = true;
      try {
        await api(`/api/admin/requests/${r.id}/refine`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            instruction: text,
            model: $("adminRefineModel") ? $("adminRefineModel").value : "",
          }),
        });
        $("adminRefineInput").value = "";
        await loadRequestDetail(r.id);
      } catch (e) {
        toast(e.message, "error");
        $("btnSendRefine").disabled = false;
      }
    }

    $("btnSendRefine").addEventListener("click", sendAdminRefine);
    $("adminRefineInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
        e.preventDefault();
        sendAdminRefine();
      }
    });

    $("btnApplyLatestRefine").addEventListener("click", () => applyRefinementToPrompt(r.id, null));
    $("btnDetailDeleteReq").addEventListener("click", () => deleteRequest(r.id));
    $("btnJumpBindProject")?.addEventListener("click", () => switchTab("projects"));

    $("btnSaveDraft").addEventListener("click", async () => {
      try {
        await api(`/api/admin/requests/${r.id}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            title: $("refineTitle").value.trim(),
            folder_id: $("refineFolder").value || "",
            selected_model: $("refineModel").value,
            refined_prompt: $("refinePrompt").value,
          }),
        });
        toast("草稿已保存", "success");
        await loadFolders();
        await loadRequests(true);
      } catch (e) {
        toast(e.message, "error");
      }
    });

    // Git isolation selector interactions
    function syncGitIsolationUi() {
      const modeSel = $("gitIsoMode");
      if (!modeSel) return;
      const mode = modeSel.value;
      $("gitIsoDetailFields")?.classList.toggle("hidden", mode === "DIRECT");
      $("gitBranchBusyWarn")?.classList.toggle("hidden", !(mode === "BRANCH" && gp.main_repo_busy));

      const policySel = $("gitDirtyPolicy");
      if (policySel) {
        if (mode === "WORKTREE") {
          policySel.innerHTML = `
            <option value="IGNORE_FROM_BASE">忽略未提交代码，从基线分支拉出干净工作树（主目录不动，推荐）</option>
            <option value="CARRY_COPY">将当前未提交改动复制带入新工作树（主目录也保留）</option>
            <option value="STASH_FIRST">先 git stash 暂存主目录改动，再建干净工作树</option>
          `;
        } else if (mode === "BRANCH") {
          policySel.innerHTML = `
            <option value="CARRY_CHECKOUT">带入新分支（基于当前分支直接 checkout -b）</option>
            <option value="STASH_FIRST">先 git stash 暂存未提交代码，再切到基线分支新建</option>
            <option value="ABORT_IF_DIRTY">阻止派发（保留未提交改动，手工处理后再建）</option>
          `;
        }
      }
      const hintEl = $("gitIsoWorktreeHint");
      if (hintEl) {
        if (mode === "WORKTREE") {
          hintEl.innerHTML = `将创建独立工作树目录：<code>${PortalMD.escapeHtml(gp.suggested_worktree_path || "")}</code>，并自动指示 Antigravity 仅在该隔离目录内改动与验证。`;
        } else if (mode === "BRANCH") {
          hintEl.textContent = "将在主仓库原地创建并切换到该实验分支（若有其他任务正在使用主目录请改用 Worktree）。";
        }
      }
    }
    if ($("gitIsoMode")) {
      $("gitIsoMode").addEventListener("change", syncGitIsolationUi);
      syncGitIsolationUi();
    }

    $("btnRefreshGitDiff")?.addEventListener("click", () => loadRequestDetail(r.id));
    $("btnDiscardGitExp")?.addEventListener("click", async () => {
      if (!confirm(`确定废弃并删除实验分支「${r.git_branch}」及临时工作树吗？（代码改动将被丢弃，不可恢复）`)) return;
      try {
        await api(`/api/admin/requests/${r.id}/git-discard`, { method: "POST" });
        toast("已清理实验分支与临时工作树", "success");
        await loadRequestDetail(r.id);
      } catch (e) {
        toast(e.message, "error");
      }
    });
    $("btnQuickMergeGit")?.addEventListener("click", () => {
      $("btnMarkComplete")?.click();
    });

    $("btnApproveDispatch").addEventListener("click", async () => {
      const btn = $("btnApproveDispatch");
      const promptText = $("refinePrompt").value.trim();
      if (!promptText) {
        toast("执行指令不能为空", "error");
        return;
      }
      const gMode = $("gitIsoMode") ? $("gitIsoMode").value : "DIRECT";
      const gBranch = $("gitExpBranch") ? $("gitExpBranch").value.trim() : "";
      const confirmExtra = gMode === "WORKTREE"
        ? `\n\n将创建隔离工作树与分支「${gBranch}」供 AI 修改。`
        : gMode === "BRANCH"
        ? `\n\n将在主仓库新建并切换至分支「${gBranch}」供 AI 修改。`
        : "";
      if (!confirm(`确认审核通过并将请求 #${r.id} 派发到当前 Antigravity 桌面端立即执行？${confirmExtra}`)) return;
      btn.disabled = true;
      btn.textContent = "正在派发到 Antigravity...";
      try {
        const res = await api(`/api/admin/requests/${r.id}/approve`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            title: $("refineTitle").value.trim(),
            folder_id: $("refineFolder").value || "",
            selected_model: $("refineModel").value,
            refined_prompt: promptText,
            git_mode: gMode,
            git_base_branch: $("gitBaseBranch") ? $("gitBaseBranch").value : "",
            git_branch: gBranch,
            dirty_policy: $("gitDirtyPolicy") ? $("gitDirtyPolicy").value : "IGNORE_FROM_BASE",
          }),
        });
        toast(`派发成功！Antigravity 已创建新会话 (${res.request.agy_conversation_id.slice(0, 8)}...)`, "success");
        await refreshOverview();
        await loadFolders();
        await loadRequests();
        await loadRequestDetail(r.id);
      } catch (e) {
        toast(e.message, "error");
        btn.disabled = false;
        btn.textContent = "审核通过并派发到 Antigravity";
      }
    });

    $("btnOpenReject").addEventListener("click", () => {
      $("rejectReasonInput").value = "";
      const hasExp = (r.git_mode || "DIRECT") !== "DIRECT" && (r.git_merge_status || "") !== "MERGED" && (r.git_merge_status || "") !== "DISCARDED";
      $("rejectDiscardGitGroup")?.classList.toggle("hidden", !hasExp);
      if ($("rejectDiscardGit")) $("rejectDiscardGit").checked = hasExp;
      openModal("rejectModal");
    });

    $("btnSyncReq")?.addEventListener("click", async () => {
      try {
        await api(`/api/admin/requests/${r.id}/sync`, { method: "POST" });
        toast("已同步 Antigravity 最新状态", "success");
        await refreshOverview();
        await loadRequestDetail(r.id);
      } catch (e) {
        toast(e.message, "error");
      }
    });

    $("btnMarkComplete")?.addEventListener("click", async () => {
      $("completeNoteInput").value = "";
      const relSel = $("completeReleaseSelect");
      if (relSel) {
        relSel.innerHTML = `<option value="">（暂不归入版本）</option>`;
        try {
          const rData = await api(`/api/admin/releases?project_id=${encodeURIComponent(r.project_id)}&status=ALL`);
          const openRels = (rData.releases || []).filter((x) => x.status !== "RELEASED" || x.id === r.release_id);
          relSel.innerHTML += openRels
            .map((x) => `<option value="${x.id}" ${x.id === r.release_id ? "selected" : ""}>${PortalMD.escapeHtml(x.version)} ${x.title ? `- ${PortalMD.escapeHtml(x.title)}` : ""} (${x.status === "RELEASED" ? "已发布" : "规划/待发"})</option>`)
            .join("");
        } catch (_) {}
      }
      const hasUnmergedExp = (r.git_mode || "DIRECT") !== "DIRECT" && (r.git_merge_status || "") !== "MERGED" && (r.git_merge_status || "") !== "DISCARDED";
      $("completeMergeBox")?.classList.toggle("hidden", !hasUnmergedExp);
      if (hasUnmergedExp) {
        $("chkCompleteMergeGit").checked = true;
        $("completeMergeFields").classList.remove("hidden");
        $("completeMergeTarget").value = r.git_base_branch || "main";
        const jiraPart = r.jira_key ? `[${r.jira_key}] ` : "";
        $("completeMergeMsg").value = `feat(req#${r.id}): ${jiraPart}${r.title}`;
        $("chkCompleteCleanupGit").checked = true;
      }
      openModal("completeModal");
    });
  }

  // ---------- Tab 2: Requirement Folders & Change Logs (P4, Scoped to currentProjectId) ----------
  async function loadFolders(renderDetail = false) {
    const q = state.currentProjectId ? `?project_id=${encodeURIComponent(state.currentProjectId)}` : "";
    const data = await api(`/api/folders${q}`);
    state.folders = data.folders || [];
    const filterSel = $("reqFolderFilter");
    if (filterSel) {
      filterSel.innerHTML = buildFolderOptionsHtml(state.filterFolderId, true);
      filterSel.value = state.filterFolderId;
    }
    renderAdminFolderList();
    if (renderDetail && state.selectedFolderId) {
      const exists = state.folders.some((f) => f.id === state.selectedFolderId);
      if (exists) await loadAdminFolderDetail(state.selectedFolderId);
    }
  }

  function renderAdminFolderList() {
    const box = $("adminFolderList");
    if (!box) return;
    if (!state.folders.length) {
      box.innerHTML = `<div class="card"><div class="card-body" style="color:var(--text-muted);text-align:center;">暂无需求文件夹，点击右上角「+ 新建需求文件夹」创建</div></div>`;
      return;
    }
    box.innerHTML = state.folders
      .map((f) => {
        const active = f.id === state.selectedFolderId ? "active" : "";
        return `
          <div class="req-card ${active}" data-fid="${f.id}">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:6px;">
              <span style="font-weight:700;font-size:14px;">📁 ${PortalMD.escapeHtml(f.name)}</span>
              <div class="row-actions">
                <button type="button" class="icon-btn btn-af-edit" data-fid="${f.id}" title="编辑/改名">✎</button>
                <button type="button" class="icon-btn danger btn-af-del" data-fid="${f.id}" title="删除">🗑</button>
              </div>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:6px;">
              ${f.project_name ? `<span class="badge badge-project">${PortalMD.escapeHtml(f.project_name)}</span>` : `<span class="badge badge-muted">通用文件夹</span>`}
              <span class="badge badge-muted">会话 ${f.session_count || 0}</span>
              <span class="badge badge-muted">需求单 ${f.request_count || 0}</span>
              <span class="badge badge-folder">更改记录 ${f.log_count || 0}</span>
            </div>
            ${f.description ? `<div style="font-size:12px;color:var(--text-secondary);margin-bottom:4px;">${PortalMD.escapeHtml(f.description)}</div>` : ""}
            <div style="font-size:11.5px;color:var(--text-muted);">更新于 ${formatTime(f.updated_at)}</div>
          </div>
        `;
      })
      .join("");

    box.querySelectorAll(".req-card").forEach((el) => {
      el.addEventListener("click", (e) => {
        if (e.target.closest(".row-actions")) return;
        loadAdminFolderDetail(el.dataset.fid);
      });
    });

    box.querySelectorAll(".btn-af-edit").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        openAdminFolderModal(btn.dataset.fid);
      });
    });

    box.querySelectorAll(".btn-af-del").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const f = state.folders.find((x) => x.id === btn.dataset.fid);
        if (!confirm(`确定删除文件夹「${f?.name}」吗？（其下会话和需求单不会被删除，仅转为未分类；该文件夹手动记录将清空）`)) return;
        try {
          await api(`/api/folders/${btn.dataset.fid}`, { method: "DELETE" });
          if (state.selectedFolderId === btn.dataset.fid) {
            state.selectedFolderId = null;
            $("adminFolderDetail").innerHTML = `<div class="card"><div class="card-body" style="padding:48px 24px;text-align:center;color:var(--text-muted);">请选择左侧需求文件夹</div></div>`;
          }
          toast("文件夹已删除", "success");
          await loadFolders();
        } catch (err) {
          toast(err.message, "error");
        }
      });
    });
  }

  function openAdminFolderModal(folderId = "") {
    const sel = $("afmProjectId");
    sel.innerHTML =
      `<option value="">（通用 / 不限项目）</option>` +
      state.projects.map((p) => `<option value="${p.id}">${PortalMD.escapeHtml(p.name)}</option>`).join("");

    if (folderId) {
      const f = state.folders.find((x) => x.id === folderId);
      $("adminFolderModalTitle").textContent = "编辑需求文件夹";
      $("afmId").value = folderId;
      $("afmName").value = f?.name || "";
      sel.value = f?.project_id || "";
      $("afmDesc").value = f?.description || "";
    } else {
      $("adminFolderModalTitle").textContent = "新建需求文件夹";
      $("afmId").value = "";
      $("afmName").value = "";
      sel.value = state.currentProjectId || "";
      $("afmDesc").value = "";
    }
    openModal("adminFolderModal");
    setTimeout(() => $("afmName").focus(), 50);
  }

  async function loadAdminFolderDetail(folderId) {
    state.selectedFolderId = folderId;
    renderAdminFolderList();
    const pane = $("adminFolderDetail");
    pane.innerHTML = `<div class="card"><div class="card-body" style="color:var(--text-muted);">加载中...</div></div>`;
    try {
      const data = await api(`/api/folders/${folderId}`);
      const f = data.folder;
      const reqs = data.requests || [];
      const logs = data.change_logs || [];

      const reqsHtml = reqs.length
        ? `<table class="data-table" style="margin-bottom:18px;">
            <thead>
              <tr>
                <th style="width:70px;">编号</th>
                <th>需求标题</th>
                <th style="width:120px;">提报人</th>
                <th style="width:100px;">状态</th>
                <th style="width:120px;">更新时间</th>
                <th style="width:80px;">操作</th>
              </tr>
            </thead>
            <tbody>
              ${reqs
                .map(
                  (r) => `
                <tr>
                  <td><strong>#${r.id}</strong></td>
                  <td>
                    <div><strong>${PortalMD.escapeHtml(r.title)}</strong></div>
                    ${r.complete_note ? `<div style="font-size:12px;color:var(--success);">验收：${PortalMD.escapeHtml(r.complete_note)}</div>` : ""}
                  </td>
                  <td>${PortalMD.escapeHtml(r.requester_name)}</td>
                  <td>${statusBadge(r.status)}</td>
                  <td style="font-size:12px;color:var(--text-muted);">${formatTime(r.updated_at)}</td>
                  <td><button class="btn btn-sm btn-jump-req" data-rid="${r.id}">去审核台</button></td>
                </tr>
              `
                )
                .join("")}
            </tbody>
          </table>`
        : `<div style="font-size:13px;color:var(--text-muted);margin-bottom:18px;">暂无关联的需求单</div>`;

      const logsHtml = logs.length
        ? `<div class="timeline">
            ${logs
              .map((l) => {
                const dotCls =
                  l.status === "COMPLETED" ? "completed" : l.status === "REJECTED" ? "rejected" : l.status === "PENDING_REVIEW" ? "pending" : "";
                return `
                  <div class="timeline-item">
                    <span class="timeline-dot ${dotCls}"></span>
                    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:4px;">
                      <strong style="font-size:13.5px;">${PortalMD.escapeHtml(l.title)}</strong>
                      <div style="display:flex;align-items:center;gap:6px;">
                        ${statusBadge(l.status)}
                        <span style="font-size:11.5px;color:var(--text-muted);">${formatTime(l.created_at)}</span>
                        <button type="button" class="icon-btn danger btn-del-log" data-lid="${l.id}" title="删除该记录">🗑</button>
                      </div>
                    </div>
                    <div class="msg-text-plain" style="font-size:13px;color:var(--text-secondary);">${PortalMD.escapeHtml(l.change_summary)}</div>
                    <div style="display:flex;align-items:center;justify-content:space-between;margin-top:5px;font-size:11.5px;color:var(--text-muted);">
                      <span>${l.author ? `记录人：${PortalMD.escapeHtml(l.author)}` : ""}</span>
                      ${l.request_id ? `<a href="javascript:void(0)" class="btn-jump-req" data-rid="${l.request_id}">查看请求 #${l.request_id} →</a>` : ""}
                    </div>
                  </div>
                `;
              })
              .join("")}
          </div>`
        : `<div style="font-size:13px;color:var(--text-muted);">暂无更改记录。该文件夹下的需求提交、审核派发、退回、验收完成都会自动生成记录，也可点击右上角手动追加。</div>`;

      pane.innerHTML = `
        <div class="card">
          <div class="card-header">
            <div style="display:flex;align-items:center;gap:8px;">
              <span>📁 ${PortalMD.escapeHtml(f.name)}</span>
              ${f.project_name ? `<span class="badge badge-project">${PortalMD.escapeHtml(f.project_name)}</span>` : ""}
            </div>
            <div style="display:flex;gap:8px;">
              <button class="btn btn-sm" id="btnEditCurrentFolder">编辑文件夹</button>
              <button class="btn btn-primary btn-sm" id="btnOpenAddLog">+ 手动追加更改记录</button>
            </div>
          </div>
          <div class="card-body">
            ${f.description ? `<p style="margin:0 0 16px;color:var(--text-secondary);">${PortalMD.escapeHtml(f.description)}</p>` : ""}
            <div class="form-label">关联需求单（共 ${reqs.length} 条）</div>
            ${reqsHtml}
            <div class="form-label">每次相关需求的更改记录时间线（共 ${logs.length} 条）</div>
            ${logsHtml}
          </div>
        </div>
      `;

      $("btnEditCurrentFolder").addEventListener("click", () => openAdminFolderModal(f.id));
      $("btnOpenAddLog").addEventListener("click", () => {
        $("logTitle").value = "";
        $("logSummary").value = "";
        openModal("addLogModal");
      });

      pane.querySelectorAll(".btn-jump-req").forEach((el) => {
        el.addEventListener("click", async () => {
          const rid = Number(el.dataset.rid);
          state.filterStatus = "ALL";
          state.filterFolderId = "ALL";
          $("reqFilterPills").querySelectorAll(".filter-pill").forEach((p) => p.classList.toggle("active", p.dataset.status === "ALL"));
          switchTab("review");
          await loadRequests();
          await loadRequestDetail(rid);
        });
      });

      pane.querySelectorAll(".btn-del-log").forEach((btn) => {
        btn.addEventListener("click", async () => {
          if (!confirm("确定删除这条更改记录吗？")) return;
          try {
            await api(`/api/folders/${f.id}/logs/${btn.dataset.lid}`, { method: "DELETE" });
            toast("已删除更改记录", "success");
            await loadFolders(true);
          } catch (e) {
            toast(e.message, "error");
          }
        });
      });
    } catch (e) {
      pane.innerHTML = `<div class="alert-bar alert-danger">${PortalMD.escapeHtml(e.message)}</div>`;
    }
  }

  // ---------- Tab 3: Projects ----------
  async function loadProjects() {
    const data = await api("/api/admin/projects");
    state.projects = data.projects || [];
    const enabled = state.projects.filter((p) => Boolean(p.enabled));
    if (state.currentProjectId && !enabled.some((p) => p.id === state.currentProjectId)) {
      state.currentProjectId = pickInitialProjectId();
    }
    renderProjectsTable();
    renderSidebarProjects();
    if (state.navMode === "project") {
      if (!state.currentProjectId) {
        await selectGlobalTab("projects");
      } else {
        renderContextBanners();
      }
    }
  }

  function renderProjectsTable() {
    const tbody = $("projectsTbody");
    if (!state.projects.length) {
      tbody.innerHTML = `<tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:24px;">暂无项目，点击上方「扫描本地代码目录」快速导入</td></tr>`;
      return;
    }
    tbody.innerHTML = state.projects
      .map(
        (p) => `
      <tr>
        <td><strong>${PortalMD.escapeHtml(p.name)}</strong></td>
        <td class="mono" style="font-size:12px;word-break:break-all;">${PortalMD.escapeHtml(p.local_path)}</td>
        <td class="mono" style="font-size:12px;">
          ${p.antigravity_project_id ? `<span class="badge badge-completed">${PortalMD.escapeHtml(p.antigravity_project_id)}</span>` : `<span style="color:var(--text-muted);">未绑定</span>`}
        </td>
        <td style="font-size:12.5px;color:var(--text-secondary);">
          <div>${PortalMD.escapeHtml(p.description || "-")}</div>
          <div style="margin-top:4px;display:flex;gap:4px;flex-wrap:wrap;">
            ${p.has_custom_prompt ? `<span class="badge badge-dispatched" style="font-size:11px;">专属Prompt</span>` : ""}
            ${p.skill_count > 0 ? `<span class="badge badge-acceptance" style="font-size:11px;">${p.skill_count} 个Skill</span>` : ""}
          </div>
        </td>
        <td>
          <label class="switch">
            <input type="checkbox" class="chk-proj-enabled" data-pid="${p.id}" ${p.enabled ? "checked" : ""} />
            <span class="slider"></span>
          </label>
        </td>
        <td>
          <div style="display:flex;gap:5px;flex-wrap:wrap;">
            ${p.enabled ? `<button class="btn btn-primary btn-sm btn-enter-proj" data-pid="${p.id}">进入工作区 →</button>` : ""}
            <button class="btn btn-sm btn-proj-prompts" data-pid="${p.id}">Prompt/Skill</button>
            <button class="btn btn-sm btn-edit-proj" data-pid="${p.id}">编辑</button>
            <button class="btn btn-danger btn-sm btn-del-proj" data-pid="${p.id}">删除</button>
          </div>
        </td>
      </tr>
    `
      )
      .join("");

    tbody.querySelectorAll(".chk-proj-enabled").forEach((el) => {
      el.addEventListener("change", async () => {
        try {
          await api(`/api/admin/projects/${el.dataset.pid}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: el.checked }),
          });
          toast(el.checked ? "已启用该项目（可在用户管理中分配给用户）" : "已停用该项目", "success");
          await loadProjects();
        } catch (e) {
          toast(e.message, "error");
          el.checked = !el.checked;
        }
      });
    });

    tbody.querySelectorAll(".btn-enter-proj").forEach((btn) => {
      btn.addEventListener("click", () => selectProject(btn.dataset.pid, "review"));
    });

    tbody.querySelectorAll(".btn-proj-prompts").forEach((btn) => {
      btn.addEventListener("click", () => selectProject(btn.dataset.pid, "config"));
    });

    tbody.querySelectorAll(".btn-edit-proj").forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = state.projects.find((x) => x.id === btn.dataset.pid);
        if (!p) return;
        $("projectModalTitle").textContent = "编辑项目";
        $("editProjectId").value = p.id;
        $("pmName").value = p.name;
        $("pmPath").value = p.local_path;
        $("pmAgyId").value = p.antigravity_project_id || "";
        $("pmDesc").value = p.description || "";
        $("pmEnabled").checked = Boolean(p.enabled);
        openModal("projectModal");
      });
    });

    tbody.querySelectorAll(".btn-del-proj").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const p = state.projects.find((x) => x.id === btn.dataset.pid);
        if (!confirm(`确定删除项目「${p?.name}」及其关联的讨论记录吗？（不会删除本地代码文件）`)) return;
        try {
          await api(`/api/admin/projects/${btn.dataset.pid}`, { method: "DELETE" });
          toast("项目已删除", "success");
          await loadProjects();
        } catch (e) {
          toast(e.message, "error");
        }
      });
    });
  }

  async function discoverAgyProjects() {
    $("agyDiscoverPanel").classList.remove("hidden");
    $("agyDiscoverBody").innerHTML = `<div style="color:var(--text-muted);">正在读取当前 Antigravity 桌面端的项目会话记录...</div>`;
    try {
      const data = await api("/api/admin/projects/discover-agy");
      const items = data.antigravity_projects || [];
      if (!items.length) {
        $("agyDiscoverBody").innerHTML = `<div style="color:var(--text-muted);">未从当前 Antigravity 会话中发现带 projectId 的项目。</div>`;
        return;
      }
      const projOpts = state.projects
        .map((p) => `<option value="${p.id}">${PortalMD.escapeHtml(p.name)} (${PortalMD.escapeHtml(p.local_path)})</option>`)
        .join("");

      $("agyDiscoverBody").innerHTML = `
        <table class="data-table">
          <thead>
            <tr>
              <th>Antigravity Project ID</th>
              <th>历史会话标题参考（用于识别是哪个项目）</th>
              <th>绑定状态 / 快速绑定</th>
            </tr>
          </thead>
          <tbody>
            ${items
              .map(
                (it) => `
              <tr>
                <td class="mono" style="font-size:12px;">
                  <div><strong>${PortalMD.escapeHtml(it.project_id)}</strong></div>
                  <div style="color:var(--text-muted);font-size:11px;">${it.conversation_count} 个会话</div>
                </td>
                <td style="font-size:12.5px;">
                  ${(it.sample_titles || []).map((t) => `<div>• ${PortalMD.escapeHtml(t)}</div>`).join("") || "-"}
                </td>
                <td>
                  ${
                    it.bound_project
                      ? `<span class="badge badge-completed" style="margin-bottom:6px;">已绑定：${PortalMD.escapeHtml(it.bound_project.name)}</span>`
                      : ""
                  }
                  <div style="display:flex;gap:6px;align-items:center;">
                    <select class="select sel-bind-target" data-agyid="${PortalMD.escapeHtml(it.project_id)}" style="font-size:12.5px;padding:5px 8px;">
                      <option value="">-- 选择要绑定的本地项目 --</option>
                      ${projOpts}
                    </select>
                    <button class="btn btn-primary btn-sm btn-do-bind" data-agyid="${PortalMD.escapeHtml(it.project_id)}">绑定</button>
                  </div>
                </td>
              </tr>
            `
              )
              .join("")}
          </tbody>
        </table>
      `;

      $("agyDiscoverBody").querySelectorAll(".btn-do-bind").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const agyId = btn.dataset.agyid;
          const sel = $("agyDiscoverBody").querySelector(`.sel-bind-target[data-agyid="${agyId}"]`);
          const targetId = sel?.value;
          if (!targetId) {
            toast("请先选择要绑定的本地项目", "error");
            return;
          }
          try {
            await api(`/api/admin/projects/${targetId}`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ antigravity_project_id: agyId, enabled: true }),
            });
            toast("已成功绑定并开放该项目！", "success");
            await loadProjects();
            await discoverAgyProjects();
          } catch (e) {
            toast(e.message, "error");
          }
        });
      });
    } catch (e) {
      $("agyDiscoverBody").innerHTML = `<div class="alert-bar alert-danger">${PortalMD.escapeHtml(e.message)}</div>`;
    }
  }

  async function scanLocalProjects() {
    $("localScanPanel").classList.remove("hidden");
    $("localScanBody").innerHTML = `<div style="color:var(--text-muted);">正在扫描目录...</div>`;
    try {
      const data = await api("/api/admin/projects/scan-local");
      state.localCandidates = data.candidates || [];
      if (!state.localCandidates.length) {
        $("localScanBody").innerHTML = `<div style="color:var(--text-muted);">未在扫描根目录下发现子目录（可在「系统设置」中配置扫描根目录）。</div>`;
        return;
      }
      $("localScanBody").innerHTML = `
        <div style="font-size:12.5px;color:var(--text-muted);margin-bottom:8px;">
          扫描根目录：${(data.scan_roots || []).map((r) => `<code>${PortalMD.escapeHtml(r)}</code>`).join("、")}
        </div>
        <div style="display:grid;grid-template-columns:repeat(auto-fill, minmax(300px, 1fr));gap:8px;">
          ${state.localCandidates
            .map(
              (c, idx) => `
            <label style="display:flex;align-items:flex-start;gap:8px;padding:8px 10px;border:1px solid var(--border);border-radius:8px;background:${c.already_imported ? "#f8fafc" : "#fff"};cursor:pointer;">
              <input type="checkbox" class="chk-local-import" data-idx="${idx}" ${c.already_imported ? "disabled" : "checked"} style="margin-top:3px;" />
              <div style="min-width:0;">
                <div style="font-weight:600;font-size:13px;">
                  ${PortalMD.escapeHtml(c.name)}
                  ${c.already_imported ? `<span class="badge badge-muted" style="margin-left:4px;">已导入</span>` : ""}
                </div>
                <div class="mono" style="font-size:11px;color:var(--text-muted);word-break:break-all;">${PortalMD.escapeHtml(c.local_path)}</div>
                ${(c.hints || []).length ? `<div style="font-size:11.5px;color:var(--primary);margin-top:2px;">${c.hints.join(" / ")}</div>` : ""}
              </div>
            </label>
          `
            )
            .join("")}
        </div>
      `;
    } catch (e) {
      $("localScanBody").innerHTML = `<div class="alert-bar alert-danger">${PortalMD.escapeHtml(e.message)}</div>`;
    }
  }

  // ---------- Per-Project Custom Prompts & Skills ----------
  const PROMPT_TEMPLATES = {
    scope:
      "【省 Token 检索范围约束】\n- 仅检索核心业务目录（如 Views/、ViewModels/、Services/、Protocols/），切勿遍历 bin/、obj/、packages/、docs/、自动生成代码或历史备份目录。\n- 优先通过文件名/关键词精准定位，最多阅读最相关的 3~6 个文件后即整理方案。",
    biz:
      "【业务术语与输出精简要求】\n- 常见业务映射：（请填写本项目特有的业务术语缩写与对应模块说明，例如状态码、专有名词等）。\n- 方案回复保持精炼清晰，总字数尽量控制在 500 字以内，避免重复复述用户原话。",
    arch:
      "【技术深化架构索引】\n- 核心入口/架构说明：（请填写本项目核心模块目录与入口文件）\n- 数据流/协议层位置：（请填写协议或数据库访问所在目录）\n- 优先检查是否已有现成工具类可复用，避免重复造轮子。",
    exec:
      "【实施编码与验证规范】\n- 严禁修改公共底层库或无关模块，保持最小改动范围。\n- 修改完成后仅编译当前变更涉及的工程并运行相关单元测试，避免执行全量耗时任务。",
    release:
      "【.NET 项目版本打包与自动递增规范】\n1. 版本号递增规则：\n   - 若本次打包仅包含「Bug修复 / 界面优化」，将主工程 `.csproj` 中的 `<Version>`、`<AssemblyVersion>`、`<FileVersion>` 修订号（Patch，第三位）自动 +1；\n   - 若包含「新增功能」，次版本号（Minor，第二位）+1 且修订号归 0。\n2. 变更日志：如仓库存在 `CHANGELOG.md`，在顶部补充本版本号、日期及需求清单。\n3. 打包验证：执行 `dotnet build -c Release`（或对应 `dotnet publish` 命令）确认无报错，输出最终产物目录与修改文件清单。",
  };

  let ppmState = {
    projectId: "",
    customSkills: [],
    boundSkills: [],
    discoveredSkills: [],
  };

  function switchPpmTab(mode) {
    const isP = mode === "prompts";
    $("ppmPanePrompts").classList.toggle("hidden", !isP);
    $("ppmPaneSkills").classList.toggle("hidden", isP);
    $("ppmTabPrompts").classList.toggle("btn-primary", isP);
    $("ppmTabSkills").classList.toggle("btn-primary", !isP);
  }

  async function loadProjectConfig(projectId, initialTab = "prompts") {
    try {
      if (!state.cliModels || !state.cliModels.length) {
        await loadCliModels(false);
      }
      const data = await api(`/api/admin/projects/${projectId}/prompts`);
      const pObj = state.projects.find((x) => x.id === projectId) || data.project || {};
      if ($("pcName")) $("pcName").value = pObj.name || "";
      if ($("pcPath")) $("pcPath").value = pObj.local_path || "";
      if ($("pcAgyId")) $("pcAgyId").value = pObj.antigravity_project_id || "";
      if ($("pcDesc")) $("pcDesc").value = pObj.description || "";
      if ($("pcEnabled")) $("pcEnabled").checked = Boolean(pObj.enabled);

      ppmState = {
        projectId,
        customSkills: data.custom_skills || [],
        boundSkills: Array.isArray(data.bound_skills) ? [...data.bound_skills] : [],
        discoveredSkills: [],
      };
      $("ppmProjectId").value = projectId;
      $("ppmModalTitle").textContent = `项目专属 Prompt 与 Skill 配置：${data.project.name}`;
      $("ppmPlanPrompt").value = data.plan_prompt || "";
      $("ppmRefinePrompt").value = data.refine_prompt || "";
      $("ppmExecPrompt").value = data.exec_prompt || "";
      if ($("ppmReleasePrompt")) $("ppmReleasePrompt").value = data.release_prompt || "";

      const planSel = $("ppmDefaultPlanModel");
      const execSel = $("ppmDefaultExecModel");
      const mList = state.cliModels || [];
      planSel.innerHTML =
        `<option value="">跟随全局设置</option>` +
        mList.map((m) => `<option value="${PortalMD.escapeHtml(m.id)}">${PortalMD.escapeHtml(m.label)}</option>`).join("");
      if (data.default_plan_model && !mList.some((m) => m.id === data.default_plan_model)) {
        planSel.innerHTML += `<option value="${PortalMD.escapeHtml(data.default_plan_model)}">${PortalMD.escapeHtml(data.default_plan_model)}</option>`;
      }
      planSel.value = data.default_plan_model || "";

      execSel.innerHTML = `<option value="">跟随全局设置 / 智能推荐</option>` + buildExecModelOptionsHtml(data.default_exec_model || "");
      execSel.value = data.default_exec_model || "";

      $("ppmSkillEditor").classList.add("hidden");
      $("ppmDiscoveredSkillsBox").classList.add("hidden");
      renderCustomSkillsList();
      renderBoundSkillsBox();
      switchPpmTab(initialTab);
    } catch (e) {
      toast(e.message, "error");
    }
  }

  function openProjectPromptModal(projectId, initialTab = "prompts") {
    return selectProject(projectId, "config", initialTab);
  }

  function renderCustomSkillsList() {
    const box = $("ppmCustomSkillsList");
    const stageLabel = { ALL: "全流程", PLAN: "仅方案阶段", EXEC: "仅实施阶段", RELEASE: "仅版本打包" };
    if (!ppmState.customSkills.length) {
      box.innerHTML = `<div style="padding:12px;text-align:center;border:1px dashed var(--border);border-radius:8px;color:var(--text-muted);font-size:12.5px;">该项目尚未创建自定义 Skill，点击右上角「+ 新建项目 Skill」即可添加领域规范或省 Token 索引。</div>`;
      return;
    }
    box.innerHTML = ppmState.customSkills
      .map(
        (sk) => `
      <div style="border:1px solid var(--border);border-radius:8px;padding:10px 12px;margin-bottom:8px;background:${sk.enabled ? "#fff" : "#f8fafc"};">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <strong>${PortalMD.escapeHtml(sk.name)}</strong>
            <span class="badge badge-dispatched" style="font-size:11px;">${stageLabel[sk.stages] || sk.stages}</span>
            ${sk.enabled ? `<span class="badge badge-completed" style="font-size:11px;">已启用</span>` : `<span class="badge badge-muted" style="font-size:11px;">已停用</span>`}
          </div>
          <div style="display:flex;gap:6px;">
            <button type="button" class="btn btn-sm btn-ps-toggle" data-sid="${sk.id}">${sk.enabled ? "停用" : "启用"}</button>
            <button type="button" class="btn btn-sm btn-ps-edit" data-sid="${sk.id}">编辑</button>
            <button type="button" class="btn btn-danger btn-sm btn-ps-del" data-sid="${sk.id}">删除</button>
          </div>
        </div>
        ${sk.description ? `<div style="font-size:12px;color:var(--text-secondary);margin-top:4px;">${PortalMD.escapeHtml(sk.description)}</div>` : ""}
        <div class="mono" style="font-size:11px;color:var(--text-muted);margin-top:4px;white-space:pre-wrap;max-height:60px;overflow:hidden;">${PortalMD.escapeHtml((sk.content || "").slice(0, 220))}${(sk.content || "").length > 220 ? "..." : ""}</div>
      </div>
    `
      )
      .join("");

    box.querySelectorAll(".btn-ps-toggle").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const sk = ppmState.customSkills.find((x) => x.id === btn.dataset.sid);
        if (!sk) return;
        try {
          const res = await api(`/api/admin/projects/${ppmState.projectId}/skills/${sk.id}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: !sk.enabled }),
          });
          ppmState.customSkills = ppmState.customSkills.map((x) => (x.id === sk.id ? res.skill : x));
          renderCustomSkillsList();
          loadProjects();
        } catch (e) {
          toast(e.message, "error");
        }
      });
    });

    box.querySelectorAll(".btn-ps-edit").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sk = ppmState.customSkills.find((x) => x.id === btn.dataset.sid);
        if (!sk) return;
        $("psEditId").value = sk.id;
        $("psName").value = sk.name;
        $("psStages").value = sk.stages || "ALL";
        $("psDesc").value = sk.description || "";
        $("psContent").value = sk.content || "";
        $("ppmSkillEditor").classList.remove("hidden");
        $("psName").focus();
      });
    });

    box.querySelectorAll(".btn-ps-del").forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (!confirm("确定删除该自定义 Skill 吗？")) return;
        try {
          await api(`/api/admin/projects/${ppmState.projectId}/skills/${btn.dataset.sid}`, { method: "DELETE" });
          ppmState.customSkills = ppmState.customSkills.filter((x) => x.id !== btn.dataset.sid);
          renderCustomSkillsList();
          loadProjects();
          toast("已删除 Skill", "success");
        } catch (e) {
          toast(e.message, "error");
        }
      });
    });
  }

  function renderBoundSkillsBox() {
    const box = $("ppmBoundSkillsBox");
    if (!ppmState.boundSkills.length) {
      box.innerHTML = `<div style="font-size:12px;color:var(--text-muted);">暂未绑定外部 SKILL.md（点击右侧「扫描可用 Skill」从仓库或本机 Antigravity 中勾选）。</div>`;
      return;
    }
    box.innerHTML = ppmState.boundSkills
      .map(
        (b, idx) => `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:6px 10px;border:1px solid #bfdbfe;background:#eff6ff;border-radius:6px;margin-bottom:6px;font-size:12.5px;">
        <div style="min-width:0;">
          <strong>${PortalMD.escapeHtml(b.name)}</strong>
          ${b.scope ? `<span class="badge badge-muted" style="margin-left:4px;font-size:10.5px;">${PortalMD.escapeHtml(b.scope)}</span>` : ""}
          <div class="mono" style="font-size:11px;color:var(--text-muted);word-break:break-all;">${PortalMD.escapeHtml(b.path)}</div>
        </div>
        <button type="button" class="btn btn-sm btn-unbind-sk" data-idx="${idx}">解绑</button>
      </div>
    `
      )
      .join("");

    box.querySelectorAll(".btn-unbind-sk").forEach((btn) => {
      btn.addEventListener("click", () => {
        ppmState.boundSkills.splice(Number(btn.dataset.idx), 1);
        renderBoundSkillsBox();
        if (ppmState.discoveredSkills.length) renderDiscoveredSkills();
      });
    });
  }

  function renderDiscoveredSkills() {
    const box = $("ppmDiscoveredSkillsBox");
    box.classList.remove("hidden");
    if (!ppmState.discoveredSkills.length) {
      box.innerHTML = `<div style="font-size:12px;color:var(--text-muted);padding:8px;">未在项目仓库或本机目录扫描到可用的 SKILL.md。</div>`;
      return;
    }
    const boundSet = new Set(ppmState.boundSkills.map((b) => (b.path || "").toLowerCase()));
    box.innerHTML = ppmState.discoveredSkills
      .map((s, idx) => {
        const checked = boundSet.has((s.path || "").toLowerCase());
        return `
          <label style="display:flex;align-items:flex-start;gap:8px;padding:6px 8px;border-bottom:1px solid var(--border);cursor:pointer;font-size:12.5px;">
            <input type="checkbox" class="chk-disc-skill" data-idx="${idx}" ${checked ? "checked" : ""} style="margin-top:3px;" />
            <div style="min-width:0;">
              <div>
                <strong>${PortalMD.escapeHtml(s.name)}</strong>
                <span class="badge badge-muted" style="margin-left:4px;font-size:10.5px;">${PortalMD.escapeHtml(s.scope)}</span>
              </div>
              ${s.description ? `<div style="font-size:11.5px;color:var(--text-secondary);">${PortalMD.escapeHtml(s.description.slice(0, 140))}</div>` : ""}
              <div class="mono" style="font-size:10.5px;color:var(--text-muted);word-break:break-all;">${PortalMD.escapeHtml(s.path)}</div>
            </div>
          </label>
        `;
      })
      .join("");

    box.querySelectorAll(".chk-disc-skill").forEach((chk) => {
      chk.addEventListener("change", () => {
        const item = ppmState.discoveredSkills[Number(chk.dataset.idx)];
        if (!item) return;
        const low = item.path.toLowerCase();
        if (chk.checked) {
          if (!ppmState.boundSkills.some((b) => (b.path || "").toLowerCase() === low)) {
            ppmState.boundSkills.push({
              name: item.name,
              path: item.path,
              description: item.description || "",
              scope: item.scope || "",
            });
          }
        } else {
          ppmState.boundSkills = ppmState.boundSkills.filter((b) => (b.path || "").toLowerCase() !== low);
        }
        renderBoundSkillsBox();
      });
    });
  }

  // ---------- Tab: Version / Release Management ----------
  const REL_STATUS_META = {
    PLANNING: { label: "规划中", cls: "badge-pending" },
    READY: { label: "待发布", cls: "badge-dispatched" },
    RELEASED: { label: "已发布", cls: "badge-completed" },
  };
  let releaseState = {
    releases: [],
    selectedReleaseId: null,
    currentDetail: null,
    notesKind: "user",
  };

  async function loadReleases(renderDetail = false) {
    const pid = state.currentProjectId || "";
    const st = $("relStatusFilter").value || "ALL";
    const data = await api(`/api/admin/releases?project_id=${encodeURIComponent(pid)}&status=${encodeURIComponent(st)}`);
    releaseState.releases = data.releases || [];
    renderReleaseList();
    if (renderDetail && releaseState.selectedReleaseId && releaseState.releases.some((r) => r.id === releaseState.selectedReleaseId)) {
      await loadReleaseDetail(releaseState.selectedReleaseId);
    } else if (renderDetail && releaseState.releases.length && !releaseState.selectedReleaseId) {
      await loadReleaseDetail(releaseState.releases[0].id);
    }
  }

  function renderReleaseList() {
    const box = $("releaseList");
    if (!releaseState.releases.length) {
      box.innerHTML = `<div class="card"><div class="card-body" style="color:var(--text-muted);text-align:center;">暂无版本记录，点击右上角「+ 新建版本 / 打包需求」开始打包</div></div>`;
      return;
    }
    box.innerHTML = releaseState.releases
      .map((r) => {
        const sm = REL_STATUS_META[r.status] || { label: r.status, cls: "badge-muted" };
        const active = r.id === releaseState.selectedReleaseId ? "active" : "";
        const tot = Number(r.total_requests || 0);
        const done = Number(r.completed_requests || 0);
        const pct = tot ? Math.round((done / tot) * 100) : 0;
        return `
          <div class="req-card ${active}" data-relid="${r.id}">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:6px;">
              <span style="font-weight:700;font-size:14px;">🏷 ${PortalMD.escapeHtml(r.version)}</span>
              <span class="badge ${sm.cls}">${sm.label}</span>
            </div>
            ${r.title ? `<div style="font-size:13px;font-weight:600;margin-bottom:5px;">${PortalMD.escapeHtml(r.title)}</div>` : ""}
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:6px;">
              <span class="badge badge-project">${PortalMD.escapeHtml(r.project_name)}</span>
              ${r.git_tag ? `<span class="badge badge-dispatched mono" style="font-size:11px;">tag: ${PortalMD.escapeHtml(r.git_tag)}</span>` : ""}
            </div>
            <div style="margin-bottom:6px;">
              <div style="display:flex;justify-content:space-between;font-size:11.5px;color:var(--text-muted);margin-bottom:3px;">
                <span>需求验收进度</span>
                <strong>${done} / ${tot} (${pct}%)</strong>
              </div>
              <div style="height:5px;background:#e2e8f0;border-radius:999px;overflow:hidden;">
                <div style="width:${pct}%;height:100%;background:${pct === 100 && tot > 0 ? "#10b981" : "#2563eb"};"></div>
              </div>
            </div>
            <div style="display:flex;justify-content:space-between;font-size:11.5px;color:var(--text-muted);">
              <span>${r.released_at ? `发布于 ${formatTime(r.released_at)}` : `创建于 ${formatTime(r.created_at)}`}</span>
              ${r.git_commit ? `<span class="mono">${PortalMD.escapeHtml(r.git_commit)}</span>` : ""}
            </div>
          </div>
        `;
      })
      .join("");

    box.querySelectorAll(".req-card").forEach((el) => {
      el.addEventListener("click", () => loadReleaseDetail(el.dataset.relid));
    });
  }

  async function loadReleaseDetail(releaseId) {
    releaseState.selectedReleaseId = releaseId;
    renderReleaseList();
    const pane = $("releaseDetailPane");
    pane.innerHTML = `<div class="card"><div class="card-body" style="color:var(--text-muted);">加载版本详情中...</div></div>`;
    try {
      const data = await api(`/api/admin/releases/${releaseId}`);
      releaseState.currentDetail = data;
      renderReleaseDetail(data);
    } catch (e) {
      pane.innerHTML = `<div class="alert-bar alert-danger">${PortalMD.escapeHtml(e.message)}</div>`;
    }
  }

  function renderReleaseDetail(data) {
    const r = data.release;
    const reqs = data.requests || [];
    const git = data.git || {};
    const sm = REL_STATUS_META[r.status] || { label: r.status, cls: "badge-muted" };
    const tot = reqs.length;
    const done = reqs.filter((x) => x.status === "COMPLETED").length;
    const pct = tot ? Math.round((done / tot) * 100) : 0;
    const notesText = releaseState.notesKind === "dev" ? (data.notes?.dev_notes || "") : (data.notes?.user_notes || "");

    const rulesPrompt = (data.release_prompt || "").trim();
    const relSkills = data.release_skills || [];
    const rulesHtml =
      rulesPrompt || relSkills.length
        ? `<div style="border:1px solid #bfdbfe;background:#f8fbff;border-radius:8px;padding:10px 12px;margin-bottom:14px;">
             <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px;">
               <strong style="font-size:13px;color:var(--primary);">📦 本项目版本打包规则（已自动注入下方打包指令）</strong>
               <button type="button" class="btn btn-sm" id="btnRelEditProjRules">配置打包 Prompt/Skill</button>
             </div>
             ${rulesPrompt ? `<div style="font-size:12.5px;color:var(--text-secondary);white-space:pre-wrap;margin-bottom:${relSkills.length ? "6px" : "0"};">${PortalMD.escapeHtml(rulesPrompt)}</div>` : ""}
             ${
               relSkills.length
                 ? `<div style="display:flex;gap:5px;flex-wrap:wrap;align-items:center;font-size:12px;">
                      <span style="color:var(--text-muted);">启用 Skill：</span>
                      ${relSkills.map((sk) => `<span class="badge badge-acceptance">${PortalMD.escapeHtml(sk.name)}</span>`).join("")}
                    </div>`
                 : ""
             }
           </div>`
        : `<div class="alert-bar alert-warning" style="margin-bottom:14px;font-size:12.5px;">
             <span>该项目尚未配置专属「版本打包 Prompt / Skill」（例如 .NET Bug 修复自动将版本号 +1、更新 CHANGELOG 等规则）。</span>
             <button type="button" class="btn btn-sm" id="btnRelEditProjRules">去配置打包规则</button>
           </div>`;

    const reqRowsHtml = reqs.length
      ? reqs
          .map(
            (it) => `
          <tr>
            <td><a href="javascript:void(0)" class="rel-jump-req" data-rid="${it.id}" style="font-weight:600;">#${it.id} ${PortalMD.escapeHtml(it.title)}</a></td>
            <td><span class="badge badge-muted">${PortalMD.escapeHtml(it.req_type)}</span></td>
            <td style="font-size:12px;">${it.jira_key ? `<code>${PortalMD.escapeHtml(it.jira_key)}</code>` : "-"}</td>
            <td style="font-size:12px;">${PortalMD.escapeHtml(it.requester_name)}</td>
            <td>${statusBadge(it.status)}</td>
          </tr>
        `
          )
          .join("")
      : `<tr><td colspan="5" style="text-align:center;color:var(--text-muted);padding:16px;">暂未绑定需求单，点击右上角「编辑版本与需求」勾选打包</td></tr>`;

    const pane = $("releaseDetailPane");
    const gp = data.git_preflight || {};
    const gd = data.git_diff || {};

    // Git active experiment status card (when already dispatched on WORKTREE or BRANCH)
    let gitExpStatusHtml = "";
    if (gd.isolated) {
      const mLabel = gd.mode === "WORKTREE" ? "独立工作树 (Worktree)" : "独立分支 (Branch)";
      const mergeBadge =
        gd.merge_status === "MERGED"
          ? `<span class="badge badge-completed">✓ 已合入 ${PortalMD.escapeHtml(gd.base_branch || "主分支")} (${PortalMD.escapeHtml(gd.merge_commit || "")})</span>`
          : gd.merge_status === "DISCARDED"
          ? `<span class="badge badge-muted">已废弃清理</span>`
          : `<span class="badge badge-pending">待验收合并 → ${PortalMD.escapeHtml(gd.base_branch || "")}</span>`;
      const canOperateExp = gd.merge_status !== "MERGED" && gd.merge_status !== "DISCARDED";
      gitExpStatusHtml = `
        <div style="margin-bottom:14px;padding:10px 12px;border:1px solid #c7d2fe;background:#eef2ff;border-radius:8px;font-size:12.5px;">
          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:6px;">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <strong style="color:var(--indigo);">🧪 实验性代码隔离环境：${mLabel}</strong>
              <span class="badge badge-dispatched mono">${PortalMD.escapeHtml(gd.branch)}</span>
              ${mergeBadge}
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              <button type="button" class="btn btn-sm" id="btnRefreshGitDiff">刷新变更</button>
              ${
                canOperateExp
                  ? `<button type="button" class="btn btn-success btn-sm" id="btnQuickMergeGit">合并回主分支</button>
                     <button type="button" class="btn btn-danger btn-sm" id="btnDiscardGitExp">废弃实验环境</button>`
                  : ""
              }
            </div>
          </div>
          ${gd.worktree_path ? `<div style="margin-bottom:4px;">工作树路径：<code class="mono">${PortalMD.escapeHtml(gd.worktree_path)}</code></div>` : ""}
          ${gd.stash_ref ? `<div style="margin-bottom:4px;color:var(--text-secondary);">派发前主目录未提交代码已自动 Stash 保护（<code>${PortalMD.escapeHtml(gd.stash_ref)}</code>）。</div>` : ""}
          ${
            gd.workspace_exists
              ? `<div style="color:var(--text-secondary);">
                   领先基线提交：<strong>${gd.commits_ahead || 0}</strong> 次 · 工作区未提交文件：<strong>${gd.dirty_count || 0}</strong> 个
                 </div>
                 ${gd.diff_stat ? `<pre class="mono" style="margin:6px 0 0;padding:6px 8px;background:#fff;border:1px solid var(--border);border-radius:6px;font-size:11px;max-height:110px;overflow:auto;">${PortalMD.escapeHtml(gd.diff_stat)}</pre>` : ""}`
              : ""
          }
        </div>
      `;
    }

    // Git isolation selector card (before dispatch or when re-dispatching)
    let gitIsolationSelectorHtml = "";
    if (gp.is_git) {
      const branchOpts = (gp.branches || [])
        .map((b) => `<option value="${PortalMD.escapeHtml(b)}" ${b === gp.default_base_branch ? "selected" : ""}>${PortalMD.escapeHtml(b)}</option>`)
        .join("");
      const curMode = r.git_mode && r.git_mode !== "DIRECT" ? r.git_mode : "DIRECT";
      const dirtyWarn = gp.dirty
        ? `<div class="alert-bar alert-warning" style="margin:8px 0 0;padding:7px 10px;font-size:12px;">
             <div>
               <strong>⚠ 检测到主目录当前有 ${gp.dirty_count} 个未提交文件</strong>（当前分支：<code>${PortalMD.escapeHtml(gp.current_branch)}</code>）
               <div class="mono" style="font-size:11px;margin-top:3px;color:var(--text-secondary);max-height:56px;overflow:auto;">
                 ${(gp.dirty_files || []).slice(0, 8).map((f) => `${PortalMD.escapeHtml(f.status)} ${PortalMD.escapeHtml(f.path)}`).join("<br>")}
                 ${gp.dirty_count > 8 ? "<br>..." : ""}
               </div>
             </div>
           </div>`
        : `<div style="font-size:12px;color:#059669;margin-top:6px;">✓ 主仓库当前工作区干净（分支：<code>${PortalMD.escapeHtml(gp.current_branch)}@${PortalMD.escapeHtml(gp.current_commit)}</code>）</div>`;

      const busyWarn = gp.main_repo_busy
        ? `<div class="alert-bar alert-danger hidden" id="gitBranchBusyWarn" style="margin-top:8px;padding:7px 10px;font-size:12px;">
             <span>⚠ 该项目主目录当前有其他正在运行中的 AI 任务，禁止原地切分支，请使用「新建独立工作树 (Worktree)」。</span>
           </div>`
        : "";

      gitIsolationSelectorHtml = `
        <div style="margin-bottom:14px;padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:var(--surface-subtle);">
          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;">
            <strong style="font-size:13px;">🌿 实验性需求代码隔离策略（派发前可选择新建分支或工作树）</strong>
            <select class="select" id="gitIsoMode" style="width:270px;padding:4px 8px;font-size:12.5px;">
              <option value="DIRECT" ${curMode === "DIRECT" ? "selected" : ""}>直接修改当前工作区（常规需求）</option>
              <option value="WORKTREE" ${curMode === "WORKTREE" ? "selected" : ""}>新建独立工作树 Worktree（推荐实验性/并发）</option>
              <option value="BRANCH" ${curMode === "BRANCH" ? "selected" : ""}>原地新建并切换分支 Branch</option>
            </select>
          </div>
          ${dirtyWarn}
          ${busyWarn}
          <div id="gitIsoDetailFields" class="${curMode === "DIRECT" ? "hidden" : ""}" style="margin-top:10px;padding-top:10px;border-top:1px dashed var(--border);">
            <div style="display:grid;grid-template-columns:180px 1fr 1fr;gap:10px;">
              <div class="form-group" style="margin-bottom:0;">
                <label class="form-label">基线/合并目标分支</label>
                <select class="select" id="gitBaseBranch">${branchOpts}</select>
              </div>
              <div class="form-group" style="margin-bottom:0;">
                <label class="form-label">新建实验分支名</label>
                <input type="text" class="input mono" id="gitExpBranch" value="${PortalMD.escapeHtml(r.git_branch || gp.suggested_branch || "")}" />
              </div>
              <div class="form-group ${gp.dirty ? "" : "hidden"}" id="gitDirtyPolicyGroup" style="margin-bottom:0;">
                <label class="form-label">未提交代码处理方式</label>
                <select class="select" id="gitDirtyPolicy"></select>
              </div>
            </div>
            <div class="form-hint" id="gitIsoWorktreeHint" style="margin-top:6px;"></div>
          </div>
        </div>
      `;
    }

    pane.innerHTML = `
      <div class="card">
        <div class="card-header">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <span style="font-size:16px;font-weight:800;">🏷 ${PortalMD.escapeHtml(r.version)}</span>
            <span class="badge badge-project">${PortalMD.escapeHtml(r.project_name)}</span>
            <span class="badge ${sm.cls}">${sm.label}</span>
            ${r.git_tag ? `<span class="badge badge-dispatched mono">Git Tag: ${PortalMD.escapeHtml(r.git_tag)}</span>` : ""}
            ${r.git_commit ? `<span class="badge badge-muted mono">${PortalMD.escapeHtml(r.git_branch || "")}@${PortalMD.escapeHtml(r.git_commit)}</span>` : ""}
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            ${
              r.status !== "RELEASED"
                ? `<button class="btn btn-success btn-sm" id="btnOpenPublishRel">🚀 确认发布并打 Git Tag</button>`
                : !r.git_tag
                ? `<button class="btn btn-primary btn-sm" id="btnOpenTagOnlyRel">🏷 补打本地 Git Tag</button>`
                : ""
            }
            <button class="btn btn-sm" id="btnEditRel">编辑版本与需求</button>
            <button class="btn btn-danger btn-sm" id="btnDelRel">删除</button>
          </div>
        </div>
        <div class="card-body">
          ${r.title || r.description || r.artifact_path ? `
            <div style="margin-bottom:12px;font-size:13px;color:var(--text-secondary);">
              ${r.title ? `<div><strong>版本主题：</strong>${PortalMD.escapeHtml(r.title)}</div>` : ""}
              ${r.description ? `<div style="margin-top:3px;"><strong>说明：</strong>${PortalMD.escapeHtml(r.description)}</div>` : ""}
              ${r.artifact_path ? `<div style="margin-top:3px;"><strong>产物路径：</strong><code class="mono">${PortalMD.escapeHtml(r.artifact_path)}</code></div>` : ""}
            </div>
          ` : ""}

          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;padding:8px 12px;margin-bottom:14px;border:1px solid var(--border);border-radius:8px;background:var(--surface-subtle);font-size:12.5px;">
            <div>验收进度：<strong>${done} / ${tot}</strong>（${pct}%） · 累计消耗 Token：<strong>${fmtTok(data.total_tokens)}</strong></div>
            <div>
              ${
                git.is_git
                  ? `本地仓库：<code class="mono">${PortalMD.escapeHtml(git.branch)}@${PortalMD.escapeHtml(git.commit)}</code>${git.latest_tag ? ` · 最近 Tag：<code>${PortalMD.escapeHtml(git.latest_tag)}</code>` : ""}${git.dirty ? ` <span class="badge badge-pending" style="font-size:10.5px;">工作区有未提交改动</span>` : ""}`
                  : `<span style="color:var(--text-muted);">非 Git 仓库</span>`
              }
            </div>
          </div>

          ${rulesHtml}

          <!-- Bundled Requirements -->
          <div style="margin-bottom:16px;">
            <div class="form-label">本版本包含的需求单（共 ${tot} 条）</div>
            <table class="data-table" style="border:1px solid var(--border);border-radius:8px;overflow:hidden;">
              <thead>
                <tr>
                  <th>需求单</th>
                  <th style="width:95px;">类型</th>
                  <th style="width:110px;">Jira</th>
                  <th style="width:90px;">提报人</th>
                  <th style="width:95px;">状态</th>
                </tr>
              </thead>
              <tbody>${reqRowsHtml}</tbody>
            </table>
          </div>

          <!-- Antigravity Release Packaging Dispatch -->
          <details style="margin-bottom:16px;border:1px solid var(--border);border-radius:8px;padding:10px 12px;background:var(--surface-subtle);" ${r.agy_conversation_id ? "open" : ""}>
            <summary style="cursor:pointer;font-weight:700;font-size:13.5px;color:var(--indigo);">
              🤖 派发给 Antigravity 自动改版本号 / 生成打包产物（按本项目打包规则执行）
              ${r.agy_conversation_id ? `<span class="badge badge-dispatched" style="margin-left:6px;">已派发 ${PortalMD.escapeHtml(r.agy_conversation_id.slice(0, 8))}</span>` : ""}
            </summary>
            <div style="margin-top:10px;">
              <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px;flex-wrap:wrap;">
                <span style="font-size:12px;color:var(--text-muted);">下方指令已自动合并「本次需求清单 + 项目专属打包 Prompt + RELEASE Skill」，可自由编辑后派发。</span>
                <button type="button" class="btn btn-sm" id="btnResetPackPrompt">按最新规则重新生成指令</button>
              </div>
              <textarea class="textarea mono" id="relPackPrompt" rows="8" style="font-size:12px;">${PortalMD.escapeHtml(r.pack_prompt || data.fresh_pack_prompt || "")}</textarea>
              <div style="display:flex;align-items:center;justify-content:flex-end;gap:10px;margin-top:8px;flex-wrap:wrap;">
                <span style="font-size:12px;color:var(--text-muted);">自动使用系统「轻量省钱」模型执行打包</span>
                <button type="button" class="btn btn-primary btn-sm" id="btnDispatchReleasePack">派发到 Antigravity 执行版本打包</button>
              </div>
            </div>
          </details>

          <!-- Auto-generated Release Notes -->
          <div>
            <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:8px;">
              <div style="display:flex;align-items:center;gap:6px;">
                <strong style="font-size:13.5px;">自动生成发版说明（Release Notes）</strong>
                <button type="button" class="btn btn-sm ${releaseState.notesKind === "user" ? "btn-primary" : ""}" id="btnNotesUser">对外 / 提测版</button>
                <button type="button" class="btn btn-sm ${releaseState.notesKind === "dev" ? "btn-primary" : ""}" id="btnNotesDev">研发归档版</button>
              </div>
              <div style="display:flex;gap:6px;">
                <button type="button" class="btn btn-sm" id="btnCopyReleaseNotes">📋 一键复制</button>
                <button type="button" class="btn btn-sm" id="btnExportReleaseNotes">⬇ 导出 .md</button>
              </div>
            </div>
            <textarea class="textarea mono" id="relNotesPreview" rows="10" readonly style="background:#f8fafc;font-size:12.5px;">${PortalMD.escapeHtml(notesText)}</textarea>
          </div>
        </div>
      </div>
    `;

    $("btnRelEditProjRules")?.addEventListener("click", () => selectProject(r.project_id, "config", "prompts"));
    $("btnEditRel")?.addEventListener("click", () => openReleaseModal(r, reqs.map((x) => x.id)));
    $("btnDelRel")?.addEventListener("click", async () => {
      if (!confirm(`确定删除版本「${r.version}」吗？（不会删除已关联的需求单，仅解除版本关联）`)) return;
      try {
        await api(`/api/admin/releases/${r.id}`, { method: "DELETE" });
        toast("版本已删除", "success");
        releaseState.selectedReleaseId = null;
        $("releaseDetailPane").innerHTML = `<div class="card"><div class="card-body" style="padding:48px 24px;text-align:center;color:var(--text-muted);">请选择左侧版本</div></div>`;
        await loadReleases(false);
      } catch (e) {
        toast(e.message, "error");
      }
    });

    $("btnOpenPublishRel")?.addEventListener("click", () => openPublishModal(r, git, false));
    $("btnOpenTagOnlyRel")?.addEventListener("click", () => openPublishModal(r, git, true));

    $("btnResetPackPrompt")?.addEventListener("click", () => {
      $("relPackPrompt").value = data.fresh_pack_prompt || "";
      toast("已按最新需求清单和项目打包规则重新生成指令");
    });

    $("btnDispatchReleasePack")?.addEventListener("click", async () => {
      const btn = $("btnDispatchReleasePack");
      btn.disabled = true;
      btn.textContent = "派发中...";
      try {
        const res = await api(`/api/admin/releases/${r.id}/dispatch-pack`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            pack_prompt: $("relPackPrompt").value,
          }),
        });
        toast(`版本打包任务已派发（模型：${res.selected_model || "轻量模型"}）`, "success");
        await loadReleaseDetail(r.id);
      } catch (e) {
        toast(e.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "派发到 Antigravity 执行版本打包";
      }
    });

    $("btnNotesUser")?.addEventListener("click", () => {
      releaseState.notesKind = "user";
      renderReleaseDetail(data);
    });
    $("btnNotesDev")?.addEventListener("click", () => {
      releaseState.notesKind = "dev";
      renderReleaseDetail(data);
    });
    $("btnCopyReleaseNotes")?.addEventListener("click", async () => {
      const ok = await copyText($("relNotesPreview").value);
      toast(ok ? "已复制发版说明到剪贴板" : "复制失败，请手动复制", ok ? "success" : "error");
    });
    $("btnExportReleaseNotes")?.addEventListener("click", () => {
      window.open(`/api/admin/releases/${r.id}/export?kind=${releaseState.notesKind}`, "_blank");
    });

    pane.querySelectorAll(".rel-jump-req").forEach((a) => {
      a.addEventListener("click", async () => {
        const rid = Number(a.dataset.rid);
        state.filterStatus = "ALL";
        $("reqFilterPills").querySelectorAll(".filter-pill").forEach((p) => p.classList.toggle("active", p.dataset.status === "ALL"));
        switchTab("review");
        await loadRequests();
        await loadRequestDetail(rid);
      });
    });
  }

  async function loadReleaseModalCandidates(projectId, preCheckedIds = null, includeReleaseId = "") {
    const box = $("rmCandidatesList");
    const hint = $("rmVersionHint");
    const rulesBox = $("rmProjectRulesBox");
    box.innerHTML = `<div style="color:var(--text-muted);font-size:12.5px;padding:8px;">正在加载候选需求单...</div>`;
    try {
      const data = await api(`/api/admin/releases/candidates?project_id=${encodeURIComponent(projectId)}&include_release_id=${encodeURIComponent(includeReleaseId)}`);
      const cands = data.candidates || [];
      const sug = data.suggestion || {};
      if (!includeReleaseId && sug.suggested_version && !$("rmVersion").dataset.userEdited) {
        $("rmVersion").value = sug.suggested_version;
      }
      hint.textContent = sug.reason ? `💡 智能版本建议：${sug.reason}（上个版本：${sug.last_version || "无"}）` : "";

      if ((data.release_prompt || "").trim()) {
        rulesBox.textContent = `📦 本项目已配置的打包规则提示：\n${data.release_prompt.trim()}`;
        rulesBox.classList.remove("hidden");
      } else {
        rulesBox.classList.add("hidden");
      }

      if (!cands.length) {
        box.innerHTML = `<div style="color:var(--text-muted);font-size:12.5px;padding:12px;text-align:center;">该项目暂无未打包的需求单</div>`;
        return;
      }
      const checkedSet = preCheckedIds !== null ? new Set(preCheckedIds.map(Number)) : null;
      box.innerHTML = cands
        .map((c) => {
          const isChk = checkedSet !== null ? checkedSet.has(Number(c.id)) : c.status === "COMPLETED";
          return `
            <label style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:6px 8px;border-bottom:1px solid var(--border);cursor:pointer;font-size:12.5px;">
              <div style="display:flex;align-items:center;gap:8px;min-width:0;">
                <input type="checkbox" class="chk-rm-req" value="${c.id}" data-status="${c.status}" ${isChk ? "checked" : ""} />
                <span style="font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">#${c.id} ${PortalMD.escapeHtml(c.title)}</span>
              </div>
              <div style="display:flex;align-items:center;gap:5px;flex-shrink:0;">
                <span class="badge badge-muted" style="font-size:10.5px;">${PortalMD.escapeHtml(c.req_type)}</span>
                ${statusBadge(c.status)}
              </div>
            </label>
          `;
        })
        .join("");
    } catch (e) {
      box.innerHTML = `<div class="alert-bar alert-danger">${PortalMD.escapeHtml(e.message)}</div>`;
    }
  }

  async function openReleaseModal(existing = null, existingReqIds = null) {
    await loadProjects();
    const sel = $("rmProjectId");
    const enabledProjs = state.projects.filter((p) => p.enabled);
    const list = enabledProjs.length ? enabledProjs : state.projects;
    if (!list.length) {
      toast("请先在「多项目管理」中导入项目", "error");
      return;
    }
    sel.innerHTML = list.map((p) => `<option value="${p.id}">${PortalMD.escapeHtml(p.name)}</option>`).join("");
    $("rmVersion").dataset.userEdited = "";
    if (existing) {
      $("releaseModalTitle").textContent = `编辑版本：${existing.version}`;
      $("rmId").value = existing.id;
      sel.value = existing.project_id;
      sel.disabled = true;
      $("rmVersion").value = existing.version;
      $("rmStatus").value = existing.status || "PLANNING";
      $("rmTitle").value = existing.title || "";
      $("rmArtifactPath").value = existing.artifact_path || "";
      $("rmDesc").value = existing.description || "";
      openModal("releaseModal");
      await loadReleaseModalCandidates(existing.project_id, existingReqIds || [], existing.id);
    } else {
      $("releaseModalTitle").textContent = "新建版本并打包需求";
      $("rmId").value = "";
      sel.disabled = false;
      if (state.currentProjectId && list.some((p) => p.id === state.currentProjectId)) {
        sel.value = state.currentProjectId;
      }
      $("rmVersion").value = "";
      $("rmStatus").value = "PLANNING";
      $("rmTitle").value = "";
      $("rmArtifactPath").value = "";
      $("rmDesc").value = "";
      openModal("releaseModal");
      await loadReleaseModalCandidates(sel.value, null, "");
    }
  }

  function openPublishModal(rel, git, tagOnly = false) {
    $("pubReleaseId").value = rel.id;
    $("pubTagOnly").value = tagOnly ? "1" : "0";
    $("pubModalTitle").textContent = tagOnly ? `补打本地 Git Tag：${rel.version}` : `确认发布版本并打本地 Git Tag：${rel.version}`;
    $("btnConfirmPublishRelease").textContent = tagOnly ? "立即打本地 Tag" : "确认发布";
    $("pubCreateGitTag").checked = true;
    $("pubCreateGitTag").disabled = tagOnly;
    $("pubTagName").value = rel.version;
    $("pubTagMsg").value = `Release ${rel.version}${rel.title ? `: ${rel.title}` : ""}`;
    $("pubArtifactPath").value = rel.artifact_path || "";
    $("pubArtifactGroup").classList.toggle("hidden", tagOnly);

    const infoBox = $("pubGitInfoBox");
    if (git && git.is_git) {
      infoBox.className = `alert-bar ${git.dirty ? "alert-warning" : "alert-info"}`;
      infoBox.innerHTML = `<span>当前本地仓库分支：<code>${PortalMD.escapeHtml(git.branch)}</code> · Commit：<code>${PortalMD.escapeHtml(git.commit)}</code>${git.dirty ? "<br>⚠ 提醒：本地工作区存在未提交改动，建议先确认后再打 Tag。" : ""}</span>`;
    } else {
      infoBox.className = "alert-bar alert-warning";
      infoBox.innerHTML = `<span>未检测到本地 Git 仓库（${PortalMD.escapeHtml(git?.error || "")}），如需仅发布不打 Tag，请取消勾选下方选项。</span>`;
      if (!tagOnly) $("pubCreateGitTag").checked = false;
    }
    openModal("publishReleaseModal");
  }

  // ---------- Tab: Token Analytics ----------
  async function loadTokenAnalytics() {
    const projSel = $("tokProjectFilter");
    const curProj = state.pendingTokProjectFilter !== null ? state.pendingTokProjectFilter : projSel.value;
    state.pendingTokProjectFilter = null;
    projSel.innerHTML =
      `<option value="">全部项目</option>` +
      state.projects.map((p) => `<option value="${p.id}">${PortalMD.escapeHtml(p.name)}</option>`).join("");
    if (curProj && state.projects.some((p) => p.id === curProj)) projSel.value = curProj;

    const days = $("tokDaysFilter").value || "30";
    const pid = projSel.value || "";
    try {
      const data = await api(`/api/admin/tokens/analytics?days=${encodeURIComponent(days)}&project_id=${encodeURIComponent(pid)}`);
      renderTokenAnalytics(data);
    } catch (e) {
      toast(e.message, "error");
    }
  }

  function renderTokenAnalytics(data) {
    const ov = data.overview || {};
    const bs = ov.by_stage || {};
    const st1a = bs.USER_PLAN?.total_tokens || 0;
    const st1b = bs.ADMIN_REFINE?.total_tokens || 0;
    const st2 = bs.DESKTOP_EXEC?.total_tokens || 0;

    $("tokKpiGrid").innerHTML = `
      <div class="card"><div class="card-body">
        <div style="font-size:12px;color:var(--text-muted);">总消耗 Tokens</div>
        <div style="font-size:24px;font-weight:800;color:var(--primary);margin:4px 0;">${fmtTok(ov.total_tokens)}</div>
        <div style="font-size:11.5px;color:var(--text-secondary);">方案 ${fmtTok(st1a)} · 深化 ${fmtTok(st1b)} · 实施 ${fmtTok(st2)}</div>
      </div></div>
      <div class="card"><div class="card-body">
        <div style="font-size:12px;color:var(--text-muted);">平均单需求消耗</div>
        <div style="font-size:24px;font-weight:800;margin:4px 0;">${fmtTok(ov.avg_per_item)}</div>
        <div style="font-size:11.5px;color:var(--text-secondary);">覆盖 ${ov.item_count || 0} 条需求 · ${ov.turns || 0} 次模型轮次</div>
      </div></div>
      <div class="card"><div class="card-body">
        <div style="font-size:12px;color:var(--text-muted);">输入缓存命中率</div>
        <div style="font-size:24px;font-weight:800;color:#059669;margin:4px 0;">${ov.cache_hit_rate || 0}%</div>
        <div style="font-size:11.5px;color:var(--text-secondary);">缓存读 ${fmtTok(ov.cache_read_tokens)} / 新输入 ${fmtTok(ov.input_tokens)}</div>
      </div></div>
      <div class="card"><div class="card-body">
        <div style="font-size:12px;color:var(--text-muted);">输出 Tokens &amp; 累计耗时</div>
        <div style="font-size:24px;font-weight:800;margin:4px 0;">${fmtTok(ov.output_tokens)}</div>
        <div style="font-size:11.5px;color:var(--text-secondary);">思考 ${fmtTok(ov.thinking_tokens)} · 总耗时 ${fmtDur(ov.duration_seconds)}</div>
      </div></div>
    `;

    // By project
    const pRows = data.by_project || [];
    $("tokByProjectTbody").innerHTML = pRows.length
      ? pRows
          .map(
            (p) => `
          <tr>
            <td><strong>${PortalMD.escapeHtml(p.project_name)}</strong></td>
            <td>${p.request_count}</td>
            <td>${fmtTok(p.user_plan_tokens)}</td>
            <td>${fmtTok(p.admin_refine_tokens)}</td>
            <td>${fmtTok(p.desktop_exec_tokens)}</td>
            <td><strong style="color:var(--primary);">${fmtTok(p.total_tokens)}</strong></td>
            <td>${p.cache_hit_rate}%</td>
            <td>
              ${p.has_custom_prompt ? `<span class="badge badge-dispatched" style="font-size:11px;">专属Prompt</span>` : `<span style="color:var(--text-muted);font-size:11.5px;">未配Prompt</span>`}
              ${p.skill_count > 0 ? `<span class="badge badge-acceptance" style="font-size:11px;margin-left:3px;">${p.skill_count} Skill</span>` : ""}
            </td>
            <td>
              ${p.project_id ? `<button class="btn btn-primary btn-sm btn-tok-opt-proj" data-pid="${p.project_id}">配置 Prompt/Skill</button>` : "-"}
            </td>
          </tr>
        `
          )
          .join("")
      : `<tr><td colspan="9" style="text-align:center;color:var(--text-muted);padding:20px;">暂无 Token 记录（发起方案或点击右上角「回扫历史实施日志」即可采集）</td></tr>`;

    $("tokByProjectTbody").querySelectorAll(".btn-tok-opt-proj").forEach((btn) => {
      btn.addEventListener("click", () => selectProject(btn.dataset.pid, "config"));
    });

    const renderMiniList = (elId, items, nameKey, extraFn) => {
      const el = $(elId);
      if (!items || !items.length) {
        el.innerHTML = `<div style="color:var(--text-muted);font-size:12.5px;padding:12px 0;text-align:center;">暂无数据</div>`;
        return;
      }
      const maxVal = Math.max(...items.map((x) => x.total_tokens || 0), 1);
      el.innerHTML = items
        .slice(0, 10)
        .map((it) => {
          const pct = Math.max(4, Math.round(((it.total_tokens || 0) / maxVal) * 100));
          return `
            <div style="margin-bottom:9px;">
              <div style="display:flex;justify-content:space-between;font-size:12.5px;gap:6px;">
                <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:600;" title="${PortalMD.escapeHtml(it[nameKey])}">${PortalMD.escapeHtml(it[nameKey])}</span>
                <span style="white-space:nowrap;color:var(--primary);font-weight:700;">${fmtTok(it.total_tokens)} <span style="color:var(--text-muted);font-weight:400;font-size:11px;">${extraFn(it)}</span></span>
              </div>
              <div style="height:5px;background:#e2e8f0;border-radius:999px;margin-top:3px;overflow:hidden;">
                <div style="width:${pct}%;height:100%;background:linear-gradient(90deg,#2563eb,#6366f1);"></div>
              </div>
            </div>
          `;
        })
        .join("");
    };

    renderMiniList("tokByUserBox", data.by_user, "requester_name", (u) => `(${u.calls}次)`);
    renderMiniList("tokByModelBox", data.by_model, "model", (m) => `(缓存${m.cache_hit_rate}%)`);
    renderMiniList("tokByTypeBox", data.by_req_type, "req_type", (t) => `(${t.calls}次)`);

    // Top items
    const items = data.top_items || [];
    $("tokTopItemsTbody").innerHTML = items.length
      ? items
          .map(
            (it) => `
          <tr>
            <td>
              ${
                it.request_id
                  ? `<a href="javascript:void(0)" class="tok-jump-req" data-rid="${it.request_id}" style="font-weight:600;">#${it.request_id} ${PortalMD.escapeHtml(it.title)}</a>`
                  : `<span>${PortalMD.escapeHtml(it.title)}</span>`
              }
              <div style="font-size:11px;color:var(--text-muted);">${PortalMD.escapeHtml(it.req_type)} · ${(it.models || []).slice(0, 2).map((m) => PortalMD.escapeHtml(m)).join(", ")}</div>
            </td>
            <td style="font-size:12px;">${PortalMD.escapeHtml(it.project_name)}</td>
            <td style="font-size:12px;">${PortalMD.escapeHtml(it.requester_name)}</td>
            <td>${fmtTok(it.user_plan_tokens)}</td>
            <td>${fmtTok(it.admin_refine_tokens)}</td>
            <td>${fmtTok(it.desktop_exec_tokens)}</td>
            <td><strong style="color:var(--primary);">${fmtTok(it.total_tokens)}</strong></td>
            <td>${it.cache_hit_rate}%</td>
            <td style="font-size:12px;">${fmtDur(it.duration_seconds)}</td>
          </tr>
        `
          )
          .join("")
      : `<tr><td colspan="9" style="text-align:center;color:var(--text-muted);padding:20px;">暂无数据</td></tr>`;

    $("tokTopItemsTbody").querySelectorAll(".tok-jump-req").forEach((a) => {
      a.addEventListener("click", async () => {
        const rid = Number(a.dataset.rid);
        state.filterStatus = "ALL";
        $("reqFilterPills").querySelectorAll(".filter-pill").forEach((p) => p.classList.toggle("active", p.dataset.status === "ALL"));
        switchTab("review");
        await loadRequests();
        await loadRequestDetail(rid);
      });
    });
  }

  // ---------- Tab 4: Settings ----------
  function populatePlanModelSelect(models, selectedValue) {
    const sel = $("setPlanModel");
    const list = normalizeModels(models);
    state.cliModels = list;
    if (selectedValue && !list.some((m) => m.id === selectedValue)) {
      list.unshift({ id: selectedValue, label: selectedValue });
    }
    sel.innerHTML =
      `<option value="">默认（跟随 agy CLI 默认）</option>` +
      list
        .map((m) => `<option value="${PortalMD.escapeHtml(m.id)}">${PortalMD.escapeHtml(m.label)}</option>`)
        .join("");
    sel.value = selectedValue || "";
  }

  function populateExecModelSelect(selectedValue) {
    const sel = $("setExecModel");
    sel.innerHTML = buildExecModelOptionsHtml(selectedValue || "pro");
    sel.value = selectedValue || "pro";
  }

  async function loadSettings() {
    const data = await api("/api/admin/settings");
    const s = data.settings;
    const agy = data.antigravity;
    const urls = data.lan_urls || [];
    const cliModels = data.cli_models || [];

    $("lanUrlsBody").innerHTML = urls.length
      ? urls
          .map(
            (u) => `
          <div style="display:flex;align-items:center;justify-content:space-between;padding:8px 10px;border:1px solid var(--border);border-radius:8px;margin-bottom:8px;">
            <div class="mono" style="font-size:13px;">${PortalMD.escapeHtml(u)}</div>
            <button class="btn btn-sm btn-copy-url" data-url="${PortalMD.escapeHtml(u)}">复制用户访问地址</button>
          </div>
        `
          )
          .join("") +
        `<div class="form-hint">若内网用户无法访问，请以管理员身份在 PowerShell 执行放行端口：<br><code class="mono">New-NetFirewallRule -DisplayName "Antigravity-Requirement-Portal" -Direction Inbound -Protocol TCP -LocalPort ${s.port} -Action Allow</code></div>`
      : `<div style="color:var(--text-muted);">未检测到局域网 IP，可使用 <code>http://localhost:${s.port}</code></div>`;

    $("lanUrlsBody").querySelectorAll(".btn-copy-url").forEach((btn) => {
      btn.addEventListener("click", () => {
        navigator.clipboard?.writeText(btn.dataset.url);
        toast(`已复制：${btn.dataset.url}`, "success");
      });
    });

    $("connDetailBox").innerHTML = agy.connected
      ? `<div class="alert-bar alert-info" style="margin:0;"><span><span class="dot dot-green"></span> &nbsp;${PortalMD.escapeHtml(agy.message)}（<code>${PortalMD.escapeHtml(agy.ls_address)}</code>）</span></div>`
      : `<div class="alert-bar alert-danger" style="margin:0;"><span><span class="dot dot-red"></span> &nbsp;${PortalMD.escapeHtml(agy.message)}</span></div>`;

    $("setLsAddr").value = s.ls_address || "";
    $("setCsrfToken").value = "";
    $("setScanRoots").value = (s.scan_roots || []).join("\n");
    $("setMaxConc").value = s.max_concurrent_plans || 2;
    $("setPlanTimeout").value = s.plan_timeout_seconds || 300;
    populatePlanModelSelect(cliModels, s.default_plan_model || "");
    populateExecModelSelect(s.default_exec_model || "pro");
    $("setPresetLight").innerHTML = buildExecModelOptionsHtml(s.model_preset_light || "gemini-4-hydrogen-medium");
    $("setPresetLight").value = s.model_preset_light || "gemini-4-hydrogen-medium";
    $("setPresetBalanced").innerHTML = buildExecModelOptionsHtml(s.model_preset_balanced || "gemini-4-carbon-medium");
    $("setPresetBalanced").value = s.model_preset_balanced || "gemini-4-carbon-medium";
    $("setPresetHeavy").innerHTML = buildExecModelOptionsHtml(s.model_preset_heavy || "gemini-4-neon-high");
    $("setPresetHeavy").value = s.model_preset_heavy || "gemini-4-neon-high";
    $("setAutoRecModel").checked = s.auto_select_recommended_model !== false;
    $("setAgyBin").value = s.agy_binary || "agy";

    // Jira settings
    $("jiraBaseUrl").value = s.jira_base_url || "";
    $("jiraAuthType").value = s.jira_auth_type || "basic";
    $("jiraUsername").value = s.jira_username || "";
    $("jiraPassword").value = "";
    $("jiraToken").value = "";
    $("jiraCookie").value = "";
    $("jiraFetchComments").checked = s.jira_fetch_comments !== false;
    $("jiraFetchAttachments").checked = s.jira_fetch_attachments !== false;
    toggleJiraAuthInputs();
    $("jiraTestResult").textContent = s.jira_secret_configured ? "当前已配置 Jira 服务端凭证（可点击「测试拉取」验证）。" : "当前未配置 Jira 服务端凭证（可在此填写，或直接使用 Chrome/Edge 插件免密推送）。";
  }

  function toggleJiraAuthInputs() {
    const t = $("jiraAuthType").value;
    $("jiraAuthBasicBox").classList.toggle("hidden", t !== "basic");
    $("jiraAuthBearerBox").classList.toggle("hidden", t !== "bearer");
    $("jiraAuthCookieBox").classList.toggle("hidden", t !== "cookie");
  }

  // ---------- Tab: Users & Project Permissions ----------
  const USER_STATUS_META = {
    PENDING: { label: "待审核", cls: "badge-pending" },
    ACTIVE: { label: "正常", cls: "badge-completed" },
    REJECTED: { label: "已拒绝", cls: "badge-rejected" },
    DISABLED: { label: "已停用", cls: "badge-muted" },
  };

  async function loadUsers() {
    const data = await api(`/api/admin/users?status=${encodeURIComponent(state.userFilterStatus)}`);
    state.users = data.users || [];
    const uc = data.counts || {};
    if ($("ucntTotal")) $("ucntTotal").textContent = uc.TOTAL || 0;
    if ($("ucntActive")) $("ucntActive").textContent = uc.ACTIVE || 0;
    if ($("ucntInactive")) $("ucntInactive").textContent = (uc.REJECTED || 0) + (uc.DISABLED || 0) + (uc.PENDING || 0);
    renderUsersTable();
  }

  function renderProjectMatrix(containerEl, assignedList = []) {
    const map = {};
    for (const p of assignedList || []) {
      map[p.project_id || p.id] = Boolean(p.is_project_admin);
    }
    if (!state.projects.length) {
      containerEl.innerHTML = `<div style="color:var(--text-muted);font-size:12.5px;">暂无可用项目，请先到「多项目管理」扫描导入项目。</div>`;
      return;
    }
    containerEl.innerHTML = state.projects
      .map((p) => {
        const hasAccess = Object.prototype.hasOwnProperty.call(map, p.id);
        const isAdmin = Boolean(map[p.id]);
        return `
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:7px 8px;border-bottom:1px solid var(--border);">
            <div>
              <strong>${PortalMD.escapeHtml(p.name)}</strong>
              ${p.enabled ? "" : `<span class="badge badge-muted" style="margin-left:4px;font-size:11px;">未启用</span>`}
            </div>
            <div style="display:flex;align-items:center;gap:14px;font-size:12.5px;">
              <label style="display:flex;align-items:center;gap:5px;cursor:pointer;">
                <input type="checkbox" class="pm-chk-access" data-pid="${p.id}" ${hasAccess ? "checked" : ""} /> 允许访问
              </label>
              <label style="display:flex;align-items:center;gap:5px;cursor:pointer;color:var(--indigo);font-weight:600;">
                <input type="checkbox" class="pm-chk-admin" data-pid="${p.id}" ${isAdmin ? "checked" : ""} /> 设为项目管理员
              </label>
            </div>
          </div>
        `;
      })
      .join("");

    containerEl.querySelectorAll(".pm-chk-admin").forEach((chk) => {
      chk.addEventListener("change", () => {
        if (chk.checked) {
          const access = containerEl.querySelector(`.pm-chk-access[data-pid="${chk.dataset.pid}"]`);
          if (access) access.checked = true;
        }
      });
    });
    containerEl.querySelectorAll(".pm-chk-access").forEach((chk) => {
      chk.addEventListener("change", () => {
        if (!chk.checked) {
          const adm = containerEl.querySelector(`.pm-chk-admin[data-pid="${chk.dataset.pid}"]`);
          if (adm) adm.checked = false;
        }
      });
    });
  }

  function collectProjectMatrix(containerEl) {
    const out = [];
    containerEl.querySelectorAll(".pm-chk-access:checked").forEach((chk) => {
      const pid = chk.dataset.pid;
      const adm = containerEl.querySelector(`.pm-chk-admin[data-pid="${pid}"]`);
      out.push({ project_id: pid, is_project_admin: Boolean(adm && adm.checked) });
    });
    return out;
  }

  function openUserPermModal(user, approveMode = false) {
    $("upmUserId").value = user.id;
    $("upmApproveMode").value = approveMode ? "1" : "0";
    $("userPermModalTitle").textContent = approveMode
      ? `审核通过并分配项目：${user.display_name} (@${user.username})`
      : `分配项目与项目管理员：${user.display_name} (@${user.username})`;
    $("userPermModalDesc").textContent = approveMode
      ? "请勾选要分配给该用户的项目（只有分配的项目才能提问），并可按需指定为某些项目的「项目管理员」（可查看该项目下全部用户的对话记录）。"
      : "勾选「允许访问」即分配该项目；勾选「设为项目管理员」后，该用户可查看该项目下所有用户的需求对话记录。";
    $("btnSaveUserPerms").textContent = approveMode ? "审核通过并保存项目权限" : "保存项目权限";
    renderProjectMatrix($("upmProjectsMatrix"), user.projects || []);
    openModal("userPermModal");
  }

  const USER_ROLE_OPTIONS = [
    { value: "BUSINESS", label: "业务 / 产品" },
    { value: "QA", label: "测试 / QA" },
    { value: "DEV", label: "开发 / 对接" },
    { value: "ARCHITECT", label: "技术负责人 / 架构" },
  ];

  function renderUsersTable() {
    const tbody = $("usersTbody");
    if (!state.users.length) {
      tbody.innerHTML = `<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:24px;">暂无用户记录</td></tr>`;
      return;
    }
    tbody.innerHTML = state.users
      .map((u) => {
        const sm = USER_STATUS_META[u.status] || { label: u.status, cls: "badge-muted" };
        const projHtml = (u.projects || []).length
          ? u.projects
              .map(
                (p) =>
                  `<span class="badge ${p.is_project_admin ? "badge-acceptance" : "badge-project"}" style="margin:2px 4px 2px 0;">
                     ${p.is_project_admin ? "★ " : ""}${PortalMD.escapeHtml(p.project_name)}${p.is_project_admin ? " (项目管理员)" : ""}
                   </span>`
              )
              .join("")
          : `<span style="color:var(--text-muted);font-size:12px;">尚未分配项目</span>`;

        let actionBtns = "";
        if (u.status === "ACTIVE") {
          actionBtns = `
            <button class="btn btn-primary btn-sm btn-u-perms" data-uid="${u.id}">分配项目/管理员</button>
            <button class="btn btn-sm btn-u-disable" data-uid="${u.id}">停用</button>
            <button class="btn btn-danger btn-sm btn-u-del" data-uid="${u.id}">删除</button>
          `;
        } else {
          actionBtns = `
            <button class="btn btn-success btn-sm btn-u-enable" data-uid="${u.id}">启用</button>
            <button class="btn btn-sm btn-u-perms" data-uid="${u.id}">分配项目</button>
            <button class="btn btn-danger btn-sm btn-u-del" data-uid="${u.id}">删除</button>
          `;
        }

        const subLine = u.username && u.username !== u.display_name
          ? `<div class="mono" style="font-size:11.5px;color:var(--text-muted);">@${PortalMD.escapeHtml(u.username)}</div>`
          : "";

        const curRole = (u.role || "BUSINESS").toUpperCase();
        const roleOpts = USER_ROLE_OPTIONS.map(
          (o) => `<option value="${o.value}" ${o.value === curRole ? "selected" : ""}>${o.label}</option>`
        ).join("");

        return `
          <tr>
            <td>
              <div><strong>${PortalMD.escapeHtml(u.display_name || u.username)}</strong></div>
              ${subLine}
            </td>
            <td>
              <select class="select sel-u-role" data-uid="${u.id}" style="padding:4px 6px;font-size:12px;">
                ${roleOpts}
              </select>
            </td>
            <td>
              <span class="badge ${sm.cls}">${sm.label}</span>
            </td>
            <td style="font-size:12.5px;color:var(--text-secondary);">${PortalMD.escapeHtml(u.remark || "-")}</td>
            <td>${projHtml}</td>
            <td style="font-size:12px;color:var(--text-muted);">${formatTime(u.created_at)}</td>
            <td><div style="display:flex;gap:5px;flex-wrap:wrap;">${actionBtns}</div></td>
          </tr>
        `;
      })
      .join("");

    tbody.querySelectorAll(".sel-u-role").forEach((sel) => {
      sel.addEventListener("change", async () => {
        try {
          await api(`/api/admin/users/${sel.dataset.uid}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ role: sel.value }),
          });
          toast("已更新用户角色视角", "success");
          const u = state.users.find((x) => x.id === sel.dataset.uid);
          if (u) u.role = sel.value;
        } catch (e) {
          toast(e.message, "error");
          await loadUsers();
        }
      });
    });

    tbody.querySelectorAll(".btn-u-perms").forEach((btn) => {
      btn.addEventListener("click", () => {
        const u = state.users.find((x) => x.id === btn.dataset.uid);
        if (u) openUserPermModal(u, false);
      });
    });

    tbody.querySelectorAll(".btn-u-disable").forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (!confirm("确定停用该用户吗？停用后将无法登录。")) return;
        try {
          await api(`/api/admin/users/${btn.dataset.uid}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ status: "DISABLED" }),
          });
          toast("已停用该用户", "success");
          await loadUsers();
        } catch (e) {
          toast(e.message, "error");
        }
      });
    });

    tbody.querySelectorAll(".btn-u-enable").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await api(`/api/admin/users/${btn.dataset.uid}/approve`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({}),
          });
          toast("已启用该用户", "success");
          await loadUsers();
        } catch (e) {
          toast(e.message, "error");
        }
      });
    });

    tbody.querySelectorAll(".btn-u-del").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const u = state.users.find((x) => x.id === btn.dataset.uid);
        if (!confirm(`确定删除用户「${u?.display_name || u?.username}」吗？`)) return;
        try {
          await api(`/api/admin/users/${btn.dataset.uid}`, { method: "DELETE" });
          toast("用户已删除", "success");
          await loadUsers();
        } catch (e) {
          toast(e.message, "error");
        }
      });
    });
  }

  // ---------- Event Bindings ----------
  function bindEvents() {
    $("btnLogin").addEventListener("click", doLogin);
    $("loginPassword").addEventListener("keydown", (e) => {
      if (e.key === "Enter") doLogin();
    });
    $("btnLogout").addEventListener("click", async () => {
      await api("/api/admin/logout", { method: "POST" });
      showLogin();
    });

    document.querySelectorAll(".proj-subtab").forEach((btn) => {
      btn.addEventListener("click", () => selectProjectTab(btn.dataset.projTab));
    });
    document.querySelectorAll(".sidebar-nav-btn").forEach((btn) => {
      btn.addEventListener("click", () => selectGlobalTab(btn.dataset.globalTab));
    });
    $("btnSidebarManageProjects")?.addEventListener("click", () => selectGlobalTab("projects"));
    $("btnBackToProjectWorkspace")?.addEventListener("click", () => {
      const pid = state.currentProjectId || pickInitialProjectId();
      if (pid) selectProject(pid, state.projectTab || "review");
    });
    $("btnProjCtxTokens")?.addEventListener("click", () => {
      state.pendingTokProjectFilter = state.currentProjectId || "";
      selectGlobalTab("tokens");
    });
    $("navGlobalPendingBtn")?.addEventListener("click", () => {
      state.filterStatus = "PENDING_REVIEW";
      $("reqFilterPills").querySelectorAll(".filter-pill").forEach((p) => p.classList.toggle("active", p.dataset.status === "PENDING_REVIEW"));
      const enabled = state.projects.filter((p) => Boolean(p.enabled));
      const sorted = [...enabled].sort(
        (a, b) => (state.projectCounts?.[b.id]?.PENDING_REVIEW || 0) - (state.projectCounts?.[a.id]?.PENDING_REVIEW || 0)
      );
      const targetPid = sorted[0]?.id || state.currentProjectId;
      if (targetPid) selectProject(targetPid, "review");
    });

    $("btnSaveProjectBasic")?.addEventListener("click", async () => {
      const pid = state.currentProjectId;
      if (!pid) return;
      const payload = {
        name: $("pcName").value.trim(),
        local_path: $("pcPath").value.trim(),
        antigravity_project_id: $("pcAgyId").value.trim(),
        description: $("pcDesc").value.trim(),
        enabled: $("pcEnabled").checked,
      };
      if (!payload.name || !payload.local_path) {
        toast("请填写项目名称和本地目录路径", "error");
        return;
      }
      try {
        await api(`/api/admin/projects/${pid}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        toast("项目基本信息已保存", "success");
        await loadProjects();
      } catch (e) {
        toast(e.message, "error");
      }
    });

    $("btnGoChangePw").addEventListener("click", async () => {
      await selectGlobalTab("settings");
      setTimeout(() => $("pwCurrent").focus(), 100);
    });

    $("reqFilterPills").querySelectorAll(".filter-pill").forEach((pill) => {
      pill.addEventListener("click", () => {
        state.filterStatus = pill.dataset.status;
        $("reqFilterPills").querySelectorAll(".filter-pill").forEach((p) => p.classList.toggle("active", p === pill));
        loadRequests();
      });
    });

    $("reqFolderFilter").addEventListener("change", () => {
      state.filterFolderId = $("reqFolderFilter").value;
      loadRequests();
    });

    // Users tab events
    $("userFilterPills").querySelectorAll(".filter-pill").forEach((pill) => {
      pill.addEventListener("click", () => {
        state.userFilterStatus = pill.dataset.status;
        $("userFilterPills").querySelectorAll(".filter-pill").forEach((p) => p.classList.toggle("active", p === pill));
        loadUsers();
      });
    });

    $("btnAdminCreateUser").addEventListener("click", async () => {
      await loadProjects();
      $("cuUsername").value = "";
      if ($("cuRole")) $("cuRole").value = "BUSINESS";
      $("cuRemark").value = "";
      renderProjectMatrix($("cuProjectsMatrix"), []);
      openModal("createUserModal");
      setTimeout(() => $("cuUsername").focus(), 50);
    });

    $("btnConfirmCreateUser").addEventListener("click", async () => {
      const username = $("cuUsername").value.trim();
      const role = $("cuRole") ? $("cuRole").value : "BUSINESS";
      const remark = $("cuRemark").value.trim();
      if (!username) {
        toast("请输入用户名", "error");
        return;
      }
      const projects = collectProjectMatrix($("cuProjectsMatrix"));
      try {
        await api("/api/admin/users", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ username, display_name: username, role, remark, projects }),
        });
        closeModal("createUserModal");
        toast("用户已添加并生效", "success");
        await loadUsers();
      } catch (e) {
        toast(e.message, "error");
      }
    });

    $("btnSaveUserPerms").addEventListener("click", async () => {
      const uid = $("upmUserId").value;
      const approveMode = $("upmApproveMode").value === "1";
      const projects = collectProjectMatrix($("upmProjectsMatrix"));
      try {
        if (approveMode) {
          await api(`/api/admin/users/${uid}/approve`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ projects }),
          });
          toast("已审核通过并分配项目权限！", "success");
        } else {
          await api(`/api/admin/users/${uid}/projects`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ projects }),
          });
          toast("项目与项目管理员权限已更新", "success");
        }
        closeModal("userPermModal");
        await loadUsers();
      } catch (e) {
        toast(e.message, "error");
      }
    });

    // Admin Folder Modal
    $("btnAdminNewFolder").addEventListener("click", () => openAdminFolderModal(""));
    $("btnSaveAdminFolder").addEventListener("click", async () => {
      const fid = $("afmId").value;
      const name = $("afmName").value.trim();
      if (!name) {
        toast("请填写文件夹名称", "error");
        return;
      }
      const payload = {
        name,
        project_id: $("afmProjectId").value || "",
        description: $("afmDesc").value.trim(),
        created_by: "管理员",
      };
      try {
        if (fid) {
          await api(`/api/folders/${fid}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          toast("文件夹已更新", "success");
        } else {
          const res = await api("/api/folders", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          state.selectedFolderId = res.folder.id;
          toast("文件夹已创建", "success");
        }
        closeModal("adminFolderModal");
        await loadFolders(true);
      } catch (e) {
        toast(e.message, "error");
      }
    });

    $("btnSaveManualLog").addEventListener("click", async () => {
      if (!state.selectedFolderId) return;
      const title = $("logTitle").value.trim();
      const summary = $("logSummary").value.trim();
      if (!title || !summary) {
        toast("请填写变更标题和内容详情", "error");
        return;
      }
      try {
        await api(`/api/folders/${state.selectedFolderId}/logs`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            title,
            change_summary: summary,
            status: $("logStatus").value,
            author: "管理员",
          }),
        });
        closeModal("addLogModal");
        toast("更改记录已追加", "success");
        await loadFolders(true);
      } catch (e) {
        toast(e.message, "error");
      }
    });

    // Reject & Complete modal confirms
    $("chkCompleteMergeGit")?.addEventListener("change", () => {
      $("completeMergeFields")?.classList.toggle("hidden", !$("chkCompleteMergeGit").checked);
    });

    $("btnConfirmReject").addEventListener("click", async () => {
      const reason = $("rejectReasonInput").value.trim();
      if (!reason) {
        toast("请填写退回原因", "error");
        return;
      }
      try {
        await api(`/api/admin/requests/${state.selectedReqId}/reject`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            reason,
            discard_git: Boolean($("rejectDiscardGit") && !$("rejectDiscardGitGroup")?.classList.contains("hidden") && $("rejectDiscardGit").checked),
          }),
        });
        closeModal("rejectModal");
        toast("已退回该修改请求", "success");
        await refreshOverview();
        await loadFolders();
        await loadRequests();
        await loadRequestDetail(state.selectedReqId);
      } catch (e) {
        toast(e.message, "error");
      }
    });

    $("btnConfirmComplete").addEventListener("click", async () => {
      const btn = $("btnConfirmComplete");
      btn.disabled = true;
      try {
        const relId = $("completeReleaseSelect") ? $("completeReleaseSelect").value : "";
        const mergeVisible = !$("completeMergeBox")?.classList.contains("hidden");
        const wantMerge = mergeVisible && Boolean($("chkCompleteMergeGit")?.checked);
        const payload = {
          note: $("completeNoteInput").value.trim(),
          merge_git: wantMerge,
          merge_target_branch: $("completeMergeTarget")?.value.trim() || "",
          merge_strategy: $("completeMergeStrategy")?.value || "SQUASH",
          merge_commit_message: $("completeMergeMsg")?.value.trim() || "",
          cleanup_git: Boolean($("chkCompleteCleanupGit")?.checked),
        };
        if (relId) payload.release_id = relId;
        const res = await api(`/api/admin/requests/${state.selectedReqId}/complete`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        closeModal("completeModal");
        const mergeNote = res.merge?.merged ? `（已合入 ${res.merge.target_branch} @ ${res.merge.merge_commit}）` : "";
        toast(`已标记为验收完成${mergeNote}`, "success");
        await refreshOverview();
        await loadFolders();
        await loadRequests();
        await loadRequestDetail(state.selectedReqId);
      } catch (e) {
        toast(e.message, "error");
      } finally {
        btn.disabled = false;
      }
    });

    // Projects tab actions
    $("btnDiscoverAgy").addEventListener("click", discoverAgyProjects);
    $("btnCloseAgyDiscover").addEventListener("click", () => $("agyDiscoverPanel").classList.add("hidden"));
    $("btnScanLocal").addEventListener("click", scanLocalProjects);
    $("btnCloseLocalScan").addEventListener("click", () => $("localScanPanel").classList.add("hidden"));

    $("btnImportSelectedLocal").addEventListener("click", async () => {
      const items = [];
      $("localScanBody").querySelectorAll(".chk-local-import:checked").forEach((chk) => {
        const c = state.localCandidates[Number(chk.dataset.idx)];
        if (c) items.push({ name: c.name, local_path: c.local_path, description: (c.hints || []).join(", "), enabled: false });
      });
      if (!items.length) {
        toast("请至少勾选一个未导入的目录", "error");
        return;
      }
      try {
        const res = await api("/api/admin/projects/import-local", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ items }),
        });
        toast(`成功导入 ${res.count} 个项目`, "success");
        $("localScanPanel").classList.add("hidden");
        await loadProjects();
      } catch (e) {
        toast(e.message, "error");
      }
    });

    $("btnAddProject").addEventListener("click", () => {
      $("projectModalTitle").textContent = "手动添加项目";
      $("editProjectId").value = "";
      $("pmName").value = "";
      $("pmPath").value = "";
      $("pmAgyId").value = "";
      $("pmDesc").value = "";
      $("pmEnabled").checked = true;
      openModal("projectModal");
    });

    $("btnSaveProjectModal").addEventListener("click", async () => {
      const pid = $("editProjectId").value;
      const payload = {
        name: $("pmName").value.trim(),
        local_path: $("pmPath").value.trim(),
        antigravity_project_id: $("pmAgyId").value.trim(),
        description: $("pmDesc").value.trim(),
        enabled: $("pmEnabled").checked,
      };
      if (!payload.name || !payload.local_path) {
        toast("请填写项目名称和本地目录路径", "error");
        return;
      }
      try {
        if (pid) {
          await api(`/api/admin/projects/${pid}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
        } else {
          await api("/api/admin/projects", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
        }
        closeModal("projectModal");
        toast("项目已保存", "success");
        await loadProjects();
      } catch (e) {
        toast(e.message, "error");
      }
    });

    // Per-Project Prompt & Skills modal events
    $("ppmTabPrompts").addEventListener("click", () => switchPpmTab("prompts"));
    $("ppmTabSkills").addEventListener("click", () => switchPpmTab("skills"));

    document.querySelectorAll(".ppm-tpl-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const ta = $(btn.dataset.target);
        const tpl = PROMPT_TEMPLATES[btn.dataset.tpl] || "";
        if (!ta || !tpl) return;
        ta.value = ta.value.trim() ? `${ta.value.trim()}\n\n${tpl}` : tpl;
        ta.focus();
      });
    });

    $("btnSaveProjectPrompts").addEventListener("click", async () => {
      const pid = $("ppmProjectId").value;
      if (!pid) return;
      try {
        await api(`/api/admin/projects/${pid}/prompts`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            plan_prompt: $("ppmPlanPrompt").value,
            refine_prompt: $("ppmRefinePrompt").value,
            exec_prompt: $("ppmExecPrompt").value,
            release_prompt: $("ppmReleasePrompt") ? $("ppmReleasePrompt").value : "",
            bound_skills: ppmState.boundSkills,
            default_plan_model: $("ppmDefaultPlanModel") ? $("ppmDefaultPlanModel").value : "",
            default_exec_model: $("ppmDefaultExecModel") ? $("ppmDefaultExecModel").value : "",
          }),
        });
        toast("项目专属 Prompt 与 Skill 绑定已保存生效！", "success");
        await loadProjects();
        if (state.activeTab === "tokens") await loadTokenAnalytics();
      } catch (e) {
        toast(e.message, "error");
      }
    });

    $("btnNewProjectSkill").addEventListener("click", () => {
      $("psEditId").value = "";
      $("psName").value = "";
      $("psStages").value = "ALL";
      $("psDesc").value = "";
      $("psContent").value = "";
      $("ppmSkillEditor").classList.remove("hidden");
      $("psName").focus();
    });

    $("btnCancelProjectSkill").addEventListener("click", () => {
      $("ppmSkillEditor").classList.add("hidden");
    });

    $("btnSaveProjectSkill").addEventListener("click", async () => {
      const sid = $("psEditId").value;
      const payload = {
        name: $("psName").value.trim(),
        stages: $("psStages").value,
        description: $("psDesc").value.trim(),
        content: $("psContent").value.trim(),
      };
      if (!payload.name || !payload.content) {
        toast("请填写 Skill 名称与规范正文", "error");
        return;
      }
      try {
        if (sid) {
          const res = await api(`/api/admin/projects/${ppmState.projectId}/skills/${sid}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          ppmState.customSkills = ppmState.customSkills.map((x) => (x.id === sid ? res.skill : x));
          toast("Skill 已更新并同步落盘", "success");
        } else {
          const res = await api(`/api/admin/projects/${ppmState.projectId}/skills`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          ppmState.customSkills.unshift(res.skill);
          toast("项目自定义 Skill 已创建并生效", "success");
        }
        $("ppmSkillEditor").classList.add("hidden");
        renderCustomSkillsList();
        await loadProjects();
        if (state.activeTab === "tokens") await loadTokenAnalytics();
      } catch (e) {
        toast(e.message, "error");
      }
    });

    $("btnScanProjectSkills").addEventListener("click", async () => {
      const btn = $("btnScanProjectSkills");
      btn.disabled = true;
      btn.textContent = "扫描中...";
      try {
        const res = await api(`/api/admin/projects/${ppmState.projectId}/skills/discover`);
        ppmState.discoveredSkills = res.skills || [];
        renderDiscoveredSkills();
        toast(`扫描到 ${ppmState.discoveredSkills.length} 个可用 Skill`, "success");
      } catch (e) {
        toast(e.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "扫描可用 Skill";
      }
    });

    // Version / Release Management tab events
    $("relStatusFilter").addEventListener("change", () => loadReleases(false));
    $("btnNewRelease").addEventListener("click", () => openReleaseModal(null, null));
    $("rmVersion").addEventListener("input", () => {
      $("rmVersion").dataset.userEdited = "1";
    });
    $("rmProjectId").addEventListener("change", () => {
      if (!$("rmId").value) {
        $("rmVersion").dataset.userEdited = "";
        loadReleaseModalCandidates($("rmProjectId").value, null, "");
      }
    });
    $("btnRmCheckCompleted").addEventListener("click", () => {
      $("rmCandidatesList").querySelectorAll(".chk-rm-req").forEach((c) => {
        c.checked = c.dataset.status === "COMPLETED";
      });
    });
    $("btnRmClearAll").addEventListener("click", () => {
      $("rmCandidatesList").querySelectorAll(".chk-rm-req").forEach((c) => {
        c.checked = false;
      });
    });
    $("btnSaveReleaseModal").addEventListener("click", async () => {
      const rid = $("rmId").value;
      const version = $("rmVersion").value.trim();
      if (!version) {
        toast("请填写版本号", "error");
        return;
      }
      const reqIds = [];
      $("rmCandidatesList").querySelectorAll(".chk-rm-req:checked").forEach((c) => reqIds.push(Number(c.value)));
      try {
        let savedRel;
        if (rid) {
          const res = await api(`/api/admin/releases/${rid}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              version,
              title: $("rmTitle").value.trim(),
              description: $("rmDesc").value.trim(),
              status: $("rmStatus").value,
              artifact_path: $("rmArtifactPath").value.trim(),
              request_ids: reqIds,
            }),
          });
          savedRel = res.release;
          toast("版本已更新", "success");
        } else {
          const res = await api("/api/admin/releases", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              project_id: $("rmProjectId").value,
              version,
              title: $("rmTitle").value.trim(),
              description: $("rmDesc").value.trim(),
              status: $("rmStatus").value,
              artifact_path: $("rmArtifactPath").value.trim(),
              request_ids: reqIds,
            }),
          });
          savedRel = res.release;
          toast(`版本 ${version} 已创建，共打包 ${reqIds.length} 条需求`, "success");
        }
        closeModal("releaseModal");
        releaseState.selectedReleaseId = savedRel.id;
        await loadReleases(true);
      } catch (e) {
        toast(e.message, "error");
      }
    });

    $("btnConfirmPublishRelease").addEventListener("click", async () => {
      const rid = $("pubReleaseId").value;
      const tagOnly = $("pubTagOnly").value === "1";
      const btn = $("btnConfirmPublishRelease");
      btn.disabled = true;
      try {
        const endpoint = tagOnly ? `/api/admin/releases/${rid}/git-tag` : `/api/admin/releases/${rid}/publish`;
        const payload = {
          create_git_tag: $("pubCreateGitTag").checked,
          tag_name: $("pubTagName").value.trim(),
          tag_message: $("pubTagMsg").value.trim(),
        };
        if (!tagOnly) payload.artifact_path = $("pubArtifactPath").value.trim();
        const res = await api(endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        closeModal("publishReleaseModal");
        const tagNote = res.release?.git_tag ? `，已打本地 Git Tag：${res.release.git_tag}` : "";
        toast((tagOnly ? "本地 Git Tag 创建成功" : "版本已正式发布") + tagNote, "success");
        await loadReleases(true);
      } catch (e) {
        toast(e.message, "error");
      } finally {
        btn.disabled = false;
      }
    });

    // Token Analytics tab events
    $("tokDaysFilter").addEventListener("change", loadTokenAnalytics);
    $("tokProjectFilter").addEventListener("change", loadTokenAnalytics);
    $("btnBackfillTokens").addEventListener("click", async () => {
      const btn = $("btnBackfillTokens");
      btn.disabled = true;
      btn.textContent = "回扫中...";
      try {
        const res = await api("/api/admin/tokens/backfill", { method: "POST" });
        toast(`回扫完成：扫描 ${res.scanned} 条派发记录，同步 ${res.synced} 条实施消耗`, "success");
        await loadTokenAnalytics();
      } catch (e) {
        toast(e.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "回扫历史实施日志";
      }
    });
    $("btnExportTokensCsv").addEventListener("click", () => {
      const days = $("tokDaysFilter").value || "30";
      const pid = $("tokProjectFilter").value || "";
      window.open(`/api/admin/tokens/export?days=${encodeURIComponent(days)}&project_id=${encodeURIComponent(pid)}`, "_blank");
    });

    // Settings tab actions
    $("btnRefreshModels").addEventListener("click", async () => {
      const btn = $("btnRefreshModels");
      const currentPlanVal = $("setPlanModel").value;
      const currentExecVal = $("setExecModel").value;
      btn.disabled = true;
      btn.textContent = "读取中...";
      try {
        const res = await api("/api/admin/models?refresh=true");
        populatePlanModelSelect(res.cli_models || [], currentPlanVal);
        populateExecModelSelect(currentExecVal);
        toast(`已读取 ${(res.cli_models || []).length} 个可用模型`, "success");
      } catch (e) {
        toast(e.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "刷新列表";
      }
    });

    $("btnTestConn").addEventListener("click", async () => {
      await loadSettings();
      await refreshOverview();
      toast("连接检测完成");
    });

    $("btnSaveCreds").addEventListener("click", async () => {
      const ls_address = $("setLsAddr").value.trim();
      const csrf_token = $("setCsrfToken").value.trim();
      if (!ls_address || !csrf_token) {
        toast("请填写 LS_ADDRESS 和 CSRF_TOKEN", "error");
        return;
      }
      try {
        const res = await api("/api/admin/settings/credentials", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ls_address, csrf_token }),
        });
        toast(res.antigravity.connected ? "连接成功！" : res.antigravity.message, res.antigravity.connected ? "success" : "error");
        await loadSettings();
        await refreshOverview();
      } catch (e) {
        toast(e.message, "error");
      }
    });

    $("jiraAuthType").addEventListener("change", toggleJiraAuthInputs);

    $("btnSaveJira").addEventListener("click", async () => {
      try {
        await api("/api/admin/settings/jira", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            jira_base_url: $("jiraBaseUrl").value.trim(),
            jira_auth_type: $("jiraAuthType").value,
            jira_username: $("jiraUsername").value.trim(),
            jira_password: $("jiraPassword").value,
            jira_token: $("jiraToken").value.trim(),
            jira_cookie: $("jiraCookie").value.trim(),
            jira_fetch_comments: $("jiraFetchComments").checked,
            jira_fetch_attachments: $("jiraFetchAttachments").checked,
          }),
        });
        toast("Jira 配置已保存", "success");
        await loadSettings();
      } catch (e) {
        toast(e.message, "error");
      }
    });

    $("btnTestJira").addEventListener("click", async () => {
      const btn = $("btnTestJira");
      btn.disabled = true;
      btn.textContent = "测试中...";
      $("jiraTestResult").textContent = "正在连接 Jira...";
      try {
        const res = await api("/api/admin/settings/jira/test", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ sample_issue_key: $("jiraTestKey").value.trim() }),
        });
        $("jiraTestResult").textContent = res.message || "";
        toast(res.message, res.connected ? "success" : "error");
      } catch (e) {
        $("jiraTestResult").textContent = e.message;
        toast(e.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "测试拉取";
      }
    });

    $("btnSaveSettings").addEventListener("click", async () => {
      const scan_roots = $("setScanRoots").value.split("\n").map((s) => s.trim()).filter(Boolean);
      const maxConc = parseInt($("setMaxConc").value, 10);
      const planTimeout = parseInt($("setPlanTimeout").value, 10);
      if (isNaN(maxConc) || maxConc < 1 || maxConc > 32) {
        toast("最大并发方案分析数需为 1 ~ 32 之间的整数", "error");
        return;
      }
      if (isNaN(planTimeout) || planTimeout < 30 || planTimeout > 3600) {
        toast("方案生成超时需为 30 ~ 3600 秒之间的整数", "error");
        return;
      }
      try {
        await api("/api/admin/settings", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            scan_roots,
            max_concurrent_plans: maxConc,
            plan_timeout_seconds: planTimeout,
            default_plan_model: $("setPlanModel").value.trim(),
            default_exec_model: $("setExecModel").value,
            model_preset_light: $("setPresetLight").value,
            model_preset_balanced: $("setPresetBalanced").value,
            model_preset_heavy: $("setPresetHeavy").value,
            auto_select_recommended_model: $("setAutoRecModel").checked,
            agy_binary: $("setAgyBin").value.trim() || "agy",
          }),
        });
        toast("系统配置已保存", "success");
        await refreshOverview();
      } catch (e) {
        toast(e.message, "error");
      }
    });

    $("btnSavePassword").addEventListener("click", async () => {
      const current_password = $("pwCurrent").value;
      const new_password = $("pwNew").value;
      if (!current_password || new_password.length < 4) {
        toast("请输入当前密码及至少 4 位新密码", "error");
        return;
      }
      try {
        await api("/api/admin/settings/password", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ current_password, new_password }),
        });
        $("pwCurrent").value = "";
        $("pwNew").value = "";
        $("defaultPwBanner").classList.add("hidden");
        toast("管理员密码已修改", "success");
      } catch (e) {
        toast(e.message, "error");
      }
    });

    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.closeModal));
    });
    $("lightbox").addEventListener("click", () => $("lightbox").classList.remove("open"));
  }

  bindEvents();
  checkAuth();
})();
