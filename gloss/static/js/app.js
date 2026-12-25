/**
 * Gloss Frontend Application Bootstrap & Workspace Controller.
 */

import { api } from "./api.js";
import {
  attachEditorEvents,
  closeMovePartPanel,
  configureEditorCallbacks,
  focusPartById,
  insertQuoteIntoActivePart,
  loadPartEvaluationHistory,
  loadPartRevisions,
  renderOutlineEditor,
  resolveActivePartId,
  setFocusMode,
  setReadinessFilter,
  stepFocusedPart,
  toggleFocusMode,
  togglePartExample,
  triggerPartCoach,
  updateSweepDirtyBadge,
} from "./editor.js";
import {
  attachLibraryEvents,
  closeLibraryDrawer,
  configureLibraryCallbacks,
  openLibraryDrawer,
  openLibrarySuggestionsForPart,
  openLibraryVerifyQuote,
  renderLibraryDrawer,
  resetLibraryPaperState,
} from "./library.js";
import {
  attachManuscriptEvents,
  configureManuscriptCallbacks,
  renderCompanionPane,
  renderManuscriptPreview,
  triggerDownloadExport,
} from "./manuscript.js";
import {
  attachModalEvents,
  configureModalCallbacks,
  openApiKeyPromptModal,
  openDiagnosticsModal,
  openImportOutlineModal,
  openNewPaperModal,
  openParseOutlineModal,
  openSettingsModal,
  openTemplatePickerModal,
} from "./modals.js";
import {
  clearAllCoachTimers,
  discardPendingAutosaves,
  escapeHtml,
  findPartInPaper,
  flushPendingAutosaves,
  hasPendingAutosaves,
  pinReadingInState,
  setCompanionMode,
  showToast,
  state,
  syncPinnedReading,
} from "./state.js";
import {
  formatAccuracyPreviewSummary,
  needsApiKeySetup,
} from "./workbench_helpers.js";

let loadPaperToken = 0;
let loadingPaper = false;
let sweepPreviewToken = 0;
let pollInFlight = false;

async function refreshPaperSelect(selectFirstIfMissing = false) {
  const res = await api.listPapers();
  state.papers = res.papers || [];
  const select = document.getElementById("paper-select");
  if (select) {
    select.innerHTML = state.papers
      .map((p) => {
        const selected = state.currentPaper && state.currentPaper.id === p.id ? "selected" : "";
        return `<option value="${p.id}" ${selected}>${escapeHtml(p.title)}</option>`;
      })
      .join("");
  }

  if (selectFirstIfMissing) {
    if (state.papers.length > 0) {
      await loadPaper(state.papers[0].id);
    } else {
      state.currentPaper = null;
      renderOutlineEditor();
    }
  }
}

async function loadPaper(paperId, options = {}) {
  const reqToken = ++loadPaperToken;
  loadingPaper = true;
  try {
    await fetchAndApplyPaper(paperId, reqToken, options);
  } finally {
    if (reqToken === loadPaperToken) loadingPaper = false;
  }
}

async function fetchAndApplyPaper(paperId, reqToken, { resetDismissedRed = false }) {
  const select = document.getElementById("paper-select");
  // The select changes before its event. Keep it on the actual document until
  // the replacement is ready and the author has resolved any failed writes.
  if (state.currentPaper && select) select.value = String(state.currentPaper.id);
  const source = state.currentPaper;
  const switchingPaper = !source || source.id !== Number(paperId);
  const superseded = () => reqToken !== loadPaperToken || state.currentPaper !== source;
  let tree;
  for (let attempt = 0; ; attempt++) {
    await flushPendingAutosaves();
    if (superseded()) return;
    const failed = state.failedSaves.size > 0;
    if (failed && !window.confirm(
      "Some edits could not be saved. Discard them and load the paper from disk? Cancel to keep editing and retry by changing the affected field."
    )) return;

    const version = state.editVersion;
    try {
      tree = await api.getPaper(paperId);
    } catch (err) {
      if (superseded()) return;
      throw err;
    }
    if (superseded()) return;
    if (version === state.editVersion && !hasPendingAutosaves() && (failed || !state.failedSaves.size)) {
      if (failed) discardPendingAutosaves();
      break;
    }
    if (switchingPaper) {
      showToast("You continued editing. Your current paper is still open.", "info");
      return;
    }
    // Do not lose a committed structural change or a completed background sweep.
    // Retry once after a quiet interval. If the author is still working, use the
    // existing idle refresh instead of repeatedly replacing an active textarea.
    if (attempt > 0) {
      state.pendingSweepReload = true;
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 400));
    if (superseded()) return;
    if (isUserActivelyEditing() || state.failedSaves.size) {
      state.pendingSweepReload = true;
      return;
    }
  }
  clearAllCoachTimers();
  state.partCoachSeq.clear();
  state.partCoachHint.clear();
  state.pendingSweepReload = false;
  if (switchingPaper) {
    state.openExamples.clear();
    state.openCritiques.clear();
    state.dismissedRedCritiques.clear();
    state.openHistory.clear();
    state.partEvaluations.clear();
    state.openRevisions.clear();
    state.partRevisions.clear();
    state.partQuoteChecking.clear();
    state.partQuoteDetailOpen.clear();
    state.partSuggestedReadings.clear();
    state.activeSuggestPartId = null;
    state.readinessFilter = "all";
    state.readinessJumpIndex = 0;
    state.focusedPartId = null;
    state.filterPartId = null;
    state.pinnedReadingId = null;
    state.openMovePartId = null;
    state.sweepPreviewData = null;
    state.sweepPreviewError = null;
    closeSweepPreviewPopover();
    resetLibraryPaperState();
  } else {
    state.partEvaluations.clear();
    state.partRevisions.clear();
    if (resetDismissedRed) {
      state.dismissedRedCritiques.clear();
    }
  }

  state.currentPaper = tree;
  syncPinnedReading(tree);
  if (switchingPaper || !state.activeScope) {
    state.activeScope = { scope_type: "paper", scope_id: tree.id };
  }

  if (select) select.value = String(tree.id);

  renderOutlineEditor();
  if (state.sweepPreviewOpen) {
    loadSweepPreview({ skipFlush: true });
  }
  if (state.openHistory.size > 0) {
    for (const openPartId of Array.from(state.openHistory)) {
      if (findPartInPaper(tree, openPartId)) {
        loadPartEvaluationHistory(openPartId, true);
      } else {
        state.openHistory.delete(openPartId);
      }
    }
  }
  if (state.openRevisions.size > 0) {
    for (const openPartId of Array.from(state.openRevisions)) {
      if (findPartInPaper(tree, openPartId)) {
        loadPartRevisions(openPartId, true);
      } else {
        state.openRevisions.delete(openPartId);
      }
    }
  }
  if (state.libraryDrawerOpen) {
    await renderLibraryDrawer();
  }
}

