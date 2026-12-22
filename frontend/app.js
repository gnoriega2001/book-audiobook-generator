/* Book & Audiobook ADK Studio Frontend */

const state = {
  userId: "demo_author",
  sessionId: "session-demo_author",
  gcpProjectId: "",
  gcpAccessToken: "",
  bootstrap: null,
  activeBook: null,
  playerBook: null,
  playerChapterIdx: 0,
  lastSavedAt: 0,
  traceFilter: "",
  jobMonitorTimer: null,
  activeJobIds: new Set(),
};

const $ = (id) => document.getElementById(id);

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function renderInlineMarkdown(escaped) {
  return escaped
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
}

function renderMarkdown(rawText) {
  const escaped = escapeHtml(rawText || "");
  const lines = escaped.split(/\r?\n/);
  const out = [];
  let inUl = false;
  let inOl = false;

  const closeLists = () => {
    if (inUl) { out.push("</ul>"); inUl = false; }
    if (inOl) { out.push("</ol>"); inOl = false; }
  };

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) {
      closeLists();
      continue;
    }
    if (/^###\s+/.test(line)) {
      closeLists();
      out.push(`<h4>${renderInlineMarkdown(line.replace(/^###\s+/, ""))}</h4>`);
    } else if (/^##?\s+/.test(line)) {
      closeLists();
      out.push(`<h3>${renderInlineMarkdown(line.replace(/^##?\s+/, ""))}</h3>`);
    } else if (/^[-*]\s+/.test(line)) {
      if (inOl) { out.push("</ol>"); inOl = false; }
      if (!inUl) { out.push("<ul>"); inUl = true; }
      out.push(`<li>${renderInlineMarkdown(line.replace(/^[-*]\s+/, ""))}</li>`);
    } else if (/^\d+\.\s+/.test(line)) {
      if (inUl) { out.push("</ul>"); inUl = false; }
      if (!inOl) { out.push("<ol>"); inOl = true; }
      out.push(`<li>${renderInlineMarkdown(line.replace(/^\d+\.\s+/, ""))}</li>`);
    } else if (line === "---") {
      closeLists();
      out.push("<hr />");
    } else {
      closeLists();
      out.push(`<p>${renderInlineMarkdown(line)}</p>`);
    }
  }
  closeLists();
  return out.join("");
}

async function apiFetch(path, options = {}) {
  const isGcp = state.bootstrap && state.bootstrap.app_env === "gcp";
  const headers = {
    "Content-Type": "application/json",
    ...(options.headers || {}),
  };
  if (state.bootstrap && !isGcp) {
    headers["X-Studio-User"] = state.userId;
    if (state.gcpProjectId) headers["X-GCP-Project-ID"] = state.gcpProjectId;
    if (state.gcpAccessToken) headers["Authorization"] = `Bearer ${state.gcpAccessToken}`;
  }
  const res = await fetch(path, {
    ...options,
    headers,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.error || data.detail || `HTTP ${res.status}`);
  }
  return data;
}

