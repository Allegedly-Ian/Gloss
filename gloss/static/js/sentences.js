/**
 * Academic prose sentence counter & sentence/clause boundary detector.
 * Mirrors `gloss/text_metrics.py:count_academic_sentences` deterministically.
 */

const LOWERCASE_SINGLE_LETTER_ABBREVS = new Set(["p", "c", "v", "n"]);

const NEVER_TERMINAL_ABBREVS = new Set([
  "e.g", "i.e", "cf", "viz", "vs", "sc", "s.v", "q.v", "n.b", "ca", "fl", "approx",
  "pp", "sec", "secs", "sect", "sects", "ch", "chs", "chap", "chaps", "pt", "pts",
  "vol", "vols", "no", "nos", "art", "arts", "fig", "figs", "eq", "eqs", "fn", "fns",
  "nn", "ed", "eds", "trans", "tr", "rev", "repr", "supp", "suppl", "app", "ms", "mss",
  "bk", "bks", "par", "paras", "dr", "prof", "mr", "mrs", "mx", "st", "mt", "op", "loc",
  "dept", "univ",
]);

const CONTEXTUAL_ABBREVS = new Set([
  "etc", "al", "ibid", "cit", "id", "ead", "jr", "sr", "inc", "ltd", "co", "corp",
  "ph.d", "d.phil", "b.a", "m.a",
]);

const INITIAL_PRECEDING_CUES = new Set([
  "by", "see", "cf", "and", "or", "with", "from", "for", "against", "after",
  "following", "pace", "contra", "in", "as", "unlike", "like",
]);

const SENTENCE_STARTER_WORDS = new Set([
  "A", "An", "The", "This", "That", "These", "Those", "It", "Its", "They", "Their", "Them",
  "We", "Our", "He", "His", "She", "Her", "One", "Each", "Every", "All", "Some", "No", "None",
  "Any", "Such", "Both", "Neither", "Either", "However", "Moreover", "Furthermore", "Therefore",
  "Thus", "Hence", "Yet", "But", "And", "Or", "Nor", "So", "For", "If", "Unless", "When",
  "Whenever", "Where", "Whereas", "While", "Whilst", "Although", "Though", "Even", "Because",
  "Since", "Once", "In", "On", "At", "By", "To", "From", "With", "Without", "Within", "Under",
  "Over", "Across", "Through", "Against", "Despite", "Given", "According", "Suppose", "Assume",
  "Consider", "Let", "Note", "Notice", "Recall", "Indeed", "Instead", "Rather", "Nevertheless",
  "Nonetheless", "Consequently", "Accordingly", "Specifically", "Particularly", "First",
  "Second", "Third", "Finally", "Here", "There", "Now", "Then", "Still",
]);

const CLOSING_TRAILERS = new Set(['"', "'", "\u201d", "\u2019", ")", "]", "}"]);
const BOUNDARY_PUNCTUATION = new Set([".", "?", "!", ";", ":", "\u2014"]);

const ALNUM_RE = /[A-Za-z0-9]/;
const ALPHA_RE = /^[A-Za-z]$/;
const DIGIT_RE = /^[0-9]$/;
const UPPER_RE = /^[A-Z]$/;
const LOWER_RE = /^[a-z]$/;
const NEXT_WORD_RE = /^([A-Za-z]+(?:\.[A-Za-z]+)*\.?)/;

function isAlpha(ch) {
  return Boolean(ch) && ALPHA_RE.test(ch);
}

function extractWordBeforeDot(text, dotIdx) {
  let j = dotIdx - 1;
  while (j >= 0 && (isAlpha(text[j]) || text[j] === ".")) {
    j -= 1;
  }
  const start = j + 1;
  const token = text.slice(start, dotIdx).replace(/^\.+|\.+$/g, "");
  return [token, start];
}

function previousWordBefore(text, pos) {
  let j = pos - 1;
  while (j >= 0 && /\s/.test(text[j])) {
    j -= 1;
  }
  const end = j + 1;
  while (j >= 0 && (isAlpha(text[j]) || text[j] === ".")) {
    j -= 1;
  }
  return text.slice(j + 1, end);
}