function isUserActivelyEditing() {
  const active = document.activeElement;
  if (!active) return false;
  const tag = active.tagName;
  if (tag !== "TEXTAREA" && tag !== "INPUT") return false;
  const editorRoot = document.getElementById("outline-editor-root");
  return Boolean(editorRoot?.contains(active) || active.closest("#paper-fields"));
}

function isModalOpen() {
  const backdrop = document.getElementById("modal-backdrop");
  return Boolean(backdrop && !backdrop.classList.contains("hidden"));
}

async function runPaperAccuracySweep(targetPaperId, force = false) {
  await flushPendingAutosaves();
  const res = await api.sweepPaperAccuracy(targetPaperId, Boolean(force));
  if (state.currentPaper && state.currentPaper.id === targetPaperId) {
    await loadPaper(targetPaperId, { resetDismissedRed: true });
  }
  if (force) {
    showToast(`Full re-grade complete: ${res.evaluated_count} Part(s) graded.`, "success");
  } else {
    showToast(
      `Sweep complete: ${res.evaluated_count} graded, ${res.skipped_unchanged_count} unchanged skipped.`,
      "success"
    );
  }
  return res;
}

async function duplicateCurrentPaper(triggerBtn = null) {
  if (!state.currentPaper) {
    showToast("Select a paper to duplicate.", "info");
    return;
  }
  const sourcePaperId = state.currentPaper.id;
  const origText = triggerBtn ? triggerBtn.textContent : "";
  if (triggerBtn) {
    triggerBtn.disabled = true;
    triggerBtn.textContent = "Duplicating…";
  }
  try {
    await flushPendingAutosaves();
    if (!state.currentPaper || state.currentPaper.id !== sourcePaperId) return;
    if (state.failedSaves.size) {
      showToast("Save the current edits before duplicating this paper.", "error");
      return;
    }
    const cloned = await api.duplicatePaper(sourcePaperId, {});
    await refreshPaperSelect(false);
    await loadPaper(cloned.id);
    showToast(`Duplicated paper as "${cloned.title}".`, "success");
  } catch (err) {
    showToast(`Duplicate failed: ${err.message}`, "error");
  } finally {
    if (triggerBtn && document.contains(triggerBtn)) {
      triggerBtn.disabled = false;
      triggerBtn.textContent = origText;
    }
  }
}

function closeSweepPreviewPopover({ restoreFocus = false } = {}) {
  state.sweepPreviewOpen = false;
  const popover = document.getElementById("sweep-preview-popover");
  const btn = document.getElementById("sweep-preview-btn");
  if (popover) popover.classList.add("hidden");
  if (btn) {
    btn.setAttribute("aria-expanded", "false");
    if (restoreFocus && typeof btn.focus === "function") {
      btn.focus();
    }
  }
}