async function bootstrap() {
  const info = await apiFetch("/api/bootstrap");
  state.bootstrap = info;
  state.userId = info.user.user_id;
  state.sessionId = `session-${state.userId}`;

  const runtimeLabel = info.offline_demo ? "Offline Demo Mode" : (info.adk_sdk_loaded ? "ADK Runner" : "Local Preview");
  $("envBadge").textContent = `${info.app_env.toUpperCase()} · ${runtimeLabel}`;
  $("routingBadge").textContent = `Routing: ${info.model_routes.coordinator} + ${info.model_routes.brainstorm_pro}`;
  const vPill = $("vertexModePill");
  if (info.live_vertex) {
    vPill.textContent = "Live Vertex AI Connected";
    vPill.className = "status-pill ok";
  } else {
    vPill.textContent = "Offline Demo Mode (Scripted)";
    vPill.className = "status-pill warn";
  }

  if (info.user.auth_source === "iap") {
    $("userSelect").innerHTML = `<option value="${escapeHtml(info.user.user_id)}">${escapeHtml(info.user.display_name)} (IAP)</option>`;
    $("userSelect").disabled = true;
  } else if (info.user.auth_source === "guest_demo") {
    $("userSelect").innerHTML = `<option value="${escapeHtml(info.user.user_id)}">Guest Demo</option>`;
    $("userSelect").disabled = true;
  } else {
    const sel = $("userSelect");
    const matchOpt = Array.from(sel.options).find(
      (o) => o.value === info.user.display_name || o.value === state.userId
    );
    if (matchOpt) sel.value = matchOpt.value;
  }
  const connectBar = document.querySelector(".gcp-connect-bar");
  if (connectBar && info.app_env === "gcp") {
    connectBar.style.display = "none";
  }

  $("formVoice").innerHTML = (info.voices || []).map((v) => `<option value="${escapeHtml(v)}">${escapeHtml(v)}</option>`).join("");
  $("formStyle").innerHTML = (info.narration_styles || []).map((s) => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`).join("");

  renderMemorySidebar(info.resume);
  await loadChatSession(info.greeting);
  await loadLibrary();
  await loadObservability();
  renderProgressBanner(info.active_jobs || []);
  startGlobalJobMonitor();
}

function renderChapterChipsHtml(chapters) {
  return (chapters || [])
    .map((c) => {
      const isReady = c.status === "READY";
      const isFailed = c.status === "FAILED";
      const isActive = !isReady && !isFailed && c.stage && c.stage !== "PENDING";
      const cls = isReady ? "ready" : isFailed ? "failed" : isActive ? "active" : "";
      const icon = isReady ? "✓" : isFailed ? "✕" : isActive ? "⟳" : "○";
      const rawStage = String(c.stage || "").toUpperCase();
      const stageLabel = rawStage === "LEASED" ? "drafting" : rawStage.toLowerCase();
      const stageTag = isActive ? ` (${escapeHtml(stageLabel)})` : "";
      return `<span class="pch-chip ${cls}">${icon} Ch ${c.order}${stageTag}</span>`;
    })
    .join("");
}

function renderProgressCardInner(card) {
  const status = card.status || "QUEUED";
  const isRunning = status === "QUEUED" || status === "RUNNING";
  const isDone = status === "COMPLETED";
  const isErr = status === "FAILED";
  const pillCls = isDone ? "ok" : isErr ? "err" : "warn";
  const fillCls = isDone ? "done" : isErr ? "err" : "";
  const pct = Math.max(0, Math.min(100, Number(card.progress_pct || 0)));
  const secStr = card.total_sections ? `${card.completed_sections || 0}/${card.total_sections} sections` : "";
  const wordStr = card.total_word_count ? `${Number(card.total_word_count).toLocaleString()} words` : "";
  const modeStr = card.dispatch_mode ? card.dispatch_mode.replace(/_/g, " ") : "";
  const meta = [
    `${card.completed_chapters || 0}/${card.total_chapters || 0} chapters`,
    secStr,
    wordStr,
    card.detail_level ? `${card.detail_level} depth` : "",
    modeStr,
  ].filter(Boolean);

  return `
    <div class="progress-banner-head">
      <div>${isRunning ? '<span class="pulse-dot"></span>' : ""}<strong>${escapeHtml(card.book_title || "Book Production")}</strong></div>
      <div style="display:flex;align-items:center;gap:8px;">
        <span class="hint" style="margin:0;font-weight:700;">${pct}%</span>
        <span class="status-pill ${pillCls}">${escapeHtml(status)}</span>
      </div>
    </div>
    <div class="hint" style="margin:0;">${escapeHtml(card.current_step || (isDone ? "Completed and ready in Library." : "Queued..."))}</div>
    <div class="progress-track"><div class="progress-fill ${fillCls}" style="width:${pct}%;"></div></div>
    <div class="psc-meta">${meta.map((m) => `<span>${escapeHtml(m)}</span>`).join("")}</div>
    ${card.chapters && card.chapters.length ? `<div class="progress-ch-chips">${renderChapterChipsHtml(card.chapters)}</div>` : ""}
    <div class="psc-readiness">
      <span class="pch-chip ${card.text_ready ? "ready" : ""}">${card.text_ready ? "✓ PDF / TXT Ready" : "○ PDF / TXT Pending"}</span>
      <span class="pch-chip ${card.audio_ready ? "ready" : ""}">${card.audio_ready ? "✓ Audio (zip) Ready" : "○ Audio (zip) Pending"}</span>
    </div>
    <div class="actions compact" style="margin-top:4px;">
      ${card.job_id ? `<button type="button" class="btn small psc-refresh" data-job="${escapeHtml(card.job_id)}">Refresh</button>` : ""}
      ${card.book_id ? `<button type="button" class="btn small secondary psc-open" data-book="${escapeHtml(card.book_id)}">Open in Library</button>` : ""}
    </div>
  `;
}

function wireProgressSmartCard(cardEl) {
  if (!cardEl) return;
  const refBtn = cardEl.querySelector(".psc-refresh");
  if (refBtn) {
    refBtn.addEventListener("click", async () => {
      refBtn.disabled = true;
      try {
        const res = await apiFetch(`/api/jobs/${encodeURIComponent(refBtn.dataset.job)}`);
        const updated = res.data?.progress_card;
        if (updated) {
          cardEl.innerHTML = renderProgressCardInner(updated);
          wireProgressSmartCard(cardEl);
        }
      } catch {
        refBtn.disabled = false;
      }
    });
  }
  const openBtn = cardEl.querySelector(".psc-open");
  if (openBtn) {
    openBtn.addEventListener("click", async () => {
      switchTab("library");
      await openBookInPlayer(openBtn.dataset.book);
    });
  }
}

function renderProgressBanner(activeCards) {
  const banner = $("globalProgressBanner");
  if (!banner) return;
  if (!activeCards || !activeCards.length) {
    banner.classList.add("hidden");
    banner.innerHTML = "";
    return;
  }
  banner.classList.remove("hidden");
  banner.innerHTML = activeCards
    .map((c) => `<div class="progress-banner-inner" data-job="${escapeHtml(c.job_id)}">${renderProgressCardInner(c)}</div>`)
    .join("");
  banner.querySelectorAll(".progress-banner-inner").forEach((el) => wireProgressSmartCard(el));
}

function startGlobalJobMonitor() {
  if (state.jobMonitorTimer) return;
  const tick = async () => {
    try {
      const data = await apiFetch("/api/jobs");
      const active = data.active_jobs || [];
      renderProgressBanner(active);
      const hadActive = state.activeJobIds.size > 0;
      const nowIds = new Set(active.map((j) => j.job_id));
      state.activeJobIds = nowIds;

      if (active.length > 0) {
        const jobBox = $("bpJobBox");
        if (jobBox && state.activeBook) {
          const match = active.find((j) => j.book_id === state.activeBook.book_id) || active[0];
          jobBox.classList.remove("hidden");
          jobBox.innerHTML = renderProgressCardInner(match);
          wireProgressSmartCard(jobBox);
        }
        await loadLibrary().catch(() => {});
        if (state.playerBook) {
          const refreshed = await apiFetch(`/api/books/${encodeURIComponent(state.playerBook.book_id)}`).catch(() => null);
          if (refreshed?.book) {
            state.playerBook = refreshed.book;
            updateExportButtons(refreshed.book);
          }
        }
      } else if (hadActive) {
        await loadLibrary().catch(() => {});
        await loadObservability().catch(() => {});
        if (state.playerBook) {
          await openBookInPlayer(state.playerBook.book_id).catch(() => {});
        }
      }
      if (active.length === 0 && !hadActive) {
        clearInterval(state.jobMonitorTimer);
        state.jobMonitorTimer = null;
      }
    } catch {
      // Ignore transient poll failure
    }
  };
  tick();
  state.jobMonitorTimer = setInterval(tick, 2500);
}

async function loadChatSession(greetingText) {
  const box = $("chatMessages");
  box.innerHTML = "";
  appendChatBubble({
    role: "assistant",
    agentName: "book_studio_coordinator",
    modelName: state.bootstrap?.model_routes?.coordinator || "gemini-helium",
    text: greetingText,
  });

  try {
    const hist = await apiFetch(`/api/sessions/${encodeURIComponent(state.sessionId)}`);
    const sumBox = $("sessionSummaryBox");
    if (hist.summary) {
      sumBox.classList.remove("hidden");
      sumBox.innerHTML = `<strong>Compacted History Summary:</strong><br/>${escapeHtml(hist.summary)}`;
    } else {
      sumBox.classList.add("hidden");
    }
    for (const turn of hist.turns || []) {
      appendChatBubble({
        role: turn.role === "user" ? "user" : "assistant",
        agentName: turn.agent_name || "",
        text: turn.content || "",
      });
    }
  } catch {
    // Fresh session
  }
}

function appendChatBubble({ role, text, agentName = "", modelName = "", traceId = "", toolCalls = [], blocked = false, confirmation = null, progressCard = null }) {
  const box = $("chatMessages");
  const el = document.createElement("div");
  el.className = `msg ${blocked ? "blocked" : role}`;

  let metaHtml = "";
  if (role !== "user") {
    const badges = [];
    if (agentName) badges.push(`<span class="badge">${escapeHtml(agentName)}</span>`);
    if (modelName) badges.push(`<span class="badge subtle">${escapeHtml(modelName)}</span>`);
    if (toolCalls && toolCalls.length) badges.push(`<span class="status-pill ok">tools: ${escapeHtml(toolCalls.join(", "))}</span>`);
    if (traceId) badges.push(`<button type="button" class="trace-link" data-trace="${escapeHtml(traceId)}">trace: ${escapeHtml(traceId.slice(0, 10))}</button>`);
    if (badges.length) metaHtml = `<div class="msg-meta">${badges.join("")}</div>`;
  }

  let hitlHtml = "";
  if (confirmation && confirmation.confirmation_id) {
    hitlHtml = `
      <div class="hitl-card" data-cid="${escapeHtml(confirmation.confirmation_id)}">
        <strong>Human-in-the-Loop Approval Required</strong>
        <div class="actions">
          <button type="button" class="btn primary small hitl-approve" data-cid="${escapeHtml(confirmation.confirmation_id)}">Approve &amp; Run</button>
          <button type="button" class="btn danger small hitl-reject" data-cid="${escapeHtml(confirmation.confirmation_id)}">Reject</button>
        </div>
      </div>`;
  }

  let progressHtml = "";
  if (progressCard && progressCard.type === "production_progress_card") {
    progressHtml = `<div class="progress-smart-card" data-job="${escapeHtml(progressCard.job_id || "")}">${renderProgressCardInner(progressCard)}</div>`;
  }

  el.innerHTML = `${metaHtml}<div class="md-body">${renderMarkdown(text)}</div>${hitlHtml}${progressHtml}`;
  box.appendChild(el);
  box.scrollTop = box.scrollHeight;

  el.querySelectorAll(".progress-smart-card").forEach((c) => wireProgressSmartCard(c));

  el.querySelectorAll(".trace-link").forEach((btn) => {
    btn.addEventListener("click", () => jumpToTrace(btn.dataset.trace));
  });
  el.querySelectorAll(".hitl-approve").forEach((btn) => {
    btn.addEventListener("click", () => resolveHitl(btn.dataset.cid, true, btn.closest(".hitl-card")));
  });
  el.querySelectorAll(".hitl-reject").forEach((btn) => {
    btn.addEventListener("click", () => resolveHitl(btn.dataset.cid, false, btn.closest(".hitl-card")));
  });
}

async function sendChat(text) {
  const msg = (text || "").trim();
  if (!msg) return;
  $("chatInput").value = "";
  appendChatBubble({ role: "user", text: msg });
  $("sendChatBtn").disabled = true;
  try {
    const res = await apiFetch("/api/chat", {
      method: "POST",
      body: JSON.stringify({ session_id: state.sessionId, message: msg }),
    });
    appendChatBubble({
      role: "assistant",
      agentName: res.agent_name,
      modelName: res.model_name,
      traceId: res.trace_id,
      toolCalls: res.tool_calls || [],
      text: res.reply,
      blocked: res.status === "blocked",
      confirmation: res.confirmation,
      progressCard: res.progress_card || null,
    });
    if (res.progress_card && (res.progress_card.status === "QUEUED" || res.progress_card.status === "RUNNING")) {
      startGlobalJobMonitor();
    }
    if (res.active_book) {
      state.activeBook = res.active_book;
      renderDirectBlueprint();
    }
    if (res.resume) renderMemorySidebar(res.resume);
    await loadLibrary();
    await loadObservability();
  } catch (err) {
    appendChatBubble({ role: "assistant", blocked: true, text: `Error: ${err.message}` });
  } finally {
    $("sendChatBtn").disabled = false;
  }
}

async function resolveHitl(confirmationId, approved, cardEl) {
  if (cardEl) {
    cardEl.querySelectorAll("button").forEach((b) => (b.disabled = true));
  }
  try {
    const res = await apiFetch(`/api/confirmations/${encodeURIComponent(confirmationId)}`, {
      method: "POST",
      body: JSON.stringify({ approved }),
    });
    if (cardEl) {
      cardEl.innerHTML = `<strong>${approved ? "Approved by Human" : "Rejected by Human"}</strong> — ${escapeHtml(res.result?.message || res.message || "")}`;
    }
    const job = res.result?.data?.job;
    if (job && job.job_id) {
      appendChatBubble({
        role: "assistant",
        agentName: "production_pipeline_agent",
        text: `Production job ${job.job_id} started! Polling progress until chapters, illustrations, and audio clips finish...`,
      });
      await pollJobUntilDone(job.job_id);
    }
    const info = await apiFetch("/api/bootstrap");
    renderMemorySidebar(info.resume);
    await loadLibrary();
    await loadObservability();
  } catch (err) {
    alert(err.message);
  }
}

async function pollJobUntilDone(jobId) {
  startGlobalJobMonitor();
  const jobBox = $("bpJobBox");
  let lastStep = "";
  for (let i = 0; i < 600; i++) {
    const res = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}`);
    const job = res.data?.job;
    const card = res.data?.progress_card;
    if (!job) break;
    if (jobBox && card) {
      jobBox.classList.remove("hidden");
      jobBox.innerHTML = renderProgressCardInner(card);
      wireProgressSmartCard(jobBox);
    }
    if (job.current_step && job.current_step !== lastStep) {
      lastStep = job.current_step;
      if (job.status === "RUNNING") {
        await loadLibrary().catch(() => {});
      }
    }
    if (job.status === "COMPLETED" || job.status === "FAILED") {
      apiFetch("/api/jobs").then((d) => renderProgressBanner(d.active_jobs || [])).catch(() => renderProgressBanner([]));
      appendChatBubble({
        role: "assistant",
        agentName: "production_pipeline_agent",
        text:
          job.status === "COMPLETED"
            ? `Production complete (${job.completed_chapters}/${job.total_chapters} chapters ready)! Open **My Library & Player** to listen or download PDF, TXT, or Audio (zip).`
            : `Production failed: ${job.error || job.current_step}`,
        progressCard: card || null,
      });
      await loadLibrary();
      await loadObservability();
      break;
    }
    await new Promise((r) => setTimeout(r, 2500));
  }
}

