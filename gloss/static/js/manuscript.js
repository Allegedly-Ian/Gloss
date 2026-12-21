/**
 * Right Companion Pane controller:
 * - Live Assembled Manuscript preview (Clean vs Annotated + PDF Library Footnotes,
 *   synchronized active-Part highlight & smooth scroll, click-to-focus reverse sync)
 * - Pinned PDF Library Reading workbench (reading switcher, escaped page-marked passages,
 *   selection-based & click-to-insert exact quotation + printed page locator)
 * - One-click Markdown / LaTeX / JSON export triggers.
 */

import { api } from "./api.js";
import {
  escapeHtml,
  extractDirectQuotes,
  findPartInPaper,
  flushPendingAutosaves,
  getOrderedPartRefs,
  listPaperScopes,
  setCompanionMode,
  setPinnedReadingId,
  showToast,
  state,
  syncPinnedReading,
} from "./state.js";
import {
  findSelectionLocator,
  mergePageLocators,
  parseReadingPassages,
  renderReadingPassagesHtml,
} from "./workbench_helpers.js";

let msCallbacks = {
  onFocusPart: () => {},
  onInsertQuote: () => {},
  onOpenLibrary: () => {},
  onCompanionModeChanged: () => {},
};

let lastReadingSelection = { paperId: null, readingId: null, text: "", locator: "" };
let lastCompanionPaperId = null;

function clearLastReadingSelection() {
  lastReadingSelection = { paperId: null, readingId: null, text: "", locator: "" };
}

function syncSelectionPaperScope(paper) {
  const nextPaperId = paper ? Number(paper.id) : null;
  if (nextPaperId !== lastCompanionPaperId) {
    clearLastReadingSelection();
    lastCompanionPaperId = nextPaperId;
  }
}

export function configureManuscriptCallbacks(cbs) {
  msCallbacks = { ...msCallbacks, ...cbs };
}

function resolveDisplayActivePart(paper) {
  if (!paper) return null;
  if (state.focusedPartId) {
    const found = findPartInPaper(paper, state.focusedPartId);
    if (found) return found;
  }
  const ordered = getOrderedPartRefs(paper);
  return ordered.length > 0 ? ordered[0] : null;
}

function resolveManuscriptActivePartId(paper, explicitPartId = state.focusedPartId) {
  if (!paper) return null;
  if (explicitPartId !== null && explicitPartId !== undefined) {
    const found = findPartInPaper(paper, Number(explicitPartId));
    if (found) return Number(found.part.id);
  }
  const fallbackId = resolveDisplayActivePart(paper)?.part?.id;
  return fallbackId !== null && fallbackId !== undefined ? Number(fallbackId) : null;
}

function describeReadingScope(paper, scopeType, scopeId) {
  const scopes = listPaperScopes(paper);
  const found = scopes.find(
    (s) => s.scope_type === scopeType && Number(s.scope_id) === Number(scopeId)
  );
  return found ? found.label.trim() : `${scopeType} #${scopeId}`;
}

export function updateCompanionActivePartBadge() {
  const activeRef = resolveDisplayActivePart(state.currentPaper);
  const badge = document.getElementById("companion-active-part-badge");
  if (badge) {
    badge.textContent = activeRef ? `Active: Part ${activeRef.code}` : "";
  }
  const targetBadge = document.querySelector("[data-pinned-target-label]");
  if (targetBadge) {
    targetBadge.textContent = activeRef
      ? `Insert into Part ${activeRef.code}`
      : "No Part selected";
  }
  const targetHint = activeRef ? ` into Part ${activeRef.code}` : "";
  document.querySelectorAll(".pinned-insert-block-btn").forEach((btn) => {
    const card = btn.closest?.("[data-passage-locator]");
    const loc = card?.dataset?.passageLocator ? card.dataset.passageLocator.trim() : "";
    const btnLoc = loc ? ` (${loc})` : "";
    btn.title = `Insert quotation${btnLoc}${targetHint}`;
  });
}

