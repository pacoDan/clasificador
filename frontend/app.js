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
    inputMode: "folder", // "folder" | "file"
    histTab: "batches", // "batches" | "jobs"
    workspaceView: "recent", // "recent" | "batch" | "job"
    processingConfig: {
      processing_mode: "local",
      local_ocr_enabled: true,
      local_include_ascii: true,
      folder_queue_concurrency: 1,
      default_dpi: 160,
      capabilities: {},
    },
    selectedFile: null,
    jobs: [],
    batches: [],
    recentItems: [],
    providers: [],
    clientKeys: [],

    // Active single job
    activeJobId: null,
    activeJob: null,
    pagesByNum: new Map(),
    selectedPageNum: 1,
    activeTab: "rendered",
    eventSource: null,

    // Active folder batch
    activeBatchId: null,
    activeBatch: null,
    batchItems: [],
    selectedBatchItemId: null,
    batchPreviewMarkdown: "",
    batchPreviewTab: "rendered",
    batchEventSource: null,

    // Quick-Look Recent .md
    selectedRecentId: null,
    quickLookMarkdown: "",
    quickLookTab: "rendered",
    recentEventSource: null,
  };

  const $ = (id) => document.getElementById(id);

  const PRESETS = {
    local: {
      name: "Procesamiento Local (PC)",
      kind: "local",
      model: "local-cpu",
      base_url: "",
      max_concurrency: 2,
      rpm_limit: 0,
      priority: 5,
    },
    gemini: {
      name: "Gemini Vision",
      kind: "gemini",
      model: "gemini-flash-latest",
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
    return String(str ?? "")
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

  function formatStatusEs(st) {
    const map = {
      queued: "En cola",
      running: "Procesando",
      processing: "Procesando",
      done: "Convertido",
      copied_md: ".md sin cambios",
      skipped: "Omitido",
      error: "Error",
      completed: "Completado",
      completed_with_errors: "Completado c/ errores",
      failed: "Fallido",
      cancelled: "Cancelado",
    };
    return map[st] || st;
  }

  function formatCatEs(cat) {
    const map = {
      pdf: "PDF",
      image: "IMAGEN",
      doc: "DOC",
      multimedia: "MEDIA",
      markdown: "MD",
      document: "DOC",
      other: "OTRO",
    };
    return map[cat] || String(cat || "").toUpperCase();
  }

  function computeOutputFolderHint(rawPath) {
    const trimmed = (rawPath || "").trim().replace(/[\\/]+$/, "");
    if (!trimmed) return "";
    return `${trimmed}_md`;
  }

  function renderMarkdownToHtml(mdText) {
    if (!mdText || !mdText.trim()) return "";

    const codeBlocks = [];
    const text = mdText.replace(/```([a-zA-Z0-9_-]*)\r?\n([\s\S]*?)```/g, (_, langRaw, body) => {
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

      const hMatch = trimmed.match(/^(#{1,6})\s+(.*)$/);
      if (hMatch) {
        closeOpen();
        const level = hMatch[1].length;
        out.push(`<h${level}>${inlineFormat(hMatch[2])}</h${level}>`);
        continue;
      }

      if (/^---+$/.test(trimmed)) {
        closeOpen();
        out.push("<hr />");
        continue;
      }

      if (trimmed.startsWith(">")) {
        closeOpen();
        out.push(`<blockquote>${inlineFormat(trimmed.replace(/^>\s?/, ""))}</blockquote>`);
        continue;
      }

      if (trimmed.startsWith("|") && trimmed.endsWith("|")) {
        const nextLine = (lines[i + 1] || "").trim();
        const cells = trimmed.slice(1, -1).split("|").map((c) => c.trim());
        if (!inTable && /^\|[\s:-]+\|/.test(nextLine)) {
          closeOpen();
          out.push("<table><thead><tr>" + cells.map((c) => `<th>${inlineFormat(c)}</th>`).join("") + "</tr></thead><tbody>");
          inTable = true;
          i++;
          continue;
        }
        if (inTable) {
          out.push("<tr>" + cells.map((c) => `<td>${inlineFormat(c)}</td>`).join("") + "</tr>");
          continue;
        }
      }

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

  async function apiFetch(path, options = {}) {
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
    return res;
  }

  async function apiJson(path, options = {}) {
    const res = await apiFetch(path, options);
    return res.json();
  }

  async function apiText(path, options = {}) {
    const res = await apiFetch(path, options);
    return res.text();
  }

  // ── Workspace View Switcher ────────────────────────────────────────────────

  function showWorkspace(view) {
    state.workspaceView = view;
    $("recentWorkspace").classList.toggle("hidden", view !== "recent");
    $("batchWorkspace").classList.toggle("hidden", view !== "batch");
    $("jobWorkspace").classList.toggle("hidden", view !== "job");
    renderBatchesList();
    renderJobsList();
  }

  // ── Processing Config (Local PC vs API Keys) ───────────────────────────────

  async function loadProcessingConfig() {
    state.processingConfig = await apiJson("/api/settings/processing");
    syncProcessingControlsFromConfig();
  }

  function syncProcessingControlsFromConfig() {
    const c = state.processingConfig;
    $("processingModeSelect").value = c.processing_mode || "local";
    $("localOcrChk").checked = Boolean(c.local_ocr_enabled);
    $("localAsciiChk").checked = Boolean(c.local_include_ascii);
    $("folderConcurrencySelect").value = String(c.folder_queue_concurrency || 1);
    if ($("dpiSelect")) {
      const dpiOpt = Array.from($("dpiSelect").options).some((o) => o.value === String(c.default_dpi));
      if (dpiOpt) $("dpiSelect").value = String(c.default_dpi);
    }

    // Modal controls
    $("cfgDefaultMode").value = c.processing_mode || "local";
    $("cfgQueueConcurrency").value = String(c.folder_queue_concurrency || 1);
    $("cfgLocalOcr").checked = Boolean(c.local_ocr_enabled);
    $("cfgLocalAscii").checked = Boolean(c.local_include_ascii);

    updateProcessingModeUI();
    renderLocalCapabilitiesBadges();
  }

  function updateProcessingModeUI() {
    const mode = $("processingModeSelect").value;
    const isLocal = mode === "local";
    $("localOptionsBox").classList.toggle("hidden", !isLocal);
    $("aiOptionsBox").classList.toggle("hidden", isLocal);

    const badge = $("modeBadge");
    if (isLocal) {
      badge.className = "badge badge-local";
      badge.textContent = "Motor Local (PC — Sin API Keys)";
    } else {
      badge.className = "badge badge-ok";
      badge.textContent = "Modo API Keys (IA)";
    }
  }

  function renderLocalCapabilitiesBadges() {
    const container = $("localCapabilitiesBadges");
    if (!container) return;
    const caps = state.processingConfig.capabilities || {};
    const labels = [
      ["pymupdf4llm", "PyMuPDF4LLM (PDF)"],
      ["rapidocr", "RapidOCR ONNX (Imágenes)"],
      ["windows_ocr", "Windows OCR"],
      ["python_docx", "Word (.docx)"],
      ["python_pptx", "PowerPoint (.pptx)"],
      ["openpyxl", "Excel (.xlsx)"],
      ["markdownify", "HTML→MD"],
      ["mutagen", "Audio/Video"],
    ];
    container.innerHTML = labels
      .map(([k, label]) => {
        const ok = Boolean(caps[k]);
        return `<span class="badge ${ok ? "badge-ok" : "badge-neutral"}">${ok ? "✓" : "○"} ${escapeHtml(label)}</span>`;
      })
      .join("");
  }

  async function saveProcessingConfig(partial) {
    state.processingConfig = await apiJson("/api/settings/processing", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(partial),
    });
    syncProcessingControlsFromConfig();
  }

  // ── Providers & Client Keys ────────────────────────────────────────────────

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

  async function loadEnvStatus() {
    const banner = $("envSyncBanner");
    if (!banner) return;
    try {
      const info = await apiJson("/api/providers/env-status");
      if (info.env_file_exists) {
        const count = Number(info.detected_keys_count || 0);
        banner.textContent = count > 0
          ? `✓ Archivo .env detectado (${count} API key(s) de IA leídas desde .env).`
          : `Archivo .env detectado, pero sin API keys de IA configuradas todavía.`;
      } else {
        banner.textContent = `No se encontró archivo .env en la raíz del proyecto. Crea .env (basado en .env.example) o agrega tus API keys aquí.`;
      }
    } catch (_) {
      banner.textContent = "";
    }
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
      badge.textContent = "Pool IA: 0 activas";
    } else {
      badge.className = "badge badge-neutral";
      badge.textContent = `Pool IA: ${enabled.length} (${capacity}w)`;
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
        const keyInfo =
          p.kind === "local"
            ? "Procesamiento Local PC (sin API key)"
            : p.kind === "mock"
            ? "Sin API key (demo local)"
            : p.has_api_key
            ? `Key: ${escapeHtml(p.api_key_masked)}`
            : "Sin API key";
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
              <button class="btn btn-secondary btn-sm" data-action="test" data-id="${p.id}">Probar</button>
              <button class="btn btn-secondary btn-sm" data-action="toggle" data-id="${p.id}">${p.enabled ? "Desactivar" : "Activar"}</button>
              <button class="btn btn-secondary btn-sm" data-action="edit" data-id="${p.id}">Editar</button>
              <button class="btn btn-danger btn-sm" data-action="delete" data-id="${p.id}">Eliminar</button>
            </div>
          </div>
        `;
      })
      .join("");
  }

  // ── Recent Converted Markdown Feed (Quick-Look Review) ─────────────────────

  async function loadRecentMarkdown() {
    state.recentItems = await apiJson("/api/recent-markdown?limit=40");
    $("recentCountBadge").textContent = String(state.recentItems.length);
    renderRecentGrid();
  }

  function renderRecentGrid() {
    const grid = $("recentGrid");
    const filter = ($("recentSearchInput")?.value || "").trim().toLowerCase();
    const filtered = state.recentItems.filter((item) => {
      if (!filter) return true;
      return (
        item.output_filename.toLowerCase().includes(filter) ||
        item.relative_path.toLowerCase().includes(filter) ||
        (item.folder_name || "").toLowerCase().includes(filter) ||
        (item.snippet || "").toLowerCase().includes(filter)
      );
    });

    if (!filtered.length) {
      grid.innerHTML = `<div class="empty-hint">${
        state.recentItems.length
          ? "No hay coincidencias con el filtro actual."
          : "Aún no hay archivos pasados a .md. Selecciona una carpeta o archivo en el panel izquierdo para comenzar."
      }</div>`;
      return;
    }

    grid.innerHTML = filtered
      .map((item) => {
        const active = item.id === state.selectedRecentId ? "active" : "";
        const catClass = `cat-${item.file_category}`;
        const folderTag = item.folder_name ? `${item.folder_name}_md / ` : "";
        const when = (item.completed_at || "").slice(0, 19).replace("T", " ");
        const statusLabel = item.status === "copied_md" ? "MD intacto" : item.processor_label || "Convertido";
        return `
          <article class="recent-card ${active}" data-recent-id="${escapeHtml(item.id)}">
            <div class="recent-card-top">
              <div class="recent-card-title">${escapeHtml(item.output_filename)}</div>
              <span class="cat-pill ${catClass}">${escapeHtml(formatCatEs(item.file_category))}</span>
            </div>
            <div class="recent-card-path" title="${escapeHtml(item.output_path)}">
              ${escapeHtml(folderTag + item.output_relative_path)}
            </div>
            <div class="recent-card-snippet">${escapeHtml(item.snippet || "(Documento vacío)")}</div>
            <div class="recent-card-foot">
              <span>${escapeHtml(statusLabel)}</span>
              <span>${item.char_count.toLocaleString()} chars · ${escapeHtml(when)}</span>
            </div>
          </article>
        `;
      })
      .join("");
  }

  async function openQuickLook(recentId) {
    const item = state.recentItems.find((r) => r.id === recentId);
    if (!item) return;
    state.selectedRecentId = recentId;
    renderRecentGrid();

    let mdUrl = "";
    let dlUrl = "";
    if (item.source_kind === "batch_item" && item.batch_id) {
      mdUrl = `/api/folders/${item.batch_id}/items/${item.id}/markdown`;
      dlUrl = apiUrlWithKey(`${mdUrl}?download=true`);
    } else if (item.job_id) {
      mdUrl = `/api/jobs/${item.job_id}/markdown`;
      dlUrl = apiUrlWithKey(`${mdUrl}?download=true`);
    }

    try {
      const content = mdUrl ? await apiText(mdUrl) : item.snippet || "";
      state.quickLookMarkdown = content;
      $("quickLookTitle").textContent = `${item.original_filename}  →  ${item.output_filename}`;
      $("quickLookMeta").textContent = `${formatCatEs(item.file_category)} · ${item.processor_label || formatStatusEs(item.status)} · ${content.length.toLocaleString()} caracteres`;
      $("quickLookPath").textContent = item.output_path;
      $("quickLookDownloadBtn").href = dlUrl || "#";
      $("quickLookDownloadBtn").setAttribute("download", item.output_filename);

      renderQuickLookContent();
      $("quickLookCard").classList.remove("hidden");
      $("quickLookCard").scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (err) {
      $("quickLookCard").classList.remove("hidden");
      $("quickLookRendered").innerHTML = `<div class="inline-error">${escapeHtml(err.message)}</div>`;
    }
  }

  function renderQuickLookContent() {
    $("quickLookRendered").classList.toggle("hidden", state.quickLookTab !== "rendered");
    $("quickLookRaw").classList.toggle("hidden", state.quickLookTab !== "raw");
    if (state.quickLookTab === "rendered") {
      $("quickLookRendered").innerHTML = renderMarkdownToHtml(state.quickLookMarkdown) || `<div class="empty-hint">Sin contenido.</div>`;
    } else {
      $("quickLookRawPre").textContent = state.quickLookMarkdown;
    }
  }

  function connectRecentSSE() {
    if (state.recentEventSource) {
      state.recentEventSource.close();
    }
    const es = new EventSource(apiUrlWithKey("/api/events/recent"));
    state.recentEventSource = es;
    es.addEventListener("recent_markdown_added", () => {
      loadRecentMarkdown().catch(() => {});
    });
  }

  // ── Folder Batches (Ordered Message Queue) ─────────────────────────────────

  async function loadBatches() {
    state.batches = await apiJson("/api/folders");
    renderBatchesList();
  }

  function renderBatchesList() {
    const list = $("batchesList");
    if (!state.batches.length) {
      list.innerHTML = `<div class="empty-hint">Todavía no hay carpetas procesadas.</div>`;
      return;
    }
    list.innerHTML = state.batches
      .map((b) => {
        const active = state.workspaceView === "batch" && b.id === state.activeBatchId ? "active" : "";
        const doneTotal = b.completed_files + b.skipped_files + b.failed_files;
        return `
          <div class="job-item ${active}" data-batch-id="${b.id}">
            <div class="job-item-title" title="${escapeHtml(b.output_folder_path)}">📁 ${escapeHtml(b.folder_name)} → ${escapeHtml(b.folder_name)}_md</div>
            <div class="job-item-meta">
              <span>${doneTotal}/${b.total_files} · ${b.processing_mode === "local" ? "Local PC" : "API IA"}</span>
              <span>${escapeHtml(formatStatusEs(b.status))}</span>
            </div>
          </div>
        `;
      })
      .join("");
  }

  function closeBatchEventSource() {
    if (state.batchEventSource) {
      state.batchEventSource.close();
      state.batchEventSource = null;
    }
    $("batchLiveIndicator").classList.add("hidden");
  }

  async function selectBatch(batchId) {
    closeBatchEventSource();
    state.activeBatchId = batchId;
    state.selectedBatchItemId = null;
    $("batchPreviewCard").classList.add("hidden");

    const detail = await apiJson(`/api/folders/${batchId}`);
    state.activeBatch = detail.batch;
    state.batchItems = detail.items || [];

    showWorkspace("batch");
    renderActiveBatch();

    if (detail.batch.status === "queued" || detail.batch.status === "running") {
      connectBatchSSE(batchId);
    }
  }

  function connectBatchSSE(batchId) {
    closeBatchEventSource();
    const es = new EventSource(apiUrlWithKey(`/api/folders/${batchId}/events`));
    state.batchEventSource = es;
    $("batchLiveIndicator").classList.remove("hidden");

    const upsertItem = (item) => {
      if (!item) return;
      const idx = state.batchItems.findIndex((x) => x.id === item.id);
      if (idx >= 0) {
        state.batchItems[idx] = item;
      } else {
        state.batchItems.push(item);
        state.batchItems.sort((a, b) => a.order_index - b.order_index);
      }
    };

    const onItemEvent = (evt) => {
      const data = JSON.parse(evt.data);
      if (data.item) upsertItem(data.item);
      if (data.batch) state.activeBatch = data.batch;
      renderActiveBatch();
      loadBatches().catch(() => {});
    };

    const onBatchEvent = (evt) => {
      const data = JSON.parse(evt.data);
      if (data.batch) state.activeBatch = data.batch;
      renderActiveBatch();
      loadBatches().catch(() => {});
      loadRecentMarkdown().catch(() => {});
      if (
        state.activeBatch &&
        ["completed", "completed_with_errors", "failed", "cancelled"].includes(state.activeBatch.status)
      ) {
        closeBatchEventSource();
      }
    };

    es.addEventListener("item_processing", onItemEvent);
    es.addEventListener("item_completed", onItemEvent);
    es.addEventListener("item_error", onItemEvent);
    es.addEventListener("batch_started", onBatchEvent);
    es.addEventListener("batch_completed", onBatchEvent);
    es.addEventListener("batch_cancelled", onBatchEvent);
    es.addEventListener("batch_failed", onBatchEvent);
    es.addEventListener("batch_updated", onBatchEvent);
  }

  function renderActiveBatch() {
    const b = state.activeBatch;
    if (!b) return;

    $("batchTitle").textContent = `📁 ${b.folder_name}  →  ${b.folder_name}_md`;
    const modeLabel = b.processing_mode === "local" ? "Procesamiento Local (PC)" : `Pool IA (${b.execution_mode})`;
    $("batchMeta").textContent = `Estado: ${formatStatusEs(b.status)} · Motor: ${modeLabel} · Cola: ${b.queue_concurrency} worker(s) · ${b.dpi} DPI`;
    $("batchOutputPathRow").textContent = b.is_local_disk_output
      ? `Guardado automáticamente en: ${b.output_folder_path}`
      : `Carpeta espejada lista para descargar en ZIP (${b.folder_name}_md.zip)`;

    const processed = b.completed_files + b.failed_files + b.skipped_files;
    const pct = b.total_files > 0 ? Math.round((processed / b.total_files) * 100) : 0;
    $("batchProgressFill").style.width = `${pct}%`;
    $("batchProgressText").textContent = `${processed} / ${b.total_files} archivos procesados (${pct}%)`;

    const isRunning = b.status === "queued" || b.status === "running";
    $("cancelBatchBtn").classList.toggle("hidden", !isRunning);
    $("openOutputFolderBtn").classList.toggle("hidden", !b.is_local_disk_output);
    $("downloadBatchZipBtn").href = apiUrlWithKey(`/api/folders/${b.id}/download-zip`);
    $("downloadBatchZipBtn").setAttribute("download", `${b.folder_name}_md.zip`);

    const convertedOnly = Math.max(0, b.completed_files - b.copied_md_files);
    $("batchCounters").innerHTML = `
      <span class="badge badge-ok">Convertidos a .md: ${convertedOnly}</span>
      <span class="badge badge-local">.md originales sin cambios: ${b.copied_md_files}</span>
      <span class="badge badge-neutral">Omitidos: ${b.skipped_files}</span>
      <span class="badge ${b.failed_files > 0 ? "badge-warn" : "badge-neutral"}">Errores: ${b.failed_files}</span>
    `;

    renderBatchItems();
  }

  function renderBatchItems() {
    const container = $("batchItemsList");
    const filter = ($("batchFilterInput")?.value || "").trim().toLowerCase();
    const visible = state.batchItems.filter((it) => {
      if (!filter) return true;
      return (
        it.relative_path.toLowerCase().includes(filter) ||
        it.output_relative_path.toLowerCase().includes(filter) ||
        it.file_category.toLowerCase().includes(filter)
      );
    });

    if (!visible.length) {
      container.innerHTML = `<div class="empty-hint">No hay elementos que coincidan.</div>`;
      return;
    }

    container.innerHTML = visible
      .map((it) => {
        const selected = it.id === state.selectedBatchItemId ? "selected" : "";
        const canPreview = it.status === "done" || it.status === "copied_md";
        const pathDisplay = it.output_relative_path
          ? `${escapeHtml(it.relative_path)}  →  <strong>${escapeHtml(it.output_relative_path)}</strong>`
          : escapeHtml(it.relative_path);
        const dur = it.duration_ms != null ? `${(it.duration_ms / 1000).toFixed(1)}s` : "";
        const errHtml = it.error_message ? `<span style="color:#fca5a5;">${escapeHtml(it.error_message)}</span>` : "";

        return `
          <div class="batch-item-row ${selected}" data-item-id="${it.id}">
            <div class="batch-order-num">#${it.order_index}</div>
            <div class="batch-item-main">
              <div class="batch-item-paths">${pathDisplay}</div>
              <div class="batch-item-sub">
                <span class="cat-pill cat-${it.file_category}">${escapeHtml(formatCatEs(it.file_category))}</span>
                ${it.processor_label ? `<span>${escapeHtml(it.processor_label)}</span>` : ""}
                ${it.char_count ? `<span>${it.char_count.toLocaleString()} chars</span>` : ""}
                ${dur ? `<span>${dur}</span>` : ""}
                ${errHtml}
              </div>
            </div>
            <div class="batch-item-actions">
              <span class="status-badge st-${it.status}">${escapeHtml(formatStatusEs(it.status))}</span>
              ${canPreview ? `<button class="btn btn-secondary btn-sm" data-batch-action="preview" data-item-id="${it.id}">Ver .md</button>` : ""}
              ${it.status === "error" ? `<button class="btn btn-secondary btn-sm" data-batch-action="retry" data-item-id="${it.id}">Reintentar</button>` : ""}
            </div>
          </div>
        `;
      })
      .join("");
  }

  async function openBatchItemPreview(itemId) {
    if (!state.activeBatchId) return;
    const item = state.batchItems.find((x) => x.id === itemId);
    if (!item) return;
    state.selectedBatchItemId = itemId;
    renderBatchItems();

    const mdUrl = `/api/folders/${state.activeBatchId}/items/${itemId}/markdown`;
    try {
      const content = await apiText(mdUrl);
      state.batchPreviewMarkdown = content;
      $("batchPreviewTitle").textContent = `#${item.order_index} · ${item.original_filename}  →  ${item.output_filename}`;
      $("batchPreviewMeta").textContent = `${item.output_relative_path} · ${item.processor_label || formatStatusEs(item.status)} · ${content.length.toLocaleString()} caracteres`;
      $("batchPreviewPath").textContent = item.output_path;
      $("batchPreviewDownloadBtn").href = apiUrlWithKey(`${mdUrl}?download=true`);
      $("batchPreviewDownloadBtn").setAttribute("download", item.output_filename);
      renderBatchPreviewContent();
      $("batchPreviewCard").classList.remove("hidden");
      $("batchPreviewCard").scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (err) {
      $("batchPreviewCard").classList.remove("hidden");
      $("batchPreviewRendered").innerHTML = `<div class="inline-error">${escapeHtml(err.message)}</div>`;
    }
  }

  function renderBatchPreviewContent() {
    $("batchPreviewRendered").classList.toggle("hidden", state.batchPreviewTab !== "rendered");
    $("batchPreviewRaw").classList.toggle("hidden", state.batchPreviewTab !== "raw");
    if (state.batchPreviewTab === "rendered") {
      $("batchPreviewRendered").innerHTML =
        renderMarkdownToHtml(state.batchPreviewMarkdown) || `<div class="empty-hint">Sin contenido.</div>`;
    } else {
      $("batchPreviewRawPre").textContent = state.batchPreviewMarkdown;
    }
  }

  // ── Single Document Jobs (Original 1..N Page Viewer) ──────────────────────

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

  async function loadJobs() {
    state.jobs = await apiJson("/api/jobs");
    renderJobsList();
  }

  function renderJobsList() {
    const list = $("jobsList");
    if (!state.jobs.length) {
      list.innerHTML = `<div class="empty-hint">Todavía no hay archivos individuales.</div>`;
      return;
    }
    list.innerHTML = state.jobs
      .map((j) => {
        const active = state.workspaceView === "job" && j.id === state.activeJobId ? "active" : "";
        const pm = j.processing_mode === "local" ? "Local" : "IA";
        return `
          <div class="job-item ${active}" data-job-id="${j.id}">
            <div class="job-item-title" title="${escapeHtml(j.original_filename)}">📄 ${escapeHtml(j.original_filename)}</div>
            <div class="job-item-meta">
              <span>${j.completed_pages}/${j.total_pages} págs · ${pm}</span>
              <span>${escapeHtml(formatStatusEs(j.status))}</span>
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

    showWorkspace("job");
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
      if (data.page) state.pagesByNum.set(data.page.page_number, data.page);
      if (data.job) state.activeJob = data.job;
      renderActiveJob();
    };

    const handleJobEvent = (evt) => {
      const data = JSON.parse(evt.data);
      if (data.job) state.activeJob = data.job;
      renderActiveJob();
      loadJobs().catch(() => {});
      loadProviders().catch(() => {});
      loadRecentMarkdown().catch(() => {});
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
  }

  function renderActiveJob() {
    const job = state.activeJob;
    if (!job) return;

    $("jobTitle").textContent = `${job.original_filename}  →  ${job.output_filename}`;
    const modeLabel =
      job.processing_mode === "local"
        ? "Procesamiento Local (PC)"
        : job.execution_mode === "specialist_3ai"
        ? "Pipeline 3 IAs/página"
        : "Pool Paralelo IA";
    $("jobMeta").textContent = `Estado: ${formatStatusEs(job.status)} · Motor: ${modeLabel} · ${job.dpi} DPI · Renderizadas: ${job.rendered_pages}/${job.total_pages} · Errores: ${job.failed_pages}`;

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
          p.provider_name ? `Motor: ${escapeHtml(p.provider_name)}` : "",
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
            ? `<span style="color:#fca5a5">Error: ${escapeHtml(p.error_message || "fallo de procesamiento")}</span>`
            : `<span class="muted">Esperando resultado (${escapeHtml(st)})...</span>`;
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

  // ── Event Bindings ─────────────────────────────────────────────────────────

  function bindEvents() {
    // Topbar Recent .md shortcut
    $("showRecentBtn").addEventListener("click", async () => {
      showWorkspace("recent");
      await loadRecentMarkdown();
    });

    // Input mode segmented switch (Folder vs Single File)
    document.querySelectorAll("[data-input-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.inputMode = btn.dataset.inputMode;
        document.querySelectorAll("[data-input-mode]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        $("folderInputPanel").classList.toggle("hidden", state.inputMode !== "folder");
        $("fileInputPanel").classList.toggle("hidden", state.inputMode !== "file");
      });
    });

    // History sidebar tabs (Carpetas vs Archivos)
    document.querySelectorAll("[data-hist]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.histTab = btn.dataset.hist;
        document.querySelectorAll("[data-hist]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        $("batchesList").classList.toggle("hidden", state.histTab !== "batches");
        $("jobsList").classList.toggle("hidden", state.histTab !== "jobs");
      });
    });

    // Processing mode quick selector (persists immediately)
    $("processingModeSelect").addEventListener("change", () => {
      updateProcessingModeUI();
      saveProcessingConfig({ processing_mode: $("processingModeSelect").value }).catch(() => {});
    });
    $("localOcrChk").addEventListener("change", () => {
      saveProcessingConfig({ local_ocr_enabled: $("localOcrChk").checked }).catch(() => {});
    });
    $("localAsciiChk").addEventListener("change", () => {
      saveProcessingConfig({ local_include_ascii: $("localAsciiChk").checked }).catch(() => {});
    });
    $("folderConcurrencySelect").addEventListener("change", () => {
      saveProcessingConfig({
        folder_queue_concurrency: Number($("folderConcurrencySelect").value) || 1,
      }).catch(() => {});
    });

    // Live output folder preview (<carpeta> -> <carpeta>_md)
    const updateFolderPreview = () => {
      const outPath = computeOutputFolderHint($("folderPathInput").value);
      if (outPath) {
        $("folderOutputPreview").textContent = outPath;
        $("folderOutputHint").classList.remove("hidden");
      } else {
        $("folderOutputHint").classList.add("hidden");
      }
      $("scanSummaryBox").classList.add("hidden");
      $("folderError").classList.add("hidden");
    };
    $("folderPathInput").addEventListener("input", updateFolderPreview);

    // Native PC folder picker
    $("pickFolderBtn").addEventListener("click", async () => {
      const btn = $("pickFolderBtn");
      btn.disabled = true;
      btn.textContent = "Abriendo…";
      $("folderError").classList.add("hidden");
      try {
        const res = await apiJson("/api/system/pick-folder", { method: "POST" });
        if (!res.cancelled && res.source_folder_path) {
          $("folderPathInput").value = res.source_folder_path;
          $("folderOutputPreview").textContent = res.output_folder_path;
          $("folderOutputHint").classList.remove("hidden");
          await runFolderScan();
        }
      } catch (err) {
        $("folderError").textContent = err.message;
        $("folderError").classList.remove("hidden");
      } finally {
        btn.disabled = false;
        btn.textContent = "Elegir…";
      }
    });

    async function runFolderScan() {
      const srcPath = $("folderPathInput").value.trim();
      const errBox = $("folderError");
      const summary = $("scanSummaryBox");
      errBox.classList.add("hidden");
      if (!srcPath) {
        errBox.textContent = "Escribe o elige primero una carpeta de tu PC.";
        errBox.classList.remove("hidden");
        return null;
      }
      try {
        const scan = await apiJson("/api/folders/scan", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ source_folder_path: srcPath }),
        });
        $("folderOutputPreview").textContent = scan.output_folder_path;
        $("folderOutputHint").classList.remove("hidden");
        const catPills = Object.entries(scan.counts_by_category || {})
          .map(([cat, cnt]) => `<span class="cat-pill cat-${cat}">${escapeHtml(formatCatEs(cat))}: ${cnt}</span>`)
          .join("");
        summary.innerHTML = `
          <strong>${escapeHtml(scan.folder_name)}</strong>: ${scan.total_files} archivo(s) encontrados
          (${scan.convertible_files} a convertir, ${scan.markdown_files} .md sin cambios, ${scan.skipped_files} omitidos).
          <div class="scan-pills">${catPills}</div>
        `;
        summary.classList.remove("hidden");
        return scan;
      } catch (err) {
        summary.classList.add("hidden");
        errBox.textContent = err.message;
        errBox.classList.remove("hidden");
        return null;
      }
    }

    $("scanFolderBtn").addEventListener("click", runFolderScan);

    $("startFolderBtn").addEventListener("click", async () => {
      const srcPath = $("folderPathInput").value.trim();
      const errBox = $("folderError");
      errBox.classList.add("hidden");
      if (!srcPath) {
        errBox.textContent = "Elige una carpeta del PC o pega su ruta antes de procesar.";
        errBox.classList.remove("hidden");
        return;
      }
      const btn = $("startFolderBtn");
      btn.disabled = true;
      btn.textContent = "Encolando carpeta…";
      try {
        const batch = await apiJson("/api/folders/process", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            source_folder_path: srcPath,
            processing_mode: $("processingModeSelect").value,
            execution_mode: $("executionMode").value,
            dpi: Number($("dpiSelect").value) || 160,
            local_ocr_enabled: $("localOcrChk").checked,
            local_include_ascii: $("localAsciiChk").checked,
            queue_concurrency: Number($("folderConcurrencySelect").value) || 1,
          }),
        });
        await loadBatches();
        await selectBatch(batch.id);
      } catch (err) {
        errBox.textContent = err.message;
        errBox.classList.remove("hidden");
      } finally {
        btn.disabled = false;
        btn.textContent = "Procesar carpeta";
      }
    });

    // Browser folder upload fallback (webkitdirectory)
    $("browserFolderBtn").addEventListener("click", () => $("browserFolderInput").click());
    $("browserFolderInput").addEventListener("change", async (e) => {
      const files = Array.from(e.target.files || []);
      e.target.value = "";
      if (!files.length) return;
      const errBox = $("folderError");
      errBox.classList.add("hidden");
      const btn = $("browserFolderBtn");
      btn.disabled = true;
      btn.textContent = `Subiendo ${files.length} archivos…`;
      try {
        const firstRel = files[0].webkitRelativePath || files[0].name;
        const folderName = firstRel.includes("/") ? firstRel.split("/")[0] : "carpeta";
        const fd = new FormData();
        fd.append("folder_name", folderName);
        fd.append("processing_mode", $("processingModeSelect").value);
        fd.append("execution_mode", $("executionMode").value);
        fd.append("dpi", $("dpiSelect").value);
        fd.append("local_ocr_enabled", String($("localOcrChk").checked));
        fd.append("local_include_ascii", String($("localAsciiChk").checked));
        fd.append("queue_concurrency", $("folderConcurrencySelect").value);
        for (const f of files) {
          fd.append("files", f, f.name);
          fd.append("relative_paths", f.webkitRelativePath || f.name);
        }
        const batch = await apiJson("/api/folders/upload", { method: "POST", body: fd });
        await loadBatches();
        await selectBatch(batch.id);
      } catch (err) {
        errBox.textContent = err.message;
        errBox.classList.remove("hidden");
      } finally {
        btn.disabled = false;
        btn.textContent = "Subir carpeta vía navegador (genera _md.zip)";
      }
    });

    // Single file dropzone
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
        fd.append("processing_mode", $("processingModeSelect").value);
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

    // Sidebar lists click & refresh
    $("refreshAllBtn").addEventListener("click", () => {
      loadBatches();
      loadJobs();
      loadRecentMarkdown();
    });
    $("batchesList").addEventListener("click", (e) => {
      const item = e.target.closest(".job-item[data-batch-id]");
      if (item) selectBatch(item.dataset.batchId);
    });
    $("jobsList").addEventListener("click", (e) => {
      const item = e.target.closest(".job-item[data-job-id]");
      if (item) selectJob(item.dataset.jobId);
    });

    // Recent Markdown Quick-Look interactions
    $("recentSearchInput").addEventListener("input", renderRecentGrid);
    $("refreshRecentBtn").addEventListener("click", loadRecentMarkdown);
    $("recentGrid").addEventListener("click", (e) => {
      const card = e.target.closest(".recent-card[data-recent-id]");
      if (card) openQuickLook(card.dataset.recentId);
    });
    $("closeQuickLookBtn").addEventListener("click", () => {
      $("quickLookCard").classList.add("hidden");
      state.selectedRecentId = null;
      renderRecentGrid();
    });
    $("quickLookCopyBtn").addEventListener("click", async () => {
      await navigator.clipboard.writeText(state.quickLookMarkdown || "");
      const btn = $("quickLookCopyBtn");
      const prev = btn.textContent;
      btn.textContent = "¡Copiado!";
      setTimeout(() => (btn.textContent = prev), 1300);
    });
    document.querySelectorAll("[data-qtab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("[data-qtab]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.quickLookTab = btn.dataset.qtab;
        renderQuickLookContent();
      });
    });

    // Batch Queue interactions
    $("batchFilterInput").addEventListener("input", renderBatchItems);
    $("openOutputFolderBtn").addEventListener("click", async () => {
      if (!state.activeBatchId) return;
      await apiJson(`/api/folders/${state.activeBatchId}/open-output`, { method: "POST" });
    });
    $("cancelBatchBtn").addEventListener("click", async () => {
      if (!state.activeBatchId) return;
      await apiJson(`/api/folders/${state.activeBatchId}/cancel`, { method: "POST" });
      await selectBatch(state.activeBatchId);
    });
    $("batchItemsList").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-batch-action]");
      if (btn) {
        const action = btn.dataset.batchAction;
        const itemId = btn.dataset.itemId;
        if (action === "preview") {
          await openBatchItemPreview(itemId);
        } else if (action === "retry") {
          btn.disabled = true;
          btn.textContent = "Reintentando…";
          try {
            await apiJson(`/api/folders/${state.activeBatchId}/items/${itemId}/retry`, { method: "POST" });
            await selectBatch(state.activeBatchId);
            await loadRecentMarkdown();
          } finally {
            btn.disabled = false;
          }
        }
        return;
      }
      const row = e.target.closest(".batch-item-row[data-item-id]");
      if (row) {
        const item = state.batchItems.find((x) => x.id === row.dataset.itemId);
        if (item && (item.status === "done" || item.status === "copied_md")) {
          await openBatchItemPreview(item.id);
        }
      }
    });
    $("closeBatchPreviewBtn").addEventListener("click", () => {
      $("batchPreviewCard").classList.add("hidden");
    });
    $("batchPreviewCopyBtn").addEventListener("click", async () => {
      await navigator.clipboard.writeText(state.batchPreviewMarkdown || "");
      const btn = $("batchPreviewCopyBtn");
      const prev = btn.textContent;
      btn.textContent = "¡Copiado!";
      setTimeout(() => (btn.textContent = prev), 1300);
    });
    document.querySelectorAll("[data-btab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("[data-btab]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.batchPreviewTab = btn.dataset.btab;
        renderBatchPreviewContent();
      });
    });

    // Single Job Tabs & Controls
    document.querySelectorAll("[data-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("[data-tab]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.activeTab = btn.dataset.tab;
        $("tabRendered").classList.toggle("hidden", state.activeTab !== "rendered");
        $("tabRaw").classList.toggle("hidden", state.activeTab !== "raw");
        $("tabCompare").classList.toggle("hidden", state.activeTab !== "compare");
        renderCurrentTab();
      });
    });
    $("showPlaceholdersChk").addEventListener("change", renderCurrentTab);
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
    $("copyMdBtn").addEventListener("click", async () => {
      const md = buildOrderedMarkdown(false);
      await navigator.clipboard.writeText(md);
      const btn = $("copyMdBtn");
      const prev = btn.textContent;
      btn.textContent = "¡Copiado!";
      setTimeout(() => (btn.textContent = prev), 1400);
    });
    $("cancelJobBtn").addEventListener("click", async () => {
      if (!state.activeJobId) return;
      await apiJson(`/api/jobs/${state.activeJobId}/cancel`, { method: "POST" });
      await selectJob(state.activeJobId);
    });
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

    // PlantUML on-demand SVG preview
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

    // Config & Providers Modal
    const openModal = async () => {
      const swagger = $("swaggerLink");
      if (swagger) swagger.href = apiUrl("/docs");
      const testBanner = $("providerTestBanner");
      if (testBanner) testBanner.classList.add("hidden");
      await Promise.all([loadProcessingConfig(), loadProviders(), loadEnvStatus(), loadClientKeys()]);
      $("providersModal").classList.remove("hidden");
    };
    const closeModal = () => $("providersModal").classList.add("hidden");

    $("openProvidersBtn").addEventListener("click", openModal);
    $("closeProvidersBtn").addEventListener("click", closeModal);
    $("modalBackdrop").addEventListener("click", closeModal);

    if ($("syncEnvProvidersBtn")) {
      $("syncEnvProvidersBtn").addEventListener("click", async () => {
        const btn = $("syncEnvProvidersBtn");
        const banner = $("providerTestBanner");
        btn.disabled = true;
        btn.textContent = "Recargando…";
        try {
          const res = await apiJson("/api/providers/sync-env", { method: "POST" });
          const st = res.stats || {};
          await Promise.all([loadProviders(), loadEnvStatus()]);
          if (banner) {
            banner.className = "inline-success";
            banner.textContent = `✓ .env sincronizado: ${st.env_keys_found || 0} key(s) detectadas (${st.created || 0} nuevas, ${st.updated || 0} actualizadas).`;
            banner.classList.remove("hidden");
          }
        } catch (err) {
          if (banner) {
            banner.className = "inline-error";
            banner.textContent = err.message;
            banner.classList.remove("hidden");
          }
        } finally {
          btn.disabled = false;
          btn.textContent = "↻ Recargar desde .env";
        }
      });
    }

    $("saveProcessingCfgBtn").addEventListener("click", async () => {
      await saveProcessingConfig({
        processing_mode: $("cfgDefaultMode").value,
        folder_queue_concurrency: Number($("cfgQueueConcurrency").value) || 1,
        local_ocr_enabled: $("cfgLocalOcr").checked,
        local_include_ascii: $("cfgLocalAscii").checked,
      });
      const saved = $("processingCfgSaved");
      saved.classList.remove("hidden");
      setTimeout(() => saved.classList.add("hidden"), 2000);
    });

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

      if (action === "test") {
        const banner = $("providerTestBanner");
        const prevText = btn.textContent;
        btn.disabled = true;
        btn.textContent = "Probando…";
        try {
          const res = await apiJson(`/api/providers/${id}/test`, { method: "POST" });
          if (banner) {
            if (res.ok) {
              banner.className = "inline-success";
              banner.textContent = `✓ ${res.name} (${res.model}) respondió correctamente: ${res.response_preview || "OK"}`;
            } else {
              banner.className = "inline-error";
              banner.textContent = `✕ Error probando ${res.name} (${res.model}): ${res.error}`;
            }
            banner.classList.remove("hidden");
          }
        } catch (err) {
          if (banner) {
            banner.className = "inline-error";
            banner.textContent = err.message;
            banner.classList.remove("hidden");
          }
        } finally {
          btn.disabled = false;
          btn.textContent = prevText;
        }
      } else if (action === "toggle") {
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
    await Promise.all([
      loadProcessingConfig(),
      loadProviders(),
      loadBatches(),
      loadJobs(),
      loadRecentMarkdown(),
    ]);
    connectRecentSSE();
    showWorkspace("recent");
  }

  init().catch((err) => console.error("Error inicializando app:", err));
})();
