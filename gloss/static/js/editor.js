/**
 * 3-Tier Outline Box Editor (Sections -> Paragraphs -> Atomic 1–3 Sentence Parts),
 * live Navigator Rail, real-time fast sentence/clause coaching, and Accuracy critique drawers.
 */

import { api } from "./api.js";
import {
  renderCompanionPane,
  renderManuscriptPreview,
  syncManuscriptActivePart,
} from "./manuscript.js";
import {
  countAcademicSentences,
  formatSentenceMeter,
  isBoundaryTrigger,
} from "./sentences.js";
import {
  formatQuotedCitationInsertion,
  insertTextAtCursor,
} from "./workbench_helpers.js";
import {
  cancelAutosaveTimer,
  clearAllCoachTimers,
  computeParagraphJobRollup,
  computeReadinessCounts,
  discardPendingAutosaves,
  escapeHtml,
  extractDirectQuotes,
  findPartInPaper,
  flushAutosaveKeys,
  flushPendingAutosaves,
  getOrderedPartRefs,
  matchesReadinessFilter,
  nextCoachSeqForPart,
  recomputePaperTallies,
  replacePartInState,
  scheduleAutosave,
  setAutosaveStatus,
  showToast,
  state,
  updateParagraphRollupInState,
} from "./state.js";

const COACH_DEBOUNCE_MS = 650;

const partDraftSelection = new Map(); // partId -> { start, end }
let lastRenderedPaperId = null;

let callbacks = {
  onReloadPaper: async () => {},
  onReloadPaperList: async () => {},
  onOpenLibraryForScope: () => {},
  onOpenLibrarySuggestions: () => {},
  onOpenLibraryVerifyQuote: () => {},
  onOpenSettings: () => {},
  onOpenApiKeyPrompt: () => {},
  onOutlineJump: () => {},
  onFocusModeChanged: () => {},
};

export function configureEditorCallbacks(cbs) {
  callbacks = { ...callbacks, ...cbs };
}

function isPartModifiedSinceLastGrade(part) {
  if (!part) return false;
  const st = part.accuracy_status || "ungraded";
  if (st !== "green" && st !== "yellow" && st !== "red") return false;
  if (!String(part.draft_text || "").trim()) return false;
  if (typeof part.modified_since_last_grade === "boolean") {
    return part.modified_since_last_grade;
  }
  return Boolean(part.accuracy_stale);
}

export function computeClientDirtyCount(paper) {
  if (!paper) return 0;
  let dirty = 0;
  for (const ref of getOrderedPartRefs(paper)) {
    const pt = ref.part;
    if (!String(pt.draft_text || "").trim()) continue;
    const st = pt.accuracy_status || "ungraded";
    if (st !== "green" && st !== "yellow" && st !== "red") {
      dirty += 1;
    } else if (isPartModifiedSinceLastGrade(pt) || pt.accuracy_stale) {
      dirty += 1;
    }
  }
  return dirty;
}

export function updateSweepDirtyBadge(explicitCount = null) {
  const badge = document.getElementById("sweep-dirty-badge");
  if (!badge) return;
  const count =
    typeof explicitCount === "number" && Number.isFinite(explicitCount)
      ? Math.max(0, Math.trunc(explicitCount))
      : computeClientDirtyCount(state.currentPaper);
  badge.textContent = String(count);
  badge.classList.toggle("has-dirty", count > 0);
}

export function renderStatusStrip() {
  const strip = document.getElementById("paper-stats-strip");
  const badge = document.getElementById("readings-count-badge");
  const paper = state.currentPaper;
  if (!strip) return;
  if (!paper) {
    strip.textContent = "No paper selected.";
    if (badge) badge.textContent = "0";
    updateSweepDirtyBadge(0);
    return;
  }
  const secCount = (paper.sections || []).length;
  const paraCount = (paper.sections || []).reduce(
    (acc, s) => acc + (s.paragraphs || []).length,
    0
  );
  const counts = computeReadinessCounts(paper);
  const activeFilter = state.readinessFilter || "all";
  if (badge) badge.textContent = String((paper.readings || []).length);
  updateSweepDirtyBadge();

  strip.innerHTML = `
    <button class="stat-chip stat-filter-chip ${
      activeFilter === "all" ? "active" : ""
    }" type="button" data-readiness-filter="all" aria-pressed="${
    activeFilter === "all" ? "true" : "false"
  }" title="Show all Parts (${counts.all})">
      ${secCount} Sections &middot; ${paraCount} Paragraphs &middot; ${
    paper.drafted_part_count || 0
  }/${counts.all} Drafted
    </button>
    <span class="status-sep">|</span>
    <button class="stat-chip stat-filter-chip ${
      activeFilter === "green" ? "active" : ""
    }" type="button" data-readiness-filter="green" aria-pressed="${
    activeFilter === "green" ? "true" : "false"
  }" title="Filter &amp; jump to Green Parts">
      <span class="grade-dot green"></span>${counts.green} Green
    </button>
    <button class="stat-chip stat-filter-chip ${
      activeFilter === "yellow" ? "active" : ""
    }" type="button" data-readiness-filter="yellow" aria-pressed="${
    activeFilter === "yellow" ? "true" : "false"
  }" title="Filter &amp; jump to Yellow Parts">
      <span class="grade-dot yellow"></span>${counts.yellow} Yellow
    </button>
    <button class="stat-chip stat-filter-chip ${
      activeFilter === "red" ? "active" : ""
    }" type="button" data-readiness-filter="red" aria-pressed="${
    activeFilter === "red" ? "true" : "false"
  }" title="Filter &amp; jump to Red Parts">
      <span class="grade-dot red"></span>${counts.red} Red
    </button>
    <button class="stat-chip stat-filter-chip ${
      activeFilter === "ungraded" ? "active" : ""
    }" type="button" data-readiness-filter="ungraded" aria-pressed="${
    activeFilter === "ungraded" ? "true" : "false"
  }" title="Filter &amp; jump to Ungraded Parts">
      <span class="grade-dot ungraded"></span>${counts.ungraded} Ungraded
    </button>
    <button class="stat-chip stat-filter-chip stat-filter-over ${
      activeFilter === "over_budget" ? "active" : ""
    }" type="button" data-readiness-filter="over_budget" aria-pressed="${
    activeFilter === "over_budget" ? "true" : "false"
  }" title="Filter &amp; jump to Parts exceeding 3 sentences">
      &gt;3 Sent: ${counts.over_budget}
    </button>
  `;
}

function getFilteredPartRefs(paper, filter = state.readinessFilter || "all") {
  return getOrderedPartRefs(paper).filter((ref) => matchesReadinessFilter(ref.part, filter));
}

export function renderReadinessFilterPanel() {
  const panel = document.getElementById("readiness-filter-panel");
  if (!panel) return;
  const paper = state.currentPaper;
  if (!paper) {
    panel.innerHTML = "";
    return;
  }

  const counts = computeReadinessCounts(paper);
  const activeFilter = state.readinessFilter || "all";
  const matches = getFilteredPartRefs(paper, activeFilter);
  const currentIdx =
    matches.length > 0
      ? Math.max(
          0,
          matches.findIndex((ref) => ref.part.id === state.focusedPartId)
        )
      : -1;

  const chips = [
    { key: "all", label: "All", count: counts.all, dot: "" },
    { key: "red", label: "Red", count: counts.red, dot: "red" },
    { key: "yellow", label: "Yellow", count: counts.yellow, dot: "yellow" },
    { key: "green", label: "Green", count: counts.green, dot: "green" },
    { key: "ungraded", label: "Ungraded", count: counts.ungraded, dot: "ungraded" },
    { key: "over_budget", label: ">3 Sent", count: counts.over_budget, dot: "" },
  ];

  const chipsHtml = chips
    .map((c) => {
      const active = activeFilter === c.key;
      const dotHtml = c.dot ? `<span class="grade-dot ${c.dot}"></span>` : "";
      return `
        <button
          class="readiness-chip ${active ? "active" : ""} chip-${escapeHtml(c.key)}"
          type="button"
          data-readiness-filter="${escapeHtml(c.key)}"
          aria-pressed="${active ? "true" : "false"}"
        >
          ${dotHtml}
          <span>${escapeHtml(c.label)}</span>
          <span class="readiness-chip-count">${c.count}</span>
        </button>
      `;
    })
    .join("");

  const posLabel =
    matches.length === 0
      ? "0 matching Parts"
      : `${currentIdx >= 0 ? currentIdx + 1 : 1} / ${matches.length} matching`;

  panel.innerHTML = `
    <div class="readiness-chips-grid" role="group" aria-label="Filter Parts by readiness">
      ${chipsHtml}
    </div>
    <div class="readiness-jump-bar">
      <span class="readiness-match-label">${escapeHtml(posLabel)}</span>
      <div class="readiness-jump-btns">
        <button
          class="btn btn-ghost readiness-jump-btn"
          type="button"
          data-readiness-jump="prev"
          ${matches.length === 0 ? "disabled" : ""}
          title="Jump to previous matching Part"
        >&uarr; Prev</button>
        <button
          class="btn btn-ghost readiness-jump-btn"
          type="button"
          data-readiness-jump="next"
          ${matches.length === 0 ? "disabled" : ""}
          title="Jump to next matching Part"
        >Next &darr;</button>
      </div>
    </div>
  `;
}

export function renderNavigatorRail() {
  renderReadinessFilterPanel();
  const nav = document.getElementById("navigator-tree");
  if (!nav) return;
  const paper = state.currentPaper;
  if (!paper) {
    nav.innerHTML = "";
    return;
  }

  const activeFilter = state.readinessFilter || "all";
  const html = [];
  let matchedCount = 0;

  (paper.sections || []).forEach((sec, sIdx) => {
    const secParasHtml = [];
    (sec.paragraphs || []).forEach((para, pIdx) => {
      const partBtns = [];
      (para.parts || []).forEach((pt, ptIdx) => {
        if (!matchesReadinessFilter(pt, activeFilter)) return;
        matchedCount += 1;
        const st = pt.accuracy_status || "ungraded";
        const code = `${sIdx + 1}.${pIdx + 1}.${ptIdx + 1}`;
        const label = (pt.job || pt.draft_text || "Part").trim();
        const overTag =
          Number(pt.sentence_count || 0) > 3
            ? `<span class="nav-over-badge" title="${pt.sentence_count} sentences">&gt;3</span>`
            : "";
        const focusedCls = state.focusedPartId === pt.id ? " is-focused" : "";
        partBtns.push(`
          <button class="nav-part-btn${focusedCls}" type="button" data-scroll-part="${pt.id}">
            <span class="grade-dot ${escapeHtml(st)}" data-nav-dot="${pt.id}"></span>
            <span class="nav-part-code">${code}</span>
            <span class="nav-part-job">${escapeHtml(label)}</span>
            ${overTag}
          </button>
        `);
      });

      if (partBtns.length > 0 || activeFilter === "all") {
        secParasHtml.push(`
          <div class="nav-para-group">
            <div class="nav-para-label">&para; ${sIdx + 1}.${pIdx + 1} ${escapeHtml(
          (para.job || "").slice(0, 32)
        )}</div>
            ${partBtns.join("")}
          </div>
        `);
      }
    });

    if (secParasHtml.length > 0 || activeFilter === "all") {
      html.push(`<div class="nav-sec-block">`);
      html.push(
        `<button class="nav-sec-btn" type="button" data-scroll-section="${sec.id}">${escapeHtml(
          sec.title || `Section ${sIdx + 1}`
        )}</button>`
      );
      html.push(secParasHtml.join(""));
      html.push(`</div>`);
    }
  });

  if (matchedCount === 0 && activeFilter !== "all") {
    html.push(`
      <div class="nav-empty-filter">
        <p>No Parts match this readiness filter.</p>
        <button class="btn btn-light" type="button" data-readiness-filter="all">Show All Parts</button>
      </div>
    `);
  }

  nav.innerHTML = html.join("");
}

export function resolveActivePartId() {
  const paper = state.currentPaper;
  if (!paper) return null;
  const activeEl = document.activeElement;
  if (activeEl && typeof activeEl.closest === "function") {
    const card = activeEl.closest("[data-part-id]");
    if (card && card.dataset.partId) {
      const pid = Number(card.dataset.partId);
      if (findPartInPaper(paper, pid)) return pid;
    }
  }
  if (state.focusedPartId && findPartInPaper(paper, state.focusedPartId)) {
    return state.focusedPartId;
  }
  const ordered = getOrderedPartRefs(paper);
  return ordered.length > 0 ? ordered[0].part.id : null;
}

export function setFocusedPart(partId, { updateFocusDom = true } = {}) {
  const paper = state.currentPaper;
  if (!paper || !findPartInPaper(paper, partId)) return;
  const changed = state.focusedPartId !== partId;
  state.focusedPartId = partId;
  document.querySelectorAll(".part-card.is-focused").forEach((el) => {
    if (Number(el.dataset.partId) !== partId) el.classList.remove("is-focused");
  });
  const card = document.getElementById(`part-card-${partId}`);
  if (card) card.classList.add("is-focused");

  document.querySelectorAll(".nav-part-btn.is-focused").forEach((el) => {
    if (Number(el.dataset.scrollPart) !== partId) el.classList.remove("is-focused");
  });
  const navBtn = document.querySelector(`[data-scroll-part="${partId}"]`);
  if (navBtn) navBtn.classList.add("is-focused");

  if (changed) {
    renderReadinessFilterPanel();
    if (state.focusMode && updateFocusDom) {
      applyFocusModeDom();
    }
  }
  syncManuscriptActivePart(partId, { scroll: true });
}

export function focusPartById(partId, { focusDraft = true, scroll = true } = {}) {
  const paper = state.currentPaper;
  if (!paper || !findPartInPaper(paper, partId)) return false;
  callbacks.onOutlineJump();
  state.focusedPartId = partId;
  if (state.focusMode) {
    applyFocusModeDom(partId);
  }
  setFocusedPart(partId, { updateFocusDom: false });
  const card = document.getElementById(`part-card-${partId}`);
  revealThread(card);
  if (scroll && card && typeof card.scrollIntoView === "function") {
    card.scrollIntoView({ behavior: "smooth", block: "center" });
  }
  if (focusDraft) {
    const draftEl = document.querySelector(`[data-field="part-draft"][data-part-id="${partId}"]`);
    if (draftEl && typeof draftEl.focus === "function") {
      draftEl.focus();
      const len = draftEl.value.length;
      if (typeof draftEl.setSelectionRange === "function") {
        draftEl.setSelectionRange(len, len);
      }
    }
  }
  return true;
}

export function stepFocusedPart(delta) {
  const paper = state.currentPaper;
  if (!paper) return false;
  const ordered = getOrderedPartRefs(paper);
  if (ordered.length === 0) return false;
  const activeId = resolveActivePartId();
  const curIdx = ordered.findIndex((ref) => ref.part.id === activeId);
  let nextIdx;
  if (curIdx === -1) {
    nextIdx = delta >= 0 ? 0 : ordered.length - 1;
  } else {
    nextIdx = Math.max(0, Math.min(ordered.length - 1, curIdx + delta));
  }
  return focusPartById(ordered[nextIdx].part.id, { focusDraft: true, scroll: true });
}

export function setReadinessFilter(filter, { jump = true, cycleIfSame = false } = {}) {
  const valid = ["all", "red", "yellow", "green", "ungraded", "over_budget"];
  const next = valid.includes(filter) ? filter : "all";
  if (cycleIfSame && next === state.readinessFilter && next !== "all") {
    jumpReadinessMatch(1);
    return;
  }
  state.readinessFilter = next;
  state.readinessJumpIndex = 0;
  renderStatusStrip();
  renderNavigatorRail();

  if (jump && next !== "all" && state.currentPaper) {
    const matches = getFilteredPartRefs(state.currentPaper, next);
    if (matches.length > 0) {
      focusPartById(matches[0].part.id, { focusDraft: true, scroll: true });
    } else {
      showToast("No Parts match that readiness filter.", "info");
    }
  }
}

export function jumpReadinessMatch(delta = 1) {
  const paper = state.currentPaper;
  if (!paper) return false;
  const matches = getFilteredPartRefs(paper, state.readinessFilter || "all");
  if (matches.length === 0) {
    showToast("No Parts match the active readiness filter.", "info");
    return false;
  }
  const activeId = resolveActivePartId();
  const curPos = matches.findIndex((ref) => ref.part.id === activeId);
  let targetIdx;
  if (curPos === -1) {
    targetIdx = delta >= 0 ? 0 : matches.length - 1;
  } else {
    targetIdx = (curPos + delta + matches.length) % matches.length;
  }
  state.readinessJumpIndex = targetIdx;
  const ok = focusPartById(matches[targetIdx].part.id, { focusDraft: true, scroll: true });
  renderReadinessFilterPanel();
  return ok;
}

export function closeMovePartPanel({ restoreFocus = false } = {}) {
  const openId = state.openMovePartId;
  if (openId === null || openId === undefined) return false;
  state.openMovePartId = null;
  const root = document.getElementById("outline-editor-root");
  const panel = root?.querySelector(`[data-move-part-panel="${openId}"]`);
  if (panel) {
    panel.classList.add("hidden");
    panel.innerHTML = "";
  }
  const toggleBtn = root?.querySelector(
    `[data-action="toggle-move-part-panel"][data-part-id="${openId}"]`
  );
  if (toggleBtn) {
    toggleBtn.classList.remove("active");
    toggleBtn.setAttribute("aria-expanded", "false");
    if (restoreFocus) {
      const tools = toggleBtn.closest("details");
      const target = tools && !tools.open ? tools.querySelector("summary") : toggleBtn;
      if (target?.getClientRects().length) target.focus();
    }
  }
  return true;
}

export function togglePartExample(partId) {
  revealThread(document.getElementById(`part-card-${partId}`));
  const found = findPartInPaper(state.currentPaper, partId);
  if (!found) return;
  const willOpen = !state.openExamples.has(partId);
  if (willOpen) state.openExamples.add(partId);
  else state.openExamples.delete(partId);
  const drawer = document.querySelector(`[data-example-drawer="${partId}"]`);
  if (drawer) drawer.classList.toggle("hidden", !willOpen);
  const btn = document.querySelector(`[data-action="toggle-example"][data-part-id="${partId}"]`);
  if (btn) btn.setAttribute("aria-expanded", willOpen ? "true" : "false");
}

