(() => {
  "use strict";

  const cfg = window.TODOS_A_MD_CONFIG || { apiBase: "", getClientApiKey: () => "" };

  function apiUrl(path) {
    return `${cfg.apiBase}${path}`;
  }

  function apiUrlWithKey(path) {
    const base = apiUrl(path);
    const key = cfg.getClientApiKey ? cfg.getClientApiKey() : "";
    if (!key) return base;
    const sep = base.includes("?") ? "&" : "?";
    return `${base}${sep}api_key=${encodeURIComponent(key)}`;
  }

  const state = {
    selectedFile: null,
    jobs: [],
    providers: [],
    clientKeys: [],
    activeJobId: null,
    activeJob: null,
    pagesByNum: new Map(), // Strictly indexed by page_number 1..N
    selectedPageNum: 1,
    activeTab: "rendered",
    eventSource: null,
  };

  // DOM helpers
  const $ = (id) => document.getElementById(id);

  const PRESETS = {
    gemini: {
      name: "Gemini Vision",
      kind: "gemini",
      model: "gemini-2.5-flash",
      base_url: "",
      max_concurrency: 2,
      rpm_limit: 60,
      priority: 10,
    },
    openai: {
      name: "OpenAI Vision",
      kind: "openai_compatible",
      model: "gpt-4o-mini",
      base_url: "https://api.openai.com/v1",
      max_concurrency: 2,
      rpm_limit: 60,
      priority: 20,
    },
    openrouter: {
      name: "OpenRouter Vision",
      kind: "openai_compatible",
      model: "google/gemini-2.5-flash",
      base_url: "https://openrouter.ai/api/v1",
      max_concurrency: 2,
      rpm_limit: 60,
      priority: 25,
    },
    groq: {
      name: "Groq Vision",
      kind: "openai_compatible",
      model: "meta-llama/llama-4-scout-17b-16e-instruct",
      base_url: "https://api.groq.com/openai/v1",
      max_concurrency: 2,
      rpm_limit: 30,
      priority: 30,
    },
    anthropic: {
      name: "Anthropic Claude",
      kind: "anthropic",
      model: "claude-3-5-sonnet-latest",
      base_url: "https://api.anthropic.com",
      max_concurrency: 2,
      rpm_limit: 50,
      priority: 20,
    },
    ollama: {
      name: "Ollama Local",
      kind: "openai_compatible",
      model: "qwen2.5vl:7b",
      base_url: "http://localhost:11434/v1",
      max_concurrency: 1,
      rpm_limit: 0,
      priority: 40,
    },
    mock: {
      name: "Mock Vision AI (Local)",
      kind: "mock",
      model: "mock-vision-plantuml-v1",
      base_url: "",
      max_concurrency: 3,
      rpm_limit: 0,
      priority: 99,
    },
  };

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function hexEncodeUtf8(text) {
    const bytes = new TextEncoder().encode(text);
    let hex = "";
    for (const b of bytes) {
      hex += b.toString(16).padStart(2, "0");
    }
    return "~h" + hex;
  }

  // Safe, dependency-free Markdown renderer with dedicated PlantUML & ASCII blocks
  function renderMarkdownToHtml(mdText) {
    if (!mdText || !mdText.trim()) return "";

    const codeBlocks = [];
    let text = mdText.replace(/```([a-zA-Z0-9_-]*)\r?\n([\s\S]*?)```/g, (_, langRaw, body) => {
      const lang = (langRaw || "text").toLowerCase();
      const idx = codeBlocks.length;
      codeBlocks.push({ lang, body: body.replace(/\n$/, "") });
      return `@@CODEBLOCK_${idx}@@`;
    });

    const lines = text.split(/\r?\n/);
    const out = [];
    let inList = false;
    let inTable = false;

    const closeOpen = () => {
      if (inList) {
        out.push("</ul>");
        inList = false;
      }
      if (inTable) {
        out.push("</tbody></table>");
        inTable = false;
      }
    };

    const inlineFormat = (s) => {
      let escaped = escapeHtml(s);
      escaped = escaped.replace(/`([^`]+)`/g, "<code>$1</code>");
      escaped = escaped.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
      escaped = escaped.replace(/\*([^*]+)\*/g, "<em>$1</em>");
      return escaped;
    };

    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      const trimmed = line.trim();

      if (!trimmed) {
        closeOpen();
        continue;
      }

      if (/^<!--\s*page:\d+\s*-->$/.test(trimmed)) {
        continue;
      }

      const cbMatch = trimmed.match(/^@@CODEBLOCK_(\d+)@@$/);
      if (cbMatch) {
        closeOpen();
        const block = codeBlocks[Number(cbMatch[1])];
        const isPlantUml = block.lang === "plantuml" || block.body.includes("@startuml");
        const isAscii = block.lang === "text" || block.lang === "ascii";
        const label = isPlantUml ? "PLANTUML" : isAscii ? "ARTE ASCII / TEXTO" : block.lang.toUpperCase();
        const extraClass = isAscii ? "ascii-pre" : "";
        const previewBtn = isPlantUml
          ? `<button class="btn btn-secondary btn-sm plantuml-render-btn" data-puml="${escapeHtml(block.body)}">Renderizar SVG PlantUML</button>`
          : "";
        out.push(
          `<div class="code-block-wrap">
            <div class="code-block-header">
              <span>${escapeHtml(label)}</span>
              <div>${previewBtn}</div>
            </div>
            <pre class="${extraClass}"><code>${escapeHtml(block.body)}</code></pre>
            <div class="plantuml-preview hidden"></div>
          </div>`
        );
        continue;
      }

      // Headings
      const hMatch = trimmed.match(/^(#{1,6})\s+(.*)$/);
      if (hMatch) {
        closeOpen();
        const level = hMatch[1].length;
        out.push(`<h${level}>${inlineFormat(hMatch[2])}</h${level}>`);
        continue;
      }

      // Horizontal rule
      if (/^---+$/.test(trimmed)) {
        closeOpen();
        out.push("<hr />");
        continue;
      }

      // Blockquote
      if (trimmed.startsWith(">")) {
        closeOpen();
        out.push(`<blockquote>${inlineFormat(trimmed.replace(/^>\s?/, ""))}</blockquote>`);
        continue;
      }

      // Markdown tables
      if (trimmed.startsWith("|") && trimmed.endsWith("|")) {
        const nextLine = (lines[i + 1] || "").trim();
        const cells = trimmed.slice(1, -1).split("|").map((c) => c.trim());
        if (!inTable && /^\|[\s:-]+\|/.test(nextLine)) {
          closeOpen();
          out.push("<table><thead><tr>" + cells.map((c) => `<th>${inlineFormat(c)}</th>`).join("") + "</tr></thead><tbody>");
          inTable = true;
          i++; // skip separator line
          continue;
        }
        if (inTable) {
          out.push("<tr>" + cells.map((c) => `<td>${inlineFormat(c)}</td>`).join("") + "</tr>");
          continue;
        }
      }

      // Unordered/ordered lists
      const liMatch = trimmed.match(/^(?:[-*+]|\d+\.)\s+(.*)$/);
      if (liMatch) {
        if (inTable) {
          out.push("</tbody></table>");
          inTable = false;
        }
        if (!inList) {
          out.push("<ul>");
          inList = true;
        }
        out.push(`<li>${inlineFormat(liMatch[1])}</li>`);
        continue;
      }

      closeOpen();
      out.push(`<p>${inlineFormat(trimmed)}</p>`);
    }

    closeOpen();
    return out.join("\n");
  }

  // Assemble ordered Markdown client-side directly from indexed Map(1..N)
  function buildOrderedMarkdown(includePlaceholders) {
    if (!state.activeJob) return "";
    const total = state.activeJob.total_pages;
    const chunks = [];
    for (let num = 1; num <= total; num++) {
      const p = state.pagesByNum.get(num);
      if (p && p.status === "done" && p.markdown_content && p.markdown_content.trim()) {
        chunks.push(`<!-- page:${num} -->\n\n${p.markdown_content.trim()}`);
      } else if (includePlaceholders) {
        const status = p ? p.status : "pending";
        if (status === "error") {
          chunks.push(`<!-- page:${num} -->\n\n> **Error en página ${num}/${total}:** ${p.error_message || ""}`);
        } else {
          chunks.push(`<!-- page:${num} -->\n\n> *Procesando página ${num}/${total} (${status})...*`);
        }
      }
    }
    return chunks.length ? chunks.join("\n\n---\n\n") + "\n" : "";
  }

  // API helpers
  async function apiJson(path, options = {}) {
    const headers = new Headers(options.headers || {});
    const clientKey = cfg.getClientApiKey ? cfg.getClientApiKey() : "";
    if (clientKey && !headers.has("X-API-Key")) {
      headers.set("X-API-Key", clientKey);
    }
    const res = await fetch(apiUrl(path), { ...options, headers });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const body = await res.json();
        detail = body.detail || detail;
      } catch (_) {}
      throw new Error(detail);
    }
    return res.json();
  }

  async function loadClientKeys() {
    state.clientKeys = await apiJson("/api/client-keys");
    renderClientKeysList();
  }

  function renderClientKeysList() {
    const container = $("clientKeysList");
    if (!container) return;
    if (!state.clientKeys.length) {
      container.innerHTML = `<div class="empty-hint">No hay Client API Keys generadas aún.</div>`;
      return;
    }
    container.innerHTML = state.clientKeys
      .map(
        (k) => `
        <div class="provider-card ${k.active ? "" : "disabled"}">
          <div>
            <div class="provider-title">${escapeHtml(k.label)} <span class="badge badge-neutral">${k.active ? "Activa" : "Revocada"}</span></div>
            <div class="provider-sub">Prefijo: <code>${escapeHtml(k.key_prefix)}</code> · Creada: ${escapeHtml(k.created_at.slice(0, 19).replace("T", " "))}</div>
          </div>
          <div class="provider-actions">
            ${k.active ? `<button class="btn btn-danger btn-sm" data-revoke-key="${k.id}">Revocar</button>` : ""}
          </div>
        </div>
      `
      )
      .join("");
  }

  async function loadProviders() {
    state.providers = await apiJson("/api/providers");
    renderPoolBadge();
    renderProvidersList();
  }

  function renderPoolBadge() {
    const enabled = state.providers.filter((p) => p.enabled);
    const capacity = enabled.reduce((acc, p) => acc + p.max_concurrency, 0);
    const badge = $("poolBadge");
    if (enabled.length === 0) {
      badge.className = "badge badge-warn";
      badge.textContent = "Sin IAs activas — Configura una API key";
    } else {
      badge.className = "badge badge-ok";
      badge.textContent = `${enabled.length} IA(s) activa(s) · ${capacity} workers paralelos`;
    }
  }

  function renderProvidersList() {
    const container = $("providersList");
    if (!state.providers.length) {
      container.innerHTML = `<div class="empty-hint">No hay proveedores configurados.</div>`;
      return;
    }

    container.innerHTML = state.providers
      .map((p) => {
        const keyInfo = p.kind === "mock" ? "Sin API key (demo local)" : p.has_api_key ? `Key: ${escapeHtml(p.api_key_masked)}` : "Sin API key";
        const cd = p.cooldown_remaining_s > 0 ? ` · Cooldown ${p.cooldown_remaining_s}s` : "";
        return `
          <div class="provider-card ${p.enabled ? "" : "disabled"}">
            <div>
              <div class="provider-title">${escapeHtml(p.name)} <span class="badge badge-neutral">${escapeHtml(p.kind)}</span></div>
              <div class="provider-sub">
                Modelo: <strong>${escapeHtml(p.model)}</strong> · ${keyInfo} · Concurrencia: ${p.max_concurrency} · RPM: ${p.rpm_limit || "∞"} · Activas: ${p.in_flight} · Req: ${p.total_requests} · Err: ${p.total_errors}${cd}
              </div>
            </div>
            <div class="provider-actions">
              <button class="btn btn-secondary btn-sm" data-action="toggle" data-id="${p.id}">${p.enabled ? "Desactivar" : "Activar"}</button>
              <button class="btn btn-secondary btn-sm" data-action="edit" data-id="${p.id}">Editar</button>
              <button class="btn btn-danger btn-sm" data-action="delete" data-id="${p.id}">Eliminar</button>
            </div>
          </div>
        `;
      })
      .join("");
  }

  async function loadJobs() {
    state.jobs = await apiJson("/api/jobs");
    renderJobsList();
  }

  function renderJobsList() {
    const list = $("jobsList");
    if (!state.jobs.length) {
      list.innerHTML = `<div class="empty-hint">Todavía no hay trabajos procesados.</div>`;
      return;
    }
    list.innerHTML = state.jobs
      .map((j) => {
        const active = j.id === state.activeJobId ? "active" : "";
        return `
          <div class="job-item ${active}" data-job-id="${j.id}">
            <div class="job-item-title" title="${escapeHtml(j.original_filename)}">${escapeHtml(j.original_filename)}</div>
            <div class="job-item-meta">
              <span>${j.completed_pages}/${j.total_pages} págs</span>
              <span>${escapeHtml(j.status)}</span>
            </div>
          </div>
        `;
      })
      .join("");
  }

  async function selectJob(jobId) {
    closeEventSource();
    state.activeJobId = jobId;
    const detail = await apiJson(`/api/jobs/${jobId}`);
    state.activeJob = detail.job;
    state.pagesByNum.clear();
    for (const page of detail.pages) {
      state.pagesByNum.set(page.page_number, page);
    }
    state.selectedPageNum = 1;

    $("emptyWorkspace").classList.add("hidden");
    $("jobWorkspace").classList.remove("hidden");

    renderJobsList();
    renderActiveJob();

    if (detail.job.status === "queued" || detail.job.status === "running") {
      connectSSE(jobId);
    }
  }

  function closeEventSource() {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
    $("liveIndicator").classList.add("hidden");
  }

  function connectSSE(jobId) {
    closeEventSource();
    const es = new EventSource(apiUrlWithKey(`/api/jobs/${jobId}/events`));
    state.eventSource = es;
    $("liveIndicator").classList.remove("hidden");

    const handlePageEvent = (evt) => {
      const data = JSON.parse(evt.data);
      if (data.page) {
        state.pagesByNum.set(data.page.page_number, data.page);
      }
      if (data.job) {
        state.activeJob = data.job;
      }
      renderActiveJob();
    };

    const handleJobEvent = (evt) => {
      const data = JSON.parse(evt.data);
      if (data.job) {
        state.activeJob = data.job;
      }
      renderActiveJob();
      loadJobs();
      loadProviders();
      if (
        state.activeJob &&
        ["completed", "completed_with_errors", "failed", "cancelled"].includes(state.activeJob.status)
      ) {
        closeEventSource();
      }
    };

    es.addEventListener("page_rendered", handlePageEvent);
    es.addEventListener("page_processing", handlePageEvent);
    es.addEventListener("page_completed", handlePageEvent);
    es.addEventListener("page_error", handlePageEvent);
    es.addEventListener("job_started", handleJobEvent);
    es.addEventListener("job_completed", handleJobEvent);
    es.addEventListener("job_cancelled", handleJobEvent);
    es.addEventListener("job_failed", handleJobEvent);
    es.addEventListener("job_updated", handleJobEvent);

    es.onerror = () => {
      // Browser auto-reconnects SSE while job is running
    };
  }

  function renderActiveJob() {
    const job = state.activeJob;
    if (!job) return;

    $("jobTitle").textContent = `${job.original_filename}  →  ${job.output_filename}`;
    const modeLabel = job.execution_mode === "specialist_3ai" ? "Pipeline 3 IAs/página" : "Pool Paralelo";
    $("jobMeta").textContent = `Estado: ${job.status} · Modo: ${modeLabel} · ${job.dpi} DPI · Renderizadas: ${job.rendered_pages}/${job.total_pages} · Errores: ${job.failed_pages}`;

    const pct = job.total_pages > 0 ? Math.round((job.completed_pages / job.total_pages) * 100) : 0;
    $("progressFill").style.width = `${pct}%`;
    $("progressText").textContent = `${job.completed_pages} / ${job.total_pages} páginas listas (${pct}%)`;

    $("downloadMdBtn").href = apiUrlWithKey(`/api/jobs/${job.id}/markdown?download=true`);
    $("downloadMdBtn").setAttribute("download", job.output_filename);

    const isRunning = job.status === "queued" || job.status === "running";
    $("cancelJobBtn").classList.toggle("hidden", !isRunning);

    renderPageSlots();
    renderCurrentTab();
  }

  function renderPageSlots() {
    const job = state.activeJob;
    const container = $("pageSlots");
    const pills = [];
    for (let num = 1; num <= job.total_pages; num++) {
      const p = state.pagesByNum.get(num);
      const st = p ? p.status : "pending";
      const sel = num === state.selectedPageNum ? "selected" : "";
      const title = p && p.provider_name ? `Página ${num} (${st} · ${p.provider_name})` : `Página ${num} (${st})`;
      pills.push(
        `<button class="slot-pill status-${st} ${sel}" data-page="${num}" title="${escapeHtml(title)}">${num}</button>`
      );
    }
    container.innerHTML = pills.join("");
  }

  function renderCurrentTab() {
    const includePlaceholders = $("showPlaceholdersChk").checked;
    if (state.activeTab === "rendered") {
      renderOrderedVisualView(includePlaceholders);
    } else if (state.activeTab === "raw") {
      $("rawMarkdownPre").textContent = buildOrderedMarkdown(includePlaceholders) || "Aún no hay páginas procesadas...";
    } else if (state.activeTab === "compare") {
      renderCompareView();
    }
  }

  function renderOrderedVisualView(includePlaceholders) {
    const job = state.activeJob;
    const container = $("tabRendered");
    const blocks = [];

    for (let num = 1; num <= job.total_pages; num++) {
      const p = state.pagesByNum.get(num);
      const st = p ? p.status : "pending";
      if (st === "done" && p.markdown_content) {
        const meta = [
          p.provider_name ? `IA: ${escapeHtml(p.provider_name)}` : "",
          p.duration_ms != null ? `${(p.duration_ms / 1000).toFixed(1)}s` : "",
        ]
          .filter(Boolean)
          .join(" · ");
        blocks.push(`
          <article class="page-section" id="md-page-${num}">
            <div class="page-section-header">
              <strong>Página ${num} de ${job.total_pages}</strong>
              <span>${meta}</span>
            </div>
            ${renderMarkdownToHtml(p.markdown_content)}
          </article>
        `);
      } else if (includePlaceholders) {
        const msg =
          st === "error"
            ? `<span style="color:#fca5a5">Error: ${escapeHtml(p.error_message || "fallo de IA")}</span>`
            : `<span class="muted">Esperando resultado (${escapeHtml(st)})... Las demás páginas siguen avanzando en paralelo.</span>`;
        blocks.push(`
          <article class="page-section" id="md-page-${num}">
            <div class="page-section-header">
              <strong>Página ${num} de ${job.total_pages}</strong>
              <span>${escapeHtml(st)}</span>
            </div>
            <p>${msg}</p>
          </article>
        `);
      }
    }

    container.innerHTML = blocks.length
      ? blocks.join("")
      : `<div class="empty-hint">Procesando las primeras páginas... aparecerán aquí en orden exacto (1..${job.total_pages}).</div>`;
  }

  function renderCompareView() {
    const job = state.activeJob;
    if (!job) return;
    const num = Math.max(1, Math.min(job.total_pages, state.selectedPageNum));
    state.selectedPageNum = num;
    const p = state.pagesByNum.get(num);

    $("comparePageTitle").textContent = `Página ${num} de ${job.total_pages}`;
    const meta = p
      ? ` · Estado: ${p.status}${p.provider_name ? ` · ${p.provider_name}` : ""}${p.duration_ms != null ? ` · ${(p.duration_ms / 1000).toFixed(1)}s` : ""}`
      : "";
    $("comparePageMeta").textContent = meta;

    $("prevPageBtn").disabled = num <= 1;
    $("nextPageBtn").disabled = num >= job.total_pages;
    $("downloadPageMdBtn").href = apiUrlWithKey(`/api/jobs/${job.id}/pages/${num}/markdown?download=true`);
    $("downloadPageMdBtn").setAttribute("download", `page_${String(num).padStart(4, "0")}.md`);

    const img = $("compareImage");
    const emptyImg = $("compareImageEmpty");
    if (p && p.image_path) {
      img.src = apiUrlWithKey(`/api/jobs/${job.id}/pages/${num}/image?t=${encodeURIComponent(p.updated_at || "")}`);
      img.classList.remove("hidden");
      emptyImg.classList.add("hidden");
    } else {
      img.classList.add("hidden");
      emptyImg.classList.remove("hidden");
    }

    const mdContainer = $("compareMarkdown");
    if (p && p.status === "done" && p.markdown_content) {
      mdContainer.innerHTML = renderMarkdownToHtml(p.markdown_content);
    } else if (p && p.status === "error") {
      mdContainer.innerHTML = `<div class="inline-error">${escapeHtml(p.error_message || "Error")}</div>`;
    } else {
      mdContainer.innerHTML = `<div class="empty-hint">Estado actual: ${escapeHtml(p ? p.status : "pending")}...</div>`;
    }
  }

  // Event bindings
  function bindEvents() {
    const dropzone = $("dropzone");
    const fileInput = $("fileInput");

    const setFile = (file) => {
      state.selectedFile = file;
      $("uploadError").classList.add("hidden");
      if (file) {
        const mb = (file.size / (1024 * 1024)).toFixed(2);
        $("dropzoneLabel").innerHTML = `<strong>${escapeHtml(file.name)}</strong><br /><span>${mb} MB · Listo para procesar</span>`;
        $("startJobBtn").disabled = false;
      }
    };

    dropzone.addEventListener("click", () => fileInput.click());
    fileInput.addEventListener("change", (e) => {
      if (e.target.files && e.target.files[0]) setFile(e.target.files[0]);
    });

    dropzone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.classList.add("dragover");
    });
    dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");
      if (e.dataTransfer.files && e.dataTransfer.files[0]) setFile(e.dataTransfer.files[0]);
    });

    $("startJobBtn").addEventListener("click", async () => {
      if (!state.selectedFile) return;
      const errBox = $("uploadError");
      errBox.classList.add("hidden");
      $("startJobBtn").disabled = true;
      $("startJobBtn").textContent = "Subiendo e iniciando...";

      try {
        const fd = new FormData();
        fd.append("file", state.selectedFile);
        fd.append("execution_mode", $("executionMode").value);
        fd.append("dpi", $("dpiSelect").value);

        const job = await apiJson("/api/jobs", { method: "POST", body: fd });
        await loadJobs();
        await selectJob(job.id);
      } catch (err) {
        errBox.textContent = err.message;
        errBox.classList.remove("hidden");
      } finally {
        $("startJobBtn").disabled = false;
        $("startJobBtn").textContent = "Procesar documento";
      }
    });

    $("refreshJobsBtn").addEventListener("click", loadJobs);

    $("jobsList").addEventListener("click", (e) => {
      const item = e.target.closest(".job-item");
      if (item) selectJob(item.dataset.jobId);
    });

    // Tabs
    document.querySelectorAll(".tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.activeTab = btn.dataset.tab;
        $("tabRendered").classList.toggle("hidden", state.activeTab !== "rendered");
        $("tabRaw").classList.toggle("hidden", state.activeTab !== "raw");
        $("tabCompare").classList.toggle("hidden", state.activeTab !== "compare");
        renderCurrentTab();
      });
    });

    $("showPlaceholdersChk").addEventListener("change", renderCurrentTab);

    // Page slots click
    $("pageSlots").addEventListener("click", (e) => {
      const pill = e.target.closest(".slot-pill");
      if (!pill) return;
      const pageNum = Number(pill.dataset.page);
      state.selectedPageNum = pageNum;
      renderPageSlots();

      if (state.activeTab === "rendered") {
        const anchor = document.getElementById(`md-page-${pageNum}`);
        if (anchor) anchor.scrollIntoView({ behavior: "smooth", block: "start" });
      } else if (state.activeTab === "compare") {
        renderCompareView();
      }
    });

    // Copy Markdown
    $("copyMdBtn").addEventListener("click", async () => {
      const md = buildOrderedMarkdown(false);
      await navigator.clipboard.writeText(md);
      const btn = $("copyMdBtn");
      const prev = btn.textContent;
      btn.textContent = "¡Copiado!";
      setTimeout(() => (btn.textContent = prev), 1400);
    });

    // Cancel job
    $("cancelJobBtn").addEventListener("click", async () => {
      if (!state.activeJobId) return;
      await apiJson(`/api/jobs/${state.activeJobId}/cancel`, { method: "POST" });
      await selectJob(state.activeJobId);
    });

    // Compare controls
    $("prevPageBtn").addEventListener("click", () => {
      if (state.selectedPageNum > 1) {
        state.selectedPageNum--;
        renderPageSlots();
        renderCompareView();
      }
    });
    $("nextPageBtn").addEventListener("click", () => {
      if (state.activeJob && state.selectedPageNum < state.activeJob.total_pages) {
        state.selectedPageNum++;
        renderPageSlots();
        renderCompareView();
      }
    });
    $("retryPageBtn").addEventListener("click", async () => {
      if (!state.activeJobId) return;
      await apiJson(`/api/jobs/${state.activeJobId}/pages/${state.selectedPageNum}/retry`, {
        method: "POST",
      });
      connectSSE(state.activeJobId);
    });

    // PlantUML on-demand SVG preview button inside rendered Markdown
    document.body.addEventListener("click", (e) => {
      const btn = e.target.closest(".plantuml-render-btn");
      if (!btn) return;
      const wrap = btn.closest(".code-block-wrap");
      const preview = wrap.querySelector(".plantuml-preview");
      if (!preview.classList.contains("hidden")) {
        preview.classList.add("hidden");
        btn.textContent = "Renderizar SVG PlantUML";
        return;
      }
      const puml = btn.getAttribute("data-puml") || "";
      const url = `https://www.plantuml.com/plantuml/svg/${hexEncodeUtf8(puml)}`;
      preview.innerHTML = `<img src="${url}" alt="Diagrama PlantUML" />`;
      preview.classList.remove("hidden");
      btn.textContent = "Ocultar SVG";
    });

    // Providers Modal
    const openModal = async () => {
      const swagger = $("swaggerLink");
      if (swagger) swagger.href = apiUrl("/docs");
      await Promise.all([loadProviders(), loadClientKeys()]);
      $("providersModal").classList.remove("hidden");
    };
    const closeModal = () => $("providersModal").classList.add("hidden");

    $("openProvidersBtn").addEventListener("click", openModal);
    $("closeProvidersBtn").addEventListener("click", closeModal);
    $("modalBackdrop").addEventListener("click", closeModal);

    const applyPreset = (key) => {
      const p = PRESETS[key];
      if (!p) return;
      $("provName").value = p.name;
      $("provKind").value = p.kind;
      $("provModel").value = p.model;
      $("provBaseUrl").value = p.base_url;
      $("provConcurrency").value = p.max_concurrency;
      $("provRpm").value = p.rpm_limit;
      $("provPriority").value = p.priority;
    };

    $("provPreset").addEventListener("change", (e) => applyPreset(e.target.value));
    applyPreset("gemini");

    const resetProviderForm = () => {
      $("editProviderId").value = "";
      $("providerFormTitle").textContent = "Agregar nueva API Key / Proveedor";
      $("cancelEditBtn").classList.add("hidden");
      $("provApiKey").value = "";
      $("provEnabled").checked = true;
      $("providerFormError").classList.add("hidden");
      applyPreset($("provPreset").value);
    };

    $("cancelEditBtn").addEventListener("click", resetProviderForm);

    $("providersList").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-action]");
      if (!btn) return;
      const id = btn.dataset.id;
      const action = btn.dataset.action;
      const prov = state.providers.find((x) => x.id === id);
      if (!prov) return;

      if (action === "toggle") {
        await apiJson(`/api/providers/${id}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: !prov.enabled }),
        });
        await loadProviders();
      } else if (action === "delete") {
        await apiJson(`/api/providers/${id}`, { method: "DELETE" });
        await loadProviders();
      } else if (action === "edit") {
        $("editProviderId").value = prov.id;
        $("providerFormTitle").textContent = `Editando: ${prov.name}`;
        $("provName").value = prov.name;
        $("provKind").value = prov.kind;
        $("provModel").value = prov.model;
        $("provApiKey").value = "";
        $("provBaseUrl").value = prov.base_url;
        $("provConcurrency").value = prov.max_concurrency;
        $("provRpm").value = prov.rpm_limit;
        $("provPriority").value = prov.priority;
        $("provEnabled").checked = prov.enabled;
        $("cancelEditBtn").classList.remove("hidden");
      }
    });

    $("providerForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const errBox = $("providerFormError");
      errBox.classList.add("hidden");
      const editId = $("editProviderId").value.trim();

      const payload = {
        name: $("provName").value.trim(),
        kind: $("provKind").value,
        model: $("provModel").value.trim(),
        api_key: $("provApiKey").value.trim(),
        base_url: $("provBaseUrl").value.trim(),
        max_concurrency: Number($("provConcurrency").value) || 2,
        rpm_limit: Number($("provRpm").value) || 0,
        priority: Number($("provPriority").value) || 10,
        enabled: $("provEnabled").checked,
      };

      try {
        if (editId) {
          await apiJson(`/api/providers/${editId}`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
        } else {
          await apiJson("/api/providers", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
        }
        resetProviderForm();
        await loadProviders();
      } catch (err) {
        errBox.textContent = err.message;
        errBox.classList.remove("hidden");
      }
    });

    // External Client API Keys controls
    $("createClientKeyBtn").addEventListener("click", async () => {
      const input = $("clientKeyLabel");
      const label = input.value.trim() || "Vista Externa";
      const created = await apiJson("/api/client-keys", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ label }),
      });
      input.value = "";
      const banner = $("newClientKeyBanner");
      banner.innerHTML = `<strong>Nueva API Key generada (guárdala ahora, no se volverá a mostrar completa):</strong><br /><code>${escapeHtml(created.api_key)}</code>`;
      banner.classList.remove("hidden");
      await loadClientKeys();
    });

    $("clientKeysList").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-revoke-key]");
      if (!btn) return;
      await apiJson(`/api/client-keys/${btn.dataset.revokeKey}`, { method: "DELETE" });
      await loadClientKeys();
    });
  }

  async function init() {
    bindEvents();
    await Promise.all([loadProviders(), loadJobs()]);
    if (state.jobs.length > 0) {
      await selectJob(state.jobs[0].id);
    }
  }

  init().catch((err) => console.error("Error inicializando app:", err));
})();
