/**
 * Centralized reactive client state, per-part coaching/autosave timers, and UI helpers.
 */

export const state = {
  papers: [],
  currentPaper: null, // Full hydrated paper tree
  settings: null,
  schedulerStatus: null,
  pendingSweepReload: false,

  viewMode: "outline", // "outline" | "split" | "manuscript"
  includePlaceholders: false,

  libraryDrawerOpen: false,
  libraryTab: "attached", // "attached" | "browse"
  librarySubtool: "documents", // "documents" | "pages" | "concordance" | "search" | "verify"
  activeScope: null, // { scope_type: "paper"|"section"|"paragraph"|"part", scope_id: number }
  filterPartId: null, // Optional filter in Attached Extracts tab
  selectedLibraryDoc: { doc_id: "", doc_title: "" },

  openExamples: new Set(), // partIds whose Example strip is expanded
  openCritiques: new Set(), // partIds whose Critique drawer is expanded
  dismissedRedCritiques: new Set(), // Red partIds explicitly collapsed by the author

  partCoachSeq: new Map(), // partId -> monotonic integer sequence number
  partCoachAbort: new Map(), // partId -> AbortController
  partCoachTimers: new Map(), // partId -> timeout ID (650ms debounce)
  partCoachLoading: new Set(), // partIds currently awaiting fast coach
  partCoachHint: new Map(), // partId -> non-fatal inline hint (e.g. missing key)

  autosaveTimers: new Map(), // string key -> timeout ID
};

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function showToast(message, kind = "info", durationMs = 4200) {
  const container = document.getElementById("toast-container");
  if (!container) return;
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = message;
  container.appendChild(el);
  window.setTimeout(() => {
    el.remove();
  }, durationMs);
}

export function setAutosaveStatus(label) {
  const el = document.getElementById("autosave-indicator");
  if (el) el.textContent = label;
}

export function findPartInPaper(paper, partId) {
  if (!paper || !Array.isArray(paper.sections)) return null;
  for (let sIdx = 0; sIdx < paper.sections.length; sIdx += 1) {
    const sec = paper.sections[sIdx];
    for (let pIdx = 0; pIdx < (sec.paragraphs || []).length; pIdx += 1) {
      const para = sec.paragraphs[pIdx];
      for (let ptIdx = 0; ptIdx < (para.parts || []).length; ptIdx += 1) {
        const pt = para.parts[ptIdx];
        if (pt.id === partId) {
          return {
            section: sec,
            paragraph: para,
            part: pt,
            code: `${sIdx + 1}.${pIdx + 1}.${ptIdx + 1}`,
          };
        }
      }
    }
  }
  return null;
}

export function replacePartInState(updatedPart) {
  if (!state.currentPaper || !updatedPart) return;
  for (const sec of state.currentPaper.sections || []) {
    for (const para of sec.paragraphs || []) {
      const idx = (para.parts || []).findIndex((p) => p.id === updatedPart.id);
      if (idx !== -1) {
        para.parts[idx] = { ...para.parts[idx], ...updatedPart };
        if (updatedPart.coach_seq) {
          const prev = state.partCoachSeq.get(updatedPart.id) || 0;
          if (updatedPart.coach_seq > prev) {
            state.partCoachSeq.set(updatedPart.id, updatedPart.coach_seq);
          }
        }
        recomputePaperTallies();
        return;
      }
    }
  }
}

export function recomputePaperTallies() {
  const paper = state.currentPaper;
  if (!paper) return;
  const counts = { ungraded: 0, green: 0, yellow: 0, red: 0 };
  let total = 0;
  let drafted = 0;
  for (const sec of paper.sections || []) {
    for (const para of sec.paragraphs || []) {
      for (const pt of para.parts || []) {
        total += 1;
        if ((pt.draft_text || "").trim()) drafted += 1;
        const st = pt.accuracy_status || "ungraded";
        counts[st] = (counts[st] || 0) + 1;
      }
    }
  }
  paper.part_count = total;
  paper.drafted_part_count = drafted;
  paper.accuracy_counts = counts;
}

export function nextCoachSeqForPart(partId, persistedSeq = 0) {
  const cur = Math.max(state.partCoachSeq.get(partId) || 0, persistedSeq || 0);
  const next = cur + 1;
  state.partCoachSeq.set(partId, next);
  return next;
}

export function clearAllPartTimers() {
  for (const timer of state.partCoachTimers.values()) {
    window.clearTimeout(timer);
  }
  state.partCoachTimers.clear();
  for (const ctrl of state.partCoachAbort.values()) {
    ctrl.abort();
  }
  state.partCoachAbort.clear();
  for (const timer of state.autosaveTimers.values()) {
    window.clearTimeout(timer);
  }
  state.autosaveTimers.clear();
}

export function listPaperScopes(paper) {
  if (!paper) return [];
  const scopes = [
    {
      scope_type: "paper",
      scope_id: paper.id,
      label: `Whole Paper: ${paper.title}`,
    },
  ];
  (paper.sections || []).forEach((sec, sIdx) => {
    scopes.push({
      scope_type: "section",
      scope_id: sec.id,
      label: `Section ${sIdx + 1}: ${sec.title}`,
    });
    (sec.paragraphs || []).forEach((para, pIdx) => {
      const pShort = (para.job || "Paragraph").slice(0, 48);
      scopes.push({
        scope_type: "paragraph",
        scope_id: para.id,
        label: `  Paragraph ${sIdx + 1}.${pIdx + 1}: ${pShort}`,
      });
      (para.parts || []).forEach((pt, ptIdx) => {
        const ptShort = (pt.job || "Part").slice(0, 46);
        scopes.push({
          scope_type: "part",
          scope_id: pt.id,
          label: `    Part ${sIdx + 1}.${pIdx + 1}.${ptIdx + 1}: ${ptShort}`,
        });
      });
    });
  });
  return scopes;
}