export function renderFocusContextHeader() {
  const header = document.getElementById("focus-context-header");
  if (!header) return;
  const paper = state.currentPaper;
  if (!state.focusMode || !paper) {
    header.classList.add("hidden");
    header.innerHTML = "";
    return;
  }

  const ordered = getOrderedPartRefs(paper);
  const activeId = state.focusedPartId ?? resolveActivePartId();
  const idx = ordered.findIndex((ref) => ref.part.id === activeId);
  const ref = idx >= 0 ? ordered[idx] : ordered[0];
  if (!ref) {
    header.classList.add("hidden");
    header.innerHTML = "";
    return;
  }

  state.focusedPartId = ref.part.id;
  const { section, paragraph, code, sIdx, pIdx } = ref;
  header.classList.remove("hidden");
  header.innerHTML = `
    <div class="focus-header-top">
      <div class="focus-header-title-group">
        <span class="focus-mode-pill">Focus Mode</span>
        <span class="focus-part-counter">Part ${escapeHtml(code)} &middot; ${idx + 1} of ${
    ordered.length
  }</span>
        <span class="focus-shortcuts-hint">
          <code>Alt+&uarr;/&darr;</code> Box &middot;
          <code>Ctrl/&#8984;+Enter</code> Coach &middot;
          <code>Alt+E</code> Example &middot;
          <code>Esc</code> Exit
        </span>
      </div>
      <div class="focus-header-actions">
        <button class="btn btn-light" type="button" data-focus-nav="prev" ${
          idx <= 0 ? "disabled" : ""
        }>&uarr; Prev Box</button>
        <button class="btn btn-light" type="button" data-focus-nav="next" ${
          idx >= ordered.length - 1 ? "disabled" : ""
        }>Next Box &darr;</button>
        <button class="btn btn-primary" type="button" data-focus-action="exit">Exit Focus</button>
      </div>
    </div>
    <div class="focus-pinned-jobs">
      <div class="focus-job-item">
        <span class="focus-job-badge tier-section">Section ${sIdx + 1}</span>
        <span class="focus-job-text"><strong>${escapeHtml(
          section.title || `Section ${sIdx + 1}`
        )}:</strong> ${escapeHtml(section.job || "(no section job stated)")}</span>
      </div>
      <div class="focus-job-item">
        <span class="focus-job-badge tier-paragraph">&para; ${sIdx + 1}.${pIdx + 1} Job</span>
        <span class="focus-job-text">${escapeHtml(
          paragraph.job || "(no paragraph job stated)"
        )}</span>
      </div>
    </div>
    <div class="paragraph-rollup focus-pinned-rollup" data-focus-rollup="${paragraph.id}">
      ${renderParagraphRollupInner(paragraph)}
    </div>
  `;
}

export function applyFocusModeDom(requestedId = null) {
  const shell = document.getElementById("app-shell");
  const pane = document.getElementById("outline-pane");
  const btn = document.getElementById("toggle-focus-btn");
  const hasParts = Boolean(state.currentPaper && getOrderedPartRefs(state.currentPaper).length > 0);
  if (state.focusMode && !hasParts) {
    state.focusMode = false;
  }
  const active = Boolean(state.focusMode && hasParts);

  if (shell) shell.classList.toggle("focus-mode-active", active);
  if (pane) pane.classList.toggle("focus-mode-active", active);
  if (btn) {
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-pressed", active ? "true" : "false");
    btn.textContent = active ? "Exit Focus" : "Focus Mode";
  }

  document.querySelectorAll(".focus-target").forEach((el) => el.classList.remove("focus-target"));
  document
    .querySelectorAll(".focus-ancestor")
    .forEach((el) => el.classList.remove("focus-ancestor"));

  if (!active) {
    renderFocusContextHeader();
    return;
  }

  // During keyboard navigation the old textarea still owns DOM focus.
  const targetId = requestedId ?? resolveActivePartId();
  if (!targetId) {
    renderFocusContextHeader();
    return;
  }
  const found = findPartInPaper(state.currentPaper, targetId);
  if (!found) {
    renderFocusContextHeader();
    return;
  }

  state.focusedPartId = targetId;
  revealThread(document.getElementById(`part-card-${targetId}`));
  document.getElementById(`part-card-${targetId}`)?.classList.add("focus-target", "is-focused");
  document.getElementById(`paragraph-card-${found.paragraph.id}`)?.classList.add("focus-ancestor");
  document.getElementById(`section-card-${found.section.id}`)?.classList.add("focus-ancestor");
  renderFocusContextHeader();
}

export function setFocusMode(enabled) {
  const next = Boolean(enabled);
  if (next && !state.currentPaper) {
    showToast("Open a paper before entering Focus Mode.", "info");
    return;
  }
  if (next && getOrderedPartRefs(state.currentPaper).length === 0) {
    showToast("Add at least one Part before entering Focus Mode.", "info");
    return;
  }
  state.focusMode = next;
  if (next) {
    callbacks.onFocusModeChanged(true);
    const targetId = resolveActivePartId();
    if (targetId) {
      state.focusedPartId = targetId;
    }
    applyFocusModeDom();
    if (state.focusedPartId) {
      focusPartById(state.focusedPartId, { focusDraft: true, scroll: false });
    }
  } else {
    applyFocusModeDom();
    callbacks.onFocusModeChanged(false);
  }
}

export function toggleFocusMode() {
  setFocusMode(!state.focusMode);
}

function renderAccuracyPillInner(part) {
  const st = part.accuracy_status || "ungraded";
  const labels = {
    ungraded: "Ungraded",
    green: "Green · Accurate",
    yellow: "Yellow · Caution",
    red: "Red · Issue",
  };
  const labelText = Object.hasOwn(labels, st) ? labels[st] : "Ungraded";
  const staleHtml =
    part.accuracy_stale && st !== "ungraded"
      ? `<span class="stale-tag">(edited)</span>`
      : "";
  return `<span class="grade-dot ${escapeHtml(st)}"></span><span>${labelText}</span>${staleHtml}`;
}

function renderParagraphRollupInner(para) {
  const rollup = para.job_rollup || computeParagraphJobRollup(para.parts || []);
  const status = rollup.status || "not_started";
  const total = rollup.total_parts || 0;
  const satisfied = rollup.satisfied_parts || 0;
  const partial = rollup.partial_parts || 0;
  const uncoached = rollup.uncoached_parts || 0;
  const drafted = rollup.drafted_parts || 0;
  const overBudget = rollup.over_budget_parts || 0;

  const satPct = total > 0 ? (satisfied / total) * 100 : 0;
  const partPct = total > 0 ? (partial / total) * 100 : 0;
  const uncPct = total > 0 ? (uncoached / total) * 100 : 0;

  const badgeLabels = {
    not_started: "Not Started",
    partial: "In Progress",
    satisfied: "Job Satisfied",
  };
  const badgeText = Object.hasOwn(badgeLabels, status) ? badgeLabels[status] : escapeHtml(status);
  const nextGap =
    status !== "satisfied" &&
    Array.isArray(rollup.remaining_items) &&
    rollup.remaining_items.length > 0
      ? rollup.remaining_items[0]
      : "";

  const overHtml =
    overBudget > 0
      ? `<span class="rollup-over-budget">${overBudget} over 3-sent budget</span>`
      : "";

  const gapHtml = nextGap
    ? `<div class="rollup-next-gap"><strong>Next gap:</strong> ${escapeHtml(nextGap)}</div>`
    : "";

  const aiFb = para.rollup_feedback && typeof para.rollup_feedback === "object" ? para.rollup_feedback : null;
  const aiStaleTag =
    aiFb && para.rollup_stale ? `<span class="rollup-stale-tag">(edited)</span>` : "";
  const aiSummaryHtml = aiFb
    ? `<div class="rollup-ai-summary">
        <strong>Rollup synthesis:</strong> ${escapeHtml(aiFb.summary || "")} ${aiStaleTag}
        ${
          aiFb.coherence_note
            ? `<div class="rollup-ai-coherence">${escapeHtml(aiFb.coherence_note)}</div>`
            : ""
        }
      </div>`
    : "";
  const evalBtnLabel = aiFb ? (para.rollup_stale ? "Re-check Rollup" : "Refresh Rollup") : "Check Rollup";

  return `
    <div class="rollup-header">
      <div class="rollup-title">
        <span class="rollup-label">Paragraph Job Fulfillment</span>
        <span class="rollup-badge ${escapeHtml(status)}">${badgeText}</span>
      </div>
      <div class="rollup-meta">
        <span>${satisfied}/${total} satisfied &middot; ${drafted}/${total} drafted</span>
        ${overHtml}
        <button
          class="btn btn-ghost rollup-eval-btn"
          type="button"
          data-action="evaluate-paragraph-rollup"
          data-paragraph-id="${para.id}"
          title="Synthesize Paragraph job fulfillment across all Parts"
        >${evalBtnLabel}</button>
      </div>
    </div>
    <div class="rollup-track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${
      rollup.completion_pct || 0
    }" title="${escapeHtml(rollup.summary || "")}">
      <div class="rollup-seg rollup-seg-satisfied" style="width: ${satPct.toFixed(1)}%"></div>
      <div class="rollup-seg rollup-seg-partial" style="width: ${partPct.toFixed(1)}%"></div>
      <div class="rollup-seg rollup-seg-uncoached" style="width: ${uncPct.toFixed(1)}%"></div>
    </div>
    ${gapHtml}
    ${aiSummaryHtml}
  `;
}

function renderCoachStripInner(part) {
  const isLoading = state.partCoachLoading.has(part.id);
  const streamInfo = state.partCoachStream.get(part.id) || null;
  const hint = state.partCoachHint.get(part.id);
  const fb = part.coach_feedback;
  const partial = isLoading && streamInfo && streamInfo.partial ? streamInfo.partial : null;
  const hasPartial = Boolean(partial && Object.keys(partial).length > 0);

  let loadingLabel = "Streaming coach…";
  if (streamInfo) {
    if (streamInfo.mode === "connecting") {
      loadingLabel = "Connecting to coach…";
    } else if (streamInfo.chars > 0) {
      loadingLabel = `Streaming coach… (${streamInfo.chars} chars)`;
    }
  }
  const loadingSpan = isLoading
    ? `<span class="coach-streaming-indicator"><span class="streaming-dot"></span>${escapeHtml(
        loadingLabel
      )}</span>`
    : "";

  const displayFb = hasPartial ? partial : fb;

  if (!displayFb) {
    if (hint === "missing_api_key") {
      return `
        <div class="coach-header">
          <span class="coach-title">What Else to Write</span>
          <button class="btn btn-ghost" type="button" data-action="open-api-key-prompt" data-slot="fast">Set Fast Coach Key</button>
        </div>
        <div class="coach-note">Add an API key for your Fast Real-Time Coach slot to get live sentence-by-sentence job guidance.</div>
      `;
    }
    return `
      <div class="coach-header">
        <span class="coach-title">What Else to Write ${loadingSpan}</span>
        <button class="btn btn-ghost" type="button" data-action="coach-now" data-part-id="${part.id}">Coach Now</button>
      </div>
      <div class="coach-note">Write a clause or end a sentence (<code>. ? ! ; : &mdash;</code>) for live job-scoped guidance on what else this 1&ndash;3 sentence Part needs.</div>
    `;
  }

  const jobState = displayFb.job_state || (displayFb.complete_for_job ? "satisfied" : "partial");
  const stateLabels = {
    not_started: "Not Started",
    partial: "Partially Met",
    satisfied: "Job Satisfied",
  };
  const stateBadgeText = Object.hasOwn(stateLabels, jobState)
    ? stateLabels[jobState]
    : escapeHtml(jobState);
  const bullets = Array.isArray(displayFb.what_else_to_write)
    ? displayFb.what_else_to_write
    : Array.isArray(displayFb.missing_next)
    ? displayFb.missing_next
    : [];
  const fulfilled = Array.isArray(displayFb.fulfilled)
    ? displayFb.fulfilled
    : Array.isArray(displayFb.fulfilled_points)
    ? displayFb.fulfilled_points
    : [];
  const note = displayFb.sentence_note || displayFb.scope_note || "";

  const bulletsHtml =
    bullets.length > 0
      ? `<ul class="coach-bullets">${bullets
          .map((b) => `<li>${escapeHtml(b)}</li>`)
          .join("")}</ul>`
      : jobState === "satisfied"
      ? `<div class="coach-fulfilled">This Part fulfills its stated job cleanly within scope.</div>`
      : "";

  const fulfilledHtml =
    fulfilled.length > 0
      ? `<div class="coach-fulfilled"><strong>Fulfilled:</strong> ${fulfilled
          .map((f) => escapeHtml(f))
          .join(" &middot; ")}</div>`
      : "";

  const noteHtml = note ? `<div class="coach-note">${escapeHtml(note)}</div>` : "";

  return `
    <div class="coach-header">
      <span class="coach-title">
        <span>What Else to Write</span>
        <span class="coach-state-badge ${escapeHtml(jobState)}">${stateBadgeText}</span>
        ${loadingSpan}
      </span>
      <button class="btn btn-ghost" type="button" data-action="coach-now" data-part-id="${
        part.id
      }">Refresh Coach</button>
    </div>
    ${bulletsHtml}
    ${fulfilledHtml}
    ${noteHtml}
  `;
}

function renderCritiqueDrawerInner(part) {
  const st = part.accuracy_status || "ungraded";
  if (st === "ungraded" && !part.accuracy_summary && !part.accuracy_rationale) {
    return `
      <div class="critique-headline">Not Yet Graded by Frontier Model</div>
      <div class="critique-rationale">Click <strong>Check Accuracy</strong> on this Part (or <strong>Grade Accuracy</strong> in the top bar) to verify any direct quotes against attached PDF Library readings and evaluate exegetical &amp; philosophical accuracy.</div>
    `;
  }

  const quotes = Array.isArray(part.quote_verifications) ? part.quote_verifications : [];
  const citations = Array.isArray(part.accuracy_citations) ? part.accuracy_citations : [];

  const quotesHtml =
    quotes.length > 0
      ? `<div class="quote-checks-list">
          <strong>PDF Library Direct-Quote Verifications:</strong>
          ${quotes
            .map((qv) => {
              const rawMatch = qv.best_match || qv.match_type || "not_found";
              const match = typeof rawMatch === "string" && rawMatch.trim() ? rawMatch.trim() : "not_found";
              const docLabel = qv.matched_doc_title || qv.doc_title || qv.matched_doc_id || "";
              const pageStr = qv.page ? ` (p. ${qv.page})` : "";
              return `<div class="quote-check-item">
                <span class="quote-badge ${escapeHtml(match)}">${escapeHtml(
                match.replace(/_/g, " ")
              )}</span>
                <span>&ldquo;${escapeHtml(qv.quote)}&rdquo;</span>
                ${
                  docLabel
                    ? `<span style="color: var(--ink-secondary);"> &mdash; ${escapeHtml(
                        docLabel + pageStr
                      )}</span>`
                    : ""
                }
              </div>`;
            })
            .join("")}
        </div>`
      : "";

  const citationsHtml =
    citations.length > 0
      ? `<div class="citations-list">
          <strong>Cited Reading Passages:</strong>
          <ul class="coach-bullets">
            ${citations
              .map((c) => {
                if (typeof c === "string") return `<li>${escapeHtml(c)}</li>`;
                const pieces = [c.source, c.locator].filter(Boolean).join(", ");
                const excerpt = c.excerpt ? ` — "${c.excerpt}"` : "";
                const note = c.note ? ` (${c.note})` : "";
                return `<li><strong>${escapeHtml(pieces || "Reading")}</strong>${escapeHtml(
                  excerpt + note
                )}</li>`;
              })
              .join("")}
          </ul>
        </div>`
      : "";

  const checkedAt = part.accuracy_checked_at
    ? `<div style="margin-top: 6px; display: flex; align-items: center; justify-content: space-between; font-size: 11px; color: var(--ink-muted);">
        <span>Last graded: ${escapeHtml(new Date(part.accuracy_checked_at).toLocaleString())}${
        isPartModifiedSinceLastGrade(part)
          ? " &middot; Modified since last grade"
          : part.accuracy_stale
          ? " &middot; Draft/readings edited since this grade"
          : ""
      }</span>
        <button class="btn btn-ghost" type="button" data-action="toggle-history" data-part-id="${
          part.id
        }" style="font-size: 11px;">${
        state.openHistory.has(part.id) ? "Hide History" : "Evaluation History"
      } (${Number(part.evaluation_count || 0)})</button>
      </div>`
    : "";

  return `
    <div class="critique-headline">${escapeHtml(
      part.accuracy_summary || `Status: ${st.toUpperCase()}`
    )}</div>
    <div class="critique-rationale">${escapeHtml(part.accuracy_rationale || "")}</div>
    ${quotesHtml}
    ${citationsHtml}
    ${checkedAt}
  `;
}

function getInlineQuoteBadgeItems(part) {
  const draftQuotes = extractDirectQuotes(part.draft_text || "", 20);
  const saved = Array.isArray(part.quote_verifications) ? part.quote_verifications : [];
  const savedByNorm = new Map();
  for (const qv of saved) {
    if (!qv || typeof qv !== "object" || !qv.quote) continue;
    const norm = String(qv.quote).replace(/\s+/g, " ").trim();
    if (norm && !savedByNorm.has(norm)) {
      savedByNorm.set(norm, qv);
    }
  }

  const items = [];
  for (const q of draftQuotes) {
    const matched = savedByNorm.get(q);
    if (matched) {
      items.push({
        quote: q,
        status: matched.best_match || matched.match_type || "unverified",
        matched_doc_id: matched.matched_doc_id || matched.doc_id || "",
        matched_doc_title: matched.matched_doc_title || matched.doc_title || "",
        page: matched.page || "",
        detail: matched.detail || "",
        checks: Array.isArray(matched.checks) ? matched.checks : [],
      });
    } else {
      items.push({
        quote: q,
        status: "unverified",
        matched_doc_id: "",
        matched_doc_title: "",
        page: "",
        detail: "Direct quotation not yet verified against attached PDF Library docs. Click to verify now.",
        checks: [],
      });
    }
  }
  return items;
}

