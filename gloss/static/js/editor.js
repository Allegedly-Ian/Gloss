/**
 * 3-Tier Outline Box Editor (Sections -> Paragraphs -> Atomic 1–3 Sentence Parts),
 * live Navigator Rail, real-time fast sentence/clause coaching, and Accuracy critique drawers.
 */

import { api } from "./api.js";
import { renderManuscriptPreview } from "./manuscript.js";
import {
  countAcademicSentences,
  formatSentenceMeter,
  isBoundaryTrigger,
} from "./sentences.js";
import {
  clearAllCoachTimers,
  computeParagraphJobRollup,
  discardPendingAutosaves,
  escapeHtml,
  findPartInPaper,
  flushPendingAutosaves,
  nextCoachSeqForPart,
  recomputePaperTallies,
  replacePartInState,
  scheduleAutosave,
  showToast,
  state,
  updateParagraphRollupInState,
} from "./state.js";

const COACH_DEBOUNCE_MS = 650;

let callbacks = {
  onReloadPaper: async () => {},
  onReloadPaperList: async () => {},
  onOpenLibraryForScope: () => {},
  onOpenSettings: () => {},
  onOpenParseOutline: () => {},
};

export function configureEditorCallbacks(cbs) {
  callbacks = { ...callbacks, ...cbs };
}

export function renderStatusStrip() {
  const strip = document.getElementById("paper-stats-strip");
  const badge = document.getElementById("readings-count-badge");
  const paper = state.currentPaper;
  if (!strip) return;
  if (!paper) {
    strip.textContent = "No paper selected.";
    if (badge) badge.textContent = "0";
    return;
  }
  const secCount = (paper.sections || []).length;
  const paraCount = (paper.sections || []).reduce(
    (acc, s) => acc + (s.paragraphs || []).length,
    0
  );
  const counts = paper.accuracy_counts || { green: 0, yellow: 0, red: 0, ungraded: 0 };
  if (badge) badge.textContent = String((paper.readings || []).length);

  strip.innerHTML = `
    <span class="stat-chip">${secCount} Sections &middot; ${paraCount} Paragraphs &middot; ${
    paper.drafted_part_count || 0
  }/${paper.part_count || 0} Parts drafted</span>
    <span class="status-sep">|</span>
    <span class="stat-chip"><span class="grade-dot green"></span>${counts.green || 0} Green</span>
    <span class="stat-chip"><span class="grade-dot yellow"></span>${counts.yellow || 0} Yellow</span>
    <span class="stat-chip"><span class="grade-dot red"></span>${counts.red || 0} Red</span>
    <span class="stat-chip"><span class="grade-dot ungraded"></span>${
      counts.ungraded || 0
    } Ungraded</span>
  `;
}

export function renderNavigatorRail() {
  const nav = document.getElementById("navigator-tree");
  if (!nav) return;
  const paper = state.currentPaper;
  if (!paper) {
    nav.innerHTML = "";
    return;
  }

  const html = [];
  (paper.sections || []).forEach((sec, sIdx) => {
    html.push(`<div class="nav-sec-block">`);
    html.push(
      `<button class="nav-sec-btn" type="button" data-scroll-section="${sec.id}">${escapeHtml(
        sec.title || `Section ${sIdx + 1}`
      )}</button>`
    );
    (sec.paragraphs || []).forEach((para, pIdx) => {
      html.push(`<div class="nav-para-group">`);
      html.push(
        `<div class="nav-para-label">&para; ${sIdx + 1}.${pIdx + 1} ${escapeHtml(
          (para.job || "").slice(0, 32)
        )}</div>`
      );
      (para.parts || []).forEach((pt, ptIdx) => {
        const st = pt.accuracy_status || "ungraded";
        const code = `${sIdx + 1}.${pIdx + 1}.${ptIdx + 1}`;
        const label = (pt.job || pt.draft_text || "Part").trim();
        html.push(`
          <button class="nav-part-btn" type="button" data-scroll-part="${pt.id}">
            <span class="grade-dot ${escapeHtml(st)}" data-nav-dot="${pt.id}"></span>
            <span class="nav-part-code">${code}</span>
            <span class="nav-part-job">${escapeHtml(label)}</span>
          </button>
        `);
      });
      html.push(`</div>`);
    });
    html.push(`</div>`);
  });

  nav.innerHTML = html.join("");
}

