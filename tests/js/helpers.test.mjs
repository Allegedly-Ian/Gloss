/**
 * Executable zero-dependency ES2022 unit tests for HTML escaping edge cases
 * (XSS, control/NUL bytes, nullish/primitive/object coercion, astral Unicode)
 * and Split-Screen Writing Workbench pure helpers + cross-module workflow composition.
 */

import test from "node:test";
import assert from "node:assert/strict";

import { countAcademicSentences } from "../../gloss/static/js/sentences.js";
import {
  escapeHtml,
  extractDirectQuotes,
  computeParagraphJobRollup,
} from "../../gloss/static/js/state.js";
import {
  formatPageLocator,
  mergePageLocators,
  extractPrintedPageLocator,
  parseReadingPassages,
  findSelectionLocator,
  formatQuotedCitationInsertion,
  insertTextAtCursor,
  renderReadingPassagesHtml,
  formatAccuracyPreviewSummary,
} from "../../gloss/static/js/workbench_helpers.js";

test("escapeHtml handles control bytes, NUL chars, primitives, objects, and astral Unicode safely", () => {
  // Control characters & NUL byte alongside HTML metacharacters
  const withControls = "\x00<script>\x07alert('x' & \"y\")\x1b[31m</script>\x7f\r\n\t";
  const escapedControls = escapeHtml(withControls);
  assert.equal(
    escapedControls,
    "\x00&lt;script&gt;\x07alert(&#39;x&#39; &amp; &quot;y&quot;)\x1b[31m&lt;/script&gt;\x7f\r\n\t"
  );
  assert.equal(escapedControls.includes("<"), false);
  assert.equal(escapedControls.includes(">"), false);

  // Nullish, numeric, boolean, NaN, BigInt, and custom toString coercion
  assert.equal(escapeHtml(null), "");
  assert.equal(escapeHtml(undefined), "");
  assert.equal(escapeHtml(NaN), "NaN");
  assert.equal(escapeHtml(42n), "42");
  assert.equal(
    escapeHtml({
      toString() {
        return `<manifold M & "g">`;
      },
    }),
    "&lt;manifold M &amp; &quot;g&quot;&gt;"
  );

  // Astral-plane mathematical Unicode (surrogate pairs) + Greek + diacritics
  const astral = "\u{1D544} = \u27E8M, g\u27E9 & <\u03C6, 'x'>";
  assert.equal(
    escapeHtml(astral),
    "\u{1D544} = \u27E8M, g\u27E9 &amp; &lt;\u03C6, &#39;x&#39;&gt;"
  );
});

test("extractPrintedPageLocator and formatPageLocator handle punctuation variants and non-page locators", () => {
  assert.equal(
    extractPrintedPageLocator("--- page 8 (printed: 42) ---\nSection text."),
    "p. 42"
  );
  assert.equal(
    extractPrintedPageLocator("--- page 9 (printed #105-107) ---\nSection text."),
    "pp. 105-107"
  );
  assert.equal(
    extractPrintedPageLocator("---- page 20 (printed pages 310\u2013312) ----\r\nBody."),
    "pp. 310-312"
  );
  assert.equal(
    extractPrintedPageLocator("--- page 3 (printed pp. xii-xiv) ---\nPreface."),
    "pp. xii-xiv"
  );
  assert.equal(
    extractPrintedPageLocator("Citation from [printed pp. xii\u2013xiv] in preface."),
    "pp. xii-xiv"
  );
  assert.equal(
    extractPrintedPageLocator("Angle [pi] in Euclidean space.", "ch. 4, sec. 2"),
    "ch. 4, sec. 2"
  );
  assert.equal(
    extractPrintedPageLocator("No inline marker here.", "ch. 4, sec. 2"),
    "ch. 4, sec. 2"
  );
  assert.equal(formatPageLocator("printed pages xii-xiv"), "pp. xii-xiv");
  assert.equal(formatPageLocator("printed pp. xii-xiv"), "pp. xii-xiv");
  assert.equal(formatPageLocator("pi"), "pi");
  assert.equal(formatPageLocator("pm"), "pm");
  assert.equal(formatPageLocator("pp. IV-IV"), "p. iv");
  assert.equal(formatPageLocator("pp. IV-VI"), "pp. iv-vi");
});

