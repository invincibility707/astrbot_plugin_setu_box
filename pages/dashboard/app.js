(() => {
  "use strict";

  const PLUGIN_ID = "astrbot_plugin_setu_box";
  const bridge = window.AstrBotPluginPage || null;

  // Respect explicit iframe theme param (?theme=dark|light) or postMessage
  const urlTheme = new URLSearchParams(window.location.search).get("theme");
  if (urlTheme === "dark" || urlTheme === "light") {
    document.documentElement.dataset.theme = urlTheme;
  }
  window.addEventListener("message", (evt) => {
    if (evt.data && (evt.data.theme === "dark" || evt.data.theme === "light")) {
      document.documentElement.dataset.theme = evt.data.theme;
    }
  });

  // -------------------------------------------------------------------------
  // API Transport (AstrBot PluginPage Bridge SDK with direct fetch fallback)
  // -------------------------------------------------------------------------
  async function apiGet(path) {
    if (bridge && typeof bridge.apiGet === "function") {
      return await bridge.apiGet(path);
    }
    const resp = await fetch(`/api/plug/${PLUGIN_ID}/${path}`, {
      method: "GET",
      credentials: "same-origin",
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return await resp.json();
  }

  async function apiPost(path, body) {
    if (bridge && typeof bridge.apiPost === "function") {
      return await bridge.apiPost(path, body);
    }
    const resp = await fetch(`/api/plug/${PLUGIN_ID}/${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify(body || {}),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.status === "error") {
      throw new Error(data.message || `HTTP ${resp.status}`);
    }
    return data;
  }

  // -------------------------------------------------------------------------
  // Accessible Tablist & `beforematch` Sync
  // -------------------------------------------------------------------------
  const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
  const panels = Array.from(document.querySelectorAll('[role="tabpanel"]'));

  function selectTab(targetTab, shouldFocus = false) {
    tabs.forEach((tab, idx) => {
      const active = tab === targetTab;
      tab.setAttribute("aria-selected", active ? "true" : "false");
      tab.toggleAttribute("focusgroupstart", active);
      const panel = panels[idx];
      if (panel) {
        if (active) {
          panel.removeAttribute("hidden");
          panel.setAttribute("tabindex", "0");
        } else {
          panel.hidden = "until-found";
          panel.removeAttribute("tabindex");
        }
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

  // -------------------------------------------------------------------------
  // UI Helpers
  // -------------------------------------------------------------------------
  const banner = document.getElementById("status-banner");
  let bannerTimer = null;

  function showBanner(msg, isError = false) {
    banner.textContent = msg;
    banner.classList.toggle("error", isError);
    banner.hidden = false;
    clearTimeout(bannerTimer);
    bannerTimer = setTimeout(() => {
      banner.hidden = true;
    }, 4500);
  }

  function escapeHtml(text) {
    const div = document.createElement("div");
    div.textContent = String(text ?? "");
    return div.innerHTML;
  }

  function fmtTs(ts) {
    if (!ts) return "-";
    try {
      return new Date(ts * 1000).toLocaleString();
    } catch {
      return String(ts);
    }
  }

  // -------------------------------------------------------------------------
  // Render State
  // -------------------------------------------------------------------------
  let currentData = null;

  function renderAll(data) {
    currentData = data;
    const settings = data.settings || {};
    const sessions = data.sessions || [];
    const sources = data.sources || [];
    const revokes = data.revoke_queue || [];

    document.getElementById("version-pill").textContent = (data.plugin && data.plugin.version) || "v1.0.0";
    document.getElementById("kpi-rating").textContent = String(settings.default_rating_mode || "sfw").toUpperCase();
    document.getElementById("kpi-sessions").textContent = String(sessions.length);
    document.getElementById("kpi-cooling").textContent = String(sources.filter((s) => s.cooling_down).length);
    document.getElementById("kpi-revokes").textContent = String(revokes.length);
    document.getElementById("hard-blocked-count").textContent = String(data.hard_blocked_count || 0);

    renderSessionsTable(sessions);
    renderSourcesTable(sources);
    renderRevokesTable(revokes);

    document.getElementById("jm-domains-input").value = (data.jm_api_domains || []).join("\n");
    document.getElementById("custom-setu-json").value = JSON.stringify(data.custom_setu_apis || [], null, 2);
    document.getElementById("custom-dj-json").value = JSON.stringify(data.custom_doujinshi_apis || [], null, 2);
    document.getElementById("blocked-tags-input").value = (data.custom_blocked_tags || []).join(", ");

    const aliases = data.tag_aliases || {};
    document.getElementById("aliases-input").value = Object.entries(aliases)
      .map(([k, v]) => `${k} = ${v}`)
      .join("\n");
  }

  function renderSessionsTable(sessions) {
    const tbody = document.getElementById("sessions-tbody");
    if (!sessions.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="empty-cell">暂无会话覆盖策略（当前全部遵循全局默认配置）</td></tr>';
      return;
    }
    tbody.innerHTML = sessions
      .map((s) => {
        const ratingCls = s.rating_mode === "r18" ? "pill-danger" : s.rating_mode === "mix" ? "pill-warn" : "pill-ok";
        const mods = `${s.allow_setu ? "色图✓" : "色图✗"} / ${s.allow_doujinshi ? "本子✓" : "本子✗"}`;
        const overrides = [
          s.delivery_mode_override ? `发送:${s.delivery_mode_override}` : "",
          s.r18_docx_override === true ? "DOCX:开" : s.r18_docx_override === false ? "DOCX:关" : "",
          s.auto_revoke_delay_override !== null && s.auto_revoke_delay_override !== undefined
            ? `撤回:${s.auto_revoke_delay_override}s`
            : "",
        ]
          .filter(Boolean)
          .join(" · ") || "继承全局";

        return `<tr>
          <th><code>${escapeHtml(s.session_id)}</code></th>
          <td><span class="pill ${s.enabled ? "pill-ok" : "pill-danger"}">${s.enabled ? "启用" : "禁用"}</span></td>
          <td><span class="pill ${ratingCls}">${escapeHtml(String(s.rating_mode).toUpperCase())}</span></td>
          <td>${escapeHtml(mods)}</td>
          <td>${escapeHtml(overrides)}</td>
          <td>${escapeHtml(s.note || "-")}</td>
          <td>
            <div class="row-actions">
              <button type="button" class="btn btn-sm btn-secondary" data-edit-sess="${escapeHtml(s.session_id)}">编辑</button>
              <button type="button" class="btn btn-sm btn-danger" data-del-sess="${escapeHtml(s.session_id)}">删除</button>
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  function renderSourcesTable(sources) {
    const tbody = document.getElementById("sources-tbody");
    if (!sources.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="empty-cell">暂无数据源记录</td></tr>';
      return;
    }
    tbody.innerHTML = sources
      .map((src) => {
        const badge = src.cooling_down
          ? `<span class="pill pill-danger">冷却中 (${src.cooldown_remaining_sec}s)</span>`
          : '<span class="pill pill-ok">正常就绪</span>';
        return `<tr>
          <th><code>${escapeHtml(src.name)}</code></th>
          <td>${escapeHtml(src.kind)}</td>
          <td>${badge}</td>
          <td>${src.ok_count} / ${src.fail_count}</td>
          <td>${src.last_latency_ms} ms</td>
          <td>${escapeHtml(src.last_error || "-")}</td>
          <td>
            <button type="button" class="btn btn-sm btn-secondary" data-reset-src="${escapeHtml(src.name)}">解除冷却</button>
          </td>
        </tr>`;
      })
      .join("");
  }

  function renderRevokesTable(revokes) {
    const tbody = document.getElementById("revokes-tbody");
    if (!revokes.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="empty-cell">当前无待执行的自动撤回任务</td></tr>';
      return;
    }
    tbody.innerHTML = revokes
      .map(
        (r) => `<tr>
          <th>#${r.task_id}</th>
          <td>${escapeHtml(r.target_type)}</td>
          <td><code>${escapeHtml(r.session_id)}</code></td>
          <td><code>${escapeHtml(r.message_id)}</code></td>
          <td>${escapeHtml(fmtTs(r.execute_at))}</td>
          <td>${r.attempts}</td>
          <td><button type="button" class="btn btn-sm btn-danger" data-del-revoke="${r.task_id}">取消</button></td>
        </tr>`
      )
      .join("");
  }

  async function refreshAll(silent = false) {
    try {
      const data = await apiGet("overview");
      renderAll(data);
      if (!silent) showBanner("数据已刷新");
    } catch (err) {
      showBanner(`拉取数据失败：${err.message}`, true);
    }
  }

  // -------------------------------------------------------------------------
  // Event Bindings
  // -------------------------------------------------------------------------
  document.getElementById("btn-refresh").addEventListener("click", () => refreshAll(false));

  document.getElementById("session-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const docxVal = document.getElementById("sess-docx").value;
    const revokeRaw = document.getElementById("sess-revoke").value.trim();
    const payload = {
      session_id: document.getElementById("sess-id").value.trim(),
      rating_mode: document.getElementById("sess-rating").value,
      delivery_mode_override: document.getElementById("sess-delivery").value || null,
      r18_docx_override: docxVal === "inherit" ? null : docxVal === "true",
      auto_revoke_delay_override: revokeRaw === "" ? null : Number(revokeRaw),
      note: document.getElementById("sess-note").value.trim(),
      enabled: document.getElementById("sess-enabled").checked,
      allow_setu: document.getElementById("sess-allow-setu").checked,
      allow_doujinshi: document.getElementById("sess-allow-dj").checked,
    };
    try {
      await apiPost("session/upsert", payload);
      showBanner(`已保存会话策略：${payload.session_id}`);
      await refreshAll(true);
    } catch (err) {
      showBanner(`保存失败：${err.message}`, true);
    }
  });

  document.getElementById("sessions-tbody").addEventListener("click", async (ev) => {
    const editBtn = ev.target.closest("[data-edit-sess]");
    if (editBtn && currentData) {
      const sid = editBtn.getAttribute("data-edit-sess");
      const found = (currentData.sessions || []).find((s) => s.session_id === sid);
      if (found) {
        document.getElementById("sess-id").value = found.session_id;
        document.getElementById("sess-rating").value = found.rating_mode;
        document.getElementById("sess-delivery").value = found.delivery_mode_override || "";
        document.getElementById("sess-docx").value =
          found.r18_docx_override === null || found.r18_docx_override === undefined
            ? "inherit"
            : String(found.r18_docx_override);
        document.getElementById("sess-revoke").value =
          found.auto_revoke_delay_override === null || found.auto_revoke_delay_override === undefined
            ? ""
            : String(found.auto_revoke_delay_override);
        document.getElementById("sess-note").value = found.note || "";
        document.getElementById("sess-enabled").checked = !!found.enabled;
        document.getElementById("sess-allow-setu").checked = !!found.allow_setu;
        document.getElementById("sess-allow-dj").checked = !!found.allow_doujinshi;
        document.getElementById("sess-id").focus();
      }
      return;
    }

    const delBtn = ev.target.closest("[data-del-sess]");
    if (delBtn) {
      const sid = delBtn.getAttribute("data-del-sess");
      try {
        await apiPost("session/delete", { session_id: sid });
        showBanner(`已删除会话覆盖：${sid}`);
        await refreshAll(true);
      } catch (err) {
        showBanner(`删除失败：${err.message}`, true);
      }
    }
  });

  document.getElementById("btn-reset-all-sources").addEventListener("click", async () => {
    try {
      const res = await apiPost("sources/reset", {});
      showBanner(`已解除 ${res.reset_count || 0} 个数据源冷却`);
      await refreshAll(true);
    } catch (err) {
      showBanner(`重置冷却失败：${err.message}`, true);
    }
  });

  document.getElementById("sources-tbody").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("[data-reset-src]");
    if (!btn) return;
    const name = btn.getAttribute("data-reset-src");
    try {
      await apiPost("sources/reset", { name });
      showBanner(`已解除 ${name} 冷却`);
      await refreshAll(true);
    } catch (err) {
      showBanner(`解除冷却失败：${err.message}`, true);
    }
  });

  document.getElementById("jm-domains-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const lines = document
      .getElementById("jm-domains-input")
      .value.split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean);
    try {
      await apiPost("custom_apis/save", { jm_api_domains: lines });
      showBanner(`已保存 ${lines.length} 个 JM 域名`);
      await refreshAll(true);
    } catch (err) {
      showBanner(`保存 JM 域名失败：${err.message}`, true);
    }
  });

  document.getElementById("custom-apis-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    let setuList;
    let djList;
    try {
      setuList = JSON.parse(document.getElementById("custom-setu-json").value || "[]");
      djList = JSON.parse(document.getElementById("custom-dj-json").value || "[]");
      if (!Array.isArray(setuList) || !Array.isArray(djList)) {
        throw new Error("自定义 API 配置必须为 JSON 数组");
      }
    } catch (err) {
      showBanner(`JSON 语法错误：${err.message}`, true);
      return;
    }
    try {
      await apiPost("custom_apis/save", {
        custom_setu_apis: setuList,
        custom_doujinshi_apis: djList,
      });
      showBanner("已保存自定义数据源配置");
      await refreshAll(true);
    } catch (err) {
      showBanner(`保存失败：${err.message}`, true);
    }
  });

  document.getElementById("safety-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const blocked = document
      .getElementById("blocked-tags-input")
      .value.split(/[\n,，]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    const aliases = {};
    for (const line of document.getElementById("aliases-input").value.split(/\r?\n/)) {
      const idx = line.indexOf("=");
      if (idx > 0) {
        const k = line.slice(0, idx).trim();
        const v = line.slice(idx + 1).trim();
        if (k && v) aliases[k] = v;
      }
    }
    try {
      await apiPost("aliases/save", {
        custom_blocked_tags: blocked,
        tag_aliases: aliases,
      });
      showBanner("已保存自定义屏蔽词与标签别名");
      await refreshAll(true);
    } catch (err) {
      showBanner(`保存失败：${err.message}`, true);
    }
  });

  document.getElementById("revokes-tbody").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("[data-del-revoke]");
    if (!btn) return;
    const taskId = Number(btn.getAttribute("data-del-revoke"));
    try {
      await apiPost("revoke/delete", { task_id: taskId });
      showBanner(`已取消撤回任务 #${taskId}`);
      await refreshAll(true);
    } catch (err) {
      showBanner(`取消任务失败：${err.message}`, true);
    }
  });

  // Boot
  (async () => {
    if (bridge && typeof bridge.ready === "function") {
      try {
        await bridge.ready();
      } catch {
        // Proceed with fallback fetch if bridge init rejects outside WebUI
      }
    }
    await refreshAll(true);
  })();
})();