function renderAccuracyPillInner(part) {
  const st = part.accuracy_status || "ungraded";
  const labels = {
    ungraded: "Ungraded",
    green: "Green · Accurate",
    yellow: "Yellow · Caution",
    red: "Red · Issue",
  };
  const staleHtml =
    part.accuracy_stale && st !== "ungraded"
      ? `<span class="stale-tag">(edited)</span>`
      : "";
  return `<span class="grade-dot ${escapeHtml(st)}"></span><span>${
    labels[st] || "Ungraded"
  }</span>${staleHtml}`;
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

  return `
    <div class="rollup-header">
      <div class="rollup-title">
        <span class="rollup-label">Paragraph Job Fulfillment</span>
        <span class="rollup-badge ${escapeHtml(status)}">${
    badgeLabels[status] || escapeHtml(status)
  }</span>
      </div>
      <div class="rollup-meta">
        <span>${satisfied}/${total} satisfied &middot; ${drafted}/${total} drafted</span>
        ${overHtml}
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
          <button class="btn btn-ghost" type="button" data-action="open-settings">Configure Fast Coach Key</button>
        </div>
        <div class="coach-note">Add an API key for your Fast Real-Time Coach slot in Settings to get live sentence-by-sentence job guidance.</div>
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
        <span class="coach-state-badge ${escapeHtml(jobState)}">${
    stateLabels[jobState] || escapeHtml(jobState)
  }</span>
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
              const match = qv.best_match || qv.match_type || "not_found";
              const docLabel = qv.matched_doc_title || qv.doc_title || qv.matched_doc_id || "";
              const pageStr = qv.page ? ` (p. ${qv.page})` : "";
              return `<div class="quote-check-item">
                <span class="quote-badge ${escapeHtml(match)}">${escapeHtml(
                match.replace("_", " ")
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
        part.accuracy_stale ? " &middot; Draft/readings edited since this grade" : ""
      }</span>
        <button class="btn btn-ghost" type="button" data-action="load-part-evaluations" data-part-id="${
          part.id
        }" style="font-size: 11px;">History</button>
      </div>
      <div data-eval-history="${part.id}"></div>`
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

function isCritiqueOpen(part) {
  const st = part.accuracy_status || "ungraded";
  if (st === "red") {
    return !state.dismissedRedCritiques.has(part.id);
  }
  return state.openCritiques.has(part.id);
}

function mergePartFromServer(partId, serverPart, { overwriteExample = false } = {}) {
  if (!serverPart) return;
  const liveFound = findPartInPaper(state.currentPaper, partId);
  if (!liveFound) {
    replacePartInState(serverPart);
    return;
  }
  const live = liveFound.part;
  const latestJob = live.job;
  const latestExample = overwriteExample ? serverPart.example_text : live.example_text;
  const latestDraft = live.draft_text;
  const latestSentCount = countAcademicSentences(latestDraft);

  const merged = {
    ...serverPart,
    job: latestJob,
    example_text: latestExample,
    draft_text: latestDraft,
    sentence_count: latestSentCount,
  };

  if (!latestDraft.trim()) {
    merged.accuracy_status = "ungraded";
    merged.accuracy_stale = false;
    if ((serverPart.draft_text || "").trim()) {
      merged.coach_feedback = null;
    }
  } else {
    if (
      (latestDraft !== serverPart.draft_text || latestJob !== serverPart.job) &&
      merged.accuracy_status !== "ungraded"
    ) {
      merged.accuracy_stale = true;
    }
    if ((live.coach_seq || 0) > (serverPart.coach_seq || 0)) {
      merged.coach_seq = live.coach_seq;
      merged.coach_feedback = live.coach_feedback;
    }
  }

  replacePartInState(merged);
}

function renderPartCardHtml(part, code, partIndex = 0, totalPartsInPara = 1) {
  const sentCount =
    typeof part.sentence_count === "number"
      ? part.sentence_count
      : countAcademicSentences(part.draft_text || "");
  const meter = formatSentenceMeter(sentCount);
  const st = part.accuracy_status || "ungraded";
  const exampleExpanded = state.openExamples.has(part.id);
  const critiqueExpanded = isCritiqueOpen(part);
  const hasExample = Boolean((part.example_text || "").trim());
  const canMergePrev = partIndex > 0;
  const canMergeNext = partIndex < totalPartsInPara - 1;

  return `
    <div class="part-card status-${escapeHtml(st)}" id="part-card-${part.id}" data-part-id="${
    part.id
  }">
      <div class="part-top-bar">
        <div class="part-top-left">
          <span class="tier-badge tier-part">Part ${code}</span>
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
        </div>

        <div class="part-top-right">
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
      </div>

      <div class="job-row">
        <span class="job-tag">Part Job</span>
        <textarea
          class="job-input"
          rows="2"
          data-field="part-job"
          data-part-id="${part.id}"
          placeholder="State the explicit 1–3 sentence job necessary for this paragraph to accomplish its job..."
        >${escapeHtml(part.job || "")}</textarea>
      </div>

      <div class="part-example-wrap">
        <div class="example-toggle-bar">
          <button class="example-toggle-btn" type="button" data-action="toggle-example" data-part-id="${
            part.id
          }" aria-expanded="${exampleExpanded ? "true" : "false"}">
            <span data-example-chevron="${part.id}">${exampleExpanded ? "&#9662;" : "&#9656;"}</span>
            <span data-example-label="${part.id}">Example: what this might sound like${
              hasExample ? "" : " (none yet)"
            }</span>
          </button>
          <button class="btn btn-ghost" type="button" data-action="generate-part-example" data-part-id="${
            part.id
          }" data-example-gen-btn="${part.id}">
            ${hasExample ? "Regenerate Example" : "Generate Example"}
          </button>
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
        data-field="part-draft"
        data-part-id="${part.id}"
        placeholder="Write 1 to 3 academic sentences fulfilling this Part's job..."
      >${escapeHtml(part.draft_text || "")}</textarea>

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
    </div>
  `;
}

export function renderOutlineEditor() {
  const root = document.getElementById("outline-editor-root");
  if (!root) return;
  const paper = state.currentPaper;
  if (!paper) {
    root.innerHTML = `<div class="paper-header-card"><p>Create or import a paper to begin.</p></div>`;
    renderStatusStrip();
    renderNavigatorRail();
    renderManuscriptPreview();
    return;
  }

  const html = [];

  // Paper Header Card
  html.push(`
    <section class="paper-header-card">
      <div class="paper-meta-top">
        <input
          type="text"
          class="paper-title-input"
          data-field="paper-title"
          value="${escapeHtml(paper.title || "")}"
          placeholder="Paper Title"
          aria-label="Paper title"
        />
        <button class="btn btn-danger-ghost" type="button" data-action="delete-paper" title="Delete this paper">
          Delete Paper
        </button>
      </div>
      <div class="paper-author-row">
        <span class="field-inline-label">Author</span>
        <input
          type="text"
          class="paper-author-input"
          data-field="paper-author"
          value="${escapeHtml(paper.author || "")}"
          placeholder="Author name"
        />
      </div>
      <div class="thesis-box">
        <span class="field-inline-label">Central Thesis &amp; Dialectical Aim</span>
        <textarea
          class="thesis-textarea"
          data-field="paper-thesis"
          rows="2"
          placeholder="State the paper's overarching philosophical thesis..."
        >${escapeHtml(paper.thesis || "")}</textarea>
      </div>
      <div class="paper-actions-bar">
        <div style="display: flex; gap: 8px; flex-wrap: wrap;">
          <button class="btn btn-light" type="button" data-action="add-section">+ Add Section</button>
          <button class="btn btn-light" type="button" data-action="open-parse-outline">
            Parse Raw Notes
          </button>
          <button class="btn btn-light" type="button" data-action="generate-paper-examples">
            Generate Missing Examples
          </button>
          <button class="btn btn-light" type="button" data-action="attach-paper-reading">
            Attach Paper Reading
          </button>
        </div>
        <div style="font-size: 12px; color: var(--ink-muted);">
          Each Part targets <strong>1&ndash;3 sentences</strong> accomplishing its explicit job.
        </div>
      </div>
    </section>
  `);

  // Sections -> Paragraphs -> Parts
  (paper.sections || []).forEach((sec, sIdx) => {
    html.push(`
      <section class="section-card" id="section-card-${sec.id}" data-section-id="${sec.id}">
        <div class="section-header">
          <span class="tier-badge tier-section">Section ${sIdx + 1}</span>
          <input
            type="text"
            class="section-title-input"
            data-field="section-title"
            data-section-id="${sec.id}"
            value="${escapeHtml(sec.title || "")}"
            placeholder="Section Title (e.g. 1. The Hole Argument and Substantivalism)"
          />
          <div style="display: flex; align-items: center; gap: 4px; flex-wrap: wrap;">
            <button class="btn btn-ghost" type="button" data-action="attach-section-reading" data-section-id="${
              sec.id
            }">Readings</button>
            <button class="btn btn-ghost" type="button" data-action="generate-section-examples" data-section-id="${
              sec.id
            }" title="Generate missing Part examples in this Section">Gen Examples</button>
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
        </div>

        <div class="job-row">
          <span class="job-tag">Section Job</span>
          <textarea
            class="job-input"
            rows="2"
            data-field="section-job"
            data-section-id="${sec.id}"
            placeholder="Explicitly state the dialectical/argumentative job of this section..."
          >${escapeHtml(sec.job || "")}</textarea>
        </div>
    `);

    (sec.paragraphs || []).forEach((para, pIdx) => {
      html.push(`
        <div class="paragraph-card" id="paragraph-card-${para.id}" data-paragraph-id="${para.id}">
          <div class="paragraph-header">
            <span class="tier-badge tier-paragraph">Paragraph ${sIdx + 1}.${pIdx + 1}</span>
            <div style="display: flex; align-items: center; gap: 4px;">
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
          </div>

          <div class="job-row">
            <span class="job-tag">Paragraph Job</span>
            <textarea
              class="job-input"
              rows="2"
              data-field="paragraph-job"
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

      html.push(`</div>`);
    });

    html.push(`
        <div style="margin-top: 6px;">
          <button class="btn btn-light" type="button" data-action="add-paragraph" data-section-id="${sec.id}">
            + Add Paragraph to Section ${sIdx + 1}
          </button>
        </div>
      </section>
    `);
  });

  html.push(`
    <div style="text-align: center; margin-top: 16px;">
      <button class="btn btn-primary" type="button" data-action="add-section">+ Append New Section</button>
    </div>
  `);

  root.innerHTML = html.join("");
  renderStatusStrip();
  renderNavigatorRail();
  renderManuscriptPreview();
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
    card.className = `part-card status-${st}`;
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
  const exChevron = document.querySelector(`[data-example-chevron="${partId}"]`);
  if (exChevron) exChevron.innerHTML = exampleOpen ? "&#9662;" : "&#9656;";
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

  const navDot = document.querySelector(`[data-nav-dot="${partId}"]`);
  if (navDot) {
    navDot.className = `grade-dot ${st}`;
  }

  renderStatusStrip();
  renderManuscriptPreview();
}