function renderQuoteBadgesStripInner(part) {
  const items = getInlineQuoteBadgeItems(part);
  const checking = state.partQuoteChecking.has(part.id);
  if (items.length === 0 && !checking) {
    return "";
  }

  const statusLabels = {
    exact: "Exact",
    near: "Near",
    not_found: "Not Found",
    unverified: "Unverified",
    error: "Error",
  };

  const openIdx = state.partQuoteDetailOpen.has(part.id)
    ? state.partQuoteDetailOpen.get(part.id)
    : null;

  const pillsHtml = items
    .map((item, idx) => {
      const st = typeof item.status === "string" && item.status.trim() ? item.status.trim() : "unverified";
      const label = Object.hasOwn(statusLabels, st) ? statusLabels[st] : st;
      const shortQuote =
        item.quote.length > 44 ? `${item.quote.slice(0, 43)}…` : item.quote;
      const pageTag = item.page ? ` · p. ${item.page}` : "";
      const activeCls = openIdx === idx ? " active" : "";
      const title =
        st === "unverified"
          ? "Click to verify this direct quotation via PDF Library MCP"
          : `Click to inspect quote verification details (${label}${pageTag})`;
      return `
        <button
          class="quote-inline-badge status-${escapeHtml(st)}${activeCls}"
          type="button"
          data-action="quote-badge-click"
          data-part-id="${part.id}"
          data-quote-idx="${idx}"
          data-quote-status="${escapeHtml(st)}"
          title="${escapeHtml(title)}"
        >
          <span class="quote-inline-status">${escapeHtml(label)}${escapeHtml(pageTag)}</span>
          <span class="quote-inline-text">&ldquo;${escapeHtml(shortQuote)}&rdquo;</span>
        </button>
      `;
    })
    .join("");

  let detailHtml = "";
  if (openIdx !== null && items[openIdx]) {
    const sel = items[openIdx];
    const checksHtml =
      sel.checks.length > 0
        ? `<ul class="quote-detail-checks">${sel.checks
            .map((chk) => {
              const cType =
                typeof chk.match_type === "string" && chk.match_type.trim()
                  ? chk.match_type.trim()
                  : "not_found";
              return `<li><span class="quote-badge ${escapeHtml(cType)}">${escapeHtml(
                cType.replace(/_/g, " ")
              )}</span><strong>${escapeHtml(chk.doc_title || chk.doc_id || "Doc")}</strong>${
                chk.page ? ` (p. ${escapeHtml(chk.page)})` : ""
              }: ${escapeHtml(chk.detail || "")}</li>`;
            })
            .join("")}</ul>`
        : "";
    const selStatusLabel = Object.hasOwn(statusLabels, sel.status)
      ? statusLabels[sel.status]
      : String(sel.status || "unverified");
    detailHtml = `
      <div class="quote-detail-panel" data-quote-detail="${part.id}">
        <div class="quote-detail-head">
          <span>
            <span class="quote-badge ${escapeHtml(sel.status)}">${escapeHtml(
      selStatusLabel.toUpperCase()
    )}</span>
            <strong>${escapeHtml(sel.matched_doc_title || sel.matched_doc_id || "No matched doc")}</strong>
            ${sel.page ? `<span>(p. ${escapeHtml(sel.page)})</span>` : ""}
          </span>
          <div style="display: flex; gap: 4px;">
            <button class="btn btn-ghost" type="button" data-action="verify-part-quotes" data-part-id="${
              part.id
            }" style="font-size: 11px;">Re-verify</button>
            <button class="btn btn-ghost" type="button" data-action="open-quote-in-library" data-part-id="${
              part.id
            }" data-quote-idx="${openIdx}" style="font-size: 11px;">Open in Library</button>
            <button class="btn btn-ghost" type="button" data-action="close-quote-detail" data-part-id="${
              part.id
            }" style="font-size: 11px;">&times;</button>
          </div>
        </div>
        <div class="quote-detail-quote">&ldquo;${escapeHtml(sel.quote)}&rdquo;</div>
        ${sel.detail ? `<div class="quote-detail-msg">${escapeHtml(sel.detail)}</div>` : ""}
        ${checksHtml}
      </div>
    `;
  }

  const verifiedAtHtml = part.quote_verified_at
    ? `<span class="quote-verified-ts">Checked ${escapeHtml(
        new Date(part.quote_verified_at).toLocaleTimeString([], {
          hour: "2-digit",
          minute: "2-digit",
        })
      )}</span>`
    : "";

  return `
    <div class="quote-strip-header">
      <div class="quote-strip-title">
        <span>Direct Quotes (${items.length})</span>
        ${checking ? `<span class="quote-checking-tag">Verifying via PDF Library&hellip;</span>` : verifiedAtHtml}
      </div>
      <button
        class="btn btn-ghost"
        type="button"
        data-action="verify-part-quotes"
        data-part-id="${part.id}"
        ${checking ? "disabled" : ""}
        style="font-size: 11.5px;"
      >${checking ? "Verifying…" : "Verify Quotes"}</button>
    </div>
    <div class="quote-badges-row">${pillsHtml}</div>
    ${detailHtml}
  `;
}

function renderSuggestDrawerInner(part) {
  const entry = state.partSuggestedReadings.get(part.id);
  if (!entry || !entry.open) return "";

  const headerHtml = `
    <div class="suggest-drawer-header">
      <span class="suggest-drawer-title">Suggested PDF Library Passages</span>
      <div style="display: flex; gap: 4px; align-items: center;">
        <button class="btn btn-ghost" type="button" data-action="suggest-part-readings" data-part-id="${
          part.id
        }" ${entry.loading ? "disabled" : ""} style="font-size: 11px;">${
    entry.loading ? "Searching…" : "Refresh"
  }</button>
        <button class="btn btn-ghost" type="button" data-action="open-suggest-in-library" data-part-id="${
          part.id
        }" style="font-size: 11px;">Open in Library</button>
        <button class="btn btn-ghost" type="button" data-action="close-suggest-drawer" data-part-id="${
          part.id
        }" style="font-size: 11px;">&times;</button>
      </div>
    </div>
  `;

  if (entry.loading) {
    return `${headerHtml}<div class="suggest-status-note">Extracting scholarly terms and querying MCP <code>search</code> + <code>concordance</code>&hellip;</div>`;
  }
  if (entry.error) {
    return `${headerHtml}<div class="suggest-error-note">${escapeHtml(entry.error)}</div>`;
  }
  const data = entry.data;
  if (!data) return headerHtml;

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
    return `${headerHtml}${warningsHtml}${termsHtml}<div class="suggest-status-note">No passages matched query <code>${escapeHtml(
      data.query || ""
    )}</code>.</div>`;
  }

  const itemsHtml = suggestions
    .map((sugg, idx) => {
      const attachedPill = sugg.already_attached
        ? `<span class="suggest-attached-pill" title="Already attached to: ${escapeHtml(
            (sugg.attached_scopes || []).join(", ")
          )}">Already Attached</span>`
        : "";
      return `
        <div class="suggest-inline-item">
          <div class="suggest-inline-head">
            <div>
              <strong>${escapeHtml(sugg.doc_title || sugg.doc_id)}</strong>
              <span class="suggest-meta-muted">
                <code>${escapeHtml(sugg.doc_id)}</code> &middot;
                ${escapeHtml(sugg.source_tool || sugg.kind)}
                ${sugg.locator ? ` &middot; ${escapeHtml(sugg.locator)}` : ""}
              </span>
            </div>
            ${attachedPill}
          </div>
          <div class="suggest-excerpt">${escapeHtml(sugg.excerpt || sugg.content_text || "")}</div>
          <div class="suggest-attach-bar">
            <span class="suggest-attach-label">Attach to:</span>
            <button class="btn btn-light suggest-attach-btn" type="button" data-action="attach-suggested-reading" data-part-id="${
              part.id
            }" data-sugg-idx="${idx}" data-scope-type="part">Part</button>
            <button class="btn btn-light suggest-attach-btn" type="button" data-action="attach-suggested-reading" data-part-id="${
              part.id
            }" data-sugg-idx="${idx}" data-scope-type="paragraph">Paragraph</button>
            <button class="btn btn-light suggest-attach-btn" type="button" data-action="attach-suggested-reading" data-part-id="${
              part.id
            }" data-sugg-idx="${idx}" data-scope-type="section">Section</button>
          </div>
        </div>
      `;
    })
    .join("");

  return `${headerHtml}${warningsHtml}${termsHtml}<div class="suggest-inline-list">${itemsHtml}</div>`;
}

function renderHistoryDrawerInner(part) {
  if (!state.openHistory.has(part.id)) return "";
  const entry = state.partEvaluations.get(part.id);
  const evalCount = Number(part.evaluation_count || 0);

  const headerHtml = `
    <div class="history-drawer-header">
      <div class="history-drawer-title">
        <span>Evaluation History</span>
        <span class="eval-count-badge">${evalCount}</span>
      </div>
      <div style="display: flex; gap: 4px;">
        <button class="btn btn-ghost" type="button" data-action="refresh-part-history" data-part-id="${
          part.id
        }" style="font-size: 11px;">Refresh</button>
        <button class="btn btn-ghost" type="button" data-action="toggle-history" data-part-id="${
          part.id
        }" style="font-size: 11px;">&times;</button>
      </div>
    </div>
  `;

  if (!entry || entry.loading) {
    return `${headerHtml}<div class="history-empty-note">Loading Red/Yellow/Green evaluation history&hellip;</div>`;
  }
  if (entry.error) {
    return `${headerHtml}<div class="history-error-note">${escapeHtml(entry.error)}</div>`;
  }
  const evals = Array.isArray(entry.evaluations) ? entry.evaluations : [];
  if (evals.length === 0) {
    return `${headerHtml}<div class="history-empty-note">No Red/Yellow/Green evaluation runs recorded for this Part yet.</div>`;
  }

  const runsHtml = evals
    .map((run, idx) => {
      const st = run.status || "ungraded";
      const ts = run.created_at ? new Date(run.created_at).toLocaleString() : "";
      const trigger = run.trigger_source || "manual";
      const modelTag = [run.provider, run.model].filter(Boolean).join("/");
      const citations = Array.isArray(run.citations) ? run.citations : [];
      const quotes = Array.isArray(run.quote_verifications) ? run.quote_verifications : [];

      const citationsHtml =
        citations.length > 0
          ? `<div class="history-subblock">
              <strong>Citations:</strong>
              <ul class="coach-bullets">
                ${citations
                  .map((c) => {
                    if (typeof c === "string") return `<li>${escapeHtml(c)}</li>`;
                    const head = [c.source, c.locator].filter(Boolean).join(", ");
                    const excerpt = c.excerpt ? ` — "${c.excerpt}"` : "";
                    const note = c.note ? ` (${c.note})` : "";
                    return `<li><strong>${escapeHtml(head || "Reading")}</strong>${escapeHtml(
                      excerpt + note
                    )}</li>`;
                  })
                  .join("")}
              </ul>
            </div>`
          : "";

      const quotesHtml =
        quotes.length > 0
          ? `<div class="history-subblock">
              <strong>Quote Checks:</strong>
              ${quotes
                .map((qv) => {
                  const rawMt = qv.best_match || qv.match_type || "unverified";
                  const mt = typeof rawMt === "string" && rawMt.trim() ? rawMt.trim() : "unverified";
                  const docLabel = qv.matched_doc_title || qv.doc_title || qv.matched_doc_id || "";
                  const pageStr = qv.page ? ` (p. ${qv.page})` : "";
                  return `<div class="quote-check-item">
                    <span class="quote-badge ${escapeHtml(mt)}">${escapeHtml(
                    mt.replace(/_/g, " ")
                  )}</span>
                    <span>&ldquo;${escapeHtml(qv.quote || "")}&rdquo;</span>
                    ${docLabel ? `<span> &mdash; ${escapeHtml(docLabel + pageStr)}</span>` : ""}
                  </div>`;
                })
                .join("")}
            </div>`
          : "";

      const snapshotHtml = run.draft_snapshot
        ? `<details class="history-snapshot-details">
            <summary>Draft Snapshot Graded (#${evals.length - idx})</summary>
            ${
              run.job_snapshot
                ? `<div class="history-job-snapshot"><strong>Part Job:</strong> ${escapeHtml(
                    run.job_snapshot
                  )}</div>`
                : ""
            }
            <blockquote class="history-draft-snapshot">${escapeHtml(run.draft_snapshot)}</blockquote>
          </details>`
        : "";

      return `
        <article class="history-run-card status-${escapeHtml(st)}">
          <div class="history-run-meta">
            <span class="history-status-pill ${escapeHtml(st)}">${escapeHtml(
        st.toUpperCase()
      )}</span>
            <span class="history-meta-pill">${escapeHtml(trigger)}</span>
            ${modelTag ? `<span class="history-meta-pill">${escapeHtml(modelTag)}</span>` : ""}
            ${ts ? `<span class="history-run-ts">${escapeHtml(ts)}</span>` : ""}
          </div>
          <div class="history-run-summary">${escapeHtml(run.summary || "")}</div>
          ${
            run.rationale
              ? `<div class="history-run-rationale">${escapeHtml(run.rationale)}</div>`
              : ""
          }
          ${quotesHtml}
          ${citationsHtml}
          ${snapshotHtml}
        </article>
      `;
    })
    .join("");

  return `${headerHtml}<div class="history-runs-list">${runsHtml}</div>`;
}

export async function loadPartEvaluationHistory(partId, force = false) {
  const ownerPaperId = state.currentPaper?.id;
  const existing = state.partEvaluations.get(partId);
  if (!force && existing && existing.loaded && !existing.loading) {
    return;
  }
  state.partEvaluations.set(partId, {
    loading: true,
    loaded: false,
    error: null,
    evaluations: existing?.evaluations || [],
  });
  patchPartSubviews(partId);
  try {
    const res = await api.listPartEvaluations(partId);
    if (!state.currentPaper || state.currentPaper.id !== ownerPaperId) return;
    const evals = Array.isArray(res.evaluations) ? res.evaluations : [];
    state.partEvaluations.set(partId, {
      loading: false,
      loaded: true,
      error: null,
      evaluations: evals,
    });
    const found = findPartInPaper(state.currentPaper, partId);
    if (found) {
      found.part.evaluation_count = evals.length;
    }
  } catch (err) {
    if (!state.currentPaper || state.currentPaper.id !== ownerPaperId) return;
    state.partEvaluations.set(partId, {
      loading: false,
      loaded: false,
      error: err.message,
      evaluations: existing?.evaluations || [],
    });
  }
  patchPartSubviews(partId);
}

async function togglePartHistory(partId) {
  const willOpen = !state.openHistory.has(partId);
  if (willOpen) {
    state.openHistory.add(partId);
    patchPartSubviews(partId);
    await loadPartEvaluationHistory(partId, false);
  } else {
    state.openHistory.delete(partId);
    patchPartSubviews(partId);
  }
}

function renderRevisionsDrawerInner(part) {
  if (!state.openRevisions.has(part.id)) return "";
  const entry = state.partRevisions.get(part.id);
  const revCount = Number(part.revision_count || 0);

  const headerHtml = `
    <div class="revisions-drawer-header">
      <div class="history-drawer-title">
        <span>Revision Snapshots</span>
        <span class="eval-count-badge">${revCount}</span>
      </div>
      <div style="display: flex; gap: 4px; flex-wrap: wrap;">
        <button class="btn btn-light" type="button" data-action="save-part-revision" data-part-id="${
          part.id
        }" style="font-size: 11px;">+ Save Snapshot</button>
        <button class="btn btn-ghost" type="button" data-action="refresh-part-revisions" data-part-id="${
          part.id
        }" style="font-size: 11px;">Refresh</button>
        <button class="btn btn-ghost" type="button" data-action="toggle-revisions" data-part-id="${
          part.id
        }" style="font-size: 11px;">&times;</button>
      </div>
    </div>
  `;

  if (!entry || entry.loading) {
    return `${headerHtml}<div class="history-empty-note">Loading Part revision snapshots&hellip;</div>`;
  }
  if (entry.error) {
    return `${headerHtml}<div class="history-error-note">${escapeHtml(entry.error)}</div>`;
  }
  const revisions = Array.isArray(entry.revisions) ? entry.revisions : [];
  if (revisions.length === 0) {
    return `${headerHtml}<div class="history-empty-note">No revision snapshots yet. Snapshots are created automatically before Split, Merge, Example Adoption, and Accuracy Sweeps, or anytime via <strong>+ Save Snapshot</strong>.</div>`;
  }

  const reasonLabels = {
    split: "Before Split",
    merge: "Before Merge",
    merge_absorbed: "Before Merge (Absorbed)",
    example_adoption: "Before Example Adopt",
    accuracy_sweep: "Before Accuracy Sweep",
    accuracy_check: "Before Accuracy Check",
    pre_restore: "Before Restore",
    manual: "Manual Snapshot",
  };

  const itemsHtml = revisions
    .map((rev, idx) => {
      const rKey = typeof rev.reason === "string" ? rev.reason.trim().toLowerCase() : "manual";
      const rLabel = Object.hasOwn(reasonLabels, rKey) ? reasonLabels[rKey] : rev.reason || "Snapshot";
      const ts = rev.created_at ? new Date(rev.created_at).toLocaleString() : "";
      const sentCnt = Number(rev.sentence_count || 0);
      return `
        <article class="revision-item-card" data-revision-id="${rev.id}">
          <div class="revision-item-meta">
            <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap;">
              <span class="revision-reason-badge reason-${escapeHtml(rKey)}">${escapeHtml(rLabel)}</span>
              <span class="history-meta-pill">#${revisions.length - idx} &middot; ${sentCnt} sent.</span>
              ${ts ? `<span class="history-run-ts">${escapeHtml(ts)}</span>` : ""}
            </div>
            <button
              class="btn btn-light revision-restore-btn"
              type="button"
              data-action="restore-part-revision"
              data-part-id="${part.id}"
              data-revision-id="${rev.id}"
              title="Non-destructively restore this draft (current draft is auto-backed up first)"
            >Restore Draft</button>
          </div>
          ${
            rev.job_snapshot
              ? `<div class="history-job-snapshot"><strong>Part Job:</strong> ${escapeHtml(
                  rev.job_snapshot
                )}</div>`
              : ""
          }
          <blockquote class="history-draft-snapshot">${escapeHtml(
            rev.draft_text || "(empty draft)"
          )}</blockquote>
        </article>
      `;
    })
    .join("");

  return `${headerHtml}<div class="history-runs-list">${itemsHtml}</div>`;
}

