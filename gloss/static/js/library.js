/**
 * Readings & PDF Library MCP Drawer:
 * - Attached Extracts viewer (with printed page markers, scope re-binding, 1-click refresh, detach)
 * - Live PDF Library MCP browser (`list_documents`, `document_info`, `read_pages`, `concordance`, `search`, `verify_quote`)
 */

import { api } from "./api.js";
import {
  escapeHtml,
  findPartInPaper,
  flushPendingAutosaves,
  getOrderedPartRefs,
  listPaperScopes,
  showToast,
  state,
} from "./state.js";

let libCallbacks = {
  onPaperReadingsChanged: async () => {},
  onOpenSettings: () => {},
  onPinReadingToSplit: () => {},
};

let lastPreviewResult = null;
let lastBrowseDocsOutput = "";
let lastDocInfoOutput = "";
let lastVerifyOutput = null;
let attachedRenderToken = 0;

const browseForm = {
  docQuery: "",
  pagesStart: "1",
  pagesEnd: "",
  concTerms: "",
  concContext: "1",
  concPages: "",
  searchQuery: "",
  searchDocId: "",
  searchDocIdEdited: false,
  searchFolder: "",
  verifyQuote: "",
  verifyPage: "",
  suggestQuery: "",
  suggestTerms: "",
};

export function resetLibraryPaperState() {
  lastPreviewResult = null;
  lastVerifyOutput = null;
  browseForm.suggestQuery = "";
  browseForm.suggestTerms = "";
  browseForm.verifyQuote = "";
  browseForm.verifyPage = "";
  attachedRenderToken += 1;
}

function renderDocsOutputHtml() {
  const parts = [];
  if (lastBrowseDocsOutput) {
    parts.push(
      `<div class="reading-card"><strong>Documents:</strong><pre class="reading-extract-pre">${escapeHtml(
        lastBrowseDocsOutput
      )}</pre></div>`
    );
  }
  if (lastDocInfoOutput) {
    parts.push(
      `<div class="reading-card"><strong>Document Info:</strong><pre class="reading-extract-pre">${escapeHtml(
        lastDocInfoOutput
      )}</pre></div>`
    );
  }
  return parts.join("");
}

function renderPreviewOutputHtml() {
  if (
    !lastPreviewResult ||
    state.librarySubtool === "documents" ||
    state.librarySubtool === "verify" ||
    state.librarySubtool === "suggest"
  ) {
    return "";
  }
  return `<div class="reading-card" style="margin-top: 12px;">
    <strong>Preview:</strong>
    <pre class="reading-extract-pre">${escapeHtml(lastPreviewResult)}</pre>
  </div>`;
}

function renderVerifyOutputHtml() {
  if (!lastVerifyOutput) return "";
  const matchType =
    typeof lastVerifyOutput.match_type === "string" && lastVerifyOutput.match_type.trim()
      ? lastVerifyOutput.match_type.trim()
      : "unverified";
  return `<div class="reading-card" style="margin-top: 10px;">
    <div>
      <span class="quote-badge ${escapeHtml(matchType)}">${escapeHtml(
    matchType.replace(/_/g, " ")
  )}</span>
      <strong>${escapeHtml(lastVerifyOutput.doc_id || "")}</strong>
      ${lastVerifyOutput.page ? `(p. ${escapeHtml(lastVerifyOutput.page)})` : ""}
    </div>
    <pre class="reading-extract-pre">${escapeHtml(lastVerifyOutput.detail || "")}</pre>
  </div>`;
}

function resolveSuggestTargetPart(paper) {
  if (!paper) return null;
  if (state.activeSuggestPartId) {
    const found = findPartInPaper(paper, state.activeSuggestPartId);
    if (found) return found;
  }
  if (state.focusedPartId) {
    const found = findPartInPaper(paper, state.focusedPartId);
    if (found) return found;
  }
  const ordered = getOrderedPartRefs(paper);
  return ordered.length > 0 ? ordered[0] : null;
}

