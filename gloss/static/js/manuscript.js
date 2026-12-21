/**
 * Live Assembled Manuscript preview & one-click Markdown / LaTeX / JSON export triggers.
 */

import { api } from "./api.js";
import { escapeHtml, flushPendingAutosaves, state } from "./state.js";

export function renderManuscriptPreview() {
  const root = document.getElementById("manuscript-preview-root");
  if (!root) return;

  const paper = state.currentPaper;
  if (!paper) {
    root.innerHTML = `<p style="color: var(--ink-muted); text-align: center;">No paper loaded.</p>`;
    return;
  }

  const includePlaceholders = state.includePlaceholders;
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
  for (const sec of paper.sections || []) {
    const paraBlocks = [];
    for (const para of sec.paragraphs || []) {
      const partSpans = [];
      for (const pt of para.parts || []) {
        const draft = (pt.draft_text || "").trim().replace(/\s+/g, " ");
        if (draft) {
          partSpans.push(
            `<span class="ms-part-span" data-ms-part-id="${pt.id}">${escapeHtml(draft)}</span>`
          );
        } else if (includePlaceholders) {
          const job = (pt.job || "Unwritten part").trim().replace(/\s+/g, " ");
          partSpans.push(
            `<span class="ms-part-span placeholder" data-ms-part-id="${pt.id}">[TODO: ${escapeHtml(
              job
            )}]</span>`
          );
        }
      }
      if (partSpans.length > 0) {
        paraBlocks.push(`<p class="ms-paragraph">${partSpans.join(" ")}</p>`);
      }
    }

    if (paraBlocks.length > 0 || includePlaceholders) {
      anyContent = true;
      html.push(
        `<section class="ms-section"><h2 class="ms-section-title">${escapeHtml(
          sec.title || "Untitled Section"
        )}</h2>${paraBlocks.join("")}</section>`
      );
    }
  }

  if (!anyContent) {
    html.push(
      `<p style="color: var(--ink-muted); font-style: italic; text-align: center; margin-top: 28px;">
        No drafted prose yet. Start writing inside any Part box or toggle <code>[TODO]</code> placeholders above.
      </p>`
    );
  }

  root.innerHTML = html.join("");
}

export async function triggerDownloadExport(format) {
  await flushPendingAutosaves();
  const paper = state.currentPaper;
  if (!paper) return;
  const url = api.downloadExportUrl(paper.id, format, state.includePlaceholders);
  const link = document.createElement("a");
  link.href = url;
  link.rel = "noopener";
  document.body.appendChild(link);
  link.click();
  link.remove();
}
