(function () {
  const $ = (id) => document.getElementById(id);

  const state = {
    portalUrl: "",
    userToken: "",
    user: null,
    projects: [],
    folders: [],
    jiraIssue: null,
    activeTabId: null,
    activeTabUrl: "",
  };

  function setStatus(html, type = "info") {
    const box = $("statusBox");
    box.className = `status ${type}`;
    box.innerHTML = html;
  }

  function escapeHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function extractKeyFromUrl(url) {
    if (!url) return null;
    let m = url.match(/\/browse\/([A-Z][A-Z0-9_]+-\d+)/i);
    if (m) return m[1].toUpperCase();
    m = url.match(/\/projects\/[^/?#]+\/issues\/([A-Z][A-Z0-9_]+-\d+)/i);
    if (m) return m[1].toUpperCase();
    m = url.match(/\/issues\/([A-Z][A-Z0-9_]+-\d+)/i);
    if (m) return m[1].toUpperCase();
    m = url.match(/[?&]selectedIssue=([A-Z][A-Z0-9_]+-\d+)/i);
    if (m) return m[1].toUpperCase();
    return null;
  }

  function authHeaders(extra = {}) {
    const h = { ...extra };
    if (state.userToken) h["X-User-Token"] = state.userToken;
    return h;
  }

  async function loadSavedConfig() {
    const saved = await chrome.storage.local.get(["portalUrl", "userToken", "lastProjectId", "sendMode"]);
    state.portalUrl = (saved.portalUrl || "http://127.0.0.1:8765").replace(/\/+$/, "");
    state.userToken = saved.userToken || "";
    $("portalUrl").value = state.portalUrl;
    if (saved.sendMode) $("sendMode").value = saved.sendMode;
    $("autoDevWrap").classList.toggle("hidden", $("sendMode").value !== "direct_review");
    return saved;
  }

  async function connectPortal(savedProjectId = "") {
    const base = $("portalUrl").value.trim().replace(/\/+$/, "");
    if (!base) return false;
    state.portalUrl = base;
    await chrome.storage.local.set({ portalUrl: base });
    $("portalHint").textContent = "正在连接...";
    try {
      const meResp = await fetch(`${base}/api/auth/me`, { headers: authHeaders() });
      if (!meResp.ok) throw new Error(`HTTP ${meResp.status}`);
      const me = await meResp.json();

      if (!me.authenticated || !me.user) {
        state.user = null;
        state.projects = [];
        $("extLoginBox").classList.remove("hidden");
        $("extUserBar").classList.add("hidden");
        $("portalHint").textContent = "已连接平台，请输入管理员为您添加的用户名";
        $("projectSelect").innerHTML = `<option value="">（请先登录）</option>`;
        $("folderSelect").innerHTML = `<option value="">（不归入文件夹）</option>`;
        updatePushButton();
        return false;
      }

      state.user = me.user;
      $("extLoginBox").classList.add("hidden");
      $("extUserBar").classList.remove("hidden");
      $("extUserLabel").textContent =
        me.user.username && me.user.username !== me.user.display_name
          ? `${me.user.display_name} (@${me.user.username})`
          : me.user.display_name || me.user.username;

      const [pResp, fResp] = await Promise.all([
        fetch(`${base}/api/projects`, { headers: authHeaders() }),
        fetch(`${base}/api/folders`, { headers: authHeaders() }),
      ]);
      if (!pResp.ok) throw new Error(`HTTP ${pResp.status}`);
      const pData = await pResp.json();
      const fData = fResp.ok ? await fResp.json() : { folders: [] };
      state.projects = pData.projects || [];
      state.folders = fData.folders || [];

      $("projectSelect").innerHTML = state.projects.length
        ? state.projects.map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join("")
        : `<option value="">（管理员尚未给您分配项目）</option>`;
      if (savedProjectId && state.projects.some((p) => p.id === savedProjectId)) {
        $("projectSelect").value = savedProjectId;
      }

      $("folderSelect").innerHTML =
        `<option value="">（不归入文件夹）</option>` +
        state.folders.map((f) => `<option value="${escapeHtml(f.id)}">📁 ${escapeHtml(f.name)}</option>`).join("");

      $("portalHint").textContent = `已连接：您有 ${state.projects.length} 个已分配项目，${state.folders.length} 个文件夹`;
      updatePushButton();
      return true;
    } catch (e) {
      $("portalHint").textContent = `连接失败：${e.message}（请确认地址与端口，如 http://192.168.1.100:8765）`;
      state.projects = [];
      updatePushButton();
      return false;
    }
  }

  async function doExtLogin() {
    const username = $("extUsername").value.trim();
    if (!username) {
      setStatus("请输入用户名", "err");
      return;
    }
    try {
      const resp = await fetch(`${state.portalUrl}/api/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
      state.userToken = data.token || "";
      await chrome.storage.local.set({ userToken: state.userToken });
      setStatus("登录成功！", "ok");
      await connectPortal("");
    } catch (e) {
      setStatus(`登录失败：${escapeHtml(e.message)}`, "err");
    }
  }

  // Runs inside the active Jira tab so it automatically reuses the browser's Jira login session
  async function scrapeOrFetchJiraInPage(issueKey, pageUrl) {
    const parsed = new URL(pageUrl);
    let base = `${parsed.protocol}//${parsed.host}`;
    for (const marker of ["/browse/", "/projects/", "/issues/"]) {
      if (parsed.pathname.includes(marker)) {
        const prefix = parsed.pathname.split(marker)[0].replace(/\/+$/, "");
        if (prefix) base += prefix;
        break;
      }
    }

    // 1. Try Jira REST API v2 with current browser session cookies
    try {
      const apiUrl = `${base}/rest/api/2/issue/${encodeURIComponent(issueKey)}?fields=summary,description,issuetype,priority,status,reporter,assignee,comment,attachment,labels,components`;
      const resp = await fetch(apiUrl, { credentials: "include", headers: { Accept: "application/json" } });
      if (resp.ok) {
        const raw = await resp.json();
        const f = raw.fields || {};
        const comments = ((f.comment && f.comment.comments) || []).slice(-12).map((c) => ({
          author: (c.author && c.author.displayName) || "",
          created: c.created || "",
          body: c.body || "",
        }));
        const imageAtts = (f.attachment || [])
          .filter((a) => {
            const mime = (a.mimeType || "").toLowerCase();
            const name = (a.filename || "").toLowerCase();
            return mime.startsWith("image/") || /\.(png|jpe?g|webp|gif|bmp)$/.test(name);
          })
          .slice(0, 6);

        const uploadedImages = [];
        for (const att of imageAtts) {
          try {
            if (!att.content || (att.size && att.size > 10 * 1024 * 1024)) continue;
            const imgResp = await fetch(att.content, { credentials: "include" });
            if (!imgResp.ok) continue;
            const blob = await imgResp.blob();
            const b64 = await new Promise((resolve, reject) => {
              const reader = new FileReader();
              reader.onloadend = () => resolve(reader.result);
              reader.onerror = reject;
              reader.readAsDataURL(blob);
            });
            uploadedImages.push({
              filename: att.filename || "jira_img.png",
              mime_type: att.mimeType || blob.type || "image/png",
              data_base64: String(b64),
            });
          } catch (_) {}
        }

        return {
          ok: true,
          source: "rest_api",
          issue: {
            key: issueKey,
            url: `${base}/browse/${issueKey}`,
            summary: f.summary || "",
            description: f.description || "",
            issue_type: (f.issuetype && f.issuetype.name) || "",
            priority: (f.priority && f.priority.name) || "",
            status: (f.status && f.status.name) || "",
            reporter: (f.reporter && f.reporter.displayName) || "",
            assignee: (f.assignee && f.assignee.displayName) || "",
            labels: f.labels || [],
            components: (f.components || []).map((c) => c.name).filter(Boolean),
            comments,
          },
          uploaded_images: uploadedImages,
        };
      }
    } catch (_) {}

    // 2. Fallback: scrape DOM directly from the open Jira page
    const pickText = (sel) => {
      const el = document.querySelector(sel);
      return el ? el.innerText.trim() : "";
    };
    const comments = Array.from(document.querySelectorAll(".activity-comment")).slice(-10).map((el) => ({
      author: el.querySelector(".user-hover")?.innerText?.trim() || "",
      created: el.querySelector("time")?.getAttribute("datetime") || "",
      body: el.querySelector(".action-body")?.innerText?.trim() || "",
    })).filter((c) => c.body);

    return {
      ok: true,
      source: "dom_fallback",
      issue: {
        key: issueKey,
        url: `${base}/browse/${issueKey}`,
        summary: pickText("#summary-val") || document.title.replace(/\s*-\s*Jira.*$/i, "").trim(),
        description: pickText("#description-val"),
        issue_type: pickText("#type-val"),
        priority: pickText("#priority-val"),
        status: pickText("#status-val"),
        reporter: pickText("#reporter-val"),
        assignee: pickText("#assignee-val"),
        labels: [],
        components: [],
        comments,
      },
      uploaded_images: [],
    };
  }

  async function detectCurrentJira() {
    $("jiraPreview").innerHTML = `<span style="color:#64748b;">正在读取当前标签页的 Jira 需求单...</span>`;
    state.jiraIssue = null;
    updatePushButton();

    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab || !tab.id || !tab.url) {
      $("jiraPreview").innerHTML = `<span style="color:#b91c1c;">无法读取当前标签页</span>`;
      return;
    }
    state.activeTabId = tab.id;
    state.activeTabUrl = tab.url;

    const key = extractKeyFromUrl(tab.url);
    if (!key) {
      $("jiraPreview").innerHTML = `
        <div style="color:#b45309;font-weight:600;margin-bottom:4px;">当前页面不是 Jira 需求单详情页</div>
        <div style="font-size:12px;color:#64748b;">请先打开类似 <code>.../browse/PROJ-123</code> 或 <code>.../projects/PROJ/issues/PROJ-101</code> 的 Jira 需求页面后再点击本插件。</div>
      `;
      return;
    }

    try {
      const results = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: scrapeOrFetchJiraInPage,
        args: [key, tab.url],
      });
      const res = results && results[0] && results[0].result;
      if (!res || !res.ok || !res.issue) {
        throw new Error("未能读取 Jira 页面内容");
      }
      state.jiraIssue = res;
      const iss = res.issue;
      $("jiraPreview").innerHTML = `
        <div class="issue-title">[${escapeHtml(iss.key)}] ${escapeHtml(iss.summary || "（无标题）")}</div>
        <div class="badges">
          <span class="badge">Type: ${escapeHtml(iss.issue_type || "未标注")}</span>
          <span class="badge warn">优先级: ${escapeHtml(iss.priority || "默认")}</span>
          <span class="badge muted">评论 ${iss.comments.length} 条</span>
          <span class="badge muted">截图 ${res.uploaded_images.length} 张</span>
        </div>
      `;
      updatePushButton();
    } catch (e) {
      $("jiraPreview").innerHTML = `<span style="color:#b91c1c;">读取 Jira 失败：${escapeHtml(e.message)}</span>`;
    }
  }

  function updatePushButton() {
    $("btnPush").disabled = !(state.user && state.jiraIssue && state.projects.length > 0);
  }

  async function pushToPortal() {
    if (!state.jiraIssue || !state.user) return;
    const project_id = $("projectSelect").value;
    const mode = $("sendMode").value;
    if (!project_id) {
      setStatus("请先选择已分配的目标项目", "err");
      return;
    }

    await chrome.storage.local.set({
      lastProjectId: project_id,
      sendMode: mode,
    });

    const btn = $("btnPush");
    btn.disabled = true;
    btn.textContent = "正在推送与上传截图...";
    setStatus("正在将 Jira 需求、评论与截图发送到需求平台...", "info");

    try {
      const resp = await fetch(`${state.portalUrl}/api/jira/import`, {
        method: "POST",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({
          project_id,
          folder_id: $("folderSelect").value || "",
          mode,
          auto_dev_refine: $("autoDevRefine").checked,
          jira_url: state.jiraIssue.issue.url,
          extra_note: $("extraNote").value.trim(),
          issue_data: state.jiraIssue.issue,
          uploaded_images: state.jiraIssue.uploaded_images || [],
        }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);

      if (data.mode === "direct_review") {
        const adminUrl = `${state.portalUrl}/admin`;
        setStatus(
          `<strong>已直通研发审核台！</strong><br>单号：#${data.request.id}（${escapeHtml(data.jira.mapped_req_type)}，已传图 ${data.jira.images_saved} 张）${data.refine_task ? "<br>已自动触发 AI 生成开发技术方案。" : ""}<br><a href="${adminUrl}" target="_blank">打开管理后台审核 →</a>`,
          "ok"
        );
      } else {
        const chatUrl = `${state.portalUrl}/?session=${encodeURIComponent(data.session.id)}`;
        setStatus(
          `<strong>已导入并开始按 ${escapeHtml(data.jira.mapped_req_type)} 生成业务方案！</strong><br><a href="${chatUrl}" target="_blank">立即打开该需求对话 →</a>`,
          "ok"
        );
      }
    } catch (e) {
      setStatus(`推送失败：${escapeHtml(e.message)}`, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "一键推送到 Antigravity";
    }
  }

  $("btnConnectPortal").addEventListener("click", () => connectPortal($("projectSelect").value));
  $("btnExtLogin").addEventListener("click", doExtLogin);
  $("extUsername").addEventListener("keydown", (e) => {
    if (e.key === "Enter") doExtLogin();
  });
  $("btnExtLogout").addEventListener("click", async () => {
    state.userToken = "";
    state.user = null;
    await chrome.storage.local.remove("userToken");
    await connectPortal("");
  });
  $("btnReload").addEventListener("click", async () => {
    await connectPortal($("projectSelect").value);
    await detectCurrentJira();
  });
  $("sendMode").addEventListener("change", () => {
    $("autoDevWrap").classList.toggle("hidden", $("sendMode").value !== "direct_review");
  });
  $("btnPush").addEventListener("click", pushToPortal);

  (async function init() {
    const saved = await loadSavedConfig();
    await Promise.all([connectPortal(saved.lastProjectId || ""), detectCurrentJira()]);
  })();
})();