function renderSweepPreviewPopover() {
  const popover = document.getElementById("sweep-preview-popover");
  if (!popover) return;
  if (!state.sweepPreviewOpen) {
    popover.classList.add("hidden");
    return;
  }
  popover.classList.remove("hidden");

  if (!state.currentPaper) {
    popover.innerHTML = `<div class="sweep-pop-body"><p class="sweep-pop-muted">Select a paper to inspect sweep status.</p></div>`;
    return;
  }

  const headerHtml = `
    <div class="sweep-pop-header">
      <div>
        <div class="sweep-pop-title">Hourly Accuracy Sweep Preview</div>
        <div class="sweep-pop-sub">Exact dirty vs. cached inspection (zero LLM calls)</div>
      </div>
      <div style="display: flex; gap: 4px; align-items: center;">
        <button class="btn btn-ghost" type="button" data-sweep-action="refresh" ${
          state.sweepPreviewLoading ? "disabled" : ""
        } style="font-size: 11px;">Refresh</button>
        <button class="btn btn-ghost" type="button" data-sweep-action="close" aria-label="Close sweep preview">&times;</button>
      </div>
    </div>
  `;

  if (state.sweepPreviewLoading && !state.sweepPreviewData) {
    popover.innerHTML = `${headerHtml}<div class="sweep-pop-body"><p class="sweep-pop-muted">Checking dirty vs. cached Parts&hellip;</p></div>`;
    return;
  }

  if (state.sweepPreviewError) {
    popover.innerHTML = `${headerHtml}<div class="sweep-pop-body"><div class="sweep-pop-error">${escapeHtml(
      state.sweepPreviewError
    )}</div></div>`;
    return;
  }

  const data = state.sweepPreviewData;
  if (!data) {
    popover.innerHTML = `${headerHtml}<div class="sweep-pop-body"><p class="sweep-pop-muted">No preview loaded yet.</p></div>`;
    return;
  }

  const summary = formatAccuracyPreviewSummary(data);
  const dirtyParts = Array.isArray(data.dirty_parts) ? data.dirty_parts : [];
  const cachedParts = Array.isArray(data.cached_parts) ? data.cached_parts : [];
  const frontier = data.frontier || {};
  const scheduler = data.scheduler || {};

  const frontierNote = frontier.configured
    ? `<span class="sweep-frontier-ok">Frontier: ${escapeHtml(
        [frontier.provider, frontier.model].filter(Boolean).join(" / ")
      )}</span>`
    : `<span class="sweep-frontier-warn">Frontier key not configured · <button class="btn-link" type="button" data-sweep-action="open-api-key-prompt">Set API Key</button></span>`;

  const schedNote = scheduler.enabled
    ? scheduler.next_run_at
      ? `Next hourly sweep: ${new Date(scheduler.next_run_at).toLocaleTimeString([], {
          hour: "2-digit",
          minute: "2-digit",
        })}`
      : `Every ${scheduler.interval_seconds || 3600}s`
    : "Scheduler paused";

  const dirtyListHtml =
    dirtyParts.length === 0
      ? `<div class="sweep-empty-ok">All drafted Parts match their last graded hash (${summary.cachedCount} cached, 0 dirty).</div>`
      : `<div class="sweep-dirty-list">
          ${dirtyParts
            .map((item) => {
              const isMod = item.reason === "modified_since_last_grade";
              const reasonLabel = isMod ? "Modified since last grade" : "Never graded";
              const reasonCls = isMod ? "reason-modified" : "reason-ungraded";
              const st = item.accuracy_status || "ungraded";
              const textPreview = item.job || item.draft_excerpt || "(no job)";
              return `
                <div class="sweep-part-row">
                  <div class="sweep-part-main">
                    <div class="sweep-part-head">
                      <span class="grade-dot ${escapeHtml(st)}"></span>
                      <span class="sweep-part-code">Part ${escapeHtml(item.code || "")}</span>
                      <span class="sweep-reason-pill ${reasonCls}">${escapeHtml(reasonLabel)}</span>
                    </div>
                    <div class="sweep-part-desc">${escapeHtml(textPreview)}</div>
                  </div>
                  <button
                    class="btn btn-light sweep-jump-btn"
                    type="button"
                    data-sweep-jump-part="${item.part_id}"
                  >Jump</button>
                </div>
              `;
            })
            .join("")}
        </div>`;

  const cachedDetailsHtml =
    cachedParts.length > 0
      ? `<details class="sweep-cached-details">
          <summary>Cached Parts skipped by default sweep (${cachedParts.length})</summary>
          <div class="sweep-cached-list">
            ${cachedParts
              .map(
                (item) => `
                  <div class="sweep-cached-row">
                    <span class="grade-dot ${escapeHtml(item.accuracy_status || "ungraded")}"></span>
                    <span class="sweep-part-code">Part ${escapeHtml(item.code || "")}</span>
                    <span class="sweep-cached-excerpt">${escapeHtml(
                      item.job || item.draft_excerpt || ""
                    )}</span>
                    <button class="btn btn-ghost sweep-jump-btn" type="button" data-sweep-jump-part="${
                      item.part_id
                    }">Jump</button>
                  </div>
                `
              )
              .join("")}
          </div>
        </details>`
      : "";

  popover.innerHTML = `
    ${headerHtml}
    <div class="sweep-pop-body">
      <div class="sweep-counts-grid">
        <div class="sweep-count-card is-dirty">
          <div class="sweep-count-num">${summary.dirtyCount}</div>
          <div class="sweep-count-label">Dirty (will grade)</div>
          <div class="sweep-count-sub">${summary.modifiedCount} modified &middot; ${summary.neverGradedCount} ungraded</div>
        </div>
        <div class="sweep-count-card is-cached">
          <div class="sweep-count-num">${summary.cachedCount}</div>
          <div class="sweep-count-label">Cached (skipped)</div>
          <div class="sweep-count-sub">Hash unchanged</div>
        </div>
        <div class="sweep-count-card is-empty">
          <div class="sweep-count-num">${summary.emptyCount}</div>
          <div class="sweep-count-label">Empty</div>
          <div class="sweep-count-sub">No draft prose</div>
        </div>
      </div>

      <div class="sweep-meta-line">
        ${frontierNote}
        <span class="sweep-sched-note">${escapeHtml(schedNote)}</span>
      </div>

      <div class="sweep-section-heading">Dirty Parts Inspector (${dirtyParts.length})</div>
      ${dirtyListHtml}
      ${cachedDetailsHtml}
    </div>
    <div class="sweep-pop-footer">
      <button
        class="btn btn-primary"
        type="button"
        data-sweep-action="run-dirty"
        ${summary.canGradeDirty ? "" : "disabled"}
        title="Run frontier accuracy sweep on dirty/changed Parts only (force=false)"
      >Grade Changed Parts Now (${summary.dirtyCount})</button>
      <button
        class="btn btn-light"
        type="button"
        data-sweep-action="run-force"
        ${summary.canGradeForce ? "" : "disabled"}
        title="Force full frontier re-grade of all drafted Parts including cached ones (force=true)"
      >Force Full Re-grade (${summary.forceCount})</button>
    </div>
  `;
}

