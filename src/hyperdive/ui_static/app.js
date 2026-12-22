/* HyperDive Companion UI — strictly textContent DOM updates (zero innerHTML sinks). */
(() => {
  "use strict";

  const bootEl = document.getElementById("hd-boot");
  const boot = bootEl ? JSON.parse(bootEl.textContent || "{}") : {};
  const csrfToken = String(boot.csrfToken || "");

  let latestState = null;
  let selectedMcpClient = "antigravity";

  const els = {
    tabs: Array.from(document.querySelectorAll(".tab")),
    panelWorkspace: document.getElementById("panel-workspace"),
    panelTools: document.getElementById("panel-tools"),
    panelConnections: document.getElementById("panel-connections"),
    modeBadge: document.getElementById("mode-badge"),
    btnMicToggle: document.getElementById("btn-mic-toggle"),
    btnModeToggle: document.getElementById("btn-mode-toggle"),
    btnStop: document.getElementById("btn-stop"),
    runStatusBadge: document.getElementById("run-status-badge"),
    runForm: document.getElementById("run-form"),
    goalInput: document.getElementById("goal-input"),
    providerSelect: document.getElementById("provider-select"),
    inputModeSelect: document.getElementById("input-mode-select"),
    tierSelect: document.getElementById("tier-select"),
    btnRun: document.getElementById("btn-run"),
    runError: document.getElementById("run-error"),
    chips: Array.from(document.querySelectorAll(".chip")),
    epochPill: document.getElementById("epoch-pill"),
    eventFeed: document.getElementById("event-feed"),
    backendBadge: document.getElementById("backend-badge"),
    metaWindow: document.getElementById("meta-window"),
    metaUia: document.getElementById("meta-uia"),
    metaUiaMs: document.getElementById("meta-uia-ms"),
    metaCapMs: document.getElementById("meta-cap-ms"),
    metaMemory: document.getElementById("meta-memory"),
    btnSnapshot: document.getElementById("btn-snapshot"),
    btnClearHud: document.getElementById("btn-clear-hud"),
    btnSpotlight: document.getElementById("btn-spotlight"),
    btnClearMemory: document.getElementById("btn-clear-memory"),
    reflexBadge: document.getElementById("reflex-badge"),
    btnReflexToggle: document.getElementById("btn-reflex-toggle"),
    reflexMeta: document.getElementById("reflex-meta"),
    recBadge: document.getElementById("rec-badge"),
    recGoalInput: document.getElementById("rec-goal-input"),
    btnRecToggle: document.getElementById("btn-rec-toggle"),
    recMeta: document.getElementById("rec-meta"),
    pipBadge: document.getElementById("pip-badge"),
    pipAppInput: document.getElementById("pip-app-input"),
    btnPipStart: document.getElementById("btn-pip-start"),
    btnPipStop: document.getElementById("btn-pip-stop"),
    pipMeta: document.getElementById("pip-meta"),
    pipPreview: document.getElementById("pip-preview"),
    mcpTabs: Array.from(document.querySelectorAll("#mcp-client-tabs .subtab")),
    mcpHint: document.getElementById("mcp-hint"),
    mcpSnippet: document.getElementById("mcp-snippet"),
    btnCopyMcp: document.getElementById("btn-copy-mcp"),
    btnTestMcp: document.getElementById("btn-test-mcp"),
    mcpTestStatus: document.getElementById("mcp-test-status"),
    providerTable: document.getElementById("provider-table"),
    keyForm: document.getElementById("key-form"),
    keyNameSelect: document.getElementById("key-name-select"),
    keyValueInput: document.getElementById("key-value-input"),
    keySaveStatus: document.getElementById("key-save-status"),
  };

  async function apiGet(path) {
    const resp = await fetch(path, { credentials: "same-origin" });
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    }
    return resp.json();
  }

  async function apiPost(path, payload) {
    const resp = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-HyperDive-Token": csrfToken,
      },
      body: JSON.stringify(payload || {}),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  function formatTime(tsMs) {
    const d = new Date(tsMs);
    return d.toLocaleTimeString([], { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function renderMcpSnippet() {
    if (!latestState || !latestState.mcp_snippets) return;
    const info = latestState.mcp_snippets[selectedMcpClient];
    if (!info) return;
    els.mcpHint.textContent = info.hint;
    els.mcpSnippet.textContent = info.snippet;
  }

  function renderEvents(events) {
    els.eventFeed.replaceChildren();
    const list = (events || []).slice().reverse();
    for (const ev of list) {
      const item = document.createElement("article");
      item.className = ev.kind === "error" ? "event-item is-error" : "event-item";

      const top = document.createElement("div");
      top.className = "event-top";

      const kind = document.createElement("span");
      kind.className = "event-kind";
      kind.textContent = `${ev.kind || "event"} · ep ${ev.epoch ?? "-"}`;

      const ts = document.createElement("span");
      ts.className = "event-time";
      ts.textContent = ev.ts_ms ? formatTime(ev.ts_ms) : "";

      top.append(kind, ts);

      const msg = document.createElement("p");
      msg.className = "event-msg";
      msg.textContent = String(ev.message || "");

      item.append(top, msg);

      if (ev.meta && ev.meta.model) {
        const sub = document.createElement("p");
        sub.className = "event-sub";
        const parts = [`${ev.meta.tier || "fast"}:${ev.meta.model}`];
        if (typeof ev.meta.ttfa_ms === "number") parts.push(`TTFA ${ev.meta.ttfa_ms}ms`);
        if (ev.meta.steps) parts.push(ev.meta.steps);
        sub.textContent = parts.join(" · ");
        item.append(sub);
      }

      els.eventFeed.append(item);
    }
  }

  function renderProviders(providers) {
    els.providerTable.replaceChildren();
    for (const row of providers || []) {
      const wrap = document.createElement("div");
      wrap.className = "provider-row";

      const left = document.createElement("div");
      const name = document.createElement("div");
      name.className = "provider-name";
      name.textContent = row.provider;

      const model = document.createElement("div");
      model.className = "provider-model";
      model.textContent = `${row.fast_model} · ${row.key_env}`;

      left.append(name, model);

      const badge = document.createElement("span");
      badge.className =
        row.status === "CONFIGURED"
          ? "badge badge-green"
          : row.status === "LOCAL"
          ? "badge badge-blue"
          : "badge badge-neutral";
      badge.textContent = row.status;

      wrap.append(left, badge);
      els.providerTable.append(wrap);
    }
  }

  function renderState(state) {
    latestState = state;
    const isControl = state.control_mode === "control";

    els.modeBadge.textContent = isControl ? "CONTROL" : "TUTOR";
    els.modeBadge.className = isControl ? "badge badge-yellow" : "badge badge-green";
    els.btnModeToggle.textContent = isControl ? "Tutor" : "Control";

    els.runStatusBadge.textContent = state.running
      ? "RUNNING"
      : state.voice_live && state.voice_live.active
      ? "MIC LIVE"
      : "IDLE";
    els.runStatusBadge.className = state.running
      ? "badge badge-blue"
      : state.voice_live && state.voice_live.active
      ? "badge badge-red"
      : "badge badge-neutral";
    els.btnRun.disabled = Boolean(state.running);

    const vl = state.voice_live || { active: false, level: 0 };
    if (els.btnMicToggle) {
      els.btnMicToggle.textContent = vl.active ? "Mute Mic" : "Talk (Mic)";
      els.btnMicToggle.className = vl.active ? "btn-danger btn-sm" : "btn-secondary btn-sm";
    }

    els.epochPill.textContent = `EPOCH ${state.epoch}`;

    const snap = state.snapshot || {};
    const aw = snap.active_window || {};
    els.backendBadge.textContent = String(snap.capture_backend || "standby").toUpperCase();
    els.metaWindow.textContent = aw.title || aw.exe || "—";
    els.metaUia.textContent = String(snap.uia_nodes ?? 0);
    els.metaUiaMs.textContent = `${Number(snap.uia_ms || 0).toFixed(1)} ms`;
    els.metaCapMs.textContent = `${Number(snap.capture_ms || 0).toFixed(1)} ms`;
    const memStats = (state.memory && state.memory.stats) || { skills: 0, anchors: 0 };
    if (els.metaMemory) {
      els.metaMemory.textContent = `${memStats.skills ?? 0} skills · ${memStats.anchors ?? 0} anchors`;
    }

    const rec = state.recording || { active: false, steps: 0 };
    if (els.recBadge && els.btnRecToggle) {
      els.recBadge.textContent = rec.active ? `REC · ${rec.steps}` : "READY";
      els.recBadge.className = rec.active ? "badge badge-red" : "badge badge-neutral";
      els.btnRecToggle.textContent = rec.active ? "Save Macro" : "Record";
    }

    const rfx = state.reflex || { active: false, triggered_count: 0 };
    if (els.reflexBadge && els.btnReflexToggle) {
      els.reflexBadge.textContent = rfx.active ? `ON · ${rfx.triggered_count ?? 0}` : "OFF";
      els.reflexBadge.className = rfx.active ? "badge badge-green" : "badge badge-neutral";
      els.btnReflexToggle.textContent = rfx.active ? "Pause Auto-Skip Guard" : "Enable Auto-Skip Guard";
      if (els.reflexMeta) {
        els.reflexMeta.textContent = rfx.last_action
          ? `Last: ${rfx.last_action.rule_name} (${rfx.last_action.target_name})`
          : rfx.active
          ? "Watching active window locally..."
          : "Standby";
      }
    }

    if (state.input_mode && els.inputModeSelect.value !== state.input_mode) {
      els.inputModeSelect.value = state.input_mode;
    }

    const pip = state.pip || {};
    els.pipBadge.textContent = pip.active ? "ACTIVE" : "OFF";
    els.pipBadge.className = pip.active ? "badge badge-green" : "badge badge-neutral";
    els.pipMeta.textContent = pip.active
      ? `${pip.desktop_path} · ${pip.window_count} window(s)`
      : "Standby";
    if (pip.active && pip.window_count > 0) {
      els.pipPreview.hidden = false;
      els.pipPreview.src = `/api/pip/preview.png?t=${Date.now()}`;
    } else {
      els.pipPreview.hidden = true;
    }

    renderEvents(state.events);
    renderProviders(state.providers);
    renderMcpSnippet();
  }

  async function pollState() {
    try {
      const state = await apiGet("/api/state");
      renderState(state);
    } catch (_err) {
      // Transient poll errors ignored while server shuts down.
    }
  }

  // Tab navigation
  for (const btn of els.tabs) {
    btn.addEventListener("click", () => {
      const target = btn.dataset.tab;
      for (const t of els.tabs) t.classList.toggle("is-active", t === btn);
      els.panelWorkspace.classList.toggle("is-visible", target === "workspace");
      if (els.panelTools) els.panelTools.classList.toggle("is-visible", target === "tools");
      els.panelConnections.classList.toggle("is-visible", target === "connections");
    });
  }

  for (const sub of els.mcpTabs) {
    sub.addEventListener("click", () => {
      selectedMcpClient = sub.dataset.client || "antigravity";
      for (const s of els.mcpTabs) s.classList.toggle("is-active", s === sub);
      renderMcpSnippet();
    });
  }

  for (const chip of els.chips) {
    chip.addEventListener("click", () => {
      els.goalInput.value = chip.dataset.goal || "";
      els.goalInput.focus();
    });
  }

  if (els.btnMicToggle) {
    els.btnMicToggle.addEventListener("click", async () => {
      const isLive = Boolean(latestState && latestState.voice_live && latestState.voice_live.active);
      els.runError.hidden = true;
      try {
        if (isLive) {
          await apiPost("/api/voice/stop", {});
        } else {
          const prov = els.providerSelect.value === "qwen_omni" ? "qwen_omni" : "gemini_live";
          await apiPost("/api/voice/start", { provider: prov });
        }
        await pollState();
      } catch (err) {
        els.runError.textContent = String(err.message || err);
        els.runError.hidden = false;
      }
    });
  }

  els.btnModeToggle.addEventListener("click", async () => {
    const nextMode = latestState && latestState.control_mode === "control" ? "tutor" : "control";
    await apiPost("/api/mode", { mode: nextMode });
    await pollState();
  });

  els.btnStop.addEventListener("click", async () => {
    await apiPost("/api/stop", {});
    await pollState();
  });

  els.btnSnapshot.addEventListener("click", async () => {
    await apiPost("/api/snapshot", {});
    await pollState();
  });

  els.btnClearHud.addEventListener("click", async () => {
    await apiPost("/api/hud/clear", {});
    await pollState();
  });

  if (els.btnClearMemory) {
    els.btnClearMemory.addEventListener("click", async () => {
      await apiPost("/api/memory/delete", { clear_all: true });
      await pollState();
    });
  }

  if (els.btnSpotlight) {
    els.btnSpotlight.addEventListener("click", async () => {
      await apiPost("/api/spotlight", {});
    });
  }

  if (els.btnReflexToggle) {
    els.btnReflexToggle.addEventListener("click", async () => {
      const isOn = Boolean(latestState && latestState.reflex && latestState.reflex.active);
      await apiPost("/api/reflex", { enabled: !isOn, skip_ads: true, dismiss_modals: true });
      await pollState();
    });
  }

  if (els.btnRecToggle) {
    els.btnRecToggle.addEventListener("click", async () => {
      const isRec = Boolean(latestState && latestState.recording && latestState.recording.active);
      try {
        if (isRec) {
          const res = await apiPost("/api/record/stop", { goal: (els.recGoalInput && els.recGoalInput.value) || "" });
          if (els.recMeta) {
            els.recMeta.textContent = res.saved && res.skill ? `Saved '${res.skill.goal}'` : "No steps recorded";
          }
          if (res.saved && els.recGoalInput) els.recGoalInput.value = "";
        } else {
          await apiPost("/api/record/start", {});
          if (els.recMeta) els.recMeta.textContent = "Recording clicks & keys...";
        }
        await pollState();
      } catch (err) {
        if (els.recMeta) els.recMeta.textContent = String(err.message || err);
      }
    });
  }

  els.inputModeSelect.addEventListener("change", async () => {
    await apiPost("/api/input-mode", { input_mode: els.inputModeSelect.value });
    await pollState();
  });

  els.btnPipStart.addEventListener("click", async () => {
    els.pipMeta.textContent = "Launching...";
    try {
      await apiPost("/api/pip/start", { app: els.pipAppInput.value || "notepad.exe" });
      await pollState();
    } catch (err) {
      els.pipMeta.textContent = String(err.message || err);
    }
  });

  els.btnPipStop.addEventListener("click", async () => {
    await apiPost("/api/pip/stop", {});
    await pollState();
  });

  els.runForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const goal = els.goalInput.value.trim();
    if (!goal) return;
    els.runError.hidden = true;
    els.runError.textContent = "";
    try {
      await apiPost("/api/run", {
        goal,
        provider: els.providerSelect.value,
        tier: els.tierSelect.value,
        input_mode: els.inputModeSelect.value,
      });
      await pollState();
    } catch (err) {
      els.runStatusBadge.textContent = "ERROR";
      els.runStatusBadge.className = "badge badge-red";
      els.runError.textContent = String(err.message || err);
      els.runError.hidden = false;
      await pollState();
    }
  });

  els.keyForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const key = els.keyNameSelect.value;
    const value = els.keyValueInput.value;
    try {
      await apiPost("/api/keys", { key, value });
      els.keyValueInput.value = "";
      els.keySaveStatus.textContent = value.trim() ? `Saved ${key} to .env` : `Cleared ${key}`;
      await pollState();
    } catch (err) {
      els.keySaveStatus.textContent = String(err.message || err);
    }
  });

  els.btnCopyMcp.addEventListener("click", async () => {
    const text = els.mcpSnippet.textContent || "";
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      els.mcpTestStatus.textContent = "Copied to clipboard.";
    } catch (_err) {
      els.mcpTestStatus.textContent = "Select and copy the block above.";
    }
  });

  els.btnTestMcp.addEventListener("click", async () => {
    try {
      const res = await apiPost("/api/mcp/test", {});
      els.mcpTestStatus.textContent = res.ok
        ? `OK (${(res.tools || []).length} tools ready)`
        : "Handshake failed";
      await pollState();
    } catch (err) {
      els.mcpTestStatus.textContent = String(err.message || err);
    }
  });

  // Instant <5ms push updates via Server-Sent Events (with slow fallback poll only if SSE drops).
  let sseConnected = false;
  if (typeof window.EventSource === "function") {
    const es = new EventSource("/api/events");
    es.addEventListener("state", (evt) => {
      sseConnected = true;
      try {
        renderState(JSON.parse(evt.data));
      } catch (_err) {
        // Ignore malformed frame.
      }
    });
    es.onerror = () => {
      sseConnected = false;
    };
  }

  pollState();
  window.setInterval(() => {
    if (!sseConnected) pollState();
  }, 3000);
})();