function renderSuggestOutputHtml(paper) {
  const target = resolveSuggestTargetPart(paper);
  if (!target) {
    return `<div class="reading-card"><p style="margin: 0; font-size: 12px; color: var(--ink-secondary);">No Parts available in this paper.</p></div>`;
  }
  const entry = state.partSuggestedReadings.get(target.part.id);
  if (!entry) {
    return `<div class="reading-card"><p style="margin: 0; font-size: 12px; color: var(--ink-secondary);">Click <strong>Suggest Passages</strong> to extract scholarly terms from Part ${escapeHtml(
      target.code
    )} and search your PDF Library via MCP <code>search</code> + <code>concordance</code>.</p></div>`;
  }
  if (entry.loading) {
    return `<div class="reading-card"><p style="margin: 0; font-size: 12px; color: var(--accent-primary);">Searching PDF Library &amp; running concordance for Part ${escapeHtml(
      target.code
    )}&hellip;</p></div>`;
  }
  if (entry.error) {
    return `<div class="reading-card" style="border-color: var(--grade-red-border); background: var(--grade-red-bg);">
      <div style="font-size: 12px; color: var(--grade-red);">${escapeHtml(entry.error)}</div>
    </div>`;
  }
  const data = entry.data;
  if (!data) return "";

  const warningsHtml =
    Array.isArray(data.warnings) && data.warnings.length > 0
      ? `<div class="suggest-warning-banner">${data.warnings
          .map(
            (w) =>
              `<div><strong>Warning (${escapeHtml(w.stage || "mcp")}${
                w.doc_id ? ` · ${escapeHtml(w.doc_id)}` : ""
              }):</strong> ${escapeHtml(w.error || "")}</div>`
          )
          .join("")}</div>`
      : "";

  const termsHtml =
    Array.isArray(data.terms) && data.terms.length > 0
      ? `<div class="suggest-terms-row">
          <span class="suggest-terms-label">Terms:</span>
          ${data.terms
            .map((t) => `<span class="suggest-term-pill">${escapeHtml(t)}</span>`)
            .join("")}
        </div>`
      : "";

  const suggestions = Array.isArray(data.suggestions) ? data.suggestions : [];
  if (suggestions.length === 0) {
    return `${warningsHtml}${termsHtml}<div class="reading-card"><p style="margin: 0; font-size: 12px; color: var(--ink-secondary);">No matching passages returned for query <code>${escapeHtml(
      data.query || ""
    )}</code>. Try refining the query or terms above.</p></div>`;
  }

  const cardsHtml = suggestions
    .map((sugg, idx) => {
      const attachedPill = sugg.already_attached
        ? `<span class="suggest-attached-pill" title="Already attached to: ${escapeHtml(
            (sugg.attached_scopes || []).join(", ")
          )}">Already Attached</span>`
        : "";
      return `
        <div class="reading-card suggest-card" data-sugg-card="${idx}">
          <div class="reading-card-header">
            <div>
              <div class="reading-title">${escapeHtml(sugg.doc_title || sugg.doc_id)}</div>
              <div class="reading-meta">
                <code>${escapeHtml(sugg.doc_id)}</code> &middot;
                <span class="suggest-source-tag">${escapeHtml(sugg.source_tool || sugg.kind)}</span>
                ${sugg.locator ? ` &middot; <strong>${escapeHtml(sugg.locator)}</strong>` : ""}
              </div>
            </div>
            ${attachedPill}
          </div>
          <div class="suggest-excerpt">${escapeHtml(sugg.excerpt || sugg.content_text || "")}</div>
          <div class="suggest-attach-bar">
            <span class="suggest-attach-label">Attach to:</span>
            <button class="btn btn-light suggest-attach-btn" type="button" data-lib-action="attach-suggestion" data-part-id="${
              target.part.id
            }" data-sugg-idx="${idx}" data-scope-type="part">Part ${escapeHtml(
        target.code
      )}</button>
            <button class="btn btn-light suggest-attach-btn" type="button" data-lib-action="attach-suggestion" data-part-id="${
              target.part.id
            }" data-sugg-idx="${idx}" data-scope-type="paragraph">Paragraph</button>
            <button class="btn btn-light suggest-attach-btn" type="button" data-lib-action="attach-suggestion" data-part-id="${
              target.part.id
            }" data-sugg-idx="${idx}" data-scope-type="section">Section</button>
          </div>
        </div>
      `;
    })
    .join("");

  return `${warningsHtml}${termsHtml}${cardsHtml}`;
}

function syncBrowseFormField(target) {
  if (!target || !target.id) return;
  switch (target.id) {
    case "lib-doc-query":
      browseForm.docQuery = target.value;
      break;
    case "lib-info-doc-id":
    case "lib-pages-doc-id":
    case "lib-conc-doc-id":
    case "lib-verify-doc-id":
      state.selectedLibraryDoc = {
        ...state.selectedLibraryDoc,
        doc_id: target.value,
      };
      break;
    case "lib-pages-doc-title":
    case "lib-conc-doc-title":
      state.selectedLibraryDoc = {
        ...state.selectedLibraryDoc,
        doc_title: target.value,
      };
      break;
    case "lib-pages-start":
      browseForm.pagesStart = target.value;
      break;
    case "lib-pages-end":
      browseForm.pagesEnd = target.value;
      break;
    case "lib-conc-terms":
      browseForm.concTerms = target.value;
      break;
    case "lib-conc-context":
      browseForm.concContext = target.value;
      break;
    case "lib-conc-pages":
      browseForm.concPages = target.value;
      break;
    case "lib-search-query":
      browseForm.searchQuery = target.value;
      break;
    case "lib-search-doc-id":
      browseForm.searchDocId = target.value;
      browseForm.searchDocIdEdited = true;
      break;
    case "lib-search-folder":
      browseForm.searchFolder = target.value;
      break;
    case "lib-verify-quote":
      browseForm.verifyQuote = target.value;
      break;
    case "lib-verify-page":
      browseForm.verifyPage = target.value;
      break;
    case "lib-suggest-query":
      browseForm.suggestQuery = target.value;
      break;
    case "lib-suggest-terms":
      browseForm.suggestTerms = target.value;
      break;
    default:
      break;
  }
}

export function configureLibraryCallbacks(cbs) {
  libCallbacks = { ...libCallbacks, ...cbs };
}

export function openLibraryDrawer(scope = null, filterPartId = null, tab = null) {
  state.libraryDrawerOpen = true;
  if (scope) {
    state.activeScope = scope;
  } else if (!state.activeScope && state.currentPaper) {
    state.activeScope = { scope_type: "paper", scope_id: state.currentPaper.id };
  }
  state.filterPartId = filterPartId;
  if (tab) state.libraryTab = tab;

  const drawer = document.getElementById("library-drawer");
  if (drawer) drawer.classList.remove("hidden");
  syncLibraryTabsUi();
  renderLibraryDrawer();
}

export function closeLibraryDrawer() {
  const drawer = document.getElementById("library-drawer");
  const hadFocus = Boolean(
    drawer && document.activeElement && drawer.contains(document.activeElement)
  );
  state.libraryDrawerOpen = false;
  if (drawer) drawer.classList.add("hidden");
  if (hadFocus) {
    const toggleBtn = document.getElementById("toggle-library-btn");
    const target = toggleBtn?.offsetParent ? toggleBtn : document.getElementById("gloss-menu-btn");
    target?.focus();
  }
}

export async function openLibrarySuggestionsForPart(partId, preloadedData = null) {
  state.activeSuggestPartId = partId;
  if (preloadedData) {
    state.partSuggestedReadings.set(partId, {
      loading: false,
      open: true,
      data: preloadedData,
      error: null,
    });
  }
  state.librarySubtool = "suggest";
  openLibraryDrawer({ scope_type: "part", scope_id: partId }, null, "browse");

  const existing = state.partSuggestedReadings.get(partId);
  if (!existing || (!existing.data && !existing.loading)) {
    await runSuggestReadingsInDrawer(partId);
  }
}