async function loadSweepPreview({ skipFlush = false } = {}) {
  const paper = state.currentPaper;
  if (!paper) return;
  const targetPaperId = paper.id;
  const reqToken = ++sweepPreviewToken;

  state.sweepPreviewLoading = true;
  state.sweepPreviewError = null;
  if (state.sweepPreviewOpen) renderSweepPreviewPopover();

  try {
    if (!skipFlush) {
      await flushPendingAutosaves();
      if (reqToken !== sweepPreviewToken || state.currentPaper?.id !== targetPaperId) return;
    }
    const data = await api.getPaperAccuracyPreview(targetPaperId);
    if (reqToken !== sweepPreviewToken || state.currentPaper?.id !== targetPaperId) return;
    state.sweepPreviewData = data;
    state.sweepPreviewError = null;
    updateSweepDirtyBadge(data.dirty_count);
  } catch (err) {
    if (reqToken !== sweepPreviewToken) return;
    state.sweepPreviewError = err.message || "Failed to load sweep preview.";
  } finally {
    if (reqToken === sweepPreviewToken) {
      state.sweepPreviewLoading = false;
      if (state.sweepPreviewOpen) renderSweepPreviewPopover();
    }
  }
}

function attachTablistArrowNav(containerSelector, tabSelector) {
  const container = document.querySelector(containerSelector);
  if (!container) return;
  container.addEventListener("keydown", (ev) => {
    if (ev.altKey || ev.ctrlKey || ev.metaKey || ev.shiftKey) return;
    if (
      ev.key !== "ArrowLeft" &&
      ev.key !== "ArrowRight" &&
      ev.key !== "Home" &&
      ev.key !== "End"
    ) {
      return;
    }
    const tabs = Array.from(container.querySelectorAll(tabSelector));
    if (tabs.length < 2) return;
    const currentTab = ev.target.closest?.(tabSelector);
    const curIdx = currentTab ? tabs.indexOf(currentTab) : -1;
    if (curIdx === -1) return;

    ev.preventDefault();
    let nextIdx = curIdx;
    if (ev.key === "ArrowRight") {
      nextIdx = (curIdx + 1) % tabs.length;
    } else if (ev.key === "ArrowLeft") {
      nextIdx = (curIdx - 1 + tabs.length) % tabs.length;
    } else if (ev.key === "Home") {
      nextIdx = 0;
    } else if (ev.key === "End") {
      nextIdx = tabs.length - 1;
    }
    const nextTab = tabs[nextIdx];
    if (nextTab) {
      if (typeof nextTab.focus === "function") nextTab.focus();
      if (nextTab.dataset.viewMode) setViewMode(nextTab.dataset.viewMode);
      else nextTab.click();
    }
  });
}

// A disclosure (not an ARIA menu): the panel also contains a select, tabs and form fields.
function attachCommandMenu() {
  const button = document.getElementById("gloss-menu-btn");
  const menu = document.getElementById("gloss-menu");
  const select = document.getElementById("paper-select");
  const close = (restore = false) => {
    menu.hidden = true;
    button.setAttribute("aria-expanded", "false");
    if (restore) button.focus();
  };
  button.addEventListener("click", () => {
    if (!menu.hidden) return close(true);
    closeSweepPreviewPopover();
    menu.hidden = false;
    button.setAttribute("aria-expanded", "true");
    menu.scrollTop = 0;
    select.focus({ preventScroll: true });
  });
  // Restore focus before a command opens a modal or moves focus to the draft.
  menu.addEventListener("click", (event) => {
    if (event.target.closest("button")) close(true);
  }, true);
  select.addEventListener("change", () => close(true));
  const outside = (event) => {
    if (!menu.hidden && !menu.contains(event.target) && !button.contains(event.target)) close();
  };
  document.addEventListener("pointerdown", outside);
  document.addEventListener("focusin", outside);
  document.addEventListener("keydown", (event) => {
    if (menu.hidden || event.key !== "Escape") return;
    event.preventDefault();
    event.stopPropagation();
    close(true);
  }, true);
}