export async function loadPartRevisions(partId, force = false) {
  const ownerPaperId = state.currentPaper?.id;
  const existing = state.partRevisions.get(partId);
  if (!force && existing && existing.loaded && !existing.loading) {
    return;
  }
  state.partRevisions.set(partId, {
    loading: true,
    loaded: false,
    error: null,
    revisions: existing?.revisions || [],
  });
  patchPartSubviews(partId);
  try {
    const res = await api.listPartRevisions(partId);
    if (!state.currentPaper || state.currentPaper.id !== ownerPaperId) return;
    const revs = Array.isArray(res.revisions) ? res.revisions : [];
    state.partRevisions.set(partId, {
      loading: false,
      loaded: true,
      error: null,
      revisions: revs,
    });
    const found = findPartInPaper(state.currentPaper, partId);
    if (found) {
      found.part.revision_count = revs.length;
    }
  } catch (err) {
    if (!state.currentPaper || state.currentPaper.id !== ownerPaperId) return;
    state.partRevisions.set(partId, {
      loading: false,
      loaded: false,
      error: err.message,
      revisions: existing?.revisions || [],
    });
  }
  patchPartSubviews(partId);
}

async function togglePartRevisions(partId) {
  const willOpen = !state.openRevisions.has(partId);
  if (willOpen) {
    state.openRevisions.add(partId);
    patchPartSubviews(partId);
    await loadPartRevisions(partId, false);
  } else {
    state.openRevisions.delete(partId);
    patchPartSubviews(partId);
  }
}

async function runPartQuoteVerification(partId) {
  const ownerPaperId = state.currentPaper?.id;
  const found = findPartInPaper(state.currentPaper, partId);
  if (!found || !ownerPaperId) return;
  if (state.partQuoteChecking.has(partId)) return;

  state.partQuoteChecking.add(partId);
  patchPartSubviews(partId);
  try {
    await flushPendingAutosaves();
    if (!state.currentPaper || state.currentPaper.id !== ownerPaperId) return;
    const preLive = findPartInPaper(state.currentPaper, partId);
    const sentDraft = preLive ? preLive.part.draft_text || "" : "";
    const res = await api.verifyPartQuotes(partId);
    if (!state.currentPaper || state.currentPaper.id !== ownerPaperId) return;
    const live = findPartInPaper(state.currentPaper, partId);
    const clientStale = !live || (live.part.draft_text || "") !== sentDraft;
    if (live && !res.stale && !clientStale) {
      live.part.quote_verifications = Array.isArray(res.quote_verifications)
        ? res.quote_verifications
        : [];
      live.part.quote_verified_at = res.quote_verified_at || null;
    }
    if (res.quote_count === 0) {
      showToast("No >=20-character direct quotes found in this Part.", "info");
    } else if (res.warning) {
      showToast(res.warning, "info");
    } else if (res.stale || clientStale) {
      showToast("Draft changed while verifying quotes; re-run when ready.", "info");
    } else {
      const sc = res.status_counts || {};
      showToast(
        `Verified ${res.quote_count} quote(s): ${sc.exact || 0} exact, ${sc.near || 0} near, ${
          sc.not_found || 0
        } not found.`,
        (sc.not_found || 0) > 0 ? "info" : "success"
      );
    }
  } catch (err) {
    if (!state.currentPaper || state.currentPaper.id !== ownerPaperId) return;
    if (err.code === "library_not_configured") {
      showToast("Configure PDF Library in Settings to verify direct quotes.", "error");
    } else {
      showToast(`Quote verification failed: ${err.message}`, "error");
    }
  } finally {
    state.partQuoteChecking.delete(partId);
    if (state.currentPaper?.id === ownerPaperId) {
      patchPartSubviews(partId);
    }
  }
}

async function runPartSuggestReadings(partId) {
  const ownerPaperId = state.currentPaper?.id;
  const found = findPartInPaper(state.currentPaper, partId);
  if (!found || !ownerPaperId) return;
  const prev = state.partSuggestedReadings.get(partId) || {};
  state.partSuggestedReadings.set(partId, {
    ...prev,
    loading: true,
    open: true,
    error: null,
  });
  patchPartSubviews(partId);

  try {
    await flushPendingAutosaves();
    if (!state.currentPaper || state.currentPaper.id !== ownerPaperId) return;
    const res = await api.suggestPartReadings(partId);
    if (!state.currentPaper || state.currentPaper.id !== ownerPaperId) return;
    state.partSuggestedReadings.set(partId, {
      loading: false,
      open: true,
      data: res,
      error: null,
    });
    const count = (res.suggestions || []).length;
    if (res.warnings && res.warnings.length > 0) {
      showToast(
        `Found ${count} suggested passage(s) with ${res.warnings.length} non-fatal warning(s).`,
        "info"
      );
    } else {
      showToast(`Found ${count} relevant PDF Library passage(s).`, "success");
    }
  } catch (err) {
    if (!state.currentPaper || state.currentPaper.id !== ownerPaperId) return;
    state.partSuggestedReadings.set(partId, {
      loading: false,
      open: true,
      data: prev.data || null,
      error: err.message,
    });
    if (err.code === "library_not_configured") {
      showToast("Configure PDF Library in Settings to suggest relevant passages.", "error");
    } else {
      showToast(`Suggest readings failed: ${err.message}`, "error");
    }
  } finally {
    if (state.currentPaper?.id === ownerPaperId) {
      patchPartSubviews(partId);
    }
  }
}

function isCritiqueOpen(part) {
  const st = part.accuracy_status || "ungraded";
  if (st === "red") {
    return !state.dismissedRedCritiques.has(part.id);
  }
  return state.openCritiques.has(part.id);
}

function mergePartFromServer(
  partId,
  serverPart,
  { overwriteExample = false, overwriteDraft = false } = {}
) {
  if (!serverPart) return;
  const liveFound = findPartInPaper(state.currentPaper, partId);
  if (!liveFound) {
    replacePartInState(serverPart);
    return;
  }
  const live = liveFound.part;
  const latestJob = live.job;
  const latestExample = overwriteExample ? serverPart.example_text : live.example_text;
  const latestDraft = overwriteDraft ? serverPart.draft_text : live.draft_text;
  const latestSentCount = countAcademicSentences(latestDraft);

  const merged = {
    ...serverPart,
    job: latestJob,
    example_text: latestExample,
    draft_text: latestDraft,
    sentence_count: latestSentCount,
    revision_count: Math.max(Number(live.revision_count || 0), Number(serverPart.revision_count || 0)),
  };

  if (!latestDraft.trim()) {
    merged.accuracy_status = "ungraded";
    merged.accuracy_stale = false;
    merged.modified_since_last_grade = false;
    if ((serverPart.draft_text || "").trim()) {
      merged.coach_feedback = null;
    }
  } else {
    // Preserve newer accuracy grade / evaluation count against late PATCH responses.
    const liveAccTs = String(live.accuracy_checked_at || "");
    const srvAccTs = String(serverPart.accuracy_checked_at || "");
    const liveHasNewerAccuracy =
      (liveAccTs && (!srvAccTs || liveAccTs > srvAccTs)) ||
      Number(live.evaluation_count || 0) > Number(serverPart.evaluation_count || 0);
    if (liveHasNewerAccuracy) {
      merged.accuracy_status = live.accuracy_status;
      merged.accuracy_summary = live.accuracy_summary;
      merged.accuracy_rationale = live.accuracy_rationale;
      merged.accuracy_citations = live.accuracy_citations;
      merged.accuracy_checked_at = live.accuracy_checked_at;
      merged.last_graded_hash = live.last_graded_hash;
      merged.accuracy_stale = live.accuracy_stale;
      merged.modified_since_last_grade = live.modified_since_last_grade;
      merged.evaluation_count = live.evaluation_count;
    }

    // Preserve newer quote verification results against late PATCH responses.
    const liveQuoteTs = String(live.quote_verified_at || "");
    const srvQuoteTs = String(serverPart.quote_verified_at || "");
    if (liveQuoteTs && (!srvQuoteTs || liveQuoteTs > srvQuoteTs) && !overwriteDraft) {
      merged.quote_verifications = live.quote_verifications;
      merged.quote_verified_at = live.quote_verified_at;
    }

    const jobDiffers = String(latestJob || "").trim() !== String(serverPart.job || "").trim();
    const draftDiffers = !overwriteDraft && latestDraft !== serverPart.draft_text;
    if ((draftDiffers || jobDiffers) && merged.accuracy_status !== "ungraded") {
      merged.accuracy_stale = true;
      merged.modified_since_last_grade = true;
    }
    if ((live.coach_seq || 0) > (serverPart.coach_seq || 0) && !overwriteDraft) {
      merged.coach_seq = live.coach_seq;
      merged.coach_feedback = live.coach_feedback;
    }
  }

  replacePartInState(merged);
}

function listPaperParagraphs(paper) {
  const out = [];
  if (!paper || !Array.isArray(paper.sections)) return out;
  paper.sections.forEach((sec, sIdx) => {
    (sec.paragraphs || []).forEach((para, pIdx) => {
      out.push({
        id: para.id,
        sectionId: sec.id,
        sectionTitle: sec.title || `Section ${sIdx + 1}`,
        sIdx,
        pIdx,
        code: `${sIdx + 1}.${pIdx + 1}`,
        job: para.job || "",
        partCount: (para.parts || []).length,
      });
    });
  });
  return out;
}

function renderMovePositionOptionsHtml(targetPara, sourceParaId, currentPos = 0) {
  const count = Number(targetPara?.partCount || 0);
  const samePara = Number(targetPara?.id) === Number(sourceParaId);
  const maxPos = samePara ? Math.max(0, count - 1) : count;
  const defaultPos = samePara ? Math.min(currentPos, maxPos) : maxPos;
  const opts = [];
  for (let pos = 0; pos <= maxPos; pos += 1) {
    let label = `Position ${pos + 1}`;
    if (pos === 0 && maxPos === 0) label = "1 (Only Part)";
    else if (pos === 0) label = "1 (Start)";
    else if (pos === maxPos) label = `${pos + 1} (End)`;
    const sel = pos === defaultPos ? "selected" : "";
    opts.push(`<option value="${pos}" ${sel}>${escapeHtml(label)}</option>`);
  }
  return opts.join("");
}

function renderMovePartPanelInner(part) {
  const paper = state.currentPaper;
  if (!paper || !part) return "";
  const paragraphs = listPaperParagraphs(paper);
  if (paragraphs.length === 0) return "";

  const otherPara = paragraphs.find((p) => Number(p.id) !== Number(part.paragraph_id));
  const defaultTarget = otherPara || paragraphs[0];

  const bySection = new Map();
  for (const p of paragraphs) {
    if (!bySection.has(p.sectionId)) {
      bySection.set(p.sectionId, { title: p.sectionTitle, items: [] });
    }
    bySection.get(p.sectionId).items.push(p);
  }

  const optgroupsHtml = Array.from(bySection.values())
    .map((group) => {
      const options = group.items
        .map((p) => {
          const isCurrent = Number(p.id) === Number(part.paragraph_id);
          const sel = Number(p.id) === Number(defaultTarget.id) ? "selected" : "";
          const snippet = p.job ? `: ${p.job.slice(0, 44)}` : "";
          const suffix = isCurrent ? " (current)" : "";
          return `<option value="${p.id}" ${sel}>${escapeHtml(
            `¶ ${p.code}${snippet}${suffix}`
          )}</option>`;
        })
        .join("");
      return `<optgroup label="${escapeHtml(group.title)}">${options}</optgroup>`;
    })
    .join("");

  const posOptionsHtml = renderMovePositionOptionsHtml(
    defaultTarget,
    part.paragraph_id,
    Number(part.position || 0)
  );

  return `
    <div class="move-part-row">
      <label class="move-part-field">
        <span class="move-part-label">Target Paragraph</span>
        <select class="form-select move-part-para-select" data-move-target-paragraph="${part.id}">
          ${optgroupsHtml}
        </select>
      </label>
      <label class="move-part-field move-part-pos-field">
        <span class="move-part-label">Position</span>
        <select class="form-select move-part-pos-select" data-move-target-position="${part.id}">
          ${posOptionsHtml}
        </select>
      </label>
      <div class="move-part-actions">
        <button
          class="btn btn-primary move-part-confirm-btn"
          type="button"
          data-action="confirm-move-part-paragraph"
          data-part-id="${part.id}"
        >Move Part</button>
        <button
          class="btn btn-ghost"
          type="button"
          data-action="close-move-part-panel"
          data-part-id="${part.id}"
        >Cancel</button>
      </div>
    </div>
    <div class="move-part-hint">
      Preserves Part ID, revision snapshots, evaluation history, and part-scoped readings; recomputes source &amp; destination paragraph rollups atomically.
    </div>
  `;
}

// Keep fold state by durable id, never by position. Hiding a branch leaves its
// inputs, selections, open drawers and pending autosaves in place.
const folded = new Set();

function threadHeader(level, code, node, count = null, metadata = "") {
  const id = `${level}-card-${node.id}`;
  const label = `${level[0].toUpperCase()}${level.slice(1)} ${code}`;
  const collapsed = folded.has(id);
  const noun = level === "section" ? "paragraph" : "part";
  const preview = level === "section" ? node.title : node.job;
  return `
    <div class="thread-heading">
      <button type="button" data-fold="${level}" aria-expanded="${!collapsed}"
        aria-controls="${id}-body" class="thread-toggle">
        <svg width="18" height="18" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
          <circle cx="10" cy="10" r="8"/><path d="M6 10h8"/><path class="fold-plus" d="M10 6v8"/>
        </svg>
        <span class="tier-${level}">${label}</span>
        <span class="thread-preview">${escapeHtml(preview || "")}</span>
        ${count === null ? "" : `<span class="thread-count">${count} ${noun}${count === 1 ? "" : "s"}</span>`}
      </button>
      ${metadata}
    </div>
    <div id="${id}-body" class="thread-body" ${collapsed ? "hidden" : ""}>
  `;
}

function setFold(button, collapse) {
  const body = document.getElementById(button.getAttribute("aria-controls"));
  const card = body.parentElement;
  if (collapse) {
    folded.add(card.id);
    const field = body.querySelector('[data-field="section-title"], .job-input');
    button.querySelector(".thread-preview").textContent = field.value;
  } else {
    folded.delete(card.id);
  }
  body.hidden = collapse;
  button.setAttribute("aria-expanded", String(!collapse));
}

function revealThread(card) {
  // A jump should open only the path to the target, not its siblings.
  for (let node = card; node; node = node.parentElement?.closest(".section-card, .paragraph-card")) {
    if (folded.has(node.id)) setFold(node.querySelector("[data-fold]"), false);
  }
}

