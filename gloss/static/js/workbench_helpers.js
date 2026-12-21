/**
 * Pure ES2022 helpers for the Split-Screen Writing Workbench, Pinned Reading quotation
 * extraction/insertion, printed-page marker parsing, XSS-safe passage rendering,
 * and Accuracy Sweep Preview summaries.
 *
 * Intentionally DOM-free so every export can run and be unit-tested in headless Node.
 */

import { escapeHtml } from "./state.js";

const PAGE_BANNER_RE =
  /^-{2,}\s*page\s+(\d+)(?:\s*\(\s*printed(?:\s+pages?\b|\s+pp?(?:\.(?!\w)|(?=\s|\d|[:#])))?\s*[:#]?\s*([^)]+?)\s*\))?\s*-{2,}$/i;
const PAGE_BANNER_INLINE_RE =
  /-{2,}\s*page\s+(\d+)(?:\s*\(\s*printed(?:\s+pages?\b|\s+pp?(?:\.(?!\w)|(?=\s|\d|[:#])))?\s*[:#]?\s*([^)]+?)\s*\))?\s*-{2,}/i;
const BRACKET_PAGE_PREFIX_RE =
  /^\[\s*(?:printed\s+)?((?:pages?\s+|pp?\.?\s*)\d+(?:\s*[-\u2013\u2014]\s*\d+)?|(?:pages?\s+|pp?(?:\.\s*|\s+))[ivxlcdm]+(?:\s*[-\u2013\u2014]\s*[ivxlcdm]+)?)\s*\]\s*/i;
const BRACKET_PAGE_INLINE_RE =
  /\[\s*(?:printed\s+)?((?:pages?\s+|pp?\.?\s*)\d+(?:\s*[-\u2013\u2014]\s*\d+)?|(?:pages?\s+|pp?(?:\.\s*|\s+))[ivxlcdm]+(?:\s*[-\u2013\u2014]\s*[ivxlcdm]+)?)\s*\]/i;
const PRINTED_INLINE_RE =
  /\bprinted(?:\s+pages?\b|\s+pp?(?:\.(?!\w)|(?=\s|\d|[:#])))?\s*[:#]?\s*(\d+(?:\s*[-\u2013\u2014]\s*\d+)?)\b/i;
const NUMBERED_SEARCH_HIT_RE =
  /^\d+\.\s+[^:\n]+?\(\s*((?:printed\s+(?:pages?\s+|pp?\.?\s*)?|pages?\s+|pp?\.?\s*)\d+(?:\s*[-\u2013\u2014]\s*\d+)?)\s*\)\s*:\s*/i;

const STRICT_ROMAN_RE =
  /^(?=.)m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})$/i;
const ROMAN_VALUES = { i: 1, v: 5, x: 10, l: 50, c: 100, d: 500, m: 1000 };
const TRAILING_QUOTE_ABBREV_RE =
  /\b(?:et\s+al|etc|ibid|e\.g|i\.e|cf|vs|pp|p|vol|no|ch|sec|fig|ed|trans|st|dr|mr|ms|prof)\.$/i;

function isStrictRomanRange(raw) {
  const m = String(raw ?? "").match(/^([ivxlcdm]+)(?:\s*[-\u2013\u2014]\s*([ivxlcdm]+))?$/i);
  return Boolean(
    m && STRICT_ROMAN_RE.test(m[1]) && (!m[2] || STRICT_ROMAN_RE.test(m[2]))
  );
}

function romanToInt(raw) {
  const s = String(raw ?? "").toLowerCase();
  let total = 0;
  for (let idx = 0; idx < s.length; idx += 1) {
    const cur = ROMAN_VALUES[s[idx]] || 0;
    const next = idx + 1 < s.length ? ROMAN_VALUES[s[idx + 1]] || 0 : 0;
    total += cur < next ? -cur : cur;
  }
  return total;
}

function parseNumericLocatorBounds(normalizedLocator) {
  const m = String(normalizedLocator ?? "").match(/^pp?\.\s*(\d+)(?:-(\d+))?$/);
  if (!m) return null;
  const a = Number.parseInt(m[1], 10);
  const b = m[2] ? Number.parseInt(m[2], 10) : a;
  if (!Number.isFinite(a) || !Number.isFinite(b)) return null;
  return [Math.min(a, b), Math.max(a, b)];
}

function parseRomanLocatorBounds(normalizedLocator) {
  const m = String(normalizedLocator ?? "").match(
    /^pp?\.\s*([ivxlcdm]+)(?:-([ivxlcdm]+))?$/i
  );
  if (!m) return null;
  const r1 = m[1].toLowerCase();
  const r2 = m[2] ? m[2].toLowerCase() : r1;
  if (!STRICT_ROMAN_RE.test(r1) || !STRICT_ROMAN_RE.test(r2)) return null;
  const v1 = romanToInt(r1);
  const v2 = romanToInt(r2);
  if (v1 <= 0 || v2 <= 0) return null;
  return v1 <= v2
    ? [
        { val: v1, text: r1 },
        { val: v2, text: r2 },
      ]
    : [
        { val: v2, text: r2 },
        { val: v1, text: r1 },
      ];
}

/**
 * Normalize a raw page or locator token into canonical scholarly page notation
 * ("p. 518", "pp. 518-524", "p. xii"), preserving non-page locators (e.g. "sec. 2.1").
 */
export function formatPageLocator(raw, { allowBareRoman = false } = {}) {
  let clean = String(raw ?? "")
    .trim()
    .replace(/\s+/g, " ");
  if (!clean) return "";

  const hadPrintedPrefix = /^printed(?:\s*[:#]\s*|\s+)/i.test(clean);
  if (hadPrintedPrefix) {
    const rest = clean.replace(/^printed(?:\s*[:#]\s*|\s+)/i, "").trim();
    const romanPrefixed = rest.match(
      /^(?:pages?\s+|pp?(?:\.\s*|\s+))([ivxlcdm]+(?:\s*[-\u2013\u2014]\s*[ivxlcdm]+)?)$/i
    );
    if (
      /^(?:pages?\s+|pp?\.?\s*)?\d+(?:\s*[-\u2013\u2014]\s*\d+)?$/i.test(rest) ||
      (romanPrefixed && isStrictRomanRange(romanPrefixed[1])) ||
      isStrictRomanRange(rest)
    ) {
      clean = rest;
    }
  }

  // Normalize "page 12" / "pages 12-14"
  const wordPage = clean.match(/^pages?\s+(\d+)(?:\s*[-\u2013\u2014]\s*(\d+))?$/i);
  if (wordPage) {
    if (wordPage[2] && wordPage[2] !== wordPage[1]) {
      return `pp. ${wordPage[1]}-${wordPage[2]}`;
    }
    return `p. ${wordPage[1]}`;
  }

  // Bare single integer: "518" -> "p. 518"
  const bareSingle = clean.match(/^(\d+)$/);
  if (bareSingle) {
    return `p. ${bareSingle[1]}`;
  }

  // Bare strict roman numeral or range when explicitly marked as a printed page:
  // "xii" -> "p. xii", "xii-xiv" -> "pp. xii-xiv"
  if (allowBareRoman || hadPrintedPrefix) {
    const bareRoman = clean.match(/^([ivxlcdm]+)(?:\s*[-\u2013\u2014]\s*([ivxlcdm]+))?$/i);
    if (
      bareRoman &&
      STRICT_ROMAN_RE.test(bareRoman[1]) &&
      (!bareRoman[2] || STRICT_ROMAN_RE.test(bareRoman[2]))
    ) {
      const start = bareRoman[1].toLowerCase();
      const end = bareRoman[2] ? bareRoman[2].toLowerCase() : "";
      if (end && end !== start) {
        return `pp. ${start}-${end}`;
      }
      return `p. ${start}`;
    }
  }

  // Bare integer range: "518-524" -> "pp. 518-524" (or "p. 518" if start === end)
  const bareRange = clean.match(/^(\d+)\s*[-\u2013\u2014]\s*(\d+)$/);
  if (bareRange) {
    if (bareRange[1] === bareRange[2]) return `p. ${bareRange[1]}`;
    return `pp. ${bareRange[1]}-${bareRange[2]}`;
  }

  // Explicit p. / pp. with single or range
  const prefixed = clean.match(/^pp?\.?\s*(\d+)(?:\s*[-\u2013\u2014]\s*(\d+))?$/i);
  if (prefixed) {
    if (prefixed[2] && prefixed[2] !== prefixed[1]) {
      return `pp. ${prefixed[1]}-${prefixed[2]}`;
    }
    return `p. ${prefixed[1]}`;
  }

  // Explicit page/pages or p./pp. (dot or whitespace required before roman letters so "pi"/"pm" stay untouched)
  const prefixedRoman = clean.match(
    /^(?:pages?\s+|pp?(?:\.\s*|\s+))([ivxlcdm]+)(?:\s*[-\u2013\u2014]\s*([ivxlcdm]+))?$/i
  );
  if (
    prefixedRoman &&
    STRICT_ROMAN_RE.test(prefixedRoman[1]) &&
    (!prefixedRoman[2] || STRICT_ROMAN_RE.test(prefixedRoman[2]))
  ) {
    const start = prefixedRoman[1].toLowerCase();
    const end = prefixedRoman[2] ? prefixedRoman[2].toLowerCase() : "";
    if (end && end !== start) {
      return `pp. ${start}-${end}`;
    }
    return `p. ${start}`;
  }

  return clean;
}

/**
 * Merge two page locators (e.g. from a cross-card selection spanning two pages)
 * into a single canonical scholarly page or range locator.
 *
 * Examples:
 * - ("p. 518", "p. 518") -> "p. 518"
 * - ("p. 518", "p. 519") -> "pp. 518-519"
 * - ("p. 519", "p. 518") -> "pp. 518-519"
 * - ("pp. 518-519", "p. 520") -> "pp. 518-520"
 * - ("p. xii", "p. xiii") -> "pp. xii-xiii"
 */
export function mergePageLocators(startLocator, endLocator) {
  const start = formatPageLocator(startLocator);
  const end = formatPageLocator(endLocator);
  if (!start) return end;
  if (!end) return start;
  if (start === end) return start;

  const numA = parseNumericLocatorBounds(start);
  const numB = parseNumericLocatorBounds(end);
  if (numA && numB) {
    const lo = Math.min(numA[0], numB[0]);
    const hi = Math.max(numA[1], numB[1]);
    return lo === hi ? `p. ${lo}` : `pp. ${lo}-${hi}`;
  }

  const romA = parseRomanLocatorBounds(start);
  const romB = parseRomanLocatorBounds(end);
  if (romA && romB) {
    const lo = romA[0].val <= romB[0].val ? romA[0] : romB[0];
    const hi = romA[1].val >= romB[1].val ? romA[1] : romB[1];
    return lo.val === hi.val ? `p. ${lo.text}` : `pp. ${lo.text}-${hi.text}`;
  }

  return start;
}

/**
 * Extract the best printed-page (or fallback) locator from a reading marker or passage text.
 * Supports:
 * - `--- page N (printed P) ---` (prefers printed P, falls back to PDF page N)
 * - `[p. P]` / `[pp. P-Q]`
 * - `printed p. P` / `printed P`
 * - fallback reading locator (e.g. `p. 86`, `12-13`, `printed 518`)
 */
export function extractPrintedPageLocator(text, fallbackLocator = "") {
  const src = String(text ?? "");

  const bannerMatch = src.match(PAGE_BANNER_INLINE_RE);
  if (bannerMatch) {
    const pdfPage = (bannerMatch[1] || "").trim();
    const printedRaw = (bannerMatch[2] || "").trim();
    if (printedRaw) {
      const formattedPrinted = formatPageLocator(printedRaw, { allowBareRoman: true });
      if (formattedPrinted) return formattedPrinted;
    }
    if (pdfPage) return formatPageLocator(pdfPage);
  }

  const bracketMatch = src.match(BRACKET_PAGE_INLINE_RE);
  if (bracketMatch && bracketMatch[1]) {
    return formatPageLocator(bracketMatch[1]);
  }

  const printedMatch = src.match(PRINTED_INLINE_RE);
  if (printedMatch && printedMatch[1]) {
    return formatPageLocator(printedMatch[1]);
  }

  const fallback = String(fallbackLocator ?? "").trim();
  if (fallback) {
    return formatPageLocator(fallback);
  }
  return "";
}

function normalizePageNum(raw) {
  return String(raw ?? "")
    .trim()
    .replace(/^printed(?:\s*[:#]\s*|\s+)/i, "")
    .replace(/^pages?\s+/i, "")
    .replace(/^pp?(?:\.\s*|\s+|(?=[\d]))/i, "")
    .replace(/\s*[-\u2013\u2014]\s*/g, "-")
    .trim();
}

/**
 * Parse a reading extract's `content_text` into ordered page-marked passage blocks.
 * Accepts either `(contentText, fallbackLocator)` or a reading object `{ content_text, locator }`.
 */
export function parseReadingPassages(contentOrReading, fallbackLocator = "") {
  let rawText = "";
  let fallback = fallbackLocator;
  if (contentOrReading && typeof contentOrReading === "object") {
    rawText = String(contentOrReading.content_text ?? "");
    if (!fallback && contentOrReading.locator) {
      fallback = String(contentOrReading.locator);
    }
  } else {
    rawText = String(contentOrReading ?? "");
  }

  if (!rawText.trim()) return [];

  const defaultLocator = formatPageLocator(fallback);
  const lines = rawText.replace(/\r\n?/g, "\n").split("\n");
  const blocks = [];

  let curPdfPage = "";
  let curPrintedPage = "";
  let curLocator = defaultLocator;
  let curRawMarker = "";
  let buf = [];

  const flushParagraph = (overrideMeta = null) => {
    const joined = buf
      .map((line) => line.trim())
      .filter(Boolean)
      .join(" ")
      .replace(/\s+/g, " ")
      .trim();
    buf = [];
    if (!joined) return;
    const meta = overrideMeta || {
      pdfPage: curPdfPage,
      printedPage: curPrintedPage,
      locator: curLocator,
      rawMarker: curRawMarker,
    };
    blocks.push({
      index: blocks.length,
      pdfPage: meta.pdfPage || "",
      printedPage: meta.printedPage || "",
      locator: meta.locator || defaultLocator,
      rawMarker: meta.rawMarker || "",
      text: joined,
    });
  };

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) {
      flushParagraph();
      continue;
    }

    const banner = line.match(PAGE_BANNER_RE);
    if (banner) {
      flushParagraph();
      curPdfPage = (banner[1] || "").trim();
      const printedRaw = (banner[2] || "").trim();
      curPrintedPage = printedRaw ? normalizePageNum(printedRaw) : "";
      curLocator = curPrintedPage
        ? formatPageLocator(printedRaw, { allowBareRoman: true })
        : curPdfPage
        ? formatPageLocator(curPdfPage)
        : defaultLocator;
      curRawMarker = line;
      continue;
    }

    const bracket = line.match(BRACKET_PAGE_PREFIX_RE);
    if (bracket) {
      flushParagraph();
      const markerText = bracket[0].trim();
      const loc = formatPageLocator(bracket[1]);
      const pNum = normalizePageNum(bracket[1]);
      const body = line.slice(bracket[0].length).trim();
      if (body) {
        buf.push(body);
        flushParagraph({
          pdfPage: curPdfPage,
          printedPage: pNum,
          locator: loc || curLocator,
          rawMarker: markerText,
        });
      } else {
        curPrintedPage = pNum;
        curLocator = loc || curLocator;
        curRawMarker = markerText;
      }
      continue;
    }

    const searchHit = line.match(NUMBERED_SEARCH_HIT_RE);
    if (searchHit) {
      flushParagraph();
      const loc = formatPageLocator(searchHit[1]);
      const pNum = normalizePageNum(searchHit[1]);
      const body = line.slice(searchHit[0].length).trim();
      if (body) {
        buf.push(body);
        flushParagraph({
          pdfPage: curPdfPage,
          printedPage: pNum,
          locator: loc || curLocator,
          rawMarker: searchHit[0].trim(),
        });
      }
      continue;
    }

    buf.push(line);
  }

  flushParagraph();
  return blocks;
}

/**
 * Find the printed-page locator for a selected substring within parsed reading passages.
 */
export function findSelectionLocator(selectionText, passages, fallbackLocator = "") {
  const normSel = String(selectionText ?? "")
    .replace(/\s+/g, " ")
    .trim();
  if (normSel && Array.isArray(passages)) {
    for (const block of passages) {
      const normBlock = String(block?.text ?? "")
        .replace(/\s+/g, " ")
        .trim();
      if (normBlock && normBlock.includes(normSel)) {
        return block.locator || formatPageLocator(fallbackLocator);
      }
    }
  }
  return extractPrintedPageLocator(normSel, fallbackLocator);
}

/**
 * Format an exact direct quotation plus scholarly citation/printed-page locator.
 * Wraps the verbatim quote in straight double quotes so Gloss's quote verifier
 * and inline quote badges detect it immediately without altering internal text.
 */
export function formatQuotedCitationInsertion(quoteText, options = {}) {
  const opts = typeof options === "string" ? { locator: options } : options || {};
  let cleanQuote = String(quoteText ?? "")
    .replace(/\s+/g, " ")
    .trim();
  if (!cleanQuote) return "";

  // Strip one pair of outer quotation marks if the user selected already-quoted text.
  if (
    (cleanQuote.startsWith('"') && cleanQuote.endsWith('"') && cleanQuote.length >= 2) ||
    (cleanQuote.startsWith("\u201c") && cleanQuote.endsWith("\u201d") && cleanQuote.length >= 2)
  ) {
    cleanQuote = cleanQuote.slice(1, -1).trim();
  }
  if (!cleanQuote) return "";

  const source = String(opts.source || opts.docTitle || opts.docId || "")
    .replace(/\s+/g, " ")
    .trim();
  const locator = formatPageLocator(opts.locator || "");

  const citeParts = [];
  if (source) citeParts.push(source);
  if (locator) citeParts.push(locator);

  if (citeParts.length > 0) {
    let body = cleanQuote;
    let trailingPeriod = "";
    if (
      body.endsWith(".") &&
      !body.endsWith("..") &&
      !TRAILING_QUOTE_ABBREV_RE.test(body)
    ) {
      const stripped = body.slice(0, -1).trimEnd();
      if (stripped) {
        body = stripped;
        trailingPeriod = ".";
      }
    }
    return `"${body}" (${citeParts.join(", ")})${trailingPeriod}`;
  }
  return `"${cleanQuote}"`;
}

/**
 * Insert formatted text at a textarea caret/selection with context-aware spacing.
 * Returns `{ text, cursor, selectionStart, selectionEnd }`.
 */
export function insertTextAtCursor(
  draftText,
  insertion,
  selectionStart = null,
  selectionEnd = null
) {
  const base = String(draftText ?? "");
  const snippet = String(insertion ?? "").trim();

  const hasStart =
    selectionStart !== null &&
    selectionStart !== undefined &&
    Number.isFinite(Number(selectionStart));
  const start = hasStart
    ? Math.max(0, Math.min(base.length, Math.trunc(Number(selectionStart))))
    : base.length;
  const hasEnd =
    selectionEnd !== null &&
    selectionEnd !== undefined &&
    Number.isFinite(Number(selectionEnd));
  const end = hasEnd
    ? Math.max(start, Math.min(base.length, Math.trunc(Number(selectionEnd))))
    : start;

  if (!snippet) {
    return {
      text: base,
      cursor: start,
      selectionStart: start,
      selectionEnd: end,
    };
  }

  const before = base.slice(0, start);
  const after = base.slice(end);

  const needsLeadingSpace =
    before.length > 0 && !/[\s(\[\u201c"'\u2014-]$/.test(before);
  const needsTrailingSpace =
    after.length > 0 && !/^[\s.,;:!?)}\]\u201d"'\u2014-]/.test(after);

  const prefix = needsLeadingSpace ? " " : "";
  const suffix = needsTrailingSpace ? " " : "";
  const nextText = `${before}${prefix}${snippet}${suffix}${after}`;
  const caretPos = before.length + prefix.length + snippet.length;

  return {
    text: nextText,
    cursor: caretPos,
    selectionStart: caretPos,
    selectionEnd: caretPos,
  };
}

/**
 * Render XSS-safe HTML for page-marked passages inside the Pinned Reading companion pane.
 */
export function renderReadingPassagesHtml(reading, { activePartCode = "" } = {}) {
  if (!reading || typeof reading !== "object") {
    return `<div class="pinned-empty-state">No reading selected.</div>`;
  }

  const passages = parseReadingPassages(reading.content_text || "", reading.locator || "");
  if (passages.length === 0) {
    return `<div class="pinned-empty-state">This reading extract has no text yet. Refresh it from the PDF Library drawer.</div>`;
  }

  const targetHint = activePartCode ? ` into Part ${activePartCode}` : "";

  return passages
    .map((block) => {
      let badgeLabel = block.locator || "Excerpt";
      if (block.pdfPage && block.printedPage && block.pdfPage !== block.printedPage) {
        badgeLabel = `Printed ${block.locator} · PDF p. ${block.pdfPage}`;
      }
      const btnLoc = block.locator ? ` (${block.locator})` : "";
      return `
        <article
          class="pinned-passage-card"
          data-passage-index="${block.index}"
          data-passage-locator="${escapeHtml(block.locator)}"
        >
          <div class="pinned-passage-head">
            <span class="pinned-page-badge">${escapeHtml(badgeLabel)}</span>
            <button
              class="btn btn-light pinned-insert-block-btn"
              type="button"
              data-workbench-action="insert-passage-quote"
              data-passage-index="${block.index}"
              title="${escapeHtml(`Insert quotation${btnLoc}${targetHint}`)}"
            >Insert Quote${escapeHtml(btnLoc)}</button>
          </div>
          <div class="pinned-passage-text" data-passage-text="${block.index}">${escapeHtml(
            block.text
          )}</div>
        </article>
      `;
    })
    .join("");
}

/**
 * Format a concise, pure summary of `GET /api/papers/{id}/accuracy-preview` payloads.
 */
export function formatAccuracyPreviewSummary(preview) {
  if (!preview || typeof preview !== "object") {
    return {
      badgeLabel: "0 dirty",
      summaryLine: "Sweep preview unavailable.",
      dirtyCount: 0,
      cachedCount: 0,
      emptyCount: 0,
      modifiedCount: 0,
      neverGradedCount: 0,
      forceCount: 0,
      canGradeDirty: false,
      canGradeForce: false,
      frontierConfigured: false,
    };
  }

  const counts = preview.counts && typeof preview.counts === "object" ? preview.counts : {};
  const dirtyCount = Number(preview.dirty_count ?? counts.dirty ?? 0);
  const cachedCount = Number(preview.cached_count ?? counts.cached ?? 0);
  const emptyCount = Number(preview.empty_count ?? counts.empty ?? 0);
  const modifiedCount = Number(
    preview.modified_since_grade_count ??
      preview.modified_since_last_grade_count ??
      counts.modified_since_last_grade ??
      0
  );
  const neverGradedCount = Number(preview.never_graded_count ?? counts.never_graded ?? 0);
  const forceCount = Number(
    preview.will_grade_force ??
      preview.would_grade_force_count ??
      counts.would_grade_force ??
      dirtyCount + cachedCount
  );
  const frontierConfigured = Boolean(
    preview.frontier?.configured ?? preview.frontier_configured
  );

  const badgeLabel =
    dirtyCount > 0 ? `${dirtyCount} dirty` : cachedCount > 0 ? "Up to date" : "0 dirty";

  let summaryLine;
  if (forceCount === 0) {
    summaryLine = `No drafted Parts to grade (${emptyCount} empty).`;
  } else if (dirtyCount === 0) {
    summaryLine = `All ${cachedCount} drafted Part(s) cached and up to date.`;
  } else {
    const breakdown = [];
    if (modifiedCount > 0) breakdown.push(`${modifiedCount} modified`);
    if (neverGradedCount > 0) breakdown.push(`${neverGradedCount} ungraded`);
    const detail = breakdown.length > 0 ? ` (${breakdown.join(", ")})` : "";
    summaryLine = `${dirtyCount} dirty${detail} · ${cachedCount} cached · ${emptyCount} empty`;
  }

  return {
    badgeLabel,
    summaryLine,
    dirtyCount,
    cachedCount,
    emptyCount,
    modifiedCount,
    neverGradedCount,
    forceCount,
    canGradeDirty: dirtyCount > 0,
    canGradeForce: forceCount > 0,
    frontierConfigured,
  };
}

/**
 * Determine whether Gloss still needs an API key for at least one active model slot.
 */
export function needsApiKeySetup(settings) {
  if (!settings || typeof settings !== "object") return false;
  if (typeof settings.needs_api_key_prompt === "boolean") {
    return settings.needs_api_key_prompt;
  }
  const providers =
    settings.providers && typeof settings.providers === "object" ? settings.providers : {};
  const frontierOk =
    typeof settings.frontier_configured === "boolean"
      ? settings.frontier_configured
      : Boolean(settings.frontier?.provider && providers[settings.frontier.provider]?.has_key);
  const fastOk =
    typeof settings.fast_configured === "boolean"
      ? settings.fast_configured
      : Boolean(settings.fast?.provider && providers[settings.fast.provider]?.has_key);
  return !(frontierOk && fastOk);
}

/**
 * Resolve default provider, missing slot flags, and persistence defaults for the API Key Setup modal.
 */
export function resolveApiKeyPromptContext(settings, { slot = null } = {}) {
  const safe = settings && typeof settings === "object" ? settings : {};
  const providers = safe.providers && typeof safe.providers === "object" ? safe.providers : {};
  const frontierProv = safe.frontier?.provider || "gemini";
  const fastProv = safe.fast?.provider || "gemini";
  const frontierConfigured =
    typeof safe.frontier_configured === "boolean"
      ? safe.frontier_configured
      : Boolean(providers[frontierProv]?.has_key);
  const fastConfigured =
    typeof safe.fast_configured === "boolean"
      ? safe.fast_configured
      : Boolean(providers[fastProv]?.has_key);
  const missingSlots = [];
  if (!frontierConfigured) missingSlots.push("frontier");
  if (!fastConfigured) missingSlots.push("fast");

  let defaultProvider = frontierProv;
  if (slot === "fast" && fastProv) {
    defaultProvider = fastProv;
  } else if (slot === "frontier" && frontierProv) {
    defaultProvider = frontierProv;
  } else if (!frontierConfigured) {
    defaultProvider = frontierProv;
  } else if (!fastConfigured) {
    defaultProvider = fastProv;
  }
  if (!["gemini", "anthropic", "openai"].includes(defaultProvider)) {
    defaultProvider = "gemini";
  }

  const ephemeralOnly = Boolean(safe.ephemeral_only);
  return {
    defaultProvider,
    frontierConfigured,
    fastConfigured,
    missingSlots,
    needsSetup: missingSlots.length > 0,
    ephemeralOnly,
    defaultPersist: !ephemeralOnly,
  };
}

/**
 * Build a `PUT /api/settings` payload for the focused API Key Setup modal.
 * Aligns unconfigured slot(s) to the chosen provider's default preset model when switching providers,
 * while preserving already-configured slots and custom models on matching providers.
 */
export function buildApiKeySetupPatch(
  settings,
  { provider, apiKey, persist = true, slot = null } = {}
) {
  const safe = settings && typeof settings === "object" ? settings : {};
  const providers = safe.providers && typeof safe.providers === "object" ? safe.providers : {};
  const chosenProvider = String(provider || "gemini").trim().toLowerCase();
  const trimmedKey = String(apiKey ?? "").trim();
  const ephemeralOnly = Boolean(safe.ephemeral_only);
  const effectivePersist = ephemeralOnly ? false : Boolean(persist);

  const patch = {
    api_keys: { [chosenProvider]: trimmedKey },
    persist: effectivePersist,
  };

  const ctx = resolveApiKeyPromptContext(safe, { slot });
  const presets = providers[chosenProvider]?.presets || {};
  const defaultFrontierModel =
    Array.isArray(presets.frontier_models) && presets.frontier_models[0]
      ? presets.frontier_models[0]
      : safe.frontier?.model || "";
  const defaultFastModel =
    Array.isArray(presets.fast_models) && presets.fast_models[0]
      ? presets.fast_models[0]
      : safe.fast?.model || "";

  const targetSlots = [];
  if (slot === "frontier" || slot === "fast") {
    const slotConfigured = slot === "frontier" ? ctx.frontierConfigured : ctx.fastConfigured;
    if (!slotConfigured) targetSlots.push(slot);
    const other = slot === "frontier" ? "fast" : "frontier";
    const otherConfigured = other === "frontier" ? ctx.frontierConfigured : ctx.fastConfigured;
    if (!otherConfigured && safe[other]?.provider === safe[slot]?.provider) {
      targetSlots.push(other);
    }
  } else {
    if (!ctx.frontierConfigured) targetSlots.push("frontier");
    if (!ctx.fastConfigured) targetSlots.push("fast");
  }

  for (const sName of targetSlots) {
    const currentSlot = safe[sName] || {};
    if (currentSlot.provider !== chosenProvider) {
      const model = sName === "frontier" ? defaultFrontierModel : defaultFastModel;
      const slotPatch = { provider: chosenProvider, base_url: "" };
      if (model) slotPatch.model = model;
      patch[sName] = slotPatch;
    }
  }

  return patch;
}