export function openLibraryVerifyQuote(docId, quote) {
  state.selectedLibraryDoc = {
    ...state.selectedLibraryDoc,
    doc_id: docId || state.selectedLibraryDoc.doc_id || "",
  };
  browseForm.verifyQuote = quote || "";
  state.librarySubtool = "verify";
  openLibraryDrawer(state.activeScope, null, "browse");
}

async function runSuggestReadingsInDrawer(partId) {
  if (!partId || !state.currentPaper) return;
  const ownerPaperId = state.currentPaper.id;
  const prev = state.partSuggestedReadings.get(partId) || {};
  state.partSuggestedReadings.set(partId, {
    ...prev,
    loading: true,
    open: true,
    error: null,
  });
  const slot = document.getElementById("lib-suggest-output-slot");
  if (slot) slot.innerHTML = renderSuggestOutputHtml(state.currentPaper);

  try {
    await flushPendingAutosaves();
    const payload = {};
    if (browseForm.suggestQuery.trim()) payload.query = browseForm.suggestQuery.trim();
    if (browseForm.suggestTerms.trim()) payload.terms = browseForm.suggestTerms.trim();
    const res = await api.suggestPartReadings(partId, payload);
    if (!state.currentPaper || state.currentPaper.id !== ownerPaperId) return;
    state.partSuggestedReadings.set(partId, {
      loading: false,
      open: true,
      data: res,
      error: null,
    });
  } catch (err) {
    if (!state.currentPaper || state.currentPaper.id !== ownerPaperId) return;
    state.partSuggestedReadings.set(partId, {
      loading: false,
      open: true,
      data: prev.data || null,
      error: err.message,
    });
    showToast(`Suggest readings failed: ${err.message}`, "error");
  }
  const latestSlot = document.getElementById("lib-suggest-output-slot");
  if (latestSlot) latestSlot.innerHTML = renderSuggestOutputHtml(state.currentPaper);
  else renderBrowseLibraryTab();
}

