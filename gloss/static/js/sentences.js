/**
 * Academic prose sentence splitter, counter & sentence/clause boundary detector.
 * Mirrors `gloss/text_metrics.py:split_academic_sentences` and `count_academic_sentences` deterministically.
 */

const LOWERCASE_SINGLE_LETTER_ABBREVS = new Set(["p", "c", "v", "n"]);

const STRICT_NONTERMINAL_ABBREVS = new Set([
  "e.g", "i.e", "cf", "viz", "vs", "s.v", "q.v", "n.b",
  "dr", "prof", "mr", "mrs", "mx", "dept", "univ",
]);

const CAPITALIZED_TITLE_ABBREVS = new Set(["St", "Mt", "Ms"]);

const NONWORD_LOCATOR_ABBREVS = new Set([
  "pp", "vol", "vols", "ch", "chs", "bk", "bks", "eq", "eqs",
  "fn", "fns", "nn", "ca", "fl", "approx",
]);

const AMBIGUOUS_WORD_ABBREVS = new Set([
  "no", "nos", "art", "arts", "par", "paras", "app", "apps",
  "ms", "mss", "pt", "pts", "sec", "secs", "sect", "sects",
  "fig", "figs", "chap", "chaps", "op", "loc", "sc",
]);

const EDITORIAL_ABBREVS = new Set([
  "ed", "eds", "trans", "tr", "rev", "repr", "supp", "suppl",
]);

const CONTEXTUAL_ABBREVS = new Set([
  "etc", "al", "ibid", "cit", "id", "ead", "jr", "sr", "inc", "ltd", "co", "corp",
  "ph.d", "d.phil", "b.a", "m.a",
]);

const INITIAL_PRECEDING_CUES = new Set([
  "by", "see", "cf", "and", "or", "with", "from", "for", "against", "after",
  "following", "pace", "contra", "in", "as", "unlike", "like",
  "ed", "eds", "trans", "tr",
]);

const SENTENCE_STARTER_WORDS = new Set([
  "A", "An", "The", "This", "That", "These", "Those", "I", "It", "Its", "They", "Their", "Them",
  "We", "Our", "He", "His", "She", "Her", "One", "Each", "Every", "All", "Some", "No", "None",
  "Any", "Such", "Both", "Neither", "Either", "However", "Moreover", "Furthermore", "Therefore",
  "Thus", "Hence", "Yet", "But", "And", "Or", "Nor", "So", "For", "If", "Unless", "When",
  "Whenever", "Where", "Whereas", "While", "Whilst", "Although", "Though", "Even", "Because",
  "Since", "Once", "In", "On", "At", "By", "To", "From", "With", "Without", "Within", "Under",
  "Over", "Across", "Through", "Against", "Despite", "Given", "According", "Suppose", "Assume",
  "Consider", "Let", "Note", "Notice", "Recall", "Indeed", "Instead", "Rather", "Nevertheless",
  "Nonetheless", "Consequently", "Accordingly", "Specifically", "Particularly", "First",
  "Second", "Third", "Finally", "Next", "Here", "There", "Now", "Then", "Still",
  "Why", "What", "How", "Whether", "Perhaps", "Clearly", "Similarly", "Likewise",
  "Conversely", "Otherwise",
]);

const MID_SENTENCE_CONTINUATION_CHARS = new Set([
  ",", ";", ":", "\u2014", "\u2013", "-", "(", "[",
]);
const CLOSING_TRAILERS = new Set(['"', "'", "\u201d", "\u2019", ")", "]", "}"]);
const BOUNDARY_PUNCTUATION = new Set([".", "?", "!", ";", ":", "\u2014"]);

const ALNUM_RE = /[\p{L}\p{N}]/u;
const ALNUM_CHAR_RE = /^[\p{L}\p{N}]$/u;
const ALPHA_DOTTED_TOKEN_RE = /^[A-Za-z]+(?:\.[A-Za-z]+)*$/;
const MULTI_DOT_ALPHA_ABBREV_RE = /^[A-Za-z]+(?:\.[A-Za-z]+)+$/;
const INTERNAL_ABBREV_CONT_RE = /^[A-Za-z]+\./;
const DIGIT_RE = /^[0-9]$/;
const UPPER_RE = /^\p{Lu}$/u;
const LOWER_RE = /^\p{Ll}$/u;
const NEXT_WORD_RE = /^(\p{L}+(?:\.\p{L}+)*\.?)/u;
const ROMAN_NUMERAL_WITH_I_RE = /^[IVXLCDM]+$/;
const ROMAN_NUMERAL_NO_SINGLE_I_RE = /^(?:[VXLCDM][IVXLCDM]*|I[IVXLCDM]+)$/;

function isAlnum(ch) {
  return Boolean(ch) && ALNUM_CHAR_RE.test(ch);
}