function renderMemorySidebar(resume) {
  if (!resume) return;
  const hitlEl = $("pendingHitlList");
  const pending = resume.pending_confirmations || [];
  if (!pending.length) {
    hitlEl.innerHTML = `<p class="hint">None pending.</p>`;
  } else {
    hitlEl.innerHTML = pending
      .map(
        (c) => `
      <div class="hitl-card">
        <div><strong>${escapeHtml(c.action)}</strong></div>
        <div class="hint">${escapeHtml(c.summary?.title || c.confirmation_id)}</div>
        <div class="actions">
          <button type="button" class="btn primary small sidebar-approve" data-cid="${escapeHtml(c.confirmation_id)}">Approve</button>
          <button type="button" class="btn danger small sidebar-reject" data-cid="${escapeHtml(c.confirmation_id)}">Reject</button>
        </div>
      </div>`
      )
      .join("");
    hitlEl.querySelectorAll(".sidebar-approve").forEach((b) =>
      b.addEventListener("click", () => resolveHitl(b.dataset.cid, true, b.closest(".hitl-card")))
    );
    hitlEl.querySelectorAll(".sidebar-reject").forEach((b) =>
      b.addEventListener("click", () => resolveHitl(b.dataset.cid, false, b.closest(".hitl-card")))
    );
  }

  const memEl = $("memoryFactsList");
  const facts = resume.long_term_memories || [];
  memEl.innerHTML = facts.length
    ? facts
        .map(
          (f) => `<div class="item-box"><span class="badge subtle">${escapeHtml(f.category)}</span><div>${escapeHtml(f.fact)}</div></div>`
        )
        .join("")
    : `<p class="hint">No consolidated memories yet.</p>`;

  const booksEl = $("sidebarBooksList");
  const books = resume.books || [];
  booksEl.innerHTML = books.length
    ? books
        .map(
          (b) => `<div class="item-box clickable sidebar-book" data-id="${escapeHtml(b.book_id)}">
            <div class="row-between"><strong>${escapeHtml(b.title)}</strong><span class="status-pill ${b.status === "COMPLETED" ? "ok" : ""}">${escapeHtml(b.status)}</span></div>
            <div class="hint">${escapeHtml(b.doc_type)} · ${b.ready_chapters}/${b.chapter_count} ch</div>
          </div>`
        )
        .join("")
    : `<p class="hint">No books generated yet.</p>`;

  booksEl.querySelectorAll(".sidebar-book").forEach((el) => {
    el.addEventListener("click", async () => {
      switchTab("library");
      await openBookInPlayer(el.dataset.id);
    });
  });
}

