/**
 * Centralized reactive client state, per-part coaching/autosave timers, and UI helpers.
 */

export const AUTOSAVE_DEBOUNCE_MS = 400;

export const state = {
  papers: [],
  currentPaper: null, // Full hydrated paper tree
  settings: null,
  schedulerStatus: null,
  pendingSweepReload: false,
  apiKeyPromptDismissed: false,

  viewMode: "outline", // "outline" | "split" | "manuscript"
  companionMode: "manuscript", // "manuscript" | "reading"
  pinnedReadingId: null, // reading.id currently pinned in Split View companion pane
  includePlaceholders: false,
  exportMode: "clean", // "clean" | "annotated"
  includeFootnotes: false,
  templates: [],

  sweepPreviewOpen: false,
  sweepPreviewLoading: false,
  sweepPreviewData: null,
  sweepPreviewError: null,
  openMovePartId: null, // partId whose cross-paragraph Move to Paragraph panel is open

  libraryDrawerOpen: false,
  libraryTab: "attached", // "attached" | "browse"
  librarySubtool: "documents", // "documents" | "pages" | "concordance" | "search" | "verify"
  activeScope: null, // { scope_type: "paper"|"section"|"paragraph"|"part", scope_id: number }
  filterPartId: null, // Optional filter in Attached Extracts tab
  selectedLibraryDoc: { doc_id: "", doc_title: "" },

  openExamples: new Set(), // partIds whose Example strip is expanded
  openCritiques: new Set(), // partIds whose Critique drawer is expanded
  dismissedRedCritiques: new Set(), // Red partIds explicitly collapsed by the author
  openHistory: new Set(), // partIds whose persistent Evaluation History drawer is expanded
  partEvaluations: new Map(), // partId -> { loading, loaded, error, evaluations }
  openRevisions: new Set(), // partIds whose Part Revision Snapshots drawer is expanded
  partRevisions: new Map(), // partId -> { loading, loaded, error, revisions }

  partQuoteChecking: new Set(), // partIds currently verifying quotes via MCP
  partQuoteDetailOpen: new Map(), // partId -> selected quote index (number|null)
  partSuggestedReadings: new Map(), // partId -> { loading, open, data, error }
  activeSuggestPartId: null, // partId currently targeted in Library drawer Suggested tab

  readinessFilter: "all", // "all" | "red" | "yellow" | "green" | "ungraded" | "over_budget"
  readinessJumpIndex: 0,
  focusMode: false,
  focusedPartId: null,

  partCoachSeq: new Map(), // partId -> monotonic integer sequence number
  partCoachAbort: new Map(), // partId -> AbortController
  partCoachTimers: new Map(), // partId -> timeout ID (650ms debounce)
  partCoachLoading: new Set(), // partIds currently awaiting fast coach
  partCoachStream: new Map(), // partId -> { provider, model, chars, partial, mode }
  partCoachHint: new Map(), // partId -> non-fatal inline hint (e.g. missing key)

  autosaveTimers: new Map(), // string key -> { timerId, fn }
  autosaveInFlight: new Map(), // string key -> Promise<void>
  autosaveGeneration: 0,
  editVersion: 0, // Also counts programmatic edits such as inserted quotations.
  failedSaves: new Set(), // A successful, unrelated save must not mask an error.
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
  if (typeof document === "undefined") return;
  const container = document.getElementById("toast-container");
  if (!container) return;
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = message;
  container.appendChild(el);
  globalThis.setTimeout(() => {
    el.remove();
  }, durationMs);
}

export function setAutosaveStatus(label) {
  if (typeof document === "undefined") return;
  const el = document.getElementById("autosave-indicator");
  if (el) el.textContent = label === "Saved" && state.failedSaves.size ? "Save error" : label;
}

export function setCompanionMode(mode) {
  state.companionMode = mode === "reading" ? "reading" : "manuscript";
  return state.companionMode;
}

export function setPinnedReadingId(readingId) {
  if (readingId === null || readingId === undefined || readingId === "") {
    state.pinnedReadingId = null;
    return null;
  }
  const num = Number(readingId);
  state.pinnedReadingId = Number.isInteger(num) && num > 0 ? num : null;
  return state.pinnedReadingId;
}

export function resolvePinnedReading(paper = state.currentPaper, preferredId = state.pinnedReadingId) {
  const readings = Array.isArray(paper?.readings) ? paper.readings : [];
  if (readings.length === 0) return null;
  if (preferredId !== null && preferredId !== undefined) {
    const match = readings.find((r) => Number(r.id) === Number(preferredId));
    if (match) return match;
  }
  return readings[0];
}

