(() => {
  const FRAME_MAGIC = "MDBF";
  const textDecoder = new TextDecoder();

  const els = {
    connDot: document.getElementById("conn-dot"),
    modeStatus: document.getElementById("mode-status"),
    resInd: document.getElementById("res-indicator"),
    fpsInd: document.getElementById("fps-indicator"),
    latencyInd: document.getElementById("latency-indicator"),
    targetSelect: document.getElementById("target-select"),
    fpsSelect: document.getElementById("fps-select"),
    splitScreenBtn: document.getElementById("split-screen-btn"),
    startBtn: document.getElementById("start-capture-btn"),
    presetViewBtn: document.getElementById("preset-view-btn"),
    presetSafeBtn: document.getElementById("preset-safe-btn"),
    presetFullBtn: document.getElementById("preset-full-btn"),
    drawerToggleBtn: document.getElementById("toggle-drawer-btn"),
    closeDrawerBtn: document.getElementById("close-drawer-btn"),
    sideDrawer: document.getElementById("side-drawer"),
    healthSummary: document.getElementById("health-summary"),
    actionLogList: document.getElementById("action-log-list"),
    refreshLogBtn: document.getElementById("refresh-log-btn"),
    clipInput: document.getElementById("clip-input"),
    clipPullBtn: document.getElementById("clip-pull-btn"),
    clipPushBtn: document.getElementById("clip-push-btn"),
    fullscreenBtn: document.getElementById("fullscreen-btn"),
    emergencyBtn: document.getElementById("emergency-stop-btn"),
    noticeBanner: document.getElementById("warning-banner"),
    stageWrap: document.getElementById("stage-wrap"),
    canvas: document.getElementById("mirror-canvas"),
    emptyState: document.getElementById("empty-state"),
    emptyMsg: document.getElementById("empty-msg"),
    approvalDialog: document.getElementById("approval-dialog"),
    approvalTitle: document.getElementById("approval-title"),
    approvalSummary: document.getElementById("approval-summary"),
    approvalCodeRow: document.getElementById("approval-code-row"),
    approvalCodeInput: document.getElementById("approval-code-input"),
    approvalCancelBtn: document.getElementById("approval-cancel-btn"),
    approvalConfirmBtn: document.getElementById("approval-confirm-btn"),
    destructiveDialog: document.getElementById("destructive-dialog"),
    destructiveMsg: document.getElementById("destructive-msg"),
    destructiveCancelBtn: document.getElementById("destructive-cancel-btn"),
    destructiveConfirmBtn: document.getElementById("destructive-confirm-btn"),
    agentPanel: document.getElementById("agent-cmd-panel"),
    agentModePill: document.getElementById("agent-mode-pill"),
    agentStatus: document.getElementById("agent-cmd-status"),
    agentInput: document.getElementById("agent-cmd-input"),
    agentOutput: document.getElementById("agent-cmd-output"),
    agentRunBtn: document.getElementById("agent-run-btn"),
    agentAbortBtn: document.getElementById("agent-abort-btn"),
    agentClearBtn: document.getElementById("agent-clear-btn"),
  };

  const ctx = els.canvas.getContext("2d");
  const frameCanvas = document.createElement("canvas");
  const frameCtx = frameCanvas.getContext("2d");

  const state = {
    token: null,
    requireApprovalCode: false,
    ws: null,
    capturing: false,
    interactive: false,
    preset: "view_only", // "view_only" | "safe_control" | "full_control"
    pendingPreset: "safe_control",
    pendingDestructivePayload: null,
    activeTarget: { target_type: "desktop", hwnd: null, monitor_index: 1, label: "Whole Screen" },
    latestMeta: null,
    hasFrameBuffer: false,
    drawRect: { dx: 0, dy: 0, dw: 0, dh: 0 },
    remoteCursor: { x: 0, y: 0, visible: false },
    frameTimestamps: [],
    bytesWindow: [],
    rttMs: null,
    decodeMs: 0,
    packetQueue: [],
    processingQueue: false,
    noticeTimer: null,
    lastMetricsUiAt: 0,
    drawerOpen: false,
    drawerTimer: null,
    agentBatchRunning: false,
    agentBatchAbort: false,
    destructiveResolver: null,
    lastTargetsSig: "",
  };

  async function api(path, options = {}) {
    const headers = Object.assign({}, options.headers || {});
    if (state.token) headers["X-Bridge-Token"] = state.token;
    if (options.body && typeof options.body !== "string") {
      headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(options.body);
    }
    const resp = await fetch(path, Object.assign({}, options, { headers }));
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || data.error || `HTTP ${resp.status}`);
    return data;
  }

  function showNotice(msg, autoHideMs = 0) {
    if (state.noticeTimer) {
      clearTimeout(state.noticeTimer);
      state.noticeTimer = null;
    }
    if (msg) {
      els.noticeBanner.textContent = msg;
      els.noticeBanner.classList.add("visible");
      if (autoHideMs > 0) {
        state.noticeTimer = setTimeout(() => els.noticeBanner.classList.remove("visible"), autoHideMs);
      }
    } else {
      els.noticeBanner.textContent = "";
      els.noticeBanner.classList.remove("visible");
    }
  }

  function updateUIState() {
    els.startBtn.hidden = state.capturing;
    els.presetViewBtn.className = "preset-btn" + (state.preset === "view_only" ? " active" : "");
    els.presetSafeBtn.className = "preset-btn" + (state.preset === "safe_control" ? " active-safe" : "");
    els.presetFullBtn.className = "preset-btn" + (state.preset === "full_control" ? " active-full" : "");
    els.presetSafeBtn.disabled = !state.capturing;
    els.presetFullBtn.disabled = !state.capturing;

    if (state.interactive) {
      els.modeStatus.textContent = state.preset === "full_control" ? "FULL CONTROL" : "SAFE CONTROL";
      els.modeStatus.className = state.preset === "full_control" ? "pill full" : "pill armed";
      els.stageWrap.classList.add("active-control-border");
      els.canvas.classList.add("interactive-cursor");
      els.agentPanel.hidden = false;
      els.agentModePill.textContent = state.preset === "full_control" ? "FULL CONTROL" : "SAFE CONTROL";
      els.agentModePill.className = state.preset === "full_control" ? "pill full" : "pill armed";
    } else {
      els.modeStatus.textContent = "VIEW-ONLY";
      els.modeStatus.className = "pill viewonly";
      els.stageWrap.classList.remove("active-control-border");
      els.canvas.classList.remove("interactive-cursor");
      els.agentPanel.hidden = true;
      state.agentBatchAbort = true;
    }
    els.agentRunBtn.disabled = !state.interactive || state.agentBatchRunning;
    els.agentAbortBtn.hidden = !state.agentBatchRunning;
    resizeCanvasBacking();
    renderStage();
  }

  function resizeCanvasBacking() {
    const rect = els.stageWrap.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(320, Math.round(rect.width * dpr));
    const h = Math.max(240, Math.round(rect.height * dpr));
    if (els.canvas.width !== w || els.canvas.height !== h) {
      els.canvas.width = w;
      els.canvas.height = h;
    }
  }

  function computeDrawRect(frameW, frameH) {
    const cw = els.canvas.width;
    const ch = els.canvas.height;
    if (!cw || !ch || !frameW || !frameH) return { dx: 0, dy: 0, dw: 0, dh: 0 };
    const ratio = Math.min(cw / frameW, ch / frameH);
    const dw = frameW * ratio;
    const dh = frameH * ratio;
    return { dx: (cw - dw) / 2, dy: (ch - dh) / 2, dw, dh };
  }

  function mapClientToNormalized(clientX, clientY) {
    const rect = els.canvas.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return null;
    const scaleX = els.canvas.width / rect.width;
    const scaleY = els.canvas.height / rect.height;
    const backingX = (clientX - rect.left) * scaleX;
    const backingY = (clientY - rect.top) * scaleY;

    const { dx, dy, dw, dh } = state.drawRect;
    if (dw <= 0 || dh <= 0) return null;
    const relX = backingX - dx;
    const relY = backingY - dy;
    if (relX < 0 || relY < 0 || relX > dw || relY > dh) return null;
    return {
      norm_x: Math.max(0, Math.min(1, relX / dw)),
      norm_y: Math.max(0, Math.min(1, relY / dh)),
    };
  }

  function renderStage() {
    if (!state.hasFrameBuffer) return;
    resizeCanvasBacking();
    const cw = els.canvas.width;
    const ch = els.canvas.height;
    ctx.fillStyle = "#05080d";
    ctx.fillRect(0, 0, cw, ch);

    const dr = computeDrawRect(frameCanvas.width, frameCanvas.height);
    state.drawRect = dr;
    ctx.drawImage(frameCanvas, dr.dx, dr.dy, dr.dw, dr.dh);

    if (state.remoteCursor.visible && dr.dw > 0 && dr.dh > 0) {
      const cx = dr.dx + state.remoteCursor.x * dr.dw;
      const cy = dr.dy + state.remoteCursor.y * dr.dh;
      ctx.save();
      ctx.beginPath();
      ctx.arc(cx, cy, 5, 0, Math.PI * 2);
      ctx.fillStyle = "rgba(59, 130, 246, 0.85)";
      ctx.fill();
      ctx.lineWidth = 1.5;
      ctx.strokeStyle = "#ffffff";
      ctx.stroke();
      ctx.restore();
    }
  }

  function parseBinaryPacket(arrayBuffer) {
    if (arrayBuffer.byteLength < 8) return null;
    const magic = String.fromCharCode(...new Uint8Array(arrayBuffer, 0, 4));
    if (magic !== FRAME_MAGIC) return null;
    const headerLen = new DataView(arrayBuffer).getUint32(4, false);
    if (8 + headerLen > arrayBuffer.byteLength) return null;
    const meta = JSON.parse(textDecoder.decode(new Uint8Array(arrayBuffer, 8, headerLen)));
    const payloadStart = 8 + headerLen;
    const patchSpecs = Array.isArray(meta.patches) && meta.patches.length > 0
      ? meta.patches
      : [{ x: 0, y: 0, w: meta.src_w || meta.w, h: meta.src_h || meta.h, len: arrayBuffer.byteLength - payloadStart }];

    const patchBlobs = [];
    let offset = payloadStart;
    for (const p of patchSpecs) {
      const end = offset + p.len;
      if (end > arrayBuffer.byteLength) break;
      patchBlobs.push({
        x: p.x,
        y: p.y,
        w: p.w,
        h: p.h,
        blob: new Blob([arrayBuffer.slice(offset, end)], { type: "image/jpeg" }),
      });
      offset = end;
    }
    return { meta, patchBlobs, totalBytes: arrayBuffer.byteLength };
  }

  async function processPacketQueue() {
    if (state.processingQueue) return;
    state.processingQueue = true;
    try {
      while (state.packetQueue.length > 0) {
        const pkt = state.packetQueue.shift();
        const { meta, patchBlobs, totalBytes } = pkt;
        state.latestMeta = meta;
        if (meta.cursor) state.remoteCursor = meta.cursor;
        els.emptyState.style.display = "none";

        const srcW = meta.src_w || meta.w;
        const srcH = meta.src_h || meta.h;
        if (frameCanvas.width !== srcW || frameCanvas.height !== srcH) {
          frameCanvas.width = srcW;
          frameCanvas.height = srcH;
        }

        const t0 = performance.now();
        const bitmaps = await Promise.all(patchBlobs.map((p) => createImageBitmap(p.blob)));
        for (let i = 0; i < bitmaps.length; i++) {
          const bmp = bitmaps[i];
          const spec = patchBlobs[i];
          frameCtx.drawImage(bmp, spec.x, spec.y, spec.w, spec.h);
          bmp.close();
        }
        state.decodeMs = performance.now() - t0;
        state.hasFrameBuffer = true;
        renderStage();

        if (typeof meta.control_authorized === "boolean" && !meta.control_authorized && state.interactive) {
          state.interactive = false;
          state.preset = "view_only";
          updateUIState();
        }

        const now = performance.now();
        state.frameTimestamps.push(now);
        while (state.frameTimestamps.length > 0 && now - state.frameTimestamps[0] > 1000) {
          state.frameTimestamps.shift();
        }
        state.bytesWindow.push({ t: now, b: totalBytes });
        while (state.bytesWindow.length > 0 && now - state.bytesWindow[0].t > 1000) {
          state.bytesWindow.shift();
        }
        const kbps = state.bytesWindow.reduce((acc, item) => acc + item.b, 0) / 1024;
        if (now - state.lastMetricsUiAt >= 400 || state.frameTimestamps.length <= 2) {
          state.lastMetricsUiAt = now;
          els.fpsInd.textContent = `${state.frameTimestamps.length} FPS`;
          els.resInd.textContent = `${srcW}x${srcH} · ${kbps.toFixed(0)} KB/s`;
          const totalMs = (state.rttMs || 0) + meta.cap_ms + (meta.diff_ms || 0) + meta.enc_ms + state.decodeMs;
          els.latencyInd.textContent = `${totalMs.toFixed(1)} ms`;
        }
      }
    } finally {
      state.processingQueue = false;
    }
  }

  function enqueueFramePacket(arrayBuffer) {
    const parsed = parseBinaryPacket(arrayBuffer);
    if (!parsed) return;
    if (parsed.meta.keyframe) {
      state.packetQueue = [parsed];
    } else {
      state.packetQueue.push(parsed);
      if (state.packetQueue.length > 8) state.packetQueue = state.packetQueue.slice(-8);
    }
    processPacketQueue();
  }

  function syncSecuritySnapshot(sec) {
    if (!sec) return;
    const prevInt = state.interactive;
    state.interactive = Boolean(sec.control_authorized);
    state.preset = sec.control_preset || (state.interactive ? "safe_control" : "view_only");
    if (prevInt !== state.interactive) updateUIState();
  }

  function connectWebSocket() {
    if (state.ws && (state.ws.readyState === WebSocket.OPEN || state.ws.readyState === WebSocket.CONNECTING)) return;
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${window.location.host}/ws/bridge?token=${encodeURIComponent(state.token)}`);
    ws.binaryType = "arraybuffer";
    state.ws = ws;

    ws.onopen = () => {
      els.connDot.className = "dot connected";
      if (!state.capturing) startActiveCapture();
      else showNotice("Reconnected.", 2000);
    };

    ws.onmessage = (evt) => {
      if (evt.data instanceof ArrayBuffer) {
        enqueueFramePacket(evt.data);
        return;
      }
      try {
        const msg = JSON.parse(evt.data);
        if (msg.type === "pong") {
          if (typeof msg.client_ts === "number") state.rttMs = performance.now() - msg.client_ts;
          syncSecuritySnapshot(msg.security);
        } else if (msg.type === "cursor") {
          state.remoteCursor = { x: msg.x, y: msg.y, visible: Boolean(msg.visible) };
          renderStage();
        } else if (msg.type === "input_rejected") {
          if (msg.confirm_required && msg.pending_payload) {
            state.pendingDestructivePayload = msg.pending_payload;
            els.destructiveMsg.textContent = msg.reason || "Confirm potentially destructive action?";
            els.destructiveDialog.showModal();
          } else if (msg.reason) {
            showNotice(msg.reason, 3000);
          }
        } else if (msg.type === "idle_timeout") {
          state.interactive = false;
          state.preset = "view_only";
          state.agentBatchAbort = true;
          if (state.destructiveResolver) {
            state.destructiveResolver(false);
            state.destructiveResolver = null;
            els.destructiveDialog.close();
          }
          updateUIState();
          showNotice(msg.reason || "Auto reverted to View-Only after 60s idle.", 5000);
        } else if (msg.type === "target_closed") {
          // Keep last frame visible! Never freeze or wipe screen.
          state.interactive = false;
          state.capturing = false;
          state.preset = "view_only";
          state.agentBatchAbort = true;
          updateUIState();
          showNotice(`${msg.reason || "Target closed."} Last frame preserved — click Start Screen to resume.`);
        } else if (msg.type === "capture_status" && msg.warning) {
          showNotice(msg.warning, 4000);
        } else if (msg.type === "emergency_ack") {
          state.interactive = false;
          state.preset = "view_only";
          state.agentBatchAbort = true;
          if (state.destructiveResolver) {
            state.destructiveResolver(false);
            state.destructiveResolver = null;
            els.destructiveDialog.close();
          }
          updateUIState();
          showNotice("Emergency stop active. All inputs released.", 4000);
        }
      } catch {}
    };

    ws.onclose = () => {
      els.connDot.className = "dot disconnected";
      state.interactive = false;
      state.preset = "view_only";
      updateUIState();
      // Preserve last frame while auto-reconnecting
      showNotice("Connection interrupted — keeping last frame and auto-reconnecting...");
      setTimeout(() => {
        if (state.token) connectWebSocket();
      }, 1500);
    };
  }

  function sendWsInput(payload) {
    if (!state.interactive || !state.ws || state.ws.readyState !== WebSocket.OPEN) return;
    state.ws.send(JSON.stringify(payload));
  }

  async function loadTargets() {
    try {
      const data = await api("/api/targets");
      const monitors = data.monitors || [];
      const windows = data.windows || [];
      const sig = JSON.stringify({
        m: monitors.map((x) => x.index),
        w: windows.map((x) => [x.hwnd, x.title, x.is_minimized]),
      });
      if (sig === state.lastTargetsSig) return;
      state.lastTargetsSig = sig;

      const prevKey = JSON.stringify({
        target_type: state.activeTarget.target_type,
        hwnd: state.activeTarget.hwnd || null,
        monitor_index: state.activeTarget.monitor_index || 1,
      });

      els.targetSelect.innerHTML = "";
      for (const m of monitors) {
        const opt = document.createElement("option");
        const valObj = { target_type: "desktop", hwnd: null, monitor_index: m.index };
        opt.value = JSON.stringify(valObj);
        opt.textContent = monitors.length > 1
          ? `Whole Screen ${m.index}${m.is_primary ? " (Primary)" : ""}`
          : "Whole Screen";
        els.targetSelect.appendChild(opt);
      }

      if (windows.length > 0) {
        const grp = document.createElement("optgroup");
        grp.label = "Open Apps (Visible behind Chrome)";
        for (const w of windows) {
          const opt = document.createElement("option");
          opt.value = JSON.stringify({ target_type: "window", hwnd: w.hwnd, monitor_index: 1 });
          opt.textContent = `App: ${w.title}${w.is_minimized ? " [Minimized]" : ""}`;
          grp.appendChild(opt);
        }
        if (grp.children.length > 0) els.targetSelect.appendChild(grp);
      }

      for (const opt of els.targetSelect.options) {
        if (opt.value === prevKey) {
          els.targetSelect.value = prevKey;
          break;
        }
      }
    } catch {}
  }

  async function startActiveCapture() {
    const tgt = state.activeTarget || { target_type: "desktop", hwnd: null, monitor_index: 1 };
    try {
      const res = await api("/api/capture/start", {
        method: "POST",
        body: {
          target_type: tgt.target_type,
          hwnd: tgt.hwnd || null,
          monitor_index: tgt.monitor_index || 1,
          fps: Number(els.fpsSelect?.value || 30),
          quality: 82,
          backend: "auto",
          capture_cursor: false,
          restore_if_minimized: tgt.target_type === "window",
        },
      });
      state.capturing = true;
      state.interactive = false;
      state.preset = "view_only";
      updateUIState();
      showNotice(res.warning || "", res.warning ? 5000 : 0);
    } catch (err) {
      showNotice(`Capture error: ${err.message}`);
    }
  }

  async function stopCaptureAndControl() {
    state.interactive = false;
    state.capturing = false;
    state.preset = "view_only";
    state.packetQueue = [];
    state.agentBatchAbort = true;
    if (state.destructiveResolver) {
      state.destructiveResolver(false);
      state.destructiveResolver = null;
      els.destructiveDialog.close();
    }
    updateUIState();
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify({ type: "emergency_stop", stop_capture: true }));
    }
    try {
      await api("/api/control/emergency-stop", { method: "POST", body: { stop_capture: true } });
    } catch {}
    showNotice("Stopped. All remote inputs released (last frame kept).", 4000);
  }

  function requestPreset(preset) {
    if (preset === "view_only") {
      switchToViewOnly();
      return;
    }
    if (!state.capturing) return;
    state.pendingPreset = preset;
    els.approvalTitle.textContent = preset === "full_control" ? "Enable Full Control?" : "Enable Safe Control?";
    els.approvalSummary.textContent =
      preset === "full_control"
        ? "Full Control permits all desktop clicks, shortcuts (including Alt+F4 / Win+R), and terminal Enter. Reverts to View-Only after 60s idle."
        : "Safe Control lets you interact while asking confirmation before destructive actions (Close/Delete/Terminal Enter). Reverts to View-Only after 60s idle.";
    els.approvalCodeInput.value = "";
    els.approvalCodeRow.hidden = !state.requireApprovalCode;
    els.approvalDialog.showModal();
  }

  async function confirmControl() {
    const preset = state.pendingPreset || "safe_control";
    const tgt = state.activeTarget || { target_type: "desktop", hwnd: null, monitor_index: 1 };
    try {
      await api("/api/control/authorize", {
        method: "POST",
        body: {
          target_type: tgt.target_type,
          hwnd: tgt.hwnd || null,
          monitor_index: tgt.monitor_index || 1,
          human_confirmed: true,
          preset,
          approval_code: els.approvalCodeInput.value || null,
        },
      });
      state.interactive = true;
      state.preset = preset;
      els.approvalDialog.close();
      updateUIState();
      els.canvas.focus();
      showNotice(`${preset === "full_control" ? "Full" : "Safe"} Control enabled (auto View-Only after 60s idle).`, 3500);
    } catch (err) {
      els.approvalDialog.close();
      showNotice(`Control error: ${err.message}`, 4000);
    }
  }

  async function switchToViewOnly() {
    state.agentBatchAbort = true;
    if (state.destructiveResolver) {
      state.destructiveResolver(false);
      state.destructiveResolver = null;
      els.destructiveDialog.close();
    }
    try {
      await api("/api/control/disable", { method: "POST" });
    } catch {}
    state.interactive = false;
    state.preset = "view_only";
    updateUIState();
    showNotice("View-Only mode active.", 2000);
  }

  async function refreshDrawerData() {
    if (!state.drawerOpen || !state.token) return;
    try {
      const [h, logData] = await Promise.all([api("/api/health"), api("/api/actions/log?limit=40")]);
      const meta = state.latestMeta || {};
      const idleRem = h.security?.idle_remaining_sec !== null && h.security?.idle_remaining_sec !== undefined
        ? `${h.security.idle_remaining_sec}s`
        : "n/a";
      els.healthSummary.innerHTML =
        `Backend: <b>${meta.backend || h.capture?.backend || "idle"}</b> | Kill Hotkey: <b>${h.kill_hotkey_registered ? "ARMED" : "OFF"}</b><br>` +
        `Cap: ${meta.cap_ms ?? "--"}ms | Diff: ${meta.diff_ms ?? "--"}ms | Enc: ${meta.enc_ms ?? "--"}ms | Dec: ${state.decodeMs.toFixed(1)}ms<br>` +
        `CPU: ${h.process?.cpu_percent ?? "--"}% | RAM: ${h.process?.memory_mb ?? "--"} MB | Idle timeout: ${idleRem}`;

      els.actionLogList.innerHTML = "";
      for (const entry of logData.entries || []) {
        const div = document.createElement("div");
        div.className = "log-row" + (entry.ok ? "" : " fail");
        const ver = entry.verified === true ? " [verified]" : entry.verified === false ? " [unverified]" : "";
        const reason = entry.reason ? ` — ${entry.reason}` : "";
        div.textContent = `[${entry.ts}] ${entry.action} -> ${entry.target}${ver}${reason}`;
        els.actionLogList.appendChild(div);
      }
    } catch {}
  }

  // --- Pointer & Keyboard Events ---
  function buttonName(btnCode) {
    if (btnCode === 2) return "right";
    if (btnCode === 1) return "middle";
    return "left";
  }

  let pointerDownState = null;
  let lastDragMoveAt = 0;
  let lastPointerUpAt = 0;

  els.canvas.addEventListener("pointerdown", (e) => {
    els.canvas.focus();
    if (!state.interactive) return;
    e.preventDefault();
    const pt = mapClientToNormalized(e.clientX, e.clientY);
    if (!pt) return;
    pointerDownState = {
      clientX: e.clientX,
      clientY: e.clientY,
      norm_x: pt.norm_x,
      norm_y: pt.norm_y,
      button: buttonName(e.button),
      dragging: false,
    };
  });

  els.canvas.addEventListener("pointermove", (e) => {
    if (!state.interactive || !pointerDownState) return;
    const now = performance.now();
    if (now - lastDragMoveAt < 20) return;
    const dx = e.clientX - pointerDownState.clientX;
    const dy = e.clientY - pointerDownState.clientY;
    const pt = mapClientToNormalized(e.clientX, e.clientY);
    if (!pt) return;
    if (!pointerDownState.dragging && Math.hypot(dx, dy) > 6) {
      pointerDownState.dragging = true;
      sendWsInput({
        type: "mouse_down",
        button: pointerDownState.button,
        norm_x: pointerDownState.norm_x,
        norm_y: pointerDownState.norm_y,
      });
    }
    if (pointerDownState.dragging) {
      lastDragMoveAt = now;
      sendWsInput({ type: "mouse_move", norm_x: pt.norm_x, norm_y: pt.norm_y });
    }
  });

  els.canvas.addEventListener("pointerup", (e) => {
    if (!state.interactive || !pointerDownState) return;
    e.preventDefault();
    lastPointerUpAt = performance.now();
    const pt = mapClientToNormalized(e.clientX, e.clientY);
    const down = pointerDownState;
    pointerDownState = null;

    if (!pt) {
      if (down.dragging) sendWsInput({ type: "release_all" });
      return;
    }
    if (down.dragging) {
      sendWsInput({ type: "mouse_up", button: down.button, norm_x: pt.norm_x, norm_y: pt.norm_y });
    } else {
      sendWsInput({ type: "click", button: down.button, norm_x: pt.norm_x, norm_y: pt.norm_y });
    }
  });

  els.canvas.addEventListener("click", (e) => {
    if (!state.interactive) return;
    if (performance.now() - lastPointerUpAt < 350) return;
    const pt = mapClientToNormalized(e.clientX, e.clientY);
    if (!pt) return;
    sendWsInput({ type: "click", button: buttonName(e.button), norm_x: pt.norm_x, norm_y: pt.norm_y });
  });

  els.canvas.addEventListener("dblclick", (e) => {
    if (!state.interactive) return;
    e.preventDefault();
    const pt = mapClientToNormalized(e.clientX, e.clientY);
    if (!pt) return;
    sendWsInput({ type: "dblclick", button: "left", norm_x: pt.norm_x, norm_y: pt.norm_y });
  });

  els.canvas.addEventListener("contextmenu", (e) => {
    if (state.interactive) e.preventDefault();
  });

  els.canvas.addEventListener("wheel", (e) => {
    if (!state.interactive) return;
    e.preventDefault();
    const pt = mapClientToNormalized(e.clientX, e.clientY);
    if (!pt) return;
    sendWsInput({ type: "wheel", norm_x: pt.norm_x, norm_y: pt.norm_y, delta_x: e.deltaX, delta_y: e.deltaY });
  }, { passive: false });

  els.canvas.addEventListener("keydown", (e) => {
    if (!state.interactive) return;
    if (["Control", "Shift", "Alt", "Meta"].includes(e.key)) return;
    e.preventDefault();
    sendWsInput({
      type: "key_press",
      key: e.key,
      modifiers: { ctrl: e.ctrlKey, alt: e.altKey, shift: e.shiftKey, meta: e.metaKey },
    });
  });

  window.addEventListener("blur", () => {
    pointerDownState = null;
    if (state.interactive) sendWsInput({ type: "release_all" });
  });

  // --- Wire UI ---
  els.startBtn.addEventListener("click", startActiveCapture);
  els.presetViewBtn.addEventListener("click", () => requestPreset("view_only"));
  els.presetSafeBtn.addEventListener("click", () => requestPreset("safe_control"));
  els.presetFullBtn.addEventListener("click", () => requestPreset("full_control"));
  els.emergencyBtn.addEventListener("click", stopCaptureAndControl);
  els.approvalCancelBtn.addEventListener("click", () => els.approvalDialog.close());
  els.approvalConfirmBtn.addEventListener("click", confirmControl);

  els.targetSelect.addEventListener("focus", loadTargets);
  els.targetSelect.addEventListener("change", () => {
    try {
      const sel = JSON.parse(els.targetSelect.value);
      const label = els.targetSelect.options[els.targetSelect.selectedIndex]?.textContent || "Target";
      state.activeTarget = Object.assign({ label }, sel);
      startActiveCapture();
    } catch {}
  });

  els.fpsSelect.addEventListener("change", async () => {
    const val = Number(els.fpsSelect.value);
    const fps = val === 60 ? 60 : val === 15 ? 15 : 30;
    try {
      await api("/api/capture/settings", {
        method: "POST",
        body: { fps },
      });
      showNotice(`Switched target rate to ${fps} FPS`, 2000);
    } catch {}
  });

  els.splitScreenBtn.addEventListener("click", async () => {
    try {
      const res = await api("/api/window/split-screen", { method: "POST" });
      if (res.ok) {
        showNotice("Chrome docked to right half — desktop apps are now visible on the left!", 3500);
      } else {
        showNotice(res.error || "Could not dock window", 3000);
      }
    } catch (err) {
      showNotice(err.message, 3000);
    }
  });

  els.destructiveCancelBtn.addEventListener("click", () => {
    state.pendingDestructivePayload = null;
    els.destructiveDialog.close();
    if (state.destructiveResolver) {
      const resolve = state.destructiveResolver;
      state.destructiveResolver = null;
      resolve(false);
    }
  });
  els.destructiveConfirmBtn.addEventListener("click", () => {
    const p = state.pendingDestructivePayload;
    state.pendingDestructivePayload = null;
    els.destructiveDialog.close();
    if (state.destructiveResolver) {
      const resolve = state.destructiveResolver;
      state.destructiveResolver = null;
      resolve(true);
      return;
    }
    if (p) sendWsInput(Object.assign({}, p, { confirmed: true }));
  });

  // --- Agent Command Mode (Sequential JSON Batch Runner) ---
  function appendAgentLog(text) {
    els.agentOutput.textContent += (els.agentOutput.textContent ? "\n" : "") + text;
    els.agentOutput.scrollTop = els.agentOutput.scrollHeight;
  }

  function promptDestructiveConfirm(reason) {
    return new Promise((resolve) => {
      state.destructiveResolver = resolve;
      els.destructiveMsg.textContent = reason || "Confirm potentially destructive action?";
      els.destructiveDialog.showModal();
    });
  }

  async function executeSingleAgentCommand(cmd, confirmedOverride = false) {
    if (!cmd || typeof cmd !== "object" || Array.isArray(cmd)) {
      throw new Error("Command line must be a JSON object");
    }
    const action = String(cmd.action || "").trim();
    if (!action) throw new Error("Missing 'action' field");

    if (action === "uia_act") {
      const tgt = state.activeTarget || {};
      const body = {
        hwnd: cmd.hwnd || tgt.hwnd || null,
        name: cmd.name || null,
        automation_id: cmd.automation_id || null,
        control_type: cmd.control_type || null,
        action: cmd.uia_action || cmd.sub_action || "click",
        value: cmd.value !== undefined ? String(cmd.value) : null,
        wait_ms: Number(cmd.wait_ms ?? 1500),
        verify_after: cmd.verify_after !== false,
        retry_once: cmd.retry_once !== false,
        confirmed: Boolean(cmd.confirmed || confirmedOverride),
      };
      return await api("/api/uia/act", { method: "POST", body });
    }

    const body = Object.assign({}, cmd, {
      confirmed: Boolean(cmd.confirmed || confirmedOverride),
    });
    return await api("/api/agent/command", { method: "POST", body });
  }

  async function runAgentBatch() {
    if (state.agentBatchRunning) return;
    if (!state.interactive) {
      appendAgentLog(JSON.stringify({ ok: false, error: "Blocked: control is View-Only" }));
      return;
    }

    const lines = els.agentInput.value
      .split(/\r?\n/)
      .map((l) => l.trim())
      .filter((l) => l.length > 0);

    if (lines.length === 0) {
      els.agentStatus.textContent = "Enter at least one JSON command line";
      return;
    }

    state.agentBatchRunning = true;
    state.agentBatchAbort = false;
    els.agentOutput.textContent = "";
    updateUIState();

    try {
      for (let i = 0; i < lines.length; i++) {
        if (state.agentBatchAbort || !state.interactive) {
          appendAgentLog(`[${i + 1}/${lines.length}] Aborted: emergency stop or view-only active`);
          els.agentStatus.textContent = "Batch aborted";
          break;
        }
        els.agentStatus.textContent = `Running ${i + 1}/${lines.length}...`;

        let parsed;
        try {
          parsed = JSON.parse(lines[i]);
        } catch (err) {
          appendAgentLog(`[${i + 1}/${lines.length}] ${JSON.stringify({ ok: false, error: `Invalid JSON: ${err.message}` })}`);
          els.agentStatus.textContent = `Stopped on error at line ${i + 1}`;
          break;
        }

        let res;
        try {
          res = await executeSingleAgentCommand(parsed, false);
          if (res && res.confirm_required) {
            const approved = await promptDestructiveConfirm(res.error);
            if (!approved || state.agentBatchAbort || !state.interactive) {
              appendAgentLog(`[${i + 1}/${lines.length}] ${JSON.stringify({ ok: false, cancelled: true, error: res.error })}`);
              els.agentStatus.textContent = `Cancelled at line ${i + 1}`;
              break;
            }
            res = await executeSingleAgentCommand(parsed, true);
          }
        } catch (err) {
          appendAgentLog(`[${i + 1}/${lines.length}] ${JSON.stringify({ ok: false, error: err.message })}`);
          els.agentStatus.textContent = `Stopped on error at line ${i + 1}`;
          break;
        }

        appendAgentLog(`[${i + 1}/${lines.length}] ${JSON.stringify(res)}`);
        if (!res || !res.ok) {
          els.agentStatus.textContent = `Stopped on error at line ${i + 1}`;
          break;
        }
        if (i === lines.length - 1) {
          els.agentStatus.textContent = `Completed ${lines.length}/${lines.length}`;
        }
      }
    } finally {
      state.agentBatchRunning = false;
      updateUIState();
      if (state.drawerOpen) refreshDrawerData();
    }
  }

  els.agentRunBtn.addEventListener("click", runAgentBatch);
  els.agentAbortBtn.addEventListener("click", () => {
    state.agentBatchAbort = true;
    if (state.destructiveResolver) {
      const resolve = state.destructiveResolver;
      state.destructiveResolver = null;
      els.destructiveDialog.close();
      resolve(false);
    }
  });
  els.agentClearBtn.addEventListener("click", () => {
    els.agentInput.value = "";
    els.agentOutput.textContent = "";
    els.agentStatus.textContent = "Ready (one JSON command per line)";
  });
  els.agentInput.addEventListener("keydown", (e) => {
    if (e.ctrlKey && e.key === "Enter") {
      e.preventDefault();
      runAgentBatch();
    }
  });

  els.drawerToggleBtn.addEventListener("click", () => {
    state.drawerOpen = !state.drawerOpen;
    els.sideDrawer.hidden = !state.drawerOpen;
    if (state.drawerOpen) {
      refreshDrawerData();
      state.drawerTimer = setInterval(refreshDrawerData, 1500);
    } else if (state.drawerTimer) {
      clearInterval(state.drawerTimer);
      state.drawerTimer = null;
    }
  });
  els.closeDrawerBtn.addEventListener("click", () => {
    state.drawerOpen = false;
    els.sideDrawer.hidden = true;
    if (state.drawerTimer) {
      clearInterval(state.drawerTimer);
      state.drawerTimer = null;
    }
  });
  els.refreshLogBtn.addEventListener("click", refreshDrawerData);

  els.clipPullBtn.addEventListener("click", async () => {
    try {
      const res = await api("/api/clipboard");
      if (res.ok) els.clipInput.value = res.text || "";
    } catch {}
  });
  els.clipPushBtn.addEventListener("click", async () => {
    try {
      await api("/api/clipboard", { method: "POST", body: { text: els.clipInput.value } });
      showNotice("Clipboard synced to Windows host.", 2000);
    } catch (err) {
      showNotice(err.message, 3000);
    }
  });

  document.querySelectorAll(".shortcut-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      sendWsInput({
        type: "key_press",
        key: btn.dataset.key,
        modifiers: {
          ctrl: btn.dataset.ctrl === "1",
          alt: btn.dataset.alt === "1",
          meta: btn.dataset.meta === "1",
        },
        confirmed: true,
      });
    });
  });

  els.fullscreenBtn.addEventListener("click", () => {
    if (!document.fullscreenElement) els.stageWrap.requestFullscreen?.();
    else document.exitFullscreen?.();
  });

  window.addEventListener("resize", () => {
    resizeCanvasBacking();
    renderStage();
  });

  setInterval(() => {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify({ type: "ping", client_ts: performance.now() }));
    }
  }, 1500);

  setInterval(() => {
    if (state.token && document.activeElement !== els.targetSelect) {
      loadTargets();
    }
  }, 3000);

  async function init() {
    resizeCanvasBacking();
    updateUIState();
    for (let attempt = 0; attempt < 10; attempt++) {
      try {
        const boot = await fetch("/api/session/bootstrap").then((r) => r.json());
        state.token = boot.session_token;
        state.requireApprovalCode = Boolean(boot.require_approval_code);
        await loadTargets();
        connectWebSocket();
        return;
      } catch {
        await new Promise((res) => setTimeout(res, 400));
      }
    }
    els.emptyMsg.textContent = "Cannot connect to local Muse Desktop Bridge server.";
  }

  window.__MUSE_BRIDGE__ = {
    state,
    mapClientToNormalized,
    computeDrawRect,
    startActiveCapture,
  };

  init();
})();