export async function triggerPartCoach(partId, draftText) {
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
  const seq = nextCoachSeqForPart(partId, found.part.coach_seq || 0);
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

  try {
    const res = await api.streamCoachPart(
      partId,
      { draft_text: draftText, seq },
      {
        signal: controller.signal,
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
    } else {
      showToast(`Coach error: ${err.message}`, "error");
    }
  } finally {
    if ((state.partCoachSeq.get(partId) || 0) === seq) {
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

export function attachEditorEvents() {
  const root = document.getElementById("outline-editor-root");
  const nav = document.getElementById("navigator-tree");

  if (nav) {
    nav.addEventListener("click", (ev) => {
      const secBtn = ev.target.closest("[data-scroll-section]");
      if (secBtn) {
        const el = document.getElementById(`section-card-${secBtn.dataset.scrollSection}`);
        if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
        return;
      }
      const partBtn = ev.target.closest("[data-scroll-part]");
      if (partBtn) {
        const el = document.getElementById(`part-card-${partBtn.dataset.scrollPart}`);
        if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    });
  }

  if (!root) return;

  // Input listeners (delegated; never replaces active input element)
  root.addEventListener("input", (ev) => {
    const target = ev.target;
    const field = target.dataset.field;
    const paper = state.currentPaper;
    if (!field || !paper) return;

    if (field === "paper-title") {
      paper.title = target.value;
      renderManuscriptPreview();
      scheduleAutosave(`paper-meta-${paper.id}`, async () => {
        if (!paper.title.trim()) return;
        await api.updatePaper(paper.id, { title: paper.title });
        await callbacks.onReloadPaperList();
      });
      return;
    }

    if (field === "paper-author") {
      paper.author = target.value;
      renderManuscriptPreview();
      scheduleAutosave(`paper-author-${paper.id}`, async () => {
        await api.updatePaper(paper.id, { author: paper.author });
      });
      return;
    }

    if (field === "paper-thesis") {
      paper.thesis = target.value;
      renderManuscriptPreview();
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
      renderManuscriptPreview();
      scheduleAutosave(`section-${sectionId}`, async () => {
        if (!sec.title.trim()) return;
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
          renderNavigatorRail();
          renderManuscriptPreview();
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
      const val = target.value;
      found.part.draft_text = val;
      found.part.sentence_count = countAcademicSentences(val);
      if (!val.trim()) {
        found.part.accuracy_status = "ungraded";
        found.part.accuracy_stale = false;
        found.part.coach_feedback = null;
      } else if (found.part.accuracy_status !== "ungraded") {
        found.part.accuracy_stale = true;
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
      const immediate = isBoundaryTrigger(ev.data, val, target.selectionStart);
      scheduleDebouncedCoach(partId, val, immediate);
    }
  });

  // Action clicks (delegated)
  root.addEventListener("click", async (ev) => {
    const btn = ev.target.closest("[data-action]");
    if (!btn || !state.currentPaper) return;
    const action = btn.dataset.action;
    const paperId = state.currentPaper.id;

    try {
      if (action === "open-settings") {
        callbacks.onOpenSettings();
        return;
      }

      if (action === "open-parse-outline") {
        callbacks.onOpenParseOutline();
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
          const sentCount = countAcademicSentences(val);
          const cursorPos =
            typeof draftEl.selectionStart === "number" ? draftEl.selectionStart : 0;
          if (
            sentCount < 2 &&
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
          await callbacks.onReloadPaper(paperId);
          showToast("Split Part into two adjacent boxes.", "success");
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
          await callbacks.onReloadPaper(paperId);
          const reboundMsg =
            res.rebound_readings_count > 0
              ? ` (${res.rebound_readings_count} reading(s) preserved)`
              : "";
          showToast(`Merged adjacent Parts${reboundMsg}.`, "success");
        } finally {
          btn.disabled = false;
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
          await callbacks.onReloadPaper(paperId);
          const srcLabel = res.source === "ai" ? "AI bridge" : "bridge";
          showToast(`Inserted ${srcLabel} Part ${placement} box.`, "success");
        } finally {
          btn.disabled = false;
        }
        return;
      }

      if (action === "toggle-example") {
        const partId = Number(btn.dataset.partId);
        const willOpen = !state.openExamples.has(partId);
        if (willOpen) state.openExamples.add(partId);
        else state.openExamples.delete(partId);
        const drawer = document.querySelector(`[data-example-drawer="${partId}"]`);
        if (drawer) drawer.classList.toggle("hidden", !willOpen);
        const chevron = document.querySelector(`[data-example-chevron="${partId}"]`);
        if (chevron) chevron.innerHTML = willOpen ? "&#9662;" : "&#9656;";
        btn.setAttribute("aria-expanded", willOpen ? "true" : "false");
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
        if (found) await triggerPartCoach(partId, found.part.draft_text || "");
        return;
      }

      if (action === "generate-part-example") {
        const partId = Number(btn.dataset.partId);
        btn.disabled = true;
        btn.textContent = "Generating…";
        try {
          await flushPendingAutosaves();
          const res = await api.generatePartExample(partId);
          mergePartFromServer(partId, res.part, { overwriteExample: true });
          patchPartSubviews(partId, { updateExampleValue: true });
          showToast("Generated Part example.", "success");
        } finally {
          btn.disabled = false;
          const latest = findPartInPaper(state.currentPaper, partId);
          const hasExample = Boolean((latest?.part?.example_text || "").trim());
          btn.textContent = hasExample ? "Regenerate Example" : "Generate Example";
        }
        return;
      }

      if (action === "generate-section-examples") {
        const sectionId = Number(btn.dataset.sectionId);
        btn.disabled = true;
        try {
          await flushPendingAutosaves();
          const res = await api.generateSectionExamples(sectionId, true);
          await callbacks.onReloadPaper(paperId);
          showToast(`Generated ${res.generated_count} example(s) in section.`, "success");
        } finally {
          btn.disabled = false;
        }
        return;
      }

      if (action === "generate-paper-examples") {
        btn.disabled = true;
        try {
          await flushPendingAutosaves();
          const res = await api.generatePaperExamples(paperId, true);
          await callbacks.onReloadPaper(paperId);
          showToast(`Generated ${res.generated_count} missing example(s).`, "success");
        } finally {
          btn.disabled = false;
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
          const found = findPartInPaper(state.currentPaper, partId);
          if (found && !(found.part.draft_text || "").trim()) {
            showToast("Write at least one sentence in this Part before grading accuracy.", "info");
            return;
          }
          const res = await api.checkPartAccuracy(partId, true);
          if (res.part) {
            mergePartFromServer(partId, res.part);
            state.dismissedRedCritiques.delete(partId);
            state.openCritiques.add(partId);
            patchPartSubviews(partId);
            showToast(
              `Accuracy graded: ${(res.part.accuracy_status || "").toUpperCase()}`,
               "success"
            );
          }
        } finally {
          btn.disabled = false;
          btn.textContent = origText;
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
        const container = document.querySelector(`[data-eval-history="${partId}"]`);
        if (!container) return;
        const res = await api.listPartEvaluations(partId);
        const evals = res.evaluations || [];
        if (evals.length === 0) {
          container.innerHTML = `<div style="font-size: 11.5px; margin-top: 6px;">No evaluation history recorded yet.</div>`;
        } else {
          container.innerHTML = `<div style="margin-top: 8px; padding-top: 6px; border-top: 1px dashed rgba(0,0,0,0.12); font-size: 11.5px;">
            <strong>Evaluation Runs (${evals.length}):</strong>
            <ul class="coach-bullets">
              ${evals
                .map(
                  (evItem) =>
                    `<li><strong>${escapeHtml(evItem.status.toUpperCase())}</strong> (${escapeHtml(
                      evItem.provider
                    )}/${escapeHtml(evItem.model)}) &mdash; ${escapeHtml(evItem.summary)}</li>`
                )
                .join("")}
            </ul>
          </div>`;
        }
        return;
      }

      if (action === "insert-section-below") {
        await flushPendingAutosaves();
        const pos = Number(btn.dataset.position);
        await api.createSection(paperId, {
          title: `${pos + 1}. New Section`,
          job: "",
          position: pos,
          init_children: true,
        });
        await callbacks.onReloadPaper(paperId);
        await callbacks.onReloadPaperList();
        return;
      }

      if (action === "insert-paragraph-below") {
        await flushPendingAutosaves();
        await api.createParagraph(Number(btn.dataset.sectionId), {
          job: "",
          position: Number(btn.dataset.position),
          init_children: true,
        });
        await callbacks.onReloadPaper(paperId);
        return;
      }

      // Hierarchy CRUD & Reordering
      if (action === "add-section") {
        await flushPendingAutosaves();
        const nextNum = (state.currentPaper.sections || []).length + 1;
        await api.createSection(paperId, {
          title: `${nextNum}. New Section`,
          job: "",
          init_children: true,
        });
        await callbacks.onReloadPaper(paperId);
        await callbacks.onReloadPaperList();
        return;
      }

      if (action === "move-section") {
        await flushPendingAutosaves();
        await api.moveSection(Number(btn.dataset.sectionId), btn.dataset.direction);
        await callbacks.onReloadPaper(paperId);
        return;
      }

      if (action === "delete-section") {
        if (!window.confirm("Delete this Section and all of its Paragraphs and Parts?")) return;
        await flushPendingAutosaves();
        await api.deleteSection(Number(btn.dataset.sectionId));
        await callbacks.onReloadPaper(paperId);
        await callbacks.onReloadPaperList();
        return;
      }

      if (action === "add-paragraph") {
        await flushPendingAutosaves();
        await api.createParagraph(Number(btn.dataset.sectionId), { job: "", init_children: true });
        await callbacks.onReloadPaper(paperId);
        return;
      }

      if (action === "move-paragraph") {
        await flushPendingAutosaves();
        await api.moveParagraph(Number(btn.dataset.paragraphId), btn.dataset.direction);
        await callbacks.onReloadPaper(paperId);
        return;
      }

      if (action === "delete-paragraph") {
        if (!window.confirm("Delete this Paragraph and all of its Parts?")) return;
        await flushPendingAutosaves();
        await api.deleteParagraph(Number(btn.dataset.paragraphId));
        await callbacks.onReloadPaper(paperId);
        return;
      }

      if (action === "add-part") {
        await flushPendingAutosaves();
        await api.createPart(Number(btn.dataset.paragraphId), { job: "" });
        await callbacks.onReloadPaper(paperId);
        return;
      }

      if (action === "insert-part-below") {
        await flushPendingAutosaves();
        await api.createPart(Number(btn.dataset.paragraphId), {
          job: "",
          position: Number(btn.dataset.position),
        });
        await callbacks.onReloadPaper(paperId);
        return;
      }

      if (action === "move-part") {
        await flushPendingAutosaves();
        await api.movePart(Number(btn.dataset.partId), btn.dataset.direction);
        await callbacks.onReloadPaper(paperId);
        return;
      }

      if (action === "delete-part") {
        if (!window.confirm("Delete this Part?")) return;
        await flushPendingAutosaves();
        await api.deletePart(Number(btn.dataset.partId));
        await callbacks.onReloadPaper(paperId);
        return;
      }

      if (action === "delete-paper") {
        if (!window.confirm(`Permanently delete "${state.currentPaper.title}"?`)) return;
        discardPendingAutosaves();
        clearAllCoachTimers();
        await api.deletePaper(paperId);
        await callbacks.onReloadPaperList(true);
      }
    } catch (err) {
      showToast(err.message, "error");
    }
  });
}
