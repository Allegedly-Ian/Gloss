/**
 * Gloss Frontend Application Bootstrap & Workspace Controller.
 */

import { api } from "./api.js";
import {
  attachEditorEvents,
  configureEditorCallbacks,
  loadPartEvaluationHistory,
  renderOutlineEditor,
  resolveActivePartId,
  setFocusMode,
  setReadinessFilter,
  stepFocusedPart,
  toggleFocusMode,
  togglePartExample,
  triggerPartCoach,
} from "./editor.js";
import {
  attachLibraryEvents,
  closeLibraryDrawer,
  configureLibraryCallbacks,
  openLibraryDrawer,
  openLibrarySuggestionsForPart,
  openLibraryVerifyQuote,
  renderLibraryDrawer,
} from "./library.js";
import { renderManuscriptPreview, triggerDownloadExport } from "./manuscript.js";
import {
  attachModalEvents,
  configureModalCallbacks,
  openImportOutlineModal,
  openNewPaperModal,
  openParseOutlineModal,
  openSettingsModal,
  openTemplatePickerModal,
} from "./modals.js";
import {
  clearAllCoachTimers,
  escapeHtml,
  findPartInPaper,
  flushPendingAutosaves,
  hasPendingAutosaves,
  showToast,
  state,
} from "./state.js";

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

async function loadPaper(paperId, { resetDismissedRed = false, skipFlush = false } = {}) {
  if (!skipFlush) {
    await flushPendingAutosaves();
  }
  const switchingPaper = !state.currentPaper || state.currentPaper.id !== Number(paperId);
  clearAllCoachTimers();
  state.partCoachSeq.clear();
  state.partCoachLoading.clear();
  state.partCoachHint.clear();
  state.pendingSweepReload = false;
  if (switchingPaper) {
    state.openExamples.clear();
    state.openCritiques.clear();
    state.dismissedRedCritiques.clear();
    state.openHistory.clear();
    state.partEvaluations.clear();
    state.partQuoteChecking.clear();
    state.partQuoteDetailOpen.clear();
    state.partSuggestedReadings.clear();
    state.activeSuggestPartId = null;
    state.readinessFilter = "all";
    state.readinessJumpIndex = 0;
    state.focusedPartId = null;
    state.filterPartId = null;
  } else {
    state.partEvaluations.clear();
    if (resetDismissedRed) {
      state.dismissedRedCritiques.clear();
    }
  }

  const tree = await api.getPaper(paperId);
  state.currentPaper = tree;
  if (switchingPaper || !state.activeScope) {
    state.activeScope = { scope_type: "paper", scope_id: tree.id };
  }

  const select = document.getElementById("paper-select");
  if (select) select.value = String(tree.id);

  renderOutlineEditor();
  if (state.openHistory.size > 0) {
    for (const openPartId of Array.from(state.openHistory)) {
      if (findPartInPaper(tree, openPartId)) {
        loadPartEvaluationHistory(openPartId, true);
      } else {
        state.openHistory.delete(openPartId);
      }
    }
  }
  if (state.libraryDrawerOpen) {
    await renderLibraryDrawer();
  }
}

function setViewMode(mode) {
  state.viewMode = mode;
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
  renderManuscriptPreview();
}