test("mergePageLocators merges numeric and Roman page spans, normalizes reverse order, and preserves non-page fallbacks", () => {
  // Empty, nullish, whitespace, and one-sided inputs
  assert.equal(mergePageLocators("", ""), "");
  assert.equal(mergePageLocators(null, undefined), "");
  assert.equal(mergePageLocators("   ", "\t\n"), "");
  assert.equal(mergePageLocators("", "518"), "p. 518");
  assert.equal(mergePageLocators("printed 518", ""), "p. 518");
  assert.equal(mergePageLocators(null, "pages 518-519"), "pp. 518-519");
  assert.equal(mergePageLocators("sec. 2.1", ""), "sec. 2.1");

  // Identical pages (exact and differently formatted equivalents)
  assert.equal(mergePageLocators("p. 518", "p. 518"), "p. 518");
  assert.equal(mergePageLocators("518", "printed p. 518"), "p. 518");
  assert.equal(mergePageLocators("pp. 518-518", "page 518"), "p. 518");
  assert.equal(mergePageLocators("pp. 518-519", "518\u2013519"), "pp. 518-519");
  assert.equal(mergePageLocators("p. xii", "printed XII"), "p. xii");

  // Forward and reverse numeric spans
  assert.equal(mergePageLocators("p. 518", "p. 519"), "pp. 518-519");
  assert.equal(mergePageLocators("p. 519", "p. 518"), "pp. 518-519");
  assert.equal(mergePageLocators("518", "524"), "pp. 518-524");
  assert.equal(mergePageLocators("printed 524", "page 518"), "pp. 518-524");

  // Numeric range expansion (forward, reverse, overlapping, superset, and reversed range bounds)
  assert.equal(mergePageLocators("pp. 518-519", "p. 521"), "pp. 518-521");
  assert.equal(mergePageLocators("p. 521", "pp. 518-519"), "pp. 518-521");
  assert.equal(mergePageLocators("pp. 518-520", "pp. 519-524"), "pp. 518-524");
  assert.equal(mergePageLocators("pp. 518-524", "p. 520"), "pp. 518-524");
  assert.equal(mergePageLocators("pp. 520-518", "p. 519"), "pp. 518-520");

  // Roman numeral spans (forward, reverse, subtractive numerals, and range expansion)
  assert.equal(mergePageLocators("p. xii", "p. xiv"), "pp. xii-xiv");
  assert.equal(mergePageLocators("p. xiv", "p. xii"), "pp. xii-xiv");
  assert.equal(mergePageLocators("pp. xii-xiii", "p. xv"), "pp. xii-xv");
  assert.equal(mergePageLocators("p. xv", "pp. xii-xiii"), "pp. xii-xv");
  assert.equal(mergePageLocators("printed IX", "pp. xi-xii"), "pp. ix-xii");
  assert.equal(mergePageLocators("p. iv", "p. ix"), "pp. iv-ix");

  // Non-page fallback preservation and mixed Roman/Arabic safety
  assert.equal(mergePageLocators("sec. 2.1", "sec. 2.2"), "sec. 2.1");
  assert.equal(mergePageLocators("ch. 4, sec. 2", "ch. 4, sec. 2"), "ch. 4, sec. 2");
  assert.equal(mergePageLocators("p. xii", "p. 3"), "p. xii");
  assert.equal(mergePageLocators("p. 3", "p. xii"), "p. 3");
  assert.equal(mergePageLocators("pi", "pm"), "pi");
});