export function syncCompanionModeUi() {
  const mode = state.companionMode === "reading" ? "reading" : "manuscript";
  document.querySelectorAll("[data-companion-mode]").forEach((btn) => {
    const active = btn.dataset.companionMode === mode;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
  const msView = document.getElementById("companion-manuscript-view");
  const readView = document.getElementById("companion-reading-view");
  if (msView) msView.classList.toggle("hidden", mode !== "manuscript");
  if (readView) readView.classList.toggle("hidden", mode !== "reading");
  updateCompanionActivePartBadge();
}

/**
 * Highlight the active Part in the Live Manuscript preview and smoothly scroll
 * `#manuscript-pane` without stealing textarea focus or crashing on empty Parts.
 */
export function syncManuscriptActivePart(
  partId = state.focusedPartId,
  { scroll = true, behavior = "smooth" } = {}
) {
  updateCompanionActivePartBadge();
  const pane = document.getElementById("manuscript-pane");
  const root = document.getElementById("manuscript-preview-root");
  if (!pane || !root) return false;

  const effectivePartId = resolveManuscriptActivePartId(state.currentPaper, partId);

  if (
    state.viewMode === "split" &&
    state.companionMode === "manuscript" &&
    state.exportMode !== "annotated" &&
    !state.includePlaceholders
  ) {
    const existingAnchor = root.querySelector(".is-active-empty-anchor");
    const staleAnchor =
      existingAnchor &&
      (effectivePartId == null || Number(existingAnchor.dataset.msPartId) !== effectivePartId);
    const missingTarget =
      effectivePartId != null &&
      !root.querySelector(`[data-ms-part-id="${effectivePartId}"]`) &&
      Boolean(findPartInPaper(state.currentPaper, effectivePartId));
    if (staleAnchor || missingTarget) {
      renderManuscriptPreview({ syncScroll: false, activePartId: effectivePartId });
    }
  }

  root.querySelectorAll(".is-active-part").forEach((node) => {
    if (effectivePartId == null || Number(node.dataset.msPartId) !== effectivePartId) {
      node.classList.remove("is-active-part");
    }
  });

  if (effectivePartId === null || effectivePartId === undefined) return false;
  const target = root.querySelector(`[data-ms-part-id="${effectivePartId}"]`);
  if (!target) return false;
  target.classList.add("is-active-part");

  if (
    scroll &&
    state.viewMode === "split" &&
    state.companionMode === "manuscript" &&
    typeof pane.getBoundingClientRect === "function" &&
    typeof target.getBoundingClientRect === "function"
  ) {
    const paneRect = pane.getBoundingClientRect();
    const targetRect = target.getBoundingClientRect();
    if (paneRect.height > 0) {
      const marginTop = 72;
      const marginBottom = 80;
      const outAbove = targetRect.top < paneRect.top + marginTop;
      const outBelow = targetRect.bottom > paneRect.bottom - marginBottom;
      if (outAbove || outBelow) {
        const delta =
          targetRect.top -
          paneRect.top -
          Math.max(56, (paneRect.height - targetRect.height) / 2);
        const nextTop = Math.max(0, pane.scrollTop + delta);
        if (typeof pane.scrollTo === "function") {
          pane.scrollTo({ top: nextTop, behavior });
        } else {
          pane.scrollTop = nextTop;
        }
      }
    }
  }

  return true;
}

function formatLocator(raw) {
  const clean = String(raw || "").trim().replace(/\s+/g, " ");
  if (!clean) return "";
  const single = clean.match(/^(printed\s+)?(\d+)$/i);
  if (single) {
    return `${single[1] || ""}p. ${single[2]}`;
  }
  const bareRange = clean.match(/^(printed\s+)?(\d+)\s*[-\u2013\u2014]\s*(\d+)$/i);
  if (bareRange) {
    const prefix = bareRange[1] || "";
    if (bareRange[2] === bareRange[3]) {
      return `${prefix}p. ${bareRange[2]}`;
    }
    const rest = prefix ? clean.slice(prefix.length).trim() : clean;
    return `${prefix}pp. ${rest}`;
  }
  const dup = clean.match(/^(printed\s+)?pp?\.\s*(\d+)\s*[-\u2013\u2014]\s*(\d+)$/i);
  if (dup && dup[2] === dup[3]) {
    return `${dup[1] || ""}p. ${dup[2]}`;
  }
  return clean;
}

function createFootnoteCollector(paper) {
  const entries = [];
  const keyToNum = new Map();
  const docTitleById = new Map();
  const readingsByScope = new Map();

  for (const r of paper.readings || []) {
    const scopeKey = `${r.scope_type}:${r.scope_id}`;
    if (!readingsByScope.has(scopeKey)) readingsByScope.set(scopeKey, []);
    readingsByScope.get(scopeKey).push(r);
    const did = String(r.doc_id || "").trim();
    const title = String(r.doc_title || "").trim();
    if (did && title) docTitleById.set(did.toLowerCase(), title);
  }

  const normalizeKey = (src, loc) => {
    const s = String(src || "")
      .trim()
      .toLowerCase()
      .replace(/&/g, " and ")
      .replace(/[()[\],.:;]+/g, " ")
      .replace(/\s+/g, " ")
      .trim();
    const rawLoc = String(loc || "")
      .trim()
      .replace(/\s+/g, " ")
      .replace(/^printed\s+/i, "")
      .trim()
      .replace(/(\d)\s*[-\u2013\u2014]\s*(\d)/g, "$1-$2")
      .replace(/\bp\.(\d)/gi, "p. $1")
      .replace(/\bpp\.(\d)/gi, "pp. $1");
    const l = formatLocator(rawLoc)
      .toLowerCase()
      .replace(/^p\.\s*(\d+-\d+)$/, "pp. $1")
      .replace(/\s+/g, " ")
      .trim();
    return `${s}||${l}`;
  };

  const resolveSource = (source, docId = "") => {
    const cleanSrc = String(source || "").trim().replace(/\s+/g, " ");
    const cleanDid = String(docId || "").trim();
    if (cleanSrc && docTitleById.has(cleanSrc.toLowerCase())) {
      return docTitleById.get(cleanSrc.toLowerCase());
    }
    if (cleanSrc) return cleanSrc;
    if (cleanDid && docTitleById.has(cleanDid.toLowerCase())) {
      return docTitleById.get(cleanDid.toLowerCase());
    }
    return cleanDid || "PDF Library";
  };

  const formatEntryText = (source, locator, detail) => {
    const head = [source, locator].filter(Boolean).join(", ");
    return detail ? `${head} (${detail})` : head;
  };

  const register = ({ source, locator, detail = "", docId = "" }) => {
    const displaySource = resolveSource(source, docId);
    const displayLocator = formatLocator(locator);
    const cleanDetail = String(detail || "").trim().replace(/\s+/g, " ");
    if (!displaySource && !displayLocator) return null;
    const key = normalizeKey(displaySource, displayLocator);
    if (keyToNum.has(key)) {
      const existingNum = keyToNum.get(key);
      const entry = entries[existingNum - 1];
      if (!entry.detail && cleanDetail) {
        entry.detail = cleanDetail;
        entry.text = formatEntryText(entry.source, entry.locator, entry.detail);
      }
      return existingNum;
    }
    const num = entries.length + 1;
    entries.push({
      num,
      source: displaySource,
      locator: displayLocator,
      detail: cleanDetail,
      text: formatEntryText(displaySource, displayLocator, cleanDetail),
    });
    keyToNum.set(key, num);
    return num;
  };

  const registerReading = (r) => {
    const docId = String(r.doc_id || "").trim();
    const docTitle = String(r.doc_title || "").trim();
    const locator = String(r.locator || "").trim() || String(r.kind || "").trim();
    return register({ source: docTitle || docId, locator, docId });
  };

  const collectForPart = (pt) => {
    const nums = [];
    const add = (n) => {
      if (n !== null && !nums.includes(n)) nums.push(n);
    };
    const draftText = String(pt.draft_text || "");
    const presentQuotes = new Set(draftText.trim() ? extractDirectQuotes(draftText, 1) : []);
    for (const qv of pt.quote_verifications || []) {
      if (!qv || typeof qv !== "object") continue;
      const mt = String(qv.best_match || qv.match_type || "").toLowerCase();
      if (mt !== "exact" && mt !== "near") continue;
      const qNorm = String(qv.quote || "").trim().replace(/\s+/g, " ");
      if (!qNorm || !presentQuotes.has(qNorm)) continue;
      const src = qv.matched_doc_title || qv.doc_title || qv.matched_doc_id || qv.doc_id || "";
      const did = qv.matched_doc_id || qv.doc_id || "";
      const page = qv.page || qv.locator || "";
      const detail = mt === "exact" ? "verified exact quote" : "verified near-match quote";
      add(register({ source: src, locator: page, detail, docId: did }));
    }
    for (const cit of pt.accuracy_citations || []) {
      if (typeof cit === "string" && cit.trim()) {
        add(register({ source: "PDF Library", locator: cit.trim() }));
      } else if (cit && typeof cit === "object") {
        const src = cit.source || cit.doc_title || cit.doc_id || "";
        const loc = cit.locator || cit.page || "";
        const note = cit.note || "";
        if (src || loc) add(register({ source: src, locator: loc, detail: note }));
      }
    }
    for (const r of readingsByScope.get(`part:${pt.id}`) || []) {
      add(registerReading(r));
    }
    return nums;
  };

  const collectForScope = (scopeType, scopeId) => {
    const nums = [];
    for (const r of readingsByScope.get(`${scopeType}:${scopeId}`) || []) {
      const n = registerReading(r);
      if (n !== null && !nums.includes(n)) nums.push(n);
    }
    return nums;
  };

  const renderMarkers = (nums) =>
    (nums || [])
      .map(
        (n) =>
          `<sup class="ms-fn-ref" title="${escapeHtml(entries[n - 1]?.text || "")}">[${n}]</sup>`
      )
      .join("");

  return { entries, collectForPart, collectForScope, renderMarkers };
}

export function renderManuscriptPreview({ syncScroll = false, activePartId: overridePartId } = {}) {
  const root = document.getElementById("manuscript-preview-root");
  if (!root) return;

  const paper = state.currentPaper;
  syncSelectionPaperScope(paper);
  if (!paper) {
    root.innerHTML = `<p style="color: var(--ink-muted); text-align: center;">No paper loaded.</p>`;
    updateCompanionActivePartBadge();
    return;
  }

  const includePlaceholders = state.includePlaceholders;
  const annotated = state.exportMode === "annotated";
  const footnotes = state.includeFootnotes ? createFootnoteCollector(paper) : null;
  const activePartId = resolveManuscriptActivePartId(
    paper,
    overridePartId !== undefined ? overridePartId : state.focusedPartId
  );
  const html = [];

  html.push(`<h1 class="ms-title">${escapeHtml(paper.title || "Untitled Paper")}</h1>`);
  if ((paper.author || "").trim()) {
    html.push(`<p class="ms-author">${escapeHtml(paper.author.trim())}</p>`);
  }
  if ((paper.thesis || "").trim()) {
    html.push(
      `<div class="ms-thesis"><strong>Thesis:</strong> ${escapeHtml(paper.thesis.trim())}</div>`
    );
  }

  let anyContent = false;

  if (annotated) {
    const referencedNums = new Set();
    const recordMarkers = (nums) => {
      if (!footnotes || !nums || nums.length === 0) return "";
      nums.forEach((n) => referencedNums.add(n));
      return footnotes.renderMarkers(nums);
    };

    (paper.sections || []).forEach((sec, sIdx) => {
      anyContent = true;
      let secNums = footnotes ? footnotes.collectForScope("section", sec.id) : [];
      const secJob = (sec.job || "").trim();
      const secJobHtml = secJob
        ? `<div class="ms-annotated-job ms-annotated-sec-job"><strong>Section Job:</strong> ${escapeHtml(
            secJob
          )}${recordMarkers(secNums)}</div>`
        : "";
      if (secJob) secNums = [];

      const paraHtmls = [];
      (sec.paragraphs || []).forEach((para, pIdx) => {
        const paraNums = footnotes ? footnotes.collectForScope("paragraph", para.id) : [];
        let combinedParaNums = Array.from(new Set([...secNums, ...paraNums]));
        secNums = [];

        const paraJob = (para.job || "").trim();
        const paraJobHtml = paraJob
          ? `<div class="ms-annotated-job ms-annotated-para-job"><strong>Paragraph ${sIdx + 1}.${
              pIdx + 1
            } Job:</strong> ${escapeHtml(paraJob)}${recordMarkers(combinedParaNums)}</div>`
          : `<div class="ms-annotated-job ms-annotated-para-job"><strong>Paragraph ${sIdx + 1}.${
              pIdx + 1
            }</strong></div>`;
        if (paraJob) combinedParaNums = [];

        const partHtmls = [];
        (para.parts || []).forEach((pt, ptIdx) => {
          const code = `${sIdx + 1}.${pIdx + 1}.${ptIdx + 1}`;
          const st = pt.accuracy_status || "ungraded";
          const sentCnt = Number(pt.sentence_count || 0);
          const ptJob = (pt.job || "").trim();
          const draft = (pt.draft_text || "").trim().replace(/\s+/g, " ");
          const ptNums = footnotes
            ? Array.from(new Set([...footnotes.collectForPart(pt), ...combinedParaNums]))
            : [];
          combinedParaNums = [];
          const markers = recordMarkers(ptNums);

          let proseHtml = "";
          if (draft) {
            proseHtml = `<p class="ms-paragraph ms-annotated-prose">${escapeHtml(
              draft
            )}${markers}</p>`;
          } else if (includePlaceholders) {
            proseHtml = `<p class="ms-paragraph ms-annotated-prose"><span class="ms-part-span placeholder">[TODO: ${escapeHtml(
              ptJob || "Unwritten part"
            )}]</span>${markers}</p>`;
          } else {
            proseHtml = `<p class="ms-paragraph ms-annotated-prose ms-unwritten"><em>(Unwritten)</em>${markers}</p>`;
          }

          const accSummary = (pt.accuracy_summary || "").trim();
          const accHtml =
            st !== "ungraded" && accSummary
              ? `<div class="ms-annotated-accuracy ${escapeHtml(
                  st
                )}"><strong>Accuracy (${escapeHtml(st.toUpperCase())}):</strong> ${escapeHtml(
                  accSummary
                )}</div>`
              : "";

          const isActiveCls = activePartId === Number(pt.id) ? " is-active-part" : "";
          partHtmls.push(`
            <div class="ms-annotated-part${isActiveCls}" data-ms-part-id="${pt.id}" title="Click to focus Part ${code} in editor">
              <div class="ms-annotated-part-meta">
                <span class="ms-annotated-code">Part ${code}</span>
                <span class="ms-annotated-tag status-${escapeHtml(st)}">${escapeHtml(
            st
          )} &middot; ${sentCnt} sent.</span>
              </div>
              ${
                ptJob
                  ? `<div class="ms-annotated-part-job"><strong>Job:</strong> ${escapeHtml(
                      ptJob
                    )}</div>`
                  : ""
              }
              ${proseHtml}
              ${accHtml}
            </div>
          `);
        });

        if (footnotes && combinedParaNums.length > 0) {
          partHtmls.push(
            `<div class="ms-annotated-job ms-annotated-para-job"><strong>Scoped Readings:</strong> ${recordMarkers(
              combinedParaNums
            )}</div>`
          );
          combinedParaNums = [];
        }

        paraHtmls.push(`<div class="ms-annotated-para">${paraJobHtml}${partHtmls.join("")}</div>`);
      });

      const remSecHtml =
        footnotes && secNums.length > 0
          ? `<div class="ms-annotated-job ms-annotated-sec-job"><strong>Section Readings:</strong> ${recordMarkers(
              secNums
            )}</div>`
          : "";
      secNums = [];

      html.push(`
        <section class="ms-section ms-section-annotated">
          <h2 class="ms-section-title">${escapeHtml(sec.title || `Section ${sIdx + 1}`)}</h2>
          ${secJobHtml}
          ${remSecHtml}
          ${paraHtmls.join("")}
        </section>
      `);
    });

    if (footnotes) {
      const paperNums = footnotes.collectForScope("paper", paper.id);
      const unref = paperNums.filter((n) => !referencedNums.has(n));
      if (unref.length > 0) {
        anyContent = true;
        html.push(
          `<div class="ms-annotated-paper-readings"><strong>Paper Readings:</strong> ${footnotes.renderMarkers(
            unref
          )}</div>`
        );
      }
    }
  } else {
    let attachedPaperScope = false;

    const sections = paper.sections || [];
    for (let sIdx = 0; sIdx < sections.length; sIdx += 1) {
      const sec = sections[sIdx];
      let attachedSecScope = false;
      const paraBlocks = [];
      const paragraphs = sec.paragraphs || [];
      for (let pIdx = 0; pIdx < paragraphs.length; pIdx += 1) {
        const para = paragraphs[pIdx];
        const partSpans = [];
        const paraSeenNums = new Set();
        const parts = para.parts || [];
        for (let ptIdx = 0; ptIdx < parts.length; ptIdx += 1) {
          const pt = parts[ptIdx];
          const draft = (pt.draft_text || "").trim().replace(/\s+/g, " ");
          let inner = "";
          let cls = "ms-part-span";
          if (draft) {
            inner = escapeHtml(draft);
          } else if (includePlaceholders) {
            const job = (pt.job || "Unwritten part").trim().replace(/\s+/g, " ");
            inner = `[TODO: ${escapeHtml(job)}]`;
            cls = "ms-part-span placeholder";
          } else if (state.viewMode === "split" && activePartId === Number(pt.id)) {
            const code = `${sIdx + 1}.${pIdx + 1}.${ptIdx + 1}`;
            const job = (pt.job || "Unwritten part").trim().replace(/\s+/g, " ");
            inner = `[Writing Part ${code}: ${escapeHtml(job)}]`;
            cls = "ms-part-span placeholder is-active-empty-anchor";
          }
          if (inner) {
            let markers = "";
            if (footnotes) {
              const ptNums = footnotes.collectForPart(pt).filter((n) => !paraSeenNums.has(n));
              ptNums.forEach((n) => paraSeenNums.add(n));
              markers = footnotes.renderMarkers(ptNums);
            }
            const isActiveCls = activePartId === Number(pt.id) ? " is-active-part" : "";
            partSpans.push(
              `<span class="${cls}${isActiveCls}" data-ms-part-id="${pt.id}" title="Click to focus this Part in editor">${inner}${markers}</span>`
            );
          }
        }
        if (partSpans.length > 0) {
          let extraMarkers = "";
          if (footnotes) {
            const extraNums = [];
            const scopes = [["paragraph", para.id]];
            if (!attachedSecScope) scopes.push(["section", sec.id]);
            if (!attachedPaperScope) scopes.push(["paper", paper.id]);
            for (const [st, sid] of scopes) {
              for (const n of footnotes.collectForScope(st, sid)) {
                if (!paraSeenNums.has(n) && !extraNums.includes(n)) {
                  extraNums.push(n);
                  paraSeenNums.add(n);
                }
              }
            }
            extraMarkers = footnotes.renderMarkers(extraNums);
          }
          attachedSecScope = true;
          attachedPaperScope = true;
          paraBlocks.push(`<p class="ms-paragraph">${partSpans.join(" ")}${extraMarkers}</p>`);
        }
      }

      if (paraBlocks.length > 0 || includePlaceholders) {
        anyContent = true;
        let secRefHtml = "";
        if (footnotes && !attachedSecScope) {
          const secNums = footnotes.collectForScope("section", sec.id);
          if (secNums.length > 0) {
            secRefHtml = `<p class="ms-paragraph">References${footnotes.renderMarkers(secNums)}</p>`;
          }
        }
        html.push(
          `<section class="ms-section"><h2 class="ms-section-title">${escapeHtml(
            sec.title || "Untitled Section"
          )}</h2>${paraBlocks.join("")}${secRefHtml}</section>`
        );
      }
    }

    if (footnotes && !attachedPaperScope) {
      const paperNums = footnotes.collectForScope("paper", paper.id);
      if (paperNums.length > 0) {
        anyContent = true;
        html.push(`<p class="ms-paragraph">References${footnotes.renderMarkers(paperNums)}</p>`);
      }
    }
  }

  if (!anyContent) {
    html.push(
      `<p style="color: var(--ink-muted); font-style: italic; text-align: center; margin-top: 28px;">
        No drafted prose yet. Start writing inside any Part box or toggle <code>[TODO]</code> placeholders above.
      </p>`
    );
  }

  if (footnotes && footnotes.entries.length > 0) {
    html.push(`
      <aside class="ms-footnotes" aria-label="PDF Library footnotes">
        <h3 class="ms-footnotes-heading">PDF Library Footnotes</h3>
        <ol class="ms-footnotes-list">
          ${footnotes.entries
            .map((entry) => `<li value="${entry.num}">${escapeHtml(entry.text)}</li>`)
            .join("")}
        </ol>
      </aside>
    `);
  }

  root.innerHTML = html.join("");
  updateCompanionActivePartBadge();
  if (syncScroll) {
    syncManuscriptActivePart(activePartId, { scroll: true });
  }
}

export function renderPinnedReadingPane() {
  const root = document.getElementById("pinned-reading-root");
  if (!root) return;

  const paper = state.currentPaper;
  syncSelectionPaperScope(paper);
  if (!paper) {
    clearLastReadingSelection();
    root.innerHTML = `<div class="pinned-empty-state">No paper loaded.</div>`;
    return;
  }

  const readings = Array.isArray(paper.readings) ? paper.readings : [];
  const pinned = syncPinnedReading(paper);
  const activeRef = resolveDisplayActivePart(paper);
  const activeCode = activeRef ? activeRef.code : "";

  if (!pinned || readings.length === 0) {
    clearLastReadingSelection();
    root.innerHTML = `
      <div class="pinned-reading-empty-card">
        <h3 class="pinned-empty-title">No Attached Readings Yet</h3>
        <p class="pinned-empty-copy">
          Attach page ranges, concordances, or search excerpts from your PDF Library to read them side-by-side here and insert exact quotations with printed page locators straight into your active Part box.
        </p>
        <button class="btn btn-primary" type="button" data-workbench-action="open-library">
          Open Readings &amp; PDF Library
        </button>
      </div>
    `;
    return;
  }

  if (
    !String(pinned.content_text || "").trim() ||
    (lastReadingSelection.readingId !== null &&
      Number(lastReadingSelection.readingId) !== Number(pinned.id))
  ) {
    clearLastReadingSelection();
  }

  const optionsHtml = readings
    .map((r) => {
      const selected = Number(r.id) === Number(pinned.id) ? "selected" : "";
      const title = r.doc_title || r.doc_id || `Reading #${r.id}`;
      const loc = r.locator ? ` (${r.locator})` : "";
      return `<option value="${r.id}" ${selected}>${escapeHtml(`${title}${loc}`)}</option>`;
    })
    .join("");

  const scopeLabel = describeReadingScope(paper, pinned.scope_type, pinned.scope_id);
  const passagesHtml = renderReadingPassagesHtml(pinned, { activePartCode: activeCode });

  root.innerHTML = `
    <div class="pinned-reading-toolbar">
      <div class="pinned-reading-picker-row">
        <label for="pinned-reading-select" class="sr-only">Pinned Reading</label>
        <select id="pinned-reading-select" class="form-select pinned-reading-select" aria-label="Select pinned reading">
          ${optionsHtml}
        </select>
        <button
          id="insert-selected-quote-btn"
          class="btn btn-primary"
          type="button"
          data-workbench-action="insert-selected-quote"
          title="Highlight exact text below and click to insert quotation + printed page locator at the active Part cursor"
        >Insert Selected Quote</button>
        <button
          class="btn btn-light"
          type="button"
          data-workbench-action="open-library"
          title="Open Readings &amp; PDF Library drawer"
        >Library</button>
      </div>
      <div class="pinned-reading-meta-row">
        <div class="pinned-reading-source-meta">
          <strong>${escapeHtml(pinned.doc_title || pinned.doc_id || "Reading")}</strong>
          ${pinned.doc_id ? `<code>${escapeHtml(pinned.doc_id)}</code>` : ""}
          ${pinned.locator ? `<span>&middot; ${escapeHtml(pinned.locator)}</span>` : ""}
          <span>&middot; ${escapeHtml(scopeLabel)}</span>
        </div>
        <span class="pinned-target-pill" data-pinned-target-label>${escapeHtml(
          activeCode ? `Insert into Part ${activeCode}` : "No Part selected"
        )}</span>
      </div>
      <div class="pinned-reading-hint">
        Highlight any exact phrase below and click <strong>Insert Selected Quote</strong>, or click <strong>Insert Quote</strong> on any page-marked block.
      </div>
    </div>
    <div class="pinned-passages-list" id="pinned-passages-list">
      ${passagesHtml}
    </div>
  `;
}

export function renderCompanionPane({ syncScroll = false } = {}) {
  syncSelectionPaperScope(state.currentPaper);
  syncCompanionModeUi();
  renderManuscriptPreview({
    syncScroll: syncScroll && state.companionMode === "manuscript",
  });
  if (state.companionMode === "reading") {
    renderPinnedReadingPane();
  }
}

function findPassageLocatorForNode(node) {
  if (!node) return "";
  const el = node.nodeType === 1 ? node : node.parentElement;
  const card = el?.closest?.("[data-passage-locator]");
  return card?.dataset?.passageLocator ? card.dataset.passageLocator.trim() : "";
}

function isNodeInPassageText(node) {
  if (!node) return false;
  const el = node.nodeType === 1 ? node : node.parentElement;
  return Boolean(el?.closest?.("[data-passage-text]"));
}

function captureCurrentReadingSelection(pinnedRoot, pinnedReading) {
  if (!pinnedRoot || !pinnedReading || typeof window === "undefined") return null;
  const passagesList = pinnedRoot.querySelector("#pinned-passages-list");
  if (!passagesList) return null;
  const sel = window.getSelection?.();
  if (!sel || sel.isCollapsed) return null;
  const anchorNode = sel.anchorNode;
  const focusNode = sel.focusNode;
  if (!anchorNode || !focusNode) return null;
  if (!passagesList.contains(anchorNode) || !passagesList.contains(focusNode)) {
    return null;
  }

  const range =
    sel.rangeCount > 0 && typeof sel.getRangeAt === "function" ? sel.getRangeAt(0) : null;
  const endpointsInPassageText =
    isNodeInPassageText(anchorNode) || isNodeInPassageText(focusNode);
  const rangeIntersectsPassageText =
    !endpointsInPassageText &&
    range &&
    typeof range.intersectsNode === "function" &&
    Array.from(passagesList.querySelectorAll("[data-passage-text]")).some((el) =>
      range.intersectsNode(el)
    );
  if (!endpointsInPassageText && !rangeIntersectsPassageText) {
    return null;
  }

  let raw = "";
  const selectedCardLocators = [];
  if (range && typeof range.cloneContents === "function") {
    const frag = range.cloneContents();
    if (frag && typeof frag.querySelectorAll === "function") {
      frag
        .querySelectorAll(".pinned-passage-head, .pinned-reading-toolbar, button")
        .forEach((el) => el.remove());
      frag.querySelectorAll("[data-passage-locator]").forEach((card) => {
        const textEl = card.querySelector("[data-passage-text]");
        const cardText = String((textEl || card).textContent || "")
          .replace(/\s+/g, " ")
          .trim();
        const loc = card.dataset?.passageLocator ? card.dataset.passageLocator.trim() : "";
        if (cardText && loc) {
          selectedCardLocators.push(loc);
        }
      });
      const passageNodes = Array.from(frag.querySelectorAll("[data-passage-text]"));
      if (passageNodes.length > 0) {
        raw = passageNodes
          .map((el) => String(el.textContent || "").replace(/\s+/g, " ").trim())
          .filter(Boolean)
          .join(" ");
      } else {
        raw = String(frag.textContent || "").replace(/\s+/g, " ").trim();
      }
    } else if (frag && typeof frag.textContent === "string") {
      raw = frag.textContent.replace(/\s+/g, " ").trim();
    }
  } else {
    raw = String(sel.toString() || "").replace(/\s+/g, " ").trim();
  }
  if (!raw) return null;

  let anchorLoc = findPassageLocatorForNode(anchorNode);
  let focusLoc = findPassageLocatorForNode(focusNode);
  if (selectedCardLocators.length > 0) {
    anchorLoc = selectedCardLocators[0];
    focusLoc = selectedCardLocators[selectedCardLocators.length - 1];
  }
  let locator = mergePageLocators(anchorLoc, focusLoc);
  if (!locator) {
    const passages = parseReadingPassages(
      pinnedReading.content_text || "",
      pinnedReading.locator || ""
    );
    locator = findSelectionLocator(raw, passages, pinnedReading.locator || "");
  }
  const paperId = state.currentPaper ? Number(state.currentPaper.id) : null;
  return { paperId, readingId: pinnedReading.id, text: raw, locator };
}

export function attachManuscriptEvents() {
  const pane = document.getElementById("manuscript-pane");
  if (!pane) return;

  pane.addEventListener("click", (ev) => {
    const modeBtn = ev.target.closest("[data-companion-mode]");
    if (modeBtn) {
      const nextMode = setCompanionMode(modeBtn.dataset.companionMode);
      msCallbacks.onCompanionModeChanged(nextMode);
      renderCompanionPane({ syncScroll: nextMode === "manuscript" });
      return;
    }

    const msPartEl = ev.target.closest("#manuscript-preview-root [data-ms-part-id]");
    if (msPartEl) {
      const sel = window.getSelection?.();
      if (sel && !sel.isCollapsed) return;
      const partId = Number(msPartEl.dataset.msPartId);
      if (partId) {
        msCallbacks.onFocusPart(partId);
      }
    }
  });

  const pinnedRoot = document.getElementById("pinned-reading-root");
  if (pinnedRoot) {
    const recordSel = () => {
      const pinned = syncPinnedReading(state.currentPaper);
      if (!pinned || !String(pinned.content_text || "").trim()) {
        clearLastReadingSelection();
        return;
      }
      const captured = captureCurrentReadingSelection(pinnedRoot, pinned);
      if (captured) {
        lastReadingSelection = captured;
      }
    };

    pinnedRoot.addEventListener("mouseup", recordSel);
    pinnedRoot.addEventListener("keyup", recordSel);

    // Keep reading text selection & active Part textarea caret alive on insert-button mousedown.
    pinnedRoot.addEventListener("mousedown", (ev) => {
      const selBtn = ev.target.closest('[data-workbench-action="insert-selected-quote"]');
      if (selBtn) {
        recordSel();
        ev.preventDefault();
        return;
      }
      const blockBtn = ev.target.closest('[data-workbench-action="insert-passage-quote"]');
      if (blockBtn) {
        ev.preventDefault();
      }
    });

    pinnedRoot.addEventListener("change", (ev) => {
      if (ev.target.id === "pinned-reading-select") {
        setPinnedReadingId(Number(ev.target.value));
        clearLastReadingSelection();
        renderPinnedReadingPane();
      }
    });

    pinnedRoot.addEventListener("click", (ev) => {
      const actBtn = ev.target.closest("[data-workbench-action]");
      if (!actBtn) return;
      const action = actBtn.dataset.workbenchAction;

      if (action === "open-library") {
        msCallbacks.onOpenLibrary();
        return;
      }

      const pinned = syncPinnedReading(state.currentPaper);
      if (!pinned) {
        clearLastReadingSelection();
        showToast("Attach and pin a reading extract first.", "info");
        return;
      }

      if (action === "insert-passage-quote") {
        const idx = Number(actBtn.dataset.passageIndex);
        const passages = parseReadingPassages(pinned.content_text || "", pinned.locator || "");
        const block = passages[idx];
        if (!block || !block.text) {
          showToast("Passage block is empty.", "info");
          return;
        }
        msCallbacks.onInsertQuote(block.text, {
          source: pinned.doc_title || pinned.doc_id || "",
          docTitle: pinned.doc_title || "",
          docId: pinned.doc_id || "",
          locator: block.locator || pinned.locator || "",
        });
        return;
      }

      if (action === "insert-selected-quote") {
        const live = captureCurrentReadingSelection(pinnedRoot, pinned);
        const curPaperId = state.currentPaper ? Number(state.currentPaper.id) : null;
        const chosen =
          live ||
          (lastReadingSelection.paperId === curPaperId &&
          lastReadingSelection.readingId === pinned.id &&
          lastReadingSelection.text
            ? lastReadingSelection
            : null);
        if (!chosen || !chosen.text) {
          showToast(
            "Highlight a phrase in the pinned reading first, or click Insert Quote on a passage block.",
            "info"
          );
          return;
        }
        clearLastReadingSelection();
        msCallbacks.onInsertQuote(chosen.text, {
          source: pinned.doc_title || pinned.doc_id || "",
          docTitle: pinned.doc_title || "",
          docId: pinned.doc_id || "",
          locator: chosen.locator || pinned.locator || "",
        });
      }
    });
  }
}

export async function triggerDownloadExport(format) {
  await flushPendingAutosaves();
  const paper = state.currentPaper;
  if (!paper) return;
  const url = api.downloadExportUrl(paper.id, format, {
    includePlaceholders: state.includePlaceholders,
    mode: state.exportMode,
    includeFootnotes: state.includeFootnotes,
  });
  const link = document.createElement("a");
  link.href = url;
  link.rel = "noopener";
  document.body.appendChild(link);
  link.click();
  link.remove();
}