function renderDirectBlueprint() {
  const b = state.activeBook;
  if (!b) return;
  $("directBlueprintEmpty").classList.add("hidden");
  $("directBlueprintPanel").classList.remove("hidden");
  $("bpTitle").textContent = b.title;
  $("bpStatusPill").textContent = b.status || "OUTLINED";
  $("bpThesis").textContent = b.thesis || "";
  $("bpChaptersList").innerHTML = (b.chapters || [])
    .map(
      (c) => `<div class="item-box">
        <div class="row-between"><strong>Ch ${c.order}: ${escapeHtml(c.title)}</strong><span class="status-pill ${c.status === "READY" ? "ok" : ""}">${escapeHtml(c.status)}</span></div>
        <div class="hint">${escapeHtml(c.summary)}</div>
      </div>`
    )
    .join("");
}

async function createBookDirect() {
  try {
    const res = await apiFetch("/api/books", {
      method: "POST",
      body: JSON.stringify({
        title: $("formTitle").value.trim(),
        doc_type: $("formDocType").value,
        detail_level: $("formDetailLevel").value,
        chapter_count: Number($("formChapterCount").value),
        image_mode: $("formImageMode").value,
        generate_text: $("formGenText").checked,
        generate_audio: $("formGenAudio").checked,
        voice_name: $("formVoice").value,
        narration_style: $("formStyle").value,
        target_audience: $("formAudience").value.trim(),
        topic_description: $("formDescription").value.trim(),
      }),
    });
    if (res.status !== "success") {
      alert(`${res.message}\n\nRecovery guidance: ${res.recovery_guidance}`);
      return;
    }
    state.activeBook = res.data.book;
    renderDirectBlueprint();
    await loadLibrary();
    await loadObservability();
  } catch (err) {
    alert(err.message);
  }
}