test("parseReadingPassages and findSelectionLocator handle CRLF, empty page banners, and fallback overrides", () => {
  const crlfExtract = [
    "--- page 1 (printed i) ---",
    "",
    "--- page 2 (printed 518) ---",
    "First line of passage.",
    "Second line of passage.",
    "",
    "[p. 519]",
    "Standalone bracketed marker",
    "spanning two lines.",
  ].join("\r\n");

  const passages = parseReadingPassages(
    { content_text: crlfExtract, locator: "p. 1" },
    "518-519"
  );
  assert.equal(passages.length, 2);
  assert.equal(passages[0].pdfPage, "2");
  assert.equal(passages[0].printedPage, "518");
  assert.equal(passages[0].locator, "p. 518");
  assert.equal(passages[0].text, "First line of passage. Second line of passage.");

  assert.equal(passages[1].pdfPage, "2");
  assert.equal(passages[1].printedPage, "519");
  assert.equal(passages[1].locator, "p. 519");
  assert.equal(passages[1].text, "Standalone bracketed marker spanning two lines.");

  // Selection matching across normalized line breaks and non-array fallback
  assert.equal(
    findSelectionLocator("bracketed marker\r\nspanning two", passages, "p. 1"),
    "p. 519"
  );
  assert.equal(
    findSelectionLocator("Excerpt [p. 92] inline", null, "p. 1"),
    "p. 92"
  );
  assert.equal(findSelectionLocator("", passages, "520"), "p. 520");

  // Multi-word "(printed pages 310-312)" and "(printed pp. xii-xiv)" banners + hostile fallback locator
  const rangePassages = parseReadingPassages({
    content_text: [
      "--- page 3 (printed pp. xii-xiv) ---",
      "Preface on substantivalism and relationalism.",
      "",
      "---- page 20 (printed pages 310-312) ----",
      "Interior hole diffeomorphisms preserve field equations.",
    ].join("\n"),
    locator: "p. 1",
  });
  assert.equal(rangePassages.length, 2);
  assert.equal(rangePassages[0].pdfPage, "3");
  assert.equal(rangePassages[0].printedPage, "xii-xiv");
  assert.equal(rangePassages[0].locator, "pp. xii-xiv");
  assert.equal(rangePassages[1].pdfPage, "20");
  assert.equal(rangePassages[1].printedPage, "310-312");
  assert.equal(rangePassages[1].locator, "pp. 310-312");

  const fallbackXssHtml = renderReadingPassagesHtml(
    {
      content_text: "Unmarked paragraph inheriting reading.locator directly.",
      locator: `<img src=x onerror="alert('xss')">" data-break='1'`,
    },
    { activePartCode: "1.1.1" }
  );
  assert.equal(fallbackXssHtml.includes("<img"), false);
  assert.equal(fallbackXssHtml.includes('onerror="alert'), false);
  assert.ok(
    fallbackXssHtml.includes(
      "data-passage-locator=\"&lt;img src=x onerror=&quot;alert(&#39;xss&#39;)&quot;&gt;&quot; data-break=&#39;1&#39;\""
    )
  );
});

test("formatQuotedCitationInsertion respects source precedence, moves terminal period outside parenthetical, and preserves mismatched quotes", () => {
  // source > docTitle > docId precedence, with terminal period moved outside parenthetical for 1-sentence counting
  const maudlinQuote = formatQuotedCitationInsertion(
    "Spacetime points bear metric relations essentially.",
    {
      source: "Maudlin (1988)",
      docTitle: "The Essence of Space-Time",
      docId: "maudlin-1988",
      locator: "page 86",
    }
  );
  assert.equal(
    maudlinQuote,
    '"Spacetime points bear metric relations essentially" (Maudlin (1988), p. 86).'
  );
  assert.equal(countAcademicSentences(maudlinQuote), 1);
  assert.deepEqual(extractDirectQuotes(maudlinQuote, 20), [
    "Spacetime points bear metric relations essentially",
  ]);

  assert.equal(
    formatQuotedCitationInsertion("Spacetime points bear metric relations essentially.", {
      docTitle: "Maudlin 1988",
      docId: "maudlin-1988",
      locator: "86-86",
    }),
    '"Spacetime points bear metric relations essentially" (Maudlin 1988, p. 86).'
  );

  // Mismatched outer quotes are not stripped
  assert.equal(
    formatQuotedCitationInsertion(`"Half-quoted phrase'`, { locator: "12" }),
    `""Half-quoted phrase'" (p. 12)`
  );
});

test("insertTextAtCursor handles brackets, curly quotes, em-dashes, reversed ranges, and sequential inserts", () => {
  // Inside square brackets and curly quotes: no leading/trailing space added inside delimiters
  const inBrackets = insertTextAtCursor("Compare []", '"exact text" (p. 4)', 9, 9);
  assert.equal(inBrackets.text, 'Compare ["exact text" (p. 4)]');

  const afterEmDash = insertTextAtCursor("Earman replies\u2014", '"no" (p. 5)', 15, 15);
  assert.equal(afterEmDash.text, 'Earman replies\u2014"no" (p. 5)');

  const beforeSemicolon = insertTextAtCursor("First clause; second clause.", '"cite" (p. 2)', 12, 12);
  assert.equal(beforeSemicolon.text, 'First clause "cite" (p. 2); second clause.');

  // Reversed selectionEnd < selectionStart clamps end >= start without deleting backwards
  const reversed = insertTextAtCursor("Alpha Beta.", '"quote"', 6, 2);
  assert.equal(reversed.text, 'Alpha "quote" Beta.');
  assert.equal(reversed.selectionStart, 13);
  assert.equal(reversed.selectionEnd, 13);

  // NaN selection offsets fall back cleanly to appending at end of draft
  const nanOffsets = insertTextAtCursor("First sentence.", '"Second." (p. 3)', NaN, NaN);
  assert.equal(nanOffsets.text, 'First sentence. "Second." (p. 3)');
  assert.equal(nanOffsets.cursor, nanOffsets.text.length);
});

