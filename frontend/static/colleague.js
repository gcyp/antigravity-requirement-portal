(function () {
  const STATUS_META = {
    CHATTING: { label: "方案讨论中", cls: "badge-chatting" },
    PENDING_REVIEW: { label: "待管理员审核", cls: "badge-pending" },
    DISPATCHED: { label: "已派发执行", cls: "badge-dispatched" },
    RUNNING: { label: "AI 修改代码中", cls: "badge-running" },
    READY_FOR_ACCEPTANCE: { label: "待管理员验收", cls: "badge-acceptance" },
    COMPLETED: { label: "已完成", cls: "badge-completed" },
    REJECTED: { label: "已退回修改", cls: "badge-rejected" },
    RECORDED: { label: "变更记录", cls: "badge-muted" },
  };

  const ROLE_LABELS = {
    BUSINESS: "业务/产品",
    QA: "测试/QA",
    DEV: "开发/对接",
    ARCHITECT: "架构/负责人",
  };

  const state = {
    user: null,
    isAnyProjectAdmin: false,
    canSwitchRole: false,
    projects: [],
    folders: [],
    selectedFolderFilter: "ALL",
    sessions: [],
    currentSessionId: null,
    currentSessionData: null,
    pendingAttachments: [],
    pollTimer: null,
    isSending: false,
  };

  const $ = (id) => document.getElementById(id);

  function toast(msg, type = "") {
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    $("toastContainer").appendChild(el);
    setTimeout(() => el.remove(), 3600);
  }

  function showAuthMsg(msg, type = "danger") {
    const box = $("authMessageBox");
    if (!msg) {
      box.className = "alert-bar hidden";
      box.textContent = "";
      return;
    }
    box.className = `alert-bar alert-${type}`;
    box.textContent = msg;
  }

  async function api(url, opts = {}) {
    const resp = await fetch(url, opts);
    const data = await resp.json().catch(() => ({}));
    if (resp.status === 401 && !url.startsWith("/api/auth/")) {
      showAuthView("登录状态已失效，请重新登录");
      throw new Error(data.detail || "请先登录");
    }
    if (!resp.ok) {
      throw new Error(data.detail || `请求失败 (${resp.status})`);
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

  function statusBadgeHtml(status) {
    const m = STATUS_META[status] || STATUS_META.CHATTING;
    return `<span class="badge ${m.cls}">${m.label}</span>`;
  }

  function openModal(id) { $(id).classList.add("open"); }
  function closeModal(id) { $(id).classList.remove("open"); }

  // ---------- Auth Gate ----------
  function showAuthView(notice = "") {
    state.user = null;
    state.currentSessionId = null;
    if (state.pollTimer) clearInterval(state.pollTimer);
    $("userAppView").classList.add("hidden");
    $("userAuthView").classList.remove("hidden");
    showAuthMsg(notice, notice ? "warning" : "");
    setTimeout(() => $("userLoginUsername").focus(), 50);
  }

  async function enterApp(authData) {
    state.user = authData.user;
    state.isAnyProjectAdmin = Boolean(authData.is_any_project_admin);
    state.canSwitchRole = Boolean(authData.can_switch_role);
    $("userAuthView").classList.add("hidden");
    $("userAppView").classList.remove("hidden");

    $("currentUserName").textContent = state.user.display_name;
    $("currentUserAccount").textContent =
      state.user.username && state.user.username !== state.user.display_name ? `@${state.user.username}` : "已登录";
    const uRole = (state.user.role || "BUSINESS").toUpperCase();
    const roleBadge = $("badgeUserRole");
    if (roleBadge) {
      roleBadge.textContent = ROLE_LABELS[uRole] || "业务/产品";
      roleBadge.classList.remove("hidden");
    }
    $("badgeProjectAdmin").classList.toggle("hidden", !state.isAnyProjectAdmin);
    if ($("msgRoleSelect")) {
      $("msgRoleSelect").classList.toggle("hidden", !state.canSwitchRole);
      const defOpt = $("msgRoleSelect").querySelector('option[value=""]');
      if (defOpt) defOpt.textContent = `视角：默认(${ROLE_LABELS[uRole] || "业务/产品"})`;
    }

    const scopeWrap = $("scopeToggleWrap");
    if (state.isAnyProjectAdmin) {
      scopeWrap.classList.remove("hidden");
      scopeWrap.style.display = "flex";
    } else {
      scopeWrap.classList.add("hidden");
      $("chkManagedAll").checked = false;
    }

    await Promise.all([loadProjects(), loadFolders()]);
    await loadSessions();
    const urlSid = new URLSearchParams(location.search).get("session");
    if (urlSid) {
      selectSession(urlSid).catch(() => {});
    }
  }

  async function checkUserAuth() {
    try {
      const data = await api("/api/auth/me");
      if (data.authenticated && data.user) {
        await enterApp(data);
      } else {
        showAuthView();
      }
    } catch (_) {
      showAuthView();
    }
  }

  async function doUserLogin() {
    const username = $("userLoginUsername").value.trim();
    if (!username) {
      showAuthMsg("请输入用户名", "danger");
      return;
    }
    const btn = $("btnUserLogin");
    btn.disabled = true;
    showAuthMsg("");
    try {
      const data = await api("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username }),
      });
      await enterApp(data);
    } catch (e) {
      showAuthMsg(e.message, "danger");
    } finally {
      btn.disabled = false;
    }
  }

  // ---------- Projects (Assigned Only) ----------
  async function loadProjects() {
    const data = await api("/api/projects");
    state.projects = data.projects || [];
    state.isAnyProjectAdmin = state.projects.some((p) => p.is_project_admin);
    $("badgeProjectAdmin").classList.toggle("hidden", !state.isAnyProjectAdmin);
    $("scopeToggleWrap").classList.toggle("hidden", !state.isAnyProjectAdmin);

    const fillSelect = (selEl, hintEl) => {
      if (!selEl) return;
      selEl.innerHTML = "";
      for (const p of state.projects) {
        const opt = document.createElement("option");
        opt.value = p.id;
        opt.textContent = p.is_project_admin ? `${p.name} [项目管理员]` : p.name;
        selEl.appendChild(opt);
      }
      if (hintEl) {
        const updateHint = () => {
          const proj = state.projects.find((x) => x.id === selEl.value);
          hintEl.textContent = proj && proj.description ? `项目说明：${proj.description}` : "";
        };
        selEl.onchange = updateHint;
        updateHint();
      }
    };

    const fmProj = $("fmProjectId");
    if (fmProj) {
      fmProj.innerHTML =
        `<option value="">（通用 / 不限项目）</option>` +
        state.projects.map((p) => `<option value="${p.id}">${PortalMD.escapeHtml(p.name)}</option>`).join("");
    }

    if (state.projects.length === 0) {
      $("welcomeQuickStart")?.classList.add("hidden");
      $("welcomeNoProjects")?.classList.remove("hidden");
    } else {
      $("welcomeQuickStart")?.classList.remove("hidden");
      $("welcomeNoProjects")?.classList.add("hidden");
      fillSelect($("welcomeProjectSelect"), $("welcomeProjectHint"));
      fillSelect($("modalProjectSelect"), $("modalProjectDesc"));
      fillSelect($("jiProjectSelect"), null);
    }
  }

  // ---------- Folders ----------
  function fillFolderSelect(selEl, selectedId = "") {
    if (!selEl) return;
    selEl.innerHTML =
      `<option value="">（不归入文件夹）</option>` +
      state.folders
        .map(
          (f) =>
            `<option value="${f.id}">${PortalMD.escapeHtml(f.name)}${f.project_name ? ` [${PortalMD.escapeHtml(f.project_name)}]` : ""}</option>`
        )
        .join("");
    selEl.value = selectedId || "";
  }

  async function loadFolders() {
    const data = await api("/api/folders");
    state.folders = data.folders || [];
    fillFolderSelect(
      $("welcomeFolderSelect"),
      state.selectedFolderFilter !== "ALL" && state.selectedFolderFilter !== "UNFILED" ? state.selectedFolderFilter : ""
    );
    fillFolderSelect($("modalFolderSelect"));
    fillFolderSelect($("moveFolderSelect"));
    fillFolderSelect($("submitFolderSelect"));
    fillFolderSelect($("jiFolderSelect"));
    renderFolderList();
  }

  function renderFolderList() {
    const box = $("folderList");
    const baseItems = [
      { id: "ALL", name: "全部需求会话", icon: "📚" },
      { id: "UNFILED", name: "未分类", icon: "📄" },
    ];

    const html = [
      ...baseItems.map((it) => {
        const active = state.selectedFolderFilter === it.id ? "active" : "";
        return `
          <div class="folder-item ${active}" data-fid="${it.id}">
            <div class="folder-item-left">
              <span>${it.icon}</span>
              <span class="folder-item-name">${it.name}</span>
            </div>
          </div>
        `;
      }),
      ...state.folders.map((f) => {
        const active = state.selectedFolderFilter === f.id ? "active" : "";
        return `
          <div class="folder-item ${active}" data-fid="${f.id}" title="${PortalMD.escapeHtml(f.description || f.name)}">
            <div class="folder-item-left">
              <span>📁</span>
              <span class="folder-item-name">${PortalMD.escapeHtml(f.name)}</span>
              <span class="folder-count">${f.session_count || 0}</span>
            </div>
            <div class="row-actions">
              <button type="button" class="icon-btn btn-folder-logs" data-fid="${f.id}" title="查看更改记录">📋</button>
              <button type="button" class="icon-btn btn-folder-rename" data-fid="${f.id}" title="编辑/改名">✎</button>
              <button type="button" class="icon-btn danger btn-folder-del" data-fid="${f.id}" title="删除文件夹">🗑</button>
            </div>
          </div>
        `;
      }),
    ].join("");

    box.innerHTML = html;

    box.querySelectorAll(".folder-item").forEach((el) => {
      el.addEventListener("click", (e) => {
        if (e.target.closest(".row-actions")) return;
        state.selectedFolderFilter = el.dataset.fid;
        renderFolderList();
        const f = state.folders.find((x) => x.id === state.selectedFolderFilter);
        $("sessionSectionLabel").textContent = f
          ? `📁 ${f.name}`
          : state.selectedFolderFilter === "UNFILED"
          ? "未分类会话"
          : "需求会话列表";
        loadSessions();
      });
    });

    box.querySelectorAll(".btn-folder-logs").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        openFolderLogsModal(btn.dataset.fid);
      });
    });

    box.querySelectorAll(".btn-folder-rename").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const f = state.folders.find((x) => x.id === btn.dataset.fid);
        if (!f) return;
        $("folderModalTitle").textContent = "编辑需求文件夹";
        $("editFolderId").value = f.id;
        $("fmName").value = f.name;
        $("fmProjectId").value = f.project_id || "";
        $("fmDesc").value = f.description || "";
        openModal("folderModal");
      });
    });

    box.querySelectorAll(".btn-folder-del").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const f = state.folders.find((x) => x.id === btn.dataset.fid);
        if (!confirm(`确定删除文件夹「${f?.name}」吗？（文件夹内的需求会话和记录不会被删除，仅改为未分类）`)) return;
        try {
          await api(`/api/folders/${btn.dataset.fid}`, { method: "DELETE" });
          if (state.selectedFolderFilter === btn.dataset.fid) state.selectedFolderFilter = "ALL";
          toast("文件夹已删除", "success");
          await loadFolders();
          await loadSessions();
          if (state.currentSessionId) await refreshCurrentSession(false);
        } catch (err) {
          toast(err.message, "error");
        }
      });
    });
  }

  async function openFolderLogsModal(folderId) {
    if (!folderId) return;
    $("folderLogsTitle").textContent = "加载中...";
    $("folderLogsBody").innerHTML = `<div style="color:var(--text-muted);">正在读取该文件夹下的相关需求与更改记录...</div>`;
    openModal("folderLogsModal");
    try {
      const data = await api(`/api/folders/${folderId}`);
      const f = data.folder;
      const reqs = data.requests || [];
      const logs = data.change_logs || [];
      $("folderLogsTitle").textContent = `📁 ${f.name} — 需求更改记录`;

      const reqsHtml = reqs.length
        ? reqs
            .map(
              (r) => `
              <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:8px 10px;border:1px solid var(--border);border-radius:8px;margin-bottom:6px;background:#fff;">
                <div>
                  <strong>#${r.id} ${PortalMD.escapeHtml(r.title)}</strong>
                  <span class="badge badge-muted" style="margin-left:6px;">${PortalMD.escapeHtml(r.req_type)}</span>
                  <div style="font-size:12px;color:var(--text-muted);margin-top:2px;">
                    提报用户：${PortalMD.escapeHtml(r.requester_name)} · 更新于 ${formatTime(r.updated_at)}
                    ${r.complete_note ? ` · 验收说明：${PortalMD.escapeHtml(r.complete_note)}` : ""}
                  </div>
                </div>
                ${statusBadgeHtml(r.status)}
              </div>
            `
            )
            .join("")
        : `<div style="font-size:12.5px;color:var(--text-muted);">该文件夹下暂无您可见的修改请求</div>`;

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
                        ${statusBadgeHtml(l.status)}
                        <span style="font-size:11.5px;color:var(--text-muted);">${formatTime(l.created_at)}</span>
                      </div>
                    </div>
                    <div class="msg-text-plain" style="font-size:13px;color:var(--text-secondary);">${PortalMD.escapeHtml(l.change_summary)}</div>
                    ${l.author ? `<div style="font-size:11.5px;color:var(--text-muted);margin-top:4px;">记录人：${PortalMD.escapeHtml(l.author)}</div>` : ""}
                  </div>
                `;
              })
              .join("")}
          </div>`
        : `<div style="font-size:12.5px;color:var(--text-muted);">暂无更改记录（每次提交、派发、验收或手动记录都会自动汇总在此）</div>`;

      $("folderLogsBody").innerHTML = `
        ${f.description ? `<p style="margin:0 0 12px;color:var(--text-secondary);font-size:13px;">${PortalMD.escapeHtml(f.description)}</p>` : ""}
        <div style="margin-bottom:16px;">
          <div class="form-label">关联修改请求（共 ${reqs.length} 条）</div>
          ${reqsHtml}
        </div>
        <div>
          <div class="form-label">每次相关需求的更改记录时间线（共 ${logs.length} 条）</div>
          ${logsHtml}
        </div>
      `;
    } catch (e) {
      $("folderLogsBody").innerHTML = `<div class="alert-bar alert-danger">${PortalMD.escapeHtml(e.message)}</div>`;
    }
  }

  // ---------- Sessions (ACL Scoped + Multi-Project Tree) ----------
  function getCollapsedProjects() {
    try {
      const raw = JSON.parse(localStorage.getItem("agy_collapsed_projects") || "[]");
      return new Set(Array.isArray(raw) ? raw : []);
    } catch (_) {
      return new Set();
    }
  }

  function saveCollapsedProjects(setObj) {
    try {
      localStorage.setItem("agy_collapsed_projects", JSON.stringify(Array.from(setObj)));
    } catch (_) {}
  }

  async function loadSessions() {
    const scope = state.isAnyProjectAdmin && $("chkManagedAll").checked ? "managed_all" : "mine";
    const params = new URLSearchParams({ scope });
    if (state.selectedFolderFilter && state.selectedFolderFilter !== "ALL") {
      params.set("folder_id", state.selectedFolderFilter);
    }
    const data = await api(`/api/sessions?${params.toString()}`);
    state.sessions = data.sessions || [];
    renderSessionList();
  }

  function renderSessionCardHtml(s, showProjectBadge = true) {
    const active = s.id === state.currentSessionId ? "active" : "";
    const effStatus = s.latest_request_status || s.status || "CHATTING";
    const ownerActions = s.is_owner
      ? `<div class="row-actions">
           <button type="button" class="icon-btn btn-sess-rename" data-sid="${s.id}" title="重命名">✎</button>
           <button type="button" class="icon-btn btn-sess-folder" data-sid="${s.id}" title="归类到文件夹">📁</button>
           <button type="button" class="icon-btn danger btn-sess-del" data-sid="${s.id}" title="删除会话">🗑</button>
         </div>`
      : `<span class="badge badge-acceptance" style="font-size:10px;padding:1px 5px;">他人</span>`;
    return `
      <div class="session-item ${active}" data-sid="${s.id}">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:4px;margin-bottom:5px;">
          <div class="session-item-title" style="margin:0;flex:1;" title="${PortalMD.escapeHtml(s.title)}">${PortalMD.escapeHtml(s.title)}</div>
          ${ownerActions}
        </div>
        <div class="session-item-meta" style="flex-wrap:wrap;">
          ${showProjectBadge ? `<span class="badge badge-project" style="font-size:11px;padding:1px 6px;">${PortalMD.escapeHtml(s.project_name)}</span>` : ""}
          ${s.folder_name ? `<span class="badge badge-folder" style="font-size:10.5px;padding:1px 5px;">📁 ${PortalMD.escapeHtml(s.folder_name)}</span>` : ""}
          ${statusBadgeHtml(effStatus)}
        </div>
        <div class="session-item-meta" style="margin-top:4px;">
          <span>用户：${PortalMD.escapeHtml(s.requester_name)}</span>
          <span>${formatTime(s.updated_at)}</span>
        </div>
      </div>
    `;
  }

  function renderSessionList() {
    const box = $("sessionList");
    const distinctSessionPids = new Set(state.sessions.map((s) => s.project_id).filter(Boolean));
    const useProjectTree = state.projects.length > 1 || distinctSessionPids.size > 1;

    if (!useProjectTree) {
      if (!state.sessions.length) {
        box.innerHTML = `<div style="padding:18px 8px;text-align:center;color:var(--text-muted);font-size:12.5px;">暂无会话，点击上方发起新需求</div>`;
        return;
      }
      box.innerHTML = state.sessions.map((s) => renderSessionCardHtml(s, true)).join("");
    } else {
      // Build 2-level tree: Level 1 = Project, Level 2 = Sessions under that project
      const groupsMap = new Map();
      for (const p of state.projects) {
        groupsMap.set(p.id, {
          project_id: p.id,
          project_name: p.name,
          is_project_admin: Boolean(p.is_project_admin),
          sessions: [],
          latest_at: "",
        });
      }
      for (const s of state.sessions) {
        let g = groupsMap.get(s.project_id);
        if (!g) {
          g = {
            project_id: s.project_id,
            project_name: s.project_name || "未命名项目",
            is_project_admin: Boolean(s.is_project_admin),
            sessions: [],
            latest_at: "",
          };
          groupsMap.set(s.project_id, g);
        }
        g.sessions.push(s);
        if ((s.updated_at || "") > g.latest_at) g.latest_at = s.updated_at || "";
      }

      let groups = Array.from(groupsMap.values());
      // When filtering by a specific folder, hide projects with 0 matching sessions
      if (state.selectedFolderFilter && state.selectedFolderFilter !== "ALL") {
        groups = groups.filter((g) => g.sessions.length > 0);
      }

      if (!groups.length) {
        box.innerHTML = `<div style="padding:18px 8px;text-align:center;color:var(--text-muted);font-size:12.5px;">当前筛选下暂无会话</div>`;
        return;
      }

      // Sort: projects with sessions first (most recently active on top), then empty projects by name
      groups.sort((a, b) => {
        const aHas = a.sessions.length > 0 ? 1 : 0;
        const bHas = b.sessions.length > 0 ? 1 : 0;
        if (aHas !== bHas) return bHas - aHas;
        if (a.latest_at !== b.latest_at) return b.latest_at.localeCompare(a.latest_at);
        return a.project_name.localeCompare(b.project_name, "zh-CN");
      });

      const collapsed = getCollapsedProjects();
      box.innerHTML = groups
        .map((g) => {
          const hasActive = g.sessions.some((s) => s.id === state.currentSessionId);
          // Auto-expand if active session is inside; empty projects default collapsed unless explicitly opened
          const isCollapsed = hasActive ? false : g.sessions.length === 0 ? !collapsed.has(`open:${g.project_id}`) : collapsed.has(g.project_id);
          const childrenHtml = g.sessions.length
            ? g.sessions.map((s) => renderSessionCardHtml(s, false)).join("")
            : `<div class="project-tree-empty">该项目下暂无需求对话</div>`;
          return `
            <div class="project-tree-group ${isCollapsed ? "collapsed" : ""}" data-pid="${g.project_id}" data-empty="${g.sessions.length === 0 ? "1" : "0"}">
              <div class="project-tree-header ${hasActive ? "has-active" : ""}">
                <div class="project-tree-title-wrap">
                  <span class="project-tree-chevron">▾</span>
                  <span class="project-tree-name" title="${PortalMD.escapeHtml(g.project_name)}">${PortalMD.escapeHtml(g.project_name)}</span>
                  ${g.is_project_admin ? `<span class="badge badge-acceptance" style="font-size:10px;padding:0 4px;">管</span>` : ""}
                </div>
                <div style="display:flex;align-items:center;gap:4px;">
                  <span class="project-tree-count">${g.sessions.length}</span>
                  <button type="button" class="icon-btn btn-proj-quick-new" data-pid="${g.project_id}" title="在「${PortalMD.escapeHtml(g.project_name)}」下发起新需求">+</button>
                </div>
              </div>
              <div class="project-tree-children">
                ${childrenHtml}
              </div>
            </div>
          `;
        })
        .join("");

      box.querySelectorAll(".project-tree-header").forEach((hdr) => {
        hdr.addEventListener("click", (e) => {
          if (e.target.closest(".btn-proj-quick-new")) return;
          const grp = hdr.closest(".project-tree-group");
          const pid = grp.dataset.pid;
          const isEmpty = grp.dataset.empty === "1";
          const nowCollapsed = grp.classList.toggle("collapsed");
          const setObj = getCollapsedProjects();
          if (isEmpty) {
            if (nowCollapsed) setObj.delete(`open:${pid}`);
            else setObj.add(`open:${pid}`);
          } else {
            if (nowCollapsed) setObj.add(pid);
            else setObj.delete(pid);
          }
          saveCollapsedProjects(setObj);
        });
      });

      box.querySelectorAll(".btn-proj-quick-new").forEach((btn) => {
        btn.addEventListener("click", async (e) => {
          e.stopPropagation();
          const pid = btn.dataset.pid;
          await Promise.all([loadProjects(), loadFolders()]);
          if ($("modalProjectSelect") && state.projects.some((p) => p.id === pid)) {
            $("modalProjectSelect").value = pid;
            $("modalProjectSelect").dispatchEvent(new Event("change"));
          }
          $("modalSessionTitle").value = "";
          fillFolderSelect(
            $("modalFolderSelect"),
            state.selectedFolderFilter !== "ALL" && state.selectedFolderFilter !== "UNFILED" ? state.selectedFolderFilter : ""
          );
          openModal("newSessionModal");
        });
      });
    }

    box.querySelectorAll(".session-item").forEach((el) => {
      el.addEventListener("click", (e) => {
        if (e.target.closest(".row-actions")) return;
        selectSession(el.dataset.sid);
      });
    });

    box.querySelectorAll(".btn-sess-rename").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        renameSession(btn.dataset.sid);
      });
    });

    box.querySelectorAll(".btn-sess-folder").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const s = state.sessions.find((x) => x.id === btn.dataset.sid);
        $("moveSessionId").value = btn.dataset.sid;
        fillFolderSelect($("moveFolderSelect"), s?.folder_id || "");
        openModal("moveFolderModal");
      });
    });

    box.querySelectorAll(".btn-sess-del").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        deleteSession(btn.dataset.sid);
      });
    });
  }

  async function renameSession(sessionId) {
    const s = state.sessions.find((x) => x.id === sessionId) || state.currentSessionData?.session;
    const nextTitle = prompt("请输入新的会话名称：", s?.title || "");
    if (nextTitle === null) return;
    const trimmed = nextTitle.trim();
    if (!trimmed) {
      toast("名称不能为空", "error");
      return;
    }
    try {
      await api(`/api/sessions/${sessionId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: trimmed }),
      });
      toast("已重命名", "success");
      await loadSessions();
      if (state.currentSessionId === sessionId) await refreshCurrentSession(false);
    } catch (e) {
      toast(e.message, "error");
    }
  }

  async function deleteSession(sessionId) {
    const s = state.sessions.find((x) => x.id === sessionId);
    if (!confirm(`确定删除需求会话「${s?.title || ""}」吗？该会话下的对话与截图将被一并删除。`)) return;
    try {
      await api(`/api/sessions/${sessionId}`, { method: "DELETE" });
      toast("已删除会话", "success");
      if (state.currentSessionId === sessionId) {
        location.reload();
        return;
      }
      await loadFolders();
      await loadSessions();
    } catch (e) {
      toast(e.message, "error");
    }
  }

  async function createNewSession(projectId, title = "", folderId = "") {
    if (!projectId) {
      toast("请先选择一个已分配的项目", "error");
      return;
    }
    try {
      const data = await api("/api/sessions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          project_id: projectId,
          title: title || "新需求讨论",
          folder_id: folderId || "",
        }),
      });
      await loadFolders();
      await loadSessions();
      await selectSession(data.session.id);
      closeModal("newSessionModal");
      $("msgInput").focus();
    } catch (e) {
      toast(e.message, "error");
    }
  }

  async function selectSession(sessionId) {
    state.currentSessionId = sessionId;
    state.pendingAttachments = [];
    renderPendingPreviews();
    renderSessionList();
    $("welcomeCard")?.classList.add("hidden");
    await refreshCurrentSession(true);
    if ($("msgRoleSelect") && state.currentSessionData?.session) {
      $("msgRoleSelect").value = state.currentSessionData.session.response_role || "";
    }
    startPolling();
  }

  function startPolling() {
    if (state.pollTimer) clearInterval(state.pollTimer);
    state.pollTimer = setInterval(async () => {
      if (!state.currentSessionId || !state.user) return;
      try {
        await refreshCurrentSession(false);
      } catch (_) {}
    }, 3000);
  }

  async function refreshCurrentSession(forceScroll = false) {
    if (!state.currentSessionId) return;
    const prevMsgCount = state.currentSessionData ? state.currentSessionData.messages.length : -1;
    const prevTaskStatus = state.currentSessionData?.active_task?.status || "";
    const prevStatus = state.currentSessionData?.session?.status || "";

    const data = await api(`/api/sessions/${state.currentSessionId}`);
    state.currentSessionData = data;

    renderHeaderAndBanner(data);

    const newMsgCount = data.messages.length;
    const newTaskStatus = data.active_task?.status || "";
    if (forceScroll || newMsgCount !== prevMsgCount || newTaskStatus !== prevTaskStatus) {
      renderMessages(data, forceScroll || newMsgCount > prevMsgCount);
    }
    if (prevStatus !== data.session.status || newMsgCount !== prevMsgCount) {
      loadSessions();
    }
  }

  function renderHeaderAndBanner(data) {
    const s = data.session;
    const req = data.latest_request;
    const access = data.access || { is_owner: true, is_project_admin: false, can_edit: true };
    const canEdit = Boolean(access.can_edit);
    const effStatus = req?.status || s.status || "CHATTING";
    const m = STATUS_META[effStatus] || STATUS_META.CHATTING;

    $("chatTitle").textContent = s.title;
    $("btnTopRename").classList.toggle("hidden", !canEdit);

    $("chatProjectBadge").textContent = s.project_name;
    $("chatProjectBadge").classList.remove("hidden");

    const jb = $("chatJiraBadge");
    if (s.jira_key) {
      jb.textContent = `Jira: ${s.jira_key}${s.jira_type ? ` (${s.jira_type})` : ""} ↗`;
      jb.href = s.jira_url || "#";
      jb.classList.remove("hidden");
    } else {
      jb.classList.add("hidden");
    }

    const fb = $("chatFolderBadge");
    if (s.folder_id && s.folder_name) {
      fb.textContent = `📁 ${s.folder_name}`;
      fb.classList.remove("hidden");
      $("btnViewActiveFolderLogs").classList.remove("hidden");
    } else {
      fb.textContent = "📁 未归类";
      fb.classList.toggle("hidden", !canEdit);
      $("btnViewActiveFolderLogs").classList.add("hidden");
    }

    const sb = $("chatStatusBadge");
    sb.textContent = m.label;
    sb.className = `badge ${m.cls}`;
    sb.classList.remove("hidden");

    const isBusy = Boolean(data.active_task && ["QUEUED", "RUNNING"].includes(data.active_task.status));

    const btnRetry = $("btnRetryPlan");
    const hasUserMsg = (data.messages || []).some((msg) => msg.role === "user");
    btnRetry.classList.toggle("hidden", !canEdit || !hasUserMsg);
    btnRetry.disabled = isBusy;

    const btnSub = $("btnSubmitRequest");
    if (!canEdit) {
      btnSub.classList.add("hidden");
    } else {
      btnSub.classList.remove("hidden");
      if (effStatus === "PENDING_REVIEW" && req) {
        btnSub.textContent = `更新待审请求 #${req.id}`;
        btnSub.disabled = !s.has_plan || isBusy;
        btnSub.title = !s.has_plan
          ? "请先与助手沟通生成业务方案"
          : `请求 #${req.id} 尚在待审核，可将最新方案更新到该请求，或另提交新请求`;
      } else if (effStatus === "DISPATCHED" || effStatus === "RUNNING") {
        btnSub.textContent = `请求 #${req.id} 执行中...`;
        btnSub.disabled = true;
        btnSub.title = "Antigravity 正在修改代码中，请等待本轮执行完成";
      } else if (effStatus === "READY_FOR_ACCEPTANCE" && req) {
        btnSub.textContent = "继续改进，提交新请求";
        btnSub.disabled = !s.has_plan || isBusy;
        btnSub.title = !s.has_plan
          ? "请先与助手沟通生成业务方案"
          : `请求 #${req.id} 正在待管理员验收，可基于当前改进继续提交新请求`;
      } else if (effStatus === "COMPLETED" && req) {
        btnSub.textContent = "继续改进，提交新请求";
        btnSub.disabled = !s.has_plan || isBusy;
        btnSub.title = !s.has_plan ? "请先与助手沟通生成业务方案" : "基于当前会话继续提交新修改请求";
      } else {
        btnSub.textContent = effStatus === "REJECTED" ? "重新提交修改请求" : "满意此方案，提交修改请求";
        btnSub.disabled = !s.has_plan || isBusy;
        btnSub.title = !s.has_plan ? "请先与助手沟通生成业务方案" : "提交当前方案给管理员审核";
      }
    }

    // Composer visible only to session owner
    $("composerWrap").classList.toggle("hidden", !canEdit);

    // Check if earlier open requests (e.g. READY_FOR_ACCEPTANCE / RUNNING) exist besides latest_request
    const otherOpenReqs = (data.session_requests || []).filter(
      (r) => (!req || r.id !== req.id) && ["READY_FOR_ACCEPTANCE", "DISPATCHED", "RUNNING"].includes(r.status)
    );
    const otherOpenNote = otherOpenReqs.length
      ? ` <span style="opacity:0.88;">（另：请求 ${otherOpenReqs
          .map((r) => `#${r.id}[${(STATUS_META[r.status] || {}).label || r.status}]`)
          .join("、")} 仍在处理中）</span>`
      : "";

    // Status Banner
    const banner = $("statusBanner");
    banner.className = "status-banner hidden";
    if (!canEdit) {
      banner.className = "status-banner acceptance";
      banner.innerHTML = `<span><strong>项目管理员只读视图</strong>：当前正在查看用户 <strong>${PortalMD.escapeHtml(s.requester_name)}</strong> 在项目「${PortalMD.escapeHtml(s.project_name)}」中的需求对话记录。</span>`;
    } else if (effStatus === "PENDING_REVIEW" && req) {
      banner.className = "status-banner pending";
      banner.innerHTML = `
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;width:100%;flex-wrap:wrap;">
          <span>修改请求 <strong>#${req.id}（${PortalMD.escapeHtml(req.title)}）</strong> 正在等待管理员审核；如在下方补充改进了方案，可直接点击右上角「更新待审请求 #${req.id}」。${otherOpenNote}</span>
          <button type="button" class="btn btn-sm" id="btnWithdrawPendingReq" data-rid="${req.id}" style="flex-shrink:0;">撤回待审</button>
        </div>`;
      $("btnWithdrawPendingReq")?.addEventListener("click", () => withdrawPendingRequest(req.id));
    } else if ((effStatus === "DISPATCHED" || effStatus === "RUNNING") && req) {
      banner.className = "status-banner running";
      banner.innerHTML = `<span>管理员已审核通过请求 <strong>#${req.id}</strong>，Antigravity 正在处理代码修改，进度会自动更新。${otherOpenNote}</span>`;
    } else if (effStatus === "READY_FOR_ACCEPTANCE" && req) {
      banner.className = "status-banner acceptance";
      banner.innerHTML = `<span>Antigravity 已完成请求 <strong>#${req.id}</strong> 的代码改动，正在等待管理员确认验收。如发现仍需调整，可在下方继续对话完善方案并点击右上角「继续改进，提交新请求」。</span>`;
    } else if (effStatus === "COMPLETED" && req) {
      banner.className = "status-banner completed";
      banner.innerHTML = `<span>请求 <strong>#${req.id}（${PortalMD.escapeHtml(req.title)}）</strong> 已验收完成！如需继续调整，可在下方发起新一轮沟通并提交新请求。${otherOpenNote}</span>`;
    } else if (effStatus === "REJECTED" && req) {
      banner.className = "status-banner rejected";
      banner.innerHTML = `<span>请求 <strong>#${req.id}</strong> 已退回/撤回：<strong>${PortalMD.escapeHtml(req.reject_reason || "请补充细节")}</strong>（可在下方继续沟通并重新提交）${otherOpenNote}</span>`;
    } else if (otherOpenReqs.length) {
      banner.className = "status-banner acceptance";
      banner.innerHTML = `<span>当前会话有未完结请求：${otherOpenReqs
        .map((r) => `<strong>#${r.id}（${(STATUS_META[r.status] || {}).label || r.status}）</strong>`)
        .join("、")}。</span>`;
    }

    $("btnSend").disabled = isBusy || state.isSending || !canEdit;
  }

  async function copyTextToClipboard(text) {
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
    ta.style.top = "-9999px";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_) {
      ok = false;
    }
    ta.remove();
    return ok;
  }

  function renderMessages(data, scrollToBottom) {
    const stream = $("chatStream");
    const parts = [];

    if (!data.messages.length && !data.active_task) {
      parts.push(`
        <div class="msg-row system">
          <div class="msg-bubble">
            已进入项目 <strong>${PortalMD.escapeHtml(data.session.project_name)}</strong> 的需求讨论会话。<br>
            请在下方直接用业务语言描述需求、<strong>Ctrl+V 粘贴截图</strong>，或直接粘贴 Jira 链接，助手会核实当前系统并给出清晰易懂的方案。
          </div>
        </div>
      `);
    }

    const sess = data.session || {};
    const req = data.latest_request;
    const access = data.access || { is_owner: true, is_project_admin: false, can_edit: true };
    const canEdit = Boolean(access.can_edit);
    const effStatus = req?.status || sess.status || "CHATTING";
    const isBusy = Boolean(data.active_task && ["QUEUED", "RUNNING"].includes(data.active_task.status));

    const msgContentMap = new Map();
    for (let idx = 0; idx < data.messages.length; idx++) {
      const msg = data.messages[idx];
      const role = msg.role;
      const isErr = msg.meta && msg.meta.is_error;
      const cls = `msg-row ${role}${isErr ? " error" : ""}`;
      const label =
        role === "user"
          ? `${PortalMD.escapeHtml(data.session.requester_name)} · ${formatTime(msg.created_at)}`
          : role === "assistant"
          ? `需求助手 · ${formatTime(msg.created_at)}`
          : formatTime(msg.created_at);

      let bodyHtml = "";
      if (role === "user") {
        bodyHtml = `<div class="msg-text-plain">${PortalMD.escapeHtml(msg.content)}</div>`;
      } else {
        bodyHtml = `<div class="md-body">${PortalMD.render(msg.content)}</div>`;
      }

      if (msg.attachments && msg.attachments.length) {
        const thumbs = msg.attachments
          .map(
            (a) =>
              `<img class="msg-att-thumb" src="${a.url}" alt="${PortalMD.escapeHtml(a.filename)}" title="点击查看大图" data-full="${a.url}" />`
          )
          .join("");
        bodyHtml += `<div class="msg-attachments">${thumbs}</div>`;
      }

      let actionsHtml = "";
      if (role === "assistant" && (msg.content || "").trim()) {
        const key = String(msg.id || idx);
        msgContentMap.set(key, msg.content || "");
        let submitBtnHtml = "";
        if (!isErr && canEdit) {
          let submitLabel = "✓ 满意此方案，提交修改需求";
          let submitDisabled = false;
          let submitTitle = "提交当前方案给管理员审核";
          if (effStatus === "PENDING_REVIEW") {
            submitLabel = `已提交需求 #${req?.id || ""}（待审核）`;
            submitDisabled = true;
            submitTitle = "当前需求已提交，正在等待管理员审核";
          } else if (effStatus === "DISPATCHED" || effStatus === "RUNNING") {
            submitLabel = `需求 #${req?.id || ""} 执行中...`;
            submitDisabled = true;
            submitTitle = "当前需求正在执行中";
          } else if (effStatus === "READY_FOR_ACCEPTANCE") {
            submitLabel = `需求 #${req?.id || ""} 待验收`;
            submitDisabled = true;
            submitTitle = "当前需求等待验收";
          } else {
            if (effStatus === "REJECTED") {
              submitLabel = "✓ 重新提交修改需求";
            }
            if (!sess.has_plan || isBusy) {
              submitDisabled = true;
              submitTitle = !sess.has_plan ? "请先与助手沟通生成业务方案" : "助手正在处理中，请稍候";
            }
          }
          submitBtnHtml = `<button type="button" class="btn-submit-msg" ${submitDisabled ? "disabled" : ""} title="${PortalMD.escapeHtml(submitTitle)}">${PortalMD.escapeHtml(submitLabel)}</button>`;
        }
        actionsHtml = `
          <div class="msg-actions">
            <button type="button" class="btn-copy-msg" data-mkey="${PortalMD.escapeHtml(key)}" title="复制本条回复（Markdown 原文）">📋 复制</button>
            ${submitBtnHtml}
          </div>
        `;
      }

      parts.push(`
        <div class="${cls}">
          ${role !== "system" ? `<div class="msg-meta">${label}</div>` : ""}
          <div class="msg-bubble">${bodyHtml}</div>
          ${actionsHtml}
        </div>
      `);
    }

    const task = data.active_task;
    if (task && (task.status === "QUEUED" || task.status === "RUNNING")) {
      const text =
        task.status === "QUEUED"
          ? `任务已进入分析队列，当前排在第 <strong>${task.queue_position}</strong> 位，请稍候...`
          : `正在核实 <strong>${PortalMD.escapeHtml(data.session.project_name)}</strong> 当前系统实现并整理方案（通常需要 15~60 秒）...`;
      parts.push(`
        <div class="thinking-card">
          <div class="spinner"></div>
          <div>${text}</div>
        </div>
      `);
    }

    stream.innerHTML = parts.join("");
    stream.querySelectorAll(".msg-att-thumb").forEach((img) => {
      img.addEventListener("click", () => {
        $("lightboxImg").src = img.dataset.full;
        $("lightbox").classList.add("open");
      });
    });
    stream.querySelectorAll(".btn-copy-msg").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const rawText = msgContentMap.get(btn.dataset.mkey) || "";
        const ok = await copyTextToClipboard(rawText);
        if (ok) {
          const orig = btn.textContent;
          btn.textContent = "✓ 已复制";
          btn.classList.add("copied");
          toast("已复制回复内容到剪贴板", "success");
          setTimeout(() => {
            btn.textContent = orig;
            btn.classList.remove("copied");
          }, 1800);
        } else {
          toast("复制失败，请手动选中复制", "error");
        }
      });
    });

    stream.querySelectorAll(".btn-submit-msg").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (!btn.disabled) {
          openSubmitModal();
        }
      });
    });

    if (scrollToBottom) {
      stream.scrollTop = stream.scrollHeight;
    }
  }

  // ---------- Attachments ----------
  async function uploadFiles(fileList) {
    if (!state.currentSessionId || !state.currentSessionData?.access?.can_edit) {
      return;
    }
    const imageFiles = Array.from(fileList).filter((f) => f.type.startsWith("image/"));
    if (!imageFiles.length) {
      toast("请粘贴或选择图片文件（PNG/JPG/WEBP/GIF）", "error");
      return;
    }
    const fd = new FormData();
    imageFiles.forEach((f, idx) => {
      const name = f.name || `screenshot_${Date.now()}_${idx}.png`;
      fd.append("files", f, name);
    });
    try {
      const data = await api(`/api/sessions/${state.currentSessionId}/attachments`, {
        method: "POST",
        body: fd,
      });
      state.pendingAttachments.push(...(data.attachments || []));
      renderPendingPreviews();
      toast(`已添加 ${data.attachments.length} 张截图`, "success");
    } catch (e) {
      toast(e.message, "error");
    }
  }

  function renderPendingPreviews() {
    const box = $("composerPreviews");
    if (!state.pendingAttachments.length) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    box.classList.remove("hidden");
    box.innerHTML = state.pendingAttachments
      .map(
        (a, idx) => `
        <div class="preview-chip">
          <img src="${a.url}" alt="${PortalMD.escapeHtml(a.filename)}" />
          <button type="button" class="preview-chip-remove" data-idx="${idx}" title="移除">×</button>
        </div>
      `
      )
      .join("");
    box.querySelectorAll(".preview-chip-remove").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.pendingAttachments.splice(Number(btn.dataset.idx), 1);
        renderPendingPreviews();
      });
    });
  }

  // ---------- Send Message ----------
  async function sendMessage() {
    if (!state.currentSessionId || state.isSending || !state.currentSessionData?.access?.can_edit) return;
    const input = $("msgInput");
    const content = input.value.trim();
    if (!content && !state.pendingAttachments.length) {
      toast("请输入需求内容或粘贴截图", "error");
      return;
    }
    const finalText = content || "请查看附带的截图，帮我分析并给出业务修改方案。";
    const attIds = state.pendingAttachments.map((a) => a.id);

    state.isSending = true;
    $("btnSend").disabled = true;
    try {
      const payload = { content: finalText, attachment_ids: attIds };
      if (state.canSwitchRole && $("msgRoleSelect")) {
        payload.response_role = $("msgRoleSelect").value;
      }
      await api(`/api/sessions/${state.currentSessionId}/messages`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      input.value = "";
      state.pendingAttachments = [];
      renderPendingPreviews();
      await refreshCurrentSession(true);
    } catch (e) {
      toast(e.message, "error");
    } finally {
      state.isSending = false;
      $("btnSend").disabled = false;
    }
  }

  // ---------- Submit Change Request ----------
  async function withdrawPendingRequest(reqId) {
    if (!state.currentSessionId || !reqId) return;
    if (!confirm(`确定撤回待审核请求 #${reqId} 吗？撤回后可继续在对话中修改方案再重新提交。`)) return;
    try {
      await api(`/api/sessions/${state.currentSessionId}/requests/${reqId}/withdraw`, {
        method: "POST",
      });
      toast(`已撤回待审核请求 #${reqId}`, "success");
      await loadFolders();
      await refreshCurrentSession(true);
      await loadSessions();
    } catch (e) {
      toast(e.message, "error");
    }
  }

  function syncSubmitConfirmLabel() {
    const req = state.currentSessionData?.latest_request;
    const isPending = req && req.status === "PENDING_REVIEW";
    if (!isPending) {
      $("btnConfirmSubmit").textContent = req ? "确认提交新请求" : "确认提交审核";
      return;
    }
    const checked = document.querySelector('input[name="submitModeRadio"]:checked')?.value || "UPDATE_PENDING";
    $("btnConfirmSubmit").textContent = checked === "UPDATE_PENDING" ? `确认更新请求 #${req.id}` : "确认另建新请求";
  }

  function openSubmitModal() {
    if (!state.currentSessionData) return;
    const s = state.currentSessionData.session;
    const req = state.currentSessionData.latest_request;
    const effStatus = req?.status || s.status || "CHATTING";

    $("submitTitle").value = (req?.title || s.title || "");
    $("submitNote").value = effStatus === "PENDING_REVIEW" ? (req?.requester_note || "") : "";
    if ($("submitScope")) {
      $("submitScope").value = (req?.estimated_scope || "MEDIUM").toUpperCase();
    }
    if (req?.req_type) {
      $("submitType").value = req.req_type;
    } else if (s.jira_type) {
      const low = s.jira_type.toLowerCase();
      if (/(bug|defect|缺陷|故障|问题|报错|异常)/.test(low)) $("submitType").value = "Bug修复";
      else if (/(story|故事|新功能|需求|feature|epic)/.test(low)) $("submitType").value = "新增功能";
      else if (/(ui|界面|交互|样式)/.test(low)) $("submitType").value = "界面优化";
      else $("submitType").value = "功能修改";
    }
    if (req?.priority && ["低", "中", "高", "紧急"].includes(req.priority)) {
      $("submitPriority").value = req.priority;
    } else if (s.jira_priority && ["低", "中", "高", "紧急"].includes(s.jira_priority)) {
      $("submitPriority").value = s.jira_priority;
    }
    fillFolderSelect($("submitFolderSelect"), req?.folder_id || s.folder_id || "");

    const ctxAlert = $("submitContextAlert");
    const modeGroup = $("submitModeGroup");
    ctxAlert.className = "alert-bar hidden";
    ctxAlert.textContent = "";
    modeGroup.classList.add("hidden");

    if (effStatus === "PENDING_REVIEW" && req) {
      modeGroup.classList.remove("hidden");
      const updateRadio = document.querySelector('input[name="submitModeRadio"][value="UPDATE_PENDING"]');
      if (updateRadio) updateRadio.checked = true;
      $("submitModeUpdateLabel").textContent = `直接更新原待审请求 #${req.id} 的方案与内容（推荐，不产生重复单据）`;
      $("submitModeNewLabel").textContent = `保留 #${req.id}，另外提交一条新请求单（新编号）`;
      ctxAlert.className = "alert-bar alert-info";
      ctxAlert.textContent = `当前请求 #${req.id} 尚在待审核（管理员未派发），更新后会自动同步最新业务方案与历史沟通到管理员审核台。`;
    } else if (effStatus === "READY_FOR_ACCEPTANCE" && req) {
      ctxAlert.className = "alert-bar alert-warning";
      ctxAlert.textContent = `请求 #${req.id} 当前处于「待管理员验收」阶段。本次提交将保留 #${req.id} 的代码改动与验收记录，并创建一条关联的新修改请求单等待管理员处理。`;
    } else if (effStatus === "COMPLETED" && req) {
      ctxAlert.className = "alert-bar alert-info";
      ctxAlert.textContent = `本次提交将基于已完成请求 #${req.id} 创建一条新的后续改进请求单，不会覆盖原记录。`;
    }

    syncSubmitConfirmLabel();
    openModal("submitModal");
  }

  async function confirmSubmitRequest() {
    if (!state.currentSessionId) return;
    const title = $("submitTitle").value.trim();
    if (!title) {
      toast("请填写需求标题", "error");
      return;
    }
    const req = state.currentSessionData?.latest_request;
    let submitMode = "CREATE_NEW";
    let targetRequestId = null;
    if (req && req.status === "PENDING_REVIEW") {
      submitMode = document.querySelector('input[name="submitModeRadio"]:checked')?.value || "UPDATE_PENDING";
      if (submitMode === "UPDATE_PENDING") targetRequestId = req.id;
    }

    $("btnConfirmSubmit").disabled = true;
    try {
      const data = await api(`/api/sessions/${state.currentSessionId}/submit`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title,
          req_type: $("submitType").value,
          priority: $("submitPriority").value,
          estimated_scope: $("submitScope") ? $("submitScope").value : "MEDIUM",
          requester_note: $("submitNote").value.trim(),
          folder_id: $("submitFolderSelect").value || "",
          submit_mode: submitMode,
          target_request_id: targetRequestId,
        }),
      });
      closeModal("submitModal");
      if (data.action === "updated") {
        toast(`已更新待审核请求 #${data.request.id} 的最新方案`, "success");
      } else {
        toast(`已提交修改请求 #${data.request.id}，等待管理员审核`, "success");
      }
      await loadFolders();
      await refreshCurrentSession(true);
      await loadSessions();
    } catch (e) {
      toast(e.message, "error");
    } finally {
      $("btnConfirmSubmit").disabled = false;
    }
  }

  // ---------- Event Bindings ----------
  function bindEvents() {
    $("btnUserLogin").addEventListener("click", doUserLogin);
    $("userLoginUsername").addEventListener("keydown", (e) => {
      if (e.key === "Enter") doUserLogin();
    });

    $("btnUserLogout").addEventListener("click", async () => {
      await api("/api/auth/logout", { method: "POST" }).catch(() => {});
      showAuthView();
    });

    $("chkManagedAll").addEventListener("change", loadSessions);

    $("btnNewFolder").addEventListener("click", () => {
      $("folderModalTitle").textContent = "新建需求文件夹";
      $("editFolderId").value = "";
      $("fmName").value = "";
      $("fmProjectId").value = "";
      $("fmDesc").value = "";
      openModal("folderModal");
      setTimeout(() => $("fmName").focus(), 50);
    });

    $("btnSaveFolder").addEventListener("click", async () => {
      const fid = $("editFolderId").value;
      const name = $("fmName").value.trim();
      if (!name) {
        toast("请填写文件夹名称", "error");
        return;
      }
      const payload = {
        name,
        project_id: $("fmProjectId").value || "",
        description: $("fmDesc").value.trim(),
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
          await api("/api/folders", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          toast("文件夹已创建", "success");
        }
        closeModal("folderModal");
        await loadFolders();
        await loadSessions();
        if (state.currentSessionId) await refreshCurrentSession(false);
      } catch (e) {
        toast(e.message, "error");
      }
    });

    $("btnConfirmMoveFolder").addEventListener("click", async () => {
      const sid = $("moveSessionId").value;
      const fid = $("moveFolderSelect").value || "";
      try {
        await api(`/api/sessions/${sid}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ folder_id: fid }),
        });
        closeModal("moveFolderModal");
        toast("已更新所属文件夹", "success");
        await loadFolders();
        await loadSessions();
        if (state.currentSessionId === sid) await refreshCurrentSession(false);
      } catch (e) {
        toast(e.message, "error");
      }
    });

    $("btnTopRename").addEventListener("click", () => {
      if (state.currentSessionId && state.currentSessionData?.access?.can_edit) {
        renameSession(state.currentSessionId);
      }
    });

    $("chatFolderBadge").addEventListener("click", () => {
      if (!state.currentSessionId || !state.currentSessionData?.access?.can_edit) return;
      $("moveSessionId").value = state.currentSessionId;
      fillFolderSelect($("moveFolderSelect"), state.currentSessionData?.session?.folder_id || "");
      openModal("moveFolderModal");
    });

    $("btnViewActiveFolderLogs").addEventListener("click", () => {
      const fid = state.currentSessionData?.session?.folder_id;
      if (fid) openFolderLogsModal(fid);
    });

    $("btnRetryPlan").addEventListener("click", async () => {
      if (!state.currentSessionId || !state.currentSessionData?.access?.can_edit) return;
      $("btnRetryPlan").disabled = true;
      try {
        const bodyObj = {};
        if (state.canSwitchRole && $("msgRoleSelect")) {
          bodyObj.response_role = $("msgRoleSelect").value;
        }
        await api(`/api/sessions/${state.currentSessionId}/retry`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(bodyObj),
        });
        toast("已重新提交本轮方案分析，请稍候...", "success");
        await refreshCurrentSession(true);
      } catch (e) {
        toast(e.message, "error");
        $("btnRetryPlan").disabled = false;
      }
    });

    $("btnNewSession").addEventListener("click", async () => {
      await Promise.all([loadProjects(), loadFolders()]);
      if (!state.projects.length) {
        toast("您尚未被分配任何可访问项目，请联系管理员分配项目", "error");
        return;
      }
      $("modalSessionTitle").value = "";
      fillFolderSelect(
        $("modalFolderSelect"),
        state.selectedFolderFilter !== "ALL" && state.selectedFolderFilter !== "UNFILED" ? state.selectedFolderFilter : ""
      );
      openModal("newSessionModal");
    });

    $("btnJiraImport").addEventListener("click", async () => {
      await Promise.all([loadProjects(), loadFolders()]);
      if (!state.projects.length) {
        toast("您尚未被分配任何可访问项目，请联系管理员分配项目", "error");
        return;
      }
      $("jiUrl").value = "";
      $("jiExtraNote").value = "";
      fillFolderSelect(
        $("jiFolderSelect"),
        state.selectedFolderFilter !== "ALL" && state.selectedFolderFilter !== "UNFILED" ? state.selectedFolderFilter : ""
      );
      $("jiAutoDevBox").classList.toggle("hidden", $("jiMode").value !== "direct_review");
      openModal("jiraImportModal");
      setTimeout(() => $("jiUrl").focus(), 50);
    });

    $("jiMode").addEventListener("change", () => {
      $("jiAutoDevBox").classList.toggle("hidden", $("jiMode").value !== "direct_review");
    });

    $("btnConfirmJiraImport").addEventListener("click", async () => {
      const jira_url = $("jiUrl").value.trim();
      const project_id = $("jiProjectSelect").value;
      if (!jira_url) {
        toast("请粘贴 Jira 链接或单号", "error");
        return;
      }
      if (!project_id) {
        toast("请选择目标项目", "error");
        return;
      }
      const btn = $("btnConfirmJiraImport");
      btn.disabled = true;
      btn.textContent = "拉取中...";
      try {
        const res = await api("/api/jira/import", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            project_id,
            folder_id: $("jiFolderSelect").value || "",
            mode: $("jiMode").value,
            auto_dev_refine: $("jiAutoDevRefine").checked,
            jira_url,
            extra_note: $("jiExtraNote").value.trim(),
          }),
        });
        closeModal("jiraImportModal");
        const j = res.jira || {};
        toast(
          res.mode === "direct_review"
            ? `已拉取 ${j.key}（${j.mapped_req_type}）并直通研发审核台 (#${res.request?.id})`
            : `已拉取 ${j.key}（${j.mapped_req_type}，图 ${j.images_saved || 0} 张），正在生成方案...`,
          "success"
        );
        await loadFolders();
        await loadSessions();
        if (res.session?.id) await selectSession(res.session.id);
      } catch (e) {
        toast(e.message, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "立即拉取并提交";
      }
    });

    $("btnConfirmNewSession").addEventListener("click", () => {
      createNewSession(
        $("modalProjectSelect").value,
        $("modalSessionTitle").value.trim(),
        $("modalFolderSelect").value || ""
      );
    });

    $("btnWelcomeStart").addEventListener("click", () => {
      createNewSession($("welcomeProjectSelect").value, "", $("welcomeFolderSelect").value || "");
    });

    $("btnAttach").addEventListener("click", () => $("fileInput").click());
    $("fileInput").addEventListener("change", (e) => {
      if (e.target.files?.length) {
        uploadFiles(e.target.files);
        e.target.value = "";
      }
    });

    document.addEventListener("paste", (e) => {
      if (!state.currentSessionId || !state.currentSessionData?.access?.can_edit) return;
      const items = e.clipboardData?.items;
      if (!items) return;
      const imgs = [];
      for (const it of items) {
        if (it.kind === "file" && it.type.startsWith("image/")) {
          const f = it.getAsFile();
          if (f) imgs.push(f);
        }
      }
      if (imgs.length) {
        e.preventDefault();
        uploadFiles(imgs);
      }
    });

    const box = $("composerBox");
    box.addEventListener("dragover", (e) => {
      e.preventDefault();
      box.classList.add("dragover");
    });
    box.addEventListener("dragleave", () => box.classList.remove("dragover"));
    box.addEventListener("drop", (e) => {
      e.preventDefault();
      box.classList.remove("dragover");
      if (e.dataTransfer?.files?.length) uploadFiles(e.dataTransfer.files);
    });

    $("btnSend").addEventListener("click", sendMessage);
    $("msgInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        sendMessage();
      }
    });

    $("btnSubmitRequest").addEventListener("click", openSubmitModal);
    $("btnConfirmSubmit").addEventListener("click", confirmSubmitRequest);
    document.querySelectorAll('input[name="submitModeRadio"]').forEach((r) => {
      r.addEventListener("change", syncSubmitConfirmLabel);
    });

    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.closeModal));
    });

    $("lightbox").addEventListener("click", () => $("lightbox").classList.remove("open"));
  }

  bindEvents();
  checkUserAuth();
})();