async function requestProduceDirect() {
  if (!state.activeBook) return;
  const res = await apiFetch(`/api/books/${encodeURIComponent(state.activeBook.book_id)}/produce`, {
    method: "POST",
    body: JSON.stringify({
      generate_text: state.activeBook.generate_text !== false,
      generate_images: state.activeBook.image_mode || "auto",
      generate_audio: state.activeBook.generate_audio !== false,
      voice_name: state.activeBook.voice_name || "Kore",
      narration_style: state.activeBook.narration_style || "auto",
      detail_level: state.activeBook.detail_level || "standard",
      human_confirmed: false,
    }),
  });
  if (res.status === "confirmation_required") {
    const box = $("bpHitlBox");
    const cid = res.data.confirmation_id;
    box.classList.remove("hidden");
    box.innerHTML = `
      <div><strong>Human-in-the-Loop Confirmation:</strong> ${escapeHtml(res.message)}</div>
      <div class="actions">
        <button id="bpApproveBtn" class="btn primary small">Approve Production</button>
        <button id="bpRejectBtn" class="btn danger small">Reject</button>
      </div>`;
    $("bpApproveBtn").addEventListener("click", () => resolveHitl(cid, true, box));
    $("bpRejectBtn").addEventListener("click", () => resolveHitl(cid, false, box));
  }
  await loadObservability();
}

async function loadLibrary() {
  const data = await apiFetch("/api/books");
  const list = $("libraryList");
  const books = data.books || [];
  if (!books.length) {
    list.innerHTML = `<p class="hint">No books generated for ${escapeHtml(state.userId)} yet.</p>`;
    return;
  }
  list.innerHTML = books
    .map((b) => {
      const chapters = b.chapters || [];
      const readyCount = chapters.filter((c) => c.status === "READY").length;
      const pillCls = b.status === "COMPLETED" ? "ok" : b.status === "FAILED" ? "err" : b.status === "PRODUCING" ? "warn" : "";
      const chLabel = b.status === "PRODUCING"
        ? `${readyCount}/${chapters.length} chapters ready`
        : `${chapters.length} chapters`;
      return `<div class="item-box clickable lib-item" data-id="${escapeHtml(b.book_id)}">
        <div class="row-between">
          <strong>${escapeHtml(b.title)}</strong>
          <span class="status-pill ${pillCls}">${escapeHtml(b.status)}</span>
        </div>
        <div class="hint">${escapeHtml(b.doc_type)} · ${chLabel} ${
          b.playback_cursor ? `· Resume @ ${Math.round(b.playback_cursor.offset_sec || 0)}s` : ""
        }</div>
        ${b.manuscript_uri ? `<div class="hint">Artifact: <code>${escapeHtml(b.manuscript_uri)}</code></div>` : ""}
      </div>`;
    })
    .join("");
  list.querySelectorAll(".lib-item").forEach((el) => {
    el.addEventListener("click", () => openBookInPlayer(el.dataset.id));
  });
}

async function openBookInPlayer(bookId) {
  const data = await apiFetch(`/api/books/${encodeURIComponent(bookId)}`);
  state.playerBook = data.book;
  $("playerEmpty").classList.add("hidden");
  $("playerActive").classList.remove("hidden");
  $("playerBookTitle").textContent = data.book.title;
  updateExportButtons(data.book);

  const pills = $("playerChapterPills");
  pills.innerHTML = (data.book.chapters || [])
    .map(
      (ch, i) => `<button class="chapter-pill" data-idx="${i}">${String(ch.order).padStart(2, "0")}. ${escapeHtml(ch.title)}</button>`
    )
    .join("");
  pills.querySelectorAll(".chapter-pill").forEach((btn) => {
    btn.addEventListener("click", () => loadPlayerChapter(Number(btn.dataset.idx), 0, true));
  });

  let startIdx = 0;
  let offset = 0;
  if (data.playback_cursor) {
    const found = (data.book.chapters || []).findIndex((c) => c.chapter_id === data.playback_cursor.chapter_id);
    if (found >= 0) {
      startIdx = found;
      offset = data.playback_cursor.offset_sec || 0;
    }
    $("playbackSpeed").value = String(data.playback_cursor.playback_rate || 1);
  }
  if ((data.book.chapters || []).length > 0) {
    loadPlayerChapter(startIdx, offset, false);
  }
}