function setViewMode(mode) {
  state.viewMode = mode;
  document.getElementById("view-label").textContent =
    document.querySelector(`[data-view-mode="${mode}"]`).textContent.trim();
  if (mode === "manuscript" && state.companionMode !== "manuscript") {
    setCompanionMode("manuscript");
  }
  const grid = document.getElementById("workspace-grid");
  if (grid) {
    grid.classList.remove("mode-outline", "mode-split", "mode-manuscript");
    grid.classList.add(`mode-${mode}`);
  }
  document.querySelectorAll("[data-view-mode]").forEach((btn) => {
    const active = btn.dataset.viewMode === mode;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
  renderCompanionPane({
    syncScroll: mode === "split" && state.companionMode === "manuscript",
  });
}

async function pollSchedulerStatus() {
  const pill = document.getElementById("scheduler-status-pill");
  if (!pill || pollInFlight) return;
  pollInFlight = true;
  try {
    const hadBaseline = state.schedulerStatus !== null;
    const prevLastRun = state.schedulerStatus?.last_run_at ?? null;
    const st = await api.getSchedulerStatus();
    state.schedulerStatus = st;

    if (!st.enabled) {
      pill.textContent = "Hourly Accuracy: paused";
    } else if (st.running) {
      pill.textContent = "Hourly Accuracy: grading…";
    } else if (!st.frontier_configured) {
      pill.textContent = "Hourly Accuracy: frontier key needed";
    } else if (st.next_run_at) {
      const nextTime = new Date(st.next_run_at).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
      });
      pill.textContent = `Hourly Accuracy: next check ${nextTime}`;
    } else {
      pill.textContent = `Hourly Accuracy: every ${st.interval_seconds}s`;
    }

    // Flag reload whenever a background hourly sweep completed since our baseline poll
    if (
      hadBaseline &&
      st.last_run_at &&
      st.last_run_at !== prevLastRun &&
      st.last_run_summary?.evaluated_count > 0
    ) {
      state.pendingSweepReload = true;
    }

    if (
      state.pendingSweepReload &&
      !loadingPaper &&
      state.currentPaper &&
      !hasPendingAutosaves() &&
      !state.failedSaves.size &&
      state.partCoachLoading.size === 0 &&
      state.partQuoteChecking.size === 0 &&
      !isUserActivelyEditing() &&
      !isModalOpen()
    ) {
      await loadPaper(state.currentPaper.id, { resetDismissedRed: true });
    }
  } catch {
    pill.textContent = "Hourly Accuracy: offline";
  } finally {
    pollInFlight = false;
  }
}

function syncApiKeyStatusButton() {
  const btn = document.getElementById("api-key-status-btn");
  if (!btn) return;
  const settings = state.settings;
  const unconfigured = needsApiKeySetup(settings);
  btn.classList.toggle("hidden", !unconfigured);
  if (!unconfigured) return;

  const missing = [];
  if (settings && !settings.frontier_configured) missing.push("Frontier Accuracy");
  if (settings && !settings.fast_configured) missing.push("Fast Coach");
  btn.title =
    missing.length > 0
      ? `${missing.join(" & ")} API key needed — click to configure`
      : "Configure an API key for AI coaching, examples, and accuracy grading";
}