export function countAcademicSentences(text) {
  if (!text || !text.trim()) {
    return 0;
  }

  const src = text.trim();
  const n = src.length;
  let sentences = 0;
  let segStart = 0;
  let parenDepth = 0;
  let i = 0;

  while (i < n) {
    const ch = src[i];

    if (ch === "(" || ch === "[") {
      parenDepth += 1;
      i += 1;
      continue;
    }
    if (ch === ")" || ch === "]") {
      if (parenDepth > 0) parenDepth -= 1;
      i += 1;
      continue;
    }

    if (ch === "." || ch === "?" || ch === "!" || ch === "\u2026") {
      let isEllipsis = ch === "\u2026";
      const dotStart = i;

      if (ch === ".") {
        let k = i;
        let dotCount = 0;
        while (
          k < n &&
          (src[k] === "." || (src[k] === " " && k + 1 < n && src[k + 1] === "." && dotCount >= 1))
        ) {
          if (src[k] === ".") dotCount += 1;
          k += 1;
        }
        if (dotCount >= 3) {
          isEllipsis = true;
          let lastDot = dotStart;
          for (let pos = dotStart; pos < k; pos += 1) {
            if (src[pos] === ".") lastDot = pos;
          }
          i = lastDot;
        }
      }

      if (ch === "." && !isEllipsis && i + 1 < n && DIGIT_RE.test(src[i + 1])) {
        i += 1;
        continue;
      }

      let endIdx = i + 1;
      let tempDepth = parenDepth;
      while (endIdx < n && CLOSING_TRAILERS.has(src[endIdx])) {
        if ((src[endIdx] === ")" || src[endIdx] === "]") && tempDepth > 0) {
          tempDepth -= 1;
        }
        endIdx += 1;
      }

      const segPrefix = src.slice(segStart, dotStart).trimStart();
      const standaloneParen = segPrefix.length > 0 && (segPrefix[0] === "(" || segPrefix[0] === "[");
      if (tempDepth > 0 && !standaloneParen) {
        parenDepth = tempDepth;
        i = endIdx;
        continue;
      }

      let look = endIdx;
      while (look < n && /\s/.test(src[look])) {
        look += 1;
      }

      if (ch === "." && !isEllipsis) {
        const [token, tokenStart] = extractWordBeforeDot(src, dotStart);
        const tokenLower = token.toLowerCase();

        if (
          (LOWERCASE_SINGLE_LETTER_ABBREVS.has(token) || NEVER_TERMINAL_ABBREVS.has(tokenLower)) &&
          look < n
        ) {
          parenDepth = tempDepth;
          i = endIdx;
          continue;
        }

        if (CONTEXTUAL_ABBREVS.has(tokenLower) && look < n) {
          const nextCh = src[look];
          if (
            nextCh === "," || nextCh === ";" || nextCh === ":" || nextCh === "\u2014" ||
            nextCh === "-" || LOWER_RE.test(nextCh) || DIGIT_RE.test(nextCh)
          ) {
            parenDepth = tempDepth;
            i = endIdx;
            continue;
          }
        }

        if (token.includes(".") && token.length <= 6 && look < n) {
          const strippedLead = src.slice(look).replace(/^[("'\[\u201c\u2018]+/, "");
          const mNext = strippedLead.match(NEXT_WORD_RE);
          const nextWord = mNext ? mNext[1].replace(/\.+$/, "") : "";
          if (!SENTENCE_STARTER_WORDS.has(nextWord)) {
            parenDepth = tempDepth;
            i = endIdx;
            continue;
          }
        }

        if (token.length === 1 && UPPER_RE.test(token) && look < n) {
          const rest = src.slice(look);
          if (rest.length >= 2 && UPPER_RE.test(rest[0]) && rest[1] === ".") {
            parenDepth = tempDepth;
            i = endIdx;
            continue;
          }

          const prevWord = previousWordBefore(src.slice(segStart, n), tokenStart - segStart);
          const prevClean = prevWord.replace(/^\.+|\.+$/g, "");
          const mNext = rest.match(NEXT_WORD_RE);
          const nextWord = mNext ? mNext[1].replace(/\.+$/, "") : "";

          if (!ALNUM_RE.test(src.slice(segStart, tokenStart))) {
            parenDepth = tempDepth;
            i = endIdx;
            continue;
          }

          const prevParts = prevClean.split(".");
          const lastSeg = prevParts[prevParts.length - 1] || "";
          const isAfterInitial =
            prevWord.endsWith(".") && lastSeg.length === 1 && UPPER_RE.test(lastSeg);

          if (
            (isAfterInitial || INITIAL_PRECEDING_CUES.has(prevClean.toLowerCase())) &&
            !SENTENCE_STARTER_WORDS.has(nextWord)
          ) {
            parenDepth = tempDepth;
            i = endIdx;
            continue;
          }
        }
      }

      if (look < n) {
        const nextVisible = src[look];
        if (
          LOWER_RE.test(nextVisible) ||
          nextVisible === "," || nextVisible === ";" || nextVisible === ":"
        ) {
          parenDepth = tempDepth;
          i = endIdx;
          continue;
        }
      }

      if (ALNUM_RE.test(src.slice(segStart, endIdx))) {
        sentences += 1;
      }
      parenDepth = tempDepth;
      segStart = look;
      i = look;
      continue;
    }

    i += 1;
  }

  if (segStart < n && ALNUM_RE.test(src.slice(segStart))) {
    sentences += 1;
  }

  return sentences;
}

/**
 * Returns true if the latest edit inserted a sentence or clause boundary punctuation mark
 * (`.`, `?`, `!`, `;`, `:`, `—`) so real-time coaching fires immediately without debounce.
 */
export function isBoundaryTrigger(insertedData, currentValue, cursorOffset) {
  if (insertedData && insertedData.length > 0) {
    for (const ch of insertedData) {
      if (BOUNDARY_PUNCTUATION.has(ch)) return true;
    }
  }
  if (typeof cursorOffset === "number" && cursorOffset > 0) {
    const prevChar = currentValue[cursorOffset - 1];
    if (BOUNDARY_PUNCTUATION.has(prevChar)) return true;
  }
  return false;
}

export function formatSentenceMeter(count) {
  if (count === 0) {
    return { label: "0 / 1–3 sentences", cssClass: "budget-empty" };
  }
  if (count <= 3) {
    const noun = count === 1 ? "sentence" : "sentences";
    return { label: `${count} ${noun} (1–3 target)`, cssClass: "budget-ok" };
  }
  return { label: `${count} sentences (over 1–3 target)`, cssClass: "budget-over" };
}