function updateExportButtons(book) {
  const chapters = (book && book.chapters) || [];
  const readyText = chapters.some((c) => Boolean(c.prose_uri || c.prose));
  const readyAudio = chapters.some((c) => Boolean(c.audio_uri));
  const isComplete = book && book.status === "COMPLETED";

  const pdfBtn = $("exportPdfBtn");
  const txtBtn = $("exportTxtBtn");
  const zipBtn = $("exportZipBtn");
  if (pdfBtn) {
    pdfBtn.disabled = !readyText;
    pdfBtn.title = readyText
      ? (isComplete ? "Download complete PDF" : "Download PDF (completed chapters so far)")
      : "Available once at least 1 chapter finishes drafting";
  }
  if (txtBtn) {
    txtBtn.disabled = !readyText;
    txtBtn.title = readyText
      ? (isComplete ? "Download complete TXT" : "Download TXT (completed chapters so far)")
      : "Available once at least 1 chapter finishes drafting";
  }
  if (zipBtn) {
    zipBtn.disabled = !readyAudio;
    zipBtn.title = readyAudio
      ? (isComplete ? "Download Audio (zip)" : "Download Audio (zip) (ready tracks so far)")
      : "Available once at least 1 audio track finishes generating";
  }
}

function downloadBookExport(fmt) {
  if (!state.playerBook) return;
  const btnMap = { pdf: "exportPdfBtn", txt: "exportTxtBtn", "audio.zip": "exportZipBtn" };
  const btn = $(btnMap[fmt]);
  if (btn && btn.disabled) return;
  const q = state.bootstrap?.app_env === "gcp" ? "" : `?user=${encodeURIComponent(state.userId)}`;
  const url = `/api/books/${encodeURIComponent(state.playerBook.book_id)}/export/${encodeURIComponent(fmt)}${q}`;
  window.location.href = url;
}

function loadPlayerChapter(idx, offsetSec, autoPlay) {
  const ch = state.playerBook?.chapters?.[idx];
  if (!ch) return;
  state.playerChapterIdx = idx;
  const metaParts = [`Chapter ${ch.order}: ${ch.title}`];
  if (ch.word_count) metaParts.push(`${Number(ch.word_count).toLocaleString()} words`);
  if (ch.section_count) metaParts.push(`${ch.section_count} sections`);
  if (ch.tts_chunk_count) metaParts.push(`${ch.tts_chunk_count} TTS chunks`);
  $("playerChapterLabel").textContent = metaParts.join(" · ");
  document.querySelectorAll(".chapter-pill").forEach((p, i) => p.classList.toggle("active", i === idx));

  const critic = ch.quality_critic;
  if (critic) {
    $("playerQualityPill").textContent = `Critic: ${critic.passed ? "PASS" : "WARN"} (${critic.score})`;
    $("playerQualityPill").className = `status-pill ${critic.passed ? "ok" : "warn"}`;
  } else {
    $("playerQualityPill").textContent = "Critic: Pending";
    $("playerQualityPill").className = "status-pill";
  }

  const imgWrap = $("playerImageWrap");
  if (ch.image_uri) {
    imgWrap.classList.remove("hidden");
    const q = state.bootstrap?.app_env === "gcp" ? "" : `?user=${encodeURIComponent(state.userId)}`;
    $("playerChapterImg").src = `/api/books/${encodeURIComponent(state.playerBook.book_id)}/chapters/${encodeURIComponent(ch.chapter_id)}/image${q}`;
  } else {
    imgWrap.classList.add("hidden");
  }

  const proseBox = $("playerProseBox");
  proseBox.classList.add("md-body");
  proseBox.innerHTML = renderMarkdown(ch.prose || ch.summary || "Not drafted yet — approve production to generate prose and audio.");

  stopBrowserSpeech();
  const audio = $("mainAudioEl");
  const previewBar = $("audioPreviewNotice");
  const isRealAudio = ch.audio_mode === "vertex_tts" || ch.audio_mode === "cloud_tts";
  if (ch.audio_uri && isRealAudio) {
    previewBar.classList.add("hidden");
    audio.classList.remove("hidden");
    const aq = state.bootstrap?.app_env === "gcp" ? "" : `?user=${encodeURIComponent(state.userId)}`;
    audio.src = `/api/books/${encodeURIComponent(state.playerBook.book_id)}/chapters/${encodeURIComponent(ch.chapter_id)}/audio${aq}`;
    audio.onloadedmetadata = () => {
      if (offsetSec > 0 && offsetSec < audio.duration) audio.currentTime = offsetSec;
      audio.playbackRate = parseFloat($("playbackSpeed").value) || 1.0;
      if (autoPlay) audio.play().catch(() => {});
    };
  } else if (ch.spoken_script || ch.prose) {
    audio.pause();
    audio.removeAttribute("src");
    audio.classList.add("hidden");
    previewBar.classList.remove("hidden");
  } else {
    previewBar.classList.add("hidden");
    audio.classList.remove("hidden");
    audio.removeAttribute("src");
    audio.load();
  }
}

function stopBrowserSpeech() {
  if ("speechSynthesis" in window) {
    window.speechSynthesis.cancel();
  }
}