function renderPartCardHtml(part, code, partIndex = 0, totalPartsInPara = 1) {
  const sentCount =
    typeof part.sentence_count === "number"
      ? part.sentence_count
      : countAcademicSentences(part.draft_text || "");
  const meter = formatSentenceMeter(sentCount);
  const st = part.accuracy_status || "ungraded";
  const modifiedSinceGrade = isPartModifiedSinceLastGrade(part);
  const exampleExpanded = state.openExamples.has(part.id);
  const critiqueExpanded = isCritiqueOpen(part);
  const historyExpanded = state.openHistory.has(part.id);
  const revisionsExpanded = state.openRevisions.has(part.id);
  const moveOpen = state.openMovePartId === part.id;
  const evalCount = Number(part.evaluation_count || 0);
  const revCount = Number(part.revision_count || 0);
  const hasExample = Boolean((part.example_text || "").trim());
  const canMergePrev = partIndex > 0;
  const canMergeNext = partIndex < totalPartsInPara - 1;
  const quoteStripHtml = renderQuoteBadgesStripInner(part);
  const suggestEntry = state.partSuggestedReadings.get(part.id);
  const suggestOpen = Boolean(suggestEntry && suggestEntry.open);
  const focusedCls = state.focusedPartId === part.id ? " is-focused" : "";

  const metadata = `
        <div class="part-top-left">
          <span class="sentence-meter ${meter.cssClass}" data-part-meter="${part.id}">${escapeHtml(
    meter.label
  )}</span>
          <button
            class="accuracy-pill ${escapeHtml(st)}"
            type="button"
            data-action="toggle-critique"
            data-part-id="${part.id}"
            data-part-accuracy-pill="${part.id}"
            title="Toggle frontier accuracy critique &amp; quote verification details"
          >${renderAccuracyPillInner(part)}</button>
          <span
            class="modified-grade-badge ${modifiedSinceGrade ? "" : "hidden"}"
            data-part-modified-badge="${part.id}"
            title="This Part's draft, job, or attached readings changed since its last frontier accuracy grade"
          >Modified since last grade</span>
        </div>
  `;
  return `
    <div class="part-card status-${escapeHtml(st)}${focusedCls}" id="part-card-${part.id}" data-part-id="${
    part.id
  }">
      ${threadHeader("part", code, part, null, metadata)}
      <details class="node-tools" ${moveOpen ? "open" : ""}>
        <summary aria-label="Part ${code} tools">Tools</summary>
        <div class="part-top-right">
          <button
            class="btn btn-ghost history-toggle-btn ${historyExpanded ? "active" : ""}"
            type="button"
            data-action="toggle-history"
            data-part-id="${part.id}"
            data-part-history-btn="${part.id}"
            aria-expanded="${historyExpanded ? "true" : "false"}"
            title="Toggle persistent Red/Yellow/Green evaluation history drawer"
          >History <span class="eval-count-badge" data-eval-count="${part.id}">${evalCount}</span></button>
          <button
            class="btn btn-ghost revisions-toggle-btn ${revisionsExpanded ? "active" : ""}"
            type="button"
            data-action="toggle-revisions"
            data-part-id="${part.id}"
            data-part-revisions-btn="${part.id}"
            aria-expanded="${revisionsExpanded ? "true" : "false"}"
            title="Toggle non-destructive Part revision snapshots &amp; restore drawer"
          >Revisions <span class="eval-count-badge" data-rev-count="${part.id}">${revCount}</span></button>
          <button class="btn btn-ghost" type="button" data-action="verify-part-quotes" data-part-id="${
            part.id
          }" title="Verify >=20-char direct quotes via PDF Library MCP (zero LLM calls)">Verify Quotes</button>
          <button class="btn btn-ghost" type="button" data-action="suggest-part-readings" data-part-id="${
            part.id
          }" title="Auto-suggest relevant PDF Library passages for this Part">Suggest Readings</button>
          <button class="btn btn-ghost" type="button" data-action="check-part-accuracy" data-part-id="${
            part.id
          }" title="Run frontier Red/Yellow/Green accuracy check on this Part">Check Accuracy</button>
          <button class="btn btn-ghost" type="button" data-action="open-part-readings" data-part-id="${
            part.id
          }" title="View or attach cascaded PDF Library readings for this Part">Readings (${
    part.effective_readings_count || 0
  })</button>
          <button class="btn btn-ghost" type="button" data-action="move-part" data-direction="up" data-part-id="${
            part.id
          }" title="Move Part up">&uarr;</button>
          <button class="btn btn-ghost" type="button" data-action="move-part" data-direction="down" data-part-id="${
            part.id
          }" title="Move Part down">&darr;</button>
          <button class="btn btn-ghost" type="button" data-action="insert-part-below" data-paragraph-id="${
            part.paragraph_id
          }" data-position="${part.position + 1}" title="Insert new Part below">+ Part</button>
          <button class="btn btn-danger-ghost" type="button" data-action="delete-part" data-part-id="${
            part.id
          }" title="Delete Part">&times;</button>
        </div>
        <div class="part-structure-bar" aria-label="Part structural controls">
        <span class="structure-bar-label">Structure:</span>
        <button
          class="btn btn-ghost structure-btn"
          type="button"
          data-action="split-part"
          data-part-id="${part.id}"
          title="Split this Part into two adjacent boxes (sentence midpoint or cursor)"
        >Split</button>
        <button
          class="btn btn-ghost structure-btn"
          type="button"
          data-action="merge-part"
          data-direction="prev"
          data-part-id="${part.id}"
          ${canMergePrev ? "" : "disabled"}
          title="Merge into previous Part (preserves attached readings)"
        >Merge &uarr;</button>
        <button
          class="btn btn-ghost structure-btn"
          type="button"
          data-action="merge-part"
          data-direction="next"
          data-part-id="${part.id}"
          ${canMergeNext ? "" : "disabled"}
          title="Merge with next Part (preserves attached readings)"
        >Merge &darr;</button>
        <button
          class="btn btn-ghost structure-btn"
          type="button"
          data-action="insert-bridge"
          data-placement="before"
          data-part-id="${part.id}"
          title="Insert transitional bridge Part above"
        >+ Bridge &uarr;</button>
        <button
          class="btn btn-ghost structure-btn"
          type="button"
          data-action="insert-bridge"
          data-placement="after"
          data-part-id="${part.id}"
          title="Insert transitional bridge Part below"
        >+ Bridge &darr;</button>
        <button
          class="btn btn-ghost structure-btn ${moveOpen ? "active" : ""}"
          type="button"
          data-action="toggle-move-part-panel"
          data-part-id="${part.id}"
          aria-expanded="${moveOpen ? "true" : "false"}"
          title="Move this Part to another Paragraph while preserving revisions &amp; evaluations"
        >Move to Paragraph</button>
        </div>
      </details>

      <div class="part-move-panel ${moveOpen ? "" : "hidden"}" data-move-part-panel="${part.id}">
        ${moveOpen ? renderMovePartPanelInner(part) : ""}
      </div>

      <div class="job-row">
        <span class="job-tag">Part Job</span>
        <textarea
          class="job-input"
          rows="2"
          aria-label="Part ${code} job" data-field="part-job"
          data-part-id="${part.id}"
          placeholder="State the explicit 1–3 sentence job necessary for this paragraph to accomplish its job..."
        >${escapeHtml(part.job || "")}</textarea>
      </div>

      <div class="part-example-wrap">
        <div class="example-toggle-bar">
          <button class="example-toggle-btn" type="button" data-action="toggle-example" data-part-id="${
            part.id
          }" aria-expanded="${exampleExpanded ? "true" : "false"}">
            <span data-example-chevron="${part.id}" aria-hidden="true"></span>
            <span data-example-label="${part.id}">Example: what this might sound like${
              hasExample ? "" : " (none yet)"
            }</span>
          </button>
          <div style="display: flex; gap: 4px; align-items: center;">
            <button
              class="btn btn-ghost"
              type="button"
              data-action="adopt-part-example"
              data-part-id="${part.id}"
              data-example-adopt-btn="${part.id}"
              ${hasExample ? "" : "disabled"}
              title="Snapshot current draft and adopt this example as the Part draft"
            >Adopt Example</button>
            <button class="btn btn-ghost" type="button" data-action="generate-part-example" data-part-id="${
              part.id
            }" data-example-gen-btn="${part.id}">
              ${hasExample ? "Regenerate Example" : "Generate Example"}
            </button>
          </div>
        </div>
        <div class="example-drawer ${exampleExpanded ? "" : "hidden"}" data-example-drawer="${
    part.id
  }">
          <textarea
            class="example-textarea"
            rows="2"
            data-field="part-example"
            data-part-id="${part.id}"
            placeholder="1–3 sentence concrete example of what this Part might sound like..."
          >${escapeHtml(part.example_text || "")}</textarea>
        </div>
      </div>

      <textarea
        class="part-draft-textarea"
        rows="3"
        aria-label="Part ${code} draft" data-field="part-draft"
        data-part-id="${part.id}"
        placeholder="Write 1 to 3 academic sentences fulfilling this Part's job..."
      >${escapeHtml(part.draft_text || "")}</textarea>

      <div class="part-quote-badges-strip ${quoteStripHtml ? "" : "hidden"}" data-quote-badges="${
    part.id
  }">
        ${quoteStripHtml}
      </div>

      <div class="part-suggest-drawer ${suggestOpen ? "" : "hidden"}" data-suggest-drawer="${
    part.id
  }">
        ${renderSuggestDrawerInner(part)}
      </div>

      <div class="part-coach-strip ${
        state.partCoachLoading.has(part.id) ? "is-streaming" : ""
      }" data-coach-strip="${part.id}">
        ${renderCoachStripInner(part)}
      </div>

      <div
        class="part-critique-drawer ${escapeHtml(st)} ${critiqueExpanded ? "" : "hidden"}"
        data-critique-drawer="${part.id}"
      >
        ${renderCritiqueDrawerInner(part)}
      </div>

      <div
        class="part-history-drawer ${historyExpanded ? "" : "hidden"}"
        data-history-drawer="${part.id}"
      >
        ${renderHistoryDrawerInner(part)}
      </div>

      <div
        class="part-revisions-drawer ${revisionsExpanded ? "" : "hidden"}"
        data-revisions-drawer="${part.id}"
      >
        ${renderRevisionsDrawerInner(part)}
      </div>
      </div>
    </div>
  `;
}

export function renderOutlineEditor() {
  const root = document.getElementById("outline-editor-root");
  if (!root) return;
  const paper = state.currentPaper;
  const fields = document.getElementById("paper-fields");
  fields.innerHTML = paper ? `
    <label>Author
      <input type="text" data-field="paper-author" value="${escapeHtml(paper.author || "")}" placeholder="Author name" />
    </label>
    <label>Central thesis &amp; dialectical aim
      <textarea data-field="paper-thesis" rows="5" placeholder="What will this paper argue?">${escapeHtml(paper.thesis || "")}</textarea>
    </label>
    <button type="button" data-action="attach-paper-reading">Attach paper reading</button>
    <button type="button" data-action="generate-paper-examples">Generate missing examples</button>
    <button type="button" data-action="regenerate-paper-examples">Regenerate all examples</button>
    <button type="button" data-action="delete-paper">Delete paper</button>
  ` : "";
  document.getElementById("paper-properties").hidden = !paper;
  document.querySelector('#gloss-menu [data-action="add-section"]').disabled = !paper;
  const nextPaperId = paper ? Number(paper.id) : null;
  if (nextPaperId !== lastRenderedPaperId) {
    partDraftSelection.clear();
    folded.clear();
    lastRenderedPaperId = nextPaperId;
  }
  if (!paper) {
    state.focusMode = false;
    state.focusedPartId = null;
    state.openMovePartId = null;
    root.innerHTML = `<div class="paper-header-card"><p>Create or import a paper to begin.</p></div>`;
    renderStatusStrip();
    renderNavigatorRail();
    renderCompanionPane({ syncScroll: false });
    applyFocusModeDom();
    return;
  }
  if (state.openMovePartId !== null && !findPartInPaper(paper, state.openMovePartId)) {
    state.openMovePartId = null;
  }

  const html = [];

  html.push(`
    <textarea class="paper-title-input" data-field="paper-title" aria-label="Paper title"
      rows="2" placeholder="Paper title">${escapeHtml(paper.title || "")}</textarea>
  `);

  // Sections -> Paragraphs -> Parts
  (paper.sections || []).forEach((sec, sIdx) => {
    html.push(`
      <section class="section-card" id="section-card-${sec.id}" data-section-id="${sec.id}">
        ${threadHeader("section", sIdx + 1, sec, (sec.paragraphs || []).length)}
        <textarea class="section-title-input" rows="2" data-field="section-title" data-section-id="${sec.id}"
          aria-label="Section ${sIdx + 1} title" placeholder="Section title">${escapeHtml(sec.title || "")}</textarea>
        <details class="node-tools">
          <summary aria-label="Section ${sIdx + 1} tools">Tools</summary>
          <div class="node-commands">
            <button class="btn btn-ghost" type="button" data-action="attach-section-reading" data-section-id="${
              sec.id
            }">Readings</button>
            <button class="btn btn-ghost" type="button" data-action="generate-section-examples" data-section-id="${
              sec.id
            }" title="Generate coherent 1-3 sentence examples for missing Parts in this Section (passes sibling jobs &amp; examples)">Gen Examples</button>
            <button class="btn btn-ghost" type="button" data-action="regenerate-section-examples" data-section-id="${
              sec.id
            }" title="Regenerate coherent examples for all Parts in this Section">Regen</button>
            <button class="btn btn-ghost" type="button" data-action="move-section" data-direction="up" data-section-id="${
              sec.id
            }" title="Move Section up">&uarr;</button>
            <button class="btn btn-ghost" type="button" data-action="move-section" data-direction="down" data-section-id="${
              sec.id
            }" title="Move Section down">&darr;</button>
            <button class="btn btn-ghost" type="button" data-action="insert-section-below" data-position="${
              sec.position + 1
            }" title="Insert Section below">+ Section</button>
            <button class="btn btn-danger-ghost" type="button" data-action="delete-section" data-section-id="${
              sec.id
            }" title="Delete Section">&times;</button>
          </div>
        </details>

        <div class="job-row">
          <span class="job-tag">Section Job</span>
          <textarea
            class="job-input"
            rows="2"
            aria-label="Section ${sIdx + 1} job" data-field="section-job"
            data-section-id="${sec.id}"
            placeholder="Explicitly state the dialectical/argumentative job of this section..."
          >${escapeHtml(sec.job || "")}</textarea>
        </div>
    `);

    (sec.paragraphs || []).forEach((para, pIdx) => {
      html.push(`
        <div class="paragraph-card" id="paragraph-card-${para.id}" data-paragraph-id="${para.id}">
          ${threadHeader("paragraph", `${sIdx + 1}.${pIdx + 1}`, para, (para.parts || []).length)}
          <details class="node-tools">
            <summary aria-label="Paragraph ${sIdx + 1}.${pIdx + 1} tools">Tools</summary>
            <div class="node-commands">
              <button class="btn btn-ghost" type="button" data-action="attach-paragraph-reading" data-paragraph-id="${
                para.id
              }">Readings</button>
              <button class="btn btn-ghost" type="button" data-action="add-part" data-paragraph-id="${
                para.id
              }">+ Add Part</button>
              <button class="btn btn-ghost" type="button" data-action="move-paragraph" data-direction="up" data-paragraph-id="${
                para.id
              }" title="Move Paragraph up">&uarr;</button>
              <button class="btn btn-ghost" type="button" data-action="move-paragraph" data-direction="down" data-paragraph-id="${
                para.id
              }" title="Move Paragraph down">&darr;</button>
              <button class="btn btn-ghost" type="button" data-action="insert-paragraph-below" data-section-id="${
                sec.id
              }" data-position="${para.position + 1}" title="Insert Paragraph below">+ Para</button>
              <button class="btn btn-danger-ghost" type="button" data-action="delete-paragraph" data-paragraph-id="${
                para.id
              }" title="Delete Paragraph">&times;</button>
            </div>
          </details>

          <div class="job-row">
            <span class="job-tag">Paragraph Job</span>
            <textarea
              class="job-input"
              rows="2"
              aria-label="Paragraph ${sIdx + 1}.${pIdx + 1} job" data-field="paragraph-job"
              data-paragraph-id="${para.id}"
              placeholder="Explicitly state what this paragraph must accomplish for its enclosing section..."
            >${escapeHtml(para.job || "")}</textarea>
          </div>

          <div class="paragraph-rollup" data-paragraph-rollup="${para.id}">
            ${renderParagraphRollupInner(para)}
          </div>
      `);

      const paraParts = para.parts || [];
      paraParts.forEach((pt, ptIdx) => {
        const code = `${sIdx + 1}.${pIdx + 1}.${ptIdx + 1}`;
        html.push(renderPartCardHtml(pt, code, ptIdx, paraParts.length));
      });

      html.push(`</div></div>`);
    });

    html.push(`
        <div class="section-add-para-row" style="margin-top: 6px;">
          <button class="btn btn-light" type="button" data-action="add-paragraph" data-section-id="${sec.id}">
            + Add Paragraph to Section ${sIdx + 1}
          </button>
        </div>
        </div>
      </section>
    `);
  });

  html.push(`
    <div class="paper-append-sec-row" style="text-align: center; margin-top: 16px;">
      <button class="btn btn-primary" type="button" data-action="add-section">+ Append New Section</button>
    </div>
  `);

  root.innerHTML = html.join("");
  renderStatusStrip();
  renderNavigatorRail();
  renderCompanionPane({
    syncScroll: state.viewMode === "split" && state.companionMode === "manuscript",
  });
  applyFocusModeDom();
}

function patchCoachStripOnly(partId) {
  const found = findPartInPaper(state.currentPaper, partId);
  if (!found) return;
  const coachEl = document.querySelector(`[data-coach-strip="${partId}"]`);
  if (coachEl) {
    coachEl.classList.toggle("is-streaming", state.partCoachLoading.has(partId));
    coachEl.innerHTML = renderCoachStripInner(found.part);
  }
}

/**
 * Targeted DOM patch for a single Part card so active `<textarea>` focus & cursor never jump!
 */