export function syncPinnedReading(paper = state.currentPaper) {
  const resolved = resolvePinnedReading(paper, state.pinnedReadingId);
  state.pinnedReadingId = resolved ? Number(resolved.id) : null;
  return resolved;
}

export function pinReadingInState(readingId, { switchToReading = true } = {}) {
  setPinnedReadingId(readingId);
  if (switchToReading) {
    setCompanionMode("reading");
  }
  return {
    companionMode: state.companionMode,
    pinnedReadingId: state.pinnedReadingId,
  };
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
            sIdx,
            pIdx,
            ptIdx,
            code: `${sIdx + 1}.${pIdx + 1}.${ptIdx + 1}`,
          };
        }
      }
    }
  }
  return null;
}

export function getOrderedPartRefs(paper) {
  const ordered = [];
  if (!paper || !Array.isArray(paper.sections)) return ordered;
  paper.sections.forEach((sec, sIdx) => {
    (sec.paragraphs || []).forEach((para, pIdx) => {
      (para.parts || []).forEach((pt, ptIdx) => {
        ordered.push({
          section: sec,
          paragraph: para,
          part: pt,
          sIdx,
          pIdx,
          ptIdx,
          code: `${sIdx + 1}.${pIdx + 1}.${ptIdx + 1}`,
        });
      });
    });
  });
  return ordered;
}

export function extractDirectQuotes(text, minLength = 20) {
  if (!text) return [];
  const matches = [];
  const straightRe = /"([^"]+)"/g;
  const curlyRe = /\u201c([^\u201c\u201d]+)\u201d/g;
  let m;
  while ((m = straightRe.exec(text)) !== null) {
    matches.push({ idx: m.index, raw: m[1] });
  }
  while ((m = curlyRe.exec(text)) !== null) {
    matches.push({ idx: m.index, raw: m[1] });
  }
  matches.sort((a, b) => a.idx - b.idx);
  const seen = new Set();
  const quotes = [];
  for (const item of matches) {
    const normalized = String(item.raw || "")
      .replace(/\s+/g, " ")
      .trim();
    if (normalized.length >= minLength && !seen.has(normalized)) {
      seen.add(normalized);
      quotes.push(normalized);
    }
  }
  return quotes;
}

export function matchesReadinessFilter(part, filter = "all") {
  if (!part) return false;
  const st = part.accuracy_status || "ungraded";
  if (filter === "all") return true;
  if (filter === "over_budget") {
    return Number(part.sentence_count || 0) > 3;
  }
  return st === filter;
}

export function computeReadinessCounts(paper) {
  const counts = {
    all: 0,
    red: 0,
    yellow: 0,
    green: 0,
    ungraded: 0,
    over_budget: 0,
  };
  if (!paper) return counts;
  for (const ref of getOrderedPartRefs(paper)) {
    const pt = ref.part;
    counts.all += 1;
    const st = pt.accuracy_status || "ungraded";
    if (Object.prototype.hasOwnProperty.call(counts, st)) {
      counts[st] += 1;
    } else {
      counts.ungraded += 1;
    }
    if (Number(pt.sentence_count || 0) > 3) {
      counts.over_budget += 1;
    }
  }
  return counts;
}