function playBrowserSpeech() {
  const ch = state.playerBook?.chapters?.[state.playerChapterIdx];
  if (!ch) return;
  if (!("speechSynthesis" in window)) {
    alert("Browser speech synthesis is unavailable in this browser. Connect GCP credentials above for Vertex AI TTS audio.");
    return;
  }
  stopBrowserSpeech();
  const text = ch.spoken_script || ch.prose || ch.summary || "";
  const utter = new SpeechSynthesisUtterance(text);
  utter.rate = parseFloat($("playbackSpeed").value) || 1.0;
  window.speechSynthesis.speak(utter);
  $("resumeBadge").textContent = `Reading Ch ${ch.order} (${utter.rate}x)`;
}

async function savePlaybackCursor(immediate) {
  if (!state.playerBook) return;
  const ch = state.playerBook.chapters?.[state.playerChapterIdx];
  if (!ch) return;
  state.lastSavedAt = Date.now();
  const audio = $("mainAudioEl");
  await apiFetch(`/api/books/${encodeURIComponent(state.playerBook.book_id)}/playback`, {
    method: "PUT",
    body: JSON.stringify({
      chapter_id: ch.chapter_id,
      offset_sec: audio.currentTime || 0,
      playback_rate: parseFloat($("playbackSpeed").value) || 1.0,
    }),
  }).catch(() => {});
  if (immediate) $("resumeBadge").textContent = `Saved @ ${Math.round(audio.currentTime || 0)}s`;
}

// --- OBSERVABILITY TAB ---

async function loadObservability() {
  const qs = new URLSearchParams();
  if ($("logSeverityFilter").value) qs.set("severity", $("logSeverityFilter").value);
  if ($("logEventFilter").value) qs.set("event_type", $("logEventFilter").value);
  if (state.traceFilter) qs.set("trace_id", state.traceFilter);

  const data = await apiFetch(`/api/observability?${qs.toString()}`);
  const m = data.metrics || {};

  const openAlerts = m.open_alert_count || 0;
  $("alertCounterPill").textContent = `${openAlerts} Open Alert${openAlerts === 1 ? "" : "s"}`;
  $("alertCounterPill").className = `status-pill ${openAlerts > 0 ? "err" : "ok"}`;

  const tiles = [
    ["Chat Turns", m.total_requests || 0],
    ["Tool Calls", m.tool_invocations || 0],
    ["Tool Error Rate", `${Math.round((m.tool_error_rate || 0) * 100)}%`],
    ["P95 Latency", `${m.p95_latency_ms || 0} ms`],
    ["Guardrail Blocks", m.guardrail_blocks || 0],
    ["PII Redactions", m.pii_redactions || 0],
    ["HITL Pauses", m.hitl_pauses || 0],
    ["Memory Consolidations", m.memory_consolidations || 0],
    ["History Compactions", m.compactions_run || 0],
    ["Open Alerts", openAlerts],
  ];
  $("metricsGrid").innerHTML = tiles
    .map(([k, v]) => `<div class="metric-tile"><div class="metric-label">${escapeHtml(k)}</div><div class="metric-val">${escapeHtml(v)}</div></div>`)
    .join("");

  const alerts = data.alerts || [];
  $("alertsList").innerHTML = alerts.length
    ? alerts
        .map(
          (a) => `<div class="item-box">
            <div class="row-between">
              <strong>${escapeHtml(a.title)}</strong>
              <span class="status-pill ${a.status === "OPEN" ? (a.severity === "CRITICAL" ? "err" : "warn") : "ok"}">${escapeHtml(a.severity)} · ${escapeHtml(a.status)}</span>
            </div>
            <div class="hint">${escapeHtml(a.summary)}</div>
            <div class="row-between">
              <span class="hint">${escapeHtml(a.created_at)}</span>
              ${
                a.status === "OPEN"
                  ? `<button type="button" class="btn small secondary ack-alert-btn" data-id="${escapeHtml(a.alert_id)}">Acknowledge</button>`
                  : ""
              }
            </div>
          </div>`
        )
        .join("")
    : `<p class="hint">No operational alerts fired. Use the Drill buttons above to verify live alerting.</p>`;

  $("alertsList").querySelectorAll(".ack-alert-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await apiFetch(`/api/observability/alerts/${encodeURIComponent(btn.dataset.id)}/ack`, { method: "POST" });
      await loadObservability();
    });
  });

  $("alertRulesList").innerHTML = (data.alert_rules || [])
    .map(
      (r) => `<div class="item-box">
        <div class="row-between"><strong>${escapeHtml(r.rule_id)}</strong><span class="status-pill ${r.severity === "CRITICAL" ? "err" : "warn"}">${escapeHtml(r.severity)}</span></div>
        <div class="hint">${escapeHtml(r.condition)}</div>
        <div class="hint">GCP Metric: <code>${escapeHtml(r.cloud_monitoring_metric)}</code></div>
      </div>`
    )
    .join("");

  const traces = data.traces || [];
  $("tracesList").innerHTML = traces.length
    ? traces
        .map((t) => {
          const maxMs = Math.max(1, t.total_duration_ms || 1);
          const spansHtml = (t.spans || [])
            .map((sp) => {
              const pct = Math.max(4, Math.min(100, Math.round(((sp.duration_ms || 0.2) / maxMs) * 100)));
              return `<div class="span-row">
                <div><code>${escapeHtml(sp.name)}</code></div>
                <div class="span-bar-track"><div class="span-bar-fill ${sp.status === "ERROR" ? "err" : ""}" style="width:${pct}%"></div></div>
                <div>${sp.duration_ms} ms</div>
              </div>`;
            })
            .join("");
          return `<div class="trace-card">
            <div class="row-between">
              <strong>${escapeHtml(t.root_name)}</strong>
              <div>
                <span class="status-pill ${t.status === "ERROR" ? "err" : "ok"}">${t.span_count} spans · ${t.total_duration_ms} ms</span>
                <button type="button" class="btn small secondary filter-trace-btn" data-trace="${escapeHtml(t.trace_id)}">Filter Logs</button>
              </div>
            </div>
            <div class="hint">trace_id: <code>${escapeHtml(t.trace_id)}</code></div>
            ${spansHtml}
          </div>`;
        })
        .join("")
    : `<p class="hint">No traces captured yet.</p>`;

  $("tracesList").querySelectorAll(".filter-trace-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.traceFilter = btn.dataset.trace;
      $("clearTraceFilterBtn").classList.remove("hidden");
      loadObservability();
    });
  });

  const logs = data.logs || [];
  $("logsTableWrap").innerHTML = logs.length
    ? logs
        .map(
          (l) => `<div class="log-entry ${escapeHtml(l.severity)}">[${escapeHtml(l.timestamp)}] ${escapeHtml(l.severity)} · <strong>${escapeHtml(l.event_type)}</strong> ${
            l.agent_name ? `· agent=${escapeHtml(l.agent_name)}` : ""
          } ${l.tool_name ? `· tool=${escapeHtml(l.tool_name)}` : ""} ${
            l.trace_id ? `· trace=${escapeHtml(l.trace_id.slice(0, 10))}` : ""
          }<br/>${escapeHtml(l.message)} ${
            Object.keys(l.metadata || {}).length ? `<br/><span style="opacity:.8">${escapeHtml(JSON.stringify(l.metadata))}</span>` : ""
          }</div>`
        )
        .join("")
    : `<p class="hint">No matching log records.</p>`;
}