async function pollSchedulerStatus() {
  const pill = document.getElementById("scheduler-status-pill");
  if (!pill) return;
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
      state.currentPaper &&
      !hasPendingAutosaves()
    ) {
      state.pendingSweepReload = false;
      await loadPaper(state.currentPaper.id, { resetDismissedRed: true });
    }
  } catch {
    pill.textContent = "Hourly Accuracy: offline";
  }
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
    onOpenParseOutline: () => openParseOutlineModal(),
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
      await pollSchedulerStatus();
      if (state.libraryDrawerOpen) {
        await renderLibraryDrawer();
      }
    },
  });

  attachEditorEvents();
  attachLibraryEvents();
  attachModalEvents();

  // Topbar bindings
  document.getElementById("toggle-nav-btn")?.addEventListener("click", () => {
    document.getElementById("navigator-rail")?.classList.toggle("collapsed");
  });

  document.getElementById("paper-select")?.addEventListener("change", async (ev) => {
    const pid = Number(ev.target.value);
    if (pid) await loadPaper(pid);
  });

  document.getElementById("new-paper-btn")?.addEventListener("click", () => openNewPaperModal());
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

  document.getElementById("paper-stats-strip")?.addEventListener("click", (ev) => {
    const chip = ev.target.closest("[data-readiness-filter]");
    if (!chip || !state.currentPaper) return;
    setReadinessFilter(chip.dataset.readinessFilter, { jump: true, cycleIfSame: true });
  });

  // Keyboard-first Box Navigation & Focus Mode shortcuts
  window.addEventListener("keydown", async (ev) => {
    const backdrop = document.getElementById("modal-backdrop");
    const modalOpen = Boolean(backdrop && !backdrop.classList.contains("hidden"));
    if (modalOpen) return;

    // Escape exits Focus Mode when no modal is open
    if (ev.key === "Escape") {
      if (state.focusMode) {
        ev.preventDefault();
        setFocusMode(false);
      }
      return;
    }

    if (!state.currentPaper) return;

    // Alt+ArrowUp / Alt+ArrowDown: jump between Part draft textareas across paragraphs/sections
    if (ev.altKey && !ev.ctrlKey && !ev.metaKey && (ev.key === "ArrowUp" || ev.key === "ArrowDown")) {
      ev.preventDefault();
      stepFocusedPart(ev.key === "ArrowUp" ? -1 : 1);
      return;
    }

    // Ctrl+Enter / Cmd+Enter: trigger immediate SSE coach on focused Part
    if ((ev.ctrlKey || ev.metaKey) && !ev.altKey && ev.key === "Enter") {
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
      await triggerPartCoach(partId, draftVal);
      return;
    }

    // Alt+E: toggle Example drawer on focused Part
    if (ev.altKey && !ev.ctrlKey && !ev.metaKey && ev.key.toLowerCase() === "e") {
      const partId = resolveActivePartId();
      if (!partId) return;
      ev.preventDefault();
      togglePartExample(partId);
      return;
    }

    // Alt+F: toggle Focus Mode
    if (ev.altKey && !ev.ctrlKey && !ev.metaKey && ev.key.toLowerCase() === "f") {
      ev.preventDefault();
      toggleFocusMode();
    }
  });

  document.getElementById("toggle-library-btn")?.addEventListener("click", () => {
    if (state.libraryDrawerOpen) closeLibraryDrawer();
    else openLibraryDrawer();
  });

  document.getElementById("open-settings-btn")?.addEventListener("click", () => {
    openSettingsModal();
  });

  document.getElementById("run-sweep-btn")?.addEventListener("click", async (ev) => {
    if (!state.currentPaper) return;
    const btn = ev.currentTarget;
    btn.disabled = true;
    const orig = btn.textContent;
    btn.textContent = "Grading…";
    try {
      await flushPendingAutosaves();
      const res = await api.sweepPaperAccuracy(state.currentPaper.id, false);
      await loadPaper(state.currentPaper.id, { resetDismissedRed: true });
      showToast(
        `Sweep complete: ${res.evaluated_count} graded, ${res.skipped_unchanged_count} unchanged skipped.`,
        "success"
      );
    } catch (err) {
      if (err.code === "missing_api_key") {
        showToast("Configure a Frontier Accuracy API key in Settings first.", "error");
        openSettingsModal();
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
    await refreshPaperSelect(false);
    if (state.papers.length > 0) {
      await loadPaper(state.papers[0].id);
    } else {
      renderOutlineEditor();
    }
    await pollSchedulerStatus();
    window.setInterval(pollSchedulerStatus, 15000);
  } catch (err) {
    showToast(`Failed to initialize Gloss: ${err.message}`, "error");
  }
}

window.addEventListener("DOMContentLoaded", initApp);