export function computeParagraphJobRollup(parts) {
  const list = Array.isArray(parts) ? parts : [];
  const total_parts = list.length;
  let drafted_parts = 0;
  let coached_parts = 0;
  let satisfied_parts = 0;
  let partial_parts = 0;
  let uncoached_parts = 0;
  let not_started_parts = 0;
  let over_budget_parts = 0;
  let total_sentences = 0;
  const accuracy_counts = { green: 0, yellow: 0, red: 0, ungraded: 0 };
  const remaining_items = [];
  let next_part_id = null;

  list.forEach((pt, idx) => {
    const draftText = String(pt.draft_text || "");
    const hasDraft = Boolean(draftText.trim());
    if (hasDraft) drafted_parts += 1;

    const sentCnt = Number(pt.sentence_count || 0);
    total_sentences += sentCnt;
    if (sentCnt > 3) over_budget_parts += 1;

    const accSt = String(pt.accuracy_status || "ungraded");
    if (Object.prototype.hasOwnProperty.call(accuracy_counts, accSt)) {
      accuracy_counts[accSt] += 1;
    } else {
      accuracy_counts.ungraded += 1;
    }

    const fb = pt.coach_feedback;
    let rawState = null;
    if (fb && typeof fb === "object") {
      coached_parts += 1;
      if (typeof fb.job_state === "string" && fb.job_state.trim()) {
        rawState = fb.job_state.trim().toLowerCase();
      } else if (typeof fb.complete_for_job === "boolean") {
        rawState = fb.complete_for_job ? "satisfied" : hasDraft ? "partial" : "not_started";
      }
    }

    let bucket = "not_started";
    if (!hasDraft) {
      bucket = "not_started";
      not_started_parts += 1;
    } else if (rawState === "satisfied") {
      bucket = "satisfied";
      satisfied_parts += 1;
    } else if (rawState === "partial") {
      bucket = "partial";
      partial_parts += 1;
    } else {
      bucket = "uncoached";
      uncoached_parts += 1;
    }

    if (bucket !== "satisfied") {
      if (next_part_id === null && pt.id != null) {
        next_part_id = pt.id;
      }
      if (remaining_items.length < 4) {
        let hint = "";
        if (fb && typeof fb === "object") {
          const missing = fb.what_else_to_write || fb.missing_next || [];
          if (Array.isArray(missing)) {
            const first = missing.find((m) => typeof m === "string" && m.trim());
            if (first) hint = first.trim();
          }
        }
        if (!hint) {
          const jobText = String(pt.job || "").trim();
          hint = jobText || `Part ${idx + 1} needs prose`;
        }
        remaining_items.push(hint);
      }
    }
  });

  let status = "not_started";
  let completion_pct = 0;
  let drafted_pct = 0;
  let coverage_ratio = 0;
  let summary = "No parts yet.";

  if (total_parts > 0) {
    coverage_ratio = Number((satisfied_parts / total_parts).toFixed(4));
    completion_pct = Math.round((satisfied_parts / total_parts) * 100);
    drafted_pct = Math.round((drafted_parts / total_parts) * 100);
    if (satisfied_parts === total_parts) {
      status = "satisfied";
      summary = `All ${total_parts} parts satisfy their jobs.`;
    } else if (drafted_parts === 0) {
      status = "not_started";
      summary = `0/${total_parts} parts drafted.`;
    } else {
      status = "partial";
      summary = `${satisfied_parts}/${total_parts} parts satisfied · ${drafted_parts}/${total_parts} drafted`;
    }
    if (over_budget_parts > 0) {
      summary = `${summary} · ${over_budget_parts} over 3-sentence budget`;
    }
  }

  return {
    status,
    rollup_state: status,
    total_parts,
    drafted_parts,
    coached_parts,
    satisfied_parts,
    partial_parts,
    uncoached_parts,
    not_started_parts,
    over_budget_parts,
    total_sentences,
    completion_pct,
    drafted_pct,
    coverage_ratio,
    accuracy_counts,
    remaining_items,
    remaining_gaps: [...remaining_items],
    next_part_id,
    summary,
  };
}