function extractWordBeforeDot(text, dotIdx) {
  let j = dotIdx - 1;
  while (j >= 0 && (isAlnum(text[j]) || text[j] === ".")) {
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
  while (j >= 0 && (isAlnum(text[j]) || text[j] === ".")) {
    j -= 1;
  }
  return text.slice(j + 1, end);
}

export function splitAcademicSentences(text) {
  if (!text) {
    return [];
  }
  const raw = String(text);
  if (!raw.trim()) {
    return [];
  }

  const src = raw.trim();
  const n = src.length;
  const sentences = [];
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

      const hasClosingTrailer = endIdx > i + 1;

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

      if (ch === "." && !isEllipsis && look < n) {
        const [token, tokenStart] = extractWordBeforeDot(src, dotStart);
        const tokenLower = token.toLowerCase();
        const nextCh = src[look];
        const rest = src.slice(look);
        const mDirect = rest.match(NEXT_WORD_RE);
        const nextWordDirect = mDirect ? mDirect[1].replace(/\.+$/, "") : "";
        const isMidCont =
          DIGIT_RE.test(nextCh) ||
          LOWER_RE.test(nextCh) ||
          MID_SENTENCE_CONTINUATION_CHARS.has(nextCh);

        // 0. Internal period inside a multi-dot alphabetic abbreviation/initialism
        // with no following whitespace ("Ph.D.", "D.Phil.", "U.S.A.", "e.g.").
        if (
          !hasClosingTrailer &&
          look === endIdx &&
          ALPHA_DOTTED_TOKEN_RE.test(token) &&
          INTERNAL_ABBREV_CONT_RE.test(rest)
        ) {
          parenDepth = tempDepth;
          i = endIdx;
          continue;
        }

        // 1. Unambiguous non-word cues & titles ("e.g.", "i.e.", "cf.", "Dr.", "Prof.").
        if (!hasClosingTrailer && STRICT_NONTERMINAL_ABBREVS.has(tokenLower)) {
          parenDepth = tempDepth;
          i = endIdx;
          continue;
        }

        // 2. Exact-case titles ("St. Thomas", "Mt. Olympus", "Ms. Anscombe").
        if (
          !hasClosingTrailer &&
          CAPITALIZED_TITLE_ABBREVS.has(token) &&
          nextWordDirect &&
          UPPER_RE.test(nextWordDirect[0]) &&
          !SENTENCE_STARTER_WORDS.has(nextWordDirect)
        ) {
          parenDepth = tempDepth;
          i = endIdx;
          continue;
        }

        // 3. Single-letter lowercase scholarly abbreviations ("p. 86", "n. 4", "c. 1700", "Clarke v. Leibniz").
        if (!hasClosingTrailer && LOWERCASE_SINGLE_LETTER_ABBREVS.has(token)) {
          if (
            DIGIT_RE.test(nextCh) ||
            LOWER_RE.test(nextCh) ||
            nextCh === "(" ||
            nextCh === "["
          ) {
            parenDepth = tempDepth;
            i = endIdx;
            continue;
          }
          if (token === "v") {
            const prevV = previousWordBefore(src.slice(segStart, n), tokenStart - segStart).replace(
              /^\.+|\.+$/g,
              ""
            );
            if (
              prevV &&
              UPPER_RE.test(prevV[0]) &&
              nextWordDirect &&
              UPPER_RE.test(nextWordDirect[0]) &&
              !SENTENCE_STARTER_WORDS.has(nextWordDirect)
            ) {
              parenDepth = tempDepth;
              i = endIdx;
              continue;
            }
          }
        }

        // 4. Non-word bibliographic locators ("pp. 21-23", "Vol. II", "Bk. I", "Ch. 3", "eq. (4)").
        if (!hasClosingTrailer && NONWORD_LOCATOR_ABBREVS.has(tokenLower)) {
          if (
            isMidCont ||
            ROMAN_NUMERAL_WITH_I_RE.test(nextWordDirect) ||
            (nextWordDirect.length === 1 &&
              UPPER_RE.test(nextWordDirect) &&
              nextWordDirect !== "A")
          ) {
            parenDepth = tempDepth;
            i = endIdx;
            continue;
          }
        }

        // 5. Ambiguous real-word abbreviations ("no. 4", "Art. IV", "par. 12", "app. B", "ms. 14", "sec. 2").
        if (!hasClosingTrailer && AMBIGUOUS_WORD_ABBREVS.has(tokenLower)) {
          if (isMidCont || ROMAN_NUMERAL_NO_SINGLE_I_RE.test(nextWordDirect)) {
            parenDepth = tempDepth;
            i = endIdx;
            continue;
          }
          if (
            tokenLower === "app" ||
            tokenLower === "fig" ||
            tokenLower === "pt" ||
            tokenLower === "sec"
          ) {
            if (
              nextWordDirect.length === 1 &&
              UPPER_RE.test(nextWordDirect) &&
              nextWordDirect !== "A" &&
              nextWordDirect !== "I"
            ) {
              parenDepth = tempDepth;
              i = endIdx;
              continue;
            }
            if (token && UPPER_RE.test(token[0]) && nextWordDirect === "A") {
              const afterA = rest.slice(1).trimStart();
              if (
                !afterA ||
                LOWER_RE.test(afterA[0]) ||
                afterA[0] === "." ||
                afterA[0] === "?" ||
                afterA[0] === "!" ||
                afterA[0] === "," ||
                afterA[0] === ";" ||
                afterA[0] === ":" ||
                afterA[0] === ")" ||
                afterA[0] === "]" ||
                afterA[0] === '"' ||
                afterA[0] === "'" ||
                afterA[0] === "\u201d" ||
                afterA[0] === "\u2019"
              ) {
                parenDepth = tempDepth;
                i = endIdx;
                continue;
              }
            }
          }
        }

        // 6. Editorial/bibliographic abbreviations ("ed. J. Earman", "2nd rev. ed., p. 5", "trans. Kemp Smith").
        if (!hasClosingTrailer && EDITORIAL_ABBREVS.has(tokenLower)) {
          if (
            isMidCont ||
            (nextWordDirect &&
              UPPER_RE.test(nextWordDirect[0]) &&
              !SENTENCE_STARTER_WORDS.has(nextWordDirect))
          ) {
            parenDepth = tempDepth;
            i = endIdx;
            continue;
          }
        }

        // 7. Contextual abbreviations ("Earman et al. (1987)", "ibid. (p. 52)", "etc. (see sec. 2)").
        if (CONTEXTUAL_ABBREVS.has(tokenLower)) {
          if (isMidCont) {
            parenDepth = tempDepth;
            i = endIdx;
            continue;
          }
        }

        // 8. Dotted initialism or multi-part alphabetic abbreviation without spaces
        // like "U.S.", "U.S.A.", "Ph.D.", "D.Phil.", or "e.g."
        if (!hasClosingTrailer && MULTI_DOT_ALPHA_ABBREV_RE.test(token)) {
          const strippedLead = rest.replace(/^[("'\[\u201c\u2018]+/, "");
          const mNext = strippedLead.match(NEXT_WORD_RE);
          const nextWord = mNext ? mNext[1].replace(/\.+$/, "") : "";
          if (!SENTENCE_STARTER_WORDS.has(nextWord)) {
            parenDepth = tempDepth;
            i = endIdx;
            continue;
          }
        }

        // 9. Single uppercase initial like "W." in "W. V. O. Quine" or "T. Maudlin".
        if (!hasClosingTrailer && token.length === 1 && UPPER_RE.test(token)) {
          if (rest.length >= 2 && UPPER_RE.test(rest[0]) && rest[1] === ".") {
            parenDepth = tempDepth;
            i = endIdx;
            continue;
          }

          const prevWord = previousWordBefore(src.slice(segStart, n), tokenStart - segStart);
          const prevClean = prevWord.replace(/^\.+|\.+$/g, "");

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
            !SENTENCE_STARTER_WORDS.has(nextWordDirect)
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
          nextVisible === "," ||
          nextVisible === ";" ||
          nextVisible === ":"
        ) {
          parenDepth = tempDepth;
          i = endIdx;
          continue;
        }
      }

      const segment = src.slice(segStart, endIdx).trim();
      if (segment && ALNUM_RE.test(segment)) {
        sentences.push(segment);
      }
      parenDepth = tempDepth;
      segStart = look;
      i = look;
      continue;
    }

    i += 1;
  }

  if (segStart < n) {
    const trailing = src.slice(segStart).trim();
    if (trailing && ALNUM_RE.test(trailing)) {
      sentences.push(trailing);
    }
  }

  return sentences;
}

export function countAcademicSentences(text) {
  return splitAcademicSentences(text).length;
}

/**
 * Returns true if the latest edit inserted a sentence or clause boundary punctuation mark
 * (`.`, `?`, `!`, `;`, `:`, `—`) so real-time coaching fires immediately without debounce.
 */
export function isBoundaryTrigger(insertedData, currentValue, cursorOffset, inputType = "") {
  if (inputType && /^(?:delete|history)/i.test(inputType)) {
    return false;
  }
  if (typeof insertedData === "string" && insertedData.length > 0) {
    for (const ch of insertedData) {
      if (BOUNDARY_PUNCTUATION.has(ch)) return true;
    }
    return false;
  }
  if (
    inputType &&
    /^insert/i.test(inputType) &&
    typeof cursorOffset === "number" &&
    cursorOffset > 0
  ) {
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
