/**
 * Readings & PDF Library MCP Drawer:
 * - Attached Extracts viewer (with printed page markers, scope re-binding, 1-click refresh, detach)
 * - Live PDF Library MCP browser (`list_documents`, `document_info`, `read_pages`, `concordance`, `search`, `verify_quote`)
 */

import { api } from "./api.js";
import {
  escapeHtml,
  findPartInPaper,
  listPaperScopes,
  showToast,
  state,
} from "./state.js";

let libCallbacks = {
  onPaperReadingsChanged: async () => {},
  onOpenSettings: () => {},
};

let lastPreviewResult = null;
let lastBrowseDocsOutput = "";
let lastDocInfoOutput = "";
let lastVerifyOutput = null;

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
  state.libraryDrawerOpen = false;
  const drawer = document.getElementById("library-drawer");
  if (drawer) drawer.classList.add("hidden");
}

function syncLibraryTabsUi() {
  document.querySelectorAll("[data-lib-tab]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.libTab === state.libraryTab);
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

  let readings = paper.readings || [];
  let filterBanner = "";

  if (state.filterPartId) {
    const foundPart = findPartInPaper(paper, state.filterPartId);
    if (foundPart) {
      try {
        const res = await api.listReadings(paper.id, state.filterPartId);
        readings = res.readings || [];
      } catch {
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
            <div style="display: flex; gap: 4px;">
              <button class="btn btn-ghost" type="button" data-lib-action="refresh-reading" data-reading-id="${
                r.id
              }" title="Re-fetch extract from PDF Library server">Refresh</button>
              <button class="btn btn-danger-ghost" type="button" data-lib-action="delete-reading" data-reading-id="${
                r.id
              }" title="Detach reading extract">&times;</button>
            </div>
          </div>

          <div class="form-field" style="margin: 6px 0;">
            <label>Bound Scope (${escapeHtml(describeScope(paper, r.scope_type, r.scope_id))})</label>
            <select class="form-select" data-lib-action="rebind-scope" data-reading-id="${r.id}">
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

  let toolFormHtml = "";
  if (sub === "documents") {
    toolFormHtml = `
      <div class="form-field">
        <label>Filter Documents (title / author / folder)</label>
        <div style="display: flex; gap: 6px;">
          <input type="text" id="lib-doc-query" class="form-input" style="flex: 1;" placeholder="e.g. Earman, Maudlin, spacetime..." />
          <button class="btn btn-primary" type="button" data-lib-action="run-list-docs">List</button>
        </div>
      </div>
      <div class="form-field">
        <label>Inspect Document Info / TOC by <code>doc_id</code></label>
        <div style="display: flex; gap: 6px;">
          <input type="text" id="lib-info-doc-id" class="form-input" style="flex: 1;" value="${docIdVal}" placeholder="doc_id" />
          <button class="btn btn-light" type="button" data-lib-action="run-doc-info">Info</button>
        </div>
      </div>
      ${
        lastBrowseDocsOutput
          ? `<div class="reading-card"><strong>Documents:</strong><pre class="reading-extract-pre">${escapeHtml(
              lastBrowseDocsOutput
            )}</pre></div>`
          : ""
      }
      ${
        lastDocInfoOutput
          ? `<div class="reading-card"><strong>Document Info:</strong><pre class="reading-extract-pre">${escapeHtml(
              lastDocInfoOutput
            )}</pre></div>`
          : ""
      }
    `;
  } else if (sub === "pages") {
    toolFormHtml = `
      <div class="form-field">
        <label>Document ID (<code>doc_id</code>)</label>
        <input type="text" id="lib-pages-doc-id" class="form-input" value="${docIdVal}" placeholder="e.g. earman-norton-1987" />
      </div>
      <div class="form-field">
        <label>Citation / Display Title</label>
        <input type="text" id="lib-pages-doc-title" class="form-input" value="${docTitleVal}" placeholder="e.g. Earman & Norton (1987)" />
      </div>
      <div class="form-grid">
        <div class="form-field">
          <label>Start Page</label>
          <input type="number" id="lib-pages-start" class="form-input" value="1" min="1" />
        </div>
        <div class="form-field">
          <label>End Page (optional)</label>
          <input type="number" id="lib-pages-end" class="form-input" placeholder="e.g. 5" min="1" />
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
        <label>Document ID (<code>doc_id</code>)</label>
        <input type="text" id="lib-conc-doc-id" class="form-input" value="${docIdVal}" placeholder="e.g. maudlin-1988" />
      </div>
      <div class="form-field">
        <label>Citation / Display Title</label>
        <input type="text" id="lib-conc-doc-title" class="form-input" value="${docTitleVal}" placeholder="e.g. Maudlin (1988)" />
      </div>
      <div class="form-field">
        <label>Terms</label>
        <input type="text" id="lib-conc-terms" class="form-input" placeholder="e.g. metric essentialism diffeomorphism" />
      </div>
      <div class="form-grid">
        <div class="form-field">
          <label>Surrounding Sentences</label>
          <input type="number" id="lib-conc-context" class="form-input" value="1" min="0" max="5" />
        </div>
        <div class="form-field">
          <label>Page Filter (optional)</label>
          <input type="text" id="lib-conc-pages" class="form-input" placeholder="e.g. 82-95" />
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
        <label>Full-Text Query</label>
        <input type="text" id="lib-search-query" class="form-input" placeholder='e.g. "Leibniz equivalence" substantivalism' />
      </div>
      <div class="form-grid">
        <div class="form-field">
          <label>Restrict to <code>doc_id</code> (optional)</label>
          <input type="text" id="lib-search-doc-id" class="form-input" value="${docIdVal}" placeholder="All documents" />
        </div>
        <div class="form-field">
          <label>Folder (optional)</label>
          <input type="text" id="lib-search-folder" class="form-input" placeholder="e.g. spacetime" />
        </div>
      </div>
      <div style="display: flex; gap: 8px; margin-top: 4px;">
        <button class="btn btn-light" type="button" data-lib-action="preview-search">Run Search</button>
        <button class="btn btn-primary" type="button" data-lib-action="attach-search">Pull &amp; Attach Extract</button>
      </div>
    `;
  } else if (sub === "verify") {
    const vHtml = lastVerifyOutput
      ? `<div class="reading-card" style="margin-top: 10px;">
          <div>
            <span class="quote-badge ${escapeHtml(lastVerifyOutput.match_type)}">${escapeHtml(
          lastVerifyOutput.match_type.replace("_", " ")
        )}</span>
            <strong>${escapeHtml(lastVerifyOutput.doc_id)}</strong>
            ${lastVerifyOutput.page ? `(p. ${escapeHtml(lastVerifyOutput.page)})` : ""}
          </div>
          <pre class="reading-extract-pre">${escapeHtml(lastVerifyOutput.detail || "")}</pre>
        </div>`
      : "";
    toolFormHtml = `
      <div class="form-field">
        <label>Document ID (<code>doc_id</code>)</label>
        <input type="text" id="lib-verify-doc-id" class="form-input" value="${docIdVal}" placeholder="e.g. earman-norton-1987" />
      </div>
      <div class="form-field">
        <label>Direct Quotation to Verify</label>
        <textarea id="lib-verify-quote" class="form-textarea" style="min-height: 76px; font-family: var(--font-serif);" placeholder="Paste exact quotation..."></textarea>
      </div>
      <button class="btn btn-primary" type="button" data-lib-action="run-verify-quote">Verify Quote</button>
      ${vHtml}
    `;
  }

  const previewHtml =
    lastPreviewResult && sub !== "documents" && sub !== "verify"
      ? `<div class="reading-card" style="margin-top: 12px;">
          <strong>Preview:</strong>
          <pre class="reading-extract-pre">${escapeHtml(lastPreviewResult)}</pre>
        </div>`
      : "";

  container.innerHTML = `
    ${configAlert}
    ${renderScopeSelectorHtml(paper)}

    <div class="lib-subtabs">
      <button class="lib-subtab ${sub === "documents" ? "active" : ""}" type="button" data-lib-subtool="documents">Browse &amp; Info</button>
      <button class="lib-subtab ${sub === "pages" ? "active" : ""}" type="button" data-lib-subtool="pages">Read Pages</button>
      <button class="lib-subtab ${sub === "concordance" ? "active" : ""}" type="button" data-lib-subtool="concordance">Concordance</button>
      <button class="lib-subtab ${sub === "search" ? "active" : ""}" type="button" data-lib-subtool="search">Search</button>
      <button class="lib-subtab ${sub === "verify" ? "active" : ""}" type="button" data-lib-subtool="verify">Verify Quote</button>
    </div>

    ${toolFormHtml}
    ${previewHtml}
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

  drawer.addEventListener("change", async (ev) => {
    const target = ev.target;
    if (target.id === "lib-target-scope") {
      readSelectedTargetScope();
      return;
    }
    if (target.dataset.libAction === "rebind-scope") {
      const readingId = Number(target.dataset.readingId);
      const [scope_type, rawId] = target.value.split(":");
      try {
        await api.updateReading(readingId, {
          scope_type,
          scope_id: Number(rawId),
        });
        await libCallbacks.onPaperReadingsChanged();
        showToast("Updated reading scope.", "success");
      } catch (err) {
        showToast(err.message, "error");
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

      if (act === "refresh-reading") {
        const readingId = Number(actBtn.dataset.readingId);
        actBtn.disabled = true;
        actBtn.textContent = "Refreshing…";
        try {
          await api.refreshReading(readingId);
          await libCallbacks.onPaperReadingsChanged();
          await renderAttachedReadingsTab();
          showToast("Refreshed extract from PDF Library.", "success");
        } finally {
          actBtn.disabled = false;
        }
        return;
      }

      if (act === "delete-reading") {
        const readingId = Number(actBtn.dataset.readingId);
        await api.deleteReading(readingId);
        await libCallbacks.onPaperReadingsChanged();
        await renderAttachedReadingsTab();
        showToast("Detached reading extract.", "info");
        return;
      }

      if (act === "run-list-docs") {
        const q = (document.getElementById("lib-doc-query")?.value || "").trim();
        actBtn.disabled = true;
        try {
          const res = await api.listLibraryDocuments(q, 60, 0);
          lastBrowseDocsOutput = res.text || "(no documents returned)";
          renderBrowseLibraryTab();
        } finally {
          actBtn.disabled = false;
        }
        return;
      }

      if (act === "run-doc-info") {
        const docId = (document.getElementById("lib-info-doc-id")?.value || "").trim();
        if (!docId) {
          showToast("Enter a doc_id first.", "info");
          return;
        }
        state.selectedLibraryDoc = { doc_id: docId, doc_title: docId };
        actBtn.disabled = true;
        try {
          const res = await api.getLibraryDocumentInfo(docId);
          lastDocInfoOutput = res.text || "(no document info)";
          renderBrowseLibraryTab();
        } finally {
          actBtn.disabled = false;
        }
        return;
      }

      if (act === "preview-pages" || act === "attach-pages") {
        const scope = readSelectedTargetScope();
        const doc_id = (document.getElementById("lib-pages-doc-id")?.value || "").trim();
        const doc_title = (document.getElementById("lib-pages-doc-title")?.value || doc_id).trim();
        const start_page = Number(document.getElementById("lib-pages-start")?.value || 1);
        const endRaw = (document.getElementById("lib-pages-end")?.value || "").trim();
        const end_page = endRaw ? Number(endRaw) : null;
        state.selectedLibraryDoc = { doc_id, doc_title };

        actBtn.disabled = true;
        try {
          if (act === "preview-pages") {
            const res = await api.readLibraryPages({ doc_id, start_page, end_page });
            lastPreviewResult = res.text;
            renderBrowseLibraryTab();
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
            await libCallbacks.onPaperReadingsChanged();
            state.libraryTab = "attached";
            await renderLibraryDrawer();
            showToast("Pulled & attached page range extract.", "success");
          }
        } finally {
          actBtn.disabled = false;
        }
        return;
      }

      if (act === "preview-concordance" || act === "attach-concordance") {
        const scope = readSelectedTargetScope();
        const doc_id = (document.getElementById("lib-conc-doc-id")?.value || "").trim();
        const doc_title = (document.getElementById("lib-conc-doc-title")?.value || doc_id).trim();
        const terms = (document.getElementById("lib-conc-terms")?.value || "").trim();
        const context = Number(document.getElementById("lib-conc-context")?.value || 1);
        const pages = (document.getElementById("lib-conc-pages")?.value || "").trim();
        state.selectedLibraryDoc = { doc_id, doc_title };

        actBtn.disabled = true;
        try {
          if (act === "preview-concordance") {
            const res = await api.concordanceLibrary({ doc_id, terms, context, pages });
            lastPreviewResult = res.text;
            renderBrowseLibraryTab();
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
            await libCallbacks.onPaperReadingsChanged();
            state.libraryTab = "attached";
            await renderLibraryDrawer();
            showToast("Pulled & attached concordance extract.", "success");
          }
        } finally {
          actBtn.disabled = false;
        }
        return;
      }

      if (act === "preview-search" || act === "attach-search") {
        const scope = readSelectedTargetScope();
        const query = (document.getElementById("lib-search-query")?.value || "").trim();
        const doc_id = (document.getElementById("lib-search-doc-id")?.value || "").trim() || null;
        const folder = (document.getElementById("lib-search-folder")?.value || "").trim();

        actBtn.disabled = true;
        try {
          if (act === "preview-search") {
            const res = await api.searchLibrary({ query, doc_id, folder });
            lastPreviewResult = res.text;
            renderBrowseLibraryTab();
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
            await libCallbacks.onPaperReadingsChanged();
            state.libraryTab = "attached";
            await renderLibraryDrawer();
            showToast("Pulled & attached search extract.", "success");
          }
        } finally {
          actBtn.disabled = false;
        }
        return;
      }

      if (act === "run-verify-quote") {
        const doc_id = (document.getElementById("lib-verify-doc-id")?.value || "").trim();
        const quote = (document.getElementById("lib-verify-quote")?.value || "").trim();
        actBtn.disabled = true;
        try {
          const res = await api.verifyLibraryQuote({ doc_id, quote });
          lastVerifyOutput = res.verification || {
            match_type: "exact",
            doc_id,
            detail: res.text,
          };
          renderBrowseLibraryTab();
        } finally {
          actBtn.disabled = false;
        }
      }
    } catch (err) {
      showToast(err.message, "error");
    }
  });
}