export function updateParagraphRollupInState(paragraphId, serverRollup = null) {
  const paper = state.currentPaper;
  if (!paper) return null;
  for (const sec of paper.sections || []) {
    for (const para of sec.paragraphs || []) {
      if (para.id === paragraphId) {
        para.job_rollup =
          serverRollup && typeof serverRollup === "object"
            ? serverRollup
            : computeParagraphJobRollup(para.parts || []);
        para.rollup = para.job_rollup;
        if (!serverRollup && para.rollup_feedback) {
          para.rollup_stale = true;
        }
        return para.job_rollup;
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
        para.job_rollup = computeParagraphJobRollup(para.parts || []);
        para.rollup = para.job_rollup;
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
  let overBudget = 0;
  for (const sec of paper.sections || []) {
    for (const para of sec.paragraphs || []) {
      for (const pt of para.parts || []) {
        total += 1;
        if ((pt.draft_text || "").trim()) drafted += 1;
        if (Number(pt.sentence_count || 0) > 3) overBudget += 1;
        const st = pt.accuracy_status || "ungraded";
        counts[st] = (counts[st] || 0) + 1;
      }
    }
  }
  paper.part_count = total;
  paper.drafted_part_count = drafted;
  paper.over_budget_part_count = overBudget;
  paper.accuracy_counts = counts;
}

export function nextCoachSeqForPart(partId, persistedSeq = 0) {
  const cur = Math.max(state.partCoachSeq.get(partId) || 0, persistedSeq || 0);
  const next = cur + 1;
  state.partCoachSeq.set(partId, next);
  return next;
}

export function hasPendingAutosaves() {
  return state.autosaveTimers.size > 0 || state.autosaveInFlight.size > 0;
}

function launchAutosaveTask(key, fn, gen = state.autosaveGeneration) {
  const prior = state.autosaveInFlight.get(key) || Promise.resolve();
  let hadError = false;
  const tracked = prior
    .catch(() => {})
    .then(async () => {
      if (gen !== state.autosaveGeneration) return;
      try {
        await fn();
        if (gen === state.autosaveGeneration) state.failedSaves.delete(key);
      } catch (err) {
        if (gen !== state.autosaveGeneration) return;
        hadError = true;
        state.failedSaves.add(key);
        setAutosaveStatus("Save error");
        showToast(`Autosave failed: ${err.message}`, "error");
      }
    })
    .finally(() => {
      if (state.autosaveInFlight.get(key) === tracked) {
        state.autosaveInFlight.delete(key);
      }
      if (gen === state.autosaveGeneration && !hadError && !hasPendingAutosaves()) {
        setAutosaveStatus("Saved");
      }
    });
  state.autosaveInFlight.set(key, tracked);
  return tracked;
}

export function scheduleAutosave(key, fn, delayMs = AUTOSAVE_DEBOUNCE_MS) {
  state.editVersion++;
  const gen = state.autosaveGeneration;
  setAutosaveStatus("Saving…");
  if (state.autosaveTimers.has(key)) {
    globalThis.clearTimeout(state.autosaveTimers.get(key).timerId);
  }
  const timerId = globalThis.setTimeout(() => {
    const entry = state.autosaveTimers.get(key);
    state.autosaveTimers.delete(key);
    if (entry && entry.gen === state.autosaveGeneration) {
      launchAutosaveTask(key, entry.fn, entry.gen);
    }
  }, delayMs);
  state.autosaveTimers.set(key, { timerId, fn, gen });
}

export function cancelAutosaveTimer(key) {
  if (state.autosaveTimers.has(key)) {
    globalThis.clearTimeout(state.autosaveTimers.get(key).timerId);
    state.autosaveTimers.delete(key);
    if (!hasPendingAutosaves()) {
      setAutosaveStatus("Saved");
    }
  }
}

export async function flushAutosaveKeys(keys) {
  const keyList = Array.isArray(keys) ? keys : [keys];
  for (const key of keyList) {
    if (state.autosaveTimers.has(key)) {
      const entry = state.autosaveTimers.get(key);
      state.autosaveTimers.delete(key);
      globalThis.clearTimeout(entry.timerId);
      if (entry.gen === state.autosaveGeneration) {
        launchAutosaveTask(key, entry.fn, entry.gen);
      }
    }
  }
  const waits = keyList
    .map((key) => state.autosaveInFlight.get(key))
    .filter(Boolean);
  if (waits.length > 0) {
    await Promise.allSettled(waits);
  }
}

export async function flushPendingAutosaves() {
  while (state.autosaveTimers.size > 0 || state.autosaveInFlight.size > 0) {
    if (state.autosaveTimers.size > 0) {
      const pending = Array.from(state.autosaveTimers.entries());
      state.autosaveTimers.clear();
      for (const [key, entry] of pending) {
        globalThis.clearTimeout(entry.timerId);
        if (entry.gen === state.autosaveGeneration) {
          launchAutosaveTask(key, entry.fn, entry.gen);
        }
      }
    }
    if (state.autosaveInFlight.size > 0) {
      await Promise.allSettled(Array.from(state.autosaveInFlight.values()));
    }
  }
}

export function discardPendingAutosaves() {
  state.autosaveGeneration += 1;
  state.failedSaves.clear();
  for (const entry of state.autosaveTimers.values()) {
    globalThis.clearTimeout(entry.timerId);
  }
  state.autosaveTimers.clear();
  setAutosaveStatus("Saved");
}

export function clearAllCoachTimers() {
  for (const timer of state.partCoachTimers.values()) {
    globalThis.clearTimeout(timer);
  }
  state.partCoachTimers.clear();
  for (const ctrl of state.partCoachAbort.values()) {
    ctrl.abort();
  }
  state.partCoachAbort.clear();
  state.partCoachLoading.clear();
  state.partCoachStream.clear();
}

export function clearAllPartTimers() {
  clearAllCoachTimers();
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