async function initApp() {
  configureEditorCallbacks({
    onReloadPaper: async (paperId) => loadPaper(paperId),
    onReloadPaperList: async (selectFirst = false) => refreshPaperSelect(selectFirst),
    onOpenLibraryForScope: (scope, filterPartId) => openLibraryDrawer(scope, filterPartId),
    onOpenLibrarySuggestions: (partId, preloaded) =>
      openLibrarySuggestionsForPart(partId, preloaded),
    onOpenLibraryVerifyQuote: (docId, quote) => openLibraryVerifyQuote(docId, quote),
    onOpenSettings: () => openSettingsModal(),
    onOpenApiKeyPrompt: (opts) => openApiKeyPromptModal(opts),
    onOutlineJump: () => {
      if (state.viewMode === "manuscript") setViewMode("outline");
      if (window.innerWidth <= 960) document.getElementById("navigator-rail").classList.add("collapsed");
    },
    onFocusModeChanged: (enabled) => {
      if (enabled && state.viewMode === "manuscript") {
        setViewMode("outline");
      }
    },
  });

  configureLibraryCallbacks({
    onPaperReadingsChanged: async () => {
      if (state.currentPaper) {
        await loadPaper(state.currentPaper.id);
      }
    },
    onOpenSettings: () => openSettingsModal(),
    onPinReadingToSplit: (readingId) => {
      pinReadingInState(readingId, { switchToReading: true });
      closeLibraryDrawer();
      setViewMode("split");
      showToast("Pinned reading side-by-side in Split View.", "info");
    },
  });

  configureManuscriptCallbacks({
    onFocusPart: (partId) => {
      if (!partId || !state.currentPaper) return;
      if (state.viewMode === "manuscript") {
        setViewMode("split");
      }
      if (state.readinessFilter !== "all") {
        setReadinessFilter("all", { jump: false });
      }
      focusPartById(partId, { focusDraft: true, scroll: true });
    },
    onInsertQuote: (quoteText, meta) => {
      insertQuoteIntoActivePart(quoteText, meta);
    },
    onOpenLibrary: () => openLibraryDrawer(),
    onCompanionModeChanged: (mode) => {
      if (mode === "reading" && state.viewMode !== "split") {
        setViewMode("split");
      }
    },
  });

  configureModalCallbacks({
    onPaperCreated: async (paperId) => {
      await refreshPaperSelect(false);
      await loadPaper(paperId);
    },
    onPaperUpdated: async (paperId) => {
      await refreshPaperSelect(false);
      await loadPaper(paperId);
    },
    onSettingsUpdated: async () => {
      state.settings = await api.getSettings();
      syncApiKeyStatusButton();
      if (state.settings?.fast_configured) {
        let clearedMissingHint = false;
        for (const [pid, hint] of Array.from(state.partCoachHint.entries())) {
          if (hint === "missing_api_key") {
            state.partCoachHint.delete(pid);
            clearedMissingHint = true;
          }
        }
        if (clearedMissingHint && state.currentPaper) {
          renderOutlineEditor();
        }
      }
      state.sweepPreviewData = null;
      await pollSchedulerStatus();
      if (state.sweepPreviewOpen && state.currentPaper) {
        await loadSweepPreview({ skipFlush: true });
      }
      if (state.libraryDrawerOpen) {
        await renderLibraryDrawer();
      }
    },
    onJumpToPart: (partId) => {
      if (!partId || !state.currentPaper) return;
      if (state.viewMode === "manuscript") {
        setViewMode("outline");
      }
      if (state.readinessFilter !== "all") {
        setReadinessFilter("all", { jump: false });
      }
      focusPartById(partId, { focusDraft: true, scroll: true });
    },
    onRunSweep: async (paperId) => {
      try {
        await runPaperAccuracySweep(paperId);
      } catch (err) {
        if (err.code === "missing_api_key") {
          showToast("Configure a Frontier Accuracy API key first.", "error");
          openApiKeyPromptModal({
            reason: "missing_api_key",
            slot: "frontier",
            message: err.message || "",
          });
        } else {
          showToast(err.message, "error");
        }
      }
    },
  });

  attachEditorEvents();
  attachLibraryEvents();
  attachManuscriptEvents();
  attachModalEvents();

  // The native host pauses window close until debounced and in-flight writes settle.
  const host = window.chrome?.webview;
  host?.addEventListener("message", async ({ data }) => {
    const request = typeof data === "string" && data.match(/^gloss:close:([0-9]+)$/);
    if (!request) return;
    await flushPendingAutosaves();
    const invalidTitle = [...document.querySelectorAll('.paper-title-input, .section-title-input')]
      .some((input) => !input.value.trim());
    const status = state.failedSaves.size || invalidTitle ? "unsaved" : "saved";
    host.postMessage(`gloss:${request[1]}:${status}`);
  });

  // Warn before page unload when unsaved debounced/in-flight autosaves exist
  window.addEventListener("beforeunload", (ev) => {
    if (hasPendingAutosaves() || state.failedSaves.size) {
      ev.preventDefault();
      ev.returnValue = "";
    }
  });

  // Start navigator rail collapsed on narrow viewports so toggle button opens it as a slide-over drawer
  if (typeof window.innerWidth === "number" && window.innerWidth <= 960) {
    document.getElementById("navigator-rail")?.classList.add("collapsed");
  }

  attachCommandMenu();
  document.getElementById("toggle-nav-btn")?.addEventListener("click", () => {
    document.getElementById("navigator-rail")?.classList.toggle("collapsed");
  });

  document.getElementById("paper-select")?.addEventListener("change", async (ev) => {
    const pid = Number(ev.target.value);
    if (!pid) return;
    try {
      await loadPaper(pid);
    } catch (err) {
      showToast(`Could not open the paper: ${err.message}`, "error");
    }
  });

  document.getElementById("new-paper-btn")?.addEventListener("click", () => openNewPaperModal());
  document.getElementById("duplicate-paper-btn")?.addEventListener("click", (ev) => {
    duplicateCurrentPaper(ev.currentTarget);
  });
  document
    .getElementById("import-outline-btn")
    ?.addEventListener("click", () => openImportOutlineModal());
  document
    .getElementById("parse-outline-btn")
    ?.addEventListener("click", () => openParseOutlineModal());
  document
    .getElementById("load-sample-btn")
    ?.addEventListener("click", () => openTemplatePickerModal());

  document.querySelectorAll("[data-view-mode]").forEach((btn) => {
    btn.addEventListener("click", () => setViewMode(btn.dataset.viewMode));
  });
  attachTablistArrowNav(".view-mode-group", "[data-view-mode]");
  attachTablistArrowNav(".companion-tabs", "[data-companion-mode]");
  attachTablistArrowNav(".drawer-tabs", "[data-lib-tab]");

  document.querySelectorAll("[data-export-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.exportMode = btn.dataset.exportMode === "annotated" ? "annotated" : "clean";
      document.querySelectorAll("[data-export-mode]").forEach((el) => {
        const active = el.dataset.exportMode === state.exportMode;
        el.classList.toggle("active", active);
        el.setAttribute("aria-pressed", active ? "true" : "false");
      });
      renderManuscriptPreview();
    });
  });

  document.getElementById("include-footnotes-toggle")?.addEventListener("change", (ev) => {
    state.includeFootnotes = ev.target.checked;
    renderManuscriptPreview();
  });

  document.getElementById("include-placeholders-toggle")?.addEventListener("change", (ev) => {
    state.includePlaceholders = ev.target.checked;
    renderManuscriptPreview();
  });

  document
    .getElementById("export-md-btn")
    ?.addEventListener("click", () => triggerDownloadExport("markdown"));
  document
    .getElementById("ms-export-md-btn")
    ?.addEventListener("click", () => triggerDownloadExport("markdown"));
  document
    .getElementById("export-tex-btn")
    ?.addEventListener("click", () => triggerDownloadExport("latex"));
  document
    .getElementById("ms-export-tex-btn")
    ?.addEventListener("click", () => triggerDownloadExport("latex"));
  document
    .getElementById("export-json-btn")
    ?.addEventListener("click", () => triggerDownloadExport("json"));

  document.getElementById("toggle-focus-btn")?.addEventListener("click", () => {
    toggleFocusMode();
  });

  document.getElementById("open-diagnostics-btn")?.addEventListener("click", () => {
    openDiagnosticsModal();
  });

  document.getElementById("paper-stats-strip")?.addEventListener("click", (ev) => {
    const chip = ev.target.closest("[data-readiness-filter]");
    if (!chip || !state.currentPaper) return;
    setReadinessFilter(chip.dataset.readinessFilter, { jump: true, cycleIfSame: true });
  });

  // Keyboard-first Box Navigation, Diagnostics & Focus Mode shortcuts
  window.addEventListener("keydown", async (ev) => {
    if (isModalOpen()) return;

    const drawerEl = document.getElementById("library-drawer");
    const focusInLibrary = Boolean(
      state.libraryDrawerOpen &&
        drawerEl &&
        document.activeElement &&
        drawerEl.contains(document.activeElement)
    );

    // Escape closes sweep preview popover, focused Library drawer, open Move panel, or exits Focus Mode
    if (ev.key === "Escape") {
      if (state.sweepPreviewOpen) {
        ev.preventDefault();
        closeSweepPreviewPopover({ restoreFocus: true });
        return;
      }
      if (focusInLibrary) {
        ev.preventDefault();
        closeLibraryDrawer();
        return;
      }
      if (state.openMovePartId !== null) {
        ev.preventDefault();
        closeMovePartPanel({ restoreFocus: true });
        return;
      }
      if (state.focusMode) {
        ev.preventDefault();
        setFocusMode(false);
      }
      return;
    }

    if (!state.currentPaper) return;
    if (focusInLibrary) return;

    const isAltOnly = ev.altKey && !ev.ctrlKey && !ev.metaKey && !ev.shiftKey;

    // Alt+S: toggle Split-Screen Writing Workbench view
    if (isAltOnly && (ev.code === "KeyS" || ev.key.toLowerCase() === "s")) {
      if (ev.repeat) return;
      ev.preventDefault();
      setViewMode(state.viewMode === "split" ? "outline" : "split");
      return;
    }

    // Alt+R: toggle Split View Pinned Reading companion pane
    if (isAltOnly && (ev.code === "KeyR" || ev.key.toLowerCase() === "r")) {
      if (ev.repeat) return;
      ev.preventDefault();
      if (state.viewMode === "split" && state.companionMode === "reading") {
        setCompanionMode("manuscript");
        renderCompanionPane({ syncScroll: true });
      } else {
        setCompanionMode("reading");
        setViewMode("split");
      }
      return;
    }

    // Alt+F: toggle Focus Mode (works even from Manuscript view; switches to Outline automatically)
    if (isAltOnly && (ev.code === "KeyF" || ev.key.toLowerCase() === "f")) {
      if (ev.repeat) return;
      ev.preventDefault();
      toggleFocusMode();
      return;
    }

    // Alt+D: open Paper Argument-Chain Diagnostics modal
    if (isAltOnly && (ev.code === "KeyD" || ev.key.toLowerCase() === "d")) {
      if (ev.repeat) return;
      ev.preventDefault();
      openDiagnosticsModal();
      return;
    }

    // Outline box shortcuts only apply when the outline editor pane is visible
    if (state.viewMode === "manuscript") return;

    // Alt+ArrowUp / Alt+ArrowDown: jump between Part draft textareas across paragraphs/sections
    if (isAltOnly && (ev.key === "ArrowUp" || ev.key === "ArrowDown")) {
      ev.preventDefault();
      stepFocusedPart(ev.key === "ArrowUp" ? -1 : 1);
      return;
    }

    // Ctrl+Enter / Cmd+Enter: trigger immediate SSE coach on focused Part
    if ((ev.ctrlKey || ev.metaKey) && !ev.altKey && !ev.shiftKey && ev.key === "Enter") {
      if (ev.repeat) return;
      const partId = resolveActivePartId();
      if (!partId) return;
      ev.preventDefault();
      const found = findPartInPaper(state.currentPaper, partId);
      if (!found) return;
      const draftEl = document.querySelector(`[data-field="part-draft"][data-part-id="${partId}"]`);
      const draftVal = draftEl ? draftEl.value : found.part.draft_text || "";
      if (!draftVal.trim()) {
        showToast("Write at least a phrase in this Part before coaching.", "info");
        return;
      }
      found.part.draft_text = draftVal;
      await triggerPartCoach(partId, draftVal, { explicit: true });
      return;
    }

    // Alt+E: toggle Example drawer on focused Part (uses ev.code for macOS Option+E compatibility)
    if (isAltOnly && (ev.code === "KeyE" || ev.key.toLowerCase() === "e")) {
      if (ev.repeat) return;
      const partId = resolveActivePartId();
      if (!partId) return;
      ev.preventDefault();
      togglePartExample(partId);
    }
  });

  document.getElementById("toggle-library-btn")?.addEventListener("click", () => {
    if (state.libraryDrawerOpen) closeLibraryDrawer();
    else {
      openLibraryDrawer();
      document.getElementById("close-library-btn")?.focus();
    }
  });

  document.getElementById("api-key-status-btn")?.addEventListener("click", () => {
    openApiKeyPromptModal({ reason: "topbar" });
  });

  document.getElementById("open-settings-btn")?.addEventListener("click", () => {
    openSettingsModal();
  });

  // Sweep Preview popover toggle & inspector actions
  document.getElementById("sweep-preview-btn")?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    if (state.sweepPreviewOpen) {
      closeSweepPreviewPopover();
      return;
    }
    state.sweepPreviewOpen = true;
    ev.currentTarget.setAttribute("aria-expanded", "true");
    renderSweepPreviewPopover();
    loadSweepPreview();
  });

  document.getElementById("sweep-preview-popover")?.addEventListener("click", async (ev) => {
    ev.stopPropagation();
    const jumpBtn = ev.target.closest("[data-sweep-jump-part]");
    if (jumpBtn && state.currentPaper) {
      const partId = Number(jumpBtn.dataset.sweepJumpPart);
      closeSweepPreviewPopover();
      if (state.viewMode === "manuscript") {
        setViewMode("outline");
      }
      if (state.readinessFilter !== "all") {
        setReadinessFilter("all", { jump: false });
      }
      focusPartById(partId, { focusDraft: true, scroll: true });
      return;
    }

    const actBtn = ev.target.closest("[data-sweep-action]");
    if (!actBtn) return;
    const action = actBtn.dataset.sweepAction;

    if (action === "close") {
      closeSweepPreviewPopover({ restoreFocus: true });
      return;
    }
    if (action === "refresh") {
      await loadSweepPreview();
      return;
    }
    if (action === "open-settings") {
      closeSweepPreviewPopover();
      openSettingsModal();
      return;
    }
    if (action === "open-api-key-prompt") {
      closeSweepPreviewPopover();
      openApiKeyPromptModal({ reason: "sweep_preview", slot: "frontier" });
      return;
    }
    if ((action === "run-dirty" || action === "run-force") && state.currentPaper) {
      const force = action === "run-force";
      const targetPaperId = state.currentPaper.id;
      const popover = document.getElementById("sweep-preview-popover");
      const actionBtns = popover
        ? Array.from(popover.querySelectorAll('[data-sweep-action="run-dirty"], [data-sweep-action="run-force"]'))
        : [actBtn];
      const origLabel = actBtn.textContent;
      actionBtns.forEach((b) => {
        b.disabled = true;
      });
      actBtn.textContent = force ? "Re-grading all…" : "Grading changed…";
      try {
        await runPaperAccuracySweep(targetPaperId, force);
        if (state.sweepPreviewOpen && state.currentPaper?.id === targetPaperId) {
          await loadSweepPreview({ skipFlush: true });
        }
      } catch (err) {
        if (err.code === "missing_api_key") {
          closeSweepPreviewPopover();
          showToast("Configure a Frontier Accuracy API key first.", "error");
          openApiKeyPromptModal({
            reason: "missing_api_key",
            slot: "frontier",
            message: err.message || "",
          });
        } else {
          showToast(err.message, "error");
        }
      } finally {
        if (document.contains(actBtn)) {
          actBtn.textContent = origLabel;
        }
        if (state.sweepPreviewOpen) {
          renderSweepPreviewPopover();
        }
      }
    }
  });

  document.addEventListener("click", (ev) => {
    if (!state.sweepPreviewOpen) return;
    const wrap = ev.target.closest?.(".sweep-preview-wrap");
    if (!wrap) {
      closeSweepPreviewPopover();
    }
  });

  document.getElementById("run-sweep-btn")?.addEventListener("click", async (ev) => {
    if (!state.currentPaper) return;
    const targetPaperId = state.currentPaper.id;
    const btn = ev.currentTarget;
    btn.disabled = true;
    const orig = btn.textContent;
    btn.textContent = "Grading…";
    try {
      await runPaperAccuracySweep(targetPaperId);
    } catch (err) {
      if (err.code === "missing_api_key") {
        showToast("Configure a Frontier Accuracy API key first.", "error");
        openApiKeyPromptModal({
          reason: "missing_api_key",
          slot: "frontier",
          message: err.message || "",
        });
      } else {
        showToast(err.message, "error");
      }
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  });

  // Initial data load
  try {
    state.settings = await api.getSettings();
    syncApiKeyStatusButton();
    await refreshPaperSelect(false);
    if (state.papers.length > 0) {
      await loadPaper(state.papers[0].id);
    } else {
      renderOutlineEditor();
    }
    await pollSchedulerStatus();
    window.setInterval(pollSchedulerStatus, 15000);
    if (needsApiKeySetup(state.settings) && !state.apiKeyPromptDismissed && !isModalOpen()) {
      openApiKeyPromptModal({ reason: "startup" });
    }
  } catch (err) {
    showToast(`Failed to initialize Gloss: ${err.message}`, "error");
  }
}

window.addEventListener("DOMContentLoaded", initApp);