export function patchPartSubviews(partId, { updateExampleValue = false } = {}) {
  const found = findPartInPaper(state.currentPaper, partId);
  if (!found) return;
  const { part, paragraph } = found;
  const st = part.accuracy_status || "ungraded";

  const card = document.getElementById(`part-card-${partId}`);
  if (card) {
    const cardClasses = ["part-card", `status-${st}`];
    if (state.focusedPartId === partId) cardClasses.push("is-focused");
    if (state.focusMode && state.focusedPartId === partId) cardClasses.push("focus-target");
    card.className = cardClasses.join(" ");
  }

  const meterEl = document.querySelector(`[data-part-meter="${partId}"]`);
  if (meterEl) {
    const count =
      typeof part.sentence_count === "number"
        ? part.sentence_count
        : countAcademicSentences(part.draft_text || "");
    const meter = formatSentenceMeter(count);
    meterEl.className = `sentence-meter ${meter.cssClass}`;
    meterEl.textContent = meter.label;
  }

  const pillEl = document.querySelector(`[data-part-accuracy-pill="${partId}"]`);
  if (pillEl) {
    pillEl.className = `accuracy-pill ${st}`;
    pillEl.innerHTML = renderAccuracyPillInner(part);
  }

  const modBadgeEl = document.querySelector(`[data-part-modified-badge="${partId}"]`);
  if (modBadgeEl) {
    modBadgeEl.classList.toggle("hidden", !isPartModifiedSinceLastGrade(part));
  }

  const historyOpen = state.openHistory.has(partId);
  const histBtn = document.querySelector(`[data-part-history-btn="${partId}"]`);
  if (histBtn) {
    histBtn.classList.toggle("active", historyOpen);
    histBtn.setAttribute("aria-expanded", historyOpen ? "true" : "false");
  }
  const evalCountEl = document.querySelector(`[data-eval-count="${partId}"]`);
  if (evalCountEl) {
    evalCountEl.textContent = String(Number(part.evaluation_count || 0));
  }
  const histDrawer = document.querySelector(`[data-history-drawer="${partId}"]`);
  if (histDrawer) {
    histDrawer.classList.toggle("hidden", !historyOpen);
    const histEntry = state.partEvaluations.get(partId);
    const latestRunId =
      histEntry && Array.isArray(histEntry.evaluations) && histEntry.evaluations.length > 0
        ? histEntry.evaluations[0].id
        : "";
    const histSig = [
      historyOpen ? "1" : "0",
      Number(part.evaluation_count || 0),
      histEntry?.loading ? "L" : "I",
      histEntry?.loaded ? "D" : "N",
      histEntry?.evaluations?.length ?? 0,
      latestRunId,
      histEntry?.error || "",
    ].join("|");
    if (histDrawer.dataset.historySig !== histSig) {
      histDrawer.dataset.historySig = histSig;
      histDrawer.innerHTML = renderHistoryDrawerInner(part);
    }
  }

  const revisionsOpen = state.openRevisions.has(partId);
  const revBtn = document.querySelector(`[data-part-revisions-btn="${partId}"]`);
  if (revBtn) {
    revBtn.classList.toggle("active", revisionsOpen);
    revBtn.setAttribute("aria-expanded", revisionsOpen ? "true" : "false");
  }
  const revCountEl = document.querySelector(`[data-rev-count="${partId}"]`);
  if (revCountEl) {
    revCountEl.textContent = String(Number(part.revision_count || 0));
  }
  const revDrawer = document.querySelector(`[data-revisions-drawer="${partId}"]`);
  if (revDrawer) {
    revDrawer.classList.toggle("hidden", !revisionsOpen);
    const revEntry = state.partRevisions.get(partId);
    const latestRevId =
      revEntry && Array.isArray(revEntry.revisions) && revEntry.revisions.length > 0
        ? revEntry.revisions[0].id
        : "";
    const revSig = [
      revisionsOpen ? "1" : "0",
      Number(part.revision_count || 0),
      revEntry?.loading ? "L" : "I",
      revEntry?.loaded ? "D" : "N",
      revEntry?.revisions?.length ?? 0,
      latestRevId,
      revEntry?.error || "",
    ].join("|");
    if (revDrawer.dataset.revisionsSig !== revSig) {
      revDrawer.dataset.revisionsSig = revSig;
      revDrawer.innerHTML = renderRevisionsDrawerInner(part);
    }
  }

  const quoteStripEl = document.querySelector(`[data-quote-badges="${partId}"]`);
  if (quoteStripEl) {
    const qHtml = renderQuoteBadgesStripInner(part);
    quoteStripEl.classList.toggle("hidden", !qHtml);
    quoteStripEl.innerHTML = qHtml;
  }

  const suggestEl = document.querySelector(`[data-suggest-drawer="${partId}"]`);
  if (suggestEl) {
    const suggestEntry = state.partSuggestedReadings.get(partId);
    const sOpen = Boolean(suggestEntry && suggestEntry.open);
    suggestEl.classList.toggle("hidden", !sOpen);
    suggestEl.innerHTML = renderSuggestDrawerInner(part);
  }

  const coachEl = document.querySelector(`[data-coach-strip="${partId}"]`);
  if (coachEl) {
    coachEl.classList.toggle("is-streaming", state.partCoachLoading.has(partId));
    coachEl.innerHTML = renderCoachStripInner(part);
  }

  if (paragraph) {
    const rollupEl = document.querySelector(`[data-paragraph-rollup="${paragraph.id}"]`);
    if (rollupEl) {
      rollupEl.innerHTML = renderParagraphRollupInner(paragraph);
    }
    if (state.focusMode) {
      const focusRollupEl = document.querySelector(`[data-focus-rollup="${paragraph.id}"]`);
      if (focusRollupEl) {
        focusRollupEl.innerHTML = renderParagraphRollupInner(paragraph);
      }
    }
  }

  const critiqueEl = document.querySelector(`[data-critique-drawer="${partId}"]`);
  if (critiqueEl) {
    if (st !== "red") {
      state.dismissedRedCritiques.delete(partId);
    }
    const open = isCritiqueOpen(part);
    critiqueEl.className = `part-critique-drawer ${st} ${open ? "" : "hidden"}`;
    critiqueEl.innerHTML = renderCritiqueDrawerInner(part);
  }

  if (updateExampleValue) {
    state.openExamples.add(partId);
    const exArea = document.querySelector(`[data-field="part-example"][data-part-id="${partId}"]`);
    if (exArea) exArea.value = part.example_text || "";
  }

  const exampleOpen = state.openExamples.has(partId);
  const exDrawer = document.querySelector(`[data-example-drawer="${partId}"]`);
  if (exDrawer) exDrawer.classList.toggle("hidden", !exampleOpen);
  const exToggleBtn = document.querySelector(
    `[data-action="toggle-example"][data-part-id="${partId}"]`
  );
  if (exToggleBtn) exToggleBtn.setAttribute("aria-expanded", exampleOpen ? "true" : "false");
  const hasExample = Boolean((part.example_text || "").trim());
  const exLabel = document.querySelector(`[data-example-label="${partId}"]`);
  if (exLabel) {
    exLabel.textContent = `Example: what this might sound like${hasExample ? "" : " (none yet)"}`;
  }
  const exGenBtn = document.querySelector(`[data-example-gen-btn="${partId}"]`);
  if (exGenBtn && !exGenBtn.disabled) {
    exGenBtn.textContent = hasExample ? "Regenerate Example" : "Generate Example";
  }
  const exAdoptBtn = document.querySelector(`[data-example-adopt-btn="${partId}"]`);
  if (exAdoptBtn) {
    exAdoptBtn.disabled = !hasExample;
  }

  const navDot = document.querySelector(`[data-nav-dot="${partId}"]`);
  if (navDot) {
    navDot.className = `grade-dot ${st}`;
  }
  const navPartBtn = document.querySelector(`[data-scroll-part="${partId}"]`);
  if (navPartBtn) {
    const sentCount =
      typeof part.sentence_count === "number"
        ? part.sentence_count
        : countAcademicSentences(part.draft_text || "");
    const existingBadge = navPartBtn.querySelector(".nav-over-badge");
    if (sentCount > 3) {
      if (existingBadge) {
        existingBadge.title = `${sentCount} sentences`;
      } else {
        const badge = document.createElement("span");
        badge.className = "nav-over-badge";
        badge.title = `${sentCount} sentences`;
        badge.textContent = ">3";
        navPartBtn.appendChild(badge);
      }
    } else if (existingBadge) {
      existingBadge.remove();
    }
  }

  renderStatusStrip();
  if ((state.readinessFilter || "all") !== "all") {
    renderNavigatorRail();
  } else {
    renderReadinessFilterPanel();
  }
  if (state.viewMode !== "outline") {
    renderManuscriptPreview({
      syncScroll: state.viewMode === "split" && state.companionMode === "manuscript",
    });
  }
}

export function insertQuoteIntoActivePart(
  quoteText,
  { source = "", docTitle = "", docId = "", locator = "" } = {}
) {
  const paper = state.currentPaper;
  if (!paper) {
    showToast("Open a paper before inserting a quotation.", "info");
    return false;
  }
  const partId = resolveActivePartId();
  if (!partId) {
    showToast("Add or select a Part box before inserting a quotation.", "info");
    return false;
  }
  const found = findPartInPaper(paper, partId);
  if (!found) return false;

  const formatted = formatQuotedCitationInsertion(quoteText, {
    source,
    docTitle,
    docId,
    locator,
  });
  if (!formatted) {
    showToast("Select non-empty text to insert as a quotation.", "info");
    return false;
  }

  const draftEl = document.querySelector(`[data-field="part-draft"][data-part-id="${partId}"]`);
  revealThread(document.getElementById(`part-card-${partId}`));
  const currentVal = draftEl ? draftEl.value : found.part.draft_text || "";
  const savedSel = partDraftSelection.get(partId);
  const selStart = savedSel
    ? savedSel.start
    : draftEl && typeof draftEl.selectionStart === "number"
    ? draftEl.selectionStart
    : currentVal.length;
  const selEnd = savedSel
    ? savedSel.end
    : draftEl && typeof draftEl.selectionEnd === "number"
    ? draftEl.selectionEnd
    : selStart;

  const next = insertTextAtCursor(currentVal, formatted, selStart, selEnd);
  const ownerPaper = paper;
  found.part.draft_text = next.text;
  found.part.sentence_count = countAcademicSentences(next.text);
  if (found.part.accuracy_status !== "ungraded") {
    found.part.accuracy_stale = true;
    found.part.modified_since_last_grade = true;
  }

  if (draftEl) {
    draftEl.value = next.text;
  }
  partDraftSelection.set(partId, { start: next.selectionStart, end: next.selectionEnd });
  if (state.focusedPartId !== partId) {
    setFocusedPart(partId, { updateFocusDom: false });
  } else {
    state.focusedPartId = partId;
  }
  recomputePaperTallies();
  updateParagraphRollupInState(found.paragraph.id);
  patchPartSubviews(partId);

  if (draftEl && typeof draftEl.focus === "function") {
    draftEl.focus();
    if (typeof draftEl.setSelectionRange === "function") {
      draftEl.setSelectionRange(next.selectionStart, next.selectionEnd);
    }
  }

  scheduleAutosave(`part-draft-${partId}`, async () => {
    const cur = findPartInPaper(ownerPaper, partId);
    if (!cur) return;
    const updated = await api.updatePart(partId, { draft_text: cur.part.draft_text });
    if (state.currentPaper && state.currentPaper.id === ownerPaper.id) {
      mergePartFromServer(partId, updated);
      patchPartSubviews(partId);
    }
  });

  scheduleDebouncedCoach(partId, next.text, false);
  const locBit = locator ? ` (${locator})` : "";
  showToast(`Inserted quote${locBit} into Part ${found.code}.`, "success");
  return true;
}

export async function triggerPartCoach(partId, draftText, { explicit = false } = {}) {
  // Cancel any pending debounce timer for this Part.
  if (state.partCoachTimers.has(partId)) {
    window.clearTimeout(state.partCoachTimers.get(partId));
    state.partCoachTimers.delete(partId);
  }

  // Abort any in-flight coach HTTP call for this Part.
  if (state.partCoachAbort.has(partId)) {
    state.partCoachAbort.get(partId).abort();
    state.partCoachAbort.delete(partId);
  }

  const found = findPartInPaper(state.currentPaper, partId);
  if (!found) return;
  const ownerPaperId = state.currentPaper.id;
  let seq = nextCoachSeqForPart(partId, found.part.coach_seq || 0);
  const controller = new AbortController();
  state.partCoachAbort.set(partId, controller);
  state.partCoachLoading.add(partId);
  state.partCoachStream.set(partId, {
    provider: "",
    model: "",
    chars: 0,
    partial: null,
    mode: "connecting",
  });
  state.partCoachHint.delete(partId);
  patchPartSubviews(partId);

  // Flush pending job/context autosaves AND serialize past any in-flight draft PATCH
  // so coaching grades the latest Part/Paragraph/Section job and an older PATCH cannot clobber SQLite.
  // Coaching may be offline or fail before it saves anything. Never cancel the draft write.
  await flushAutosaveKeys([
    `part-meta-${partId}`,
    `paragraph-${found.paragraph.id}`,
    `section-${found.section.id}`,
    `part-draft-${partId}`,
  ]);

  try {
    if (controller.signal.aborted || state.currentPaper?.id !== ownerPaperId ||
        state.partCoachSeq.get(partId) !== seq) return;
    if (state.failedSaves.has(`part-draft-${partId}`) ||
        findPartInPaper(state.currentPaper, partId)?.part.draft_text !== draftText) return;
    const res = await api.streamCoachPart(
      partId,
      { seq }, // Use the committed text; late coach requests must never rewrite a draft.
      {
        signal: controller.signal,
        getFallbackSeq: () => {
          if (controller.signal.aborted || (state.partCoachSeq.get(partId) || 0) !== seq) {
            return null;
          }
          seq = nextCoachSeqForPart(partId, seq);
          return seq;
        },
        onMeta: (meta) => {
          if ((state.partCoachSeq.get(partId) || 0) !== seq) return;
          const prev = state.partCoachStream.get(partId) || {};
          state.partCoachStream.set(partId, {
            ...prev,
            provider: meta.provider || "",
            model: meta.model || "",
            mode: meta.mode || "stream",
          });
          patchCoachStripOnly(partId);
        },
        onDelta: (delta) => {
          if ((state.partCoachSeq.get(partId) || 0) !== seq) return;
          const prev = state.partCoachStream.get(partId) || {};
          state.partCoachStream.set(partId, {
            ...prev,
            chars: typeof delta.chars === "number" ? delta.chars : prev.chars || 0,
            partial:
              delta.partial && Object.keys(delta.partial).length > 0
                ? delta.partial
                : prev.partial || null,
            mode: delta.fallback ? "fallback" : "stream",
          });
          patchCoachStripOnly(partId);
        },
      }
    );
    // Ignore stale/out-of-order responses while keeping local seq caught up with server.
    if ((state.partCoachSeq.get(partId) || 0) !== seq || res.stale) {
      if (res.part && res.part.coach_seq) {
        const prevSeq = state.partCoachSeq.get(partId) || 0;
        if (res.part.coach_seq > prevSeq) {
          state.partCoachSeq.set(partId, res.part.coach_seq);
        }
      }
      return;
    }
    if (res.part) {
      mergePartFromServer(partId, res.part);
      const latestFound = findPartInPaper(state.currentPaper, partId);
      if (latestFound) {
        const draftMatchesServer = latestFound.part.draft_text === res.part.draft_text;
        updateParagraphRollupInState(
          latestFound.paragraph.id,
          draftMatchesServer ? res.paragraph_rollup : null
        );
      }
    } else if (res.coach_feedback) {
      const latestFound = findPartInPaper(state.currentPaper, partId);
      if (latestFound) {
        latestFound.part.coach_feedback = res.coach_feedback;
        updateParagraphRollupInState(latestFound.paragraph.id, res.paragraph_rollup || null);
      }
    }
  } catch (err) {
    if (err.name === "AbortError") return;
    if ((state.partCoachSeq.get(partId) || 0) !== seq) return;
    if (err.code === "missing_api_key") {
      state.partCoachHint.set(partId, "missing_api_key");
      if (explicit) {
        callbacks.onOpenApiKeyPrompt({
          reason: "missing_api_key",
          slot: "fast",
          message: err.message || "",
        });
      }
    } else {
      showToast(`Coach error: ${err.message}`, "error");
    }
  } finally {
    if (state.partCoachAbort.get(partId) === controller) {
      state.partCoachLoading.delete(partId);
      state.partCoachStream.delete(partId);
      state.partCoachAbort.delete(partId);
      patchPartSubviews(partId);
    }
  }
}

function cancelInFlightCoach(partId) {
  let hadActive = false;
  if (state.partCoachAbort.has(partId)) {
    state.partCoachAbort.get(partId).abort();
    state.partCoachAbort.delete(partId);
    hadActive = true;
  }
  if (state.partCoachLoading.has(partId)) {
    state.partCoachLoading.delete(partId);
    hadActive = true;
  }
  if (state.partCoachStream.has(partId)) {
    state.partCoachStream.delete(partId);
  }
  const found = findPartInPaper(state.currentPaper, partId);
  nextCoachSeqForPart(partId, found?.part?.coach_seq || 0);
  return hadActive;
}

function scheduleDebouncedCoach(partId, draftText, immediate = false) {
  if (state.partCoachTimers.has(partId)) {
    window.clearTimeout(state.partCoachTimers.get(partId));
    state.partCoachTimers.delete(partId);
  }
  if (!draftText.trim()) {
    cancelInFlightCoach(partId);
    patchPartSubviews(partId);
    return;
  }
  if (immediate) {
    triggerPartCoach(partId, draftText);
    return;
  }
  if (cancelInFlightCoach(partId)) {
    patchPartSubviews(partId);
  }
  const timer = window.setTimeout(() => {
    state.partCoachTimers.delete(partId);
    triggerPartCoach(partId, draftText);
  }, COACH_DEBOUNCE_MS);
  state.partCoachTimers.set(partId, timer);
}

async function runParagraphRollupEvaluation(paragraphId, triggerBtn = null) {
  const paper = state.currentPaper;
  if (!paper) return;
  const ownerPaperId = paper.id;
  const findParaIn = (p) => {
    for (const sec of p?.sections || []) {
      const found = (sec.paragraphs || []).find((para) => para.id === paragraphId);
      if (found) return found;
    }
    return null;
  };
  const initialPara = findParaIn(paper);
  if (!initialPara) return;

  if (triggerBtn) {
    triggerBtn.disabled = true;
    triggerBtn.textContent = "Checking…";
  }
  try {
    await flushPendingAutosaves();
    if (!state.currentPaper || state.currentPaper.id !== ownerPaperId) return;
    const res = await api.evaluateParagraphRollup(paragraphId, { mode: "auto" });
    if (!state.currentPaper || state.currentPaper.id !== ownerPaperId) return;
    const targetPara = findParaIn(state.currentPaper) || initialPara;
    if (res.rollup || res.job_rollup) {
      updateParagraphRollupInState(paragraphId, res.rollup || res.job_rollup);
    }
    if (res.rollup_feedback !== undefined) {
      targetPara.rollup_feedback = res.rollup_feedback;
    }
    if (res.rollup_hash !== undefined) {
      targetPara.rollup_hash = res.rollup_hash;
    }
    if (res.current_rollup_hash !== undefined) {
      targetPara.current_rollup_hash = res.current_rollup_hash;
    }
    if (typeof res.rollup_stale === "boolean") {
      targetPara.rollup_stale = res.rollup_stale;
    }
    if (res.rollup_checked_at !== undefined) {
      targetPara.rollup_checked_at = res.rollup_checked_at;
    }
    const rollupEl = document.querySelector(`[data-paragraph-rollup="${paragraphId}"]`);
    if (rollupEl) rollupEl.innerHTML = renderParagraphRollupInner(targetPara);
    const focusRollupEl = document.querySelector(`[data-focus-rollup="${paragraphId}"]`);
    if (focusRollupEl) focusRollupEl.innerHTML = renderParagraphRollupInner(targetPara);
    if (res.warning) {
      showToast(res.warning, "info");
    } else if (res.cached) {
      showToast("Paragraph rollup is already up to date.", "info");
    } else {
      showToast("Updated Paragraph job-fulfillment rollup.", "success");
    }
  } catch (err) {
    if (!state.currentPaper || state.currentPaper.id !== ownerPaperId) return;
    const targetPara = findParaIn(state.currentPaper) || initialPara;
    if (err.code === "missing_api_key") {
      showToast("Configure an API key for AI paragraph rollup synthesis.", "error");
      callbacks.onOpenApiKeyPrompt({
        reason: "missing_api_key",
        slot: "fast",
        message: err.message || "",
      });
    } else {
      showToast(`Paragraph rollup failed: ${err.message}`, "error");
    }
    const rollupEl = document.querySelector(`[data-paragraph-rollup="${paragraphId}"]`);
    if (rollupEl) rollupEl.innerHTML = renderParagraphRollupInner(targetPara);
    const focusRollupEl = document.querySelector(`[data-focus-rollup="${paragraphId}"]`);
    if (focusRollupEl) focusRollupEl.innerHTML = renderParagraphRollupInner(targetPara);
  }
}