test("formatAccuracyPreviewSummary covers single-reason dirty breakdowns and unconfigured frontier", () => {
  const onlyModified = formatAccuracyPreviewSummary({
    dirty_count: 2,
    cached_count: 1,
    empty_count: 0,
    modified_since_last_grade_count: 2,
    never_graded_count: 0,
    frontier: { configured: false },
  });
  assert.equal(onlyModified.badgeLabel, "2 dirty");
  assert.equal(onlyModified.summaryLine, "2 dirty (2 modified) \u00b7 1 cached \u00b7 0 empty");
  assert.equal(onlyModified.forceCount, 3);
  assert.equal(onlyModified.canGradeDirty, true);
  assert.equal(onlyModified.canGradeForce, true);
  assert.equal(onlyModified.frontierConfigured, false);

  const onlyNeverGraded = formatAccuracyPreviewSummary({
    dirty_count: 1,
    cached_count: 0,
    empty_count: 2,
    modified_since_grade_count: 0,
    never_graded_count: 1,
    will_grade_force: 1,
    frontier_configured: true,
  });
  assert.equal(onlyNeverGraded.badgeLabel, "1 dirty");
  assert.equal(onlyNeverGraded.summaryLine, "1 dirty (1 ungraded) \u00b7 0 cached \u00b7 2 empty");
  assert.equal(onlyNeverGraded.forceCount, 1);
  assert.equal(onlyNeverGraded.frontierConfigured, true);
});

test("end-to-end pure workbench composition: pinned passage -> quote insertion -> sentence count, quote extraction, and rollup", () => {
  const reading = {
    id: 77,
    doc_id: "earman-norton-1987",
    doc_title: "Earman & Norton 1987",
    locator: "pp. 518-524",
    content_text: [
      "--- page 12 (printed 518) ---",
      "Diffeomorphic models represent the same physical situation.",
      "",
      "--- page 13 (printed 524) ---",
      "Determinism should fail only for a reason of physics that rests on empirical evidence.",
    ].join("\n"),
  };

  const blocks = parseReadingPassages(reading);
  assert.equal(blocks.length, 2);
  const html = renderReadingPassagesHtml(reading, { activePartCode: "1.1.2" });
  assert.ok(html.includes("Earman") === false); // Header rendered separately; passage cards render escaped blocks
  assert.ok(html.includes("Printed p. 524 \u00b7 PDF p. 13"));

  // Full sentence block insertion places terminal period outside parenthetical so sentence count stays 1
  const fullBlockInserted = formatQuotedCitationInsertion(blocks[0].text, {
    docTitle: reading.doc_title,
    locator: blocks[0].locator,
  });
  assert.equal(
    fullBlockInserted,
    '"Diffeomorphic models represent the same physical situation" (Earman & Norton 1987, p. 518).'
  );
  assert.equal(countAcademicSentences(fullBlockInserted), 1);
  assert.deepEqual(extractDirectQuotes(fullBlockInserted, 20), [
    "Diffeomorphic models represent the same physical situation",
  ]);

  const selectedPhrase = "Diffeomorphic models represent the same physical situation";
  const locator = findSelectionLocator(selectedPhrase, blocks, reading.locator);
  assert.equal(locator, "p. 518");

  const formattedInsertion = formatQuotedCitationInsertion(selectedPhrase, {
    docTitle: reading.doc_title,
    locator,
  });
  assert.equal(
    formattedInsertion,
    '"Diffeomorphic models represent the same physical situation" (Earman & Norton 1987, p. 518)'
  );

  // Insert before the period of an existing 1-sentence Part draft (index 26)
  const initialDraft = "Substantivalists note that.";
  const inserted = insertTextAtCursor(initialDraft, formattedInsertion, 26, 26);
  assert.equal(
    inserted.text,
    'Substantivalists note that "Diffeomorphic models represent the same physical situation" (Earman & Norton 1987, p. 518).'
  );

  // Sentence budget stays 1 academic sentence, and >=20-char direct quote is extracted immediately
  const sentenceCount = countAcademicSentences(inserted.text);
  assert.equal(sentenceCount, 1);
  assert.deepEqual(extractDirectQuotes(inserted.text, 20), [
    "Diffeomorphic models represent the same physical situation",
  ]);

  const rollup = computeParagraphJobRollup([
    {
      id: 10,
      job: "State Leibniz Equivalence with exact textual support.",
      draft_text: inserted.text,
      sentence_count: sentenceCount,
      accuracy_status: "green",
      coach_feedback: { job_state: "satisfied" },
    },
  ]);
  assert.equal(rollup.status, "satisfied");
  assert.equal(rollup.over_budget_parts, 0);
  assert.equal(rollup.total_sentences, 1);
});

