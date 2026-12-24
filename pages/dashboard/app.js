(() => {
  "use strict";

  const PLUGIN_ID = "astrbot_plugin_setu_box";

  // -------------------------------------------------------------------------
  // Dynamic Bridge Discovery (handles bridge-sdk.js injected at end of <body>)
  // -------------------------------------------------------------------------
  function getBridge() {
    return window.AstrBotPluginView || window.AstrBotPluginPage || null;
  }

  async function waitForBridge(timeoutMs = 800) {
    const start = performance.now();
    while (!getBridge() && performance.now() - start < timeoutMs) {
      await new Promise((r) => setTimeout(r, 30));
    }
    return getBridge();
  }

  function unwrapResponse(raw) {
    if (!raw || typeof raw !== "object") return raw;
    // AstrBot bridge proxy may wrap Quart JSON in { data: {...} } or return directly
    if (raw.status === "ok" || raw.status === "error") return raw;
    if (raw.data && typeof raw.data === "object" && (raw.data.status || raw.data.plugin || raw.data.sessions)) {
      return raw.data;
    }
    return raw;
  }

  async function apiGet(path) {
    const b = getBridge();
    if (b && typeof b.apiGet === "function") {
      const res = unwrapResponse(await b.apiGet(path));
      if (res && res.status === "error") throw new Error(res.message || "请求失败");
      return res;
    }
    const resp = await fetch(`/api/plug/${PLUGIN_ID}/${path}`, {
      method: "GET",
      credentials: "same-origin",
    });
    const data = unwrapResponse(await resp.json().catch(() => ({})));
    if (!resp.ok || data.status === "error") {
      throw new Error(data.message || `HTTP ${resp.status}`);
    }
    return data;
  }

  async function apiPost(path, body) {
    const b = getBridge();
    if (b && typeof b.apiPost === "function") {
      const res = unwrapResponse(await b.apiPost(path, body || {}));
      if (res && res.status === "error") throw new Error(res.message || "提交失败");
      return res;
    }
    const resp = await fetch(`/api/plug/${PLUGIN_ID}/${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify(body || {}),
    });
    const data = unwrapResponse(await resp.json().catch(() => ({})));
    if (!resp.ok || data.status === "error") {
      throw new Error(data.message || `HTTP ${resp.status}`);
    }
    return data;
  }

  // -------------------------------------------------------------------------
  // Theme Sync (URL query + postMessage + AstrBot bridge onContext)
  // -------------------------------------------------------------------------
  function applyTheme(theme) {
    if (theme === "dark" || theme === "light") {
      document.documentElement.dataset.theme = theme;
    }
  }
  applyTheme(new URLSearchParams(window.location.search).get("theme"));
  window.addEventListener("message", (evt) => {
    if (evt.data && (evt.data.theme === "dark" || evt.data.theme === "light")) {
      applyTheme(evt.data.theme);
    }
  });

  // -------------------------------------------------------------------------
  // State & Helpers
  // -------------------------------------------------------------------------
  let state = {
    settings: {},
    sources: [],
    sessions: [],
    revoke_queue: [],
    tag_aliases: {},
    custom_blocked_tags: [],
    hard_blocked_count: 0,
    custom_setu_apis: [],
    custom_doujinshi_apis: [],
    jm_api_domains: [],
  };
  let sessionFilter = "";
  let toastTimer = null;

  function esc(val) {
    const el = document.createElement("span");
    el.textContent = String(val ?? "");
    return el.innerHTML;
  }

  function showToast(msg, isError = false) {
    const toast = document.getElementById("toast");
    toast.textContent = msg;
    toast.classList.toggle("error", isError);
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      toast.hidden = true;
    }, 3600);
  }

  function setConnStatus(ok, label) {
    const badge = document.getElementById("conn-badge");
    const txt = document.getElementById("conn-label");
    badge.className = `badge ${ok ? "badge-ok" : "badge-danger"}`;
    txt.textContent = label;
  }

  function fmtCountdown(execTs) {
    if (!execTs) return "-";
    const diff = Math.round(execTs - Date.now() / 1000);
    const timeStr = new Date(execTs * 1000).toLocaleTimeString();
    if (diff <= 0) return `即将执行 (${timeStr})`;
    if (diff < 60) return `剩余 ${diff}s (${timeStr})`;
    const min = Math.floor(diff / 60);
    const sec = diff % 60;
    return `剩余 ${min}m${sec}s (${timeStr})`;
  }

  // -------------------------------------------------------------------------
  // Accessible Tabs + `beforematch` Sync
  // -------------------------------------------------------------------------
  function setupTabs() {
    const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
    const panels = Array.from(document.querySelectorAll('[role="tabpanel"]'));

    function selectTab(targetTab, shouldFocus = false) {
      tabs.forEach((tab, idx) => {
        const active = tab === targetTab;
        tab.setAttribute("aria-selected", active ? "true" : "false");
        tab.toggleAttribute("focusgroupstart", active);
        const panel = panels[idx];
        if (!panel) return;
        if (active) {
          panel.removeAttribute("hidden");
          panel.setAttribute("tabindex", "0");
        } else {
          panel.hidden = "until-found";
          panel.removeAttribute("tabindex");
        }
      });
      targetTab.scrollIntoView({ block: "nearest", inline: "nearest" });
      if (shouldFocus) targetTab.focus();
    }

    tabs.forEach((tab, idx) => {
      tab.addEventListener("click", () => selectTab(tab, false));
      tab.addEventListener("keydown", (ev) => {
        let nextIdx = -1;
        if (ev.key === "ArrowRight") nextIdx = (idx + 1) % tabs.length;
        else if (ev.key === "ArrowLeft") nextIdx = (idx - 1 + tabs.length) % tabs.length;
        else if (ev.key === "Home") nextIdx = 0;
        else if (ev.key === "End") nextIdx = tabs.length - 1;
        if (nextIdx >= 0) {
          ev.preventDefault();
          selectTab(tabs[nextIdx], true);
        }
      });
    });

    panels.forEach((panel, idx) => {
      panel.addEventListener("beforematch", () => {
        if (tabs[idx]) selectTab(tabs[idx], false);
      });
    });
  }

  // -------------------------------------------------------------------------
  // Native <dialog> Light-Dismiss Fallback for Safari / older browsers
  // -------------------------------------------------------------------------
  function setupDialogs() {
    document.querySelectorAll("[data-close-dialog]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const dlg = document.getElementById(btn.getAttribute("data-close-dialog"));
        if (dlg && dlg.open) dlg.close();
      });
    });

    if (!("closedBy" in HTMLDialogElement.prototype)) {
      const outside = (e, dialog) => {
        const r = dialog.getBoundingClientRect();
        return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
      };
      document.querySelectorAll('dialog[closedby="any"]').forEach((dialog) => {
        let pressedOutside = false;
        dialog.addEventListener("pointerdown", (e) => {
          pressedOutside = outside(e, dialog);
        });
        dialog.addEventListener("pointerup", (e) => {
          if (pressedOutside && outside(e, dialog) && dialog.open) dialog.close();
        });
      });
    }
  }

  // -------------------------------------------------------------------------
  // Renderers
  // -------------------------------------------------------------------------
  function renderAll() {
    const settings = state.settings || {};
    const sessions = state.sessions || [];
    const sources = state.sources || [];
    const revokes = state.revoke_queue || [];
    const setuApis = state.custom_setu_apis || [];
    const djApis = state.custom_doujinshi_apis || [];

    document.getElementById("version-pill").textContent = (state.plugin && state.plugin.version) || "v1.0.14";
    document.getElementById("kpi-rating").textContent = String(settings.default_rating_mode || "sfw").toUpperCase();
    document.getElementById("kpi-sessions").textContent = String(sessions.length);
    document.getElementById("kpi-cooling").textContent = String(sources.filter((s) => s.cooling_down).length);
    document.getElementById("kpi-revokes").textContent = String(revokes.length);
    document.getElementById("hard-blocked-count").textContent = String(state.hard_blocked_count || 0);

    document.getElementById("count-sessions").textContent = String(sessions.length);
    document.getElementById("count-sources").textContent = String(sources.length);
    document.getElementById("count-custom").textContent = String(setuApis.length + djApis.length);
    document.getElementById("count-revokes").textContent = String(revokes.length);

    renderDoujinshiLimitCard();
    renderSessionsTable();
    renderSourcesTable();
    renderJmDomainChips();
    renderCustomApiCards();
    renderBlockedChips();
    renderAliasesList();
    renderRevokesTable();

    document.getElementById("custom-setu-json").value = JSON.stringify(setuApis, null, 2);
    document.getElementById("custom-dj-json").value = JSON.stringify(djApis, null, 2);
  }

  function renderDoujinshiLimitCard() {
    const settings = state.settings || {};
    const rawLimit = settings.doujinshi_max_pages;
    const limit = typeof rawLimit === "number" && Number.isFinite(rawLimit) ? rawLimit : 100;
    const overridden = Boolean(settings.doujinshi_max_pages_overridden);

    const badge = document.getElementById("dj-limit-badge");
    const srcBadge = document.getElementById("dj-limit-source-badge");
    const input = document.getElementById("dj-max-pages-input");

    if (badge) {
      badge.textContent = limit <= 0 ? "不限页数" : `${limit} 页`;
    }
    if (srcBadge) {
      srcBadge.textContent = overridden ? "控制台热覆盖" : "跟随插件配置";
      srcBadge.className = overridden ? "badge badge-ok" : "badge badge-muted";
    }
    if (input && document.activeElement !== input) {
      input.value = String(limit);
    }

    document.querySelectorAll("[data-dj-preset]").forEach((btn) => {
      const val = Number(btn.getAttribute("data-dj-preset"));
      btn.classList.toggle("is-active", val === limit);
    });
  }

  function renderSessionsTable() {
    const tbody = document.getElementById("sessions-tbody");
    const q = sessionFilter.trim().toLowerCase();
    const list = (state.sessions || []).filter((s) => {
      if (!q) return true;
      return (
        String(s.session_id || "").toLowerCase().includes(q) ||
        String(s.note || "").toLowerCase().includes(q)
      );
    });

    if (!list.length) {
      tbody.innerHTML =
        '<tr><td colspan="9" class="empty-cell">暂无匹配的会话覆盖策略，点击右上角「+ 新增会话策略」快速配置</td></tr>';
      return;
    }

    const qualityLabels = { original: "原图", regular: "高清", small: "省流" };
    const globalQuality = String((state.settings && state.settings.setu_image_quality) || "regular").toLowerCase();
    const globalQualityLabel = qualityLabels[globalQuality] || "高清";
    const globalDelay = Number((state.settings && state.settings.auto_revoke_delay) || 0);
    const globalRevokeOn = globalDelay > 0 && Boolean(
      (state.settings && state.settings.auto_revoke_setu) || (state.settings && state.settings.auto_revoke_doujinshi)
    );

    tbody.innerHTML = list
      .map((s) => {
        const sid = esc(s.session_id);
        const mode = String(s.rating_mode || "sfw").toLowerCase();
        const qVal = s.image_quality_override ? String(s.image_quality_override).toLowerCase() : "";
        let qClass = "is-inherit";
        let qLabel = `跟随全局 (${globalQualityLabel})`;
        if (qVal && qualityLabels[qVal]) {
          qClass = `qual-${qVal}`;
          qLabel = qualityLabels[qVal];
        }
        const revState = s.auto_revoke_override;
        const effDelay =
          s.auto_revoke_delay_override !== null && s.auto_revoke_delay_override !== undefined && Number(s.auto_revoke_delay_override) > 0
            ? Number(s.auto_revoke_delay_override)
            : (globalDelay > 0 ? globalDelay : 120);
        let revClass = "is-inherit";
        let revLabel = globalRevokeOn ? `跟随全局 (${globalDelay}s)` : "跟随全局 (关)";
        if (revState === true) {
          revClass = "is-on";
          revLabel = `开启 (${effDelay}s)`;
        } else if (revState === false) {
          revClass = "is-off";
          revLabel = "已关闭";
        }

        const overrides =
          [
            s.delivery_mode_override ? `发送:${s.delivery_mode_override}` : "",
            s.r18_docx_override === true ? "DOCX:开" : s.r18_docx_override === false ? "DOCX:关" : "",
            s.auto_revoke_delay_override !== null && s.auto_revoke_delay_override !== undefined
              ? `延迟:${s.auto_revoke_delay_override}s`
              : "",
          ]
            .filter(Boolean)
            .join(" · ") || "继承全局";

        return `<tr>
          <th><code>${sid}</code></th>
          <td>
            <button type="button" class="inline-toggle ${s.enabled ? "is-on" : "is-off"}" data-toggle-field="enabled" data-sid="${sid}" title="点击切换总开关">
              <span class="pulse-dot" aria-hidden="true"></span>${s.enabled ? "已启用" : "已禁用"}
            </button>
          </td>
          <td>
            <select class="inline-select mode-${esc(mode)}" data-inline-rating="${sid}" aria-label="切换 ${sid} 的内容分级">
              <option value="sfw" ${mode === "sfw" ? "selected" : ""}>SFW</option>
              <option value="mix" ${mode === "mix" ? "selected" : ""}>MIX</option>
              <option value="r18" ${mode === "r18" ? "selected" : ""}>R18</option>
            </select>
          </td>
          <td>
            <div class="mod-pills">
              <button type="button" class="inline-toggle ${s.allow_setu ? "is-on" : "is-off"}" data-toggle-field="allow_setu" data-sid="${sid}">色图 ${s.allow_setu ? "✓" : "✕"}</button>
              <button type="button" class="inline-toggle ${s.allow_doujinshi ? "is-on" : "is-off"}" data-toggle-field="allow_doujinshi" data-sid="${sid}">本子 ${s.allow_doujinshi ? "✓" : "✕"}</button>
            </div>
          </td>
          <td>
            <button type="button" class="inline-toggle ${qClass}" data-cycle-quality="${sid}" title="点击循环切换清晰度：跟随全局 / 原图 / 高清 / 省流">
              ${esc(qLabel)}
            </button>
          </td>
          <td>
            <button type="button" class="inline-toggle ${revClass}" data-toggle-revoke="${sid}" title="点击快速切换自动撤回开关（编辑弹窗可还原跟随全局）">
              ${esc(revLabel)}
            </button>
          </td>
          <td>${esc(overrides)}</td>
          <td>${esc(s.note || "—")}</td>
          <td>
            <div class="row-actions">
              <button type="button" class="btn btn-sm btn-secondary" data-edit-sess="${sid}">编辑</button>
              <button type="button" class="btn btn-sm btn-danger" data-del-sess="${sid}">删除</button>
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  function renderSourcesTable() {
    const tbody = document.getElementById("sources-tbody");
    const sources = state.sources || [];
    if (!sources.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="empty-cell">暂无数据源监控记录</td></tr>';
      return;
    }
    tbody.innerHTML = sources
      .map((src) => {
        const badge = src.cooling_down
          ? `<span class="badge badge-danger"><span class="pulse-dot" aria-hidden="true"></span>冷却 ${src.cooldown_remaining_sec}s</span>`
          : '<span class="badge badge-ok"><span class="pulse-dot" aria-hidden="true"></span>就绪</span>';
        return `<tr>
          <th><code>${esc(src.name)}</code></th>
          <td><span class="badge badge-muted">${esc(src.kind)}</span></td>
          <td>${badge}</td>
          <td>${src.ok_count} / ${src.fail_count}</td>
          <td>${src.last_latency_ms} ms</td>
          <td title="${esc(src.last_error || "")}">${esc(src.last_error || "—")}</td>
          <td>
            <button type="button" class="btn btn-sm btn-secondary" data-reset-src="${esc(src.name)}">解除冷却</button>
          </td>
        </tr>`;
      })
      .join("");
  }

  function renderJmDomainChips() {
    const box = document.getElementById("jm-domains-chips");
    const domains = state.jm_api_domains || [];
    if (!domains.length) {
      box.innerHTML = '<span class="hint">暂无 JM 域名，请在下方添加。</span>';
      return;
    }
    box.innerHTML = domains
      .map(
        (d, idx) =>
          `<span class="chip"><code>${esc(d)}</code><button type="button" class="chip-rm" data-rm-jm="${idx}" aria-label="移除 ${esc(d)}">✕</button></span>`
      )
      .join("");
  }

  function renderCustomApiCards() {
    const renderGroup = (containerId, kind, list) => {
      const box = document.getElementById(containerId);
      if (!list.length) {
        box.innerHTML = `<div class="empty-box">暂无自定义${kind === "setu" ? "色图" : "本子"} API，点击右上角新增</div>`;
        return;
      }
      box.innerHTML = list
        .map(
          (api, idx) => `<article class="api-card">
            <div class="api-card-top">
              <div class="api-card-title">
                <span class="badge badge-accent">${esc(api.method || "GET")}</span>
                <span>${esc(api.name)}</span>
              </div>
              <button type="button" class="inline-toggle ${api.enabled !== false ? "is-on" : "is-off"}" data-toggle-api="${kind}:${idx}">
                ${api.enabled !== false ? "已启用" : "已停用"}
              </button>
            </div>
            <div class="api-card-url">${esc(api.url)}</div>
            <div class="api-card-foot">
              <span class="hint-inline">参数: <code>${esc(api.tag_param || "tag")}</code></span>
              <div class="row-actions">
                <button type="button" class="btn btn-sm btn-secondary" data-edit-api="${kind}:${idx}">编辑</button>
                <button type="button" class="btn btn-sm btn-danger" data-del-api="${kind}:${idx}">删除</button>
              </div>
            </div>
          </article>`
        )
        .join("");
    };
    renderGroup("custom-setu-cards", "setu", state.custom_setu_apis || []);
    renderGroup("custom-dj-cards", "doujinshi", state.custom_doujinshi_apis || []);
  }

  function renderBlockedChips() {
    const box = document.getElementById("blocked-chips");
    const tags = state.custom_blocked_tags || [];
    if (!tags.length) {
      box.innerHTML = '<span class="hint">暂无自定义屏蔽词（内置硬保护始终生效）。</span>';
      return;
    }
    box.innerHTML = tags
      .map(
        (t, idx) =>
          `<span class="chip"><span>${esc(t)}</span><button type="button" class="chip-rm" data-rm-blocked="${idx}" aria-label="移除屏蔽词 ${esc(t)}">✕</button></span>`
      )
      .join("");
  }

  function renderAliasesList() {
    const box = document.getElementById("aliases-list");
    const entries = Object.entries(state.tag_aliases || {});
    if (!entries.length) {
      box.innerHTML = '<div class="empty-box">暂无标签别名映射</div>';
      return;
    }
    box.innerHTML = entries
      .map(
        ([k, v]) => `<div class="alias-item">
          <div class="alias-pair">
            <span class="alias-key">${esc(k)}</span>
            <span class="arrow-sep" aria-hidden="true">→</span>
            <span class="alias-val" title="${esc(v)}">${esc(v)}</span>
          </div>
          <button type="button" class="chip-rm" data-rm-alias="${esc(k)}" aria-label="删除别名 ${esc(k)}">✕</button>
        </div>`
      )
      .join("");
  }

  function renderRevokesTable() {
    const tbody = document.getElementById("revokes-tbody");
    const revokes = state.revoke_queue || [];
    if (!revokes.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="empty-cell">当前没有待执行的自动撤回任务</td></tr>';
      return;
    }
    tbody.innerHTML = revokes
      .map(
        (r) => `<tr>
          <th>#${r.task_id}</th>
          <td><span class="badge ${r.target_type === "doujinshi" ? "badge-warn" : "badge-accent"}">${r.target_type === "doujinshi" ? "本子" : "色图"}</span></td>
          <td><code>${esc(r.session_id)}</code></td>
          <td><code>${esc(r.message_id)}</code></td>
          <td>${esc(fmtCountdown(r.execute_at))}</td>
          <td>${r.attempts}</td>
          <td><button type="button" class="btn btn-sm btn-danger" data-del-revoke="${r.task_id}">取消撤回</button></td>
        </tr>`
      )
      .join("");
  }

  // -------------------------------------------------------------------------
  // Modal Openers
  // -------------------------------------------------------------------------
  function openSessionDialog(existing = null) {
    const dlg = document.getElementById("session-dialog");
    document.getElementById("session-dialog-title").textContent = existing ? "编辑会话策略" : "新增会话策略";
    const idInput = document.getElementById("sess-id");
    idInput.value = existing ? existing.session_id : "";
    idInput.readOnly = Boolean(existing);
    document.getElementById("sess-rating").value = existing ? existing.rating_mode : "sfw";
    document.getElementById("sess-delivery").value = (existing && existing.delivery_mode_override) || "";
    document.getElementById("sess-quality").value = (existing && existing.image_quality_override) || "inherit";
    document.getElementById("sess-docx").value =
      existing && existing.r18_docx_override !== null && existing.r18_docx_override !== undefined
        ? String(existing.r18_docx_override)
        : "inherit";
    const autoRevSel = document.getElementById("sess-auto-revoke");
    autoRevSel.value =
      existing && existing.auto_revoke_override !== null && existing.auto_revoke_override !== undefined
        ? String(existing.auto_revoke_override)
        : "inherit";
    document.getElementById("sess-revoke").value =
      existing && existing.auto_revoke_delay_override !== null && existing.auto_revoke_delay_override !== undefined
        ? String(existing.auto_revoke_delay_override)
        : "";
    syncRevokeDelayDim();
    document.getElementById("sess-note").value = (existing && existing.note) || "";
    document.getElementById("sess-enabled").checked = existing ? Boolean(existing.enabled) : true;
    document.getElementById("sess-allow-setu").checked = existing ? Boolean(existing.allow_setu) : true;
    document.getElementById("sess-allow-dj").checked = existing ? Boolean(existing.allow_doujinshi) : true;
    dlg.showModal();
  }

  function syncRevokeDelayDim() {
    const sel = document.getElementById("sess-auto-revoke");
    const delayField = document.getElementById("sess-revoke")?.closest(".field");
    if (delayField) delayField.classList.toggle("is-dimmed", sel.value === "false");
  }

  function openApiDialog(kind, editIndex = -1) {
    const dlg = document.getElementById("api-dialog");
    const isSetu = kind === "setu";
    const list = isSetu ? state.custom_setu_apis || [] : state.custom_doujinshi_apis || [];
    const existing = editIndex >= 0 ? list[editIndex] : null;

    document.getElementById("api-dialog-title").textContent = `${existing ? "编辑" : "新增"}自定义${isSetu ? "色图" : "本子"} API`;
    document.getElementById("api-kind").value = kind;
    document.getElementById("api-edit-index").value = String(editIndex);
    document.getElementById("api-name").value = existing ? existing.name : "";
    document.getElementById("api-method").value = existing ? existing.method || "GET" : "GET";
    document.getElementById("api-url").value = existing ? existing.url : "";
    document.getElementById("api-tag-param").value = existing ? existing.tag_param || "tag" : "tag";
    document.getElementById("api-list-path").value = existing ? existing.list_path ?? "data" : "data";
    document.getElementById("api-url-field").value = existing
      ? existing.url_field || "urls.original|urls.regular|url"
      : "urls.original|urls.regular|url";
    document.getElementById("api-pages-field").value = existing
      ? existing.pages_field || "pages|images|urls"
      : "pages|images|urls";
    document.getElementById("api-title-field").value = existing ? existing.title_field || "title|name" : "title|name";
    document.getElementById("api-enabled").checked = existing ? existing.enabled !== false : true;

    dlg.querySelectorAll(".setu-only").forEach((el) => { el.hidden = !isSetu; });
    dlg.querySelectorAll(".dj-only").forEach((el) => { el.hidden = isSetu; });
    dlg.showModal();
  }

  // -------------------------------------------------------------------------
  // Data Refresh & Mutations
  // -------------------------------------------------------------------------
  async function refreshAll(silent = false) {
    try {
      const data = await apiGet("overview");
      state = { ...state, ...data };
      renderAll();
      setConnStatus(true, getBridge() ? "已连接 AstrBot" : "已连接");
      if (!silent) showToast("控制台数据已刷新");
    } catch (err) {
      setConnStatus(false, "连接异常");
      showToast(`拉取数据失败：${err.message}`, true);
    }
  }

  async function saveSessionPayload(payload, toastText) {
    try {
      await apiPost("session/upsert", payload);
      showToast(toastText);
      await refreshAll(true);
      return true;
    } catch (err) {
      showToast(`保存会话策略失败：${err.message}`, true);
      return false;
    }
  }

  async function saveCustomApis(partial, toastText) {
    try {
      await apiPost("custom_apis/save", partial);
      showToast(toastText);
      await refreshAll(true);
      return true;
    } catch (err) {
      showToast(`保存失败：${err.message}`, true);
      return false;
    }
  }

  async function saveSafety(partial, toastText) {
    try {
      await apiPost("aliases/save", partial);
      showToast(toastText);
      await refreshAll(true);
    } catch (err) {
      showToast(`保存失败：${err.message}`, true);
    }
  }

  async function saveDoujinshiMaxPages(value) {
    if (!Number.isInteger(value) || (value !== 0 && (value < 5 || value > 1000))) {
      showToast("单本页数上限需为 0（不限）或 5~1000 之间的整数", true);
      return false;
    }
    try {
      await apiPost("settings/save", { doujinshi_max_pages: value });
      showToast(value === 0 ? "已保存：单本页数不限" : `已保存：单本页数上限 ${value} 页`);
      await refreshAll(true);
      return true;
    } catch (err) {
      showToast(`保存单本页数上限失败：${err.message}`, true);
      return false;
    }
  }

  // -------------------------------------------------------------------------
  // Event Bindings
  // -------------------------------------------------------------------------
  function bindEvents() {
    document.getElementById("btn-refresh").addEventListener("click", () => refreshAll(false));
    document.getElementById("btn-add-session").addEventListener("click", () => openSessionDialog(null));
    document.getElementById("btn-add-setu-api").addEventListener("click", () => openApiDialog("setu", -1));
    document.getElementById("btn-add-dj-api").addEventListener("click", () => openApiDialog("doujinshi", -1));

    document.getElementById("session-search").addEventListener("input", (ev) => {
      sessionFilter = ev.target.value;
      renderSessionsTable();
    });

    document.getElementById("dj-max-pages-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const raw = document.getElementById("dj-max-pages-input").value.trim();
      if (raw === "") {
        showToast("请输入 0（不限）或 5~1000 之间的整数", true);
        return;
      }
      await saveDoujinshiMaxPages(Number(raw));
    });

    document.querySelectorAll("[data-dj-preset]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const val = Number(btn.getAttribute("data-dj-preset"));
        await saveDoujinshiMaxPages(val);
      });
    });

    document.getElementById("sess-auto-revoke").addEventListener("change", syncRevokeDelayDim);

    // Session modal form submit
    document.getElementById("session-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const docxVal = document.getElementById("sess-docx").value;
      const qualityVal = document.getElementById("sess-quality").value;
      const autoRevVal = document.getElementById("sess-auto-revoke").value;
      const revokeRaw = document.getElementById("sess-revoke").value.trim();
      const payload = {
        session_id: document.getElementById("sess-id").value.trim(),
        rating_mode: document.getElementById("sess-rating").value,
        delivery_mode_override: document.getElementById("sess-delivery").value || null,
        image_quality_override: qualityVal === "inherit" ? null : qualityVal,
        r18_docx_override: docxVal === "inherit" ? null : docxVal === "true",
        auto_revoke_override: autoRevVal === "inherit" ? null : autoRevVal === "true",
        auto_revoke_delay_override: revokeRaw === "" ? null : Number(revokeRaw),
        note: document.getElementById("sess-note").value.trim(),
        enabled: document.getElementById("sess-enabled").checked,
        allow_setu: document.getElementById("sess-allow-setu").checked,
        allow_doujinshi: document.getElementById("sess-allow-dj").checked,
      };
      const ok = await saveSessionPayload(payload, `已保存会话策略：${payload.session_id}`);
      if (ok) document.getElementById("session-dialog").close();
    });

    // Sessions table inline quick actions
    const sessTbody = document.getElementById("sessions-tbody");
    sessTbody.addEventListener("click", async (ev) => {
      const qualBtn = ev.target.closest("[data-cycle-quality]");
      if (qualBtn) {
        const sid = qualBtn.getAttribute("data-cycle-quality");
        const found = (state.sessions || []).find((s) => s.session_id === sid);
        if (found) {
          const cycle = [null, "original", "regular", "small"];
          const labelMap = { original: "原图", regular: "高清", small: "省流" };
          const cur = found.image_quality_override || null;
          const nextIdx = (cycle.indexOf(cur) + 1) % cycle.length;
          const nextVal = cycle[nextIdx];
          await saveSessionPayload(
            { ...found, image_quality_override: nextVal },
            `已将 ${sid} 清晰度设为：${nextVal ? labelMap[nextVal] : "跟随全局"}`
          );
        }
        return;
      }

      const revBtn = ev.target.closest("[data-toggle-revoke]");
      if (revBtn) {
        const sid = revBtn.getAttribute("data-toggle-revoke");
        const found = (state.sessions || []).find((s) => s.session_id === sid);
        if (found) {
          const globalDelay = Number((state.settings && state.settings.auto_revoke_delay) || 0);
          const globalOn = globalDelay > 0 && Boolean(
            (state.settings && state.settings.auto_revoke_setu) || (state.settings && state.settings.auto_revoke_doujinshi)
          );
          const curEffective = found.auto_revoke_override === null || found.auto_revoke_override === undefined
            ? globalOn
            : Boolean(found.auto_revoke_override);
          const nextVal = !curEffective;
          await saveSessionPayload(
            { ...found, auto_revoke_override: nextVal },
            `已将 ${sid} 自动撤回设为：${nextVal ? "开启" : "关闭"}`
          );
        }
        return;
      }

      const toggleBtn = ev.target.closest("[data-toggle-field]");
      if (toggleBtn) {
        const sid = toggleBtn.getAttribute("data-sid");
        const field = toggleBtn.getAttribute("data-toggle-field");
        const found = (state.sessions || []).find((s) => s.session_id === sid);
        if (found) {
          await saveSessionPayload({ ...found, [field]: !found[field] }, `已更新 ${sid}`);
        }
        return;
      }

      const editBtn = ev.target.closest("[data-edit-sess]");
      if (editBtn) {
        const sid = editBtn.getAttribute("data-edit-sess");
        const found = (state.sessions || []).find((s) => s.session_id === sid);
        if (found) openSessionDialog(found);
        return;
      }

      const delBtn = ev.target.closest("[data-del-sess]");
      if (delBtn) {
        const sid = delBtn.getAttribute("data-del-sess");
        try {
          await apiPost("session/delete", { session_id: sid });
          showToast(`已移除会话覆盖：${sid}`);
          await refreshAll(true);
        } catch (err) {
          showToast(`删除失败：${err.message}`, true);
        }
      }
    });

    sessTbody.addEventListener("change", async (ev) => {
      const sel = ev.target.closest("[data-inline-rating]");
      if (!sel) return;
      const sid = sel.getAttribute("data-inline-rating");
      const found = (state.sessions || []).find((s) => s.session_id === sid);
      if (found) {
        await saveSessionPayload({ ...found, rating_mode: sel.value }, `已切换 ${sid} 为 ${sel.value.toUpperCase()}`);
      }
    });

    // Sources reset & JM domain chips
    document.getElementById("btn-reset-all-sources").addEventListener("click", async () => {
      try {
        const res = await apiPost("sources/reset", {});
        showToast(`已解除 ${res.reset_count || 0} 个数据源冷却`);
        await refreshAll(true);
      } catch (err) {
        showToast(`重置冷却失败：${err.message}`, true);
      }
    });

    document.getElementById("sources-tbody").addEventListener("click", async (ev) => {
      const btn = ev.target.closest("[data-reset-src]");
      if (!btn) return;
      const name = btn.getAttribute("data-reset-src");
      try {
        await apiPost("sources/reset", { name });
        showToast(`已解除 ${name} 冷却`);
        await refreshAll(true);
      } catch (err) {
        showToast(`解除冷却失败：${err.message}`, true);
      }
    });

    document.getElementById("jm-domain-add-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const input = document.getElementById("jm-domain-new");
      const val = input.value.trim().replace(/^https?:\/\//i, "").replace(/\/+$/, "");
      if (!val) return;
      const next = Array.from(new Set([...(state.jm_api_domains || []), val]));
      input.value = "";
      await saveCustomApis({ jm_api_domains: next }, `已添加 JM 域名：${val}`);
    });

    document.getElementById("jm-domains-chips").addEventListener("click", async (ev) => {
      const rm = ev.target.closest("[data-rm-jm]");
      if (!rm) return;
      const idx = Number(rm.getAttribute("data-rm-jm"));
      const next = (state.jm_api_domains || []).filter((_, i) => i !== idx);
      if (!next.length) {
        showToast("至少保留 1 个 JM 域名", true);
        return;
      }
      await saveCustomApis({ jm_api_domains: next }, "已移除 JM 域名");
    });

    // Custom API cards & modal submit
    document.getElementById("panel-custom").addEventListener("click", async (ev) => {
      const toggle = ev.target.closest("[data-toggle-api]");
      if (toggle) {
        const [kind, idxStr] = toggle.getAttribute("data-toggle-api").split(":");
        const idx = Number(idxStr);
        const key = kind === "setu" ? "custom_setu_apis" : "custom_doujinshi_apis";
        const next = (state[key] || []).map((item, i) =>
          i === idx ? { ...item, enabled: item.enabled === false } : item
        );
        await saveCustomApis({ [key]: next }, "已更新数据源启用状态");
        return;
      }
      const edit = ev.target.closest("[data-edit-api]");
      if (edit) {
        const [kind, idxStr] = edit.getAttribute("data-edit-api").split(":");
        openApiDialog(kind, Number(idxStr));
        return;
      }
      const del = ev.target.closest("[data-del-api]");
      if (del) {
        const [kind, idxStr] = del.getAttribute("data-del-api").split(":");
        const idx = Number(idxStr);
        const key = kind === "setu" ? "custom_setu_apis" : "custom_doujinshi_apis";
        const next = (state[key] || []).filter((_, i) => i !== idx);
        await saveCustomApis({ [key]: next }, "已删除自定义数据源");
      }
    });

    document.getElementById("api-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const kind = document.getElementById("api-kind").value;
      const editIdx = Number(document.getElementById("api-edit-index").value);
      const isSetu = kind === "setu";
      const key = isSetu ? "custom_setu_apis" : "custom_doujinshi_apis";
      const list = [...(state[key] || [])];
      const base = editIdx >= 0 && list[editIdx] ? { ...list[editIdx] } : {};
      const item = {
        ...base,
        name: document.getElementById("api-name").value.trim(),
        method: document.getElementById("api-method").value,
        url: document.getElementById("api-url").value.trim(),
        tag_param: document.getElementById("api-tag-param").value.trim() || "tag",
        title_field: document.getElementById("api-title-field").value.trim() || "title|name",
        enabled: document.getElementById("api-enabled").checked,
      };
      if (isSetu) {
        item.list_path = document.getElementById("api-list-path").value.trim();
        item.url_field = document.getElementById("api-url-field").value.trim() || "urls.original|urls.regular|url";
      } else {
        item.pages_field = document.getElementById("api-pages-field").value.trim() || "pages|images|urls";
      }
      if (editIdx >= 0) list[editIdx] = item;
      else list.push(item);

      const ok = await saveCustomApis({ [key]: list }, `已保存自定义数据源：${item.name}`);
      if (ok) document.getElementById("api-dialog").close();
    });

    document.getElementById("custom-apis-json-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      try {
        const setuList = JSON.parse(document.getElementById("custom-setu-json").value || "[]");
        const djList = JSON.parse(document.getElementById("custom-dj-json").value || "[]");
        if (!Array.isArray(setuList) || !Array.isArray(djList)) {
          throw new Error("配置必须为 JSON 数组");
        }
        await saveCustomApis(
          { custom_setu_apis: setuList, custom_doujinshi_apis: djList },
          "已覆盖保存 JSON 自定义数据源"
        );
      } catch (err) {
        showToast(`JSON 语法错误：${err.message}`, true);
      }
    });

    // Safety blocked tags chips & tag aliases
    document.getElementById("blocked-add-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const input = document.getElementById("blocked-tag-new");
      const added = input.value
        .split(/[,，\s]+/)
        .map((s) => s.trim())
        .filter(Boolean);
      if (!added.length) return;
      const next = Array.from(new Set([...(state.custom_blocked_tags || []), ...added]));
      input.value = "";
      await saveSafety({ custom_blocked_tags: next }, `已添加 ${added.length} 个屏蔽词`);
    });

    document.getElementById("blocked-chips").addEventListener("click", async (ev) => {
      const rm = ev.target.closest("[data-rm-blocked]");
      if (!rm) return;
      const idx = Number(rm.getAttribute("data-rm-blocked"));
      const next = (state.custom_blocked_tags || []).filter((_, i) => i !== idx);
      await saveSafety({ custom_blocked_tags: next }, "已移除屏蔽词");
    });

    document.getElementById("alias-add-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const kInput = document.getElementById("alias-key-new");
      const vInput = document.getElementById("alias-val-new");
      const k = kInput.value.trim().toLowerCase();
      const v = vInput.value.trim();
      if (!k || !v) return;
      const next = { ...(state.tag_aliases || {}), [k]: v };
      kInput.value = "";
      vInput.value = "";
      await saveSafety({ tag_aliases: next }, `已添加别名：${k} → ${v}`);
    });

    document.getElementById("aliases-list").addEventListener("click", async (ev) => {
      const rm = ev.target.closest("[data-rm-alias]");
      if (!rm) return;
      const k = rm.getAttribute("data-rm-alias");
      const next = { ...(state.tag_aliases || {}) };
      delete next[k];
      await saveSafety({ tag_aliases: next }, `已删除别名：${k}`);
    });

    // Revoke queue delete
    document.getElementById("revokes-tbody").addEventListener("click", async (ev) => {
      const btn = ev.target.closest("[data-del-revoke]");
      if (!btn) return;
      const taskId = Number(btn.getAttribute("data-del-revoke"));
      try {
        await apiPost("revoke/delete", { task_id: taskId });
        showToast(`已取消撤回任务 #${taskId}`);
        await refreshAll(true);
      } catch (err) {
        showToast(`取消任务失败：${err.message}`, true);
      }
    });
  }

  // -------------------------------------------------------------------------
  // Boot AFTER DOMContentLoaded so AstrBot's injected bridge-sdk.js is ready
  // -------------------------------------------------------------------------
  async function boot() {
    setupTabs();
    setupDialogs();
    bindEvents();

    const bridge = await waitForBridge(800);
    if (bridge) {
      if (typeof bridge.onContext === "function") {
        bridge.onContext((ctx) => {
          if (ctx && typeof ctx.isDark === "boolean") {
            applyTheme(ctx.isDark ? "dark" : "light");
          }
        });
      }
      if (typeof bridge.ready === "function") {
        try {
          const ctx = await bridge.ready();
          if (ctx && typeof ctx.isDark === "boolean") {
            applyTheme(ctx.isDark ? "dark" : "light");
          }
        } catch {
          // Proceed to fetch even if host handshake rejects in preview
        }
      }
    }
    await refreshAll(true);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot, { once: true });
  } else {
    boot();
  }
})();