function jumpToTrace(traceId) {
  state.traceFilter = traceId;
  $("clearTraceFilterBtn").classList.remove("hidden");
  switchTab("observability");
  loadObservability();
}

function switchTab(tabName) {
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
}

function setupHandlers() {
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      switchTab(btn.dataset.tab);
      if (btn.dataset.tab === "library") loadLibrary();
      if (btn.dataset.tab === "observability") loadObservability();
    });
  });

  $("connectGcpBtn").addEventListener("click", async () => {
    state.gcpProjectId = $("gcpProjectInput").value.trim();
    state.gcpAccessToken = $("gcpTokenInput").value.trim();
    await bootstrap();
  });

  $("speechPlayBtn").addEventListener("click", playBrowserSpeech);
  $("speechStopBtn").addEventListener("click", () => {
    stopBrowserSpeech();
    $("resumeBadge").textContent = "Stopped";
  });
  $("exportPdfBtn").addEventListener("click", () => downloadBookExport("pdf"));
  $("exportTxtBtn").addEventListener("click", () => downloadBookExport("txt"));
  $("exportZipBtn").addEventListener("click", () => downloadBookExport("audio.zip"));

  $("userSelect").addEventListener("change", async () => {
    state.userId = $("userSelect").value;
    state.activeBook = null;
    state.playerBook = null;
    $("playerActive").classList.add("hidden");
    $("playerEmpty").classList.remove("hidden");
    await bootstrap();
  });

  $("newSessionBtn").addEventListener("click", async () => {
    state.sessionId = `session-${state.userId}-${Date.now()}`;
    await loadChatSession(state.bootstrap?.greeting || "New session started.");
  });

  $("chatForm").addEventListener("submit", (e) => {
    e.preventDefault();
    sendChat($("chatInput").value);
  });

  document.querySelectorAll(".chip").forEach((chip) => {
    chip.addEventListener("click", () => sendChat(chip.dataset.prompt));
  });

  $("refreshMemoryBtn").addEventListener("click", async () => {
    const info = await apiFetch("/api/bootstrap");
    renderMemorySidebar(info.resume);
  });

  $("createDirectBtn").addEventListener("click", createBookDirect);
  $("requestProduceBtn").addEventListener("click", requestProduceDirect);
  $("refreshLibraryBtn").addEventListener("click", loadLibrary);

  $("playbackSpeed").addEventListener("change", () => {
    $("mainAudioEl").playbackRate = parseFloat($("playbackSpeed").value) || 1.0;
    savePlaybackCursor(true);
  });
  const audio = $("mainAudioEl");
  audio.addEventListener("timeupdate", () => {
    if (Date.now() - state.lastSavedAt > 8000) savePlaybackCursor(false);
  });
  audio.addEventListener("pause", () => savePlaybackCursor(true));

  $("refreshObsBtn").addEventListener("click", loadObservability);
  $("logSeverityFilter").addEventListener("change", loadObservability);
  $("logEventFilter").addEventListener("change", loadObservability);
  $("clearTraceFilterBtn").addEventListener("click", () => {
    state.traceFilter = "";
    $("clearTraceFilterBtn").classList.add("hidden");
    loadObservability();
  });

  $("drillPiiBtn").addEventListener("click", async () => {
    await apiFetch("/api/observability/drill", { method: "POST", body: JSON.stringify({ kind: "pii" }) });
    await loadObservability();
  });
  $("drillGuardrailBtn").addEventListener("click", async () => {
    await apiFetch("/api/observability/drill", { method: "POST", body: JSON.stringify({ kind: "guardrail" }) });
    await loadObservability();
  });
  $("drillLatencyBtn").addEventListener("click", async () => {
    await apiFetch("/api/observability/drill", { method: "POST", body: JSON.stringify({ kind: "latency" }) });
    await loadObservability();
  });
}

setupHandlers();
bootstrap();
