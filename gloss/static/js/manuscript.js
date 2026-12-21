/**
 * Live Assembled Manuscript preview (Clean vs Annotated + PDF Library Footnotes)
 * & one-click Markdown / LaTeX / JSON export triggers.
 */

import { api } from "./api.js";
import { escapeHtml, extractDirectQuotes, flushPendingAutosaves, state } from "./state.js";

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

export function renderManuscriptPreview() {
  const root = document.getElementById("manuscript-preview-root");
  if (!root) return;

  const paper = state.currentPaper;
  if (!paper) {
    root.innerHTML = `<p style="color: var(--ink-muted); text-align: center;">No paper loaded.</p>`;
    return;
  }

  const includePlaceholders = state.includePlaceholders;
  const annotated = state.exportMode === "annotated";
  const footnotes = state.includeFootnotes ? createFootnoteCollector(paper) : null;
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

          partHtmls.push(`
            <div class="ms-annotated-part" data-ms-part-id="${pt.id}">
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

    for (const sec of paper.sections || []) {
      let attachedSecScope = false;
      const paraBlocks = [];
      for (const para of sec.paragraphs || []) {
        const partSpans = [];
        const paraSeenNums = new Set();
        for (const pt of para.parts || []) {
          const draft = (pt.draft_text || "").trim().replace(/\s+/g, " ");
          let inner = "";
          let cls = "ms-part-span";
          if (draft) {
            inner = escapeHtml(draft);
          } else if (includePlaceholders) {
            const job = (pt.job || "Unwritten part").trim().replace(/\s+/g, " ");
            inner = `[TODO: ${escapeHtml(job)}]`;
            cls = "ms-part-span placeholder";
          }
          if (inner) {
            let markers = "";
            if (footnotes) {
              const ptNums = footnotes.collectForPart(pt).filter((n) => !paraSeenNums.has(n));
              ptNums.forEach((n) => paraSeenNums.add(n));
              markers = footnotes.renderMarkers(ptNums);
            }
            partSpans.push(`<span class="${cls}" data-ms-part-id="${pt.id}">${inner}${markers}</span>`);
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