function syncLibraryTabsUi() {
  document.querySelectorAll("[data-lib-tab]").forEach((btn) => {
    const active = btn.dataset.libTab === state.libraryTab;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
  const attachedBody = document.getElementById("library-tab-attached");
  const browseBody = document.getElementById("library-tab-browse");
  if (attachedBody) attachedBody.classList.toggle("hidden", state.libraryTab !== "attached");
  if (browseBody) browseBody.classList.toggle("hidden", state.libraryTab !== "browse");
}

export async function renderLibraryDrawer() {
  if (!state.libraryDrawerOpen) return;
  syncLibraryTabsUi();

  const subtitle = document.getElementById("library-connection-subtitle");
  if (subtitle && state.settings) {
    if (state.settings.library_connected) {
      subtitle.textContent = `Connected: ${state.settings.library_url}`;
    } else if (state.settings.library_url) {
      subtitle.textContent = `Configured: ${state.settings.library_url}`;
    } else {
      subtitle.textContent = "PDF Library URL not yet configured in Settings";
    }
  }

  if (state.libraryTab === "attached") {
    await renderAttachedReadingsTab();
  } else {
    renderBrowseLibraryTab();
  }
}

function describeScope(paper, scopeType, scopeId) {
  const scopes = listPaperScopes(paper);
  const found = scopes.find(
    (s) => s.scope_type === scopeType && Number(s.scope_id) === Number(scopeId)
  );
  return found ? found.label.trim() : `${scopeType} #${scopeId}`;
}

async function renderAttachedReadingsTab() {
  const container = document.getElementById("library-tab-attached");
  if (!container) return;
  const paper = state.currentPaper;
  if (!paper) {
    container.innerHTML = `<p>Select a paper first.</p>`;
    return;
  }

  const reqToken = ++attachedRenderToken;
  const expectedPaperId = paper.id;
  const expectedFilterPartId = state.filterPartId;
  let readings = paper.readings || [];
  let filterBanner = "";

  if (expectedFilterPartId) {
    const foundPart = findPartInPaper(paper, expectedFilterPartId);
    if (foundPart) {
      try {
        const res = await api.listReadings(paper.id, expectedFilterPartId);
        if (
          reqToken !== attachedRenderToken ||
          !state.currentPaper ||
          state.currentPaper.id !== expectedPaperId ||
          state.filterPartId !== expectedFilterPartId
        ) {
          return;
        }
        readings = res.readings || [];
      } catch {
        if (
          reqToken !== attachedRenderToken ||
          !state.currentPaper ||
          state.currentPaper.id !== expectedPaperId
        ) {
          return;
        }
        readings = paper.readings || [];
      }
      filterBanner = `
        <div class="reading-card" style="background: var(--accent-soft); border-color: var(--coach-border);">
          <div style="display: flex; align-items: center; justify-content: space-between; gap: 8px;">
            <span style="font-size: 12px; font-weight: 600;">
              Cascaded readings for Part ${foundPart.code}
            </span>
            <button class="btn btn-light" type="button" data-lib-action="clear-part-filter">
              Show All (${(paper.readings || []).length})
            </button>
          </div>
        </div>
      `;
    } else {
      state.filterPartId = null;
    }
  }

  const scopes = listPaperScopes(paper);
  const html = [filterBanner];

  html.push(`
    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px;">
      <span style="font-size: 12px; color: var(--ink-secondary);">${readings.length} extract(s)</span>
      <button class="btn btn-primary" type="button" data-lib-action="switch-to-browse">
        + Pull from PDF Library
      </button>
    </div>
  `);

  if (readings.length === 0) {
    html.push(`
      <div class="reading-card">
        <p style="margin: 0; font-size: 12.5px; color: var(--ink-secondary);">
          No reading extracts attached here yet. Open the <strong>PDF Library MCP</strong> tab to pull page ranges, concordances, or search excerpts so the hourly frontier grader can verify quotes and cite primary pages.
        </p>
      </div>
    `);
  } else {
    for (const r of readings) {
      const scopeOptions = scopes
        .map((sc) => {
          const selected =
            sc.scope_type === r.scope_type && Number(sc.scope_id) === Number(r.scope_id)
              ? "selected"
              : "";
          return `<option value="${sc.scope_type}:${sc.scope_id}" ${selected}>${escapeHtml(
            sc.label
          )}</option>`;
        })
        .join("");

      html.push(`
        <div class="reading-card" data-reading-id="${r.id}">
          <div class="reading-card-header">
            <div>
              <div class="reading-title">${escapeHtml(r.doc_title || r.doc_id)}</div>
              <div class="reading-meta">
                <code>${escapeHtml(r.doc_id)}</code> &middot; ${escapeHtml(r.kind)}
                ${r.locator ? ` &middot; <strong>${escapeHtml(r.locator)}</strong>` : ""}
              </div>
            </div>
            <div style="display: flex; gap: 4px; flex-wrap: wrap;">
              <button class="btn btn-light" type="button" data-lib-action="pin-reading" data-reading-id="${
                r.id
              }" title="Pin this reading side-by-side in Split View">${
        Number(state.pinnedReadingId) === Number(r.id) &&
        state.viewMode === "split" &&
        state.companionMode === "reading"
          ? "Pinned"
          : "Pin to Split"
      }</button>
              <button class="btn btn-ghost" type="button" data-lib-action="refresh-reading" data-reading-id="${
                r.id
              }" title="Re-fetch extract from PDF Library server">Refresh</button>
              <button class="btn btn-danger-ghost" type="button" data-lib-action="delete-reading" data-reading-id="${
                r.id
              }" title="Detach reading extract">&times;</button>
            </div>
          </div>

          <div class="form-field" style="margin: 6px 0;">
            <label for="lib-rebind-scope-${r.id}">Bound Scope (${escapeHtml(describeScope(paper, r.scope_type, r.scope_id))})</label>
            <select id="lib-rebind-scope-${r.id}" class="form-select" data-lib-action="rebind-scope" data-reading-id="${r.id}">
              ${scopeOptions}
            </select>
          </div>

          <details>
            <summary style="cursor: pointer; font-size: 12px; font-weight: 600; color: var(--accent-primary);">
              View Pulled Text &amp; Printed Page Markers
            </summary>
            <pre class="reading-extract-pre">${escapeHtml(r.content_text || "(empty)")}</pre>
          </details>
        </div>
      `);
    }
  }

  container.innerHTML = html.join("");
}

function renderScopeSelectorHtml(paper) {
  const scopes = listPaperScopes(paper);
  const active = state.activeScope || { scope_type: "paper", scope_id: paper.id };
  const opts = scopes
    .map((sc) => {
      const sel =
        sc.scope_type === active.scope_type && Number(sc.scope_id) === Number(active.scope_id)
          ? "selected"
          : "";
      return `<option value="${sc.scope_type}:${sc.scope_id}" ${sel}>${escapeHtml(
        sc.label
      )}</option>`;
    })
    .join("");
  return `
    <div class="form-field">
      <label for="lib-target-scope">Attach Extracts To Scope</label>
      <select id="lib-target-scope" class="form-select">${opts}</select>
    </div>
  `;
}

function renderBrowseLibraryTab() {
  const container = document.getElementById("library-tab-browse");
  if (!container) return;
  const paper = state.currentPaper;
  if (!paper) {
    container.innerHTML = `<p>Select a paper first.</p>`;
    return;
  }

  const configured = state.settings && state.settings.library_configured;
  const configAlert = !configured
    ? `<div class="reading-card" style="border-color: var(--grade-yellow-border); background: var(--grade-yellow-bg);">
        <div style="font-size: 12.5px; margin-bottom: 6px;">
          Configure your PDF Library URL &amp; password in Settings to browse works and pull extracts.
        </div>
        <button class="btn btn-light" type="button" data-lib-action="open-settings">Open Settings</button>
      </div>`
    : "";

  const sub = state.librarySubtool;
  const docIdVal = escapeHtml(state.selectedLibraryDoc.doc_id || "");
  const docTitleVal = escapeHtml(state.selectedLibraryDoc.doc_title || "");
  const searchDocIdVal = escapeHtml(
    browseForm.searchDocIdEdited ? browseForm.searchDocId : state.selectedLibraryDoc.doc_id || ""
  );

  let toolFormHtml = "";
  if (sub === "documents") {
    toolFormHtml = `
      <div class="form-field">
        <label for="lib-doc-query">Filter Documents (title / author / folder)</label>
        <div style="display: flex; gap: 6px;">
          <input type="text" id="lib-doc-query" class="form-input" style="flex: 1;" value="${escapeHtml(
            browseForm.docQuery
          )}" placeholder="e.g. Earman, Maudlin, spacetime..." />
          <button class="btn btn-primary" type="button" data-lib-action="run-list-docs">List</button>
        </div>
      </div>
      <div class="form-field">
        <label for="lib-info-doc-id">Inspect Document Info / TOC by <code>doc_id</code></label>
        <div style="display: flex; gap: 6px;">
          <input type="text" id="lib-info-doc-id" class="form-input" style="flex: 1;" value="${docIdVal}" placeholder="doc_id" />
          <button class="btn btn-light" type="button" data-lib-action="run-doc-info">Info</button>
        </div>
      </div>
      <div id="lib-docs-output-slot">${renderDocsOutputHtml()}</div>
    `;
  } else if (sub === "pages") {
    toolFormHtml = `
      <div class="form-field">
        <label for="lib-pages-doc-id">Document ID (<code>doc_id</code>)</label>
        <input type="text" id="lib-pages-doc-id" class="form-input" value="${docIdVal}" placeholder="e.g. earman-norton-1987" />
      </div>
      <div class="form-field">
        <label for="lib-pages-doc-title">Citation / Display Title</label>
        <input type="text" id="lib-pages-doc-title" class="form-input" value="${docTitleVal}" placeholder="e.g. Earman & Norton (1987)" />
      </div>
      <div class="form-grid">
        <div class="form-field">
          <label for="lib-pages-start">Start Page</label>
          <input type="number" id="lib-pages-start" class="form-input" value="${escapeHtml(
            browseForm.pagesStart || "1"
          )}" min="1" />
        </div>
        <div class="form-field">
          <label for="lib-pages-end">End Page (optional)</label>
          <input type="number" id="lib-pages-end" class="form-input" value="${escapeHtml(
            browseForm.pagesEnd
          )}" placeholder="e.g. 5" min="1" />
        </div>
      </div>
      <div style="display: flex; gap: 8px; margin-top: 4px;">
        <button class="btn btn-light" type="button" data-lib-action="preview-pages">Preview Pages</button>
        <button class="btn btn-primary" type="button" data-lib-action="attach-pages">Pull &amp; Attach Extract</button>
      </div>
    `;
  } else if (sub === "concordance") {
    toolFormHtml = `
      <div class="form-field">
        <label for="lib-conc-doc-id">Document ID (<code>doc_id</code>)</label>
        <input type="text" id="lib-conc-doc-id" class="form-input" value="${docIdVal}" placeholder="e.g. maudlin-1988" />
      </div>
      <div class="form-field">
        <label for="lib-conc-doc-title">Citation / Display Title</label>
        <input type="text" id="lib-conc-doc-title" class="form-input" value="${docTitleVal}" placeholder="e.g. Maudlin (1988)" />
      </div>
      <div class="form-field">
        <label for="lib-conc-terms">Terms</label>
        <input type="text" id="lib-conc-terms" class="form-input" value="${escapeHtml(
          browseForm.concTerms
        )}" placeholder="e.g. metric essentialism diffeomorphism" />
      </div>
      <div class="form-grid">
        <div class="form-field">
          <label for="lib-conc-context">Surrounding Sentences</label>
          <input type="number" id="lib-conc-context" class="form-input" value="${escapeHtml(
            browseForm.concContext || "1"
          )}" min="0" max="5" />
        </div>
        <div class="form-field">
          <label for="lib-conc-pages">Page Filter (optional)</label>
          <input type="text" id="lib-conc-pages" class="form-input" value="${escapeHtml(
            browseForm.concPages
          )}" placeholder="e.g. 82-95" />
        </div>
      </div>
      <div style="display: flex; gap: 8px; margin-top: 4px;">
        <button class="btn btn-light" type="button" data-lib-action="preview-concordance">Preview Concordance</button>
        <button class="btn btn-primary" type="button" data-lib-action="attach-concordance">Pull &amp; Attach Extract</button>
      </div>
    `;
  } else if (sub === "search") {
    toolFormHtml = `
      <div class="form-field">
        <label for="lib-search-query">Full-Text Query</label>
        <input type="text" id="lib-search-query" class="form-input" value="${escapeHtml(
          browseForm.searchQuery
        )}" placeholder='e.g. "Leibniz equivalence" substantivalism' />
      </div>
      <div class="form-grid">
        <div class="form-field">
          <label for="lib-search-doc-id">Restrict to <code>doc_id</code> (optional)</label>
          <input type="text" id="lib-search-doc-id" class="form-input" value="${searchDocIdVal}" placeholder="All documents" />
        </div>
        <div class="form-field">
          <label for="lib-search-folder">Folder (optional)</label>
          <input type="text" id="lib-search-folder" class="form-input" value="${escapeHtml(
            browseForm.searchFolder
          )}" placeholder="e.g. spacetime" />
        </div>
      </div>
      <div style="display: flex; gap: 8px; margin-top: 4px;">
        <button class="btn btn-light" type="button" data-lib-action="preview-search">Run Search</button>
        <button class="btn btn-primary" type="button" data-lib-action="attach-search">Pull &amp; Attach Extract</button>
      </div>
    `;
  } else if (sub === "verify") {
    toolFormHtml = `
      <div class="form-field">
        <label for="lib-verify-doc-id">Document ID (<code>doc_id</code>)</label>
        <input type="text" id="lib-verify-doc-id" class="form-input" value="${docIdVal}" placeholder="e.g. earman-norton-1987" />
      </div>
      <div class="form-field">
        <label for="lib-verify-quote">Direct Quotation to Verify</label>
        <textarea id="lib-verify-quote" class="form-textarea" style="min-height: 76px; font-family: var(--font-serif);" placeholder="Paste exact quotation...">${escapeHtml(
          browseForm.verifyQuote
        )}</textarea>
      </div>
      <div class="form-field">
        <label for="lib-verify-page">Page Hint (optional)</label>
        <input type="number" id="lib-verify-page" class="form-input" value="${escapeHtml(
          browseForm.verifyPage
        )}" placeholder="Optional PDF/printed page" min="1" />
      </div>
      <button class="btn btn-primary" type="button" data-lib-action="run-verify-quote">Verify Quote</button>
      <div id="lib-verify-output-slot">${renderVerifyOutputHtml()}</div>
    `;
  } else if (sub === "suggest") {
    const target = resolveSuggestTargetPart(paper);
    const orderedParts = getOrderedPartRefs(paper);
    const partOpts = orderedParts
      .map((ref) => {
        const sel = target && target.part.id === ref.part.id ? "selected" : "";
        const label = `Part ${ref.code}: ${(ref.part.job || ref.part.draft_text || "Part").slice(
          0,
          44
        )}`;
        return `<option value="${ref.part.id}" ${sel}>${escapeHtml(label)}</option>`;
      })
      .join("");
    toolFormHtml = `
      <div class="form-field">
        <label for="lib-suggest-part-select">Target Part Context</label>
        <select id="lib-suggest-part-select" class="form-select">${partOpts}</select>
      </div>
      <div class="form-grid">
        <div class="form-field">
          <label for="lib-suggest-query">Query Override (optional)</label>
          <input type="text" id="lib-suggest-query" class="form-input" value="${escapeHtml(
            browseForm.suggestQuery
          )}" placeholder="Auto-extracted from Part job &amp; draft" />
        </div>
        <div class="form-field">
          <label for="lib-suggest-terms">Concordance Terms (optional)</label>
          <input type="text" id="lib-suggest-terms" class="form-input" value="${escapeHtml(
            browseForm.suggestTerms
          )}" placeholder="e.g. diffeomorphism, essentialism" />
        </div>
      </div>
      <div style="margin-bottom: 10px;">
        <button class="btn btn-primary" type="button" data-lib-action="run-suggest-readings">
          Suggest Passages
        </button>
      </div>
      <div id="lib-suggest-output-slot">${renderSuggestOutputHtml(paper)}</div>
    `;
  }

  container.innerHTML = `
    ${configAlert}
    ${renderScopeSelectorHtml(paper)}

    <div class="lib-subtabs">
      <button class="lib-subtab ${sub === "documents" ? "active" : ""}" type="button" data-lib-subtool="documents">Browse &amp; Info</button>
      <button class="lib-subtab ${sub === "suggest" ? "active" : ""}" type="button" data-lib-subtool="suggest">Suggested</button>
      <button class="lib-subtab ${sub === "pages" ? "active" : ""}" type="button" data-lib-subtool="pages">Read Pages</button>
      <button class="lib-subtab ${sub === "concordance" ? "active" : ""}" type="button" data-lib-subtool="concordance">Concordance</button>
      <button class="lib-subtab ${sub === "search" ? "active" : ""}" type="button" data-lib-subtool="search">Search</button>
      <button class="lib-subtab ${sub === "verify" ? "active" : ""}" type="button" data-lib-subtool="verify">Verify Quote</button>
    </div>

    ${toolFormHtml}
    <div id="lib-preview-output-slot">${renderPreviewOutputHtml()}</div>
  `;
}

function readSelectedTargetScope() {
  const sel = document.getElementById("lib-target-scope");
  if (!sel || !sel.value) {
    return state.activeScope || { scope_type: "paper", scope_id: state.currentPaper.id };
  }
  const [scope_type, rawId] = sel.value.split(":");
  const scope = { scope_type, scope_id: Number(rawId) };
  state.activeScope = scope;
  return scope;
}

export function attachLibraryEvents() {
  const drawer = document.getElementById("library-drawer");
  if (!drawer) return;

  const closeBtn = document.getElementById("close-library-btn");
  if (closeBtn) {
    closeBtn.addEventListener("click", () => closeLibraryDrawer());
  }

  drawer.addEventListener("input", (ev) => {
    syncBrowseFormField(ev.target);
  });

  drawer.addEventListener("change", async (ev) => {
    const target = ev.target;
    if (target.id === "lib-target-scope") {
      readSelectedTargetScope();
      return;
    }
    if (target.id === "lib-suggest-part-select") {
      state.activeSuggestPartId = Number(target.value) || null;
      const slot = document.getElementById("lib-suggest-output-slot");
      if (slot && state.currentPaper) {
        slot.innerHTML = renderSuggestOutputHtml(state.currentPaper);
      }
      return;
    }
    if (target.dataset.libAction === "rebind-scope") {
      const readingId = Number(target.dataset.readingId);
      const existing = (state.currentPaper?.readings || []).find((r) => r.id === readingId);
      const prevValue = existing ? `${existing.scope_type}:${existing.scope_id}` : "";
      const [scope_type, rawId] = target.value.split(":");
      target.disabled = true;
      try {
        await api.updateReading(readingId, {
          scope_type,
          scope_id: Number(rawId),
        });
        await libCallbacks.onPaperReadingsChanged();
        showToast("Updated reading scope.", "success");
      } catch (err) {
        if (prevValue) target.value = prevValue;
        showToast(err.message, "error");
      } finally {
        target.disabled = false;
      }
    }
  });

  drawer.addEventListener("click", async (ev) => {
    const tabBtn = ev.target.closest("[data-lib-tab]");
    if (tabBtn) {
      state.libraryTab = tabBtn.dataset.libTab;
      await renderLibraryDrawer();
      return;
    }

    const subBtn = ev.target.closest("[data-lib-subtool]");
    if (subBtn) {
      state.librarySubtool = subBtn.dataset.libSubtool;
      lastPreviewResult = null;
      renderBrowseLibraryTab();
      return;
    }

    const actBtn = ev.target.closest("[data-lib-action]");
    if (!actBtn || !state.currentPaper) return;
    const act = actBtn.dataset.libAction;
    const paperId = state.currentPaper.id;

    try {
      if (act === "open-settings") {
        libCallbacks.onOpenSettings();
        return;
      }

      if (act === "clear-part-filter") {
        state.filterPartId = null;
        await renderAttachedReadingsTab();
        return;
      }

      if (act === "switch-to-browse") {
        state.libraryTab = "browse";
        await renderLibraryDrawer();
        return;
      }

      if (act === "pin-reading") {
        const readingId = Number(actBtn.dataset.readingId);
        libCallbacks.onPinReadingToSplit(readingId);
        return;
      }

      if (act === "refresh-reading") {
        const readingId = Number(actBtn.dataset.readingId);
        actBtn.disabled = true;
        actBtn.textContent = "Refreshing…";
        try {
          await api.refreshReading(readingId);
          await libCallbacks.onPaperReadingsChanged();
          showToast("Refreshed extract from PDF Library.", "success");
        } finally {
          actBtn.disabled = false;
          actBtn.textContent = "Refresh";
        }
        return;
      }

      if (act === "delete-reading") {
        const readingId = Number(actBtn.dataset.readingId);
        actBtn.disabled = true;
        try {
          await api.deleteReading(readingId);
          await libCallbacks.onPaperReadingsChanged();
          showToast("Detached reading extract.", "info");
        } finally {
          actBtn.disabled = false;
        }
        return;
      }

      if (act === "run-list-docs") {
        const q = (document.getElementById("lib-doc-query")?.value ?? browseForm.docQuery).trim();
        browseForm.docQuery = q;
        actBtn.disabled = true;
        try {
          const res = await api.listLibraryDocuments(q, 60, 0);
          lastBrowseDocsOutput = res.text || "(no documents returned)";
          const slot = document.getElementById("lib-docs-output-slot");
          if (slot) slot.innerHTML = renderDocsOutputHtml();
          else renderBrowseLibraryTab();
        } finally {
          actBtn.disabled = false;
        }
        return;
      }

      if (act === "run-doc-info") {
        const docId = (
          document.getElementById("lib-info-doc-id")?.value ??
          state.selectedLibraryDoc.doc_id ??
          ""
        ).trim();
        if (!docId) {
          showToast("Enter a doc_id first.", "info");
          return;
        }
        const keepTitle =
          state.selectedLibraryDoc.doc_id === docId && state.selectedLibraryDoc.doc_title
            ? state.selectedLibraryDoc.doc_title
            : docId;
        state.selectedLibraryDoc = { doc_id: docId, doc_title: keepTitle };
        actBtn.disabled = true;
        try {
          const res = await api.getLibraryDocumentInfo(docId);
          lastDocInfoOutput = res.text || "(no document info)";
          const slot = document.getElementById("lib-docs-output-slot");
          if (slot) slot.innerHTML = renderDocsOutputHtml();
          else renderBrowseLibraryTab();
        } finally {
          actBtn.disabled = false;
        }
        return;
      }

      if (act === "preview-pages" || act === "attach-pages") {
        const scope = readSelectedTargetScope();
        const doc_id = (
          document.getElementById("lib-pages-doc-id")?.value ??
          state.selectedLibraryDoc.doc_id ??
          ""
        ).trim();
        const rawTitle = (
          document.getElementById("lib-pages-doc-title")?.value ??
          state.selectedLibraryDoc.doc_title ??
          ""
        ).trim();
        const doc_title = rawTitle || doc_id;
        const startRaw = (
          document.getElementById("lib-pages-start")?.value ??
          browseForm.pagesStart ??
          "1"
        ).trim();
        const endRaw = (
          document.getElementById("lib-pages-end")?.value ??
          browseForm.pagesEnd ??
          ""
        ).trim();
        browseForm.pagesStart = startRaw || "1";
        browseForm.pagesEnd = endRaw;
        if (!doc_id) {
          showToast("Enter a doc_id first.", "info");
          return;
        }
        const start_page = Number(browseForm.pagesStart);
        const end_page = endRaw ? Number(endRaw) : null;
        if (!Number.isInteger(start_page) || start_page < 1) {
          showToast("Start Page must be a positive whole number.", "error");
          return;
        }
        if (end_page !== null && (!Number.isInteger(end_page) || end_page < start_page)) {
          showToast("End Page must be a whole number >= Start Page.", "error");
          return;
        }
        state.selectedLibraryDoc = { doc_id, doc_title: rawTitle };

        actBtn.disabled = true;
        try {
          if (act === "preview-pages") {
            const res = await api.readLibraryPages({ doc_id, start_page, end_page });
            lastPreviewResult = res.text;
            const slot = document.getElementById("lib-preview-output-slot");
            if (slot) slot.innerHTML = renderPreviewOutputHtml();
            else renderBrowseLibraryTab();
          } else {
            await api.attachReading(paperId, {
              ...scope,
              kind: "pages",
              doc_id,
              doc_title,
              start_page,
              end_page,
              pull: true,
            });
            state.libraryTab = "attached";
            await libCallbacks.onPaperReadingsChanged();
            showToast("Pulled & attached page range extract.", "success");
          }
        } finally {
          actBtn.disabled = false;
        }
        return;
      }

      if (act === "preview-concordance" || act === "attach-concordance") {
        const scope = readSelectedTargetScope();
        const doc_id = (
          document.getElementById("lib-conc-doc-id")?.value ??
          state.selectedLibraryDoc.doc_id ??
          ""
        ).trim();
        const rawTitle = (
          document.getElementById("lib-conc-doc-title")?.value ??
          state.selectedLibraryDoc.doc_title ??
          ""
        ).trim();
        const doc_title = rawTitle || doc_id;
        const terms = (
          document.getElementById("lib-conc-terms")?.value ??
          browseForm.concTerms ??
          ""
        ).trim();
        const ctxRaw = (
          document.getElementById("lib-conc-context")?.value ??
          browseForm.concContext ??
          "1"
        ).trim();
        const pages = (
          document.getElementById("lib-conc-pages")?.value ??
          browseForm.concPages ??
          ""
        ).trim();
        browseForm.concTerms = terms;
        browseForm.concContext = ctxRaw || "1";
        browseForm.concPages = pages;
        if (!doc_id || !terms) {
          showToast("Enter both a doc_id and concordance terms.", "info");
          return;
        }
        const context = Number(browseForm.concContext);
        if (!Number.isInteger(context) || context < 0 || context > 20) {
          showToast("Surrounding sentences must be a whole number from 0 to 20.", "error");
          return;
        }
        state.selectedLibraryDoc = { doc_id, doc_title: rawTitle };

        actBtn.disabled = true;
        try {
          if (act === "preview-concordance") {
            const res = await api.concordanceLibrary({ doc_id, terms, context, pages });
            lastPreviewResult = res.text;
            const slot = document.getElementById("lib-preview-output-slot");
            if (slot) slot.innerHTML = renderPreviewOutputHtml();
            else renderBrowseLibraryTab();
          } else {
            await api.attachReading(paperId, {
              ...scope,
              kind: "concordance",
              doc_id,
              doc_title,
              terms,
              context,
              pages,
              pull: true,
            });
            state.libraryTab = "attached";
            await libCallbacks.onPaperReadingsChanged();
            showToast("Pulled & attached concordance extract.", "success");
          }
        } finally {
          actBtn.disabled = false;
        }
        return;
      }

      if (act === "preview-search" || act === "attach-search") {
        const scope = readSelectedTargetScope();
        const query = (
          document.getElementById("lib-search-query")?.value ??
          browseForm.searchQuery ??
          ""
        ).trim();
        const rawSearchDoc = (
          document.getElementById("lib-search-doc-id")?.value ??
          (browseForm.searchDocIdEdited
            ? browseForm.searchDocId
            : state.selectedLibraryDoc.doc_id || "")
        ).trim();
        const doc_id = rawSearchDoc || null;
        const folder = (
          document.getElementById("lib-search-folder")?.value ??
          browseForm.searchFolder ??
          ""
        ).trim();
        browseForm.searchQuery = query;
        browseForm.searchDocId = rawSearchDoc;
        browseForm.searchDocIdEdited = true;
        browseForm.searchFolder = folder;
        if (!query) {
          showToast("Enter a search query first.", "info");
          return;
        }

        actBtn.disabled = true;
        try {
          if (act === "preview-search") {
            const res = await api.searchLibrary({ query, doc_id, folder });
            lastPreviewResult = res.text;
            const slot = document.getElementById("lib-preview-output-slot");
            if (slot) slot.innerHTML = renderPreviewOutputHtml();
            else renderBrowseLibraryTab();
          } else {
            await api.attachReading(paperId, {
              ...scope,
              kind: "search",
              doc_id: doc_id || "",
              doc_title: doc_id || `Library Search: ${query}`,
              query,
              folder,
              pull: true,
            });
            state.libraryTab = "attached";
            await libCallbacks.onPaperReadingsChanged();
            showToast("Pulled & attached search extract.", "success");
          }
        } finally {
          actBtn.disabled = false;
        }
        return;
      }

      if (act === "run-suggest-readings") {
        const target = resolveSuggestTargetPart(state.currentPaper);
        if (!target) {
          showToast("Select a Part first.", "info");
          return;
        }
        state.activeSuggestPartId = target.part.id;
        actBtn.disabled = true;
        try {
          await runSuggestReadingsInDrawer(target.part.id);
        } finally {
          actBtn.disabled = false;
        }
        return;
      }

      if (act === "attach-suggestion") {
        const partId = Number(actBtn.dataset.partId);
        const suggIdx = Number(actBtn.dataset.suggIdx);
        const scopeType = actBtn.dataset.scopeType || "part";
        const found = findPartInPaper(state.currentPaper, partId);
        const entry = state.partSuggestedReadings.get(partId);
        const sugg = entry?.data?.suggestions?.[suggIdx];
        if (!found || !sugg || !sugg.attach_payload) return;

        let scopeId = found.part.id;
        if (scopeType === "paragraph") scopeId = found.paragraph.id;
        else if (scopeType === "section") scopeId = found.section.id;
        else if (scopeType === "paper") scopeId = paperId;

        actBtn.disabled = true;
        try {
          await flushPendingAutosaves();
          await api.attachReading(paperId, {
            ...sugg.attach_payload,
            scope_type: scopeType,
            scope_id: scopeId,
          });
          sugg.already_attached = true;
          if (!Array.isArray(sugg.attached_scopes)) sugg.attached_scopes = [];
          if (!sugg.attached_scopes.includes(scopeType)) {
            sugg.attached_scopes.push(scopeType);
          }
          await libCallbacks.onPaperReadingsChanged();
          const slot = document.getElementById("lib-suggest-output-slot");
          if (slot) slot.innerHTML = renderSuggestOutputHtml(state.currentPaper);
          showToast(`Attached passage to ${scopeType}.`, "success");
        } finally {
          actBtn.disabled = false;
        }
        return;
      }

      if (act === "run-verify-quote") {
        const doc_id = (
          document.getElementById("lib-verify-doc-id")?.value ??
          state.selectedLibraryDoc.doc_id ??
          ""
        ).trim();
        const quote = (
          document.getElementById("lib-verify-quote")?.value ??
          browseForm.verifyQuote ??
          ""
        ).trim();
        const pageRaw = (
          document.getElementById("lib-verify-page")?.value ??
          browseForm.verifyPage ??
          ""
        ).trim();
        if (!doc_id || !quote) {
          showToast("Enter both a doc_id and a direct quotation to verify.", "info");
          return;
        }
        const page = pageRaw ? Number(pageRaw) : null;
        if (page !== null && (!Number.isInteger(page) || page < 1)) {
          showToast("Page hint must be a positive whole number.", "error");
          return;
        }
        state.selectedLibraryDoc = { ...state.selectedLibraryDoc, doc_id };
        browseForm.verifyQuote = quote;
        browseForm.verifyPage = pageRaw;
        actBtn.disabled = true;
        try {
          const payload = page !== null ? { doc_id, quote, page } : { doc_id, quote };
          const res = await api.verifyLibraryQuote(payload);
          lastVerifyOutput = res.verification || {
            match_type: "exact",
            doc_id,
            detail: res.text,
          };
          const slot = document.getElementById("lib-verify-output-slot");
          if (slot) slot.innerHTML = renderVerifyOutputHtml();
          else renderBrowseLibraryTab();
        } finally {
          actBtn.disabled = false;
        }
      }
    } catch (err) {
      showToast(err.message, "error");
    }
  });
}