export function attachEditorEvents() {
  const root = document.getElementById("outline-editor-root");
  const nav = document.getElementById("navigator-tree");
  const filterPanel = document.getElementById("readiness-filter-panel");
  const focusHeader = document.getElementById("focus-context-header");

  if (filterPanel) {
    filterPanel.addEventListener("click", (ev) => {
      const filterBtn = ev.target.closest("[data-readiness-filter]");
      if (filterBtn) {
        setReadinessFilter(filterBtn.dataset.readinessFilter, { jump: true, cycleIfSame: false });
        return;
      }
      const jumpBtn = ev.target.closest("[data-readiness-jump]");
      if (jumpBtn) {
        jumpReadinessMatch(jumpBtn.dataset.readinessJump === "prev" ? -1 : 1);
      }
    });
  }

  if (focusHeader) {
    focusHeader.addEventListener("click", async (ev) => {
      const rollupBtn = ev.target.closest('[data-action="evaluate-paragraph-rollup"]');
      if (rollupBtn) {
        await runParagraphRollupEvaluation(Number(rollupBtn.dataset.paragraphId), rollupBtn);
        return;
      }
      const navBtn = ev.target.closest("[data-focus-nav]");
      if (navBtn) {
        stepFocusedPart(navBtn.dataset.focusNav === "prev" ? -1 : 1);
        return;
      }
      const actBtn = ev.target.closest("[data-focus-action]");
      if (actBtn && actBtn.dataset.focusAction === "exit") {
        setFocusMode(false);
      }
    });
  }

  if (nav) {
    nav.addEventListener("click", (ev) => {
      const resetBtn = ev.target.closest("[data-readiness-filter]");
      if (resetBtn) {
        setReadinessFilter(resetBtn.dataset.readinessFilter, { jump: false });
        return;
      }
      const secBtn = ev.target.closest("[data-scroll-section]");
      if (secBtn) {
        const secId = Number(secBtn.dataset.scrollSection);
        if (state.focusMode && state.currentPaper) {
          const sec = (state.currentPaper.sections || []).find((s) => s.id === secId);
          let firstPt = null;
          for (const p of sec?.paragraphs || []) {
            if (p.parts && p.parts.length > 0) {
              firstPt = p.parts[0];
              break;
            }
          }
          if (firstPt) {
            focusPartById(firstPt.id, { focusDraft: true, scroll: true });
            return;
          }
        }
        callbacks.onOutlineJump();
        const el = document.getElementById(`section-card-${secId}`);
        revealThread(el);
        if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
        return;
      }
      const partBtn = ev.target.closest("[data-scroll-part]");
      if (partBtn) {
        focusPartById(Number(partBtn.dataset.scrollPart), { focusDraft: true, scroll: true });
      }
    });
  }

  if (!root) return;

  root.addEventListener("focusin", (ev) => {
    const card = ev.target.closest?.("[data-part-id]");
    if (card && card.dataset.partId) {
      const pid = Number(card.dataset.partId);
      // Avoid layout-shifting expansion during mousedown/focusin on buttons inside dimmed sibling cards.
      if (
        state.focusMode &&
        pid !== state.focusedPartId &&
        ev.target.tagName === "BUTTON"
      ) {
        return;
      }
      setFocusedPart(pid, { updateFocusDom: true });
    }
  });

  const recordDraftSelection = (ev) => {
    const target = ev.target;
    if (!target || target.dataset?.field !== "part-draft") return;
    const pid = Number(target.dataset.partId);
    if (!pid) return;
    if (typeof target.selectionStart === "number") {
      partDraftSelection.set(pid, {
        start: target.selectionStart,
        end: typeof target.selectionEnd === "number" ? target.selectionEnd : target.selectionStart,
      });
    }
  };

  root.addEventListener("select", recordDraftSelection, true);
  root.addEventListener("keyup", recordDraftSelection);
  root.addEventListener("mouseup", recordDraftSelection);
  root.addEventListener("focusout", recordDraftSelection);

  root.addEventListener("change", (ev) => {
    const target = ev.target;
    if (!target || !target.dataset?.moveTargetParagraph || !state.currentPaper) return;
    const partId = Number(target.dataset.moveTargetParagraph);
    const targetParaId = Number(target.value);
    const found = findPartInPaper(state.currentPaper, partId);
    const targetPara = listPaperParagraphs(state.currentPaper).find(
      (p) => Number(p.id) === targetParaId
    );
    const posSelect = root.querySelector(`[data-move-target-position="${partId}"]`);
    if (found && targetPara && posSelect) {
      posSelect.innerHTML = renderMovePositionOptionsHtml(
        targetPara,
        found.part.paragraph_id,
        Number(found.part.position || 0)
      );
    }
  });

  // Input listeners (delegated; never replaces active input element)
  const commands = document.getElementById("gloss-menu");
  const handleInput = (ev) => {
    const target = ev.target;
    const field = target.dataset.field;
    const paper = state.currentPaper;
    if (!field || !paper) return;

    if (field === "paper-title") {
      paper.title = target.value;
      if (state.viewMode !== "outline") renderManuscriptPreview();
      if (!paper.title.trim()) {
        state.editVersion++; // Even an invalid title is an edit during a paper switch.
        cancelAutosaveTimer(`paper-meta-${paper.id}`);
        setAutosaveStatus("Title required");
        return;
      }
      scheduleAutosave(`paper-meta-${paper.id}`, async () => {
        if (!paper.title.trim()) {
          setAutosaveStatus("Title required");
          return;
        }
        const updated = await api.updatePaper(paper.id, { title: paper.title });
        // The PATCH already returned the saved title. A second GET could fail
        // independently and turn a successful write into a false close warning.
        const item = state.papers.find((p) => p.id === paper.id);
        if (item) item.title = updated.title;
        const option = document.querySelector(`#paper-select option[value="${paper.id}"]`);
        if (option) option.textContent = updated.title;
      });
      return;
    }

    if (field === "paper-author") {
      paper.author = target.value;
      if (state.viewMode !== "outline") renderManuscriptPreview();
      scheduleAutosave(`paper-author-${paper.id}`, async () => {
        await api.updatePaper(paper.id, { author: paper.author });
      });
      return;
    }

    if (field === "paper-thesis") {
      paper.thesis = target.value;
      if (state.viewMode !== "outline") renderManuscriptPreview();
      scheduleAutosave(`paper-thesis-${paper.id}`, async () => {
        await api.updatePaper(paper.id, { thesis: paper.thesis });
      });
      return;
    }

    if (field === "section-title" || field === "section-job") {
      const sectionId = Number(target.dataset.sectionId);
      const sec = (paper.sections || []).find((s) => s.id === sectionId);
      if (!sec) return;
      if (field === "section-title") sec.title = target.value;
      else sec.job = target.value;
      renderNavigatorRail();
      if (state.viewMode !== "outline") renderManuscriptPreview();
      if (state.focusMode) renderFocusContextHeader();
      scheduleAutosave(`section-${sectionId}`, async () => {
        if (!sec.title.trim()) {
          await api.updateSection(sectionId, { job: sec.job });
          setAutosaveStatus("Section title required");
          return;
        }
        await api.updateSection(sectionId, { title: sec.title, job: sec.job });
      });
      return;
    }

    if (field === "paragraph-job") {
      const paragraphId = Number(target.dataset.paragraphId);
      for (const sec of paper.sections || []) {
        const para = (sec.paragraphs || []).find((p) => p.id === paragraphId);
        if (para) {
          para.job = target.value;
          updateParagraphRollupInState(paragraphId);
          const rollupEl = document.querySelector(`[data-paragraph-rollup="${paragraphId}"]`);
          if (rollupEl) rollupEl.innerHTML = renderParagraphRollupInner(para);
          renderNavigatorRail();
          if (state.viewMode !== "outline") renderManuscriptPreview();
          if (state.focusMode) renderFocusContextHeader();
          scheduleAutosave(`paragraph-${paragraphId}`, async () => {
            await api.updateParagraph(paragraphId, { job: para.job });
          });
          break;
        }
      }
      return;
    }

    if (field === "part-job" || field === "part-example") {
      const partId = Number(target.dataset.partId);
      const ownerPaper = paper;
      const found = findPartInPaper(ownerPaper, partId);
      if (!found) return;
      if (field === "part-job") {
        found.part.job = target.value;
        if ((found.part.draft_text || "").trim() && found.part.accuracy_status !== "ungraded") {
          found.part.accuracy_stale = true;
          found.part.modified_since_last_grade = true;
        }
        updateParagraphRollupInState(found.paragraph.id);
        renderNavigatorRail();
      } else {
        found.part.example_text = target.value;
      }
      patchPartSubviews(partId);
      scheduleAutosave(`part-meta-${partId}`, async () => {
        const cur = findPartInPaper(ownerPaper, partId);
        if (!cur) return;
        const updated = await api.updatePart(partId, {
          job: cur.part.job,
          example_text: cur.part.example_text,
        });
        if (state.currentPaper && state.currentPaper.id === ownerPaper.id) {
          mergePartFromServer(partId, updated);
          patchPartSubviews(partId);
        }
      });
      return;
    }

    if (field === "part-draft") {
      const partId = Number(target.dataset.partId);
      const ownerPaper = paper;
      const found = findPartInPaper(ownerPaper, partId);
      if (!found) return;
      if (state.focusedPartId !== partId) {
        setFocusedPart(partId, { updateFocusDom: false });
      }
      const val = target.value;
      if (typeof target.selectionStart === "number") {
        partDraftSelection.set(partId, {
          start: target.selectionStart,
          end: typeof target.selectionEnd === "number" ? target.selectionEnd : target.selectionStart,
        });
      }
      found.part.draft_text = val;
      found.part.sentence_count = countAcademicSentences(val);
      if (!val.trim()) {
        found.part.accuracy_status = "ungraded";
        found.part.accuracy_stale = false;
        found.part.modified_since_last_grade = false;
        found.part.coach_feedback = null;
        found.part.quote_verifications = [];
        found.part.quote_verified_at = null;
        state.partQuoteDetailOpen.delete(partId);
      } else if (found.part.accuracy_status !== "ungraded") {
        found.part.accuracy_stale = true;
        found.part.modified_since_last_grade = true;
      }
      recomputePaperTallies();
      updateParagraphRollupInState(found.paragraph.id);
      patchPartSubviews(partId);

      // Schedule non-blocking draft persistence
      scheduleAutosave(`part-draft-${partId}`, async () => {
        const cur = findPartInPaper(ownerPaper, partId);
        if (!cur) return;
        const updated = await api.updatePart(partId, { draft_text: cur.part.draft_text });
        if (state.currentPaper && state.currentPaper.id === ownerPaper.id) {
          mergePartFromServer(partId, updated);
          patchPartSubviews(partId);
        }
      });

      // Real-time fast coach: immediate on sentence/clause boundary punctuation, 650ms debounce otherwise
      const immediate = isBoundaryTrigger(ev.data, val, target.selectionStart, ev.inputType || "");
      scheduleDebouncedCoach(partId, val, immediate);
    }
  };
  root.addEventListener("input", handleInput);
  commands.addEventListener("input", handleInput);

  // Both surfaces use the same save ordering and confirmation checks.
  const handleCommand = async (ev) => {
    const fold = ev.target.closest("[data-fold]");
    if (fold) {
      setFold(fold, fold.getAttribute("aria-expanded") === "true");
      fold.focus();
      return;
    }
    const btn = ev.target.closest("[data-action]");
    if (!btn || !state.currentPaper) return;
    const action = btn.dataset.action;
    const paperId = state.currentPaper.id;

    try {
      if (action === "open-settings") {
        callbacks.onOpenSettings();
        return;
      }

      if (action === "open-api-key-prompt") {
        callbacks.onOpenApiKeyPrompt({
          reason: "missing_api_key",
          slot: btn.dataset.slot || null,
        });
        return;
      }

      if (action === "toggle-move-part-panel" || action === "close-move-part-panel") {
        const partId = Number(btn.dataset.partId);
        if (action === "close-move-part-panel") {
          closeMovePartPanel({ restoreFocus: true });
          return;
        }
        if (state.openMovePartId === partId) {
          closeMovePartPanel({ restoreFocus: false });
          return;
        }
        closeMovePartPanel({ restoreFocus: false });
        state.openMovePartId = partId;

        const panel = root.querySelector(`[data-move-part-panel="${partId}"]`);
        const toggleBtn = root.querySelector(
          `[data-action="toggle-move-part-panel"][data-part-id="${partId}"]`
        );
        const found = findPartInPaper(state.currentPaper, partId);
        if (panel && found) {
          panel.innerHTML = renderMovePartPanelInner(found.part);
          panel.classList.remove("hidden");
          const paraSelect = panel.querySelector(`[data-move-target-paragraph="${partId}"]`);
          if (paraSelect && typeof paraSelect.focus === "function") {
            paraSelect.focus();
          }
        }
        if (toggleBtn) {
          toggleBtn.classList.add("active");
          toggleBtn.setAttribute("aria-expanded", "true");
        }
        return;
      }

      if (action === "confirm-move-part-paragraph") {
        const partId = Number(btn.dataset.partId);
        const paraSelect = root.querySelector(`[data-move-target-paragraph="${partId}"]`);
        const posSelect = root.querySelector(`[data-move-target-position="${partId}"]`);
        const targetParagraphId = Number(paraSelect?.value);
        const targetPosition = Number(posSelect?.value);
        if (!Number.isInteger(targetParagraphId) || targetParagraphId < 1) {
          showToast("Select a destination Paragraph first.", "info");
          return;
        }
        if (!Number.isInteger(targetPosition) || targetPosition < 0) {
          showToast("Select a valid destination position.", "error");
          return;
        }
        btn.disabled = true;
        try {
          await flushPendingAutosaves();
          if (!state.currentPaper || state.currentPaper.id !== paperId) return;
          const res = await api.movePart(partId, {
            paragraph_id: targetParagraphId,
            position: targetPosition,
          });
          if (state.currentPaper?.id === paperId) {
            state.openMovePartId = null;
            state.focusedPartId = partId;
            await callbacks.onReloadPaper(paperId);
            focusPartById(partId, { focusDraft: false, scroll: true });
            const movedFound = findPartInPaper(state.currentPaper, partId);
            const destLabel = movedFound
              ? `Paragraph ${movedFound.sIdx + 1}.${movedFound.pIdx + 1}`
              : `Paragraph #${targetParagraphId}`;
            const crossNote = res?.moved_across_paragraphs
              ? " (revisions & evaluations preserved)"
              : "";
            showToast(`Moved Part to ${destLabel}${crossNote}.`, "success");
          }
        } finally {
          if (document.contains(btn)) btn.disabled = false;
        }
        return;
      }

      if (action === "toggle-revisions") {
        const partId = Number(btn.dataset.partId);
        await togglePartRevisions(partId);
        return;
      }

      if (action === "refresh-part-revisions") {
        const partId = Number(btn.dataset.partId);
        state.openRevisions.add(partId);
        await loadPartRevisions(partId, true);
        return;
      }

      if (action === "save-part-revision") {
        const partId = Number(btn.dataset.partId);
        btn.disabled = true;
        try {
          await flushPendingAutosaves();
          const res = await api.createPartRevision(partId, "manual");
          if (!state.currentPaper || state.currentPaper.id !== paperId) return;
          state.openRevisions.add(partId);
          await loadPartRevisions(partId, true);
          if (res?.revision) {
            showToast("Saved Part revision snapshot.", "success");
          } else {
            showToast("Draft is empty — write prose before saving a snapshot.", "info");
          }
        } finally {
          if (document.contains(btn)) btn.disabled = false;
        }
        return;
      }

      if (action === "restore-part-revision") {
        const partId = Number(btn.dataset.partId);
        const revId = Number(btn.dataset.revisionId);
        btn.disabled = true;
        try {
          await flushPendingAutosaves();
          const res = await api.restorePartRevision(partId, revId, false);
          if (!state.currentPaper || state.currentPaper.id !== paperId) return;
          if (res.part) {
            cancelInFlightCoach(partId);
            mergePartFromServer(partId, res.part, { overwriteDraft: true });
            const draftEl = document.querySelector(
              `[data-field="part-draft"][data-part-id="${partId}"]`
            );
            if (draftEl) draftEl.value = res.part.draft_text || "";
            partDraftSelection.delete(partId);
            if (res.paragraph_rollup) {
              updateParagraphRollupInState(res.part.paragraph_id, res.paragraph_rollup);
            }
            patchPartSubviews(partId);
          }
          await loadPartRevisions(partId, true);
          showToast("Restored revision snapshot (prior draft backed up).", "success");
        } finally {
          btn.disabled = false;
        }
        return;
      }

      if (action === "adopt-part-example") {
        const partId = Number(btn.dataset.partId);
        btn.disabled = true;
        try {
          await flushPendingAutosaves();
          const res = await api.adoptPartExample(partId);
          if (!state.currentPaper || state.currentPaper.id !== paperId) return;
          if (res.part) {
            cancelInFlightCoach(partId);
            mergePartFromServer(partId, res.part, { overwriteDraft: true });
            const draftEl = document.querySelector(
              `[data-field="part-draft"][data-part-id="${partId}"]`
            );
            if (draftEl) draftEl.value = res.part.draft_text || "";
            partDraftSelection.delete(partId);
            if (res.paragraph_rollup) {
              updateParagraphRollupInState(res.part.paragraph_id, res.paragraph_rollup);
            }
            state.partRevisions.delete(partId);
            patchPartSubviews(partId);
            if (state.openRevisions.has(partId)) {
              await loadPartRevisions(partId, true);
            }
          }
          const snapNote = res.snapshot_revision ? " (prior draft snapshotted)" : "";
          showToast(`Adopted example into Part draft${snapNote}.`, "success");
        } finally {
          btn.disabled = false;
        }
        return;
      }

      if (action === "evaluate-paragraph-rollup") {
        const paragraphId = Number(btn.dataset.paragraphId);
        await runParagraphRollupEvaluation(paragraphId, btn);
        return;
      }

      if (action === "split-part") {
        const partId = Number(btn.dataset.partId);
        const found = findPartInPaper(state.currentPaper, partId);
        const draftEl = document.querySelector(
          `[data-field="part-draft"][data-part-id="${partId}"]`
        );
        const payload = {};
        if (found && draftEl) {
          const val = draftEl.value || "";
          const cursorPos =
            typeof draftEl.selectionStart === "number" ? draftEl.selectionStart : 0;
          if (
            cursorPos > 0 &&
            cursorPos < val.length &&
            val.slice(0, cursorPos).trim() &&
            val.slice(cursorPos).trim()
          ) {
            payload.split_at = cursorPos;
          }
        }
        btn.disabled = true;
        try {
          await flushPendingAutosaves();
          await api.splitPart(partId, payload);
          if (state.currentPaper?.id === paperId) {
            await callbacks.onReloadPaper(paperId);
            showToast("Split Part into two adjacent boxes (prior draft snapshotted).", "success");
          }
        } finally {
          btn.disabled = false;
        }
        return;
      }

      if (action === "merge-part") {
        const partId = Number(btn.dataset.partId);
        const direction = btn.dataset.direction;
        btn.disabled = true;
        try {
          await flushPendingAutosaves();
          const res = await api.mergePart(partId, { direction });
          if (state.currentPaper?.id === paperId) {
            const survivingId = res.part?.id ?? res.surviving_part_id;
            if (survivingId) {
              state.focusedPartId = survivingId;
            }
            await callbacks.onReloadPaper(paperId);
            const preservedBits = [];
            if (res.rebound_readings_count > 0) {
              preservedBits.push(`${res.rebound_readings_count} reading(s)`);
            }
            if (res.rebound_evaluations_count > 0) {
              preservedBits.push(`${res.rebound_evaluations_count} evaluation(s)`);
            }
            if (res.rebound_revisions_count > 0) {
              preservedBits.push(`${res.rebound_revisions_count} revision(s)`);
            }
            const reboundMsg =
              preservedBits.length > 0 ? ` (${preservedBits.join(", ")} preserved)` : "";
            showToast(`Merged adjacent Parts${reboundMsg}.`, "success");
          }
        } finally {
          if (document.contains(btn)) btn.disabled = false;
        }
        return;
      }

      if (action === "insert-bridge") {
        const partId = Number(btn.dataset.partId);
        const placement = btn.dataset.placement || "after";
        const providers = state.settings?.providers || {};
        const hasAnyKey = Object.values(providers).some((p) => p && p.has_key);
        btn.disabled = true;
        try {
          await flushPendingAutosaves();
          const res = await api.insertBridgePart(partId, {
            placement,
            use_ai: hasAnyKey,
          });
          if (state.currentPaper?.id === paperId) {
            if (res.part?.id) state.focusedPartId = res.part.id;
            await callbacks.onReloadPaper(paperId);
            const srcLabel = res.source === "ai" ? "AI bridge" : "bridge";
            showToast(`Inserted ${srcLabel} Part ${placement} box.`, "success");
          }
        } finally {
          btn.disabled = false;
        }
        return;
      }

      if (action === "toggle-example") {
        const partId = Number(btn.dataset.partId);
        togglePartExample(partId);
        return;
      }

      if (action === "toggle-history") {
        const partId = Number(btn.dataset.partId);
        await togglePartHistory(partId);
        return;
      }

      if (action === "refresh-part-history") {
        const partId = Number(btn.dataset.partId);
        state.openHistory.add(partId);
        await loadPartEvaluationHistory(partId, true);
        return;
      }

      if (action === "verify-part-quotes") {
        const partId = Number(btn.dataset.partId);
        await runPartQuoteVerification(partId);
        return;
      }

      if (action === "quote-badge-click") {
        const partId = Number(btn.dataset.partId);
        const idx = Number(btn.dataset.quoteIdx);
        const status = btn.dataset.quoteStatus || "unverified";
        if (status === "unverified") {
          await runPartQuoteVerification(partId);
          return;
        }
        const cur = state.partQuoteDetailOpen.get(partId);
        if (cur === idx) {
          state.partQuoteDetailOpen.delete(partId);
        } else {
          state.partQuoteDetailOpen.set(partId, idx);
        }
        patchPartSubviews(partId);
        return;
      }

      if (action === "close-quote-detail") {
        const partId = Number(btn.dataset.partId);
        state.partQuoteDetailOpen.delete(partId);
        patchPartSubviews(partId);
        return;
      }

      if (action === "open-quote-in-library") {
        const partId = Number(btn.dataset.partId);
        const idx = Number(btn.dataset.quoteIdx);
        const found = findPartInPaper(state.currentPaper, partId);
        if (!found) return;
        const items = getInlineQuoteBadgeItems(found.part);
        const item = items[idx];
        if (!item) return;
        callbacks.onOpenLibraryVerifyQuote(item.matched_doc_id || "", item.quote || "");
        return;
      }

      if (action === "suggest-part-readings") {
        const partId = Number(btn.dataset.partId);
        await runPartSuggestReadings(partId);
        return;
      }

      if (action === "close-suggest-drawer") {
        const partId = Number(btn.dataset.partId);
        const entry = state.partSuggestedReadings.get(partId);
        if (entry) {
          state.partSuggestedReadings.set(partId, { ...entry, open: false });
          patchPartSubviews(partId);
        }
        return;
      }

      if (action === "open-suggest-in-library") {
        const partId = Number(btn.dataset.partId);
        const entry = state.partSuggestedReadings.get(partId);
        callbacks.onOpenLibrarySuggestions(partId, entry?.data || null);
        return;
      }

      if (action === "attach-suggested-reading") {
        const partId = Number(btn.dataset.partId);
        const suggIdx = Number(btn.dataset.suggIdx);
        const scopeType = btn.dataset.scopeType || "part";
        const found = findPartInPaper(state.currentPaper, partId);
        const entry = state.partSuggestedReadings.get(partId);
        const sugg = entry?.data?.suggestions?.[suggIdx];
        if (!found || !sugg || !sugg.attach_payload) return;

        let scopeId = found.part.id;
        if (scopeType === "paragraph") scopeId = found.paragraph.id;
        else if (scopeType === "section") scopeId = found.section.id;
        else if (scopeType === "paper") scopeId = paperId;

        btn.disabled = true;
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
          if (state.currentPaper?.id === paperId) {
            await callbacks.onReloadPaper(paperId);
            showToast(`Attached suggested passage to ${scopeType}.`, "success");
          }
        } finally {
          if (document.contains(btn)) btn.disabled = false;
        }
        return;
      }

      if (action === "toggle-critique") {
        const partId = Number(btn.dataset.partId);
        const found = findPartInPaper(state.currentPaper, partId);
        if (!found) return;
        const currentlyOpen = isCritiqueOpen(found.part);
        const isRed = (found.part.accuracy_status || "ungraded") === "red";
        if (isRed) {
          if (currentlyOpen) {
            state.dismissedRedCritiques.add(partId);
            state.openCritiques.delete(partId);
          } else {
            state.dismissedRedCritiques.delete(partId);
            state.openCritiques.add(partId);
          }
        } else if (currentlyOpen) {
          state.openCritiques.delete(partId);
        } else {
          state.openCritiques.add(partId);
        }
        patchPartSubviews(partId);
        return;
      }

      if (action === "coach-now") {
        const partId = Number(btn.dataset.partId);
        await flushPendingAutosaves();
        const found = findPartInPaper(state.currentPaper, partId);
        if (found) await triggerPartCoach(partId, found.part.draft_text || "", { explicit: true });
        return;
      }

      if (action === "generate-part-example") {
        const partId = Number(btn.dataset.partId);
        btn.disabled = true;
        btn.textContent = "Generating…";
        try {
          await flushPendingAutosaves();
          if (!state.currentPaper || state.currentPaper.id !== paperId) return;
          const res = await api.generatePartExample(partId);
          if (!state.currentPaper || state.currentPaper.id !== paperId) return;
          mergePartFromServer(partId, res.part, { overwriteExample: true });
          patchPartSubviews(partId, { updateExampleValue: true });
          showToast("Generated Part example.", "success");
        } finally {
          if (document.contains(btn)) {
            btn.disabled = false;
            const latest = findPartInPaper(state.currentPaper, partId);
            const hasExample = Boolean((latest?.part?.example_text || "").trim());
            btn.textContent = hasExample ? "Regenerate Example" : "Generate Example";
          }
        }
        return;
      }

      if (action === "generate-section-examples" || action === "regenerate-section-examples") {
        const sectionId = Number(btn.dataset.sectionId);
        const onlyMissing = action === "generate-section-examples";
        if (
          !onlyMissing &&
          !window.confirm(
            "Regenerate coherent 1-3 sentence examples for ALL Parts in this section (overwriting existing examples)?"
          )
        ) {
          return;
        }
        btn.disabled = true;
        const origText = btn.textContent;
        btn.textContent = "Generating…";
        try {
          await flushPendingAutosaves();
          const res = await api.generateSectionExamples(sectionId, onlyMissing);
          if (state.currentPaper?.id === paperId) {
            await callbacks.onReloadPaper(paperId);
            const skipBit = res.skipped_count > 0 ? `, ${res.skipped_count} existing kept` : "";
            showToast(`Generated ${res.generated_count} coherent example(s) in section${skipBit}.`, "success");
          }
        } finally {
          btn.disabled = false;
          btn.textContent = origText;
        }
        return;
      }

      if (action === "generate-paper-examples" || action === "regenerate-paper-examples") {
        const onlyMissing = action === "generate-paper-examples";
        if (
          !onlyMissing &&
          !window.confirm(
            "Regenerate coherent 1-3 sentence examples for ALL Parts across this paper (overwriting existing examples)?"
          )
        ) {
          return;
        }
        btn.disabled = true;
        const origText = btn.textContent;
        btn.textContent = "Generating…";
        try {
          await flushPendingAutosaves();
          const res = await api.generatePaperExamples(paperId, onlyMissing);
          if (state.currentPaper?.id === paperId) {
            await callbacks.onReloadPaper(paperId);
            const skipBit = res.skipped_count > 0 ? `, ${res.skipped_count} existing kept` : "";
            showToast(`Generated ${res.generated_count} coherent example(s)${skipBit}.`, "success");
          }
        } finally {
          btn.disabled = false;
          btn.textContent = origText;
        }
        return;
      }

      if (action === "check-part-accuracy") {
        const partId = Number(btn.dataset.partId);
        const preCheck = findPartInPaper(state.currentPaper, partId);
        if (preCheck && !(preCheck.part.draft_text || "").trim()) {
          showToast("Write at least one sentence in this Part before grading accuracy.", "info");
          return;
        }
        btn.disabled = true;
        const origText = btn.textContent;
        btn.textContent = "Grading…";
        try {
          await flushPendingAutosaves();
          if (!state.currentPaper || state.currentPaper.id !== paperId) return;
          const found = findPartInPaper(state.currentPaper, partId);
          if (found && !(found.part.draft_text || "").trim()) {
            showToast("Write at least one sentence in this Part before grading accuracy.", "info");
            return;
          }
          const res = await api.checkPartAccuracy(partId, true);
          if (!state.currentPaper || state.currentPaper.id !== paperId) return;
          if (res.part) {
            mergePartFromServer(partId, res.part);
            state.dismissedRedCritiques.delete(partId);
            state.openCritiques.add(partId);
            state.partEvaluations.delete(partId);
            state.partRevisions.delete(partId);
            patchPartSubviews(partId);
            if (state.openHistory.has(partId)) {
              loadPartEvaluationHistory(partId, true);
            }
            if (state.openRevisions.has(partId)) {
              loadPartRevisions(partId, true);
            }
            showToast(
              `Accuracy graded: ${(res.part.accuracy_status || "").toUpperCase()}`,
              "success"
            );
          }
        } finally {
          if (document.contains(btn)) {
            btn.disabled = false;
            btn.textContent = origText;
          }
        }
        return;
      }

      if (action === "open-part-readings") {
        const partId = Number(btn.dataset.partId);
        callbacks.onOpenLibraryForScope({ scope_type: "part", scope_id: partId }, partId);
        return;
      }

      if (action === "attach-paper-reading") {
        callbacks.onOpenLibraryForScope({ scope_type: "paper", scope_id: paperId }, null);
        return;
      }

      if (action === "attach-section-reading") {
        const sectionId = Number(btn.dataset.sectionId);
        callbacks.onOpenLibraryForScope({ scope_type: "section", scope_id: sectionId }, null);
        return;
      }

      if (action === "attach-paragraph-reading") {
        const paragraphId = Number(btn.dataset.paragraphId);
        callbacks.onOpenLibraryForScope({ scope_type: "paragraph", scope_id: paragraphId }, null);
        return;
      }

      if (action === "load-part-evaluations") {
        const partId = Number(btn.dataset.partId);
        await togglePartHistory(partId);
        return;
      }

      // Hierarchy CRUD & Reordering (all guarded against double-click re-entrancy)
      const crudActions = new Set([
        "insert-section-below",
        "insert-paragraph-below",
        "add-section",
        "move-section",
        "delete-section",
        "add-paragraph",
        "move-paragraph",
        "delete-paragraph",
        "add-part",
        "insert-part-below",
        "move-part",
        "delete-part",
        "delete-paper",
      ]);

      if (crudActions.has(action)) {
        if (
          action === "delete-section" &&
          !window.confirm("Delete this Section and all of its Paragraphs and Parts?")
        ) {
          return;
        }
        if (
          action === "delete-paragraph" &&
          !window.confirm("Delete this Paragraph and all of its Parts?")
        ) {
          return;
        }
        if (action === "delete-part" && !window.confirm("Delete this Part?")) {
          return;
        }
        if (
          action === "delete-paper" &&
          !window.confirm(`Permanently delete "${state.currentPaper.title}"?`)
        ) {
          return;
        }

        btn.disabled = true;
        try {
          if (action === "delete-paper") {
            discardPendingAutosaves();
            clearAllCoachTimers();
            await api.deletePaper(paperId);
            await callbacks.onReloadPaperList(true);
            return;
          }

          if (action === "insert-section-below") {
            await flushPendingAutosaves();
            if (!state.currentPaper || state.currentPaper.id !== paperId) return;
            const pos = Number(btn.dataset.position);
            await api.createSection(paperId, {
              title: `${pos + 1}. New Section`,
              job: "",
              position: pos,
              init_children: true,
            });
            await callbacks.onReloadPaper(paperId);
            await callbacks.onReloadPaperList();
          } else if (action === "insert-paragraph-below") {
            await flushPendingAutosaves();
            if (!state.currentPaper || state.currentPaper.id !== paperId) return;
            await api.createParagraph(Number(btn.dataset.sectionId), {
              job: "",
              position: Number(btn.dataset.position),
              init_children: true,
            });
            await callbacks.onReloadPaper(paperId);
          } else if (action === "add-section") {
            await flushPendingAutosaves();
            if (!state.currentPaper || state.currentPaper.id !== paperId) return;
            const nextNum = (state.currentPaper.sections || []).length + 1;
            await api.createSection(paperId, {
              title: `${nextNum}. New Section`,
              job: "",
              init_children: true,
            });
            await callbacks.onReloadPaper(paperId);
            await callbacks.onReloadPaperList();
          } else if (action === "move-section") {
            await flushPendingAutosaves();
            if (!state.currentPaper || state.currentPaper.id !== paperId) return;
            await api.moveSection(Number(btn.dataset.sectionId), btn.dataset.direction);
            await callbacks.onReloadPaper(paperId);
          } else if (action === "delete-section") {
            await flushPendingAutosaves();
            if (!state.currentPaper || state.currentPaper.id !== paperId) return;
            await api.deleteSection(Number(btn.dataset.sectionId));
            await callbacks.onReloadPaper(paperId);
            await callbacks.onReloadPaperList();
          } else if (action === "add-paragraph") {
            await flushPendingAutosaves();
            if (!state.currentPaper || state.currentPaper.id !== paperId) return;
            await api.createParagraph(Number(btn.dataset.sectionId), {
              job: "",
              init_children: true,
            });
            await callbacks.onReloadPaper(paperId);
          } else if (action === "move-paragraph") {
            await flushPendingAutosaves();
            if (!state.currentPaper || state.currentPaper.id !== paperId) return;
            await api.moveParagraph(Number(btn.dataset.paragraphId), btn.dataset.direction);
            await callbacks.onReloadPaper(paperId);
          } else if (action === "delete-paragraph") {
            await flushPendingAutosaves();
            if (!state.currentPaper || state.currentPaper.id !== paperId) return;
            await api.deleteParagraph(Number(btn.dataset.paragraphId));
            await callbacks.onReloadPaper(paperId);
          } else if (action === "add-part") {
            await flushPendingAutosaves();
            if (!state.currentPaper || state.currentPaper.id !== paperId) return;
            await api.createPart(Number(btn.dataset.paragraphId), { job: "" });
            await callbacks.onReloadPaper(paperId);
          } else if (action === "insert-part-below") {
            await flushPendingAutosaves();
            if (!state.currentPaper || state.currentPaper.id !== paperId) return;
            await api.createPart(Number(btn.dataset.paragraphId), {
              job: "",
              position: Number(btn.dataset.position),
            });
            await callbacks.onReloadPaper(paperId);
          } else if (action === "move-part") {
            await flushPendingAutosaves();
            if (!state.currentPaper || state.currentPaper.id !== paperId) return;
            await api.movePart(Number(btn.dataset.partId), btn.dataset.direction);
            await callbacks.onReloadPaper(paperId);
          } else if (action === "delete-part") {
            await flushPendingAutosaves();
            if (!state.currentPaper || state.currentPaper.id !== paperId) return;
            const delPartId = Number(btn.dataset.partId);
            if (state.openMovePartId === delPartId) {
              state.openMovePartId = null;
            }
            // Preserve neighboring focus target if deleting the currently focused Part.
            if (state.focusedPartId === delPartId) {
              const ordered = getOrderedPartRefs(state.currentPaper);
              const delIdx = ordered.findIndex((r) => r.part.id === delPartId);
              const neighbor =
                delIdx >= 0 ? ordered[delIdx + 1] || ordered[delIdx - 1] || null : null;
              state.focusedPartId = neighbor ? neighbor.part.id : null;
            }
            await api.deletePart(delPartId);
            await callbacks.onReloadPaper(paperId);
          }
        } finally {
          if (document.contains(btn)) btn.disabled = false;
        }
        return;
      }
    } catch (err) {
      if (err.code === "missing_api_key") {
        const slot =
          action === "check-part-accuracy"
            ? "frontier"
            : action.includes("example")
            ? state.settings?.example_slot || "fast"
            : null;
        showToast(err.message || "Configure an API key to use this AI feature.", "error");
        callbacks.onOpenApiKeyPrompt({
          reason: "missing_api_key",
          slot,
          message: err.message || "",
        });
      } else {
        showToast(err.message, "error");
      }
    }
  };
  root.addEventListener("click", handleCommand);
  commands.addEventListener("click", handleCommand);
}