test("mergePageLocators composes with formatQuotedCitationInsertion, countAcademicSentences, and extractDirectQuotes", () => {
  const passages = parseReadingPassages({
    content_text: [
      "--- page 2 (printed xii) ---",
      "Substantivalism treats the spacetime manifold",
      "",
      "--- page 4 (printed xiv) ---",
      "as an autonomous bearer of geometric properties.",
      "",
      "--- page 12 (printed 518) ---",
      "Diffeomorphic Lorentzian models on the same manifold",
      "",
      "--- page 13 (printed 519) ---",
      "represent the exact same physical situation.",
      "",
      "--- page 15 (printed 521) ---",
      "Determinism fails only if bare points differ physically.",
    ].join("\n"),
    locator: "pp. 518-521",
  });
  assert.equal(passages.length, 5);

  // 1. Numeric cross-card selection (forward & reverse) across a sentence spanning a page break
  const numericSpan = mergePageLocators(passages[2].locator, passages[3].locator);
  assert.equal(numericSpan, "pp. 518-519");
  assert.equal(mergePageLocators(passages[3].locator, passages[2].locator), "pp. 518-519");

  const numericCitation = formatQuotedCitationInsertion(
    `${passages[2].text} ${passages[3].text}`,
    { docTitle: "Earman & Norton 1987", locator: numericSpan }
  );
  assert.equal(
    numericCitation,
    '"Diffeomorphic Lorentzian models on the same manifold represent the exact same physical situation" (Earman & Norton 1987, pp. 518-519).'
  );
  assert.equal(countAcademicSentences(numericCitation), 1);
  assert.deepEqual(extractDirectQuotes(numericCitation, 20), [
    "Diffeomorphic Lorentzian models on the same manifold represent the exact same physical situation",
  ]);

  // 2. Range expansion ('pp. 518-519' + 'p. 521' -> 'pp. 518-521') across two quoted sentences
  const expandedSpan = mergePageLocators(numericSpan, passages[4].locator);
  assert.equal(expandedSpan, "pp. 518-521");
  const multiSentenceCitation = formatQuotedCitationInsertion(
    `${passages[2].text} ${passages[3].text} ${passages[4].text}`,
    { docTitle: "Earman & Norton 1987", locator: expandedSpan }
  );
  assert.equal(
    multiSentenceCitation,
    '"Diffeomorphic Lorentzian models on the same manifold represent the exact same physical situation. Determinism fails only if bare points differ physically" (Earman & Norton 1987, pp. 518-521).'
  );
  assert.equal(countAcademicSentences(multiSentenceCitation), 2);
  assert.deepEqual(extractDirectQuotes(multiSentenceCitation, 20), [
    "Diffeomorphic Lorentzian models on the same manifold represent the exact same physical situation. Determinism fails only if bare points differ physically",
  ]);

  // 3. Roman numeral preface span ('p. xii' + 'p. xiv' -> 'pp. xii-xiv') appended into a Part draft
  const romanSpan = mergePageLocators(passages[0].locator, passages[1].locator);
  assert.equal(romanSpan, "pp. xii-xiv");
  const romanCitation = formatQuotedCitationInsertion(
    `${passages[0].text} ${passages[1].text}`,
    { source: "Earman 1989", locator: romanSpan }
  );
  assert.equal(
    romanCitation,
    '"Substantivalism treats the spacetime manifold as an autonomous bearer of geometric properties" (Earman 1989, pp. xii-xiv).'
  );
  assert.equal(countAcademicSentences(romanCitation), 1);
  assert.deepEqual(extractDirectQuotes(romanCitation, 20), [
    "Substantivalism treats the spacetime manifold as an autonomous bearer of geometric properties",
  ]);

  const combinedDraft = insertTextAtCursor(numericCitation, romanCitation).text;
  assert.equal(countAcademicSentences(combinedDraft), 2);
  assert.deepEqual(extractDirectQuotes(combinedDraft, 20), [
    "Diffeomorphic Lorentzian models on the same manifold represent the exact same physical situation",
    "Substantivalism treats the spacetime manifold as an autonomous bearer of geometric properties",
  ]);
});
